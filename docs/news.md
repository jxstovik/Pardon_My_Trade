# Phase 2 news interfaces

The installed CPU runtime is documented in [sports_meta/README.md](../sports_meta/README.md). Its measured smoke evidence is [semif-cpu-smoke.json](../sports_meta/tests/evidence/semif-cpu-smoke.json).

`sports_meta/semif.py` is the actual SemIf shared-state adapter. It accepts a provenance-bearing `NewsDocument` plus explicit player candidates, runs the pinned Qwen3.5-4B GGUF through CPU llama.cpp, and returns native option probabilities for `active`, `limited`, and `out`. It validates finite normalized probabilities and matching option identities. The real two-player smoke used two CPU threads and zero GPU layers. No inference server remains running afterward.

These are uncalibrated conditional option scores. Candidate names are caller-supplied; this adapter does not also claim to extract names, summarize text, or provide calibrated injury probabilities. The source article is shared across the candidate questions. The reported model hash, tokenizer revision, prompt hashes, generation timestamp, and runtime metrics support an audit.

`sports_meta/news.py` provides a separate structured JSON contract for summaries, event types, player assessments, and exact evidence quotes. `FixtureNewsBackend` is deterministic test code. `LlamaCppHTTPBackend` uses an already-running loopback llama.cpp chat endpoint with JSON schema output. Its protocol and strict validators are tested with mocks; a real HTTP server smoke was not performed. Do not confuse those tests with the actual SemIf native-logit smoke.

For both interfaces, derived availability cannot predate the end of inference: `available_at = max(source_available_at, generated_at)`. The JSON path rejects duplicate keys, nonfinite/boolean probabilities, unknown fields, invalid sums, repeated player names, and evidence quotes absent from the article. Timestamp injection is for deterministic fixtures, never for backdating real inference.

SemIf is pinned to [TheoLeeCJ/SemIf commit 23cf1f3](https://github.com/TheoLeeCJ/SemIf/tree/23cf1f39fc9534fe81437200959b6dfc7106e45a). It uses the verified ggml-org Qwen3.5-4B GGUF and reference tokenizer described in the README. The custom CPU-only dependency lock intentionally omits unused upstream torch dependencies. Input/context/player count, output size, wall time, CPU time and process resources are bounded. Inference has a separate 5 GiB sampled child-process-tree RSS budget; ETL retains 4 GiB. Polling is not a hard kernel RSS limit.

```sh
sports_meta/.venv/bin/python -m pytest sports_meta/tests/test_news.py -q
```
