# Sports meta prototype: forward paper workflow

The NFL prototype now has a forward-observed paper ledger in `sports_meta/paper.py`. It stores immutable quote and user-prediction snapshots, creates read-only quarter-Kelly paper proposals, and accepts later score-based settlements. It has no sportsbook connector and cannot place a real bet. It does not import or mutate another module's bankroll.

## Current status and evidence

The end-to-end forward capture on 2026-11-17 ingested 29 event forecasts, 29 quote records, and 29 prediction records. The paper ledger created 16 proposals and reserved 95.03 simulated units of its persistent 1,000-unit starting equity; 13 candidate events had no proposal. On 2026-11-26, `capture-schedule` (`data/sports-meta-runs/settle-20261125`) and `paper-settle-schedule` settled 11 finished games (`settled_count=11`, `equity=1082.9305`, `cash=1059.8005`, `reserved=23.13`, 5 open proposals awaiting scores). See the [run summary](../data/sports-meta-prototype/forward-20261117/paper-run.json), [forecast manifest](../data/sports-meta-prototype/forward-20261117/forecast.json), [input snapshot](../data/sports-meta-prototype/forward-20261117/forecast.paper.json), and [schedule snapshot manifest](../data/sports-meta-prototype/forward-20261117/snapshot.json).

The captured quote feed is attributed to `nflreadpy.load_schedules`; its source publication time is unknown/null. The observed time records when the local system acquired the source snapshot. Treat this as a forward-observation plumbing demonstration, not verified sportsbook prices. Promotion remains unauthorized.

The historical evaluation is research only and is not realized betting evidence. Held-out meta-model Brier scores were 0.2030 vs market 0.2000 for 2024 and 0.2115 vs 0.2112 for 2025. Quarter-Kelly research simulation ended at 811.48 units (-18.85%) with 26.43% maximum drawdown across 288 simulated bets. These results do not establish a forecasting edge; the [validation report](../sports_meta/tests/evidence/prototype/validation.md) records the temporal split and limitations.

## Ledger contract

Import a UTF-8 JSON snapshot no larger than 1 MiB. Its root has exactly `quotes` and `predictions` arrays; either array may be empty, but the snapshot cannot be empty. Caller-supplied `observed_at` or `decision_at` fields are rejected. The ledger stamps observation and ingestion times using its UTC clock, hashes the canonical validated content, and preserves the first observation for each immutable quote/prediction ID. Re-importing identical content is idempotent. To publish a new quote version, use a new `quote_id`; reusing an ID with changed content fails closed.

Quote rows have exactly `quote_id`, `event_id`, `market`, `home_win_decimal`, `away_decimal`, `event_start_at`, `source`, and nullable `source_published_at`. This prototype supports only `market="home_win"`. Decimal odds must be finite and greater than 1. Prediction rows have exactly `prediction_id`, `event_id`, `market`, `p_home_win`, `model_artifact_id`, `trained_through_at`, and `calibrated_through_at`. Probabilities are finite in `[0,1]`; both model cutoffs must be no later than snapshot observation and proposal decision time.

The SQLite ledger uses an immutable manifest and append-only quote, prediction, proposal, and settlement tables. Database triggers reject updates and deletes. A starting equity (default 1,000 simulated units) is captured once per ledger; reopening with a different amount fails. Available cash, reserved exposure, and equity are derived from the original equity, open paper stakes, and settled P&L.

At proposal time, the module uses the latest quote observed by the decision clock. It skips started events, stale quotes, future-observed predictions, invalid cutoffs, and outcomes below the edge threshold or with no positive Kelly stake. The quote age is configurable up to 900 seconds, defaulting to 300. By default, `proposal()` blends `p_home_win` toward the Power-devigged quote probability (`market_shrinkage=0.5`, fallback `0.5` only if devigging fails) and requires `edge >= min_edge` (`min_edge=0.02`), recording those guard values and probabilities in the append-only `proposal_metadata` table. For home and away outcomes it computes full Kelly from the adjusted model probability and decimal price, applies quarter-Kelly sizing, caps a stake at 2% of current equity, and caps total open exposure at 20% of equity. One event can have only one open proposal. An identical retry returns the existing proposal; another open proposal for the same event cannot be created. Proposal and settlement rows are permanently marked paper-only.

Settlement accepts explicit nonnegative integer home/away scores, a source, and optional source publication time; the ledger creates `outcome_observed_at` from its clock. Settlement before `event_start_at + min_settlement_delay_seconds` (default `14400` seconds / 4 hours) or before a stated source publication time is rejected so in-progress scores cannot poison the append-only ledger. A proposal can be settled once. An identical settlement retry returns the original row; conflicting scores/source fail. A tied score is recorded as a push.

## CLI runbook

Run from the repository root. Use a new directory/name for every capture, forecast, or evaluation; published artifacts are immutable. The existing frozen model lives in `data/sports-meta-prototype/evaluation`.

```sh
PY=sports_meta/.venv/bin/python
$PY -m sports_meta capture-schedule --output data/sports-meta-runs/run-001 --allow-network
$PY -m sports_meta forecast-nfl --snapshot data/sports-meta-runs/run-001/schedules.parquet --artifacts data/sports-meta-prototype/evaluation --output data/sports-meta-runs/run-001/forecast.parquet
$PY -m sports_meta paper-ingest --ledger data/sports-meta-prototype/paper.db --snapshot data/sports-meta-runs/run-001/forecast.paper.json
$PY -m sports_meta paper-status --ledger data/sports-meta-prototype/paper.db
```

Complete automatic quote import within five minutes of capture. The `.paper.json` bridge checks its hash against adjacent forecast metadata and checks the original acquisition age at import; an expired file requires a fresh capture. Generic manually prepared snapshots rely on the operator truthfully supplying currently observed inputs. Upstream schedule odds are not a verified executable sportsbook quote feed.

Select an event from the forecast, then use `paper-propose --ledger PATH --event EVENT_ID` (or `paper-propose-all --ledger PATH [--quote-max-age-seconds N] [--min-edge X] [--market-shrinkage Y]` for all eligible events). Inspect proposals with `paper-proposals --ledger PATH [--open]`. This reserves simulated funds only. Later, after independently confirming a final score, use `paper-settle --ledger PATH --proposal ID --home-score N --away-score N --source SOURCE` or `paper-settle-schedule --ledger PATH --snapshot <schedules.parquet>` (which verifies an adjacent `snapshot.json` sha256 if present and settles open proposals with non-null integer scores once `min_settlement_delay_seconds` has elapsed). No automated scheduler is installed; do not submit a partial/in-progress score.

In `sports_meta/markets.py` and `sports_meta/nfl_evaluation.py`, `fit_market_anchored_meta` adds a market-anchored meta-model (`p_meta_anchored`) that uses `logit(p_market)` as a fixed offset (`w_market = 1.0`) and strongly L2-regularized residuals on `logit(p_base) - logit(p_market)`, leaving the frozen `p_meta` primary model and historical protocol intact. In `sports_meta/bankroll.py`, `paper_ledger` shrinks toward `power_devig` market probability (rather than `0.50`) and supports an optional `min_edge` (default `0.0`).

To reproduce historical results in new artifact directories:

```sh
$PY -m sports_meta evaluate-nfl --snapshot data/sports-meta-prototype/schedules.parquet --output data/sports-meta-runs/evaluation-001
$PY -m sports_meta evaluate-bankroll --predictions data/sports-meta-runs/evaluation-001/predictions.parquet --model-report data/sports-meta-runs/evaluation-001/report.json --output data/sports-meta-runs/validation-001
```

This evaluation is the binary NFL moneyline milestone. News triage, continuous-target CQR/copulas, and DFS optimizers remain separately exercised modules; this report does not validate their predictive performance on real contests.

## Python interface

```python
from sports_meta.paper import PaperLedger

with_snapshot = PaperLedger("data/paper.sqlite")
manifest = with_snapshot.ingest_snapshot_file("quotes-and-predictions.json")
proposal = with_snapshot.proposal(event_id="2026_11_IND_HOU")
status = with_snapshot.status()
history = with_snapshot.proposals()
```

`ingest_snapshot` accepts an already parsed mapping under the same strict contract. `proposal` takes only `event_id` and optional `quote_max_age_seconds`; callers cannot pass or reset a bankroll. `settle(proposal_id=..., home_score=..., away_score=..., source=..., source_published_at=...)` records the later outcome. The implementation exports plain data mappings so CLI and later portfolio integrations can consume them without direct ledger coupling.

## Verification

The paper workflow tests cover strict schemas, JSON size/key limits, generated observation times, content hashes, first-observation immutability, cutoffs, stale/started-event filters, market-anchored shrinkage and `min_edge` proposal guards, quarter-Kelly sizing, per-bet and total-exposure caps, duplicate events/retries, settlement delay/timing/idempotency/conflicts, CLI schedule settlement, and append-only database rules. The repository's isolated sports-meta suite passed 93 tests in the latest reported run. See [test and prototype evidence](../sports_meta/tests/evidence/prototype/validation.md).
