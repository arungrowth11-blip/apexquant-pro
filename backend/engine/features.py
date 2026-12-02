import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, model_validator

_REQUIRED_COLUMNS = {"open", "high", "low", "close", "volume"}


class FeatureConfig(BaseModel):
    ofi_window: int = Field(default=20, ge=2)
    atr_period: int = Field(default=14, ge=2)
    ewma_vol_span: int = Field(default=20, ge=2)
    garch_omega: float = Field(default=1e-6, gt=0)
    garch_alpha: float = Field(default=0.10, ge=0)
    garch_beta: float = Field(default=0.85, ge=0)
    annualization: int = Field(default=365, gt=0)
    hedge_window: int = Field(default=60, ge=2)
    zscore_window: int = Field(default=20, ge=2)
    hurst_window: int = Field(default=60, ge=3)
    hrp_min_periods: int = Field(default=20, ge=2)
    epsilon: float = Field(default=1e-12, gt=0)

    @model_validator(mode="after")
    def validate_garch(self) -> "FeatureConfig":
        if self.garch_alpha + self.garch_beta >= 1:
            raise ValueError("garch_alpha + garch_beta must be below 1")
        return self


class FeatureSet(BaseModel):
    bar_index: int
    close: float
    atr: float
    ofi: float
    volume_delta_z: float
    ewma_volatility: float
    garch_volatility: float
    volatility_regime: float
    spread_z: float
    hedge_ratio: float
    hurst: float
    hrp_weight: float


def _safe_float(value: object, default: float = 0.0) -> float:
    number = float(value)
    return number if np.isfinite(number) else default


def _validate_frame(frame: pd.DataFrame) -> None:
    missing = _REQUIRED_COLUMNS.difference(frame.columns)
    if missing:
        raise ValueError(f"OHLCV frame is missing columns: {sorted(missing)}")


def wilder_atr(frame: pd.DataFrame, period: int) -> pd.Series:
    previous_close = frame["close"].shift(1)
    true_range = pd.concat(
        [
            frame["high"] - frame["low"],
            (frame["high"] - previous_close).abs(),
            (frame["low"] - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return true_range.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def ewma_volatility(returns: pd.Series, span: int) -> pd.Series:
    return returns.ewm(span=span, adjust=False, min_periods=2).std(bias=False)


def garch_volatility(returns: pd.Series, config: FeatureConfig) -> pd.Series:
    values = returns.to_numpy(dtype=float)
    unconditional = config.garch_omega / (1 - config.garch_alpha - config.garch_beta)
    variances = np.empty(len(values), dtype=float)
    previous_variance = unconditional
    previous_return = 0.0
    for position, current_return in enumerate(values):
        current_variance = (
            config.garch_omega
            + config.garch_alpha * previous_return * previous_return
            + config.garch_beta * previous_variance
        )
        variances[position] = current_variance
        previous_variance = current_variance
        previous_return = current_return
    return pd.Series(np.sqrt(variances * config.annualization), index=returns.index)


def volume_flow_features(
    frame: pd.DataFrame,
    window: int,
    epsilon: float,
) -> tuple[float, float]:
    signed_volume = np.where(
        frame["close"].to_numpy() >= frame["open"].to_numpy(),
        frame["volume"].to_numpy(),
        -frame["volume"].to_numpy(),
    )
    signed = pd.Series(signed_volume, index=frame.index)
    volume_sum = frame["volume"].rolling(window, min_periods=1).sum()
    ofi = signed.rolling(window, min_periods=1).sum() / (volume_sum + epsilon)
    rolling_mean = signed.rolling(window, min_periods=1).mean()
    rolling_std = signed.rolling(window, min_periods=2).std(ddof=0)
    delta_z = (signed.iloc[-1] - rolling_mean.iloc[-1]) / (rolling_std.iloc[-1] + epsilon)
    return _safe_float(ofi.iloc[-1]), _safe_float(delta_z)


def cointegration_features(
    dependent: pd.Series,
    independent: pd.Series,
    hedge_window: int,
    zscore_window: int,
    epsilon: float,
) -> tuple[float, float]:
    covariance = dependent.rolling(hedge_window, min_periods=hedge_window).cov(independent)
    variance = independent.rolling(hedge_window, min_periods=hedge_window).var()
    hedge_ratio = (covariance / (variance + epsilon)).ffill().fillna(0.0)
    spread = dependent - hedge_ratio * independent
    spread_mean = spread.rolling(zscore_window, min_periods=zscore_window).mean()
    spread_std = spread.rolling(zscore_window, min_periods=zscore_window).std(ddof=0)
    spread_z = (spread.iloc[-1] - spread_mean.iloc[-1]) / (spread_std.iloc[-1] + epsilon)
    return _safe_float(hedge_ratio.iloc[-1]), _safe_float(spread_z)


def hurst_exponent(series: pd.Series, window: int) -> float:
    values = series.iloc[-window:].to_numpy(dtype=float)
    if len(values) < 3:
        return 0.5
    log_prices = np.log(np.maximum(values, 1e-12))
    lag_one = np.diff(log_prices)
    if len(lag_one) < 2:
        return 0.5
    lag_two = lag_one[:-1] + lag_one[1:]
    variance_one = float(np.var(lag_one))
    variance_two = float(np.var(lag_two))
    if variance_one <= 1e-18 or variance_two <= 1e-18:
        return 0.5
    ratio = variance_two / variance_one
    if ratio <= 0:
        return 0.5
    exponent = np.log(ratio) / (2 * np.log(2))
    return float(np.clip(exponent, 0.0, 1.0))


def _cluster_variance(items: tuple[int, ...], covariance: np.ndarray, epsilon: float) -> float:
    submatrix = covariance[np.ix_(items, items)]
    inverse_variance = 1.0 / np.maximum(np.diag(submatrix), epsilon)
    inverse_variance /= inverse_variance.sum()
    variance = float(inverse_variance @ submatrix @ inverse_variance)
    return max(variance, epsilon)


def _minimum_cluster_distance(
    left: dict,
    right: dict,
    distance: np.ndarray,
) -> float:
    return min(
        float(distance[i, j])
        for i in left["items"]
        for j in right["items"]
    )


def _quasi_order(cluster: dict) -> list[int]:
    if "left" not in cluster:
        return [cluster["items"][0]]
    return _quasi_order(cluster["left"]) + _quasi_order(cluster["right"])


def _recursive_bisection(
    items: tuple[int, ...],
    ordered: list[int],
    weights: np.ndarray,
    covariance: np.ndarray,
    epsilon: float,
) -> None:
    if len(items) <= 1:
        return
    split = len(ordered) // 2
    left_order = ordered[:split]
    right_order = ordered[split:]
    left_items = tuple(item for item in items if item in set(left_order))
    right_items = tuple(item for item in items if item in set(right_order))
    if not left_items or not right_items:
        return
    left_variance = _cluster_variance(left_items, covariance, epsilon)
    right_variance = _cluster_variance(right_items, covariance, epsilon)
    total = left_variance + right_variance
    alpha = 0.5 if total <= epsilon else right_variance / total
    for item in left_items:
        weights[item] *= alpha
    for item in right_items:
        weights[item] *= 1.0 - alpha
    _recursive_bisection(left_items, left_order, weights, covariance, epsilon)
    _recursive_bisection(right_items, right_order, weights, covariance, epsilon)


def hrp_weights(returns: pd.DataFrame, min_periods: int, epsilon: float) -> pd.Series:
    columns = list(returns.columns)
    if not columns:
        return pd.Series(dtype=float)
    if len(columns) == 1:
        return pd.Series([1.0], index=columns)

    correlation = returns.corr(min_periods=min_periods).to_numpy(dtype=float)
    covariance = returns.cov(min_periods=min_periods).to_numpy(dtype=float)
    correlation = np.nan_to_num(correlation, nan=0.0)
    covariance = np.nan_to_num(covariance, nan=0.0)
    distance = np.sqrt(np.clip((1.0 - correlation) / 2.0, 0.0, 1.0))
    np.fill_diagonal(distance, 0.0)

    clusters = [
        {"items": (index,), "height": 0.0}
        for index in range(len(columns))
    ]
    while len(clusters) > 1:
        best = None
        for left_index in range(len(clusters)):
            for right_index in range(left_index + 1, len(clusters)):
                candidate = _minimum_cluster_distance(
                    clusters[left_index],
                    clusters[right_index],
                    distance,
                )
                if best is None or candidate < best[0]:
                    best = (candidate, left_index, right_index)
        _, left_index, right_index = best
        left = clusters[left_index]
        right = clusters[right_index]
        merged = {
            "items": tuple(sorted(left["items"] + right["items"])),
            "left": left,
            "right": right,
            "height": best[0],
        }
        clusters = [
            cluster
            for position, cluster in enumerate(clusters)
            if position not in {left_index, right_index}
        ]
        clusters.append(merged)
        clusters.sort(key=lambda cluster: cluster["items"][0])

    ordered = _quasi_order(clusters[0])
    weights = np.ones(len(columns), dtype=float) / len(columns)
    all_items = tuple(range(len(columns)))
    _recursive_bisection(all_items, ordered, weights, covariance, epsilon)
    total = float(weights.sum())
    if total <= epsilon:
        weights = np.ones(len(columns), dtype=float) / len(columns)
    else:
        weights /= total
    return pd.Series(weights, index=columns)


def compute_features(
    frame: pd.DataFrame,
    index: int,
    config: FeatureConfig | None = None,
    universe_returns: pd.DataFrame | None = None,
    asset: str | None = None,
    reference_close: pd.Series | None = None,
) -> FeatureSet:
    settings = config or FeatureConfig()
    _validate_frame(frame)
    if index < 0 or index >= len(frame):
        raise ValueError("index is outside the OHLCV frame")

    causal = frame.iloc[: index + 1]
    close = causal["close"].astype(float)
    returns = close.pct_change().replace([np.inf, -np.inf], np.nan).fillna(0.0)

    atr = _safe_float(wilder_atr(causal, settings.atr_period).iloc[-1])
    ofi, delta_z = volume_flow_features(causal, settings.ofi_window, settings.epsilon)

    short_vol = _safe_float(ewma_volatility(returns, settings.ewma_vol_span).iloc[-1])
    long_vol = _safe_float(
        ewma_volatility(returns, settings.ewma_vol_span * 5).iloc[-1]
    )
    garch_vol = _safe_float(garch_volatility(returns, settings).iloc[-1])
    regime = short_vol / (long_vol + settings.epsilon) if long_vol > 0 else 0.0

    independent = (
        reference_close.iloc[: index + 1].astype(float)
        if reference_close is not None
        else close.shift(1)
    )
    hedge_ratio, spread_z = cointegration_features(
        close,
        independent,
        settings.hedge_window,
        settings.zscore_window,
        settings.epsilon,
    )
    trend = hurst_exponent(close, settings.hurst_window)

    if universe_returns is None:
        allocation = 1.0
    else:
        if len(universe_returns) <= index:
            raise ValueError("universe_returns must cover the requested bar index")
        weights = hrp_weights(
            universe_returns.iloc[: index + 1],
            settings.hrp_min_periods,
            settings.epsilon,
        )
        if asset is None:
            if len(weights) != 1:
                raise ValueError("asset is required for a multi-asset universe")
            asset = str(weights.index[0])
        if asset not in weights.index:
            raise ValueError("asset is absent from the HRP universe")
        allocation = _safe_float(weights.loc[asset])

    return FeatureSet(
        bar_index=index,
        close=_safe_float(close.iloc[-1]),
        atr=atr,
        ofi=ofi,
        volume_delta_z=delta_z,
        ewma_volatility=short_vol,
        garch_volatility=garch_vol,
        volatility_regime=_safe_float(regime),
        spread_z=spread_z,
        hedge_ratio=hedge_ratio,
        hurst=trend,
        hrp_weight=allocation,
    )


def compute_feature_frame(
    frame: pd.DataFrame,
    config: FeatureConfig | None = None,
    universe_returns: pd.DataFrame | None = None,
    asset: str | None = None,
    reference_close: pd.Series | None = None,
    start: int = 0,
) -> list[FeatureSet]:
    return [
        compute_features(frame, index, config, universe_returns, asset, reference_close)
        for index in range(start, len(frame))
    ]
