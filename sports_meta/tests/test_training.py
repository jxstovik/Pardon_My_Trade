from datetime import datetime, timedelta, timezone

import pyarrow as pa
import pytest

from sports_meta.training import walk_forward_oof


def dataset():
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    return [dict(sample_id=f"s{i}", event_id=f"e{i}", event_time=start + timedelta(days=i, hours=12),
                 decision_at=start + timedelta(days=i), label=float(i * 2),
                 label_available_at=start + timedelta(days=i, hours=15), form=float(i),
                 form_available_at=start + timedelta(days=i, hours=-1)) for i in range(9)]


def test_walk_forward_never_trains_on_validation_or_future_labels():
    rows = dataset()
    result = walk_forward_oof(pa.Table.from_pylist(rows), ["form"], allowed_features=["form"],
                              min_train_events=3, validation_events=2)
    assert len(result["folds"]) == 3
    for fold in result["folds"]:
        assert not set(fold["train_event_ids"]) & set(fold["validation_event_ids"])
        assert max(int(v[1:]) for v in fold["train_event_ids"]) < min(int(v[1:]) for v in fold["validation_event_ids"])
    predictions = [r for r in result["oof"].to_pylist() if r["fold_id"] == "chronological-0000"]
    assert len(predictions) == 4
    altered = dataset()
    altered[3]["label"] = 1e6
    other = walk_forward_oof(pa.Table.from_pylist(altered), ["form"], allowed_features=["form"],
                             min_train_events=3, validation_events=2)
    actual = {(r["sample_id"], r["model_id"]): r["prediction"] for r in predictions}
    expected = {(r["sample_id"], r["model_id"]): r["prediction"] for r in other["oof"].to_pylist() if r["fold_id"] == "chronological-0000"}
    assert actual == expected


def test_training_rejects_market_features_and_late_features():
    rows = dataset()
    rows[0]["form_available_at"] = rows[0]["decision_at"] + timedelta(seconds=1)
    with pytest.raises(ValueError, match="unavailable"):
        walk_forward_oof(pa.Table.from_pylist(rows), ["form"], allowed_features=["form"], min_train_events=3)
    rows = [dict(r, market_odds=2.0, market_odds_available_at=r["form_available_at"]) for r in dataset()]
    with pytest.raises(ValueError, match="odds-free"):
        walk_forward_oof(pa.Table.from_pylist(rows), ["market_odds"], allowed_features=["market_odds"], min_train_events=3)
