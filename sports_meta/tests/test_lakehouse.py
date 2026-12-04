from datetime import datetime, timezone

import pytest

from sports_meta.lakehouse import Lakehouse


def dt(day):
    return datetime(2025, 1, day, tzinfo=timezone.utc)


def row(entity, revision, observed, **values):
    return dict(entity_id=entity, revision_id=revision, source="fixture", event_time=dt(1),
                observed_at=observed, **values)


def feature(entity="e:p:points:form", revision="1", observed=None, value=10.0, **kw):
    return row(entity, revision, observed or dt(2), event_id="e", player_id="p", target_id="points",
               feature_name="form", value=value, decision_at=dt(3), **kw)


def label(entity="e:p:points", revision="1", observed=None, value=20.0, **kw):
    return row(entity, revision, observed or dt(2), event_id="e", player_id="p", target_id="points",
               value=value, **kw)


def test_point_in_time_and_training_cutoff(tmp_path):
    with Lakehouse(tmp_path) as lake:
        # Event dates precede the decision, but publication/observation govern knowledge.
        lake.ingest("features", [feature(), feature(revision="2", observed=dt(5), value=99.0)])
        lake.ingest("labels", [label(observed=dt(4), published_at=dt(4))])
        assert lake.as_of("features", dt(3)).to_pylist()[0]["value"] == 10.0
        assert lake.as_of("features", dt(6)).to_pylist()[0]["value"] == 99.0
        assert lake.training_rows(dt(3), dt(3)).num_rows == 0
        result = lake.training_rows(dt(6), dt(4)).to_pylist()
        assert [(r["feature_value"], r["label_value"], r["feature_revision_id"]) for r in result] == [(10.0, 20.0, "1")]


def test_postponement_and_missing_publication(tmp_path):
    event = dict(event_id="e", season=2025, week=1, home_team="H", away_team="A")
    original = row("e", "1", dt(2), **event)
    postponed = row("e", "2", dt(4), **event)
    postponed["event_time"] = dt(8)
    with Lakehouse(tmp_path) as lake:
        lake.ingest("events", [original, postponed])
        before = lake.as_of("events", dt(3)).to_pylist()[0]
        after = lake.as_of("events", dt(4)).to_pylist()[0]
        assert before["event_time"] == dt(1)
        assert after["event_time"] == dt(8)
        assert before["published_at"] is None
        assert before["available_at"] == dt(2)
        assert lake.as_of("events", dt(1)).num_rows == 0


def test_immutable_revisions_validation_and_limits(tmp_path):
    with Lakehouse(tmp_path, batch_size=2) as lake:
        f = feature()
        assert lake.ingest("features", [f, f]) == 1
        assert lake.ingest("features", [f]) == 0
        with pytest.raises(ValueError, match="immutable"):
            lake.ingest("features", [feature(value=11.0)])
        with pytest.raises(ValueError):
            lake.ingest("features", [feature(entity="bad", observed=datetime(2025, 1, 2))])
        with pytest.raises(ValueError):
            lake.ingest("features", [feature(entity="bad", available_at=dt(1))])
        with pytest.raises(ValueError):
            lake.ingest("features", [dict(f, unexpected=1)])
        with pytest.raises(ValueError):
            lake.training_rows(dt(3), dt(4))
        with pytest.raises(ValueError):
            lake.as_of("features", dt(3), limit=100001)
        assert lake.as_of("features", dt(3)).to_pylist()[0]["value"] == 10.0


def test_registry_units_and_required_values(tmp_path):
    registry = row("points", "1", dt(2), target_id="points", definition="points scored", unit="points", horizon="game")
    with Lakehouse(tmp_path) as lake:
        lake.ingest("target_registry", [registry])
        stored = lake.as_of("target_registry", dt(2)).to_pylist()[0]
        assert (stored["unit"], stored["horizon"]) == ("points", "game")
        with pytest.raises(ValueError):
            lake.ingest("target_registry", [dict(registry, entity_id="bad", unit=None)])


def test_historical_feature_revision_selected_before_decision(tmp_path):
    with Lakehouse(tmp_path) as lake:
        lake.ingest("features", [feature(), feature(revision="2", observed=dt(5), value=99.0)])
        lake.ingest("labels", [label(observed=dt(4))])
        result = lake.training_rows(dt(6), dt(6)).to_pylist()
        assert [(r["feature_value"], r["feature_revision_id"]) for r in result] == [(10.0, "1")]
        with pytest.raises(ValueError, match="canonical"):
            lake.ingest("labels", [label(entity="duplicate", revision="2")])


def test_reject_invalid_types_and_feature_decision_changes(tmp_path):
    event = row("e", "1", dt(2), event_id="e", season=2025, week=1, home_team="H", away_team="A")
    with Lakehouse(tmp_path) as lake:
        lake.ingest("features", [feature()])
        revised = feature(revision="2", observed=dt(5))
        revised["decision_at"] = dt(4)
        with pytest.raises(ValueError):
            lake.ingest("features", [revised])
        with pytest.raises(ValueError):
            lake.ingest("features", [feature(value=float("nan"))])
        with pytest.raises(ValueError):
            lake.ingest("events", [dict(event, season=2025.5)])
        with pytest.raises(ValueError):
            lake.ingest("events", [dict(event, season=True)])
        with pytest.raises(ValueError):
            lake.ingest("labels", [dict(label(), event_id="e:other")])


def test_nullable_values_and_prediction_contract(tmp_path):
    prediction = row("prediction", "1", dt(2), event_id="e", player_id="p", target_id="points",
                     model_id="model", training_cutoff=dt(2), decision_time=dt(3),
                     quantile_level=0.5, fold_id="fold-1", stage="raw", value=None)
    with Lakehouse(tmp_path) as lake:
        lake.ingest("predictions", [prediction])
        assert lake.as_of("predictions", dt(3)).to_pylist()[0]["value"] is None
        for change in ({"quantile_level": 0.0}, {"quantile_level": 1.0},
                       {"quantile_level": float("inf")}, {"stage": "invalid"}):
            with pytest.raises(ValueError):
                lake.ingest("predictions", [dict(prediction, **change)])


def test_uncommitted_parquet_is_not_visible(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from sports_meta.schema import SCHEMAS
    with Lakehouse(tmp_path) as lake:
        normal = lake._normalize("features", feature())
        pq.write_table(pa.Table.from_pylist([normal], schema=SCHEMAS["features"]),
                       tmp_path / "features" / "orphan.parquet")
        assert lake.as_of("features", dt(3)).num_rows == 0
    (tmp_path / "features" / "orphan.parquet").write_bytes(b"partial")
    with Lakehouse(tmp_path) as reopened:
        assert reopened.as_of("features", dt(3)).num_rows == 0


def test_duplicate_and_conflicting_revisions_across_batches(tmp_path):
    with Lakehouse(tmp_path, batch_size=2) as lake:
        original = feature()
        assert lake.ingest("features", [original, original, original]) == 1
        with pytest.raises(ValueError, match="immutable"):
            lake.ingest("features", [feature(value=11.0)])
        assert lake.as_of("features", dt(3)).to_pylist()[0]["value"] == 10.0
    with Lakehouse(tmp_path / "fresh", batch_size=10) as lake:
        with pytest.raises(ValueError, match="immutable"):
            lake.ingest("features", [feature(), feature(value=11.0)])
        assert lake.as_of("features", dt(3)).num_rows == 0


def test_compaction_preserves_history_and_reopen(tmp_path):
    with Lakehouse(tmp_path, batch_size=1) as lake:
        lake.ingest("features", [feature(), feature(revision="2", observed=dt(5), value=99.0)])
        lake.ingest("labels", [label(observed=dt(4))])
        old = lake.as_of("features", dt(3)).to_pylist()
        new = lake.as_of("features", dt(6)).to_pylist()
        train = lake.training_rows(dt(6), dt(6)).to_pylist()
        lake.compact("features")
        assert lake.as_of("features", dt(3)).to_pylist() == old
        assert lake.as_of("features", dt(6)).to_pylist() == new
        assert lake.training_rows(dt(6), dt(6)).to_pylist() == train
        assert lake.ingest("features", [feature(), feature(revision="2", observed=dt(5), value=99.0)]) == 0
    (tmp_path / "features" / "orphan.parquet").write_bytes(b"partial")
    with Lakehouse(tmp_path) as reopened:
        assert reopened.as_of("features", dt(3)).to_pylist() == old
        assert reopened.as_of("features", dt(6)).to_pylist() == new
        with pytest.raises(ValueError, match="immutable"):
            reopened.ingest("features", [feature(value=50.0)])


def test_live_provenance_required_and_preserved_on_reimport(tmp_path):
    incoming = dict(feature(), schema_version="1", source_version="2025.1",
                    ingestion_run_id="run-a", source_snapshot_sha256="a" * 64, observed_at=dt(2), available_at=dt(2),
                    ingested_at=dt(2), published_at=None)
    with Lakehouse(tmp_path) as lake:
        with pytest.raises(ValueError):
            lake.ingest_live("features", [feature()])
        with pytest.raises(ValueError):
            lake.ingest_live("features", [dict(incoming, source_version="unknown")])
        with pytest.raises(ValueError):
            lake.ingest_live("features", [dict(incoming, ingested_at=dt(1))])
        assert lake.ingest_live("features", [incoming]) == 1
        later = dict(incoming, ingestion_run_id="run-b", observed_at=dt(4),
                     available_at=dt(4), ingested_at=dt(4))
        assert lake.ingest_live("features", [later]) == 0
        saved = lake.as_of("features", dt(3)).to_pylist()[0]
        assert (saved["ingestion_run_id"], saved["observed_at"], saved["available_at"]) == ("run-a", dt(2), dt(2))
