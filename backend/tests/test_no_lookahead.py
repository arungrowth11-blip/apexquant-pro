import numpy as np
import pandas as pd

from backend.engine.features import FeatureConfig, compute_features
from backend.engine.risk import RiskConfig, RiskState
from backend.engine.strategy import StrategyConfig, decide


def _deterministic_frame(size: int = 160) -> pd.DataFrame:
    index = np.arange(size, dtype=float)
    close = 100.0 + 0.05 * index + 2.0 * np.sin(index / 6.0) + 0.5 * np.cos(index / 2.0)
    open_price = np.concatenate(([close[0]], close[:-1])) + 0.1 * np.sin(index)
    high = np.maximum(open_price, close) + 0.4 + 0.1 * np.abs(np.sin(index / 3.0))
    low = np.minimum(open_price, close) - 0.4 - 0.1 * np.abs(np.cos(index / 4.0))
    volume = 1000.0 + 50.0 * (index % 11.0) + 25.0 * np.sin(index / 5.0)
    return pd.DataFrame(
        {"open": open_price, "high": high, "low": low, "close": close, "volume": volume}
    )


def _deterministic_universe(frame: pd.DataFrame) -> pd.DataFrame:
    index = np.arange(len(frame), dtype=float)
    return pd.DataFrame(
        {
            "BTC": frame["close"].pct_change().fillna(0.0).to_numpy(),
            "ETH": 0.01 * np.sin(index / 9.0) + 0.0005,
        },
        index=frame.index,
    )


def _assert_same(left: object, right: object) -> None:
    if isinstance(left, dict):
        assert isinstance(right, dict)
        assert left.keys() == right.keys()
        for key in left:
            _assert_same(left[key], right[key])
    elif isinstance(left, float):
        assert isinstance(right, float)
        assert abs(left - right) <= 1e-12
    else:
        assert left == right


def test_features_and_signal_at_bar_t_ignore_future_bars():
    frame = _deterministic_frame()
    universe = _deterministic_universe(frame)
    feature_config = FeatureConfig()
    strategy_config = StrategyConfig()
    risk_config = RiskConfig()
    bar = 100

    before_features = compute_features(
        frame.iloc[: bar + 1],
        bar,
        feature_config,
        universe.iloc[: bar + 1],
        "BTC",
    )
    before_decision = decide(
        before_features,
        RiskState(),
        strategy_config,
        risk_config,
    )

    modified_frame = frame.copy()
    modified_frame.iloc[bar + 1 : bar + 21] = 9999.0
    modified_universe = universe.copy()
    modified_universe.iloc[bar + 1 : bar + 21] = -9999.0

    after_features = compute_features(
        modified_frame,
        bar,
        feature_config,
        modified_universe,
        "BTC",
    )
    after_decision = decide(
        after_features,
        RiskState(),
        strategy_config,
        risk_config,
    )

    _assert_same(before_features.model_dump(), after_features.model_dump())
    _assert_same(before_decision.model_dump(), after_decision.model_dump())
