import asyncio
import math
from decimal import Decimal

import pytest
from pydantic import ValidationError

from backend.backtest.walk_forward import (
    _baseline_trade_stats,
    simulate_backtest,
    write_report,
)
from backend.data.binance_feed import interval_ms
from backend.data.config import Settings
from backend.data.models import (
    BotState,
    BotStatus,
    Candle,
    FundingRate,
    ShadowPosition,
    Side,
)
from backend.data.storage import Storage, utc_day_key, utc_week_key
from backend.data.telegram_bot import TelegramBot, TelegramCallbacks
from backend.engine.risk import fractional_kelly_fraction
from backend.engine.strategy import StrategyConfig
from backend.runner import ShadowPaperRunner


def test_sqlite_wal_state_persists_across_reinstantiation(tmp_path):
    path = tmp_path / "apexquant.db"
    now_ms = 1_700_000_000_000
    storage = Storage(path)
    assert storage.journal_mode() == "wal"

    state = BotState(
        status=BotStatus.PAUSED,
        daily_r=Decimal("-1.5"),
        weekly_r=Decimal("-2.25"),
        day_key=utc_day_key(now_ms),
        week_key=utc_week_key(now_ms),
        updated_at=now_ms,
    )
    storage.save_bot_state(state)
    storage.add_r_multiple("daily", state.day_key, Decimal("-1.5"))
    storage.add_r_multiple("daily", state.day_key, Decimal("-0.25"))
    position_id = storage.insert_position(
        ShadowPosition(
            symbol="BTCUSDT",
            side=Side.LONG,
            entry_price=Decimal(100),
            quantity=Decimal(1),
            remaining_quantity=Decimal(1),
            opened_at=now_ms,
        )
    )
    assert position_id > 0
    storage.close()

    reopened = Storage(path)
    try:
        loaded = reopened.load_bot_state()
        assert loaded.status is BotStatus.PAUSED
        assert loaded.daily_r == Decimal("-1.5")
        assert loaded.weekly_r == Decimal("-2.25")
        assert reopened.get_r_multiple("daily", state.day_key) == Decimal("-1.75")
        positions = reopened.list_open_positions("BTCUSDT")
        assert len(positions) == 1
        assert positions[0].entry_price == Decimal(100)
        assert reopened.journal_mode() == "wal"
    finally:
        reopened.close()


def test_telegram_rejects_unauthorized_chat_and_kill_transitions(tmp_path):
    storage = Storage(tmp_path / "telegram.db")
    closed_at: list[int] = []

    async def close_positions(timestamp: int) -> None:
        closed_at.append(timestamp)

    bot = TelegramBot(
        token="",
        admin_chat_id=42,
        storage=storage,
        callbacks=TelegramCallbacks(close_positions=close_positions),
    )
    unauthorized = asyncio.run(
        bot.handle_update(
            {"message": {"chat": {"id": 99}, "text": "/kill"}},
            now_ms=1000,
        )
    )
    assert unauthorized is None
    assert storage.load_bot_state().status is BotStatus.RUNNING
    assert closed_at == []

    authorized = asyncio.run(
        bot.handle_update(
            {"message": {"chat": {"id": 42}, "text": "/kill"}},
            now_ms=2000,
        )
    )
    assert authorized is not None
    assert "KILL" in authorized
    assert storage.load_bot_state().status is BotStatus.KILLED
    assert closed_at == [2000]
    storage.close()


def test_synthetic_multi_bar_backtest_runner_executes(tmp_path):
    step = interval_ms("15m")
    start = 1_700_000_000_000
    candles = []
    for index in range(420):
        close = 100.0 + 0.05 * index + 1.5 * math.sin(index / 8.0)
        candles.append(
            Candle(
                symbol="BTCUSDT",
                timeframe="15m",
                open_time=start + index * step,
                open=close - 0.2,
                high=close + 0.8,
                low=close - 0.8,
                close=close,
                volume=1000.0 + 15.0 * (index % 9),
                close_time=start + index * step + step - 1,
            )
        )
    funding = [
        FundingRate(
            symbol="BTCUSDT",
            funding_time=start + index * 8 * 60 * 60 * 1000,
            funding_rate=0.0001,
            mark_price=100.0,
        )
        for index in range(12)
    ]
    report = simulate_backtest(
        candles_by_symbol={"BTCUSDT": candles},
        funding_by_symbol={"BTCUSDT": funding},
        symbols=["BTCUSDT"],
        timeframe="15m",
        initial_equity=1000.0,
        strategy_config=StrategyConfig(
            long_threshold=-10.0,
            short_threshold=-20.0,
            min_hurst=0.0,
            max_volatility_regime=100.0,
        ),
        history_bars=200,
        start_ms=start,
        end_ms=start + 420 * step,
        generated_at_ms=start + 420 * step,
    )
    assert report.overall.total_trades > 0
    assert math.isfinite(report.overall.net_pnl)
    path = write_report(report, tmp_path / "latest_backtest_report.md")
    assert path.exists()
    assert path.with_suffix(".json").exists()
    assert "Per-Window Consistency" in path.read_text(encoding="utf-8")


def test_backtest_sizing_stats_keep_positive_kelly():
    win_rate, avg_win, avg_loss = _baseline_trade_stats()
    assert fractional_kelly_fraction(win_rate, avg_win, avg_loss) > 0


def test_shadow_runner_opens_and_closes_paper_position_offline(tmp_path):
    step = interval_ms("15m")
    start = 1_700_000_000_000
    candles = []
    for index in range(220):
        close = 100.0 + 0.05 * index
        candles.append(
            Candle(
                symbol="BTCUSDT",
                timeframe="15m",
                open_time=start + index * step,
                open=close - 0.1,
                high=close + 0.5,
                low=close - 0.5,
                close=close,
                volume=1000.0,
                close_time=start + index * step + step - 1,
            )
        )
    settings = Settings(
        _env_file=None,
        symbols=["BTCUSDT"],
        database_path=tmp_path / "runner.db",
        report_path=tmp_path / "report.md",
        history_bars=200,
    )
    runner = ShadowPaperRunner(
        settings,
        strategy_config=StrategyConfig(
            long_threshold=-10.0,
            short_threshold=-20.0,
            min_hurst=0.0,
            max_volatility_regime=100.0,
        ),
    )
    runner.storage.upsert_candles(candles)
    asyncio.run(runner.on_closed_candle(candles[-1]))
    positions = runner.storage.list_open_positions("BTCUSDT")
    assert len(positions) == 1

    asyncio.run(runner.close_all_positions(candles[-1].close_time))
    assert runner.storage.list_open_positions("BTCUSDT") == []
    assert len(runner.storage.list_closed_trades()) == 1
    runner.storage.close()


def test_shadow_paper_mode_is_hard_locked():
    settings = Settings(
        _env_file=None,
        symbols="btcusdt, ethusdt",
        shadow_paper_mode=True,
    )
    assert settings.symbols == ["BTCUSDT", "ETHUSDT"]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, shadow_paper_mode=False)
