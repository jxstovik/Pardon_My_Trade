# Sports meta-modeling architecture state

## Current position
- Date: 2026-11-17
- Phase 1: complete for the bounded local lakehouse milestone, including live NFL/NBA/MLB adapter smoke tests.
- Phases 2–5: implemented and exercised locally; engineering validation complete for the documented scope.
- NFL moneyline research prototype: real historical model and bankroll evaluation completed; forward paper capture/forecast/reservation flow verified.
- Promotion: research/paper only. Meta-model does not demonstrate an advantage over market probabilities; historical quarter-Kelly loses money. No live wagering authorization.
- Next milestone: accumulate immutable forward observations and later outcomes for the frozen NFL model. Historical evaluation is insufficient for promotion because quote times/revisions are unknown. DFS and news modules retain their separately tested prototype scope.

## Environment
- Node 26.13.1 / npm 11.20.0: `~/.local/share/nodejs/node-v26.13.1-linux-x64`, linked from `~/.local/bin`.
- Persistent Python 3.14 environment: `sports_meta/.venv/`; installed CPU dependencies are recorded in `sports_meta/requirements-cpu.lock`.
- Qwen3.5-4B Q4_K_M model: `data/sports-meta-models/`; immutable model revision and SHA256 in `model-source.json`.
- Local data and model binaries are gitignored. Existing unrelated PMT changes were preserved.
- Sol handled lakehouse, providers, base learners, and markets; Terra supplied independent QA; Luna implemented strict news contracts. Subagents hit usage limits; root completed review, CPU SemIf integration, optimizers, and final verification.

## Resource policy
- 16 GiB target laptop; CPU only. Run ingestion, model training, and local LLM inference sequentially.
- ETL: 4 GiB sampled process-tree RSS budget, DuckDB 2 GiB / two threads, bounded Arrow batches and disk spill. A 1,000,000-row ingestion/scan passed at 933,371,904 bytes sampled RSS in 153.740 seconds.
- Provider children: Linux 3 GiB virtual address-space cap, 90 CPU seconds, 120 wall seconds, 128 MiB file limit. NFL upstream loads a full season and schedule table; the child limits contain those eager operations. NBA is one player/week; MLB one batter/day.
- News inference: **separate 5 GiB sampled RSS budget**, 8 GiB virtual address-space cap for mapped model/library regions, 300 CPU seconds, bounded context/output, two CPU threads and zero GPU layers. The 4 GiB trial was terminated by its guard; the measured two-player run passed at 5,240,029,184 bytes (~4.88 GiB) in 49.46 seconds.
- RSS polling is evidence and a sampled termination guard, not a hard RSS cgroup. Short peaks may be missed; shared pages may be counted twice. Peak spill usage was not measured; zero files at the end does not prove no spill occurred.
- Primitive Arrow/Polars buffer sharing is demonstrated only at the specific tested handoff; the entire pipeline is not zero-copy.
- Pandas is an upstream/transitive dependency; project transformations use DuckDB/Polars. The narrow pybaseball boundary converts its response immediately.

## Implemented phases and evidence
| Phase | Implementation | Verification |
|---|---|---|
| 1 — Zero-copy lakehouse | Versioned schemas; vectorized idempotent ingestion; committed manifests; orphan isolation; compaction; bounded NFL/NBA/MLB acquisition and normalization; retained hashed acquisition snapshots and immutable run audits | 100k/1M stress; live NFL 56,949 rows, NBA 9, MLB 1; compaction 59 files to one preserving all 56,959 rows |
| 2 — CPU System One | Strict news JSON contract and optional llama.cpp HTTP backend; actual SemIf `--mode shared --backend llamacpp` native option scoring with pinned Qwen4B; generated-time availability | Strict typing/sum/quote/duplicate-key tests; real two-player CPU smoke; no GPU or torch installed |
| 3 — Base learners | LightGBM and Ridge; explicit odds-free feature allowlist; group-aware chronological folds; train-only imputation/scaling; bounded matrices; OOF provenance | Held-out label perturbation, feature/label time checks, event separation; synthetic demo 360 OOF predictions |
| 4 — CQR/copula/meta | MAPIE CQR with separate chronological calibration; Gaussian copula with PSD correlation validation and explicit inverse CDFs; Power/Shin root solvers; separate calibrated OOF-logit/market-logit logistic model | Chronological leakage tests, copula sampling checks, probability axioms, disjoint meta inference. Synthetic CQR coverage 53/60 at nominal 90%; descriptive only |
| 5 — MILP/Kelly | OR-Tools SCIP player-slot MILP; joint-scenario expected-log optimizer followed by quarter scaling; bounded Monte Carlo | MILP versus exhaustive small slate, analytical Kelly example, duplicate correlated assets, negative-edge abstention, quarter variance equals full variance/16 for one-period returns |

## Evidence register
- `sports_meta/tests/evidence/rss-phase1-million.json`: measured lakehouse source hashes and 100k/1M workloads. Its provider hash predates later audit-integrity fixes; the benchmark does not execute provider code.
- `sports_meta/tests/evidence/live-providers.json`: live acquisition requests, counts, normalized snapshot digests, current provider hashes, compaction results.
- `sports_meta/tests/evidence/semif-cpu-smoke.json`: actual model/runtime/probability outputs and resource measurement.
- `sports_meta/tests/evidence/integration-demo.json`: compact synthetic five-stage report.
- `sports_meta/tests/evidence/integration-resources.json`: sampled full demo resources.
- `data/sports-meta-demo/`: synthetic input Parquet, OOF predictions, meta predictions, complete report with fold provenance.
- Python suite: 85 passed in 4.12 seconds in the persistent environment (independent Terra final run).
- PMT: TypeScript lint/build pass; full host test run 464/465 pass. Existing unrelated Hermes regression: `tests/hermes-kickoff-jobs.py:42` expects `gpt-6-luna`, while `scripts/hermes-kickoff-jobs.py:23` pins `gpt-6.1-sol`. Left unchanged.

## Temporal and mathematical invariants
- Unknown historical publication never permits availability before actual observation. Backfilled live imports are unavailable to historical replay before observation.
- Feature revisions are filtered before ranking at each historical sample decision. One decision per feature identity is enforced in this milestone.
- Training labels must have arrived by the fold cutoff; event groups do not cross fold boundaries; feature preprocessing is fitted only on training rows.
- News-derived features become available after inference finishes, not at the earlier article publication time.
- CQR calibration and training events are disjoint; labels must be available at the relevant cutoff. Temporal drift invalidates an unconditional exchangeability-based coverage claim.
- CQR endpoints do not determine a complete CDF. Copula marginal inverse CDFs and latent correlations must be supplied and validated independently. The demo uses declared synthetic marginals/dependence.
- Meta training requires calibrated OOF probabilities and contemporaneous market snapshots. Caller-supplied provenance must be backed by artifacts, not merely asserted flags in a production system.
- DFS rules are explicit configurable constraints, not universal provider-specific contest compliance. Quarter-Kelly uses joint returns; fractional sizing does not guarantee smaller losses in every path.
- No wagers, DFS submissions, ESPN writes, or external messages are performed.

## Remaining research and operational limits
- Forward-observed real-season evaluation, target-specific probability calibration, news accuracy evaluation, market feed acquisition, and actual contest-rule adapters remain deployment gates.
- Historical downloaded statistics cannot be promoted to point-in-time truth. Synthetic demo metrics are not evidence of a betting edge.
- Single-writer lakehouse; retired compacted files remain on disk for audit/recovery. Offline garbage collection and schema migration across prototype versions are not implemented.
- SemIf's upstream full dependency manifest includes torch and incompatible pins. The tested CPU-only installation intentionally uses `--no-deps` plus the explicit CPU lock; ordinary upstream `pip install` is not the tested setup.

## NFL modeling and bankroll milestone — 2026-11-17
- Target: designated-home NFL game win conditional on a non-tie. Ties excluded from classifier fitting/scoring and retained as pushes in bankroll simulation.
- Frozen split: fundamental training 2010–2021; probability calibration 2022; logistic market/fundamental meta fit 2023; holdouts 2024 and 2025. Primary meta-model declared before results. No holdout retuning.
- Important protocol deviation: initial root protocol specified decision kickoff minus 5 minutes and results available plus 48 hours; first implementation/run used minus 1 hour and plus 52 hours (4-hour game plus 48-hour lag). Implementation assumptions retained and disclosed, not silently treated as the original protocol.
- Historical source: 4,635 schedule rows, captured via nflreadpy. Original quote publication times and historical revisions are unverified. All historical results carry `RETROSPECTIVE_ASSUMPTIONS`.
- Base models: odds-free standardized logistic and LightGBM; training-only preprocessing; separate Platt calibration. Current news inference is not automatically added to model features. CQR/copula and DFS modules are separately validated, not claimed as part of this binary moneyline evaluation.
- Holdout Brier (lower better): 2024 meta 0.2030 / Power-devig market 0.2000 (285 non-ties); 2025 meta 0.2115 / market 0.2112 (284 non-ties).
- Combined paired weekly bootstrap: meta minus market Brier 0.001649; descriptive 95% interval [-0.000481, 0.003861]. Does not establish an edge.
- Historical capped quarter-Kelly: 1,000 initial units to 811.48, -18.85%, 26.43% maximum drawdown, 288 bets. Separate-season returns: -14.29% and -5.33%. Capped full Kelly combined: -37.02%, 51.04% drawdown. Cash baseline unchanged.
- Accounting: pending stakes reserved; 2% equity per bet / 20% total outstanding caps; no borrowing; simultaneous settlements grouped; settlement must precede later sizing. Payout-cost and probability-shrinkage stresses included. Weekly PnL bootstrap resamples a fixed realized path, not the sizing policy.
- Evidence: `sports_meta/tests/evidence/prototype/validation.md`, chart and JSON, model manifest/report, original protocol and source/artifact hashes. Full model/predictions/ledgers: `data/sports-meta-prototype/`.
- Forward smoke: fresh bounded source observed 2026-11-17T20:53:13Z; 29 forecasts and fresh quotes, 16 immutable paper reservations totaling 95.03 units, 904.97 units available cash, zero settled outcomes. Retry confirmed no extra reservation. These positions are workflow validation, not endorsed wagers.
- CLI now supports `capture-schedule`, `evaluate-nfl`, `evaluate-bankroll`, `forecast-nfl`, `paper-ingest`, `paper-propose`, `paper-status`, and `paper-settle`. Automatic forecast imports verify payload digest and original source age; manual snapshots require truthful source observation by the operator.
- Paper accounting uses atomic SQLite transactions, immutable quote/prediction identities, captured-once starting equity, a single settlement per proposal, and reserved pending stakes. Later outcomes must be supplied with provenance; no fabricated settlements were entered.
- Final independent Python verification: 85 passed in 4.12 seconds. Live CLI capture/forecast/import/status and proposal retry verified. Evidence in `sports_meta/tests/evidence/prototype/verification.json`.
- Actual historical model fit + bankroll/report resource smoke: 359,387,136 bytes sampled peak RSS (~342.7 MiB), 4.542 seconds, exit 0 under 4 GiB sampled guard. Sampling limits still apply; see `evaluation-resources.json`.
