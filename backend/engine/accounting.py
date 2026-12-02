from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, Field, field_validator, model_validator

BPS_DIVISOR = Decimal(10000)
ROUND_TRIP_FEE_BPS = Decimal(14)
ONE_SIDE_FEE_BPS = ROUND_TRIP_FEE_BPS / Decimal(2)


class Side(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"


class MarginMode(str, Enum):
    ISOLATED = "ISOLATED"
    CROSS = "CROSS"


class FillAction(str, Enum):
    OPEN = "OPEN"
    CLOSE = "CLOSE"


class SlippageModel(BaseModel):
    base_bps: Decimal = Decimal(0)
    impact_bps: Decimal = Decimal(2)
    depth_usd: Decimal = Field(default=Decimal(1000000), gt=0)
    max_bps: Decimal = Field(default=Decimal(100), gt=0)

    @field_validator("base_bps", "impact_bps")
    @classmethod
    def non_negative(cls, value: Decimal) -> Decimal:
        if value < 0:
            raise ValueError("slippage bps must be non-negative")
        return value

    @field_validator("max_bps")
    @classmethod
    def valid_max(cls, value: Decimal) -> Decimal:
        if value >= BPS_DIVISOR:
            raise ValueError("max_bps must be below 10000")
        return value

    def estimate_bps(self, notional_usd: Decimal) -> Decimal:
        if notional_usd <= 0:
            return self.base_bps
        participation = notional_usd / self.depth_usd
        impact = self.impact_bps * participation.sqrt()
        return min(self.base_bps + impact, self.max_bps)


class PerpetualPosition(BaseModel):
    symbol: str
    side: Side
    entry_price: Decimal = Field(gt=0)
    quantity: Decimal = Field(gt=0)
    leverage: Decimal = Field(default=Decimal(1), gt=0)
    margin_mode: MarginMode = MarginMode.ISOLATED
    maintenance_margin_rate: Decimal = Field(default=Decimal("0.005"), ge=0, lt=1)
    isolated_margin: Decimal | None = None
    wallet_balance: Decimal | None = None
    initial_stop_price: Decimal | None = None
    remaining_quantity: Decimal | None = None
    opened_fee: Decimal = Decimal(0)
    opened_slippage: Decimal = Decimal(0)
    funding_accrued: Decimal = Decimal(0)
    realized_gross_pnl: Decimal = Decimal(0)
    realized_fees: Decimal = Decimal(0)
    realized_slippage: Decimal = Decimal(0)
    closed_quantity: Decimal = Decimal(0)

    @model_validator(mode="after")
    def initialize(self) -> "PerpetualPosition":
        if self.leverage < 1:
            raise ValueError("leverage must be at least 1")
        if self.remaining_quantity is None:
            self.remaining_quantity = self.quantity
        if self.remaining_quantity <= 0 or self.remaining_quantity > self.quantity:
            raise ValueError("remaining_quantity must be in (0, quantity]")
        if self.margin_mode is MarginMode.ISOLATED:
            if self.isolated_margin is None:
                self.isolated_margin = self.notional() / self.leverage
            if self.isolated_margin <= 0:
                raise ValueError("isolated_margin must be positive")
        elif self.wallet_balance is None:
            raise ValueError("cross margin positions require wallet_balance")
        return self

    def notional(self, price: Decimal | None = None, quantity: Decimal | None = None) -> Decimal:
        reference_price = self.entry_price if price is None else price
        reference_quantity = self.quantity if quantity is None else quantity
        return reference_price * reference_quantity

    def margin_balance(self) -> Decimal:
        if self.margin_mode is MarginMode.ISOLATED:
            base = self.isolated_margin or Decimal(0)
        else:
            base = self.wallet_balance or Decimal(0)
        return (
            base
            + self.realized_gross_pnl
            + self.funding_accrued
            - self.realized_fees
            - self.realized_slippage
            - self.opened_fee
            - self.opened_slippage
        )


class CloseResult(BaseModel):
    symbol: str
    side: Side
    closed_quantity: Decimal
    entry_price: Decimal
    mark_exit_price: Decimal
    fill_exit_price: Decimal
    gross_pnl: Decimal
    fee: Decimal
    slippage_cost: Decimal
    funding_payment: Decimal
    net_pnl: Decimal
    r_multiple: Decimal
    remaining_quantity: Decimal
    liquidated: bool = False


def adverse_fill_price(
    reference_price: Decimal,
    side: Side,
    action: FillAction,
    slippage_bps: Decimal,
) -> Decimal:
    if reference_price <= 0:
        raise ValueError("reference_price must be positive")
    if slippage_bps < 0:
        raise ValueError("slippage_bps must be non-negative")
    direction = 1 if side is Side.LONG else -1
    slippage = slippage_bps / BPS_DIVISOR
    factor = Decimal(1) + direction * slippage
    if action is FillAction.CLOSE:
        factor = Decimal(1) - direction * slippage
    if factor <= 0:
        raise ValueError("slippage_bps produces a non-positive fill price")
    return reference_price * factor


def liquidation_price(position: PerpetualPosition) -> Decimal:
    quantity = position.remaining_quantity
    if quantity is None or quantity <= 0:
        raise ValueError("liquidation_price requires an open position")
    margin = position.margin_balance()
    maintenance = position.maintenance_margin_rate
    if position.side is Side.LONG:
        numerator = quantity * position.entry_price - margin
        denominator = quantity * (Decimal(1) - maintenance)
    else:
        numerator = margin + quantity * position.entry_price
        denominator = quantity * (Decimal(1) + maintenance)
    if numerator <= 0:
        return Decimal(0)
    return numerator / denominator


def funding_payment(
    position: PerpetualPosition,
    funding_rate: Decimal,
    notional_usd: Decimal | None = None,
) -> Decimal:
    notional = position.notional() if notional_usd is None else notional_usd
    signed = notional * funding_rate
    return -signed if position.side is Side.LONG else signed


def accrue_funding(
    position: PerpetualPosition,
    funding_rate: Decimal,
    notional_usd: Decimal | None = None,
) -> Decimal:
    payment = funding_payment(position, funding_rate, notional_usd)
    position.funding_accrued += payment
    return payment


def round_trip_fee(notional_usd: Decimal) -> Decimal:
    return notional_usd * ROUND_TRIP_FEE_BPS / BPS_DIVISOR


def net_pnl(
    gross_pnl: Decimal,
    fee: Decimal,
    slippage_cost: Decimal,
    funding_payment_usd: Decimal = Decimal(0),
) -> Decimal:
    return gross_pnl - fee - slippage_cost + funding_payment_usd


def initial_risk(position: PerpetualPosition) -> Decimal:
    if position.initial_stop_price is not None:
        risk = abs(position.entry_price - position.initial_stop_price) * position.quantity
    elif position.margin_mode is MarginMode.ISOLATED:
        risk = position.isolated_margin or Decimal(0)
    else:
        risk = position.wallet_balance or Decimal(0)
    if risk <= 0:
        raise ValueError("risk amount must be positive")
    return risk


def r_multiple(result_pnl: Decimal, risk_amount: Decimal) -> Decimal:
    if risk_amount <= 0:
        raise ValueError("risk_amount must be positive")
    return result_pnl / risk_amount


def open_position(
    symbol: str,
    side: Side,
    mark_price: Decimal,
    quantity: Decimal,
    leverage: Decimal = Decimal(1),
    margin_mode: MarginMode = MarginMode.ISOLATED,
    maintenance_margin_rate: Decimal = Decimal("0.005"),
    isolated_margin: Decimal | None = None,
    wallet_balance: Decimal | None = None,
    initial_stop_price: Decimal | None = None,
    slippage_model: SlippageModel | None = None,
    slippage_bps: Decimal | None = None,
) -> PerpetualPosition:
    raw_notional = mark_price * quantity
    model = slippage_model or SlippageModel()
    applied_bps = model.estimate_bps(raw_notional) if slippage_bps is None else slippage_bps
    entry_price = adverse_fill_price(mark_price, side, FillAction.OPEN, applied_bps)
    filled_notional = entry_price * quantity
    return PerpetualPosition(
        symbol=symbol,
        side=side,
        entry_price=entry_price,
        quantity=quantity,
        leverage=leverage,
        margin_mode=margin_mode,
        maintenance_margin_rate=maintenance_margin_rate,
        isolated_margin=isolated_margin,
        wallet_balance=wallet_balance,
        initial_stop_price=initial_stop_price,
        opened_fee=filled_notional * ONE_SIDE_FEE_BPS / BPS_DIVISOR,
        opened_slippage=abs(entry_price - mark_price) * quantity,
    )


def close_position(
    position: PerpetualPosition,
    mark_exit_price: Decimal,
    quantity: Decimal | None = None,
    slippage_model: SlippageModel | None = None,
    slippage_bps: Decimal | None = None,
    funding_rate: Decimal | None = None,
    funding_notional_usd: Decimal | None = None,
    liquidated: bool = False,
) -> CloseResult:
    remaining = position.remaining_quantity
    if remaining is None or remaining <= 0:
        raise ValueError("position has no remaining quantity")
    close_quantity = remaining if quantity is None else quantity
    if close_quantity <= 0 or close_quantity > remaining:
        raise ValueError("close quantity must be in (0, remaining_quantity]")

    model = slippage_model or SlippageModel()
    applied_bps = (
        model.estimate_bps(mark_exit_price * close_quantity)
        if slippage_bps is None
        else slippage_bps
    )
    fill_exit_price = adverse_fill_price(mark_exit_price, position.side, FillAction.CLOSE, applied_bps)

    if position.side is Side.LONG:
        gross = (fill_exit_price - position.entry_price) * close_quantity
    else:
        gross = (position.entry_price - fill_exit_price) * close_quantity

    entry_fee_allocation = position.opened_fee * close_quantity / remaining
    entry_slippage_allocation = position.opened_slippage * close_quantity / remaining
    exit_fee = fill_exit_price * close_quantity * ONE_SIDE_FEE_BPS / BPS_DIVISOR
    exit_slippage = abs(fill_exit_price - mark_exit_price) * close_quantity
    total_fee = entry_fee_allocation + exit_fee
    total_slippage = entry_slippage_allocation + exit_slippage

    current_funding = Decimal(0)
    if funding_rate is not None:
        notional = (
            position.notional(quantity=close_quantity)
            if funding_notional_usd is None
            else funding_notional_usd
        )
        current_funding = accrue_funding(position, funding_rate, notional)

    result_pnl = net_pnl(gross, total_fee, total_slippage, current_funding)
    risk = initial_risk(position)
    result = CloseResult(
        symbol=position.symbol,
        side=position.side,
        closed_quantity=close_quantity,
        entry_price=position.entry_price,
        mark_exit_price=mark_exit_price,
        fill_exit_price=fill_exit_price,
        gross_pnl=gross,
        fee=total_fee,
        slippage_cost=total_slippage,
        funding_payment=current_funding,
        net_pnl=result_pnl,
        r_multiple=r_multiple(result_pnl, risk),
        remaining_quantity=remaining - close_quantity,
        liquidated=liquidated,
    )

    position.remaining_quantity = result.remaining_quantity
    position.closed_quantity += close_quantity
    position.realized_gross_pnl += gross
    position.realized_fees += total_fee
    position.realized_slippage += total_slippage
    if position.remaining_quantity == 0:
        position.opened_fee = Decimal(0)
        position.opened_slippage = Decimal(0)
    else:
        position.opened_fee -= entry_fee_allocation
        position.opened_slippage -= entry_slippage_allocation
    return result


def liquidate(
    position: PerpetualPosition,
    slippage_model: SlippageModel | None = None,
    slippage_bps: Decimal | None = None,
) -> CloseResult:
    mark_price = liquidation_price(position)
    return close_position(
        position,
        mark_exit_price=mark_price,
        slippage_model=slippage_model,
        slippage_bps=slippage_bps,
        liquidated=True,
    )
