"""Opt-in fixture workload; rows are generated incrementally, never prebuilt."""
import argparse
import json
from pathlib import Path
import duckdb
import polars
import pyarrow
from datetime import datetime, timezone
import tempfile
from sports_meta.lakehouse import Lakehouse


def rows(count):
    instant = datetime(2025, 1, 1, tzinfo=timezone.utc)
    for i in range(count):
        yield dict(entity_id=f"e{i}:p{i % 1000}:points:form", revision_id="1", source="synthetic", event_time=instant,
                   observed_at=instant, event_id=f"e{i}", player_id=f"p{i % 1000}",
                   target_id="points", feature_name="form", decision_at=instant, value=float(i % 100))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("count", type=int)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="sports-meta-stress-") as path:
        with Lakehouse(path, batch_size=1000) as lake:
            assert lake.ingest("features", rows(args.count)) == args.count
            seen = sum(batch.num_rows for batch in lake.iter_as_of("features", "2025-01-02T00:00:00Z"))
            assert seen == args.count, (seen, args.count)
            files = [p for p in Path(path).rglob("*") if p.is_file()]
            data_bytes = sum(p.stat().st_size for p in files if p.suffix == ".parquet")
            total_bytes = sum(p.stat().st_size for p in files)
            spill_bytes = sum(p.stat().st_size for p in (Path(path) / "spill").rglob("*") if p.is_file())
            print(json.dumps({"rows": args.count, "verified": seen, "parquet_bytes": data_bytes,
                              "total_bytes": total_bytes, "spill_bytes_at_end": spill_bytes,
                              "duckdb": duckdb.__version__, "polars": polars.__version__,
                              "pyarrow": pyarrow.__version__}), flush=True)


if __name__ == "__main__":
    main()
