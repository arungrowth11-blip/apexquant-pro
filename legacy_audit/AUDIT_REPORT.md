# Legacy Bot Audit Report

Target: `/home/ubuntu/power-crypto-bot`
Mode: read-only. No file, process, service, or running bot was modified, stopped, or restarted. No credential file was opened; secret values are never reproduced here.

## 1. Runtime Status & Resource Health

### Observed services and processes

| Unit / process | State | Evidence | Health read |
| --- | --- | --- | --- |
| `crypto-bot-v2.service` | active, running | PID 1485214, `live_bot_v2.py`, running since 2026-09-16, 0 restarts | Stable process, but one per-engine task can die silently; `main()` only waits on `shutdown_event` (`live_bot_v2.py:199-201`). |
| `crypto-bot.service` | activating, auto-restart | PID changes every ~35s, 24,110 restarts | Broken. Repeated `ImportError` from the bundled scikit-learn `libgomp` shared object: `cannot allocate memory in static TLS block`; `status=1/FAILURE`. |
| `crypto-bot-monitor.service` | active, running | PID 1480158, `health_monitor.py`, running since 2026-09-16, 0 restarts | Alive; reports every 12h and scans logs every 5m (`health_monitor.py:277-310`). Treats journal text as UTC and injects unescaped text into Telegram HTML (`health_monitor.py:130-139,260`). |
| `crypto-optimizer.service` | inactive, dead | `run_optimizer.sh`, last start 2026-11-30 | Weekly optimizer is not running on schedule. |
| PM2 `crypto-web-app` | online | `crypto-web-app`, 227+ restarts, ~102 MB | Node wrapper is up but restart count signals repeated instability. |
| Streamlit dashboard | running | PID 105336, `dashboard.py`, port 8501, uptime 142 days | Long-lived; serves unauthenticated UI. |

### Resource health

- `crypto-bot-v2.service` uses ~402 MB RSS against a 2 GB systemd cap, 7 tasks, effectively 0% CPU. It is not currently compute-bound.
- A second Streamlit process holds ~123 MB; MySQL ~124 MB. Host CPU is low (~12%).
- `live_bot_v2.py` logs a Telegram `getUpdates` HTTP request roughly every 10 seconds (`httpx` INFO lines). This is noisy, rate-limit-relevant chatter, not a strategy error.
- Recent v2 journal lines contained no `ERROR`/`TRACEBACK`; the dominant failure is the v1 `crypto-bot.service` restart loop.
- Multiple SQLite databases are live or stale: `funding_rates.db` (~8.9 MB), `hmm_momentum.db` (~0.8 MB and recently modified), `funding_arb.db`, `pairs_arb.db`, `covered_call.db`, `residual_momentum.db`, `trades.db`, plus several archived `trades_*.db`. There is no single source of truth.

### Security findings

- `.env`, `backup_final/.env`, and `bot token.txt` exist in the legacy repository and are tracked; no contents were read. They must be purged from history and rotated.
- `check_models.py:3` contains a hardcoded API credential (value redacted; rotate and delete).
- API keys are placed in URLs at `sentiment.py:39-46`, `news_analyst.py:46-53`, and `sentiment_simulator.py:24`; this leaks credentials through proxy logs, exception strings, and HTTP clients.
- Journald logs for the failing service and the v2 bot contain Telegram API URLs with a live token. Use secret redaction in logging and restrict journal access.
- `bot_code_auditor.py:58-69` writes detected secrets into `bot_audit_report.txt`; `codebase_scanner_v2.py:57-70,85-87` dumps source/config context into reports. These tools are credential-leak hazards.
- `dashboard.py` is exposed without authentication (`live_bot.py:448-455`, `dashboard.py:126-127`).

## 2. Architecture Verdict

Verdict: **modular-looking on disk, spaghetti in execution**.

There are nominally separate files (`engines/`, `lib/`, risk, data, reporting), but no enforced boundaries:

- `live_bot_v2.py:68-114` constructs five engines; each engine owns its own network fetch, SQLite state, position lifecycle, and Telegram alerts. There is no pure decision layer. `FundingArbEngine._harvest` (`funding_arb_engine.py:325-413`) is representative: fetch + state write + notification + PnL in one method.
- `RiskManager` performs filesystem and SQLite I/O (`risk_manager.py:41-51,66-81,211-254`) and lives in the same layer as trading math. It cannot be unit-tested deterministically.
- v1 is worse: `live_loop()` (`live_bot.py:203-527`) spawns roughly a dozen independent loops sharing mutable state with no supervisor. `trading_task = asyncio.create_task(live_loop(app))` (`live_bot.py:551`) is never awaited or monitored; if it dies, Telegram stays alive and trading stops silently.
- The dashboard reads `trader.positions` from another thread (`dashboard.py:96-124`) while the bot mutates it; no locking.
- Duplicate and divergent stacks coexist: v1 (`live_bot.py` + `trades.db` + `equity.txt`) and v2 (five engines + five isolated DBs). `watchdog.py:8` and `close_expired.py:7` only understand v1 state; `commands.py` reports v1 while `health_monitor.py` reports v2 DBs.
- Maintenance scripts rewrite live source with regex (`fix_code_quality.py:47-59`, `remove_unused_imports.py:101-117`, `quant_core_upgrader.py:33-56,57-92`) with no backup or review gate. `find_unused_files.py:13-39,81` even lists `live_bot_v2.py`, `health_monitor.py`, and `check_side_in_db.py` as deletion candidates.
- `backup_final/` is a second repository inside the repository, with incompatible schemas and broken imports (`backup_final/live_bot_backup.py:4`).

This architecture is not a refactor candidate for direct import into `backend/engine/`: it violates the 3-wall isolation contract at almost every entry point.

## 3. Quant & Strategy Flaws

### PnL, fees, slippage, funding, liquidation

- `PaperPosition.close()` computes raw price PnL only (`paper_trader.py:117-125`). No 0.14% round-trip fee, no slippage, no funding, no liquidation. All five v2 engines book gross PnL (`funding_arb_engine.py:385-390`, `hmm_momentum_engine.py:367-370`, `pairs_arb_engine.py:250-257`, `covered_call_engine.py:240-251`, `residual_momentum_engine.py:464-467`).
- A cost model exists but is unused: `lib/liquidity_slippage.py:92-262` (`estimate_slippage_bps`, `compute_fees`, `total_round_trip_cost`, `is_trade_viable`, `adjust_size_for_slippage`) and `friction_model.py:44-104` (`calculate_net_pnl`). `friction_model.py:11` uses 4.5 bps per side = 9 bps round-trip, misaligned with the mandated 14 bps.
- Funding is a fixed `0.0001` per 8h on entry notional (`friction_model.py:87-91`) and `rate*3*365` annualization elsewhere (`funding_arb_engine.py:182,363`); real `fundingTimestamp`, mark price, and signed rate history are ignored. `lib/thermodynamic_signals.py:264-272` fills the entire funding history with the current rate.
- `funding_arb_engine.py:342-358` back-credits 8h funding whenever `now - last_credit_at >= 8h`, ignoring settlement timestamps; delayed or restarted loops can double-count or miss payments.
- No liquidation, maintenance margin, margin-call, gap-fill, or bankruptcy model exists anywhere. `funding_arb_engine.py:46,258` runs 3x leverage on the perp leg with only a 70% margin cap.
- `ExecutionAgent.calculate_dynamic_leverage()` (`execution_agent.py:52-57`) uses `5.0 / (atr / 100)`, assuming ATR is always around $100; dimensionally wrong for most symbols. The agent is never called on normal execution paths (`live_bot.py:244-249`).
- `ExchangeConnector.create_order()` is routed through the retry wrapper (`exchange_connector.py:141-142`). Retrying a timed-out, non-idempotent order can duplicate fills; no `clientOrderId` or reconciliation.

### Repainting and lookahead bias

- `signal_generator.py:787-814` computes entry on `df.iloc[:-1]` (prior close) while regime (`391`), HTF/LTF trend (`433`), and BTC filter (`449-473`) use the current bar's `iloc[-1]`: mixed information sets and one-bar lookahead. `generate_signal_from_df` passes the same dataframe as both HTF and LTF (`:121-122`), so the claimed multi-timeframe confluence is fictitious.
- `signal_generator.py:454` calls a 4-bar change a "4h" change on a 1h frame.
- `strategies.py:48-123` and `probability_scorer.py:28,37-38,51,71,92` use the current, possibly unclosed bar in `rolling(...).iloc[-1]`. `VolumeProfileAnalyzer` is called with the full frame including the current bar (`signal_generator.py:603`).
- `lib/kalman_hmm_fusion.py:74-116` is an RTS smoother with a backward pass; `analyze_series` (`:194-220`) emits historical signals from smoothed values — explicit lookahead (offline only).
- `lib/thermodynamic_signals.py:238-274` backfills historical funding with the current rate and aligns spot/perp positionally, not by timestamp.
- `advanced_mtf.py:31-47,79-97` aggregates 5m-to-1d scores with concurrent fetches and no timestamp alignment; daily bars repaint throughout the session.
- `engines/pairs_arb_engine.py:148-167` aligns ETH/BTC positionally; `pairs_trader.py:96-100,126` subtracts close series by row index without timestamp joins.
- EMA200 is requested from only 150 candles by default (`signal_generator.py:364`), so it is partly initialization artifact.

### Indicator correctness

- RSI is SMA-based (`.diff().clip().rolling(14).mean()`) in `signal_generator.py:207-212`, `strategies.py:28-33`, `probability_scorer.py:137-142`, `advanced_mtf.py:90-95`, and `hmm_momentum_engine.py:209-212`; Wilder smoothing is required for standard RSI.
- ATR uses `tr.ewm(span=period, adjust=False)` (`signal_generator.py:817-820`, `strategies.py:36-39`, `regime_filter.py:110-112`, `hmm_momentum_engine.py:215-220`). Wilder ATR corresponds to `span=2*period-1`; the current code is roughly 2x too fast.
- `regime_filter.py:58-61` computes a 100-bar percentile from a 50-bar minimum window; `poc = close.rolling(20).apply(lambda x: x.value_counts().idxmax())` (`:65`) is effectively the latest unique float price, and `in_value_area` (`:66`) is dead code.

### Train/test leakage and overfitting

- HMM trains on 250 daily bars and immediately predicts on the same array (`hmm_momentum_engine.py:154-165`, `lib/hmm_regime_detector.py:64,90`); state labels are mapped from in-sample returns. No holdout or walk-forward.
- Residual momentum fits beta on the last 168h and scores residuals over the last 72h (`engines/residual_momentum_engine.py:222-243`), i.e. scoring on a subset of the fit window. `RangeIndex` reindexing (`:185,196,234`) discards timestamps.
- `lib/ofi_predictor.py:12-15` claims "Purged K-fold" but `train()` (`:204-251`) has no purge, embargo, or label horizon.
- The only real rolling forecast is `lib/garch_volatility.py:121-140`; its fallback at `:138` omits the `sqrt(365)` annualization used at `:97`.
- `train_breakout_model.py:74-78` and `breakout_predictor.py:153-171` train on the full sample with no validation split, early stopping, or calibration. Labels use `abs(future_return) > 0.02` (`:36`), i.e. volatility, not direction.
- Training universes use today's top-volume symbols (`train_breakout_model.py:62-68`, `save_training_data_npz.py:6-15`, `run_backtest.py:8`): survivorship bias.
- `save_training_data_npz.py:20-28` prepends fetched blocks, producing reversed chronological order, and does not save timestamps.

### Backtest and optimizer invalidity

- `backtest_engine.py:60-66` runs through `PaperTrader`, so no fees, funding, slippage, or liquidation. Costs are only in a separate post-hoc analyzer.
- `backtest_engine.py:30` requests 20,000 hourly candles without pagination; Binance caps history, so date-filtered runs (`run_backtest.py:9-10`) are likely empty.
- `backtest_engine.py:46-55` returns the same 1h frame for every "timeframe", so the MTF test is fake. The BTC filter fetches the tested symbol instead of BTC (`signal_generator.py:450-454`).
- `optimizer_v4.compute_pnl_for_params()` (`optimizer_v4.py:49-86`) rescales already-realized PnL by stop/TP distance ratios; it does not re-simulate paths. TP2/TP3 are accepted but unused (`:98-114`). Reason matching only handles `stop_loss`/`take_profit` strings (`:78-84`), so `chandelier_stop`, `sl`, and other exits are untouched. It maximizes total PnL, not risk-adjusted return or drawdown.
- `analyze_rr_optimizer.py:33-99` repeats the same post-hoc scaling flaw. No walk-forward, purge/embargo, bootstrap, deflated Sharpe, or multiple-testing correction exists.

### Position sizing and risk holes

- `risk_manager.py:184` multiplies size by leverage after dividing risk by stop distance, so stop-loss loss becomes `leverage x` the intended risk budget.
- `strategy_manager.py:93-99` computes a weight-adjusted `pos_details` then discards it; `trader.open_position(...)` ignores the sizing. It mutates shared `cfg.base_risk_per_trade` without `try/finally`.
- Two incompatible Kelly implementations: `InstitutionalQuantCore.calculate_kelly_size` uses half-Kelly (`risk_manager.py:19-23`), while `RiskManager.kelly_fraction` uses full Kelly on raw `pnl_pct` (`:98-117`).
- `portfolio_manager.py:39` assumes a hardcoded $200 position; `update_sector_exposure` is never called from the signal path (`signal_generator.py:386-389`), so sector limits are inert.
- `whale_strategy.py:96-103` inserts directly into `trader.positions`, bypassing `can_open`, max-concurrent, daily loss, and `RiskManager` sizing; it also shares `equity.txt`, risking double-counting and corruption.
- `risk_manager.py:56` sets `circuit_breaker=False` and nothing sets it true; `InstitutionalQuantCore.check_circuit_breaker()` (`:32-35`) is never called. `RiskManager.daily_pnl` (`:55`) is never updated, so `max_daily_loss_pct` (`:143`) is dead; `PaperTrader.daily_pnl` resets on restart (`paper_trader.py:175`). There is **no -3R daily / -6R weekly kill switch**. `risk_manager.py:239-242` even widens stops after frequent stop-outs (x1.15), increasing risk.
- v2 does not use `RiskManager` at all, so the five engines have no cross-engine net/gross exposure or correlation cap. `base_engine.py:103-121` compounding has no zero/negative-equity floor.
- `paper_trader.py:86-99` halves size at TP1 but records no partial PnL; `close()` books the final PnL on `initial_size` (`:117-125`). The same defect exists in `backup_final/paper_trader.py:42,47,83-92`.
- `backtest_engine.py:68-76` ignores open positions at the end of a run; `daily_pnl` is cumulative, not daily.
- External closers `watchdog.py:17-44` and `close_expired.py:17-33` mutate DB rows without updating in-memory positions, equity, or daily PnL, and can book fake zero-PnL closes on fetch failure (`:26-35`).

### Static thresholds and dead logic

- Hardcoded, uncalibrated constants dominate: funding thresholds (`funding_arb_engine.py:37-39,47`); HMM TP 5R/8R/12R vs 2R SL (`hmm_momentum_engine.py:35-36`); pairs z 2/0.5/3.5 and ADF p<0.10 (`pairs_arb_engine.py:45-46,174,305`); copula multipliers (`lib/copula_risk.py:245-250,272-276`); thermodynamic JE/basis/entropy cutoffs (`lib/thermodynamic_signals.py:140,179-196`); 30 bps slippage skip (`residual_momentum_engine.py:367-368`); RSI/BTC/OBI/sentiment/ML thresholds and session multipliers (`signal_generator.py:199-202,239-247,249,461-543,753,772`).
- `signal_generator.py:645` checks `'breakout_predictor' in filters_passed`, but the success path (`:379-383`) never appends it, so 10% of strength score is permanently zero. `_compute_confidence` (`:249-276`) is dead; live confidence uses RSI only (`:620-626`).
- `data_collection_mode` (`signal_generator.py:40,417-424,599,725`) bypasses macro, sentiment, and dark-pool filters; if enabled live, safety is reduced.
- `macro_guard.py:34-38,45-49` uses the forming candle, references non-Binance-futures symbols (`SP500USDT`, `DXYUSDT`, `:14-15`), and fails open on errors (`:55-58`).
- `market_data.py:76-77` checks `isinstance(data, list)` against a combined-stream envelope, so `_volumes` stays empty; after 300s the watchlist becomes empty and cancels every kline task (`:84-85,93-105`). The feed silently empties after ~5 minutes.
- `whale_alert.py:90` defines `_run` nested inside `_build_url` due to indentation; `start()` calls a nonexistent method (`:76`) and a nonexistent `_cleanup_loop()` (`:77`). The websocket whale detector cannot run.
- `report_generator.py:11` uses SQLite `date(closed_at)` on Unix epoch integers, which are interpreted as Julian days; daily reports never match.
- `exchange_connector.py:119-121` computes cache age from the last candle open timestamp instead of `fetched_at`, making the 180s TTL dimensionally wrong.

## 4. Salvageable Assets

Treat these as **algorithms to re-implement behind pure typed interfaces**, not files to copy verbatim.

### Engine-worthy math (move to `backend/engine/` after correction)

- `lib/garch_volatility.py:40-80` fit + EWMA fallback; `:121-140` rolling forecast (fix missing annualization in fallback); `:143-171` vol-target sizing.
- `lib/hrp_allocator.py:28-149` hierarchical risk parity (`_get_cluster_var`, `_quasi_diagonalize`, `_recursive_bisection`, `hrp_weights`); `:196-218` turnover helpers.
- `lib/liquidity_slippage.py:92-262` complete cost model (fees, slippage, size adjustment, viability); wire 14 bps round-trip and add tests.
- `friction_model.py:44-104` `calculate_net_pnl` (base for cost-aware PnL).
- `lib/copula_risk.py:30-79,85-167` tau mapping, tail dependence, VaR/CVaR/CDaR.
- `lib/portfolio_metrics.py:13-30,47-102` Sharpe, max drawdown, Telegram formatting (reporting only).
- `lib/kalman_hmm_fusion.py:34-59` `KalmanFilter2D` and `:223-231` `regime_aware_size`; do **not** reuse the backward smoother in live paths.
- `lib/ofi_predictor.py:53-145,278-313` OFI feature/aggregation logic (after adding purge/embargo).
- `lib/thermodynamic_signals.py:48-84` `compute_basis`, `estimate_kappa` (only with real timestamped funding history).
- `engines/covered_call_engine.py:141-161` Black-Scholes call and strike finder (replace fabricated IV and `r=0` with market inputs).
- `pairs_trader.py:45-65` `_test_cointegration`, `:67-84` `_estimate_half_life` (fit on train window, align timestamps).
- `risk_manager.py:98-127,179-209` Kelly fraction, `round_size`, position sizing core (remove I/O, fix leverage risk and daily/weekly loss).
- `regime_filter.py:97-112` and `strategies.py:27-39` ATR/ADX concepts after Wilder correction and closed-bar gating.
- `signal_generator.py:191-204` `_classify_trend`, `:206-212` `_calc_rsi`, `:816-820` `_calc_atr`, `:787-814` `_find_entry` (closed bars only, separate HTF data).
- `volume_profile.py:10-76` `get_sl_tp_levels` (use typical price and volume distributed over candle range; calibrate out-of-sample).
- `breakout_predictor.py:41-107` `_compute_features` (after indicator fixes).
- `old_pattern_detector.py:97-279` individual geometric pattern detectors (attach candle timestamps; replace hardcoded success rates with tested cost-adjusted stats).
- `scripts/update_weights_from_log.py:46-53,56-68` filter-weight updater (add time decay, sample minimums, OOS validation).
- `fetch_data.py:54-64` EMA helper (pure math extraction).

### Data-worthy modules (move to `backend/data/` after hardening)

- `exchange_connector.py:25-37` `TokenBucket.consume`; `:88-109` `_fetch_with_retry` for reads only; `:66-76` `close`. Never retry order creation through this path.
- `exchange_factory.py:9-29` `get_exchange` / `close_all` with locking and credential-aware keys.
- `config_loader.py:227-419` `BotConfig.from_env` typed schema (split secret loading into a dedicated loader).
- `trade_logger.py:74-145` SQLite writer (fix timestamp types and atomic multi-step updates).
- `health_monitor.py:143-262` `build_health_report` (fix timezone handling and HTML escaping; feed to Healthchecks.io).
- `live_ticker.py:20-38` reconnect loop (add backoff and proper `stop()`).
- `telegram_alerter.py:15-23` `send_message` (add retry/backoff; isolate callbacks via queue).
- `backup_final/telegram_alerter.py:15-23`, `backup_final/exchange_factory.py:5-29`, `backup_final/config_loader.py:148-240`, `backup_final/sentiment.py:26-63`, `backup_final/market_data.py:115-118`, `backup_final/orderflow.py:58-66` as reference implementations only.
- `backtest_engine.py:82-109` `_save_results` (metadata persistence only; not a backtester).
- `analyze_historical_friction.py:19-165` `analyze` (reporting harness after parser/side fixes).
- `optimizer_v4.py:15-47`, `analyze_rr_optimizer.py:10-31` trade loaders only; do not reuse the optimizers.

### Do not revive

`backup_final/live_bot_backup.py:4` (broken import), `backup_final/dashboard_old.py`, `backup_final/signal_generator_backup.py`, `backup_final/ml_signals.py`, `backup_final/portfolio_allocator.py`, `backup_final/optimizer_v3.py`, `backup_final/trade_logger.py` (incompatible schema), `backup_final/test_*.py`, `bot_code_auditor.py`, `codebase_scanner_v2.py`, `find_unused_files.py`, `fix_code_quality.py`, `remove_unused_imports.py`, `quant_core_upgrader.py`, `whale_alert.py` (broken method nesting), and the current `optimizer_v4.py` / `analyze_rr_optimizer.py` optimization logic.

## 5. Final Verdict: Clean Rewrite in the 3-Wall Architecture

**Clean rewrite, not refactor.**

Retrying to patch this codebase would inherit unsafe defaults, mixed information sets, dead safety checks, two accounting systems, credential leakage, and a service that is currently in a 24,000+ restart loop. The salvage list above is valuable as *specification and reference math*, but the files themselves must not be imported into `backend/engine/`.

Recommended target shape:

1. `backend/engine/`: pure, deterministic PnL/fee/funding/slippage/liquidation functions, non-repainting indicators, risk limits, sizing, and walk-forward scoring. No I/O, no config globals, no clock.
2. `backend/data/`: Binance/CoinDCX feeds, SQLite persistence, Telegram alerts, Healthchecks.io watchdog, secret loading, retries, and typed event models.
3. `android/`: Compose UI consuming typed API/DTO models only; never import engine internals.
4. Deterministic tests in `backend/tests/` must cover every monetary function before any paper or live deployment, including the mandated 14 bps round-trip fee and -3R/-6R drawdown kill-switch.
5. Enforce the 14-day live shadow-paper gate before real capital. Keep the legacy bot isolated until the new stack is verified; do not reuse its `equity.txt` or DBs as authoritative state.

Priority sequence for the rewrite: cost/PnL engine with tests -> closed-bar indicator layer -> event-driven backtester with walk-forward -> typed risk and kill-switch -> data adapters -> paper mode -> UI -> deployment.
