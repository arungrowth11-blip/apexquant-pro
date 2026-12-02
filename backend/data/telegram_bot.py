import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Self

import aiohttp

from .models import BotStatus
from .storage import Storage

LOGGER = logging.getLogger(__name__)


async def _maybe_await(value: Any) -> Any:
    if isinstance(value, Awaitable):
        return await value
    return value


def _money(value: Decimal) -> str:
    return f"${value:.2f}"


def _r(value: Decimal) -> str:
    return f"{value:+.2f}R"


@dataclass
class TelegramCallbacks:
    status: Callable[[], str | Awaitable[str]] | None = None
    audit: Callable[[], str | Awaitable[str]] | None = None
    close_positions: Callable[[int], Awaitable[None]] | None = None


class TelegramBot:
    def __init__(
        self,
        token: str,
        admin_chat_id: int,
        storage: Storage,
        callbacks: TelegramCallbacks | None = None,
        api_base: str = "https://api.telegram.org",
        healthcheck_url: str | None = None,
        healthcheck_interval_seconds: int = 300,
        symbols: list[str] | None = None,
        timeframe: str = "15m",
        started_at_ms: int | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.token = token
        self.admin_chat_id = int(admin_chat_id)
        self.storage = storage
        self.callbacks = callbacks or TelegramCallbacks()
        self.api_base = api_base.rstrip("/")
        self.healthcheck_url = healthcheck_url
        self.healthcheck_interval_seconds = healthcheck_interval_seconds
        self.symbols = symbols or []
        self.timeframe = timeframe
        self.started_at_ms = started_at_ms or int(time.time() * 1000)
        self._session = session
        self._owns_session = session is None

    async def __aenter__(self) -> Self:
        await self._ensure_session()
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.close()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=35)
            )
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def authorized(self, chat_id: object) -> bool:
        try:
            return int(chat_id) == self.admin_chat_id and self.admin_chat_id != 0
        except (TypeError, ValueError):
            return False

    async def _api(self, method: str, payload: dict[str, object] | None = None) -> Any:
        if not self.token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")
        session = await self._ensure_session()
        url = f"{self.api_base}/bot{self.token}/{method}"
        async with session.post(url, json=payload or {}) as response:
            data = await response.json(content_type=None)
        if not data.get("ok"):
            description = str(data.get("description", "Telegram API error"))
            raise RuntimeError(description)
        return data.get("result")

    async def send_message(
        self,
        chat_id: int,
        text: str,
        silent: bool = False,
    ) -> None:
        await self._api(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "disable_notification": silent,
            },
        )

    def _status_text(self, now_ms: int) -> str:
        state = self.storage.load_bot_state()
        daily_r, weekly_r = self.storage.daily_week_r(now_ms)
        uptime_seconds = max(0, (now_ms - self.started_at_ms) // 1000)
        hours, remainder = divmod(uptime_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        symbols = ", ".join(self.symbols) if self.symbols else "none"
        lines = [
            "ApexQuant Pro",
            f"Status: {state.status.value}",
            "Mode: SHADOW_PAPER",
            f"Uptime: {hours}h {minutes}m {seconds}s",
            f"Symbols: {symbols}",
            f"Timeframe: {self.timeframe}",
            f"Daily R: {_r(daily_r)} | Weekly R: {_r(weekly_r)}",
        ]
        if self.callbacks.status is not None:
            lines.append(str(self.callbacks.status()))
        return "\n".join(lines)

    def _pnl_text(self, now_ms: int) -> str:
        summary = self.storage.performance(now_ms)
        return "\n".join(
            [
                "PnL Summary",
                f"Today: {_money(summary.today_net_pnl)}",
                f"Week: {_money(summary.week_net_pnl)}",
                f"All-time: {_money(summary.all_time_net_pnl)}",
                f"Trades: {summary.total_trades}",
                f"Win rate: {summary.win_rate_pct:.1f}%",
            ]
        )

    def _positions_text(self) -> str:
        positions = self.storage.list_open_positions()
        if not positions:
            return "No open shadow positions."
        lines = ["Open Shadow Positions"]
        for position in positions:
            lines.append(
                f"#{position.id} {position.symbol} {position.side.value} "
                f"{position.remaining_quantity} @ {position.entry_price} "
                f"(stop {position.initial_stop_price}, tp {position.take_profit_price})"
            )
        return "\n".join(lines)

    async def _handle_command(self, command: str, now_ms: int) -> str:
        state = self.storage.load_bot_state()
        if command == "/status":
            return self._status_text(now_ms)
        if command == "/pnl":
            return self._pnl_text(now_ms)
        if command == "/positions":
            return self._positions_text()
        if command == "/pause":
            self.storage.set_status(BotStatus.PAUSED, now_ms)
            return "New entries paused. Existing positions remain managed."
        if command == "/resume":
            if state.status is BotStatus.KILLED:
                return "Cannot resume from KILLED. Restart the service after review."
            self.storage.set_status(BotStatus.RUNNING, now_ms)
            return "New entries resumed."
        if command == "/kill":
            self.storage.set_status(BotStatus.KILLED, now_ms)
            if self.callbacks.close_positions is not None:
                await self.callbacks.close_positions(now_ms)
            return "KILL active. New entries halted and paper positions closed."
        if command == "/audit":
            if self.callbacks.audit is None:
                return "No recent walk-forward audit is available yet."
            result = await _maybe_await(self.callbacks.audit())
            return str(result)
        return (
            "Commands: /status /pnl /positions /pause /resume /kill /audit"
        )

    async def handle_update(
        self,
        update: dict[str, Any],
        now_ms: int | None = None,
    ) -> str | None:
        message = update.get("message") or update.get("edited_message")
        if not isinstance(message, dict):
            return None
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if not self.authorized(chat_id):
            return None
        text = str(message.get("text", "")).strip()
        if not text.startswith("/"):
            return None
        command = text.split()[0].split("@")[0].lower()
        timestamp = int(time.time() * 1000) if now_ms is None else now_ms
        return await self._handle_command(command, timestamp)

    async def poll_loop(self, stop_event: asyncio.Event | None = None) -> None:
        if not self.token or self.admin_chat_id == 0:
            LOGGER.warning("Telegram polling disabled: token or admin chat id missing")
            return
        stop = stop_event or asyncio.Event()
        offset: int | None = None
        backoff = 1.0
        while not stop.is_set():
            try:
                payload: dict[str, object] = {"timeout": 30, "allowed_updates": ["message"]}
                if offset is not None:
                    payload["offset"] = offset
                updates = await self._api("getUpdates", payload)
                backoff = 1.0
                for update in updates or []:
                    offset = int(update.get("update_id", 0)) + 1
                    response = await self.handle_update(update)
                    if response is None:
                        continue
                    chat = ((update.get("message") or {}).get("chat") or {})
                    chat_id = chat.get("id")
                    if self.authorized(chat_id):
                        await self.send_message(int(chat_id), response)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - long poll must stay alive
                LOGGER.warning("Telegram polling error: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(60.0, backoff * 2.0)

    async def healthcheck_loop(self, stop_event: asyncio.Event | None = None) -> None:
        if not self.healthcheck_url:
            return
        stop = stop_event or asyncio.Event()
        session = await self._ensure_session()
        while not stop.is_set():
            try:
                state = self.storage.load_bot_state()
                if state.status is not BotStatus.KILLED:
                    async with session.get(self.healthcheck_url) as response:
                        await response.read()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - watchdog must stay silent
                LOGGER.debug("Healthchecks ping failed: %s", exc)
            try:
                await asyncio.wait_for(
                    stop.wait(),
                    timeout=self.healthcheck_interval_seconds,
                )
            except TimeoutError:
                continue
