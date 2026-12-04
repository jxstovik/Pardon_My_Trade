# Plan 28 execution results — 2026-11-15

Implemented and ran the experiments supported by the local data on branch
`modeling-accuracy-plan`. The strongest result is better interval calibration.
The added role, context, touchdown, and ensemble models do not establish a
durable point-accuracy advantage. No candidate was promoted.

## What changed

- Added [shared causal offensive features](../python/scout/causal_features.py)
  and used them in weekly training, live forecast state, and season replay.
  Position fallbacks use strictly earlier weeks; QB attempts use the trained
  names; matchup features use the scheduled opponent; rolling windows span
  seasons consistently. Removed full-frame D/ST median imputation as well.
- Removed target-week identities and target-week team outcomes from the existing
  replay's forecast universe. Its fallback uses prior-observed identities and
  explicitly excludes unknown rookies. This is still degraded relative to a
  historical roster/transaction feed, especially after trades.
- Added an isolated [chronological experiment runner](../python/scout/accuracy_experiments.py),
  [baseline/ensemble controls](../python/scout/baseline_experiments.py), and
  [evidence publisher](../scripts/summarize-modeling-accuracy.py).
- Added `--protocol accuracy` to the laptop runner, propagating scoring, folds,
  cutoff, positions, and threads. Legacy half-PPR now fails instead of recording
  incorrect scoring metadata. Legacy `--skip-joint-nn` also skips the ensemble
  stage that internally trains neural networks.
- Added regression tests for future/same-week outcome invariance, training/serving
  parity, opponent changes, season boundaries, QB features, cold starts, duplicate
  rows, calibration, proper scores, fitted ensemble weights, and Bayesian updates.

The existing weekly sampler and production distributions remain the existing
seven-quantile implementation. Empirical tails and conformal correction are
isolated experiment candidates; this work does not silently activate them.

## Experiment scope and provenance

The main run is [20261115-accuracy-v1](../data/plan28/20261115-accuracy-v1/manifest.json).
Its model files, calibration fits, row predictions, source/code snapshots,
checksums, data audit, and metrics remain under `data/plan28/20261115-accuracy-v1/`
(gitignored local artifacts). The [portable evidence snapshot](evidence/2026-11-15-modeling-experiments.json)
includes manifests, aggregate results, fold metrics, subgroup metrics, paired
weekly MAE deltas, baseline metrics, and source hashes. Full empirical-grid
pinball metrics remain in the local run; the portable copy retains the seven
standard quantile levels.

The run used 91,542 observed QB/RB/WR/TE statistical rows from 2010 through
2026 Week 9 for feature construction. Each fit used 2015 through validation
season minus two; the preceding season supplied calibration outcomes; the
validation season supplied test outcomes. There were 24 position/season scopes:
four positions × six seasons, 2021–2026. All candidates use identical test keys
within each scope. This is a fixed-model seasonal replay with lagged features
updated from earlier completed weeks, not weekly parameter retraining.

Main families: frozen legacy diagnostic, repaired GBM, lagged-role GBM,
role plus scheduled home/rest GBM, and non-TD-score plus TD-count heads. Each has
seven quantile heads. The touchdown experiment decomposes scoring; it is not yet
a full carries/routes × efficiency simulator. Four clean families also receive
separate conformal and empirical-residual distribution evaluations.

Controls: position mean, prior-season mean, seasonal/rolling prior, existing
empirical-Bayes recurrence, and a GBM/Bayesian blend. Blend weights minimize
calibration MAE subject to weights between zero and one; they never use the
test-season outcomes. Quantile blends are weighted quantile averages, not a
claim to have fitted a joint score distribution. Unknown player states persist
after their first observation; no absent-game updates occur without eligibility
evidence.

The main model/calibration run completed in 174 seconds on the available CPU.
It uses four LightGBM threads, seed 52026, deterministic column-wise fitting,
and the existing weekly hyperparameters: mean heads 140 rounds/15 leaves,
quantiles 110 rounds/13 leaves, learning rate .035, minimum leaf size 100,
and L2 regularization 3. All 1,158 recorded main-run artifact hashes verified.
Package versions and frozen source files are in the manifest.

Scoring is NFLverse full PPR for skill positions. The runner also supports
half-PPR by subtracting half a point per reception, but this run tested PPR.
Historical source publication times and complete historical league-component
parity remain unverified. The legacy comparison intentionally preserves its
contaminated fallback features and is ineligible for clean model selection.

## Matched-sample results

MAE is in fantasy points. The development pool contains 23,339 test player-weeks;
2025 contains 6,037; 2026 Weeks 1–9 contains 3,039. The latter two periods were
already inspected during planning and are benchmarks, not pristine holdouts.

| Model | Development 2021–2024 MAE | 2025 MAE | 2026 W1–9 MAE |
|---|---:|---:|---:|
| Position mean | 6.0622 | 6.0555 | 6.0724 |
| Prior-season mean | 5.2894 | 5.1988 | 4.8457 |
| Seasonal/rolling prior | 4.7208 | 4.5453 | 4.8140 |
| Bayesian conditional | 4.7334 | 4.6227 | 4.5729 |
| Repaired GBM | 4.5711 | 4.3723 | 4.4459 |
| Role GBM | 4.5617 | 4.3770 | 4.4513 |
| Role + home/rest | 4.5636 | 4.3784 | 4.4511 |
| Non-TD + TD-count heads | 4.5678 | 4.3860 | 4.4646 |
| GBM/Bayesian blend | 4.5676 | 4.3758 | 4.4373 |

Role features reduce development MAE by about 0.0094 points, but do not retain
that improvement in 2025 or 2026. The blend's 2026 MAE improvement is only
0.0086 points and its distribution score is worse. These results do not support
promoting either family. The most complex touchdown candidate reduces some
RMSE measures but substantially worsens interval coverage.

Feature repairs are justified by causal correctness, not a large measured error
reduction. The frozen legacy development MAE is 4.5719 versus repaired 4.5711;
its 2026 benchmark MAE is 4.4451 versus repaired 4.4459. This paired historical-row
comparison does not quantify the additional live serving bugs: its legacy
features came from historical training rows rather than the stale live state
builder. The parity regression tests address those serving defects.

## Distribution results

| Distribution on repaired means | Development 80% coverage | 2025 coverage | 2026 coverage | 2026 interval width | 2026 CRPS |
|---|---:|---:|---:|---:|---:|
| Served seven quantiles | 79.39% | 78.07% | 76.67% | 13.3334 | 3.0261 |
| Prior-season conformal expansion | 80.61% | 79.68% | 79.70% | 13.6091 | 3.0247 |
| Prior-season empirical residual shape | 79.68% | 79.26% | 77.59% | 13.0392 | 3.0504 |

Conformal expansion improves measured coverage with unchanged point forecasts
and modestly wider intervals. The empirical residual-tail candidate worsens
CRPS and still undercovers in 2026. The GBM/Bayesian blend reaches 83.94%
coverage in 2026, but its CRPS is 3.0690 versus 3.0261 for repaired GBM.
Better point error or wider coverage alone does not establish a better forecast.

CRPS uses a fixed 201-draw quantile grid and the exact empirical CRPS formula
for that grid. Calibration uses the existing finite-sample conformal offset
implementation, separately by position on the preceding season. These are
measured dependent football samples; no exchangeability guarantee is claimed.
The seven-quantile distributions do not support 95% coverage measurement, so
that metric is explicitly null. The empirical candidate supports it, with its
finite empirical tails stated in the calibration artifacts.

## Completed work and remaining blockers

| Stage | Status | Remaining evidence |
|---|---|---|
| E0/E1: causal repairs and clean baseline | Implemented; 24 scopes evaluated | Complete historical scoring parity and genuine as-of roster universe remain incomplete |
| E2: availability | Blocked | Timestamped eligible roster, transaction, practice/injury and inactive labels; missing statistical rows cannot label DNPs |
| E3: role/TD experiments | Executed for available lagged statistics | Routes, snaps, historical role/depth charts and red-zone opportunities are missing |
| E4: context | Home/rest ablation executed | Timestamped historical weather forecasts, markets and projection-provider vintages are missing |
| E5: distributions | Conformal and empirical-tail candidates evaluated | Prospectively archived validation and subgroup stability before release |
| E6: team dependence | Blocked for decision-valid lineup evaluation | As-of eligible rosters and lineup snapshots, enough matched game-level residual history, and a fixed decision policy |
| E7: ensemble | GBM/Bayesian blend evaluated | Joint NN still deferred: historical availability table is unvalidated and simpler additions did not establish robust gains |

No synthetic inactive labels or retroactive weather/market inputs were added.
The remaining stages require real source evidence. Existing source files contain
corrected statistics and observed participants; these experiments cannot measure
roster-wide unconditional accuracy, lineup points gained, waiver value, or wins.
No season-long superiority over ESPN is established.

The approved active runtime version could not be verified through PMT tools,
which remain unavailable in this session. The inspected prior weekly version is
`weekly-2026-W10-19789406c2bc-368dedd8bda2-d1284c4271e7`, itself marked candidate.
The new artifacts are identified by run `20261115-accuracy-v1`, feature schema
`causal-offense-v1`, per-fold models and source/code hashes. They are research
candidates, not replacements for the separate Bayesian runtime model store.

Recommendation: retain the repaired GBM plus conformal correction as the next
prospective research comparison. Keep role, context, empirical-tail and blend
candidates unpromoted. Freeze issuance-time rosters, inputs, and code before the
first eligible wholly unplayed week; Week 10 cannot become a retrospective
prospective test. Week 11 or later is eligible only if the archive precedes its
first kickoff. This run does not claim to have issued those future forecasts.

## Validation and reproduction

All 21 Python scout tests and four laptop-runner tests passed. TypeScript built
successfully. The full suite with loopback sockets enabled passed 453/454 tests.
Its sole failure is the existing Hermes scheduler fixture expecting
`gpt-6-luna` while `scripts/hermes-kickoff-jobs.py` pins `gpt-6.1-sol` (it also
has an outdated reasoning-effort expectation). No scheduler code was changed.
The initial sandbox run could not bind local sockets; the unrestricted run
resolved those integration failures. `git diff --check` and Python compilation
also passed.

Use a Python 3.12 environment with pandas, NumPy, SciPy, and LightGBM. In this
workspace the bundled Python 3.12 runtime works with `data/scout-pydeps`; the
system Python 3.14 does not load the cached 3.12 scientific extensions.

```bash
# In a configured Python environment, using a fresh run-id:
python laptop/run_training.py --protocol accuracy \
  --run-id <unique-run-id> --folds 2021,2022,2023,2024,2025,2026 \
  --positions QB,RB,WR,TE --last-week 9 --threads 4

python python/scout/baseline_experiments.py \
  --run artifacts/plan28/<unique-run-id> \
  --output artifacts/plan28/<unique-run-id>/controls-blend

python scripts/summarize-modeling-accuracy.py \
  --run artifacts/plan28/<unique-run-id> --output <summary.json>

PYTHONPATH=python/scout python -m unittest discover -s python/scout -p 'test_*.py'
python -m unittest laptop/test_run_training.py
npm test
```

The frozen contaminated legacy diagnostic was included in this run through the
direct experiment runner's `--legacy-source` flag; it is optional for subsequent
clean comparisons. Outputs use exclusive new directories to prevent accidental
replacement of a previous run. Nothing was deployed or promoted.
