"""Bounded odds-free chronological base learners with explicit temporal proof.

No random CV or automatic feature discovery. A sample includes an availability
stamp for every selected feature. Each fit uses only prior event groups whose
labels were available strictly before the earliest validation decision.
"""
from datetime import timedelta
import hashlib
import json
import re
import numpy as np
import polars as pl
import pyarrow as pa
from .lakehouse import utc

FORBIDDEN_FEATURE = re.compile(r"(^|_)(odds?|market|spread|line|vig|book|price|implied|probability|label|target|outcome)(_|$)", re.I)


def _bounded_frame(data, max_rows):
    if isinstance(data, pa.Table):
        count = data.num_rows
    elif isinstance(data, pl.DataFrame):
        count = data.height
    else:
        raise ValueError("data must be a bounded Arrow Table or Polars DataFrame")
    if not 1 <= count <= max_rows:
        raise ValueError("dataset exceeds the bounded training row limit or is empty")
    return pl.from_arrow(data) if isinstance(data, pa.Table) else data


def walk_forward_oof(data, feature_columns, *, allowed_features, min_train_events=5,
                     validation_events=2, max_rows=100_000, max_features=64, max_folds=20):
    if not 1 <= max_rows <= 100_000 or not 1 <= max_features <= 64:
        raise ValueError("hard bounds: at most 100000 rows and 64 features")
    if not 1 <= max_folds <= 20:
        raise ValueError("at most twenty chronological fits per model")
    if type(min_train_events) is not int or min_train_events < 2 or type(validation_events) is not int or validation_events < 1:
        raise ValueError("invalid chronological fold sizes")
    features = list(feature_columns)
    if not features or len(features) > max_features or len(set(features)) != len(features):
        raise ValueError("choose unique bounded feature columns")
    if any(not isinstance(name, str) or name not in allowed_features or FORBIDDEN_FEATURE.search(name) for name in features):
        raise ValueError("features must be explicitly allowlisted and odds-free")
    frame = _bounded_frame(data, max_rows)
    metadata = ["sample_id", "event_id", "event_time", "decision_at", "label", "label_available_at"]
    required = metadata + features + [name + "_available_at" for name in features]
    if any(name not in frame.columns for name in required):
        raise ValueError(f"required columns: {required}")
    frame = frame.select(required)
    if frame["sample_id"].n_unique() != frame.height:
        raise ValueError("sample_id must be unique; select revisions before training")
    if any(frame[name].null_count() for name in metadata):
        raise ValueError("training metadata and labels cannot be null")
    for name in ("sample_id", "event_id"):
        if frame[name].dtype != pl.String or frame.filter(pl.col(name).str.strip_chars() == "").height:
            raise ValueError("sample and event identifiers must be nonempty strings")
    temporal = ["event_time", "decision_at", "label_available_at"] + [name + "_available_at" for name in features]
    # Temporal metadata is small relative to the bounded dense feature matrix.
    # Normalize every stamp through explicit timezone validation.
    for name in temporal:
        if frame[name].null_count():
            raise ValueError("every selected feature needs known availability")
        frame = frame.with_columns(pl.Series(name, [utc(value) for value in frame[name].to_list()], dtype=pl.Datetime("us", "UTC")))
    if frame.filter(pl.col("decision_at") > pl.col("event_time")).height:
        raise ValueError("decision must not follow its event time")
    if frame.filter(pl.col("label_available_at") < pl.col("event_time")).height:
        raise ValueError("outcomes cannot be available before the event")
    if frame.group_by("event_id").agg(pl.col("event_time").n_unique().alias("n")).filter(pl.col("n") != 1).height:
        raise ValueError("one event_id must identify one event time")
    for feature in features:
        if frame.filter(pl.col(feature + "_available_at") > pl.col("decision_at")).height:
            raise ValueError("feature unavailable at historical sample decision")
        if not frame[feature].dtype.is_numeric():
            raise ValueError("selected feature must be numeric")
    if not frame["label"].dtype.is_numeric():
        raise ValueError("label must be numeric")
    frame = frame.sort("event_time", "event_id", "sample_id")
    x = frame.select(pl.col(features).cast(pl.Float32)).to_numpy(order="c")
    y = frame["label"].cast(pl.Float32).to_numpy()
    if np.isinf(x).any() or not np.isfinite(y).all():
        raise ValueError("features cannot be infinite and labels must be finite")
    events = frame.select("event_id", "event_time").unique().sort("event_time", "event_id")
    event_ids = events["event_id"].to_list()
    # Identical event timestamps stay in a single validation group.
    time_groups = events.group_by("event_time", maintain_order=True).agg(pl.col("event_id"))["event_id"].to_list()
    if len(time_groups) <= min_train_events:
        raise ValueError("not enough chronological event groups for out-of-fold prediction")
    if (len(time_groups) - min_train_events + validation_events - 1) // validation_events > max_folds:
        raise ValueError("fold count exceeds limit; increase validation_events")
    sink = pa.BufferOutputStream()
    table = frame.to_arrow()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table, max_chunksize=1000)
    dataset_sha256 = hashlib.sha256(sink.getvalue()).hexdigest()
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import Ridge
    from sklearn.preprocessing import StandardScaler
    from sklearn.pipeline import make_pipeline
    from lightgbm import LGBMRegressor
    outputs, folds = [], []
    row_meta = frame.select(metadata).to_dicts()
    for start in range(min_train_events, len(time_groups), validation_events):
        test_events = set(event for group in time_groups[start:start + validation_events] for event in group)
        historical_events = set(event for group in time_groups[:start] for event in group)
        test_index = [index for index, row in enumerate(row_meta) if row["event_id"] in test_events]
        cutoff = min(row_meta[index]["decision_at"] for index in test_index) - timedelta(microseconds=1)
        first_test_event = min(row_meta[j]["event_time"] for j in test_index)
        train_index = [index for index, row in enumerate(row_meta)
                       if row["event_id"] in historical_events and row["label_available_at"] <= cutoff
                       and row["decision_at"] <= cutoff and row["event_time"] < first_test_event]
        if len(train_index) < 2:
            raise ValueError("fold has insufficient labels available at its training cutoff")
        train_event_ids = sorted({row_meta[index]["event_id"] for index in train_index})
        fold_id = f"chronological-{len(folds):04d}"
        # Explicit copies are bounded by max_rows * max_features * four bytes.
        train_x, test_x = x[train_index], x[test_index]
        train_y = y[train_index]
        models = {
            "ridge-v1": make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True), StandardScaler(), Ridge(alpha=10.0)),
            "lightgbm-v1": make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True),
                LGBMRegressor(n_estimators=100, num_leaves=15, max_depth=5, min_child_samples=20,
                    learning_rate=0.05, max_bin=63, n_jobs=2, random_state=17,
                    deterministic=True, force_col_wise=True, verbosity=-1)),
        }
        fold = {"fold_id": fold_id, "training_cutoff": cutoff.isoformat(),
                "train_event_ids": train_event_ids, "validation_event_ids": sorted(test_events),
                "train_rows": len(train_index), "validation_rows": len(test_index),
                "features": features, "matrix_dtype": "float32", "dataset_sha256": dataset_sha256}
        fold["artifact_sha256"] = hashlib.sha256(json.dumps(fold, sort_keys=True).encode()).hexdigest()
        folds.append(fold)
        for model_id, model in models.items():
            from threadpoolctl import threadpool_limits
            with threadpool_limits(limits=2):
                model.fit(train_x, train_y)
                prediction = model.predict(test_x)
            if not np.isfinite(prediction).all():
                raise ValueError("model produced nonfinite predictions")
            for index, value in zip(test_index, prediction):
                row = row_meta[index]
                outputs.append(dict(sample_id=row["sample_id"], event_id=row["event_id"],
                    decision_at=row["decision_at"], label=float(row["label"]),
                    label_available_at=row["label_available_at"], train_cutoff=cutoff,
                    fold_id=fold_id, model_id=model_id, prediction=float(value),
                    train_events=len(train_event_ids), train_rows=len(train_index),
                    artifact_sha256=fold["artifact_sha256"]))
    return {"oof": pa.Table.from_pylist(outputs), "folds": folds, "feature_columns": features}
