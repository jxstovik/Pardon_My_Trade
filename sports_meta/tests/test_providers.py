from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib

import pyarrow as pa
import pyarrow.ipc as ipc
import pytest

from sports_meta.lakehouse import Lakehouse
from sports_meta.providers import import_provider, validate_request


@pytest.mark.parametrize("sport,req", [
    ("nfl", {"season": 2024}),
    ("nba", {"player_id": 42, "start": "2024-01-01", "end": "2024-01-07"}),
    ("mlb", {"player_id": 42, "start": "2024-01-01", "end": "2024-01-01"}),
])
def test_injected_fixture_normalizes_with_observed_availability(tmp_path, sport, req):
    observed = datetime(2025, 1, 5, tzinfo=timezone.utc)
    event = datetime(2024, 1, 1, tzinfo=timezone.utc)
    batch = pa.record_batch({"event_id": ["g1", "g1"], "player_id": ["42", "42"],
                             "event_time": [event, event], "event_time_precision": ["date", "date"],
                             "stat_name": ["points", "assists"], "value": [12.0, None],
                             "unit": ["points", "assists"]})
    path = tmp_path / "fixture.arrow"
    with ipc.new_file(str(path), batch.schema) as writer:
        writer.write_batch(batch)
    provenance = dict(source_version="fixture-v1", observed_at=observed, ingestion_run_id="fixture-run",
                      snapshot_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    @contextmanager
    def fixture_acquire(received_sport, received_request, *, allow_network):
        assert (received_sport, received_request, allow_network) == (sport, req, False)
        yield path, provenance

    with Lakehouse(tmp_path / "lake") as lake:
        assert import_provider(lake, sport, req, acquire_fn=fixture_acquire) == 2
        assert import_provider(lake, sport, req, acquire_fn=fixture_acquire) == 0
        assert lake.as_of("player_event_stats", "2024-12-31T00:00:00Z").num_rows == 0
        rows = lake.as_of("player_event_stats", "2025-01-06T00:00:00Z").to_pylist()
        assert {r["stat_name"]: r["value"] for r in rows} == {"points": 12.0, "assists": None}
        assert all(r["available_at"] == observed and r["published_at"] is None for r in rows)
        assert all(r["source_version"] == "fixture-v1" and r["event_time_precision"] == "date" and r["source_snapshot_sha256"] == provenance["snapshot_sha256"] for r in rows)


def test_bounded_provider_request_validation():
    for sport, request in [("nfl", {"season": True}),
                           ("nba", {"player_id": 1, "start": "2024-01-01", "end": "2024-01-08"}),
                           ("mlb", {"player_id": 1, "start": "2024-01-01", "end": "2024-01-02"})]:
        with pytest.raises(ValueError):
            validate_request(sport, request)


def test_snapshot_digest_and_run_id_are_immutable(tmp_path):
    batch = pa.record_batch({"event_id": ["g"], "player_id": ["1"],
        "event_time": [datetime(2024, 1, 1, tzinfo=timezone.utc)], "event_time_precision": ["date"],
        "stat_name": ["points"], "value": [2.0], "unit": ["points"]})
    path = tmp_path / "fixture.arrow"
    with ipc.new_file(str(path), batch.schema) as writer:
        writer.write_batch(batch)
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    provenance = dict(source_version="fixture-v1", observed_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
                      ingestion_run_id="run-a", snapshot_sha256=checksum)
    @contextmanager
    def acquire_fixture(*args, **kwargs):
        yield path, provenance
    request = {"season": 2024}
    with Lakehouse(tmp_path / "lake") as lake:
        assert import_provider(lake, "nfl", request, acquire_fn=acquire_fixture) == 1
        metadata_path = tmp_path / "lake" / "source_snapshots" / "run-a.json"
        before = metadata_path.read_bytes()
        provenance["source_version"] = "changed"
        with pytest.raises(ValueError):
            import_provider(lake, "nfl", request, acquire_fn=acquire_fixture)
        assert metadata_path.read_bytes() == before
        provenance["source_version"] = "fixture-v1"
        (tmp_path / "lake" / "source_snapshots" / f"{checksum}.arrow").write_bytes(b"corrupt")
        with pytest.raises(ValueError):
            import_provider(lake, "nfl", request, acquire_fn=acquire_fixture)
