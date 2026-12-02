from __future__ import annotations

import argparse
import asyncio
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd

from backend.data.binance_feed import DAY_MS, BinanceFuturesFeed, interval_ms
from backend.data.config import Settings
from backend.data.models import (
    BacktestMetrics,
    BacktestReport,
    BacktestTrade,
    Candle,
    FundingRate,
    WindowSummary,
)
from backend.data.models import (
    Side as DataSide,
)
from backend.data.storage import Storage, utc_day_key, utc_week_key
from backend.engine.accounting import (
    MarginMode,
    PerpetualPosition,
    Side,
    SlippageModel,
    accrue_funding,
    close_position,
    initial_risk,
    open_position,
    r_multiple,
)
from backend.engine.features import FeatureConfig, FeatureSet, compute_features
from backend.engine.risk import RiskConfig, RiskState, position_size
from backend.engine.strategy import Action, Decision, StrategyConfig, decide


@dataclass
class _MarketEvent:
    symbol: str
    open_time: int
    open: float
    high: float
    low: float
    close: float
    bar_number: int
    features: FeatureSet


@dataclass
class _ActivePosition:
    position: PerpetualPosition
    take_profit: Decimal | None
    entry_time: int


@dataclass
class _PendingOrder:
    kind: str
    side: Side | None = None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    reason: str = ""


def _dec(value: float | Decimal | str) -> Decimal:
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


def _universe_returns(candles_by_symbol: dict[str, list[Candle]]) -> pd.DataFrame:
    closes = {
        symbol: pd.Series({candle.open_time: candle.close for candle in candles}).sort_index()
        for symbol, candles in candles_by_symbol.items()
        if candles
    }
    if not closes:
        return pd.DataFrame()
    raw = pd.DataFrame(closes).sort_index()
    return raw.pct_change().replace([float("inf"), float("-inf")], pd.NA).fillna(0.0)


def _baseline_trade_stats() -> tuple[Decimal, Decimal, Decimal]:
    return Decimal("0.50"), Decimal("1.50"), Decimal("1.00")


class WalkForwardSimulator:
    def __init__(
        self,
        candles_by_symbol: dict[str, list[Candle]],
        funding_by_symbol: dict[str, list[FundingRate]] | None = None,
        symbols: list[str] | None = None,
        timeframe: str = "15m",
        initial_equity: float = 1000.0,
        feature_config: FeatureConfig | None = None,
        strategy_config: StrategyConfig | None = None,
        risk_config: RiskConfig | None = None,
        slippage_model: SlippageModel | None = None,
        history_bars: int = 1200,
        start_ms: int | None = None,
        end_ms: int | None = None,
        generated_at_ms: int | None = None,
    ) -> None:
        self.candles_by_symbol = candles_by_symbol
        self.funding_by_symbol = funding_by_symbol or {}
        self.symbols = sorted(symbols or candles_by_symbol)
        self.timeframe = timeframe
        self.initial_equity = float(initial_equity)
        self.feature_config = feature_config or FeatureConfig()
        self.strategy_config = strategy_config or StrategyConfig()
        self.risk_config = risk_config or RiskConfig()
        self.slippage_model = slippage_model or SlippageModel(
            base_bps=Decimal(1),
            impact_bps=Decimal(2),
            depth_usd=Decimal(1000000),
        )
        self.history_bars = max(history_bars, 120)
        self.step_ms = interval_ms(timeframe)
        all_times = [
            candle.open_time
            for candles in candles_by_symbol.values()
            for candle in candles
        ]
        self.start_ms = start_ms if start_ms is not None else min(all_times, default=0)
        self.end_ms = end_ms if end_ms is not None else max(all_times, default=0) + self.step_ms
        self.generated_at_ms = generated_at_ms if generated_at_ms is not None else self.end_ms
        self.equity = self.initial_equity
        self.risk_state = RiskState()
        self.active: dict[str, _ActivePosition] = {}
        self.pending: dict[str, _PendingOrder] = {}
        self.trades: list[BacktestTrade] = []
        self.last_price: dict[str, float] = {}
        self.current_day = ""
        self.current_week = ""
        self.current_bar_number = 0
        self._funding_events: list[tuple[int, str, float]] = sorted(
            (
                (rate.funding_time, symbol, rate.funding_rate)
                for symbol, rates in self.funding_by_symbol.items()
                for rate in rates
            ),
            key=lambda item: item[0],
        )
        self._funding_index = 0

    def _prepare_events(self) -> dict[int, list[_MarketEvent]]:
        events_by_time: dict[int, list[_MarketEvent]] = {}
        universe = _universe_returns(self.candles_by_symbol)
        global_start = self.start_ms
        warmup = max(
            self.feature_config.atr_period + 1,
            self.feature_config.ewma_vol_span * 5 + 1,
            self.feature_config.hedge_window + 1,
            self.feature_config.zscore_window + 1,
            self.feature_config.hurst_window + 1,
            self.feature_config.hrp_min_periods + 1,
            100,
        )
        for symbol in self.symbols:
            frame = _frame_from_candles(self.candles_by_symbol.get(symbol, []))
            if len(frame) < warmup + 2:
                continue
            aligned_universe = universe.reindex(frame["open_time"].to_numpy()).fillna(0.0)
            for index in range(warmup, len(frame)):
                history_start = max(0, index - self.history_bars + 1)
                local_frame = frame.iloc[history_start : index + 1]
                local_universe = aligned_universe.iloc[history_start : index + 1]
                features = compute_features(
                    local_frame,
                    len(local_frame) - 1,
                    self.feature_config,
                    local_universe,
                    symbol,
                )
                row = frame.iloc[index]
                open_time = int(row["open_time"])
                event = _MarketEvent(
                    symbol=symbol,
                    open_time=open_time,
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    bar_number=int((open_time - global_start) // self.step_ms),
                    features=features,
                )
                events_by_time.setdefault(open_time, []).append(event)
        return events_by_time

    def _reset_risk_periods(self, timestamp: int) -> None:
        day_key = utc_day_key(timestamp)
        week_key = utc_week_key(timestamp)
        if self.current_day and day_key != self.current_day:
            self.risk_state.reset_daily()
        if self.current_week and week_key != self.current_week:
            self.risk_state.reset_weekly()
        self.current_day = day_key
        self.current_week = week_key

    def _apply_funding(self, timestamp: int, marks: dict[str, float]) -> None:
        while (
            self._funding_index < len(self._funding_events)
            and self._funding_events[self._funding_index][0] <= timestamp
        ):
            _, symbol, rate = self._funding_events[self._funding_index]
            self._funding_index += 1
            active = self.active.get(symbol)
            if active is None:
                continue
            price = marks.get(symbol, self.last_price.get(symbol, float(active.position.entry_price)))
            notional = _dec(price) * active.position.remaining_quantity
            accrue_funding(active.position, _dec(rate), notional)

    def _execute_pending(self, event: _MarketEvent) -> None:
        order = self.pending.pop(event.symbol, None)
        if order is None:
            return
        if order.kind == "ENTRY":
            if event.symbol not in self.active:
                self._open_position(event, order)
            return
        if event.symbol in self.active:
            self._close_active(
                event.symbol,
                _dec(event.open),
                event.open_time,
                order.reason or "signal_exit",
            )

    def _open_position(self, event: _MarketEvent, order: _PendingOrder) -> None:
        if order.side is None or order.stop_loss is None or order.take_profit is None:
            return
        entry = _dec(event.open)
        if order.side is Side.LONG and order.stop_loss >= entry:
            return
        if order.side is Side.SHORT and order.stop_loss <= entry:
            return

        win_rate, avg_win, avg_loss = _baseline_trade_stats()
        realized_volatility = _dec(
            max(
                event.features.garch_volatility,
                event.features.ewma_volatility,
                1e-4,
            )
        )
        atr = _dec(max(event.features.atr, 1e-9))
        sized = position_size(
            equity=_dec(self.equity),
            price=entry,
            atr=atr,
            realized_volatility=realized_volatility,
            win_rate=win_rate,
            avg_win_r=avg_win,
            avg_loss_r=avg_loss,
            config=self.risk_config,
            leverage=self.risk_config.max_leverage,
        )
        if sized.quantity <= Decimal("1e-9"):
            return
        position = open_position(
            event.symbol,
            order.side,
            entry,
            sized.quantity,
            leverage=self.risk_config.max_leverage,
            margin_mode=MarginMode.ISOLATED,
            initial_stop_price=order.stop_loss,
            slippage_model=self.slippage_model,
        )
        self.active[event.symbol] = _ActivePosition(
            position=position,
            take_profit=order.take_profit,
            entry_time=event.open_time,
        )
        self.last_price[event.symbol] = event.close

    def _close_active(
        self,
        symbol: str,
        mark_price: Decimal,
        timestamp: int,
        reason: str,
    ) -> None:
        active = self.active.pop(symbol, None)
        if active is None:
            return
        position = active.position
        result = close_position(
            position,
            mark_price,
            slippage_model=self.slippage_model,
        )
        funding = position.funding_accrued
        net = result.net_pnl + funding
        try:
            risk_amount = initial_risk(position)
        except ValueError:
            risk_amount = (abs(position.entry_price - mark_price) * position.quantity) or Decimal(1)
        trade_r = r_multiple(net, risk_amount)
        self.risk_state.record_trade(
            trade_r,
            self.current_bar_number,
            self.risk_config,
        )
        self.equity += float(net)
        self.last_price[symbol] = float(mark_price)
        self.trades.append(
            BacktestTrade(
                symbol=symbol,
                side=DataSide(position.side.value),
                entry_time=active.entry_time,
                exit_time=timestamp,
                entry_price=float(position.entry_price),
                exit_price=float(result.fill_exit_price),
                quantity=float(result.closed_quantity),
                gross_pnl=float(result.gross_pnl),
                fee=float(result.fee),
                slippage=float(result.slippage_cost),
                funding=float(funding),
                net_pnl=float(net),
                r_multiple=float(trade_r),
                reason=reason,
            )
        )
        if self.equity <= 0:
            self.risk_state.halted = True
            self.risk_state.halt_reason = "equity_exhausted"

    def _manage_with_bar(self, event: _MarketEvent) -> None:
        active = self.active.get(event.symbol)
        if active is None:
            return
        position = active.position
        stop = position.initial_stop_price
        if stop is None:
            return
        if position.side is Side.LONG:
            if event.open <= float(stop):
                self._close_active(event.symbol, _dec(event.open), event.open_time, "stop_gap")
            elif event.low <= float(stop):
                self._close_active(event.symbol, stop, event.open_time, "stop_loss")
            elif active.take_profit is not None and event.high >= float(active.take_profit):
                self._close_active(
                    event.symbol,
                    active.take_profit,
                    event.open_time,
                    "take_profit",
                )
        else:
            if event.open >= float(stop):
                self._close_active(event.symbol, _dec(event.open), event.open_time, "stop_gap")
            elif event.high >= float(stop):
                self._close_active(event.symbol, stop, event.open_time, "stop_loss")
            elif active.take_profit is not None and event.low <= float(active.take_profit):
                self._close_active(
                    event.symbol,
                    active.take_profit,
                    event.open_time,
                    "take_profit",
                )

    def _schedule(self, event: _MarketEvent, decision: Decision) -> None:
        active = self.active.get(event.symbol)
        if active is None:
            if decision.action in {Action.LONG, Action.SHORT}:
                if decision.stop_loss is None or decision.take_profit is None:
                    return
                self.pending[event.symbol] = _PendingOrder(
                    kind="ENTRY",
                    side=Side(decision.action.value),
                    stop_loss=_dec(decision.stop_loss),
                    take_profit=_dec(decision.take_profit),
                    reason=decision.reason,
                )
            else:
                self.pending.pop(event.symbol, None)
            return

        active_side = active.position.side
        if decision.action is Action.HALTED:
            self.pending[event.symbol] = _PendingOrder(
                kind="EXIT", reason=decision.reason or "risk_halt"
            )
        elif decision.action is Action.FLAT:
            self.pending[event.symbol] = _PendingOrder(
                kind="EXIT", reason=decision.reason or "signal_flat"
            )
        elif decision.action is Action.LONG and active_side is Side.SHORT or decision.action is Action.SHORT and active_side is Side.LONG:
            self.pending[event.symbol] = _PendingOrder(
                kind="EXIT", reason="opposite_signal"
            )
        else:
            self.pending.pop(event.symbol, None)

    def _close_all(self) -> None:
        for symbol, active in list(self.active.items()):
            mark = self.last_price.get(symbol, float(active.position.entry_price))
            self._close_active(
                symbol,
                _dec(mark),
                self.end_ms,
                "end_of_backtest",
            )

    def run(self) -> BacktestReport:
        events_by_time = self._prepare_events()
        for timestamp in sorted(events_by_time):
            self._reset_risk_periods(timestamp)
            events = sorted(events_by_time[timestamp], key=lambda event: event.symbol)
            self._apply_funding(
                timestamp,
                {event.symbol: event.open for event in events},
            )
            for event in events:
                self.current_bar_number = event.bar_number
                self._execute_pending(event)
                self._manage_with_bar(event)
                self.last_price[event.symbol] = event.close
                decision = decide(
                    event.features,
                    self.risk_state,
                    self.strategy_config,
                    self.risk_config,
                    bar_index=event.bar_number,
                )
                self._schedule(event, decision)
        self._close_all()
        return self._build_report()

    def _metrics(self, trades: list[BacktestTrade]) -> BacktestMetrics:
        net_pnl = sum(trade.net_pnl for trade in trades)
        gross_profit = sum(trade.net_pnl for trade in trades if trade.net_pnl > 0)
        gross_loss = sum(trade.net_pnl for trade in trades if trade.net_pnl < 0)
        wins = sum(1 for trade in trades if trade.net_pnl > 0)
        equity = self.initial_equity
        peak = equity
        max_drawdown_pct = 0.0
        cumulative_r = 0.0
        peak_r = 0.0
        max_drawdown_r = 0.0
        for trade in sorted(trades, key=lambda item: item.exit_time):
            equity += trade.net_pnl
            peak = max(peak, equity)
            if peak > 0:
                max_drawdown_pct = max(
                    max_drawdown_pct,
                    abs((equity - peak) / peak * 100.0),
                )
            cumulative_r += trade.r_multiple
            peak_r = max(peak_r, cumulative_r)
            max_drawdown_r = max(max_drawdown_r, peak_r - cumulative_r)
        profit_factor = None
        if gross_loss < 0:
            profit_factor = gross_profit / abs(gross_loss)
        return BacktestMetrics(
            net_pnl=round(net_pnl, 6),
            net_return_pct=round(net_pnl / self.initial_equity * 100.0, 4),
            total_trades=len(trades),
            win_rate_pct=round((wins / len(trades)) * 100.0, 4) if trades else 0.0,
            profit_factor=None if profit_factor is None else round(profit_factor, 4),
            max_drawdown_pct=round(max_drawdown_pct, 4),
            max_drawdown_r=round(max_drawdown_r, 4),
            total_fees=round(sum(trade.fee for trade in trades), 6),
            funding_net=round(sum(trade.funding for trade in trades), 6),
        )

    def _window(self, index: int, start_ms: int, end_ms: int) -> WindowSummary:
        trades = [
            trade
            for trade in self.trades
            if start_ms <= trade.exit_time < end_ms
        ]
        metrics = self._metrics(trades)
        label = (
            f"Window {index + 1} "
            f"({_date_label(start_ms)} to {_date_label(end_ms)})"
        )
        return WindowSummary(
            label=label,
            start_ms=start_ms,
            end_ms=end_ms,
            net_pnl=metrics.net_pnl,
            net_return_pct=metrics.net_return_pct,
            total_trades=metrics.total_trades,
            win_rate_pct=metrics.win_rate_pct,
            profit_factor=metrics.profit_factor,
            max_drawdown_pct=metrics.max_drawdown_pct,
            max_drawdown_r=metrics.max_drawdown_r,
            total_fees=metrics.total_fees,
            funding_net=metrics.funding_net,
            profitable=metrics.net_pnl > 0,
        )

    def _build_report(self) -> BacktestReport:
        report_end = self.end_ms
        window_ms = 30 * DAY_MS
        if report_end <= self.start_ms:
            report_end = self.start_ms + 3 * window_ms
        windows = [
            self._window(
                index,
                self.start_ms + index * window_ms,
                self.start_ms + (index + 1) * window_ms,
            )
            for index in range(3)
        ]
        return BacktestReport(
            generated_at_ms=self.generated_at_ms,
            start_ms=self.start_ms,
            end_ms=report_end,
            symbols=self.symbols,
            timeframe=self.timeframe,
            initial_equity=self.initial_equity,
            windows=windows,
            overall=self._metrics(self.trades),
            profitable_windows=sum(1 for window in windows if window.profitable),
            trades=self.trades,
        )


def simulate_backtest(
    candles_by_symbol: dict[str, list[Candle]],
    funding_by_symbol: dict[str, list[FundingRate]] | None = None,
    symbols: list[str] | None = None,
    timeframe: str = "15m",
    initial_equity: float = 1000.0,
    feature_config: FeatureConfig | None = None,
    strategy_config: StrategyConfig | None = None,
    risk_config: RiskConfig | None = None,
    slippage_model: SlippageModel | None = None,
    history_bars: int = 1200,
    start_ms: int | None = None,
    end_ms: int | None = None,
    generated_at_ms: int | None = None,
) -> BacktestReport:
    simulator = WalkForwardSimulator(
        candles_by_symbol=candles_by_symbol,
        funding_by_symbol=funding_by_symbol,
        symbols=symbols,
        timeframe=timeframe,
        initial_equity=initial_equity,
        feature_config=feature_config,
        strategy_config=strategy_config,
        risk_config=risk_config,
        slippage_model=slippage_model,
        history_bars=history_bars,
        start_ms=start_ms,
        end_ms=end_ms,
        generated_at_ms=generated_at_ms,
    )
    return simulator.run()


def _date_label(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC).strftime("%Y-%m-%d")


def _format_money(value: float) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


def _format_pct(value: float) -> str:
    return f"{value:+.2f}%"


def _format_factor(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}"


def render_markdown(report: BacktestReport) -> str:
    overall = report.overall
    lines = [
        "# ApexQuant Pro 90-Day Walk-Forward Report",
        "",
        f"- Generated: {_date_label(report.generated_at_ms)}",
        f"- Range: {_date_label(report.start_ms)} to {_date_label(report.end_ms)}",
        f"- Symbols: {', '.join(report.symbols)}",
        f"- Timeframe: {report.timeframe}",
        f"- Initial equity: {_format_money(report.initial_equity)}",
        "- Mode: shadow-paper backtest, 14 bps round-trip fees, dynamic slippage, funding, -3R/-6R kill switches",
        "",
        "## Overall",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Net PnL | {_format_money(overall.net_pnl)} |",
        f"| Net Return | {_format_pct(overall.net_return_pct)} |",
        f"| Total Trades | {overall.total_trades} |",
        f"| Win Rate | {overall.win_rate_pct:.2f}% |",
        f"| Profit Factor | {_format_factor(overall.profit_factor)} |",
        f"| Max Drawdown | {overall.max_drawdown_pct:.2f}% |",
        f"| Max Drawdown R | {overall.max_drawdown_r:.2f}R |",
        f"| Total Fees | {_format_money(overall.total_fees)} |",
        f"| Funding Net | {_format_money(overall.funding_net)} |",
        f"| Profitable Windows | {report.profitable_windows}/3 |",
        "",
        "## Per-Window Consistency",
        "",
        "| Window | Net PnL | Return | Trades | Win Rate | PF | Max DD | Max DD R | Fees | Funding |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for window in report.windows:
        lines.append(
            f"| {window.label} | {_format_money(window.net_pnl)} | {_format_pct(window.net_return_pct)} | {window.total_trades} | {window.win_rate_pct:.2f}% | {_format_factor(window.profit_factor)} | "
            f"{window.max_drawdown_pct:.2f}% | {window.max_drawdown_r:.2f}R | {_format_money(window.total_fees)} | {_format_money(window.funding_net)} |"
        )
    lines.extend(
        [
            "",
            "## Recent Trades",
            "",
            "| Symbol | Side | Entry | Exit | Net PnL | R | Reason |",
            "| --- | --- | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    for trade in report.trades[-20:]:
        lines.append(
            f"| {trade.symbol} | {trade.side.value} | {_date_label(trade.entry_time)} | {_date_label(trade.exit_time)} | {_format_money(trade.net_pnl)} | {trade.r_multiple:+.2f}R | {trade.reason} |"
        )
    lines.append("")
    return "\n".join(lines)


def write_report(report: BacktestReport, report_path: str | Path) -> Path:
    path = Path(report_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_markdown(report), encoding="utf-8")
    json_path = path.with_suffix(".json")
    json_path.write_text(
        json.dumps(report.model_dump(mode="json"), indent=2),
        encoding="utf-8",
    )
    return path


def load_market_data(
    storage: Storage,
    symbols: list[str],
    timeframe: str,
    start_ms: int,
    end_ms: int,
) -> tuple[dict[str, list[Candle]], dict[str, list[FundingRate]]]:
    candles = {
        symbol: storage.load_candles(symbol, timeframe, start_ms, end_ms)
        for symbol in symbols
    }
    funding = {
        symbol: storage.load_funding_rates(symbol, start_ms, end_ms)
        for symbol in symbols
    }
    return candles, funding


async def run_walk_forward_backtest(
    settings: Settings,
    days: int = 90,
    now_ms: int | None = None,
    report_path: str | Path | None = None,
    storage: Storage | None = None,
) -> BacktestReport:
    end_ms = int(time.time() * 1000) if now_ms is None else now_ms
    start_ms = end_ms - days * DAY_MS
    owns_storage = storage is None
    db = storage or Storage(settings.database_path)
    try:
        feed = BinanceFuturesFeed(
            base_url=settings.binance_base_url,
            ws_url=settings.binance_ws_url,
            timeout_seconds=settings.request_timeout_seconds,
            storage=db,
        )
        async with feed:
            await feed.download_history(
                settings.symbols,
                settings.timeframe,
                days,
                db,
                now_ms=end_ms,
            )
        candles, funding = load_market_data(
            db,
            settings.symbols,
            settings.timeframe,
            start_ms,
            end_ms,
        )
    finally:
        if owns_storage:
            db.close()

    report = simulate_backtest(
        candles_by_symbol=candles,
        funding_by_symbol=funding,
        symbols=settings.symbols,
        timeframe=settings.timeframe,
        initial_equity=settings.initial_equity,
        history_bars=settings.history_bars,
        start_ms=start_ms,
        end_ms=end_ms,
        generated_at_ms=end_ms,
    )
    write_report(report, report_path or settings.report_path)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Run ApexQuant 90-day walk-forward backtest")
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()
    settings = Settings()
    report = asyncio.run(
        run_walk_forward_backtest(
            settings,
            days=args.days,
            report_path=args.output,
        )
    )
    print(render_markdown(report))
    print(f"Report saved to {args.output or settings.report_path}")


if __name__ == "__main__":
    main()
