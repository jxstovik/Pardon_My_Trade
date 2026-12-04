"""CPU SemIf shared-state option scoring; no generated JSON probabilities.

Requires the separately installed, pinned SemIf runtime and a local GGUF. All
questions in a call share the exact same article. Scores are conditional on the
three supplied options and are explicitly uncalibrated.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from tempfile import TemporaryDirectory

from .news import AVAILABILITY_STATES, NewsDocument

SEMIF_COMMIT = "23cf1f39fc9534fe81437200959b6dfc7106e45a"
TOKENIZER_REVISION = "851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a"


def score_availability(document: NewsDocument, player_names, *, gguf,
                       tokenizer="Qwen/Qwen3.5-4B", revision=TOKENIZER_REVISION,
                       timeout=300, max_tokens=2048):
    from .news import _unique_object
    source = document.normalized()
    names = list(player_names)
    if not 1 <= len(names) <= 16 or len(set(names)) != len(names):
        raise ValueError("one to sixteen distinct players required")
    if any(not isinstance(name, str) or not name.strip() or len(name) > 120 for name in names):
        raise ValueError("invalid player name")
    if not Path(gguf).is_file() or not 1 <= timeout <= 600 or not 128 <= max_tokens <= 4096:
        raise ValueError("local GGUF and bounded inference parameters required")
    descriptions = ("Available to play without a stated limitation.",
                    "Availability uncertain or participation limited.", "Unavailable to play.")
    rows = [{"id": str(i), "state": source["text"],
             "question": f"What availability does this article support for {name}? Use limited when uncertain.",
             "options": [{"id": state, "description": description}
                         for state, description in zip(AVAILABILITY_STATES, descriptions)]}
            for i, name in enumerate(names)]
    with TemporaryDirectory(prefix="sports-meta-semif-") as directory:
        input_path, output = Path(directory) / "input.jsonl", Path(directory) / "output.jsonl"
        input_path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        command = [sys.executable, "-m", "sports_meta.semif_worker", "--mode", "shared",
                   "--backend", "llamacpp", "--gguf", str(Path(gguf).resolve()),
                   "--llama-threads", "2", "--model", tokenizer, "--revision", revision,
                   "--input", str(input_path), "--output", str(output),
                   "--max-tokens", str(max_tokens)]
        env = dict(os.environ, OMP_NUM_THREADS="2", OPENBLAS_NUM_THREADS="1",
                   TOKENIZERS_PARALLELISM="false")
        # Logs go to disk with a bounded runtime; avoid pipe buffering model logs.
        import psutil
        peak_rss = 0
        started = time.monotonic()
        with (Path(directory) / "runtime.log").open("wb") as log:
            process = subprocess.Popen(command, env=env, stdout=log, stderr=log)
            root = psutil.Process(process.pid)
            try:
                while process.poll() is None:
                    processes = [root, *root.children(recursive=True)]
                    rss = 0
                    for child in processes:
                        try:
                            rss += child.memory_info().rss
                        except psutil.NoSuchProcess:
                            pass
                    peak_rss = max(peak_rss, rss)
                    if rss > 5 * 1024**3 or time.monotonic() - started > timeout:
                        for child in reversed(processes):
                            try:
                                child.kill()
                            except psutil.NoSuchProcess:
                                pass
                        raise RuntimeError(f"SemIf exceeded 5GiB RSS or {timeout}s wall-time: peak={peak_rss}, elapsed={time.monotonic()-started:.1f}s")
                    time.sleep(.05)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
        if process.returncode:
            with (Path(directory) / "runtime.log").open("rb") as log:
                log.seek(max(0, log.seek(0, 2) - 3000))
                tail = log.read().decode(errors="replace")
            raise RuntimeError(f"SemIf failed ({process.returncode}): {tail}")
        if not output.exists() or output.stat().st_size > 1024 * 1024:
            raise ValueError("invalid bounded SemIf output")
        scores = [json.loads(line, object_pairs_hook=_unique_object) for line in output.read_text().splitlines()]
    if len(scores) != len(names):
        raise ValueError("SemIf result count mismatch")
    import math
    assessments = []
    for i, (name, score) in enumerate(zip(names, scores)):
        probabilities = score.get("probabilities", [])
        if score.get("id") != str(i) or score.get("option_ids") != list(AVAILABILITY_STATES):
            raise ValueError("SemIf option identity mismatch")
        if len(probabilities) != 3 or any(type(p) not in (int, float) or not math.isfinite(p) or not 0 <= p <= 1 for p in probabilities):
            raise ValueError("invalid SemIf probabilities")
        if not math.isclose(sum(probabilities), 1, abs_tol=1e-6):
            raise ValueError("SemIf probabilities must sum to one")
        assessments.append({"player_name": name,
            "availability_probabilities": dict(zip(AVAILABILITY_STATES, probabilities)),
            "prompt_sha256": score["prompt_sha256"], "model": score["model"],
            "shared_timing": score.get("shared_timing", {})})
    generated = datetime.now(timezone.utc)
    return {"article_id": source["article_id"], "source": source["source"],
            "source_available_at": source["available_at"].isoformat(),
            "generated_at": generated.isoformat(),
            "available_at": max(generated, source["available_at"]).isoformat(),
            "probability_status": "uncalibrated_conditional_option_scores",
            "runtime": {"peak_process_tree_rss_bytes": peak_rss,
                        "elapsed_seconds": time.monotonic() - started, "rss_poll_seconds": .05,
                        "limits": "5GiB sampled RSS, 8GiB address space, 300 CPU seconds, 8MiB output/log"},
            "semif_commit": SEMIF_COMMIT, "assessments": assessments}
