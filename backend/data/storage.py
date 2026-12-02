import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Self

from .models import (
    BotState,
    BotStatus,
    Candle,
    ClosedTrade,
    FundingRate,
    PerformanceSummary,
    ShadowPosition,
    Side,
)


def utc_day_key(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC).date().isoformat()


def utc_week_key(timestamp_ms: int) -> str:
    iso = datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC).date().isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _decimal(value: object, default: str = "0") -> Decimal:
    if value is None:
        return Decimal(default)
    return Decimal(str(value))


class Storage:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        with self._lock:
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute("PRAGMA synchronous=NORMAL")
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._initialize_schema()

    def _initialize_schema(self) -> None:
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS candles (
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                open_time INTEGER NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                close_time INTEGER,
                PRIMARY KEY (symbol, timeframe, open_time)
            );
            CREATE INDEX IF NOT EXISTS idx_candles_symbol_time
                ON candles(symbol, timeframe, open_time);

            CREATE TABLE IF NOT EXISTS funding_rates (
                symbol TEXT NOT NULL,
                funding_time INTEGER NOT NULL,
                funding_rate REAL NOT NULL,
                mark_price REAL,
                PRIMARY KEY (symbol, funding_time)
            );

            CREATE TABLE IF NOT EXISTS shadow_positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                entry_price TEXT NOT NULL,
                quantity TEXT NOT NULL,
                remaining_quantity TEXT NOT NULL,
                leverage TEXT NOT NULL,
                margin_mode TEXT NOT NULL,
                initial_stop_price TEXT,
                take_profit_price TEXT,
                opened_fee TEXT NOT NULL DEFAULT '0',
                opened_slippage TEXT NOT NULL DEFAULT '0',
                funding_accrued TEXT NOT NULL DEFAULT '0',
                realized_gross_pnl TEXT NOT NULL DEFAULT '0',
                realized_fees TEXT NOT NULL DEFAULT '0',
                realized_slippage TEXT NOT NULL DEFAULT '0',
                opened_at INTEGER NOT NULL,
                closed_at INTEGER,
                status TEXT NOT NULL DEFAULT 'OPEN'
            );
            CREATE INDEX IF NOT EXISTS idx_positions_status
                ON shadow_positions(status, symbol);

            CREATE TABLE IF NOT EXISTS closed_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                position_id INTEGER,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                entry_price TEXT NOT NULL,
                exit_price TEXT NOT NULL,
                quantity TEXT NOT NULL,
                gross_pnl TEXT NOT NULL,
                fee TEXT NOT NULL,
                slippage TEXT NOT NULL,
                funding TEXT NOT NULL,
                net_pnl TEXT NOT NULL,
                r_multiple TEXT NOT NULL,
                reason TEXT NOT NULL,
                opened_at INTEGER NOT NULL,
                closed_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_closed_trades_time
                ON closed_trades(closed_at);

            CREATE TABLE IF NOT EXISTS r_tracker (
                period_type TEXT NOT NULL,
                period_key TEXT NOT NULL,
                r_multiple TEXT NOT NULL,
                PRIMARY KEY (period_type, period_key)
            );

            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        self._connection.commit()
        self._ensure_default_state()

    def _ensure_default_state(self) -> None:
        defaults = {
            "status": BotStatus.RUNNING.value,
            "daily_r": "0",
            "weekly_r": "0",
            "day_key": "",
            "week_key": "",
            "updated_at": "0",
        }
        with self._connection:
            for key, value in defaults.items():
                self._connection.execute(
                    "INSERT OR IGNORE INTO bot_state(key, value) VALUES (?, ?)",
                    (key, value),
                )

    @property
    def connection(self) -> sqlite3.Connection:
        return self._connection

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def journal_mode(self) -> str:
        with self._lock:
            row = self._connection.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower()

    def upsert_candles(self, candles: list[Candle]) -> int:
        if not candles:
            return 0
        rows = [
            (
                candle.symbol,
                candle.timeframe,
                candle.open_time,
                candle.open,
                candle.high,
                candle.low,
                candle.close,
                candle.volume,
                candle.close_time,
            )
            for candle in candles
        ]
        with self._lock, self._connection:
            self._connection.executemany(
                """
                INSERT INTO candles(
                    symbol, timeframe, open_time, open, high, low, close, volume, close_time
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, timeframe, open_time) DO UPDATE SET
                    open=excluded.open,
                    high=excluded.high,
                    low=excluded.low,
                    close=excluded.close,
                    volume=excluded.volume,
                    close_time=excluded.close_time
                """,
                rows,
            )
        return len(rows)

    def load_candles(
        self,
        symbol: str,
        timeframe: str,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> list[Candle]:
        query = "SELECT * FROM candles WHERE symbol = ? AND timeframe = ?"
        params: list[object] = [symbol.upper(), timeframe]
        if start_ms is not None:
            query += " AND open_time >= ?"
            params.append(start_ms)
        if end_ms is not None:
            query += " AND open_time <= ?"
            params.append(end_ms)
        query += " ORDER BY open_time ASC"
        with self._lock:
            rows = self._connection.execute(query, params).fetchall()
        return [
            Candle(
                symbol=row["symbol"],
                timeframe=row["timeframe"],
                open_time=row["open_time"],
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row["volume"]),
                close_time=row["close_time"],
            )
            for row in rows
        ]

    def load_recent_candles(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
    ) -> list[Candle]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT * FROM candles
                WHERE symbol = ? AND timeframe = ?
                ORDER BY open_time DESC
                LIMIT ?
                """,
                (symbol.upper(), timeframe, limit),
            ).fetchall()
        candles = [
            Candle(
                symbol=row["symbol"],
                timeframe=row["timeframe"],
                open_time=row["open_time"],
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row["volume"]),
                close_time=row["close_time"],
            )
            for row in rows
        ]
        candles.reverse()
        return candles

    def latest_candle_open_time(self, symbol: str, timeframe: str) -> int | None:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT MAX(open_time) AS latest
                FROM candles
                WHERE symbol = ? AND timeframe = ?
                """,
                (symbol.upper(), timeframe),
            ).fetchone()
        return None if row is None or row["latest"] is None else int(row["latest"])

    def candle_count(self, symbol: str, timeframe: str) -> int:
        with self._lock:
            row = self._connection.execute(
                "SELECT COUNT(*) AS total FROM candles WHERE symbol = ? AND timeframe = ?",
                (symbol.upper(), timeframe),
            ).fetchone()
        return int(row["total"])

    def upsert_funding_rates(self, rates: list[FundingRate]) -> int:
        if not rates:
            return 0
        rows = [
            (rate.symbol.upper(), rate.funding_time, rate.funding_rate, rate.mark_price)
            for rate in rates
        ]
        with self._lock, self._connection:
            self._connection.executemany(
                """
                INSERT INTO funding_rates(symbol, funding_time, funding_rate, mark_price)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(symbol, funding_time) DO UPDATE SET
                    funding_rate=excluded.funding_rate,
                    mark_price=excluded.mark_price
                """,
                rows,
            )
        return len(rows)

    def load_funding_rates(
        self,
        symbol: str,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> list[FundingRate]:
        query = "SELECT * FROM funding_rates WHERE symbol = ?"
        params: list[object] = [symbol.upper()]
        if start_ms is not None:
            query += " AND funding_time >= ?"
            params.append(start_ms)
        if end_ms is not None:
            query += " AND funding_time <= ?"
            params.append(end_ms)
        query += " ORDER BY funding_time ASC"
        with self._lock:
            rows = self._connection.execute(query, params).fetchall()
        return [
            FundingRate(
                symbol=row["symbol"],
                funding_time=row["funding_time"],
                funding_rate=float(row["funding_rate"]),
                mark_price=None if row["mark_price"] is None else float(row["mark_price"]),
            )
            for row in rows
        ]

    def latest_funding_time(self, symbol: str) -> int | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT MAX(funding_time) AS latest FROM funding_rates WHERE symbol = ?",
                (symbol.upper(),),
            ).fetchone()
        return None if row is None or row["latest"] is None else int(row["latest"])

    def load_bot_state(self) -> BotState:
        with self._lock:
            rows = self._connection.execute("SELECT key, value FROM bot_state").fetchall()
        values = {row["key"]: row["value"] for row in rows}
        try:
            status = BotStatus(values.get("status", BotStatus.RUNNING.value))
        except ValueError:
            status = BotStatus.KILLED
        return BotState(
            status=status,
            daily_r=_decimal(values.get("daily_r")),
            weekly_r=_decimal(values.get("weekly_r")),
            day_key=values.get("day_key", ""),
            week_key=values.get("week_key", ""),
            updated_at=int(values.get("updated_at", "0")),
        )

    def save_bot_state(self, state: BotState) -> None:
        values = {
            "status": state.status.value,
            "daily_r": str(state.daily_r),
            "weekly_r": str(state.weekly_r),
            "day_key": state.day_key,
            "week_key": state.week_key,
            "updated_at": str(state.updated_at),
        }
        with self._lock, self._connection:
            for key, value in values.items():
                self._connection.execute(
                    """
                    INSERT INTO bot_state(key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value
                    """,
                    (key, value),
                )

    def set_status(self, status: BotStatus, updated_at: int) -> BotState:
        state = self.load_bot_state()
        state.status = status
        state.updated_at = updated_at
        self.save_bot_state(state)
        return state

    def add_r_multiple(self, period_type: str, period_key: str, result_r: Decimal) -> Decimal:
        with self._lock:
            current = self.get_r_multiple(period_type, period_key)
            updated = current + result_r
            with self._connection:
                self._connection.execute(
                    """
                    INSERT INTO r_tracker(period_type, period_key, r_multiple)
                    VALUES (?, ?, ?)
                    ON CONFLICT(period_type, period_key) DO UPDATE SET
                        r_multiple = excluded.r_multiple
                    """,
                    (period_type, period_key, str(updated)),
                )
        return updated

    def get_r_multiple(self, period_type: str, period_key: str) -> Decimal:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT r_multiple FROM r_tracker
                WHERE period_type = ? AND period_key = ?
                """,
                (period_type, period_key),
            ).fetchone()
        return Decimal(0) if row is None else _decimal(row["r_multiple"])

    def insert_position(self, position: ShadowPosition) -> int:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """
                INSERT INTO shadow_positions(
                    symbol, side, entry_price, quantity, remaining_quantity, leverage,
                    margin_mode, initial_stop_price, take_profit_price, opened_fee,
                    opened_slippage, funding_accrued, realized_gross_pnl, realized_fees,
                    realized_slippage, opened_at, closed_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                self._position_row(position),
            )
            position.id = int(cursor.lastrowid)
        return position.id

    def update_position(self, position: ShadowPosition) -> None:
        if position.id is None:
            raise ValueError("position id is required for update")
        with self._lock, self._connection:
            self._connection.execute(
                """
                UPDATE shadow_positions SET
                    side = ?, entry_price = ?, quantity = ?, remaining_quantity = ?,
                    leverage = ?, margin_mode = ?, initial_stop_price = ?,
                    take_profit_price = ?, opened_fee = ?, opened_slippage = ?,
                    funding_accrued = ?, realized_gross_pnl = ?, realized_fees = ?,
                    realized_slippage = ?, closed_at = ?, status = ?
                WHERE id = ?
                """,
                (
                    position.side.value,
                    _text(position.entry_price),
                    _text(position.quantity),
                    _text(position.remaining_quantity),
                    _text(position.leverage),
                    position.margin_mode,
                    _text(position.initial_stop_price),
                    _text(position.take_profit_price),
                    _text(position.opened_fee),
                    _text(position.opened_slippage),
                    _text(position.funding_accrued),
                    _text(position.realized_gross_pnl),
                    _text(position.realized_fees),
                    _text(position.realized_slippage),
                    position.closed_at,
                    position.status,
                    position.id,
                ),
            )

    def _position_row(self, position: ShadowPosition) -> tuple:
        return (
            position.symbol.upper(),
            position.side.value,
            _text(position.entry_price),
            _text(position.quantity),
            _text(position.remaining_quantity),
            _text(position.leverage),
            position.margin_mode,
            _text(position.initial_stop_price),
            _text(position.take_profit_price),
            _text(position.opened_fee),
            _text(position.opened_slippage),
            _text(position.funding_accrued),
            _text(position.realized_gross_pnl),
            _text(position.realized_fees),
            _text(position.realized_slippage),
            position.opened_at,
            position.closed_at,
            position.status,
        )

    def _position_from_row(self, row: sqlite3.Row) -> ShadowPosition:
        return ShadowPosition(
            id=row["id"],
            symbol=row["symbol"],
            side=Side(row["side"]),
            entry_price=_decimal(row["entry_price"]),
            quantity=_decimal(row["quantity"]),
            remaining_quantity=_decimal(row["remaining_quantity"]),
            leverage=_decimal(row["leverage"], "1"),
            margin_mode=row["margin_mode"],
            initial_stop_price=None
            if row["initial_stop_price"] is None
            else _decimal(row["initial_stop_price"]),
            take_profit_price=None
            if row["take_profit_price"] is None
            else _decimal(row["take_profit_price"]),
            opened_fee=_decimal(row["opened_fee"]),
            opened_slippage=_decimal(row["opened_slippage"]),
            funding_accrued=_decimal(row["funding_accrued"]),
            realized_gross_pnl=_decimal(row["realized_gross_pnl"]),
            realized_fees=_decimal(row["realized_fees"]),
            realized_slippage=_decimal(row["realized_slippage"]),
            opened_at=row["opened_at"],
            closed_at=row["closed_at"],
            status=row["status"],
        )

    def list_open_positions(self, symbol: str | None = None) -> list[ShadowPosition]:
        query = "SELECT * FROM shadow_positions WHERE status = 'OPEN'"
        params: list[object] = []
        if symbol is not None:
            query += " AND symbol = ?"
            params.append(symbol.upper())
        query += " ORDER BY opened_at ASC, id ASC"
        with self._lock:
            rows = self._connection.execute(query, params).fetchall()
        return [self._position_from_row(row) for row in rows]

    def get_position(self, position_id: int) -> ShadowPosition | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM shadow_positions WHERE id = ?",
                (position_id,),
            ).fetchone()
        return None if row is None else self._position_from_row(row)

    def insert_closed_trade(self, trade: ClosedTrade) -> int:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """
                INSERT INTO closed_trades(
                    position_id, symbol, side, entry_price, exit_price, quantity,
                    gross_pnl, fee, slippage, funding, net_pnl, r_multiple, reason,
                    opened_at, closed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trade.position_id,
                    trade.symbol.upper(),
                    trade.side.value,
                    _text(trade.entry_price),
                    _text(trade.exit_price),
                    _text(trade.quantity),
                    _text(trade.gross_pnl),
                    _text(trade.fee),
                    _text(trade.slippage),
                    _text(trade.funding),
                    _text(trade.net_pnl),
                    _text(trade.r_multiple),
                    trade.reason,
                    trade.opened_at,
                    trade.closed_at,
                ),
            )
            trade.id = int(cursor.lastrowid)
        return trade.id

    def _trade_from_row(self, row: sqlite3.Row) -> ClosedTrade:
        return ClosedTrade(
            id=row["id"],
            position_id=row["position_id"],
            symbol=row["symbol"],
            side=Side(row["side"]),
            entry_price=_decimal(row["entry_price"]),
            exit_price=_decimal(row["exit_price"]),
            quantity=_decimal(row["quantity"]),
            gross_pnl=_decimal(row["gross_pnl"]),
            fee=_decimal(row["fee"]),
            slippage=_decimal(row["slippage"]),
            funding=_decimal(row["funding"]),
            net_pnl=_decimal(row["net_pnl"]),
            r_multiple=_decimal(row["r_multiple"]),
            reason=row["reason"],
            opened_at=row["opened_at"],
            closed_at=row["closed_at"],
        )

    def list_closed_trades(
        self,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> list[ClosedTrade]:
        query = "SELECT * FROM closed_trades"
        clauses: list[str] = []
        params: list[object] = []
        if start_ms is not None:
            clauses.append("closed_at >= ?")
            params.append(start_ms)
        if end_ms is not None:
            clauses.append("closed_at <= ?")
            params.append(end_ms)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY closed_at ASC, id ASC"
        with self._lock:
            rows = self._connection.execute(query, params).fetchall()
        return [self._trade_from_row(row) for row in rows]

    def performance(self, now_ms: int) -> PerformanceSummary:
        trades = self.list_closed_trades()
        if not trades:
            return PerformanceSummary()
        now = datetime.fromtimestamp(now_ms / 1000, tz=UTC)
        today_start = int(
            datetime(now.year, now.month, now.day, tzinfo=UTC).timestamp() * 1000
        )
        week_start_dt = today_start // 1000 - (now.weekday() * 86400)
        week_start = week_start_dt * 1000
        today_net = sum(
            (trade.net_pnl for trade in trades if trade.closed_at >= today_start),
            Decimal(0),
        )
        week_net = sum(
            (trade.net_pnl for trade in trades if trade.closed_at >= week_start),
            Decimal(0),
        )
        all_time = sum((trade.net_pnl for trade in trades), Decimal(0))
        wins = sum(1 for trade in trades if trade.net_pnl > 0)
        losses = sum(1 for trade in trades if trade.net_pnl < 0)
        return PerformanceSummary(
            today_net_pnl=today_net,
            week_net_pnl=week_net,
            all_time_net_pnl=all_time,
            win_rate_pct=(wins / len(trades)) * 100.0,
            total_trades=len(trades),
            wins=wins,
            losses=losses,
        )

    def daily_week_r(self, now_ms: int) -> tuple[Decimal, Decimal]:
        day_key = utc_day_key(now_ms)
        week_key = utc_week_key(now_ms)
        return (
            self.get_r_multiple("daily", day_key),
            self.get_r_multiple("weekly", week_key),
        )


def _period_start_ms(timestamp_ms: int, days: int = 0) -> int:
    dt = datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC) - timedelta(days=days)
    return int(dt.timestamp() * 1000)
