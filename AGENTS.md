# AGENTS.md

## 3-Wall Isolation
- `backend/engine/`: pure math, strategy, and risk only. Zero network calls, zero DB calls, zero filesystem I/O, zero environment/secrets access. Do not import `aiohttp`, `sqlite3`, `requests`, `dotenv`, or any I/O client here.
- `backend/data/`: Binance/CoinDCX feeds, SQLite persistence, Telegram notifications, and Healthchecks integration only. All credentials come from `.env` or GitHub Secrets; never hardcode them.
- `android/`: Kotlin/Jetpack Compose UI only. Never touch `backend/engine/` during UI or data tasks unless explicitly instructed. Never touch `backend/data/` during engine or UI tasks.
- Cross-wall communication happens through explicit typed interfaces (`pydantic` models) owned by the caller; the engine never imports from `data` and `data` never contains trading logic.

## Runtime Lock
- Python 3.12 only, managed via `uv` and pinned in `pyproject.toml` (`requires-python = ">=3.12"`).
- Use `uv sync --dev`, `uv run ruff check backend/`, and `uv run pytest backend/tests/ -v`.
- Never add C-compiler-dependent packages (specifically TA-Lib). Prefer pure-Python/numpy/pandas implementations.

## Math Unit-Test Shield
- Every PnL, fee (0.14% round-trip), funding, slippage, liquidation, and non-repainting indicator function must have deterministic unit tests in `backend/tests/`.
- Tests must use fixed inputs and expected values, with no network, clock, or randomness dependencies.

## Security
- Zero secrets in code. All credentials come from `.env` or GitHub Secrets.
- Never read, print, copy, or commit `.env`, `.key`, `.pem`, or secret tokens.
- Never place credentials in logs, tests, fixtures, or error messages.

## 3-Strike Circuit Breaker
- If the same build/test error fails 3 times, stop blind edits, report the exact root cause, and wait for human review.

## Live Safety
- Mandatory 14-day live shadow-paper mode before deploying with real capital.
- Hard drawdown kill-switch: -3R daily, -6R weekly.
