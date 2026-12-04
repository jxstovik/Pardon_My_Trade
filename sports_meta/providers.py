"""Narrow opt-in provider acquisition and canonical normalization.

Upstream libraries may materialize their entire requested response. A Linux
subprocess applies address-space, CPU, output-file and wall-time limits before
acquisition. No historical publication times are inferred from event dates.
"""
from contextlib import contextmanager
from datetime import date, datetime, timezone
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import hashlib
import json
import os
import subprocess
import shutil
import sys
import pyarrow as pa
import pyarrow.ipc as ipc

PROVIDERS = {"nfl": "nflreadpy", "nba": "nba_api", "mlb": "pybaseball"}
MAX_OUTPUT_BYTES = 128 * 1024**2


def validate_request(sport, request):
    if sport not in PROVIDERS:
        raise ValueError("sport must be nfl, nba or mlb")
    request = dict(request)
    if sport == "nfl":
        if set(request) != {"season"} or type(request["season"]) is not int or not 1999 <= request["season"] <= datetime.now(timezone.utc).year:
            raise ValueError("NFL requires exactly one supported integer season")
    else:
        if set(request) != {"player_id", "start", "end"} or type(request["player_id"]) is not int or request["player_id"] <= 0:
            raise ValueError("NBA/MLB require one integer player_id and start/end dates")
        start, end = date.fromisoformat(request["start"]), date.fromisoformat(request["end"])
        if not 0 <= (end - start).days <= (6 if sport == "nba" else 0):
            raise ValueError("NBA window is at most seven days; MLB exactly one day")
    return request


@contextmanager
def acquire(sport, request, *, allow_network=False, timeout=120):
    """Yield (Arrow path, provenance). No network activity without explicit opt-in.

    Limits: 3GiB virtual address space, 90 CPU seconds, 128MiB output,
    120 wall seconds maximum, two provider threads; one child at a time.
    """
    request = validate_request(sport, request)
    if not allow_network:
        raise ValueError("provider network access requires allow_network=True")
    if not 1 <= timeout <= 120:
        raise ValueError("timeout must be between 1 and 120 seconds")
    with TemporaryDirectory(prefix="sports-meta-provider-") as directory:
        output = Path(directory) / "response.arrow"
        env = dict(os.environ, POLARS_MAX_THREADS="2", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", NFLREADPY_CACHE="off", NFLREADPY_TIMEOUT="25")
        errors_path = Path(directory) / "errors.log"
        with errors_path.open("wb") as errors:
            process = subprocess.run([sys.executable, "-m", "sports_meta.provider_worker", sport,
                                      json.dumps(request), str(output)], env=env, timeout=timeout,
                                     stdout=subprocess.DEVNULL, stderr=errors)
        if process.returncode:
            with errors_path.open("rb") as errors:
                errors.seek(max(0, errors_path.stat().st_size - 2000))
                detail = errors.read(2000).decode(errors="replace")
            raise RuntimeError(f"bounded provider failed ({process.returncode}): {detail}")
        if not output.exists() or output.stat().st_size > MAX_OUTPUT_BYTES:
            raise ValueError("provider response exceeds bounded output")
        metadata = json.loads(output.with_suffix(".json").read_text())
        digest = hashlib.sha256()
        with output.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        metadata["snapshot_sha256"] = digest.hexdigest()
        yield output, metadata


def normalize_batches(sport, batches, provenance):
    """Normalize injected canonical provider Arrow batches for deterministic QA.

    Raw batch columns: event_id, player_id, event_time, stat_name, value, unit,
    event_time_precision. Source/version/observed/run provenance is explicit.
    """
    from .lakehouse import utc
    for field in ("source_version", "observed_at", "ingestion_run_id", "snapshot_sha256"):
        if not provenance.get(field):
            raise ValueError(f"provider provenance requires {field}")
    digest = provenance["snapshot_sha256"]
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("snapshot_sha256 must be a SHA256 digest")
    observed = utc(provenance["observed_at"])
    source = f"{PROVIDERS[sport]}:player-event-stats"
    ingested = datetime.now(timezone.utc)
    for batch in batches:
        if batch.num_rows > 100_000:
            raise ValueError("provider batch exceeds row bound")
        for row in batch.to_pylist():
            event_id, player_id, stat = str(row["event_id"]), str(row["player_id"]), row["stat_name"]
            identity = json.dumps([sport, event_id, player_id, stat], separators=(",", ":"))
            value = row["value"]
            content = dict(event_id=f"{sport}-{event_id}", player_id=f"{sport}-{player_id}",
                           event_time=utc(row["event_time"]), stat_name=stat, value=value, unit=row["unit"],
                           event_time_precision=row["event_time_precision"])
            revision = hashlib.sha256(json.dumps(content, default=str, sort_keys=True).encode()).hexdigest()
            yield dict(content, entity_id=identity, revision_id=revision, source=source,
                       source_snapshot_sha256=digest, schema_version="1", source_version=provenance["source_version"],
                       ingestion_run_id=provenance["ingestion_run_id"], observed_at=observed,
                       available_at=observed, ingested_at=ingested, published_at=None)


def import_provider(lake, sport, request, *, allow_network=False, acquire_fn=acquire):
    """Acquire and import normalized statistics, with injectable fixture boundary."""
    validate_request(sport, request)
    with acquire_fn(sport, request, allow_network=allow_network) as (path, provenance):
        path = Path(path)
        if path.stat().st_size > MAX_OUTPUT_BYTES:
            raise ValueError("provider output exceeds byte bound")
        digest = hashlib.sha256()
        with path.open("rb") as raw:
            for chunk in iter(lambda: raw.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != provenance.get("snapshot_sha256"):
            raise ValueError("provider snapshot digest mismatch")
        run_id = provenance.get("ingestion_run_id", "")
        if not run_id or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in run_id):
            raise ValueError("invalid ingestion run identifier")
        snapshots = lake.root / "source_snapshots"
        snapshots.mkdir(exist_ok=True)
        retained = snapshots / (digest.hexdigest() + ".arrow")
        if retained.exists():
            existing = hashlib.sha256()
            with retained.open("rb") as raw:
                for chunk in iter(lambda: raw.read(1024 * 1024), b""):
                    existing.update(chunk)
            if existing.hexdigest() != digest.hexdigest():
                raise ValueError("retained provider snapshot digest mismatch")
        audit = snapshots / (run_id + ".json")
        audit_text = json.dumps(provenance, default=str, sort_keys=True)
        if audit.exists() and json.loads(audit.read_text()) != json.loads(audit_text):
            raise ValueError("ingestion run provenance is immutable")
        if retained.exists():
            existing_digest = hashlib.sha256()
            with retained.open("rb") as raw:
                for chunk in iter(lambda: raw.read(1024 * 1024), b""):
                    existing_digest.update(chunk)
            if existing_digest.hexdigest() != digest.hexdigest():
                raise ValueError("retained source snapshot corrupted")
        else:
            temporary = snapshots / (uuid4().hex + ".tmp")
            shutil.copyfile(path, temporary)
            temporary.replace(retained)
        run_path = snapshots / (run_id + ".json")
        audit = json.dumps(provenance, default=str, sort_keys=True)
        if run_path.exists() and run_path.read_text() != audit:
            raise ValueError("immutable ingestion run metadata conflict")
        if not run_path.exists():
            with run_path.open("x") as handle:
                handle.write(audit)
        with pa.memory_map(str(path), "r") as handle:
            reader = ipc.open_file(handle)
            batches = (reader.get_batch(i) for i in range(reader.num_record_batches))
            return lake.ingest_live("player_event_stats", normalize_batches(sport, batches, provenance))
