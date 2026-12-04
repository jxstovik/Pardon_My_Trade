# Live college basketball data and Fantrax mapping

The daily research lane now has a configured, credential-free public feed and an authenticated Fantrax identity audit. It does not promote a model or authorize transactions. The existing heartbeat retains its separately authorized Monday start/bench/position changes for already-owned players only.

## Sources and exactness

`config/basketball/public-data.json` pins the SportsDataverse release repository and permitted ESPN endpoints. The importer acquires current and previous season player boxes, team boxes, schedules and rosters, then supplements the recent archive gap with finalized ESPN scoreboard/summary responses. Releases use ending-season years: 2027 means 2026–27. Raw bytes, hashes, release publication times and actual retrieval times are retained under ignored `data/basketball/<league>/public-data/`. The cutoff is frozen after acquisition; a later download cannot be backdated into an earlier forecast.

SportsDataverse distributes these ESPN-derived datasets under [CC BY 4.0](https://raw.githubusercontent.com/sportsdataverse/hoopR-mbb-data/main/LICENSE.md). Attribution: SportsDataverse/hoopR and ESPN. PMT transforms schemas, reconciles identities, deduplicates games and records Fantrax corrections. See the [release-store documentation](https://github.com/sportsdataverse/sportsdataverse-data) and [loader implementation](https://github.com/sportsdataverse/hoopR/blob/main/R/load_mbb.R). These are two delivery paths for ESPN data, not independent corroborating providers.

Game rows retain integer shooting attempts/makes, rebounds, assists, steals, blocks, points and reported minutes. Shooting keys are parsed by name, never by changing column positions. Explicit DNP differs from missing data. Overtime duration comes from game periods. Team possessions are a **box-score estimate**, `FGA − ORB + TO + .475 × FTA`, following [KenPom's explanation](https://kenpom.com/blog/stats-explained/); they are not measured possession counts. Provider minutes can differ from Fantrax's displayed minutes.

## Identity and game verification

An exact normalized player name must also match a corroborated current school. School abbreviations require multiple unambiguous roster anchors or a reviewed direct profile mapping. Suffix-only variants additionally require current GP and counting-stat agreement. Other aliases require explicit evidence; Michael James/Mike James at Alabama State is supported by his [official school profile](https://bamastatesports.com/sports/mens-basketball/roster/mike-james/9636) and four exact game lines. Duplicate Fantrax IDs claiming the same provider athlete are quarantined together. Ambiguous names, missing schools and conflicting counts do not silently become recommendations.

The complete Fantrax Standard per-game export screens current GP and counting-stat means against exact game totals. Rounded means are never expanded into invented game rows. Verified profile game rows can supersede an ESPN row only after player, school, date and opponent/score proof. Both original and corrected values remain auditable. Physical Fantrax game IDs join ESPN IDs only with this proof. Unknown joins remain unresolved. An import does not verify the league's counted-start rules: existing native period boundaries and `countingRulesVerified: false` are preserved.

## Daily operation

Use the bundled Node 26 runtime and configured Python environment:

```sh
export PATH="$PWD/data/runtime/node-v26.11.1-linux-x64/bin:$PATH"
export PMT_BASKETBALL_PYTHON="$PWD/data/basketball-model-venv/bin/python"
npm run build
```

1. In authenticated Chrome, open this league's current-season Players page, clear filters, choose **All** status/team and **Standard** stats, then export the full CSV. Verify the league, season, view, row coverage and roster-status links. This is a read-only operation.
2. Create a metadata receipt using the actual download observation time, source URL and current ownership-label → team-ID mapping. Follow the shape of ignored `data/basketball/mmioj1mvmvgsc3io/fantrax-exports/latest.json`. Do not copy a new timestamp onto an old download. Import with `node dist/src/basketball/cli.js model-fantrax-import --csv /path/export.csv --metadata /path/receipt.json`. The command hashes and preserves the bytes.
3. Run `node dist/src/basketball/cli.js model-daily`, followed by `model-data-status` and `model-status`. The already-configured `model-source.json` acquires the public data before attempting an experimental model refresh. Fantrax receipts older than 24 hours and current archives older than 36 hours fail closed. A failed model refresh retains the previous forecast as stale.
4. Inspect the pinned revision's `mapping-audit.json`, `acquisition-summary.json` and `manifest.json`. Resolve owned-player discrepancies from exact Fantrax Recent Games rows; record actual observation times in `fantrax-exports/game-evidence.json`. If a fresh export conflicts with those corrections, withhold the player and refresh the evidence.

To configure a new installation explicitly, run `model-public-fetch --configure-daily yes --fantrax-metadata <receipt> --period-source config/basketball/banging-3s.capture.json --weekly-input <verified-weekly-capture> --game-evidence <exact-profile-evidence>`. The optional profile evidence is not a substitute for current ownership or source freshness. `weekly-forecast --predictions <run> --game-crosswalk <mapping-audit.json>` requires a manifest-verified mapping belonging to that prediction input. It does not establish official counted starts or category-win probabilities.

## Verified acquisition, November 16, 2026

The complete export contains 5,602 player IDs: 112 rostered, 5,487 free agents and three waiver rows. 5,341 identities match; 261 remain quarantined/unmatched. Matching alone does not imply counting-stat agreement or recommendation eligibility. All 13 owned players with a current school have verified identities and reconciled counting stats. Quion Williams remains excluded because Fantrax lists his school as N/A and a current provider identity has not been verified.

The imported bundle contains 223,400 exact player-game rows, 14,328 team-game rows and 12,137 games, including 48 fresh final summaries. These are historical plus current-season context, not 223,400 current-season appearances. Fifteen exact Fantrax profile rows verify five provider differences for Burton, Feroah, Karasinski and James. Source revision: `b755bfaf66a6895590c4bc8eca5f32e5771ae5a045d8769cc396bdd5dc81d4ad`; model-input hash: `f2fbf82b750834e12690c817a7e08c6be00eccb43535e0cbb2e76691c48e8ae1`.

The model remains experimental. A real PyMC fixture fit, including the minibatch branch and seeded archived replay, passes. The full-data pilot exceeded its 300-second limit during ADVI compilation with 146,729 played rows and 110,128 latent states. This machine lacks a C++ compiler. The default 1,800-second daily runtime has not been demonstrated; successful acquisition must not be reported as a successful live fit. Minibatching scales the likelihood to the complete dataset, and compact posterior storage retains current predictive states and global parameters rather than all historical states. The default prediction horizon is 14 days. These engineering changes do not establish calibration. No approved artifact has been replaced.

Validation: the compiled repository suite passed 464 tests with one existing Hermes scheduler model-name regression; Python basketball checks ran 14 tests, 13 passed and one optional sampling fit skipped. See [verification and runtime evidence](../../artifacts/basketball/2026-11-16/live-stats/README.md).

## November 17 heartbeat

Authenticated Chrome refreshed the P3 roster/schedule, matchup orientation, player news/cards, and current-season All/Standard full pool. The 5,602-ID export was hash-imported with its real retrieval time; the identical player-pool size does not refresh the separate public game archive. `model-daily` could not acquire the pinned public sources because DNS resolution failed, so the Nov16 archive and the retained experimental forecast remain stale. The last successful fit is still experimental and is not promoted. See [heartbeat evidence](../../artifacts/basketball/2026-11-17/overnight-check/result.md).
