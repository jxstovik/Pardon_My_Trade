"""Durable CLI integration guards; external acquisition is opt-in."""
from datetime import datetime,timedelta,timezone
import hashlib
import json
import subprocess
import sys
import polars as pl
import pytest
from sports_meta.paper import PaperLedger
from sports_meta.prototype import capture_schedule,ingest_paper_file,forecast_to_file,settle_from_schedule


class Ledger:
    def ingest_snapshot_file(self,path):
        return {"ingested":str(path)}


def bridge(tmp_path,age=0):
    path=tmp_path/'forecast.paper.json'
    path.write_text(json.dumps({"quotes":[{}],"predictions":[]}))
    metadata=tmp_path/'forecast.json'
    metadata.write_text(json.dumps({"paper_sha256":hashlib.sha256(path.read_bytes()).hexdigest(),
        "quote_original_observed_at":(datetime.now(timezone.utc)-timedelta(seconds=age)).isoformat()}))
    return path


def test_capture_requires_network_opt_in_without_creating_output(tmp_path):
    output=tmp_path/'snapshot'
    with pytest.raises(ValueError,match='allow_network'):
        capture_schedule(output)
    assert not output.exists()


def test_automatic_bridge_checks_original_age_and_payload_digest(tmp_path):
    path=bridge(tmp_path)
    assert ingest_paper_file(Ledger(),path)['ingested']==str(path)
    path.write_text('{"quotes":[],"predictions":[]}')
    with pytest.raises(ValueError,match='digest'):
        ingest_paper_file(Ledger(),path)
    path=bridge(tmp_path,age=301)
    with pytest.raises(ValueError,match='stale'):
        ingest_paper_file(Ledger(),path)


def test_automatic_bridge_requires_metadata_manual_file_has_observer_responsibility(tmp_path):
    path=tmp_path/'forecast.paper.json';path.write_text('{}')
    with pytest.raises(ValueError,match='metadata'):
        ingest_paper_file(Ledger(),path)
    manual=tmp_path/'manual.json';manual.write_text('{}')
    assert ingest_paper_file(Ledger(),manual)['ingested']==str(manual)


def test_forecast_output_paths_are_immutable_before_model_load(tmp_path):
    output=tmp_path/'forecast.parquet';output.write_bytes(b'existing')
    with pytest.raises(ValueError,match='immutable'):
        forecast_to_file('unused','unused',output)
    with pytest.raises(ValueError,match='parquet'):
        forecast_to_file('unused','unused',tmp_path/'wrong.json')


def test_settle_from_schedule_verifies_sha256_respects_delay_and_is_idempotent(tmp_path):
    now = datetime.now(timezone.utc)
    past_start = (now - timedelta(hours=6)).isoformat().replace("+00:00", "Z")
    recent_start = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    clock_time = [now - timedelta(hours=7)]
    paper = PaperLedger(tmp_path / "paper.db", clock=lambda: clock_time[0])
    paper.ingest_snapshot({
        "quotes": [
            {"quote_id": "q1", "event_id": "g_done", "market": "home_win",
             "home_win_decimal": "2.10", "away_decimal": "1.80",
             "event_start_at": past_start, "source": "test", "source_published_at": None},
            {"quote_id": "q2", "event_id": "g_live", "market": "home_win",
             "home_win_decimal": "2.10", "away_decimal": "1.80",
             "event_start_at": recent_start, "source": "test", "source_published_at": None},
            {"quote_id": "q3", "event_id": "g_missing", "market": "home_win",
             "home_win_decimal": "2.10", "away_decimal": "1.80",
             "event_start_at": past_start, "source": "test", "source_published_at": None},
        ],
        "predictions": [
            {"prediction_id": "p1", "event_id": "g_done", "market": "home_win",
             "p_home_win": "0.60", "model_artifact_id": "m1",
             "trained_through_at": (now - timedelta(hours=8)).isoformat().replace("+00:00", "Z"),
             "calibrated_through_at": (now - timedelta(hours=8)).isoformat().replace("+00:00", "Z")},
            {"prediction_id": "p2", "event_id": "g_live", "market": "home_win",
             "p_home_win": "0.60", "model_artifact_id": "m1",
             "trained_through_at": (now - timedelta(hours=8)).isoformat().replace("+00:00", "Z"),
             "calibrated_through_at": (now - timedelta(hours=8)).isoformat().replace("+00:00", "Z")},
            {"prediction_id": "p3", "event_id": "g_missing", "market": "home_win",
             "p_home_win": "0.60", "model_artifact_id": "m1",
             "trained_through_at": (now - timedelta(hours=8)).isoformat().replace("+00:00", "Z"),
             "calibrated_through_at": (now - timedelta(hours=8)).isoformat().replace("+00:00", "Z")},
        ],
    })
    assert paper.propose_all()["proposed_count"] == 3
    clock_time[0] = now

    parquet_path = tmp_path / "schedules.parquet"
    pl.DataFrame({
        "game_id": ["g_done", "g_live", "g_missing"],
        "home_score": [24, 10, None],
        "away_score": [17, 7, None],
    }).write_parquet(parquet_path)

    snap_meta = tmp_path / "snapshot.json"
    snap_meta.write_text(json.dumps({"sha256": "bad_digest", "source": "synthetic"}))
    with pytest.raises(ValueError, match="digest mismatch"):
        settle_from_schedule(paper, parquet_path)

    snap_meta.write_text(json.dumps({
        "sha256": hashlib.sha256(parquet_path.read_bytes()).hexdigest(),
        "source": "synthetic-schedule",
    }))
    first = settle_from_schedule(paper, parquet_path)
    assert first["settled_count"] == 1
    assert first["settled"][0]["outcome"] == "home"
    assert first["skipped_too_early"] == 1
    assert first["skipped_missing_score"] == 1
    assert first["open_remaining"] == 2

    # Idempotent second run
    second = settle_from_schedule(paper, parquet_path)
    assert second["settled_count"] == 0
    assert second["open_remaining"] == 2


def test_cli_paper_proposals_propose_all_and_settle_schedule(tmp_path):
    now = datetime.now(timezone.utc)
    future_start = (now + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    past_train = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    snap_json = tmp_path / "snap.json"
    snap_json.write_text(json.dumps({
        "quotes": [
            {"quote_id": "q1", "event_id": "g1", "market": "home_win",
             "home_win_decimal": "2.10", "away_decimal": "1.80",
             "event_start_at": future_start, "source": "cli-test", "source_published_at": None},
        ],
        "predictions": [
            {"prediction_id": "p1", "event_id": "g1", "market": "home_win",
             "p_home_win": "0.60", "model_artifact_id": "m1",
             "trained_through_at": past_train, "calibrated_through_at": past_train},
        ],
    }))
    ledger_path = tmp_path / "cli_paper.db"

    def run_cli(*cli_args):
        proc = subprocess.run(
            [sys.executable, "-m", "sports_meta", *cli_args],
            capture_output=True, text=True, check=True,
        )
        return json.loads(proc.stdout)

    run_cli("paper-ingest", "--ledger", str(ledger_path), "--snapshot", str(snap_json))
    proposed = run_cli("paper-propose-all", "--ledger", str(ledger_path),
                       "--quote-max-age-seconds", "300", "--min-edge", "0.02", "--market-shrinkage", "0.5")
    assert proposed["proposed_count"] == 1
    open_list = run_cli("paper-proposals", "--ledger", str(ledger_path), "--open")
    assert len(open_list) == 1 and open_list[0]["event_id"] == "g1"

    parquet_path = tmp_path / "schedules.parquet"
    pl.DataFrame({"game_id": ["g1"], "home_score": [21], "away_score": [14]}).write_parquet(parquet_path)
    settled = run_cli("paper-settle-schedule", "--ledger", str(ledger_path), "--snapshot", str(parquet_path))
    assert settled["settled_count"] == 0 and settled["skipped_too_early"] == 1
