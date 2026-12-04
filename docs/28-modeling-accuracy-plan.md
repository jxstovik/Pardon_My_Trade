# Plan 28 — Modeling accuracy: error audit and training plan

Date: 2026-11-15. Branch: `modeling-accuracy-plan`.
Inspected base commit: `0ab044ce8bf8262ca8984b46a27d75a4b611b11f`.
Status: feasible stages implemented and evaluated; see the
[execution results and blockers](28-modeling-accuracy-results.md). No promotion.

## Recommendation and evidence boundary

Repair feature construction and evaluation first, then test availability and
role models, then improve individual and team distributions. A larger neural
network is a later experiment: existing evidence does not establish model
capacity as the dominant problem.

The [audit snapshot](evidence/2026-11-15-modeling-error-audit.json) records
recomputed matched-sample errors, error concentration, source hashes, the latest
weekly candidate manifest, feature lists, and its historical validation scores.
Calculations use Python standard-library CSV arithmetic: error = forecast minus
actual, MAE = mean absolute error, RMSE = square root of mean squared error.
Squared-error shares use the same 36 matched starter rows throughout.

The original local `output/evaluation/2026-lineup-vs-espn/` inputs were already
untracked when this work began. They are preserved untouched; the aggregate
snapshot retains the findings without requiring those files in a fresh checkout.
Their `verified_pregame_archive` evidence labels come from the previous audit;
this review recomputed metrics rather than revalidating archive receipts.

Three distinct evidence sets must remain separate:

| Evidence | Scope | Finding | Limitation |
|---|---|---|---|
| Issued weekly candidates | 2026 Weeks 6–9, same historical starters, 36 player-weeks | PMT starter MAE 5.24 vs ESPN 5.78; RMSE 7.32 vs 7.29. Lineup MAE 26.82 vs 26.94 | Four weeks from one team; ESPN projections retrieved after games, publication/revision times unverified |
| Season replay | Reconstructed Weeks 1–5, top 50/top 150 by forecast mean | Top-50 MAE 8.24, 80% coverage 70.0%; top-150 MAE 7.32, coverage 66.8% | Different population and model/code vintage; historical participation and identity limitations |
| Week-10 candidate's 2025 validation | Historical validation model trains 2015–2024 | QB MAE 6.31 vs simple baseline 6.84; RB 4.42 vs 4.37; WR 4.26 vs 4.38; TE 3.57 vs 3.59 | Baseline is a usage/points prior, not ESPN; feature audit below prevents treating these as clean final holdout scores |

Replay reference: [saved model-performance report](../output/evaluation/2026-model-performance/model-performance.md).
The nominal 80% individual intervals cover 32/36 issued starter outcomes (88.9%),
while reconstructed team intervals cover 2/4 totals. These do not contradict the
replay undercoverage: cohorts, dates, and aggregation differ. None establishes
season-long superiority or reliable calibration.

Latest inspected weekly candidate:
`weekly-2026-W10-19789406c2bc-368dedd8bda2-d1284c4271e7`, built
2026-11-15T06:03:44.163457+00:00, outcome cutoff Week 9, status
`candidate_not_promoted`. Its provenance is in
[the manifest](../artifacts/week10-2026-scout/manifest.json) and audit snapshot.
The separate local `data/models.json` contains 1,061 Bayesian runtime entries;
the runtime store is not the weekly LightGBM candidate. Connected PMT model-status
and artifact tools were unavailable, so the approved active version could not be
verified. Do not infer approval from either file's presence.

## Main sources of error and misleading evaluation

The order below is implementation priority, not a claimed causal attribution of
all forecast error. Only the observed residual concentration is quantified.

### 1. Feature timing and training/serving differences — confirmed in code

In [weekly_scout.py](../python/scout/weekly_scout.py),
`make_offense_features` fills opponent priors and cold-start career statistics
with full-frame position means/standard deviations. `fit_pack` splits seasons
after feature construction. Consequently, later outcomes can influence older
fallback features, including the nominal 2025 validation boundary. Most rolling
features use `shift(1)` correctly; the global fallbacks still violate row-level
causality. The magnitude of metric inflation has not been measured.

The live offensive state builder writes `prev_attempts`, `roll4_attempts`, and
`season_attempts_avg`, but the trained feature names are `prev_pass_attempts`,
`roll4_pass_attempts`, and `season_pass_attempts_avg`. Those model inputs retain
the copied prior row's values. It also copies `opp_allow_*` from the player's
last game instead of rebuilding them for the scheduled opponent. Four-game
windows in training span seasons; the current-week builder uses current-season
games only. These differences particularly warrant QB and early-season audits.

The [replay](../python/scout/evaluate_season.py) also inherits matchup fields
from the prior player row. It defines identities from all observed current-season
players and can choose target team from the target-week actual row. Cutting
outcomes before fitting does not eliminate this identity/team hindsight.

**Mitigation:** one shared as-of feature builder for training, replay, and serving;
fit imputation only on eligible prior data; resolve team, roster, and opponent
from pregame snapshots. Define season resets consistently. Re-run the frozen
baseline after each repair before measuring new features.

### 2. RB/WR spike outcomes and changing roles — observed misses, likely mechanism

RB accounts for 53.9% and WR 28.1% of issued starter squared error. Pollard's
Week-7 forecast was 10.38 against 36.5 actual; Week 8 was 13.11 against 28.7.
Those two errors alone account for 47.9% of squared error. Michael Wilson's
Week-8 forecast was 12.04 against 26.8. RB's lower MAE but worse RMSE than ESPN
shows that routine improvements coexist with large misses.

The current feature list uses lagged points, touches, targets, yards, attempts,
and opponent allowances. It lacks routes, snap share, depth-chart changes,
goal-line usage, and timestamped teammate availability. Role changes and
touchdown variance are plausible mechanisms, not established explanations for
those particular games. Do not tune specifically to Pollard or Wilson.

**Mitigation:** compare a role-aware quantile GBM and a workload × efficiency
model with an explicit touchdown-count component. Test lagged carries/targets,
routes/snaps when available, red-zone opportunities, and teammate changes in
separate ablations. Model touchdown uncertainty rather than promising to predict
every spike. Keep all subgroup selection rules independent of target outcomes;
largest-error inspection is diagnostic only.

### 3. Availability and incomplete participation labels — confirmed limitation

Weekly candidate manifests explicitly describe questionable-player forecasts as
conditional on playing. Missing statistical rows are not reliable inactive
labels. Current models therefore cannot supply a fully tested unconditional
expectation for injured players or newly elevated backups.

Plan 26's joint NN already attempts availability, but its table builder assigns
missing games using a player-season modal team and observed player-season
membership. That can assign a player to games before signing or after a trade.
Its availability component cannot serve as ground truth without a roster audit.

**Mitigation:** build a player × scheduled-game eligibility table from as-of
rosters, transactions, injury reports, and inactives. Distinguish inactive,
active/no-stat, bye, and unknown. Train `P(active)` separately and combine it
with the conditional scoring distribution; known inactive outcomes form a zero
mass. Test reduced workloads after returns as a separate scenario. Until
historical timestamps exist, limit claims to conditional forecasts and collect
prospective status snapshots.

### 4. Distribution tails and lineup dependence — structural limitations

`quantile_draw` clamps samples at p5 and p95; the outer 5% on each side becomes
endpoint mass. `simulate_players` draws players independently. Increasing the
Monte Carlo draw count cannot fix either assumption. Shared game conditions and
QB/receiver or offense/opposing-DST relationships are omitted.

The four verified team totals include large misses in both directions; all nine
Week-9 starter errors have the same sign. Dependence is a hypothesis to test,
not proof from four observations. Adding covariance changes team uncertainty;
it does not improve the sum of expected player means by itself.

**Mitigation:** evaluate the final served distribution after quantile ordering
and mean reconciliation. Compare calibrated quantiles, empirical residual tails,
and a conditional parametric distribution. Fit a team/game residual dependence
model using only out-of-fold residuals, with shrinkage learned on calibration
data. Keep an independent sampler as the matched control.

### 5. Target quality, selection, and distribution drift — evidence blockers

Historical 2015–2025 D/ST component parity with league scoring remains incomplete,
as the manifest states. Captured 2026 targets were repaired and rescored; that
does not validate all historical labels. Offensive targets use NFLverse PPR
conventions and require reconciliation with actual league rules as well.

The 2025 RB validation model does not beat its simple baseline on MAE, and the
TE gain is minimal. Starter/top-ranked errors are much larger than all-player
validation errors, but this alone does not prove seasonal drift: selection and
participation change the population. Replay top-150 contains only one D/ST row,
so it cannot validate defense calibration. Missing actuals and excluded matches
also require explicit denominators.

**Mitigation:** version the league scorer and validate components by position;
quarantine unresolved targets. Report all eligible players, startable players,
fixed baseline-selected cohorts, candidate-selected cohorts, and actual starters
separately. Compare candidates on identical rows; report exclusions separately.

## Training and testing protocol

1. **Freeze data and establish a clean baseline.** Capture source hashes,
   scoring rules, provider retrieval/publication times, feature schema, code,
   environment, seeds, cutoff, and eligible identities. Record corrected historical
   data as a new version. Without original availability timestamps, label the run
   as a replay with revision risk rather than a verified issued forecast.
2. **Use chronological development folds.** For validation season V in
   2021–2024, train through V−2, fit blend/calibration on V−1, evaluate V.
   Hyperparameter selection belongs inside the development folds. Rebuild
   transforms within each boundary; no random player-week splitting. Evaluate
   rookies and returning players separately rather than excluding them.
3. **Treat 2025 and completed 2026 as inspected benchmarks.** Both have already
   influenced this plan; neither is a pristine final test. Replay 2026 Weeks 1–9
   with inputs strictly before each week's issuance, reporting snapshot gaps.
   Any rolling updates must follow a frozen policy and score a week before using
   its outcomes. Future-season data must never train an earlier-season fold.
4. **Reserve prospective outcomes.** After implementation and before kickoff,
   freeze the first eligible unplayed week and archive predictions and inputs.
   Week 10 is already underway and is not a clean prospective holdout for a new
   full-week model. Use Week 11 onward only if the freeze precedes those games;
   otherwise move the start forward. Keep this stream out of model selection.
5. **Use common controls.** Position mean, prior-season mean, rolling mean,
   repaired weekly GBM/quantiles, and Bayesian model. Compare ESPN only when
   matched, timestamped projections exist; report retrospective ESPN retrieval
   separately. Fit ensembles on out-of-fold/calibration predictions only.

## Ordered experiment backlog

| Stage | Candidate or work | Train/calibrate | Decisive comparison and deliverable |
|---|---|---|---|
| E0 | Target, identity, cutoff, and feature parity repairs | No new model family | Frozen baseline before/after each repair; repaired dataset and leakage report |
| E1 | Shared causal GBM baseline; recency/prior shrinkage | Tune only within development folds | Same rows and feature family; quantify each repair's effect and early-season behavior |
| E2 | Availability classifier + conditional score model | Genuine roster eligibility and pregame statuses; calibrate probabilities on prior periods | Conditional vs unconditional accuracy, Brier/log loss, DNP/return cohorts; defer unavailable history |
| E3 | RB/WR role-aware GBM; workload/efficiency/TD model | Add role groups one at a time, then test interactions | MAE, RMSE, upper-quantile pinball loss, CRPS, changing-role cohorts; compare with E1/E2 |
| E4 | Timestamped opponent/context/provider features | Lagged opponent stats, then weather/market/provider groups where replayable | Group ablation, missing-source stress test, QB/RB/WR/TE breakdown; no hindsight weather observations |
| E5 | Served-distribution calibration and tail model | Prior-fold residuals, separate calibration outputs | Individual coverage and width, proper scores, tail exceedances; unchanged-mean calibration as control |
| E6 | Team/game dependence model | Out-of-fold residuals with calibrated marginal distributions | Same player means/marginals vs independent control; team CRPS, coverage, width, win-probability calibration |
| E7 | Bayesian/GBM/joint-NN ensemble | Repair NN eligibility first; fit weights on chronological out-of-fold outputs | Component ablation, seed stability, runtime and missing-component behavior; proceed only if simpler models leave a demonstrated gap |

Start on CPU with bounded threads, serial training jobs, saved intermediate
predictions, and the existing reproducible seed configuration. Compare seed
stability for finalists. Record runtime and peak memory before expanding the
search. No numeric gains or new acceptance tolerances are assumed in this plan.

## Required evaluation outputs and implementation tests

Every experiment writes an immutable run directory containing manifest, data
audit, per-row predictions, subgroup metrics, fold/seed metrics, paired baseline
deltas, calibration diagnostics, environment, and artifact checksums. Prediction
rows include stable IDs, eligibility, team/opponent, target source, issuance and
feature availability times, model/source versions, mean, quantiles, active
probability, actual, and missing/degradation flags.

Report MAE, RMSE, signed bias, rank correlation, CRPS, quantile pinball loss,
50/80/90/95% coverage and interval width. Report active-probability Brier score
and log loss where labels are trustworthy. Group by position, forecast rank,
early/late season, rookie, role change, injury/return, provider missingness, and
low history. Use paired week/game blocks for uncertainty estimates and show
fold variation; do not treat repeated player-weeks as independent replicates.
Four lineup weeks are insufficient for a reliable significance claim.

Test these invariants before new training:

- Mutating future outcomes, teams, identities, or statuses cannot change an
  earlier prediction, feature, imputation value, or calibration correction.
- Training, replay, and serving produce identical features for the same as-of
  snapshot, including QB attempts, scheduled opponents, season boundaries,
  trades, byes, first games, rookies, and returns.
- Scoring components reconcile with league actuals; unresolved rows are
  quarantined; unknown actuals never silently become zero.
- The candidate and baseline use the same eligible test keys. Unmatched IDs,
  source failures, and missing status/actuals have reported exclusion counts.
- Quantiles remain ordered, distributions reproduce their advertised means,
  inactive/bye handling is explicit, and tail/dependence controls are repeatable.
- A replay scores before updating, emits immutable artifacts, and leaves
  production state untouched. A failed source uses the configured fallback.

TypeScript verification must build first:
`npm run build && node --test dist/tests/<file>.test.js`; use `npm test` for
the full implementation suite. Add Python fixture tests around the shared
builder, availability labels, scoring, and samplers. Existing repair and weekly
reliability tests are useful starting points, not evidence for unimplemented work.

## Execution order, release decision, and stopping points

The first implementation PR should deliver E0/E1 and the audit tests. The next
should deliver E2/E3 with a data-coverage report. E4/E5 follow once those
comparisons are stable; E6 needs enough game-level residual history. E7 is last.
Each PR ends with an experiment report and a promote/reject/investigate
recommendation. Data availability, rather than an assumed training duration,
determines when each stage can begin.

The current [governance implementation](../src/probabilistic/model-governance.ts)
defaults to minimumSamples=1 and zero permitted MAE/RMSE regression against its
selected baseline. It does not implement calibration, subgroup, or paired-row
gates. Passing that gate alone cannot establish the probabilistic improvements
proposed here. Surface its exact returned result separately from research evidence.
Encode any additional acceptance contract in configuration and deterministic
evaluation code before the prospective test; do not invent promotion thresholds
in narrative or tune them after seeing results. Inadequate sample or provenance
means hold, with the missing evidence recorded.

Release review needs the approved active version from PMT, the candidate version,
same-scope baseline comparisons, causal cutoffs, source/feature provenance,
calibration and degraded-case evidence, and rollback artifacts. A candidate with
better point error but unsupported calibration remains a research candidate.
Promotion remains a separate explicitly requested PMT operation.

At audit time, the local [training runner](../laptop/run_training.py) needed
repair before executing this protocol: it records scoring as metadata without propagating it
to scripts that hard-code PPR, and does not expose the required
fold/cutoff/data-version contract. Its `--skip-joint-nn` option skips the final
standalone NN stage, but the availability-aware ensemble still trains NN
components internally. Cache common out-of-fold components instead of repeatedly
training joint ensembles per position. A successful existing runner invocation
would not verify this plan.

The initial planning pass created the branch, inspected code/artifacts, and
recomputed saved diagnostics. Subsequent implementation and training results are
recorded in [the execution report](28-modeling-accuracy-results.md).
