# STATE.md

## Phase 0: Foundation & Legacy Audit
- Status: complete.
- Host: Mumbai Oracle VPS, Ubuntu 20.04, aarch64.
- Runtime: `uv`-managed Python 3.12.
- Isolation walls: `backend/engine/`, `backend/data/`, `android/`.
- Read-only audit of the legacy bot completed; salvageable math documented in `legacy_audit/AUDIT_REPORT.md`.

## Phase 1: Pure Quant Engine & Anti-Lookahead Shield
- Status: complete (2026-12-02).
- `backend/engine/accounting.py`: Decimal-based perpetual accounting with isolated/cross margin, leverage, exact liquidation price, funding, dynamic slippage, mandatory 14 bps round-trip fees, net PnL, R-multiples, and corrected partial-TP allocation.
- `backend/engine/risk.py`: volatility-targeted and fractional-Kelly sizing with safety caps, `-3R` daily / `-6R` weekly kill switches, and consecutive-loss cooldown.
- `backend/engine/features.py`: causal OFI/volume-delta z-scores, EWMA/GARCH(1,1) volatility, rolling cointegration spread z-score, Hurst regime filter, and pure NumPy HRP weights.
- `backend/engine/strategy.py`: deterministic LONG/SHORT/FLAT/HALTED decisions combining regime, multi-factor alpha, risk state, and ATR stops/targets.
- Verification: `uv run ruff check backend/` passed; `uv run pytest backend/tests/ -v` reported 15 passed.
- Live trading remains disabled until the 14-day shadow-paper gate is satisfied.

## Phase 2: Data Layer, Walk-Forward Audit & Shadow-Paper Runner
- Status: complete (2026-12-02).
- `backend/data/config.py`: `pydantic-settings` config with hard-locked `SHADOW_PAPER_MODE=True`, symbol parsing, and local SQLite/report paths.
- `backend/data/storage.py`: SQLite WAL cache for candles/funding, paper positions, closed trades, daily/weekly R tracker, and persistent bot state.
- `backend/data/binance_feed.py`: Binance USD-M Futures public REST pagination/cache/backoff, missed-candle REST backfill, and closed-candle WebSocket reconnect loop.
- `backend/data/telegram_bot.py`: admin-only Telegram long polling, alerts, `/status`, `/pnl`, `/positions`, `/pause`, `/resume`, `/kill`, `/audit`, plus optional Healthchecks ping.
- `backend/backtest/walk_forward.py`: 90-day, 3×30-day sequential walk-forward report with 14 bps fees, dynamic slippage, funding, drawdowns, R-multiples, and JSON/Markdown output.
- `backend/runner.py`: shadow-paper daemon wiring feed, engine, persistence, Telegram callbacks, history preload, kill-switch liquidation, and restart-safe state.
- `deploy/apexquant.service`: systemd template using `~/.local/bin/uv run python -m backend.runner`.
- Latest real 90-day report: 255 trades, -$314.66 net PnL (-31.47%), 17.65% win rate, 0.12 profit factor, 31.61% max drawdown, $179.09 fees, +$0.15 funding net; 0/3 profitable windows.
- Verification: `uv run ruff check backend/` passed; `uv run pytest backend/tests/ -v` reported 21 passed.
- No authenticated Binance endpoints or live-capital paths are enabled.
