import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Self

import aiohttp

from .models import Candle, FundingRate
from .storage import Storage

LOGGER = logging.getLogger(__name__)

INTERVAL_MS = {
    "1m": 60_000,
    "3m": 3 * 60_000,
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "30m": 30 * 60_000,
    "1h": 60 * 60_000,
    "2h": 2 * 60 * 60_000,
    "4h": 4 * 60 * 60_000,
    "6h": 6 * 60 * 60_000,
    "8h": 8 * 60 * 60_000,
    "12h": 12 * 60 * 60_000,
    "1d": 24 * 60 * 60_000,
}

DAY_MS = 24 * 60 * 60_000


class BinanceAPIError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"Binance API error {status}: {message}")
        self.status = status


def interval_ms(timeframe: str) -> int:
    try:
        return INTERVAL_MS[timeframe]
    except KeyError as exc:
        raise ValueError(f"unsupported Binance timeframe: {timeframe}") from exc


async def _maybe_await(value: Any) -> Any:
    if isinstance(value, Awaitable):
        return await value
    return value


class BinanceFuturesFeed:
    def __init__(
        self,
        base_url: str = "https://fapi.binance.com",
        ws_url: str = "wss://fstream.binance.com/stream",
        timeout_seconds: float = 30.0,
        max_retries: int = 6,
        session: aiohttp.ClientSession | None = None,
        storage: Storage | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.ws_url = ws_url
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self._session = session
        self._owns_session = session is None
        self.storage = storage

    async def __aenter__(self) -> Self:
        await self._ensure_session()
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.close()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout_seconds)
            )
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _request_json(
        self,
        path: str,
        params: dict[str, object] | None = None,
    ) -> Any:
        session = await self._ensure_session()
        url = f"{self.base_url}{path}"
        for attempt in range(self.max_retries):
            try:
                async with session.get(url, params=params) as response:
                    if response.status in {418, 429}:
                        retry_after = response.headers.get("Retry-After")
                        delay = float(retry_after) if retry_after else 2.0**attempt
                        LOGGER.warning("Binance rate limit hit; backing off %.1fs", delay)
                        await asyncio.sleep(delay)
                        continue
                    if response.status >= 500:
                        delay = min(60.0, 2.0**attempt)
                        LOGGER.warning(
                            "Binance server error %s; retrying in %.1fs",
                            response.status,
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                    if response.status != 200:
                        body = await response.text()
                        raise BinanceAPIError(response.status, body[:500])
                    return await response.json()
            except (TimeoutError, aiohttp.ClientError) as exc:
                if attempt == self.max_retries - 1:
                    raise
                delay = min(60.0, 2.0**attempt)
                LOGGER.warning("Binance request failed (%s); retrying in %.1fs", exc, delay)
                await asyncio.sleep(delay)
        raise BinanceAPIError(0, "request retries exhausted")

    async def fetch_klines(
        self,
        symbol: str,
        timeframe: str,
        start_ms: int,
        end_ms: int,
        limit: int = 1500,
    ) -> list[Candle]:
        if start_ms >= end_ms:
            return []
        step = interval_ms(timeframe)
        candles: dict[int, Candle] = {}
        cursor = start_ms
        while cursor < end_ms:
            data = await self._request_json(
                "/fapi/v1/klines",
                {
                    "symbol": symbol.upper(),
                    "interval": timeframe,
                    "startTime": cursor,
                    "endTime": end_ms - 1,
                    "limit": limit,
                },
            )
            if not data:
                break
            page = [
                Candle.from_binance_kline(symbol.upper(), timeframe, row)
                for row in data
            ]
            for candle in page:
                candles[candle.open_time] = candle
            last_open = page[-1].open_time
            if last_open < cursor:
                break
            cursor = last_open + 1
            if len(data) < limit:
                break
        return [
            candles[key]
            for key in sorted(candles)
            if key + step <= end_ms
        ]

    async def fetch_funding_rates(
        self,
        symbol: str,
        start_ms: int,
        end_ms: int,
        limit: int = 1000,
    ) -> list[FundingRate]:
        if start_ms >= end_ms:
            return []
        rates: dict[int, FundingRate] = {}
        cursor = start_ms
        while cursor < end_ms:
            data = await self._request_json(
                "/fapi/v1/fundingRate",
                {
                    "symbol": symbol.upper(),
                    "startTime": cursor,
                    "endTime": end_ms - 1,
                    "limit": limit,
                },
            )
            if not data:
                break
            page = [
                FundingRate(
                    symbol=symbol.upper(),
                    funding_time=int(row["fundingTime"]),
                    funding_rate=float(row["fundingRate"]),
                    mark_price=float(row["markPrice"]) if row.get("markPrice") else None,
                )
                for row in data
            ]
            for rate in page:
                rates[rate.funding_time] = rate
            last_time = page[-1].funding_time
            if last_time < cursor:
                break
            cursor = last_time + 1
            if len(data) < limit:
                break
        return [rates[key] for key in sorted(rates)]

    async def download_history(
        self,
        symbols: list[str],
        timeframe: str,
        days: int,
        storage: Storage,
        now_ms: int | None = None,
    ) -> dict[str, dict[str, int]]:
        end_ms = int(time.time() * 1000) if now_ms is None else now_ms
        start_ms = end_ms - days * DAY_MS
        step = interval_ms(timeframe)
        summary: dict[str, dict[str, int]] = {}
        for symbol in symbols:
            latest = storage.latest_candle_open_time(symbol, timeframe)
            candle_start = start_ms if latest is None else max(start_ms, latest + step)
            candles = await self.fetch_klines(symbol, timeframe, candle_start, end_ms)
            storage.upsert_candles(candles)

            latest_funding = storage.latest_funding_time(symbol)
            funding_start = start_ms if latest_funding is None else max(
                start_ms, latest_funding + 1
            )
            funding = await self.fetch_funding_rates(symbol, funding_start, end_ms)
            storage.upsert_funding_rates(funding)
            summary[symbol] = {
                "candles": len(candles),
                "funding": len(funding),
                "cached_candles": storage.candle_count(symbol, timeframe),
            }
            LOGGER.info(
                "Cached %s: %s new candles, %s funding points",
                symbol,
                len(candles),
                len(funding),
            )
        return summary

    async def backfill_missed(
        self,
        symbols: list[str],
        timeframe: str,
        storage: Storage,
        last_closed_ms: dict[str, int],
        now_ms: int | None = None,
        on_candle: Callable[[Candle], Any] | None = None,
    ) -> list[Candle]:
        end_ms = int(time.time() * 1000) if now_ms is None else now_ms
        step = interval_ms(timeframe)
        backfilled: list[Candle] = []
        for symbol in symbols:
            latest = storage.latest_candle_open_time(symbol, timeframe)
            if symbol in last_closed_ms:
                start_ms = last_closed_ms[symbol] + 1
            elif latest is not None:
                start_ms = latest + 1
            else:
                start_ms = end_ms - step * 3
            for candle in await self.fetch_klines(symbol, timeframe, start_ms, end_ms):
                if candle.open_time + step > end_ms:
                    continue
                storage.upsert_candles([candle])
                last_closed_ms[symbol] = candle.open_time
                backfilled.append(candle)
                if on_candle is not None:
                    await _maybe_await(on_candle(candle))
        return backfilled

    async def stream_closed_candles(
        self,
        symbols: list[str],
        timeframe: str,
        storage: Storage,
        on_closed_candle: Callable[[Candle], Any],
        stop_event: asyncio.Event | None = None,
    ) -> None:
        stream_names = "/".join(
            f"{symbol.lower()}@kline_{timeframe}" for symbol in symbols
        )
        url = f"{self.ws_url}?streams={stream_names}"
        stop = stop_event or asyncio.Event()
        last_closed: dict[str, int] = {}
        attempt = 0
        while not stop.is_set():
            try:
                session = await self._ensure_session()
                async with session.ws_connect(url, heartbeat=20) as websocket:
                    attempt = 0
                    async for message in websocket:
                        if stop.is_set():
                            break
                        if message.type is aiohttp.WSMsgType.TEXT:
                            payload = json.loads(message.data)
                            data = payload.get("data", payload)
                            if data.get("e") != "kline":
                                continue
                            kline = data["k"]
                            symbol = str(data.get("s", "")).upper()
                            if not symbol:
                                symbol = str(payload.get("stream", "")).split("@")[0].upper()
                            candle = Candle.from_websocket_kline(
                                symbol,
                                str(kline.get("i", timeframe)),
                                kline,
                            )
                            if kline.get("x") is True:
                                storage.upsert_candles([candle])
                                last_closed[symbol] = candle.open_time
                                await _maybe_await(on_closed_candle(candle))
                        elif message.type in {
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.ERROR,
                        }:
                            break
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect must survive feed errors
                LOGGER.warning("Binance WebSocket disconnected: %s", exc)
            if stop.is_set():
                break
            attempt += 1
            delay = min(60.0, 2.0**attempt)
            try:
                await self.backfill_missed(
                    symbols,
                    timeframe,
                    storage,
                    last_closed,
                    on_candle=on_closed_candle,
                )
            except Exception as exc:  # noqa: BLE001 - backfill is best-effort
                LOGGER.warning("Binance REST backfill failed: %s", exc)
            await asyncio.sleep(delay)
