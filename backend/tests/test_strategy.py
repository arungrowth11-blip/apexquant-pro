import math

import numpy as np
import pandas as pd

from backend.engine.features import FeatureConfig, compute_features
from backend.engine.risk import RiskConfig, RiskState
from backend.engine.strategy import Action, StrategyConfig, decide


def _deterministic_frame(size: int = 140) -> pd.DataFrame:
    index = np.arange(size, dtype=float)
    close = 100.0 + 0.08 * index + 1.5 * np.sin(index / 5.0)
    open_price = np.concatenate(([close[0]], close[:-1])) - 0.05 * np.cos(index / 4.0)
    high = np.maximum(open_price, close) + 0.3 + 0.1 * np.abs(np.sin(index / 7.0))
    low = np.minimum(open_price, close) - 0.3 - 0.1 * np.abs(np.cos(index / 6.0))
    volume = 800.0 + 40.0 * (index % 17.0)
    return pd.DataFrame(
        {"open": open_price, "high": high, "low": low, "close": close, "volume": volume}
    )


def test_bar_by_bar_simulation_is_deterministic_and_risk_bounded():
    frame = _deterministic_frame()
    feature_config = FeatureConfig()
    strategy_config = StrategyConfig()
    risk_config = RiskConfig()
    risk_state = RiskState()

    decisions = []
    for bar in range(60, len(frame)):
        features = compute_features(frame, bar, feature_config)
        assert all(
            math.isfinite(value)
            for key, value in features.model_dump().items()
            if key != "bar_index"
        )
        decision = decide(features, risk_state, strategy_config, risk_config)
        decisions.append(decision)
        assert decision.action in set(Action)

        if decision.action in {Action.LONG, Action.SHORT}:
            assert decision.stop_loss is not None
            assert decision.take_profit is not None
            stop_distance = abs(features.close - decision.stop_loss)
            assert stop_distance <= features.close * strategy_config.max_stop_distance_pct + 1e-12
            reward_distance = abs(decision.take_profit - features.close)
            assert reward_distance > 0
        else:
            assert decision.stop_loss is None
            assert decision.take_profit is None

    replay = [
        decide(
            compute_features(frame, bar, feature_config),
            RiskState(),
            strategy_config,
            risk_config,
        )
        for bar in range(60, len(frame))
    ]
    assert [decision.model_dump() for decision in decisions] == [
        decision.model_dump() for decision in replay
    ]


def test_halted_risk_state_overrides_alpha_decision():
    frame = _deterministic_frame()
    features = compute_features(frame, 100)
    state = RiskState(halted=True, halt_reason="daily_drawdown_limit")

    decision = decide(features, state)

    assert decision.action is Action.HALTED
    assert decision.reason == "daily_drawdown_limit"
    assert decision.stop_loss is None
    assert decision.take_profit is None
