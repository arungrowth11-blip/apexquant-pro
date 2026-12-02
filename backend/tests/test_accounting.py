from decimal import Decimal

from backend.engine.accounting import (
    MarginMode,
    Side,
    SlippageModel,
    close_position,
    liquidate,
    liquidation_price,
    open_position,
    round_trip_fee,
)


def test_round_trip_fee_is_fourteen_basis_points():
    position = open_position(
        "BTCUSDT",
        Side.LONG,
        Decimal(100),
        Decimal(2),
        slippage_bps=Decimal(0),
        initial_stop_price=Decimal(90),
    )
    result = close_position(position, Decimal(100), slippage_bps=Decimal(0))

    assert round_trip_fee(Decimal(200)) == Decimal("0.28")
    assert result.fee == Decimal("0.28")
    assert result.net_pnl == Decimal("-0.28")
    assert result.r_multiple == Decimal("-0.014")


def test_partial_take_profit_accounting_is_exact():
    position = open_position(
        "BTCUSDT",
        Side.LONG,
        Decimal(100),
        Decimal(1),
        slippage_bps=Decimal(0),
        initial_stop_price=Decimal(90),
    )
    first = close_position(
        position,
        Decimal(110),
        quantity=Decimal("0.5"),
        slippage_bps=Decimal(0),
    )
    second = close_position(
        position,
        Decimal(90),
        quantity=Decimal("0.5"),
        slippage_bps=Decimal(0),
    )

    assert first.gross_pnl == Decimal(5)
    assert first.fee == Decimal("0.0735")
    assert first.net_pnl == Decimal("4.9265")
    assert second.gross_pnl == Decimal(-5)
    assert second.fee == Decimal("0.0665")
    assert second.net_pnl == Decimal("-5.0665")
    assert first.net_pnl + second.net_pnl == Decimal("-0.14")
    assert position.remaining_quantity == Decimal(0)


def test_dynamic_slippage_model_is_deterministic_and_applied():
    model = SlippageModel(
        base_bps=Decimal(1),
        impact_bps=Decimal(2),
        depth_usd=Decimal(100),
        max_bps=Decimal(100),
    )
    assert model.estimate_bps(Decimal(100)) == Decimal(3)
    assert model.estimate_bps(Decimal(400)) == Decimal(5)

    position = open_position(
        "BTCUSDT",
        Side.LONG,
        Decimal(100),
        Decimal(1),
        slippage_model=SlippageModel(base_bps=Decimal(1), impact_bps=Decimal(0)),
        initial_stop_price=Decimal(90),
    )
    result = close_position(
        position,
        Decimal(110),
        slippage_model=SlippageModel(base_bps=Decimal(1), impact_bps=Decimal(0)),
    )

    assert position.entry_price == Decimal("100.01")
    assert result.fill_exit_price == Decimal("109.989")
    assert result.slippage_cost == Decimal("0.021")
    assert result.net_pnl == Decimal("9.8110007")


def test_funding_payment_accrues_with_side_sign():
    model = SlippageModel(base_bps=Decimal(0), impact_bps=Decimal(0))
    long_position = open_position(
        "BTCUSDT",
        Side.LONG,
        Decimal(100),
        Decimal(1),
        slippage_model=model,
        initial_stop_price=Decimal(90),
    )
    long_result = close_position(
        long_position,
        Decimal(100),
        slippage_bps=Decimal(0),
        funding_rate=Decimal("0.0001"),
        funding_notional_usd=Decimal(100),
    )

    short_position = open_position(
        "BTCUSDT",
        Side.SHORT,
        Decimal(100),
        Decimal(1),
        slippage_model=model,
        initial_stop_price=Decimal(110),
    )
    short_result = close_position(
        short_position,
        Decimal(100),
        slippage_bps=Decimal(0),
        funding_rate=Decimal("0.0001"),
        funding_notional_usd=Decimal(100),
    )

    assert long_result.funding_payment == Decimal("-0.01")
    assert long_result.net_pnl == Decimal("-0.15")
    assert short_result.funding_payment == Decimal("0.01")
    assert short_result.net_pnl == Decimal("-0.13")


def test_isolated_and_cross_liquidation_prices_are_exact():
    model = SlippageModel(base_bps=Decimal(0), impact_bps=Decimal(0))
    isolated = open_position(
        "BTCUSDT",
        Side.LONG,
        Decimal(100),
        Decimal(1),
        leverage=Decimal(10),
        slippage_model=model,
        initial_stop_price=Decimal(90),
    )
    cross = open_position(
        "BTCUSDT",
        Side.LONG,
        Decimal(100),
        Decimal(1),
        margin_mode=MarginMode.CROSS,
        wallet_balance=Decimal(20),
        slippage_model=model,
        initial_stop_price=Decimal(90),
    )

    expected_isolated = (Decimal(100) - (Decimal(10) - Decimal("0.07"))) / Decimal("0.995")
    expected_cross = (Decimal(100) - (Decimal(20) - Decimal("0.07"))) / Decimal("0.995")

    assert abs(liquidation_price(isolated) - expected_isolated) < Decimal("1e-20")
    assert abs(liquidation_price(cross) - expected_cross) < Decimal("1e-20")


def test_liquidate_closes_at_exact_liquidation_price():
    position = open_position(
        "BTCUSDT",
        Side.LONG,
        Decimal(100),
        Decimal(1),
        leverage=Decimal(10),
        slippage_bps=Decimal(0),
        initial_stop_price=Decimal(90),
    )
    mark_price = liquidation_price(position)
    result = liquidate(position, slippage_bps=Decimal(0))

    assert result.liquidated is True
    assert result.mark_exit_price == mark_price
    assert position.remaining_quantity == Decimal(0)
