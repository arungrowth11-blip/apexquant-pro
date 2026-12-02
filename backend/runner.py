import asyncio
import logging
import signal
import time
from decimal import Decimal

import pandas as pd

from backend.backtest.walk_forward import load_market_data, simulate_backtest
from backend.data.binance_feed import DAY_MS, BinanceFuturesFeed, interval_ms
from backend.data.config import Settings
from backend.data.models import (
    BotStatus,
    Candle,
    ClosedTrade,
    ShadowPosition,
)
from backend.data.models import (
    Side as DataSide,
)
from backend.data.storage import Storage, utc_day_key, utc_week_key
from backend.data.telegram_bot import TelegramBot, TelegramCallbacks
from backend.engine.accounting import (
    MarginMode,
    PerpetualPosition,
    Side,
    SlippageModel,
    close_position,
    funding_payment,
    initial_risk,
    open_position,
    r_multiple,
)
from backend.engine.features import FeatureConfig, compute_features
from backend.engine.risk import RiskConfig, RiskState, position_size
from backend.engine.strategy import Action, Decision, StrategyConfig, decide

LOGGER = logging.getLogger(__name__)


def _dec(value: Decimal | float | str) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _frame_from_candles(candles: list[Candle]) -> pd.DataFrame:
    frame = pd.DataFrame(
        [
            {
                "open_time": candle.open_time,
                "open": candle.open,
                "high": candle.high,
                "low": candle.low,
                "close": candle.close,
                "volume": candle.volume,
            }
            for candle in candles
        ]
    )
    if frame.empty:
        return frame
    return (
        frame.drop_duplicates("open_time", keep="last")
        .sort_values("open_time")
        .reset_index(drop=True)
    )


def _universe_returns(frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    closes = {
        symbol: pd.Series(
            {int(row["open_time"]): float(row["close"]) for _, row in frame.iterrows()}
        ).sort_index()
        for symbol, frame in frames.items()
        if not frame.empty
    }
    if not closes:
        return pd.DataFrame()
    raw = pd.DataFrame(closes).sort_index()
    return raw.pct_change().replace([float("inf"), float("-inf")], pd.NA).fillna(0.0)


class ShadowPaperRunner:
    def __init__(
        self,
        settings: Settings,
        storage: Storage | None = None,
        feed: BinanceFuturesFeed | None = None,
        feature_config: FeatureConfig | None = None,
        strategy_config: StrategyConfig | None = None,
        risk_config: RiskConfig | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage or Storage(settings.database_path)
        self.feature_config = feature_config or FeatureConfig()
        self.strategy_config = strategy_config or StrategyConfig()
        self.risk_config = risk_config or RiskConfig()
        self.slippage_model = SlippageModel(
            base_bps=Decimal(1),
            impact_bps=Decimal(2),
            depth_usd=Decimal(1000000),
        )
        self.feed = feed or BinanceFuturesFeed(
            base_url=settings.binance_base_url,
            ws_url=settings.binance_ws_url,
            timeout_seconds=settings.request_timeout_seconds,
            storage=self.storage,
        )
        self.telegram = TelegramBot(
            token=settings.telegram_bot_token,
            admin_chat_id=settings.telegram_admin_chat_id,
            storage=self.storage,
            callbacks=TelegramCallbacks(
                close_positions=self.close_all_positions,
                audit=self.quick_audit,
            ),
            api_base=settings.telegram_api_base,
            healthcheck_url=settings.healthcheck_url,
            healthcheck_interval_seconds=settings.healthcheck_interval_seconds,
            symbols=settings.symbols,
            timeframe=settings.timeframe,
        )
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()
        self.last_prices: dict[str, float] = {}

    async def run(self) -> None:
        self._install_signal_handlers()
        await self._preload()
        LOGGER.info("Shadow-paper runner starting with %s", ", ".join(self.settings.symbols))
        tasks = [
            asyncio.create_task(self._run_feed(), name="binance-feed"),
            asyncio.create_task(self.telegram.poll_loop(self._stop), name="telegram-poll"),
            asyncio.create_task(
                self.telegram.healthcheck_loop(self._stop),
                name="healthcheck",
            ),
        ]
        try:
            await self._stop.wait()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.feed.close()
            await self.telegram.close()
            self.storage.close()

    def stop(self) -> None:
        self._stop.set()

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stop)
            except NotImplementedError:
                pass

    async def _preload(self) -> None:
        step = interval_ms(self.settings.timeframe)
        bars_per_day = DAY_MS / step
        days = max(3, int(self.settings.history_bars / bars_per_day) + 3)
        async with self.feed:
            await self.feed.download_history(
                self.settings.symbols,
                self.settings.timeframe,
                days,
                self.storage,
            )
        for symbol in self.settings.symbols:
            recent = self.storage.load_recent_candles(symbol, self.settings.timeframe, 1)
            if recent:
                self.last_prices[symbol] = recent[-1].close

    async def _run_feed(self) -> None:
        while not self._stop.is_set():
            try:
                await self.feed.stream_closed_candles(
                    self.settings.symbols,
                    self.settings.timeframe,
                    self.storage,
                    self.on_closed_candle,
                    self._stop,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep daemon alive
                LOGGER.warning("Feed loop error: %s", exc)
                await asyncio.sleep(5)

    def _risk_state(self, now_ms: int, status: BotStatus) -> RiskState:
        daily_r, weekly_r = self.storage.daily_week_r(now_ms)
        return RiskState(
            daily_r=daily_r,
            weekly_r=weekly_r,
            halted=status is BotStatus.KILLED,
            halt_reason="killed" if status is BotStatus.KILLED else "",
        )

    def _load_frames(self) -> dict[str, pd.DataFrame]:
        return {
            symbol: _frame_from_candles(
                self.storage.load_recent_candles(
                    symbol,
                    self.settings.timeframe,
                    self.settings.history_bars,
                )
            )
            for symbol in self.settings.symbols
        }

    async def on_closed_candle(self, candle: Candle) -> None:
        now_ms = candle.close_time or candle.open_time + interval_ms(self.settings.timeframe)
        async with self._lock:
            self.last_prices[candle.symbol] = candle.close
            state = self.storage.load_bot_state()
            await self._evaluate(candle, now_ms, state.status)
            if self.storage.load_bot_state().status is BotStatus.KILLED:
                await self._close_all_locked(now_ms, "kill_switch")

    async def _evaluate(
        self,
        candle: Candle,
        now_ms: int,
        status: BotStatus,
    ) -> None:
        frames = self._load_frames()
        frame = frames.get(candle.symbol)
        if frame is None or len(frame) < 100:
            return
        universe = _universe_returns(frames)
        aligned_universe = universe.reindex(frame["open_time"].to_numpy()).fillna(0.0)
        features = compute_features(
            frame,
            len(frame) - 1,
            self.feature_config,
            aligned_universe,
            candle.symbol,
        )
        risk_state = self._risk_state(now_ms, status)
        decision = decide(
            features,
            risk_state,
            self.strategy_config,
            self.risk_config,
            bar_index=int(candle.open_time // interval_ms(self.settings.timeframe)),
        )

        positions = self.storage.list_open_positions(candle.symbol)
        closed_this_bar = False
        for position in positions:
            closed = await self._manage_position(position, candle, now_ms)
            closed_this_bar = closed_this_bar or closed
        if not closed_this_bar:
            remaining = self.storage.list_open_positions(candle.symbol)
            for position in remaining:
                if self._should_exit(position, decision):
                    await self._close_stored_position(
                        position,
                        _dec(candle.close),
                        now_ms,
                        self._exit_reason(decision),
                    )
                    closed_this_bar = True

        if closed_this_bar:
            return
        if status is not BotStatus.RUNNING:
            return
        if decision.action not in {Action.LONG, Action.SHORT}:
            return
        if self.storage.list_open_positions(candle.symbol):
            return
        await self._open_position(candle, decision, features, now_ms)

    async def _manage_position(
        self,
        position: ShadowPosition,
        candle: Candle,
        now_ms: int,
    ) -> bool:
        stop = position.initial_stop_price
        take_profit = position.take_profit_price
        if stop is None:
            return False
        if position.side is DataSide.LONG:
            if candle.open <= float(stop):
                await self._close_stored_position(
                    position, _dec(candle.open), now_ms, "stop_gap"
                )
                return True
            if candle.low <= float(stop):
                await self._close_stored_position(position, stop, now_ms, "stop_loss")
                return True
            if take_profit is not None and candle.high >= float(take_profit):
                await self._close_stored_position(
                    position, take_profit, now_ms, "take_profit"
                )
                return True
        else:
            if candle.open >= float(stop):
                await self._close_stored_position(
                    position, _dec(candle.open), now_ms, "stop_gap"
                )
                return True
            if candle.high >= float(stop):
                await self._close_stored_position(position, stop, now_ms, "stop_loss")
                return True
            if take_profit is not None and candle.low <= float(take_profit):
                await self._close_stored_position(
                    position, take_profit, now_ms, "take_profit"
                )
                return True
        return False

    def _should_exit(self, position: ShadowPosition, decision: Decision) -> bool:
        if decision.action is Action.HALTED:
            return True
        if decision.action is Action.FLAT:
            return True
        if position.side is DataSide.LONG and decision.action is Action.SHORT:
            return True
        return position.side is DataSide.SHORT and decision.action is Action.LONG

    def _exit_reason(self, decision: Decision) -> str:
        if decision.action is Action.HALTED:
            return decision.reason or "risk_halt"
        if decision.action is Action.FLAT:
            return decision.reason or "signal_flat"
        return "opposite_signal"

    def _to_engine_position(self, position: ShadowPosition) -> PerpetualPosition:
        return PerpetualPosition(
            symbol=position.symbol,
            side=Side(position.side.value),
            entry_price=position.entry_price,
            quantity=position.quantity,
            leverage=position.leverage,
            margin_mode=MarginMode(position.margin_mode),
            isolated_margin=position.entry_price * position.quantity / position.leverage,
            initial_stop_price=position.initial_stop_price,
            remaining_quantity=position.remaining_quantity,
            opened_fee=position.opened_fee,
            opened_slippage=position.opened_slippage,
            funding_accrued=position.funding_accrued,
            realized_gross_pnl=position.realized_gross_pnl,
            realized_fees=position.realized_fees,
            realized_slippage=position.realized_slippage,
        )

    def _funding_for(self, position: ShadowPosition, closed_at: int) -> Decimal:
        engine_position = self._to_engine_position(position)
        total = Decimal(0)
        for rate in self.storage.load_funding_rates(
            position.symbol,
            position.opened_at,
            closed_at,
        ):
            price = _dec(rate.mark_price or float(position.entry_price))
            notional = price * position.quantity
            total += funding_payment(
                engine_position,
                _dec(rate.funding_rate),
                notional_usd=notional,
            )
        return total

    async def _close_stored_position(
        self,
        position: ShadowPosition,
        mark_price: Decimal,
        now_ms: int,
        reason: str,
    ) -> None:
        engine_position = self._to_engine_position(position)
        result = close_position(
            engine_position,
            mark_price,
            slippage_model=self.slippage_model,
        )
        funding = self._funding_for(position, now_ms)
        net = result.net_pnl + funding
        try:
            risk_amount = initial_risk(engine_position)
        except ValueError:
            risk_amount = Decimal(1)
        trade_r = r_multiple(net, risk_amount)
        position.remaining_quantity = engine_position.remaining_quantity
        position.opened_fee = engine_position.opened_fee
        position.opened_slippage = engine_position.opened_slippage
        position.funding_accrued = funding
        position.realized_gross_pnl = engine_position.realized_gross_pnl
        position.realized_fees = engine_position.realized_fees
        position.realized_slippage = engine_position.realized_slippage
        position.closed_at = now_ms
        position.status = "CLOSED"
        self.storage.update_position(position)
        self.storage.insert_closed_trade(
            ClosedTrade(
                position_id=position.id,
                symbol=position.symbol,
                side=position.side,
                entry_price=engine_position.entry_price,
                exit_price=result.fill_exit_price,
                quantity=result.closed_quantity,
                gross_pnl=result.gross_pnl,
                fee=result.fee,
                slippage=result.slippage_cost,
                funding=funding,
                net_pnl=net,
                r_multiple=trade_r,
                reason=reason,
                opened_at=position.opened_at,
                closed_at=now_ms,
            )
        )
        self._record_trade_r(trade_r, now_ms)

    def _record_trade_r(self, trade_r: Decimal, now_ms: int) -> None:
        day_key = utc_day_key(now_ms)
        week_key = utc_week_key(now_ms)
        daily_r = self.storage.add_r_multiple("daily", day_key, trade_r)
        weekly_r = self.storage.add_r_multiple("weekly", week_key, trade_r)
        state = self.storage.load_bot_state()
        state.daily_r = daily_r
        state.weekly_r = weekly_r
        state.day_key = day_key
        state.week_key = week_key
        state.updated_at = now_ms
        if daily_r <= self.risk_config.daily_limit_r or weekly_r <= self.risk_config.weekly_limit_r:
            state.status = BotStatus.KILLED
        self.storage.save_bot_state(state)

    def _trade_stats(self) -> tuple[Decimal, Decimal, Decimal]:
        return Decimal("0.50"), Decimal("1.50"), Decimal("1.00")

    async def _open_position(
        self,
        candle: Candle,
        decision: Decision,
        features,
        now_ms: int,
    ) -> None:
        if decision.stop_loss is None or decision.take_profit is None:
            return
        if self.storage.load_bot_state().status is not BotStatus.RUNNING:
            return
        entry = _dec(candle.close)
        stop = _dec(decision.stop_loss)
        side = Side(decision.action.value)
        if side is Side.LONG and stop >= entry:
            return
        if side is Side.SHORT and stop <= entry:
            return
        summary = self.storage.performance(now_ms)
        equity = _dec(self.settings.initial_equity) + summary.all_time_net_pnl
        win_rate, avg_win, avg_loss = self._trade_stats()
        sized = position_size(
            equity=equity,
            price=entry,
            atr=_dec(max(features.atr, 1e-9)),
            realized_volatility=_dec(
                max(features.garch_volatility, features.ewma_volatility, 1e-4)
            ),
            win_rate=win_rate,
            avg_win_r=avg_win,
            avg_loss_r=avg_loss,
            config=self.risk_config,
            leverage=self.risk_config.max_leverage,
        )
        if sized.quantity <= Decimal("1e-9"):
            return
        engine_position = open_position(
            candle.symbol,
            side,
            entry,
            sized.quantity,
            leverage=self.risk_config.max_leverage,
            margin_mode=MarginMode.ISOLATED,
            initial_stop_price=stop,
            slippage_model=self.slippage_model,
        )
        stored = ShadowPosition(
            symbol=candle.symbol,
            side=DataSide(engine_position.side.value),
            entry_price=engine_position.entry_price,
            quantity=engine_position.quantity,
            remaining_quantity=engine_position.remaining_quantity,
            leverage=engine_position.leverage,
            margin_mode=engine_position.margin_mode.value,
            initial_stop_price=engine_position.initial_stop_price,
            take_profit_price=_dec(decision.take_profit),
            opened_fee=engine_position.opened_fee,
            opened_slippage=engine_position.opened_slippage,
            funding_accrued=engine_position.funding_accrued,
            opened_at=now_ms,
        )
        self.storage.insert_position(stored)
        self.last_prices[candle.symbol] = candle.close

    async def close_all_positions(self, now_ms: int) -> None:
        async with self._lock:
            await self._close_all_locked(now_ms, "telegram_kill")

    async def _close_all_locked(self, now_ms: int, reason: str) -> None:
        for position in self.storage.list_open_positions():
            mark = _dec(self.last_prices.get(position.symbol, float(position.entry_price)))
            await self._close_stored_position(position, mark, now_ms, reason)

    async def quick_audit(self) -> str:
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - 7 * DAY_MS
        candles, funding = load_market_data(
            self.storage,
            self.settings.symbols,
            self.settings.timeframe,
            start_ms,
            now_ms,
        )
        if not any(candles.values()):
            return "No cached candles for a quick audit."
        report = await asyncio.to_thread(
            simulate_backtest,
            candles_by_symbol=candles,
            funding_by_symbol=funding,
            symbols=self.settings.symbols,
            timeframe=self.settings.timeframe,
            initial_equity=self.settings.initial_equity,
            history_bars=self.settings.history_bars,
            start_ms=start_ms,
            end_ms=now_ms,
            generated_at_ms=now_ms,
        )
        overall = report.overall
        return (
            "Quick 7-Day Walk-Forward Audit\n"
            f"Net PnL: ${overall.net_pnl:,.2f}\n"
            f"Return: {overall.net_return_pct:+.2f}%\n"
            f"Trades: {overall.total_trades}\n"
            f"Win rate: {overall.win_rate_pct:.1f}%\n"
            f"Max drawdown: {overall.max_drawdown_pct:.2f}%\n"
            f"Fees: ${overall.total_fees:,.2f}\n"
            f"Funding: ${overall.funding_net:,.2f}"
        )

def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = Settings()
    runner = ShadowPaperRunner(settings)
    asyncio.run(runner.run())


if __name__ == "__main__":
    main()
