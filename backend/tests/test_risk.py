from decimal import Decimal

from backend.engine.risk import (
    RiskConfig,
    RiskState,
    fractional_kelly_fraction,
    position_size,
    volatility_scalar,
)


def test_daily_three_r_kill_switch_halts_trading():
    config = RiskConfig()
    state = RiskState()

    for bar in range(3):
        state.record_trade(Decimal(-1), bar, config)

    assert state.daily_r == Decimal(-3)
    assert state.halted is True
    assert state.halt_reason == "daily_drawdown_limit"
    assert state.can_trade(3, config) == (False, "daily_drawdown_limit")

    state.reset_daily()
    assert state.daily_r == Decimal(0)
    assert state.halted is False
    assert state.can_trade(3, config) == (True, "OK")


def test_weekly_six_r_kill_switch_halts_trading():
    config = RiskConfig(daily_limit_r=Decimal(-99))
    state = RiskState()

    for bar in range(6):
        state.record_trade(Decimal(-1), bar, config)
        state.reset_daily()

    assert state.weekly_r == Decimal(-6)
    assert state.halted is True
    assert state.halt_reason == "weekly_drawdown_limit"
    assert state.can_trade(6, config)[0] is False

    state.reset_weekly()
    assert state.weekly_r == Decimal(0)
    assert state.halted is False
    assert state.can_trade(100, config) == (True, "OK")


def test_consecutive_loss_cooldown_expires_by_bar_index():
    config = RiskConfig(
        daily_limit_r=Decimal(-99),
        weekly_limit_r=Decimal(-99),
        cooldown_trades=2,
        cooldown_bars=5,
    )
    state = RiskState()

    state.record_trade(Decimal(-1), 0, config)
    state.record_trade(Decimal(-1), 1, config)

    assert state.can_trade(2, config) == (False, "consecutive_loss_cooldown")
    assert state.can_trade(5, config) == (False, "consecutive_loss_cooldown")
    assert state.can_trade(6, config) == (True, "OK")


def test_fractional_kelly_is_bounded():
    assert fractional_kelly_fraction(Decimal("0.8"), Decimal(2)) == Decimal("0.25")
    assert fractional_kelly_fraction(Decimal("0.5"), Decimal(2)) == Decimal("0.25")
    assert fractional_kelly_fraction(Decimal("0.3"), Decimal(1)) == Decimal(0)


def test_volatility_targeted_position_size_is_capped():
    config = RiskConfig()
    size = position_size(
        equity=Decimal(100000),
        price=Decimal(100),
        atr=Decimal(2),
        realized_volatility=Decimal("0.20"),
        win_rate=Decimal("0.99"),
        avg_win_r=Decimal(100),
        avg_loss_r=Decimal(1),
        config=config,
        leverage=Decimal(10),
    )

    assert volatility_scalar(Decimal("0.20"), config) == Decimal(1)
    assert size.kelly_fraction == config.kelly_cap
    assert size.risk_fraction == config.max_risk_fraction
    assert size.quantity == Decimal(250)
    assert size.notional == Decimal(25000)
    assert size.notional_capped is False
