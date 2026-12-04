"""Versioned Phase 1 schema contract. Every timestamp is timezone-aware UTC."""
import pyarrow as pa

UTC = pa.timestamp("us", tz="UTC")
COMMON = [pa.field("source_snapshot_sha256", pa.string(), nullable=False)] + [pa.field("event_time_precision", pa.string(), nullable=False)] + [pa.field(n, pa.string(), nullable=False) for n in ("schema_version", "source_version", "ingestion_run_id")] + [pa.field("ingested_at", UTC, nullable=False)] + [pa.field(n, pa.string(), nullable=False) for n in
          ("entity_id", "revision_id", "source")] + [
    pa.field(n, UTC, nullable=False) for n in ("event_time", "observed_at", "available_at")
] + [pa.field("published_at", UTC)]
TABLE_FIELDS = {
    "events": [("event_id", pa.string()), ("season", pa.int32()), ("week", pa.int32()),
               ("home_team", pa.string()), ("away_team", pa.string())],
    "player_event_stats": [("event_id", pa.string()), ("player_id", pa.string()),
                           ("stat_name", pa.string()), ("unit", pa.string()), ("value", pa.float64())],
    "features": [("decision_at", UTC), ("event_id", pa.string()), ("player_id", pa.string()),
                 ("target_id", pa.string()), ("feature_name", pa.string()), ("value", pa.float64())],
    "labels": [("event_id", pa.string()), ("player_id", pa.string()),
               ("target_id", pa.string()), ("value", pa.float64())],
    "target_registry": [("target_id", pa.string()), ("definition", pa.string()),
                        ("unit", pa.string()), ("horizon", pa.string())],
    "predictions": [("quantile_level", pa.float64()), ("fold_id", pa.string()), ("stage", pa.string()), ("event_id", pa.string()), ("player_id", pa.string()),
                    ("target_id", pa.string()), ("model_id", pa.string()),
                    ("training_cutoff", UTC), ("decision_time", UTC), ("value", pa.float64())],
}
SCHEMAS = {name: pa.schema(COMMON + [pa.field(n, t, nullable=(n == "value")) for n, t in fields])
           for name, fields in TABLE_FIELDS.items()}
