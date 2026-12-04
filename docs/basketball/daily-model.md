# Daily player distributions

The isolated basketball model estimates upcoming player-game statistics and
remaining scheduled weekly totals for Banging 3s. All output is **experimental**;
no active model pointer or promotion tool is changed. No platform action is part
of this pipeline. Existing Monday lineup permissions remain governed by the
weekly policy, not by a successful model run.

## Inputs and setup

For the configured credential-free daily source and authenticated Fantrax
verification, follow [live-stats.md](live-stats.md). `model-daily` now uses the
saved `sportsdataverse-espn` source job; a CBBD key is not needed for that lane.
`model-data-status` reports its acquisition and Fantrax freshness independently
of model training status. Full-data runtime and calibration remain experimental.

Use Python 3.11+ in a dedicated environment and the repository's Node 26 runtime:

```sh
python3 -m venv data/basketball-model-venv
data/basketball-model-venv/bin/python -m pip install -r python/basketball/requirements.txt
export PATH="$PWD/data/runtime/node-v26.11.1-linux-x64/bin:$PATH"
npm run build
```

A C++ compiler is recommended for PyTensor performance, but is not required for
fixture fitting. Dependency versions are saved with each model, and runtime and
source hashes participate in the run identity. `PMT_BASKETBALL_PYTHON` selects
another interpreter. Caches remain under ignored `data/`.

The November 16 installation provides project-local Ubuntu GCC 15.2 and Python
3.14 development headers under `data/runtime/gcc-15/`, without administrator
access. The CLI automatically selects `bin/g++` there and supplies the local
header/library search paths. `PMT_BASKETBALL_CXX` overrides the compiler.
The first native smoke check returned 13 for `sum([2,3]²)` with a C thunk.
Compiler path/version now participate in the engine identity, and successful
model archives include `runtime-identity.json`. Package hashes are retained in
`data/runtime/gcc-15/packages.json`. These headers match the installed Python
3.14 environment; another interpreter needs its matching development headers.

The `model-import --input <bundle.json>` command validates and saves a canonical
bundle. `model-status` reports the last successful research run, last attempt,
and staleness. `model-refresh --input <bundle.json> --as-of <UTC instant>` fits
from frozen inputs. `model-predict --model <run-directory> --input <bundle.json>`
regenerates predictions from an intact fit; changed inputs require a refresh.
Use `node dist/src/basketball/cli.js` for each command. The shared `--config`,
`--data-root`, `--recipe`, and `--python` flags select isolated configuration.

`tests/fixtures/basketball-model.json` documents the exact version-one input
shape with synthetic identities. Never use it as live league input. Contracts
require exact integer game stats, three-point attempts, minutes, stable IDs,
team/opponent IDs, final-game state and source timestamps/hashes. A DNP is an
explicit zero-exposure row; a missing box score is not a DNP. Historical school
stints belong to observations, separately from current team membership. Rounded
Fantrax season averages are not accepted as exact game totals.

### CBBD

Set `CBBD_API_KEY` locally in `.env` and provide
`data/basketball/<leagueId>/model-crosswalk.json` conforming to
`ModelCrosswalkSchema` in the provider module. It contains the verified current
player universe, provider athlete ID to Fantrax ID crosswalk, ownership,
eligibility, school IDs, observed status, explicit scoring-period boundaries and
`gamePeriods` mapping. `fantasyTeamId` identifies an owning fantasy team;
`ownership: context` represents other NCAA players needed for rotation/strength
estimation. New or ambiguous matches must remain unmapped context, not guessed.
`poolComplete` is a coverage assertion requiring a complete fresh Fantrax pool;
a first-page or preseason export is insufficient. Competition must be verified
as men's NCAAB before selecting this adapter.

```sh
node dist/src/basketball/cli.js model-fetch --from 2026-11-01 --to 2026-11-30
node dist/src/basketball/cli.js model-refresh
node dist/src/basketball/cli.js model-daily
```

Bootstrap historical seasons with explicit date ranges, up to 371 days per
command, and merge successive imports. The daily job rechecks the preceding
seven days and the coming fourteen days. Requests are one UTC day at a time,
with cap detection, bounded retries for rate-limit/server errors, and request
timeouts. Check account quotas before a multi-season backfill: three endpoints
per date can be substantial. Interrupted fetches do not advance the input
pointer. Raw responses are retained privately; API keys never enter URLs or
artifacts. Incomplete boxes are excluded with coverage notes. No free-to-paid
upgrade, account creation, or subscription is automatic.

The documented provider season is the ending year (`2027` = 2026–27), not the
Fantrax starting year. See [games and box-score schemas](https://api.collegebasketballdata.com/api/games)
and [coverage](https://api.collegebasketballdata.com/data-availability).

### Credential-free public archives

`model-import-public --games <csv-or-parquet> --players <csv-or-parquet>
--teams <csv-or-parquet> --mapping <mapping.json> --crosswalk <crosswalk.json>
--out <private-directory>` imports pinned downloaded SportsDataverse assets.
No network request or account is needed. The mapping records each asset's URL,
license and canonical field-to-column mapping; a field spec is a column name,
`{"constant": value}`, or `{"column":"shooting","split":"-","index":0}`.
A nullable field spec may include `"nullable": true` for a scheduled game's
unknown duration. Fractional count fields are rejected, never truncated.
Each data family's mapping has `url`, `license`, and `fields`. Required fields:

- games: `id`, `season`, `startAt` (offset ISO), `homeTeamId`, `awayTeamId`,
  `neutral`, `status`, `durationMinutes`;
- players: `gameId`, `playerId`, `name`, `teamId`, `opponentId`, `minutes`,
  `threeAttempted`, and all ten canonical `StatLine` fields;
- teams: `gameId`, `teamId`, `opponentId`, `possessions`, `durationMinutes`.

Use final games with exact boxes. The explicit mapping prevents a release's
changed columns from silently becoming zeros. Preserve compatible game/team/
athlete namespaces in all three files and the crosswalk. Import archived
historical seasons separately from fresh schedules if necessary, merging
canonical bundles by IDs/versioned observations before `model-import`.
[hoopR's maintained loaders](https://raw.githubusercontent.com/sportsdataverse/hoopR/main/R/load_mbb.R)
document public box-score/schedule assets; verify the selected asset's current
coverage and license rather than assuming an old archive is today's feed.

## Statistical model and output

PyMC fits player/cohort effects with weekly Gaussian state innovations, allowing
recent observations to alter minutes and rates. The likelihood separates
minutes, seven overdispersed volume/count outcomes, and three binomial shooting
outcomes. Position cohorts and player effects pool sparse histories. Transfer
school-stint minutes effects are separate from persistent player ability.
Team-season attack/defense effects and pace use only cutoff-eligible games.
Historical opposition enters the likelihood; upcoming opposition enters the
predictive distribution. Free-throw accuracy has no opponent-defense effect.

Shared game pace and overtime draws couple forecasts for the same physical
game. Rotation allocation bounds every player's minutes and total known team
minutes, leaving a residual for unmapped rotation. Stat identities hold on every
draw. Future overtime uses a pooled posterior frequency/duration model, capped
at 100 minutes. Availability remains conditional: no fitted individual
participation probability is claimed. Fresh sourced outs receive zero draws;
stale/unknown status receives flags and an explicit absence scenario. Future
injury risk and detailed team rebound/assist opportunity conservation remain
limitations for later challengers.

The versioned recipe contains research priors, fitting settings and seed. These
are initial parameters, not claimed tuned constants. ADVI is the default; NUTS
is a sampling reference. Reports retain diagnostic losses, model/input/code
versions, dependencies, observation counts and missing-pace exposure. Missing
historical pace uses an explicitly recorded 70-possession research reference.
Inspect diagnostics and evaluation evidence before interpreting intervals as
calibrated.

Each immutable run contains inputs, recipe, posterior, joint draws, prediction
JSON/Markdown, and a file-hash manifest. The JSON retains means, medians,
50/80/95% intervals, undefined-percentage draw counts and excluded coverage.
Weekly FG%/FT% come from summed makes/attempts within each draw. Markdown shows
changes for the same player/game since the previous successful report.

`weekly-forecast --predictions <run-directory> --input <weekly-capture.json>
--out <directory>` consumes archived joint draws for the selected active IDs.
It validates exact player/game joins and withholds incomplete totals. This lane
reports conditional selected-lineup distributions, not an optimizer or matchup
win probabilities. Official counted totals remain withheld pending legal-slot,
lock and accounting-rule verification. Legacy `--board` reports still work.

## Evaluation and operation

`model-evaluate --input <bundle.json> --policy <evaluation.json>` requires
preregistered `developmentCutoffs`, later `holdoutCutoffs`, `horizonHours`, and
`candidateParameters` (objects overriding research recipe parameters). Optional
`samplingCheck: true` runs NUTS on the first development fold; optional
`historicalMode: "retrospective"` reconstructs historical availability from
archived final boxes, retaining original timestamps and labeling the result a
retrospective statistical study. Without that flag, only observations whose
source versions were available by the cutoff enter training.

Selection uses mean stat CRPS on development cases; holdout results cannot
select hyperparameters. Compare identical cases against preseason,
season-to-date, pooled-minutes/rate benchmarks and an opponent-free ablation.
Report MAE/RMSE/bias, CRPS, interval coverage/width and transfer/sparse-history
cohorts. Excluded DNPs and missing benchmark history remain visible. Current
reports do not establish freshman accuracy when the benchmark lacks freshman
history. Sampling-reference metrics support comparison but do not automatically
certify ADVI calibration. Numerical promotion tolerances require a separately
reviewed policy; every evaluation holds promotion for human review.

The implementation is ready for the existing 02:30 Eastern heartbeat to call
`model-daily` after acquiring current inputs. The live heartbeat update was
rejected by automatic approval review because its preserved prompt includes
recurring Monday lineup submissions whose prior authorization could not be
verified. It remains unchanged; see the [reviewable addition](daily-model-heartbeat-addition.md). Without a key, it uses a freshly imported canonical bundle. Inputs older
than 24 hours or missing inputs cause an explicit failed attempt, not a relabeled
forecast. New completed games and corrections each enter the likelihood once;
daily fits restart from generative priors, never yesterday's posterior plus the
same observations. Historical replay cannot move the latest pointer backwards.

`daily.lock` excludes overlapping ingestion jobs; `refresh.lock` excludes model
writers. A crashed lock is intentionally not stolen on a timer: inspect its PID,
host and any child fitting process before manually recovering it. Fitting has a
configured hard timeout. Failed attempts preserve the last success and make
`model-status` stale. The next scheduled run retries normally after cleanly
handled failures, importing late-finalized games and the correction window.
There is no claim of guaranteed scheduling, automatic promotion, or a deployed
continuous runner.

Run `npm test` (which builds first), and
`PYTHONPATH=python/basketball data/basketball-model-venv/bin/python -m unittest
python/basketball/test_model.py -v`. The compiled integration test performs an
actual small PyMC fit when the model interpreter exists. Full historical and
prospective validation require real exact logs and verified crosswalks.
