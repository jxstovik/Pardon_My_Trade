# Living Technical Spec: Strategy Fidelity & Execution Reliability (2026-11-26)

**Status:** Complete (`VERIFIED`)
**Spec Owner:** `@specs`
**Scope:** Full work package across Pillar 1 (`sports_meta` betting), Pillar 2 (Basketball Fantasy), and Pillar 3 (Football Fantasy & Execution Reliability), plus Cross-Agent Interface Contracts and Verification Matrix.

> **Authority & Ownership Rules**
> - `@specs` owns this document only. Do not edit code or run builds.
> - `@betting` owns `sports_meta/` and `docs/sports-meta-prototype*`.
> - `@basketball-py` owns `python/basketball/`, `config/basketball/`, and basketball Python tests.
> - `@football-py` owns `python/scout/`, `scripts/hermes-kickoff-jobs.py`, and `tests/hermes-kickoff-jobs.py`.
> - `@ts-core` owns `src/**`, `tests/*.test.ts`, `scripts/*.mjs`, and `config/football/*.json`, and is the **only** worker permitted to run `npm run build` / `npm test` (to avoid `dist/` collisions).
> - `@verifier` is read-only and verifies diffs, contracts, workspace hygiene, and test suites after workers report completion.

---

## Pillar 1 — Betting & `sports_meta` (`@betting`)

1. **Bankroll Shrinkage & Edge Filter (`sports_meta/.../bankroll.py:94`)**
   - Fix `bankroll.py:94` so model probability shrinks toward **Power-devigged market probability** (not naive/un-devigged or wrong-direction target).
   - Add an asymmetric-odds unit test verifying shrinkage and Kelly sizing behavior under asymmetric vig/odds.
   - Support optional `min_edge` threshold.

2. **Paper Trading Proposal Guards (`paper.py`)**
   - Add proposal guards: `min_edge = 0.02`, `market_shrinkage = 0.50`.
   - Maintain **backward compatibility** with existing `data/sports-meta-prototype/paper.db` schema and rows (non-destructive migration / nullable or defaulted columns).

3. **Paper Settlement Delay (`paper.py` `settle()`)**
   - Enforce `min_settlement_delay_seconds = 14400` (4 hours) before settling events to avoid premature/in-progress settlement.

4. **CLI Commands**
   - Implement/wire `paper-proposals`, `paper-propose-all`, and `paper-settle-schedule`.

5. **Market-Anchored Meta (`markets.py` -> `nfl_evaluation.py`)**
   - Wire `fit_market_anchored_meta` from `markets.py` as `p_meta_anchored` in `nfl_evaluation.py`.

6. **Week 11 Paper Settlement**
   - Settle finished Week 11 proposals in `data/sports-meta-prototype/paper.db` if network allows; record outcome and ensure `paper.db` opens cleanly.

**Verification Command (`@betting` / `@verifier`):**
```bash
sports_meta/.venv/bin/python -m pytest sports_meta/tests -q
```

---

## Pillar 2 — Basketball Fantasy (`@basketball-py` + `@ts-core`)

### 2A. Python Track (`@basketball-py`)
1. **Explicit Participation Modeling (`python/basketball/model.py:predict()`)**
   - Model participation explicitly in `predict()` to eliminate the 20–31% starter minute compression caused by conflating DNPs with active minutes.
   - **Contract invariant:** `participationProbability` MUST remain `null` in `predictions.json` to satisfy TypeScript `PredictionsSchema` (`src/basketball/model-runner.ts:18`).

2. **Live Stats Eligibility Decoupling (`python/basketball/live_stats.py`)**
   - Decouple player `eligible` boolean from the 0.05 `countStatsAgree` tolerance check; emit a `"stat-reconciliation-diff"` flag instead of marking the player ineligible.

3. **Crosswalk & Roster Fixes**
   - Boxscore fallback for missing rosters (e.g., Canisius).
   - `0-GP` suffix matching.
   - `config/basketball/name-aliases.json`: map `Kameron Taylor` -> `Kam Taylor` (FSU) and `Amarri Tice` -> `Amarri Monroe` (Syracuse).
   - Represent `0-min / 0-stat` played rows as zero-exposure (rather than dropping or crashing).
   - Emit `eligibleGroups: ("G" | "F/C")[]` on bundle players from Fantrax position data (matching `ModelPlayerSchema` optional field).

4. **Performance & Diagnostics (`python/basketball/model.py`)**
   - Prune `inactive:*` players from current forecast states and saved posterior draws (context players still enter likelihood).
   - Export current-state draws only for target/active-horizon roster players.
   - Fix `initialLoss` / `finalLoss` overlap when `iterations <= 200`.

5. **Vectorized H2H 8-Category Optimizer (`python/basketball/optimize.py` + `python/basketball/run.py optimize`)**
   - Given a predictions run directory (`predictions.json` + `draws.npz` + `draw-index.json`), target `periodId`, `teamId`, optional `opponentTeamId`, and roster/free-agent `eligibleGroups`:
     - Enumerate legal `4 G / 4 F-C / 2 Flex` 10-man lineups (0-game or unmapped bench players contribute `0` and never block a legal lineup).
     - Compute per-draw totals and attempt-weighted `FG%` / `FT%`.
     - Compare per draw against opponent's optimal legal lineup (or league-median/reference baseline if `opponentTeamId` is omitted).
     - Return `expectedCategoryWins`, `matchupWinProbability`, per-category win probabilities, `bestLineup`, `currentLineup` metrics, and top add/drop pairs ranked by marginal `ΔE[Category Wins]`.
   - Add comprehensive NumPy unit tests on synthetic draws.

**Verification Command (`@basketball-py` / `@verifier`):**
```bash
PYTHONPATH=python/basketball data/basketball-model-venv/bin/python -m unittest discover -s python/basketball -p 'test_*.py'
```

### 2B. TypeScript Track (`@ts-core`)
1. **Schema Update (`src/basketball/model-contracts.ts`)**
   - Add optional `eligibleGroups: z.array(z.enum(["G", "F/C"])).optional()` to `ModelPlayerSchema` (strict object).
2. **Dead-PID Lock Recovery & Signal Cleanup (`src/basketball/model-runner.ts`, `src/basketball/model-cli.ts`, `src/basketball/live-stats.ts`)**
   - Add dead-PID same-host stale lock recovery (archiving stale lock + cleaning orphaned `.stage-*` directories).
   - Register `SIGINT` / `SIGTERM` cleanup handlers for `daily.lock`, `refresh.lock`, and `acquire.lock`.
3. **Partial-Coverage Lineup Fallback (`src/basketball/weekly.ts`)**
   - When owned-player coverage is partial (e.g., 1 N/A bench player like Quion) but `>= 10` covered owned players can form a legal `4 G / 4 F-C / 2 Flex` lineup, still compute and return the conditional `lineup` and `waiverResearch` while keeping the incomplete-coverage blocker explicitly listed.
   - Preserve existing `tests/basketball-weekly.test.ts` expectations.
4. **Optimizer CLI Wiring (`src/basketball/cli.ts`, `src/basketball/model-cli.ts`)**
   - Add `weekly-optimize` CLI command invoking `python/basketball/run.py optimize` per the Cross-Agent Interface Contract below, with unit tests.

---

## Pillar 3 — Football Fantasy & Execution Reliability (`@football-py` + `@ts-core`)

### 3A. Python Track (`@football-py`)
1. **Conformal Calibration & Quantile/Injury Fixes (`python/scout/weekly_scout.py`, `python/scout/waiver_horizon.py`)**
   - Activate prior-season position-level conformal quantile expansion from `python/scout/calibration.py` when generating served quantiles in `weekly_scout.py` and `waiver_horizon.py`.
   - Clamp non-DST quantiles at `>= 0` while preserving monotonicity (`q10 <= q25 <= q50 <= q75 <= q90`).
   - In `weekly_scout.py`, fix `DOUBTFUL` (`'D'`) injury handling so it is zeroed (or heavily discounted consistently with `optimize-weekly-lineup.mjs`) instead of served at 100%.
   - In `waiver_horizon.py`, restrict `Q` (`0.5x`) and `D`/`O` (`0.0x`) haircuts strictly to `week == target_week` (keep `IR` zeroed for a multi-week window, e.g., 4 weeks; never permanently nuke a 1-week `Q` player's ROS value).
2. **Free-Agent Identity Blindness & TE Stacks (`python/scout/weekly_scout.py`, `python/scout/waiver_horizon.py`)**
   - In `weekly_scout.py`: fall back to prior-season (`SEASON - 1`) player identities when a player has 0 rows in `SEASON`; normalize names by stripping `Jr.`, `Sr.`, `II`, `III`, `IV` suffixes on both sides; prefer live ESPN `proTeamId` for current team/opponent/bye assignment instead of stale historical stat-row team.
   - In `waiver_horizon.py`: include `TE` alongside `WR` when computing QB pass-catcher stack correlations (`correlations`).
3. **Hermes Kickoff Pins (`tests/hermes-kickoff-jobs.py`)**
   - Update `tests/hermes-kickoff-jobs.py:42-43` to expect `model: "gpt-6.1-sol"` and `reasoning_effort: "low"` (matching `scripts/hermes-kickoff-jobs.py:23`).
4. **Unit Tests (`python/scout/`)**
   - Cover conformal calibration activation, non-negative non-DST quantiles, single-week `Q` horizon decay (ROS preserved), prior-season identity + suffix matching, and QB-TE stack correlations.

**Verification Commands (`@football-py` / `@verifier`):**
```bash
PYTHONPATH=python/scout:/home/jordan-stovik/Pardon_My_Trade/data/scout-pydeps /home/jordan-stovik/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3 -m unittest discover -s python/scout -p 'test_*.py'
python3 -m unittest tests/hermes-kickoff-jobs.py
```

### 3B. TypeScript & Node Track (`@ts-core`)
1. **Execution Reliability**
   - `src/config/runtime-config.ts` (already edited by coordinator): skip `.migration.lock` when `legacy-pmt-db-v1` is already applied + dead-PID stale lock reclamation; verify with `tests/runtime-storage-lock.test.ts`.
   - `scripts/refresh-tuesday-projections.mjs`: capture and include child `stderr` in `refreshThroughReadMcp` when the MCP subprocess closes unexpectedly.
   - `scripts/weekly-scout.mjs` & `scripts/evaluate-season.mjs`: guard/remove the dead `/home/jordan-stovik/.codex/plugins/.../mark_artifact_operation_started.mjs` call so both scripts run cleanly without `ENOENT`.
   - `src/mcp/kickoff-review.ts:309`: align hardcoded pins from `gpt-6-luna` / `xhigh` to `gpt-6.1-sol` / `low` (matching `scripts/hermes-kickoff-jobs.py:23`).
   - `tests/probabilistic.test.ts`: write temp test model files to `os.tmpdir()` instead of polluting `data/test-models-*.json`.
2. **Football Strategic Effectiveness**
   - `config/football/automatic-waivers.json` & `config/football/automatic-transactions.json`: raise `simulations` from `256` to `2048`.
   - `src/agents/waiver-lineup-probability.ts`: allow `TE` alongside `WR` in QB stack correlations.
   - `src/agents/automatic-waivers.ts`:
     - For specialist `DST` / `K`, evaluate blended `nextWeek` + `nearTerm` expected gain rather than purely myopic `nextWeek`.
     - Sort alternatives primarily by expected-gain-aware value (e.g., `expectedGain` / matchup win prob) rather than pure sign-test `improves - worsens`, while preserving `supported()` confidence gates and `tests/automatic-waivers.test.ts` contracts.
   - `scripts/execute-automatic-transaction.mjs`: pass `handcuffs`, `correlations`, and `opponentRoster` to `selectAutomaticWaivers(...)` (matching `run-automatic-waivers.mjs`), and allow verified schedule-backed `DST` streaming additions without requiring `hasOffensiveRole === true` player-card news.
   - `scripts/run-automatic-waivers.mjs`: for `opponentRoster`, if full roster isn't 100% in `horizonIds`, fall back to covered opponent starters rather than discarding the entire opponent matchup.
   - `src/agents/weekly-lineup.ts`: add an optional matchup win-probability optimization mode (given player distributions/quantiles + opponent score distribution) alongside the default mean optimizer, with tests.

**Verification Command (`@ts-core` first, then `@verifier`):**
```bash
npm run build && npm test
git diff --check
```

---

## Cross-Agent Interface Contracts

### Contract 1: Basketball `ModelPlayerSchema.eligibleGroups` (`@basketball-py` <-> `@ts-core`)
- **Producer:** `python/basketball/public_import.py` (and crosswalk/bundle builders)
- **Consumer & Validator:** `src/basketball/model-contracts.ts` (`ModelPlayerSchema`, `.strict()`), `python/basketball/optimize.py`, `src/basketball/weekly.ts`
- **Field Definition:**
  - `eligibleGroups?: ("G" | "F/C")[]` (optional on `ModelPlayerSchema` so existing bundles without it remain valid).
  - Mapping from Fantrax position data:
    - Guard-eligible (`G`, `PG`, `SG`) -> includes `"G"`
    - Forward/Center-eligible (`F`, `SF`, `PF`, `C`, `FC`, `F/C`) -> includes `"F/C"`
    - Multi-position players (e.g., `G/F`, `G/F/C`) -> `["G", "F/C"]`
- **Invariants:**
  - `participationProbability` in `predictions.json` MUST remain `null` (`z.null()` in `PredictionsSchema`).
  - `live_stats.py` MUST NOT set `eligible: false` solely for `countStatsAgree` > 0.05; emit `"stat-reconciliation-diff"` in `flags`.

### Contract 2: Basketball `python/basketball/run.py optimize` (`@basketball-py` <-> `@ts-core`)
- **Invocation:** `python python/basketball/run.py optimize <request.json> <out_dir>`
- **Request JSON (`<request.json>`):**
  ```json
  {
    "directory": "/abs/or/rel/path/to/predictions_run_dir",
    "periodId": "period-id",
    "teamId": "fantasy-team-id",
    "opponentTeamId": "optional-opponent-team-id-or-null",
    "opponentRoster": [
      {
        "playerId": "opp-player-id",
        "fantraxId": "optional-fantrax-id",
        "eligibleGroups": ["G", "F/C"]
      }
    ],
    "roster": [
      {
        "playerId": "player-id",
        "fantraxId": "optional-fantrax-id",
        "name": "Player Name",
        "eligibleGroups": ["G", "F/C"],
        "currentlyStarted": true
      }
    ],
    "freeAgents": [
      {
        "playerId": "fa-player-id",
        "fantraxId": "optional-fantrax-id",
        "name": "FA Name",
        "eligibleGroups": ["G"]
      }
    ],
    "maxAddDrops": 10
  }
  ```
  *(Note: `@basketball-py` and `@ts-core` may refine exact optional field names on board before finalizing; `@specs` will update this block if adjusted.)*
- **Output (`<out_dir>/optimize.json`):**
  - `periodId`, `teamId`, `opponentTeamId` (`string | null`)
  - `categories`: `["PTS", "REB", "AST", "ST", "BLK", "3PTM", "FG%", "FT%"]`
  - `currentLineup`: `{ playerIds: string[], expectedCategoryWins: number, matchupWinProbability: number, categoryWinProbabilities: Record<string, number> }`
  - `bestLineup`: `{ playerIds: string[], slots: Array<{ playerId: string, slot: "G" | "F/C" | "FLEX" }>, expectedCategoryWins: number, matchupWinProbability: number, categoryWinProbabilities: Record<string, number> }`
  - `addDropRecommendations`: `Array<{ addPlayerId: string, dropPlayerId: string, deltaExpectedCategoryWins: number, expectedCategoryWins: number, matchupWinProbability: number, bestLineupPlayerIds: string[] }>` sorted descending by `deltaExpectedCategoryWins`.
  - Legal lineup constraint: `4 G / 4 F-C / 2 Flex` (10-man); 0-game or unmapped bench players contribute `0` and never block a legal lineup.

### Contract 3: Hermes Kickoff Job Pins (`@football-py` <-> `@ts-core`)
- **Authoritative Pins:**
  - `model`: `"gpt-6.1-sol"`
  - `provider`: `"openai-codex"`
  - `reasoning_effort`: `"low"`
- **Locations that MUST match:**
  1. `scripts/hermes-kickoff-jobs.py:23` (`PINS`)
  2. `tests/hermes-kickoff-jobs.py:42-43`
  3. `src/mcp/kickoff-review.ts:309` (`kickoffSchedule`)

### Contract 4: `waiver-horizon.json` Schema (`@football-py` <-> `@ts-core`)
- Produced by `python/scout/waiver_horizon.py` (`schemaVersion: 2`, field shapes unchanged), consumed by `scripts/run-automatic-waivers.mjs`, `scripts/execute-automatic-transaction.mjs`, and `src/agents/waiver-lineup-probability.ts`.
- **Invariants:**
  - Served quantiles (`q10`, `q25`, `q50`, `q75`, `q90`) reflect Plan 28 conformal calibration and are monotonic and `>= 0` for all non-DST positions.
  - `Q` (`0.5x`) and `D`/`O` (`0.0x`) multipliers apply **only** to `week == target_week`; ROS weeks (`> target_week`) are un-penalized for 1-week `Q`/`D`/`O` designations (`IR` remains zeroed for its multi-week window).
  - `correlations` includes `QB` <-> `TE` stack pairs alongside `QB` <-> `WR`.
  - Free-agent identities include `SEASON - 1` fallback + suffix-stripped matching + live ESPN `proTeamId`.

---

## Verification Matrix & Status Table

Statuses: `SPEC_READY` -> `IMPLEMENTED` -> `VERIFIED` (or `BLOCKED`)

| ID | Pillar | Item | Owner | Status | Notes / Evidence |
| --- | --- | --- | --- | --- | --- |
| P1-a | Betting | `bankroll.py:94` Power-devig shrinkage + asymmetric test + `min_edge` | `@betting` | `VERIFIED` | #12, #13: `power_devig` shrinkage + `min_edge=0.0` default + asymmetric-odds test |
| P1-b | Betting | `paper.py` proposal guards (`min_edge=0.02`, `market_shrinkage=0.50`, `paper.db` compat) | `@betting` | `VERIFIED` | #12, #13: `proposal()` guards + append-only `proposal_metadata` (`paper.db` `PRAGMA integrity_check = ok`, `total=16, open=5`) |
| P1-c | Betting | `paper.py` `settle()` `min_settlement_delay_seconds=14400` | `@betting` | `VERIFIED` | #12, #13: `min_settlement_delay_seconds=4*3600` guard in `settle()` |
| P1-d | Betting | CLI `paper-proposals`, `paper-propose-all`, `paper-settle-schedule` | `@betting` | `VERIFIED` | #12, #13: wired in `prototype.py` & `__main__.py`, tested in `test_prototype_cli.py` |
| P1-e | Betting | `fit_market_anchored_meta` wired as `p_meta_anchored` in `nfl_evaluation.py` | `@betting` | `VERIFIED` | #12, #13: `AnchoredMetaModel` in `markets.py`, wired in `nfl_evaluation.py` |
| P1-f | Betting | Settle finished Week 11 proposals in `paper.db` (if network allows) | `@betting` | `VERIFIED` | #12, #13: settled 11 finished games (`equity=1082.9305`, 5 open); 93/93 pytest passed |
| P2-a | Bball-Py | Explicit participation modeling in `model.py:predict()` (`participationProbability: null`) | `@basketball-py` | `VERIFIED` | #14, #15: Beta(0.25,0.25) participation prior + active-only minute allocation (`test_model.py`) |
| P2-b | Bball-Py | Decouple `eligible` from 0.05 `countStatsAgree` (`"stat-reconciliation-diff"`) | `@basketball-py` | `VERIFIED` | #14, #15: `live_stats.py:reconcile_player()` + `"stat-reconciliation-diff"` flag (`test_live_stats.py`) |
| P2-c | Bball-Py | Crosswalk fixes (boxscore fallback, 0-GP suffix, `name-aliases.json`, 0-min row, `eligibleGroups`) | `@basketball-py` | `VERIFIED` | #14, #15: `live_stats.py` + `config/basketball/name-aliases.json` + `eligibleGroups` |
| P2-d | Bball-Py | Prune `inactive:` players from states/posterior & fix `initialLoss`/`finalLoss` overlap | `@basketball-py` | `VERIFIED` | #14, #15: `model.py:fit()` pruning + `loss_window` fix |
| P2-e | Bball-Py | Vectorized H2H 8-cat optimizer `optimize.py` + `run.py optimize` + NumPy tests | `@basketball-py` | `VERIFIED` | #14, #15: `optimize.py` + `run.py optimize` + `test_optimize.py` (22 passed, 1 skipped `PMT_TEST_MODEL_ARTIFACT`) |
| P2-f | Bball-TS | `ModelPlayerSchema.eligibleGroups`, dead-PID lock recovery + signal cleanup, partial-coverage `weekly.ts`, `weekly-optimize` CLI | `@ts-core` | `VERIFIED` | #16, #18: `model-contracts.ts`, `lock.ts` (`acquireBasketballLock`), `weekly.ts`, `weekly-optimize` CLI (`475/475` npm test) |
| P3-a | Football-Py | Conformal calibration in `weekly_scout.py` & `waiver_horizon.py`, non-DST `>= 0`, `DOUBTFUL` fix, single-week `Q` decay | `@football-py` | `VERIFIED` | #10, #11: `calibration.py:finalize_quantiles()`, `weekly_scout.py`, `waiver_horizon.py` (27/27 `python/scout` tests) |
| P3-b | Football-Py | FA identity blindness fix (`SEASON - 1` + suffix + `proTeamId`) & QB-TE stack correlations | `@football-py` | `VERIFIED` | #10, #11: `build_forecast_identities()`, `match_player_identity()`, `resolve_espn_team()`, `roster_relationships()` |
| P3-c | Football-Py | Align `tests/hermes-kickoff-jobs.py` to `gpt-6.1-sol` / `low` + unit tests | `@football-py` | `VERIFIED` | #10, #11: 6/6 `tests/hermes-kickoff-jobs.py`, added `test_waiver_horizon.py` & `test_weekly_scout_fixes.py` |
| P3-d | Football-TS | `runtime-config.ts` lock fix (`tests/runtime-storage-lock.test.ts`), `stderr` in `refresh-tuesday-projections.mjs`, dead `.codex` path removal, `probabilistic.test.ts` `tmpdir`, `kickoff-review.ts` pins | `@ts-core` | `VERIFIED` | #16, #18: `runtime-storage-lock.test.ts` (3/3), `refresh-tuesday-projections.mjs`, `weekly-scout.mjs`, `evaluate-season.mjs`, `kickoff-review.ts` & `server.ts` (`gpt-6.1-sol`/`low`), `probabilistic.test.ts` `os.tmpdir()` |
| P3-e | Football-TS | `simulations: 2048`, `TE` stacks in `waiver-lineup-probability.ts`, specialist `DST`/`K` & EV sort in `automatic-waivers.ts`, `execute-automatic-transaction.mjs`, `run-automatic-waivers.mjs` starter fallback, `weekly-lineup.ts` win-prob mode | `@ts-core` | `VERIFIED` | #16, #18: `automatic-waivers.json`/`automatic-transactions.json` (2048), `waiver-lineup-probability.ts`, `automatic-waivers.ts`, `execute-automatic-transaction.mjs`, `run-automatic-waivers.mjs`, `weekly-lineup.ts` (`475/475` npm test, `git diff --check` clean) |
