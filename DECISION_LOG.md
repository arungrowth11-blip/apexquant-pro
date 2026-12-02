# DECISION_LOG.md

| Decision | Rationale |
| --- | --- |
| 3-wall isolation (`backend/engine/`, `backend/data/`, `android/`) | Keeps pure quant math deterministic and independently testable; prevents UI/data concerns from contaminating strategy logic. |
| `uv` with Python 3.12 | Reproducible, fast, cross-platform dependency resolution on aarch64 and CI; avoids system Python drift. |
| Path-filtered CI | Backend and Android gates run only when their paths change, saving VPS/CI resources and keeping failures attributable. |
| systemd service + Healthchecks.io watchdog | Simple, native restart policy on Ubuntu with external dead-man's-switch alerting. |
| VPS-side weekly walk-forward audit | US Binance HTTP 451 geo-blocks make US-hosted historical backtests unreliable; run them from the Mumbai VPS instead. |
| Decimal arithmetic for all accounting values | Eliminates binary floating-point drift in PnL, fees, funding, slippage, liquidation, and R-multiple calculations. |
| 14 bps round-trip fee split as 7 bps per side | Matches the mandatory conservative cost model while keeping opening and partial-close fees auditable. |
| Partial-TP entry fee/slippage allocated against remaining quantity | Prevents under-deducting entry costs on later partial closes and fixes the legacy partial-TP accounting bug. |
| Adverse fill + sqrt-impact slippage model capped at `max_bps` | Captures base spread plus size-dependent market impact without allowing unbounded slippage assumptions. |
| Funding sign: longs pay positive funding, shorts receive it | Uses the standard perpetual convention so cost attribution matches exchange cash flows. |
| Closed-candle feature construction and future-bar mutation test | Enforces strict causality and catches accidental repainting/lookahead regressions. |
| Pure NumPy GARCH/HRP instead of TA-Lib | Avoids C-compiler-dependent packages while preserving deterministic, testable volatility and allocation math. |
| Fractional Kelly and volatility scalar both capped | Prevents legacy Kelly overflow while limiting position size under high-volatility regimes. |
| Hard `-3R` daily / `-6R` weekly halt plus loss cooldown | Enforces the live-safety drawdown kill switch as deterministic engine state, independent of UI or data layers. |
| Daily/weekly risk halts clear on their period boundary; explicit `/kill` remains persistent | Lets the walk-forward audit resume after a daily loss cap while preserving a manual, restart-safe live kill state. |
| `pydantic-settings` with hard-locked `SHADOW_PAPER_MODE=True` | Centralizes typed configuration from `.env` while making accidental live-capital activation impossible in this phase. |
| SQLite WAL in `data_cache/apexquant.db` | Provides durable local candle/funding cache, paper positions, trade audit trail, R tracker, and bot state without an external database. |
| Admin-only Telegram commands with offline `handle_update()` | Enforces a single authorized operator while allowing deterministic tests without network access or bot tokens. |
| REST backfill on WebSocket reconnect + path-filtered message handling | Prevents missed closed candles and duplicate processing during transient Binance stream failures. |
| Conservative baseline trade stats for backtest/runner sizing | Avoids small-sample Kelly estimates shutting sizing to zero after an early losing streak while keeping fractional-Kelly and risk caps active. |
| Public Binance endpoints only | Satisfies shadow-paper scope and prevents credential exposure or authenticated order placement before the live gate. |
