from decimal import Decimal

from pydantic import BaseModel, Field, model_validator


def _clamp(value: Decimal, lower: Decimal, upper: Decimal) -> Decimal:
    return max(lower, min(value, upper))


class RiskConfig(BaseModel):
    target_volatility: Decimal = Field(default=Decimal("0.20"), gt=0)
    max_risk_fraction: Decimal = Field(default=Decimal("0.01"), gt=0)
    kelly_cap: Decimal = Field(default=Decimal("0.25"), gt=0)
    max_notional_fraction: Decimal = Field(default=Decimal("0.20"), gt=0)
    max_leverage: Decimal = Field(default=Decimal(3), ge=1)
    min_vol_scalar: Decimal = Field(default=Decimal("0.20"), gt=0)
    max_vol_scalar: Decimal = Field(default=Decimal("1.40"), gt=0)
    atr_multiple: Decimal = Field(default=Decimal(2), gt=0)
    daily_limit_r: Decimal = Field(default=Decimal(-3), lt=0)
    weekly_limit_r: Decimal = Field(default=Decimal(-6), lt=0)
    cooldown_trades: int = Field(default=3, ge=1)
    cooldown_bars: int = Field(default=24, ge=1)

    @model_validator(mode="after")
    def validate_scalars(self) -> "RiskConfig":
        if self.min_vol_scalar > self.max_vol_scalar:
            raise ValueError("min_vol_scalar cannot exceed max_vol_scalar")
        if self.max_risk_fraction > self.kelly_cap:
            raise ValueError("max_risk_fraction cannot exceed kelly_cap")
        return self


class PositionSize(BaseModel):
    quantity: Decimal
    notional: Decimal
    risk_amount: Decimal
    risk_fraction: Decimal
    kelly_fraction: Decimal
    volatility_scalar: Decimal
    notional_capped: bool


class RiskState(BaseModel):
    daily_r: Decimal = Decimal(0)
    weekly_r: Decimal = Decimal(0)
    consecutive_losses: int = 0
    cooldown_until_bar: int = -1
    halted: bool = False
    halt_reason: str = ""

    def record_trade(self, result_r: Decimal, bar_index: int, config: RiskConfig) -> None:
        self.daily_r += result_r
        self.weekly_r += result_r
        if result_r < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0

        if self.daily_r <= config.daily_limit_r:
            self.halted = True
            self.halt_reason = "daily_drawdown_limit"
        elif self.weekly_r <= config.weekly_limit_r:
            self.halted = True
            self.halt_reason = "weekly_drawdown_limit"
        elif self.consecutive_losses >= config.cooldown_trades:
            self.cooldown_until_bar = bar_index + config.cooldown_bars

    def can_trade(self, bar_index: int, config: RiskConfig) -> tuple[bool, str]:
        if self.halted:
            return False, self.halt_reason
        if bar_index < self.cooldown_until_bar:
            return False, "consecutive_loss_cooldown"
        return True, "OK"

    def reset_daily(self) -> None:
        self.daily_r = Decimal(0)
        if self.halt_reason == "daily_drawdown_limit":
            self.halted = False
            self.halt_reason = ""

    def reset_weekly(self) -> None:
        self.weekly_r = Decimal(0)
        if self.halt_reason == "weekly_drawdown_limit":
            self.halted = False
            self.halt_reason = ""


def fractional_kelly_fraction(
    win_rate: Decimal,
    avg_win_r: Decimal,
    avg_loss_r: Decimal = Decimal(1),
    cap: Decimal = Decimal("0.25"),
) -> Decimal:
    if not Decimal(0) <= win_rate <= Decimal(1):
        raise ValueError("win_rate must be in [0, 1]")
    if avg_win_r <= 0 or avg_loss_r <= 0 or cap <= 0:
        raise ValueError("avg_win_r, avg_loss_r, and cap must be positive")
    payoff = avg_win_r / avg_loss_r
    full_kelly = (win_rate * payoff - (Decimal(1) - win_rate)) / payoff
    return _clamp(full_kelly, Decimal(0), cap)


def volatility_scalar(realized_volatility: Decimal, config: RiskConfig) -> Decimal:
    if realized_volatility <= 0:
        raise ValueError("realized_volatility must be positive")
    return _clamp(
        config.target_volatility / realized_volatility,
        config.min_vol_scalar,
        config.max_vol_scalar,
    )


def position_size(
    equity: Decimal,
    price: Decimal,
    atr: Decimal,
    realized_volatility: Decimal,
    win_rate: Decimal,
    avg_win_r: Decimal,
    avg_loss_r: Decimal,
    config: RiskConfig,
    leverage: Decimal | None = None,
) -> PositionSize:
    if equity <= 0 or price <= 0 or atr <= 0:
        raise ValueError("equity, price, and atr must be positive")

    kelly_fraction = fractional_kelly_fraction(win_rate, avg_win_r, avg_loss_r, config.kelly_cap)
    risk_fraction = min(kelly_fraction, config.max_risk_fraction)
    scalar = volatility_scalar(realized_volatility, config)
    adjusted_risk_fraction = risk_fraction * scalar
    risk_amount = equity * adjusted_risk_fraction
    stop_distance = atr * config.atr_multiple
    unconstrained_quantity = risk_amount / stop_distance

    effective_leverage = config.max_leverage if leverage is None else min(leverage, config.max_leverage)
    notional_cap = equity * config.max_notional_fraction * effective_leverage
    capped_quantity = notional_cap / price
    quantity = min(unconstrained_quantity, capped_quantity)
    notional = quantity * price
    return PositionSize(
        quantity=quantity,
        notional=notional,
        risk_amount=risk_amount,
        risk_fraction=adjusted_risk_fraction,
        kelly_fraction=kelly_fraction,
        volatility_scalar=scalar,
        notional_capped=capped_quantity < unconstrained_quantity,
    )
