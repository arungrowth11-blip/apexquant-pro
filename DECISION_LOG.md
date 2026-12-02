# DECISION_LOG.md

| Decision | Rationale |
| --- | --- |
| 3-wall isolation (`backend/engine/`, `backend/data/`, `android/`) | Keeps pure quant math deterministic and independently testable; prevents UI/data concerns from contaminating strategy logic. |
| `uv` with Python 3.12 | Reproducible, fast, cross-platform dependency resolution on aarch64 and CI; avoids system Python drift. |
| Path-filtered CI | Backend and Android gates run only when their paths change, saving VPS/CI resources and keeping failures attributable. |
| systemd service + Healthchecks.io watchdog | Simple, native restart policy on Ubuntu with external dead-man's-switch alerting. |
| VPS-side weekly walk-forward audit | US Binance HTTP 451 geo-blocks make US-hosted historical backtests unreliable; run them from the Mumbai VPS instead. |
