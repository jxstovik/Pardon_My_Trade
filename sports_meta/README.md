# Sports meta-modeling pipeline

An isolated CPU-only research subsystem covering the five-phase plan: bounded sports ingestion, structured news scoring, chronological LightGBM/Ridge models, CQR/copula/market fusion, and DFS/Kelly optimization. See [architecture state](../architecture_state.md) for completed gates and remaining research limits.

## Run the installed system

From the repository root:

```sh
export PATH="$HOME/.local/bin:$PATH"
node --version
npm --version
sports_meta/.venv/bin/python -m pytest sports_meta/tests -q
sports_meta/.venv/bin/python -m sports_meta demo --output data/sports-meta-demo
```

The demo writes inputs, OOF predictions, meta predictions, and `report.json`. Its dataset and market lines are synthetic. It executes genuine learners/solvers but does not establish predictive accuracy or an investment edge. `demo.py` illustrates the library interfaces and chronological calibration partitions.

### Lakehouse

```sh
sports_meta/.venv/bin/python -m sports_meta --root data/my-lake fixture
sports_meta/.venv/bin/python -m sports_meta --root data/my-lake inspect --table events --at 2024-09-10T00:00:00Z
sports_meta/.venv/bin/python -m sports_meta --root data/my-lake import-provider --sport nfl --request '{"season":2024}' --allow-network
sports_meta/.venv/bin/python -m sports_meta --root data/my-lake compact --table player_event_stats
sports_meta/.venv/bin/python -m sports_meta arrow-demo
```

NBA requests use `{"player_id":2544,"start":"2024-01-01","end":"2024-01-07"}`; MLB uses one batter/day, for example `{"player_id":592450,"start":"2024-06-01","end":"2024-06-01"}`. Network requests require explicit opt-in. Date-only provider events carry `event_time_precision="date"`; do not use them as exact kickoff timestamps.

Typed schemas live in `schema.py`: events, player_event_stats, features, labels, target_registry, predictions. Every row carries revision/source/availability provenance. Numeric nulls remain unknown. Live ingestion requires real version/run/snapshot metadata; fixture defaults are not accepted as live provenance. The retained Arrow snapshot is the normalized acquisition output, not every original provider field.

Queries read only explicitly committed Parquet paths. Re-ingesting identical content preserves first-observation provenance. Changed content under an existing revision is rejected. Compaction atomically swaps the manifest, preserving every revision and retaining old files for audit. Use one writer, a maximum of 10,000 active files per table, and bounded readers (`iter_as_of`); bounded inspection calls do not return all rows. No automatic prototype-schema migration is provided.

### Real CPU news scoring

The downloaded GGUF and pinned tokenizer cache are on disk under `data/sports-meta-models`. Create a JSON file with `article_id`, `source`, `text`, and timezone-aware `observed_at` (optional publication/version/run metadata), then run:

```sh
HF_HOME="$PWD/data/sports-meta-models/hf" HF_HUB_OFFLINE=1 \
  sports_meta/.venv/bin/python -m sports_meta news \
  --document article.json --players "Player One" "Player Two" \
  --gguf data/sports-meta-models/Qwen3.5-4B-Q4_K_M.gguf --output triage.json
```

The output path must be new. SemIf shares article state across player questions and reads native option logits via CPU llama.cpp; it does not generate numeric probability prose. `active/limited/out` probabilities are conditional option scores, **not calibrated injury probabilities**. `news.py` also provides a separately tested structured-JSON HTTP backend. Neither backend automatically changes sports-model features.

## Memory and scope

Run heavy stages sequentially. ETL uses a 4 GiB sampled RSS budget, DuckDB 2 GiB/two threads, and bounded batches. Provider workers impose Linux address-space/CPU/file/time limits before importing upstream libraries. NFL acquisition is eager inside that bounded child. The one-million-row synthetic ETL passed below 900 MiB sampled RSS.

Qwen inference has a separate **5 GiB sampled RSS limit** and 8 GiB virtual-address limit; its two-player smoke measured about 4.88 GiB RSS. The 4 GiB trial was stopped by the guard. Context, player count, runtime and output sizes are bounded. Polling can miss short peaks and double-count shared pages; it is not a hard RSS cgroup. No background inference server remains running after a call.

The code has no Pandas transformation pipeline. pybaseball returns a narrow Pandas response which is converted to Polars immediately. Several dependencies install Pandas transitively. Arrow buffer sharing is verified for a primitive handoff only; Parquet decoding and other conversions can copy.

## Fresh CPU installation

Python 3.14 is the tested version. Create a local venv with pip (install your OS venv/ensurepip support if absent), then:

```sh
python3 -m venv sports_meta/.venv
sports_meta/.venv/bin/python -m pip install --no-deps \
  --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu \
  -r sports_meta/requirements-cpu.lock
sports_meta/.venv/bin/python -m pip install --no-deps -e ./sports_meta
```

The lock includes the full tested CPU package set. `--no-deps` is intentional: SemIf's full upstream metadata requests torch/GPU-oriented dependencies and different pins that are not used by its tested llama.cpp/tokenizer path. Do not silently replace this with its default installation. The official prebuilt CPU wheel avoids needing a system compiler. No system packages were installed; sudo required interactive authentication, so that route was abandoned.

The actual runtime is pinned to [SemIf commit 23cf1f3](https://github.com/TheoLeeCJ/SemIf/tree/23cf1f39fc9534fe81437200959b6dfc7106e45a), llama-cpp-python 0.3.35 and Transformers 5.17.0. The model is [ggml-org/Qwen3.5-4B-GGUF](https://huggingface.co/ggml-org/Qwen3.5-4B-GGUF/tree/8d43d974efc48399cb58957ad49c8b26bf5a109c), file `Qwen3.5-4B-Q4_K_M.gguf`, SHA256 `217002fa8008ef4fc6d548353a3aebef055a96e6ff8e0e2c0953ef8254a89c14`. Tokenizer revision is pinned in `semif.py`. Model files are not committed.

## Validation and mathematics

```sh
sports_meta/.venv/bin/python -m sports_meta.tests.rss_monitor -- \
  sports_meta/.venv/bin/python -m sports_meta.tests.stress_worker 1000000
```

The 85-test suite covers temporal leakage, immutable revisions, corruption recovery, strict news schemas, CQR chronology, copula marginals, devig solvers, meta-model chronology, lineup feasibility and Kelly behavior. Committed [evidence](tests/evidence/) includes live-provider, CPU-news, scale and synthetic integration results. The existing PMT suite has one unrelated Hermes model-pin expectation failure (464/465 passing).

For lineup assignment, binary `x[p,s]` means player p fills slot s. The MILP maximizes `sum projection[p]*x[p,s]` subject to exactly one player per slot, at most one slot per player, eligibility, salary cap and optional team caps. Already-started or unavailable projections are excluded. Real contest rules must be supplied explicitly.

For joint scenario net returns `R[k,i]`, full Kelly maximizes `sum w[k]*log(1 + sum R[k,i]*f[i])`, with `f >= 0`, per-asset caps and total exposure below one. Deployment fractions are `f/4`. The same joint scenarios and weights drive Monte Carlo; one-period return variance scales by 1/16, while loss reduction is not guaranteed on every path.

CQR follows the separate fit/conformalize/predict workflow in [MAPIE](https://mapie.readthedocs.io/en/stable/api/regression/). Its endpoints are intervals, not full marginal CDFs. Copula inverse CDFs and latent correlations are separate inputs. Base calibration and market fusion must use earlier OOF scores and labels available at the fit cutoff. Real temporal drift requires held-out empirical coverage checks; synthetic results do not justify exchangeability or profitability claims.


## NFL research and forward paper prototype

The [prototype guide](../docs/sports-meta-prototype.md) covers bounded schedule capture, frozen chronological modeling, bankroll evaluation, and a durable SQLite paper ledger. The [real-data validation report](tests/evidence/prototype/validation.md) includes model/market calibration comparisons and bankroll curves. Training uses 2010–2021, calibration 2022, meta fit 2023, and holdouts 2024–2025.

The meta-model does not demonstrate an advantage over the market. Historical capped quarter-Kelly loses 18.85% across the two holdout seasons, with 26.43% maximum drawdown. Archived quote timing/revisions are unknown; these are research simulations, not realized returns. Future observations and actual later outcomes must accumulate before forward performance can be evaluated. No live wager or DFS submission is implemented.
