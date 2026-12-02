from enum import Enum

from pydantic import BaseModel, Field, field_validator

from .risk import RiskConfig, RiskState


class Action(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"
    FLAT = "FLAT"
    HALTED = "HALTED"


class FeatureWeights(BaseModel):
    ofi: float = 0.35
    volume_delta: float = 0.25
    spread: float = 0.20
    hrp: float = 0.20


class StrategyConfig(BaseModel):
    long_threshold: float = 0.10
    short_threshold: float = -0.10
    max_volatility_regime: float = 2.5
    min_hurst: float = 0.40
    stop_atr_multiple: float = 1.5
    take_profit_atr_multiple: float = 3.0
    max_stop_distance_pct: float = 0.05
    weights: FeatureWeights = Field(default_factory=FeatureWeights)

    @field_validator("stop_atr_multiple", "take_profit_atr_multiple", "max_stop_distance_pct")
    @classmethod
    def positive(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("strategy distances and multiples must be positive")
        return value

    @field_validator("short_threshold")
    @classmethod
    def ordered_thresholds(cls, value: float, info) -> float:
        long_threshold = info.data.get("long_threshold")
        if long_threshold is not None and value >= long_threshold:
            raise ValueError("short_threshold must be below long_threshold")
        return value


class Decision(BaseModel):
    bar_index: int
    action: Action
    alpha_score: float
    regime_ok: bool
    stop_loss: float | None
    take_profit: float | None
    reason: str


def alpha_score(features, config: StrategyConfig) -> float:
    weights = config.weights
    raw = (
        weights.ofi * features.ofi
        + weights.volume_delta * features.volume_delta_z
        - weights.spread * features.spread_z
        + weights.hrp * (features.hrp_weight - 0.5)
    )
    return max(-1.0, min(1.0, raw))


def decide(
    features,
    risk_state: RiskState,
    config: StrategyConfig | None = None,
    risk_config: RiskConfig | None = None,
    bar_index: int | None = None,
) -> Decision:
    strategy = config or StrategyConfig()
    risk = risk_config or RiskConfig()
    bar = features.bar_index if bar_index is None else bar_index

    allowed, reason = risk_state.can_trade(bar, risk)
    if not allowed:
        return Decision(
            bar_index=bar,
            action=Action.HALTED,
            alpha_score=alpha_score(features, strategy),
            regime_ok=False,
            stop_loss=None,
            take_profit=None,
            reason=reason,
        )

    score = alpha_score(features, strategy)
    volatility_ok = features.volatility_regime <= strategy.max_volatility_regime
    trend_ok = features.hurst >= strategy.min_hurst
    regime_ok = volatility_ok and trend_ok

    if not regime_ok:
        action = Action.FLAT
        reason = "regime_filter_rejected"
    elif score >= strategy.long_threshold:
        action = Action.LONG
        reason = "alpha_long"
    elif score <= strategy.short_threshold:
        action = Action.SHORT
        reason = "alpha_short"
    else:
        action = Action.FLAT
        reason = "alpha_neutral"

    if action not in {Action.LONG, Action.SHORT}:
        return Decision(
            bar_index=bar,
            action=action,
            alpha_score=score,
            regime_ok=regime_ok,
            stop_loss=None,
            take_profit=None,
            reason=reason,
        )

    if features.close <= 0 or features.atr <= 0:
        return Decision(
            bar_index=bar,
            action=Action.FLAT,
            alpha_score=score,
            regime_ok=regime_ok,
            stop_loss=None,
            take_profit=None,
            reason="invalid_price_or_atr",
        )

    stop_distance = min(
        features.atr * strategy.stop_atr_multiple,
        features.close * strategy.max_stop_distance_pct,
    )
    if stop_distance <= 0:
        return Decision(
            bar_index=bar,
            action=Action.FLAT,
            alpha_score=score,
            regime_ok=regime_ok,
            stop_loss=None,
            take_profit=None,
            reason="invalid_stop_distance",
        )

    reward_distance = stop_distance * strategy.take_profit_atr_multiple / strategy.stop_atr_multiple
    if action is Action.LONG:
        stop_loss = features.close - stop_distance
        take_profit = features.close + reward_distance
    else:
        stop_loss = features.close + stop_distance
        take_profit = features.close - reward_distance
    if take_profit <= 0:
        return Decision(
            bar_index=bar,
            action=Action.FLAT,
            alpha_score=score,
            regime_ok=regime_ok,
            stop_loss=None,
            take_profit=None,
            reason="invalid_take_profit",
        )

    return Decision(
        bar_index=bar,
        action=action,
        alpha_score=score,
        regime_ok=regime_ok,
        stop_loss=stop_loss,
        take_profit=take_profit,
        reason=reason,
    )
