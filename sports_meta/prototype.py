"""Bounded NFL snapshot capture and durable research/paper forecast artifacts."""
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import json
import math
import os
import subprocess
import sys
import pyarrow.parquet as pq
from .nfl_evaluation import file_sha256, forecast_upcoming
from .lakehouse import utc


def capture_schedule(output, *, allow_network=False, timeout=120):
    """Capture one complete 2010..2026 schedule snapshot in a limited subprocess."""
    if not allow_network:
        raise ValueError("schedule acquisition requires allow_network=True")
    if not 1 <= timeout <= 120:
        raise ValueError("timeout must be 1..120 seconds")
    target = Path(output).resolve()
    if target.exists():
        raise ValueError("snapshot directory is immutable; choose a new output")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".sports-meta-capture-",dir=target.parent) as directory:
        work=Path(directory)
        env=dict(os.environ,POLARS_MAX_THREADS="2",OPENBLAS_NUM_THREADS="1",OMP_NUM_THREADS="1",
                 NFLREADPY_CACHE="off",NFLREADPY_TIMEOUT="25")
        errors=work/"stderr.log"
        with errors.open("wb") as stream:
            process=subprocess.run([sys.executable,"-m","sports_meta.prototype","--capture-worker",str(work)],
                env=env,timeout=timeout,stdout=subprocess.DEVNULL,stderr=stream)
        if process.returncode:
            with errors.open("rb") as stream:
                stream.seek(max(0,errors.stat().st_size-2000));detail=stream.read(2000).decode(errors="replace")
            raise RuntimeError(f"bounded schedule capture failed ({process.returncode}): {detail}")
        path=work/"schedules.parquet"
        metadata=json.loads((work/"snapshot.json").read_text())
        if not path.exists() or path.stat().st_size>128*1024**2 or not 1<=pq.ParquetFile(path).metadata.num_rows<=20_000:
            raise ValueError("schedule snapshot exceeds output bounds")
        if metadata["sha256"]!=file_sha256(path):
            raise ValueError("schedule snapshot digest mismatch")
        errors.unlink(missing_ok=True)
        work.rename(target)
    return metadata


def forecast_to_file(snapshot,artifacts,output,*,as_of=None):
    """Persist current forecasts and an optional fresh-price paper import JSON.

    Prices are automatically bridged only within five minutes of actual source
    acquisition. Re-saving an old snapshot never refreshes its quote age.
    """
    path=Path(output)
    if path.suffix != ".parquet":
        raise ValueError("forecast output must be a new .parquet file")
    metadata_path=path.with_suffix(".json")
    paper_path=path.with_name(path.stem+".paper.json")
    if any(item.exists() for item in (path,metadata_path,paper_path)):
        raise ValueError("forecast artifacts are immutable; choose a new output path")
    information_cutoff=datetime.now(timezone.utc) if as_of is None else utc(as_of)
    if information_cutoff>datetime.now(timezone.utc):
        raise ValueError("forecast information cutoff cannot be in the future")
    table=forecast_upcoming(snapshot,artifacts,as_of=information_cutoff)
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open("xb") as handle:
        pq.write_table(table,handle,compression="zstd")
    manifest=json.loads((Path(artifacts)/"manifest.json").read_text())
    source=json.loads(Path(snapshot).with_name("snapshot.json").read_text())
    generated=datetime.now(timezone.utc)
    source_observed=utc(source["observed_at"])
    fresh=(generated-source_observed).total_seconds()<=300
    quotes,predictions=[],[]
    for row in table.to_pylist():
        if row.get("p_meta") is None:
            continue
        identity=hashlib.sha256(json.dumps(dict(event=row["event_id"],model=manifest["model_sha256"],
            forecast_source=source["sha256"],probability=row["p_meta"]),sort_keys=True).encode()).hexdigest()
        predictions.append(dict(prediction_id=identity,event_id=row["event_id"],market="home_win",p_home_win=row["p_meta"],
            model_artifact_id=manifest["model_sha256"],trained_through_at=manifest["train_cutoff"],
            calibrated_through_at=manifest["meta_cutoff"] or manifest["calibration_cutoff"]))
        if fresh and row.get("decimal_home") is not None and row.get("decimal_away") is not None:
            quotes.append(dict(quote_id=source["sha256"]+":"+row["event_id"],event_id=row["event_id"],market="home_win",
                home_win_decimal=row["decimal_home"],away_decimal=row["decimal_away"],event_start_at=row["start_at"].isoformat(),
                source=source["source"],source_published_at=None))
    if predictions or quotes:
        with paper_path.open("x") as handle:
            json.dump(dict(quotes=quotes,predictions=predictions),handle,indent=2,allow_nan=False)
    report=dict(forecast_path=str(path),forecast_sha256=file_sha256(path),rows=table.num_rows,
        generated_at=generated.isoformat(),information_cutoff=information_cutoff.isoformat(),
        artifact_id=manifest["model_sha256"],source_sha256=source["sha256"],
        quote_original_observed_at=source_observed.isoformat(),paper_quotes=len(quotes),paper_predictions=len(predictions),
        paper_snapshot=str(paper_path) if predictions or quotes else None,
        paper_sha256=file_sha256(paper_path) if predictions or quotes else None,
        quote_freshness="within300seconds" if fresh else "stale_no_automatic_quote_bridge",
        status="paper_advisory_only",promotion="not_authorized")
    with metadata_path.open("x") as handle:
        json.dump(report,handle,indent=2,allow_nan=False)
    return report


def ingest_paper_file(ledger,snapshot):
    """Guard automatic bridge age; manual files remain observer-supplied data."""
    path=Path(snapshot)
    if path.name.endswith(".paper.json"):
        metadata_path=path.with_name(path.name[:-len(".paper.json")]+".json")
        if not metadata_path.exists():
            raise ValueError("automatic paper snapshot requires adjacent forecast metadata")
        metadata=json.loads(metadata_path.read_text())
        if not metadata.get("paper_sha256") or metadata["paper_sha256"]!=file_sha256(path):
            raise ValueError("automatic paper snapshot digest mismatch or missing")
        if path.stat().st_size>1_048_576:
            raise ValueError("paper snapshot exceeds one MiB")
        payload=json.loads(path.read_text())
        if payload.get("quotes"):
            observed=utc(metadata["quote_original_observed_at"])
            age=(datetime.now(timezone.utc)-observed).total_seconds()
            if not 0<=age<=300:
                raise ValueError("automatic paper quotes are stale; capture a new source snapshot")
    return ledger.ingest_snapshot_file(path)


def _valid_score(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0 and value == int(value):
        return int(value)
    return None


def settle_from_schedule(ledger, snapshot_path, *, min_settlement_delay_seconds=4 * 3600):
    """Settle open paper proposals from a schedule parquet snapshot (verifying adjacent snapshot.json if present)."""
    path = Path(snapshot_path)
    if not path.exists():
        raise ValueError("schedule snapshot does not exist")
    meta_path = path.with_name("snapshot.json")
    source = "schedule_parquet"
    if meta_path.exists():
        metadata = json.loads(meta_path.read_text())
        if metadata.get("sha256") != file_sha256(path):
            raise ValueError("schedule snapshot digest mismatch")
        source = metadata.get("source") or source
    parquet_file = pq.ParquetFile(path)
    if not 1 <= parquet_file.metadata.num_rows <= 20_000:
        raise ValueError("bounded schedule snapshot must contain 1..20000 rows")
    if not {"game_id", "home_score", "away_score"} <= set(parquet_file.schema_arrow.names):
        raise ValueError("schedule snapshot must contain game_id, home_score, away_score")
    scores = {}
    for row in parquet_file.read(columns=["game_id", "home_score", "away_score"]).to_pylist():
        hs = _valid_score(row.get("home_score"))
        aws = _valid_score(row.get("away_score"))
        if hs is not None and aws is not None and row.get("game_id"):
            scores[row["game_id"]] = (hs, aws)
    open_proposals = ledger.proposals(open_only=True)
    settled = []
    skipped_missing_score = 0
    skipped_too_early = 0
    for prop in open_proposals:
        pair = scores.get(prop["event_id"])
        if pair is None:
            skipped_missing_score += 1
            continue
        hs, aws = pair
        try:
            settled.append(ledger.settle(
                proposal_id=prop["proposal_id"],
                home_score=hs,
                away_score=aws,
                source=source,
                min_settlement_delay_seconds=min_settlement_delay_seconds,
            ))
        except ValueError as exc:
            message = str(exc)
            if "within" in message or "cannot predate" in message:
                skipped_too_early += 1
                continue
            raise
    return {
        "settled": settled,
        "settled_count": len(settled),
        "skipped_missing_score": skipped_missing_score,
        "skipped_too_early": skipped_too_early,
        "open_remaining": len(open_proposals) - len(settled),
    }


def _capture_worker(directory):
    import resource
    resource.setrlimit(resource.RLIMIT_AS,(3*1024**3,3*1024**3))
    resource.setrlimit(resource.RLIMIT_CPU,(90,90))
    resource.setrlimit(resource.RLIMIT_FSIZE,(128*1024**2,128*1024**2))
    from importlib.metadata import version
    import nflreadpy as nfl
    path=Path(directory)/"schedules.parquet"
    seasons=list(range(2010,2027))
    frame=nfl.load_schedules(seasons=seasons)
    if not 1<=frame.height<=20_000:
        raise ValueError("NFL schedule exceeds bounded rows")
    frame.write_parquet(path,compression="zstd")
    metadata=dict(source="nflreadpy.load_schedules",version=version("nflreadpy"),
        observed_at=datetime.now(timezone.utc).isoformat(),seasons=seasons,rows=frame.height,
        sha256=file_sha256(path),historical_availability="unknown; retrospective evaluation assumptions only",
        dictionary="https://nflreadr.nflverse.com/articles/dictionary_schedules.html",
        acquisition_limits=dict(address_space_bytes=3*1024**3,cpu_seconds=90,wall_seconds=120,output_bytes=128*1024**2))
    (Path(directory)/"snapshot.json").write_text(json.dumps(metadata,indent=2))


if __name__=="__main__":
    if len(sys.argv)==3 and sys.argv[1]=="--capture-worker":
        _capture_worker(sys.argv[2])
    else:
        raise SystemExit("prototype is used through python -m sports_meta")
