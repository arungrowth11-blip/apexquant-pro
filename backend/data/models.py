from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, Field


class Side(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"


class BotStatus(str, Enum):
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    KILLED = "KILLED"


class Candle(BaseModel):
    symbol: str
    timeframe: str
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    close_time: int | None = None

    @classmethod
    def from_binance_kline(
        cls,
        symbol: str,
        timeframe: str,
        row: list,
    ) -> "Candle":
        return cls(
            symbol=symbol,
            timeframe=timeframe,
            open_time=int(row[0]),
            open=float(row[1]),
            high=float(row[2]),
            low=float(row[3]),
            close=float(row[4]),
            volume=float(row[5]),
            close_time=int(row[6]) if len(row) > 6 else None,
        )

    @classmethod
    def from_websocket_kline(
        cls,
        symbol: str,
        timeframe: str,
        payload: dict,
    ) -> "Candle":
        return cls(
            symbol=symbol,
            timeframe=timeframe,
            open_time=int(payload["t"]),
            open=float(payload["o"]),
            high=float(payload["h"]),
            low=float(payload["l"]),
            close=float(payload["c"]),
            volume=float(payload["v"]),
            close_time=int(payload["T"]) if "T" in payload else None,
        )


class FundingRate(BaseModel):
    symbol: str
    funding_time: int
    funding_rate: float
    mark_price: float | None = None


class ShadowPosition(BaseModel):
    id: int | None = None
    symbol: str
    side: Side
    entry_price: Decimal
    quantity: Decimal
    remaining_quantity: Decimal
    leverage: Decimal = Decimal(1)
    margin_mode: str = "ISOLATED"
    initial_stop_price: Decimal | None = None
    take_profit_price: Decimal | None = None
    opened_fee: Decimal = Decimal(0)
    opened_slippage: Decimal = Decimal(0)
    funding_accrued: Decimal = Decimal(0)
    realized_gross_pnl: Decimal = Decimal(0)
    realized_fees: Decimal = Decimal(0)
    realized_slippage: Decimal = Decimal(0)
    opened_at: int
    closed_at: int | None = None
    status: str = "OPEN"


class ClosedTrade(BaseModel):
    id: int | None = None
    position_id: int | None = None
    symbol: str
    side: Side
    entry_price: Decimal
    exit_price: Decimal
    quantity: Decimal
    gross_pnl: Decimal
    fee: Decimal
    slippage: Decimal
    funding: Decimal
    net_pnl: Decimal
    r_multiple: Decimal
    reason: str
    opened_at: int
    closed_at: int


class BotState(BaseModel):
    status: BotStatus = BotStatus.RUNNING
    daily_r: Decimal = Decimal(0)
    weekly_r: Decimal = Decimal(0)
    day_key: str = ""
    week_key: str = ""
    updated_at: int = 0


class PerformanceSummary(BaseModel):
    today_net_pnl: Decimal = Decimal(0)
    week_net_pnl: Decimal = Decimal(0)
    all_time_net_pnl: Decimal = Decimal(0)
    win_rate_pct: float = 0.0
    total_trades: int = 0
    wins: int = 0
    losses: int = 0


class RiskSnapshot(BaseModel):
    daily_r: Decimal = Decimal(0)
    weekly_r: Decimal = Decimal(0)
    day_key: str = ""
    week_key: str = ""


class WindowSummary(BaseModel):
    label: str
    start_ms: int
    end_ms: int
    net_pnl: float
    net_return_pct: float
    total_trades: int
    win_rate_pct: float
    profit_factor: float | None
    max_drawdown_pct: float
    max_drawdown_r: float
    total_fees: float
    funding_net: float
    profitable: bool


class BacktestMetrics(BaseModel):
    net_pnl: float
    net_return_pct: float
    total_trades: int
    win_rate_pct: float
    profit_factor: float | None
    max_drawdown_pct: float
    max_drawdown_r: float
    total_fees: float
    funding_net: float


class BacktestTrade(BaseModel):
    symbol: str
    side: Side
    entry_time: int
    exit_time: int
    entry_price: float
    exit_price: float
    quantity: float
    gross_pnl: float
    fee: float
    slippage: float
    funding: float
    net_pnl: float
    r_multiple: float
    reason: str


class BacktestReport(BaseModel):
    generated_at_ms: int
    start_ms: int
    end_ms: int
    symbols: list[str]
    timeframe: str
    initial_equity: float
    windows: list[WindowSummary]
    overall: BacktestMetrics
    profitable_windows: int
    trades: list[BacktestTrade] = Field(default_factory=list)
