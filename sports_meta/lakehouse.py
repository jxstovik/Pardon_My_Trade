"""Bounded immutable Parquet revisions with DuckDB point-in-time queries.

Availability defaults to first observation, even for historic events. Supplied
availability must be at or after observation: publication is provenance, never
permission to pretend a newly downloaded revision was known in the past.
"""
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from uuid import uuid4
import hashlib
import json
import math
import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from .schema import SCHEMAS


def utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must include an explicit UTC offset")
    return value.astimezone(timezone.utc)


def epoch_us(value):
    delta = value - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


class Lakehouse:
    def __init__(self, root, *, memory_limit="2GiB", threads=2, spill_directory=None, batch_size=1000):
        if not 1 <= batch_size <= 100_000:
            raise ValueError("batch_size must be between 1 and 100000")
        if memory_limit != "2GiB" or threads != 2:
            raise ValueError("Phase 1 fixes DuckDB at 2GiB and two threads")
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.batch_size = batch_size
        spill = Path(spill_directory) if spill_directory else self.root / "spill"
        spill.mkdir(parents=True, exist_ok=True)
        self.connection = duckdb.connect(str(self.root / "catalog.duckdb"), config={
            "memory_limit": memory_limit, "threads": threads, "temp_directory": str(spill),
            "preserve_insertion_order": False})
        self.connection.execute("CREATE TABLE IF NOT EXISTS identities (entity_id VARCHAR PRIMARY KEY, decision_us BIGINT)")
        self.connection.execute("CREATE TABLE IF NOT EXISTS manifests (path VARCHAR PRIMARY KEY)")
        self.connection.execute("CREATE TABLE IF NOT EXISTS revisions (table_name VARCHAR, entity_id VARCHAR, revision_id VARCHAR, fingerprint VARCHAR, PRIMARY KEY(table_name, entity_id, revision_id))")
        for name, schema in SCHEMAS.items():
            directory = self.root / name
            directory.mkdir(exist_ok=True)
            if not (directory / "schema.parquet").exists():
                pq.write_table(pa.Table.from_batches([], schema=schema), directory / "schema.parquet")
            self._refresh_view(name)

    def _refresh_view(self, name):
        prefix = str(self.root / name) + "/"
        committed = self.connection.execute("SELECT path FROM manifests WHERE starts_with(path, ?) ORDER BY path LIMIT 10001", [prefix]).fetchall()
        if len(committed) > 10_000:
            raise ValueError("partition limit exceeded; compaction required")
        paths = [str(self.root / name / "schema.parquet")] + [row[0] for row in committed]
        literals = ",".join("'" + path.replace("'", "''") + "'" for path in paths)
        self.connection.execute(f"CREATE OR REPLACE VIEW {name} AS SELECT * FROM read_parquet([{literals}])")

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _normalize(self, name, row):
        schema = SCHEMAS[name]
        row = dict(row)
        row.setdefault("published_at", None)
        row.setdefault("source_snapshot_sha256", "synthetic")
        row.setdefault("event_time_precision", "instant")
        row.setdefault("schema_version", "1")
        row.setdefault("source_version", "unknown")
        row.setdefault("ingestion_run_id", "unspecified")
        row.setdefault("ingested_at", row.get("observed_at"))
        row.setdefault("available_at", row.get("observed_at"))
        if set(row) != set(schema.names):
            raise ValueError(f"{name}: expected fields {schema.names}")
        for field in schema:
            if row[field.name] is None and not field.nullable:
                raise ValueError(f"{field.name} is required")
            if pa.types.is_timestamp(field.type) and row[field.name] is not None:
                row[field.name] = utc(row[field.name])
        if row["event_time_precision"] not in ("instant", "date"):
            raise ValueError("event_time_precision must be instant or date")
        if row["available_at"] < row["observed_at"]:
            raise ValueError("available_at cannot predate first observation")
        if row["published_at"] and row["available_at"] < row["published_at"]:
            raise ValueError("available_at cannot predate publication")
        for field in schema:
            value = row[field.name]
            if value is None:
                continue
            if pa.types.is_string(field.type) and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"{field.name} requires a nonempty string")
            if pa.types.is_integer(field.type) and (type(value) is not int):
                raise ValueError(f"{field.name} requires an integer")
            if pa.types.is_floating(field.type) and (type(value) not in (int, float) or not math.isfinite(value)):
                raise ValueError(f"{field.name} requires a finite number")
        if name in ("features", "labels"):
            components = [row["event_id"], row["player_id"], row["target_id"]] + ([row["feature_name"]] if name == "features" else [])
            if any(":" in part for part in components):
                raise ValueError("identity components cannot contain colons")
            expected = ":".join([row["event_id"], row["player_id"], row["target_id"]] + ([row["feature_name"]] if name == "features" else []))
            if row["entity_id"] != expected:
                raise ValueError("entity_id must equal canonical event:player:target[:feature] key")
        if name == "predictions" and row["stage"] not in ("raw", "conformalized"):
            raise ValueError("prediction stage must be raw or conformalized")
        if name == "predictions" and not 0 < row["quantile_level"] < 1:
            raise ValueError("quantile_level must be strictly between zero and one")
        if name == "predictions" and row["training_cutoff"] > row["decision_time"]:
            raise ValueError("training cutoff must not follow decision time")
        return row

    def ingest_live(self, name, rows):
        """Ingest normalized provider records with explicit, non-scaffold provenance."""
        def checked():
            for row in rows:
                for field in ("schema_version", "source_version", "ingestion_run_id", "ingested_at", "observed_at", "available_at", "published_at", "source_snapshot_sha256"):
                    if field not in row:
                        raise ValueError(f"live records require explicit {field}")
                if row["source_version"] in ("unknown", "unspecified") or row["ingestion_run_id"] == "unspecified":
                    raise ValueError("live provenance cannot use fixture placeholders")
                digest = row["source_snapshot_sha256"]
                if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                    raise ValueError("live snapshot requires a SHA256 digest")
                if utc(row["ingested_at"]) < utc(row["observed_at"]):
                    raise ValueError("ingestion cannot precede observation")
                yield row
        return self.ingest(name, checked())

    def ingest(self, name, rows):
        if name not in SCHEMAS:
            raise ValueError("unknown table")
        rows = iter(rows)
        total = 0
        while batch := list(islice(rows, self.batch_size)):
            unique = {}
            decisions = {}
            for raw in batch:
                row = self._normalize(name, raw)
                if name == "features":
                    decision = epoch_us(row["decision_at"])
                    if decisions.setdefault(row["entity_id"], decision) != decision:
                        raise ValueError("decision_at is immutable for a feature sample")
                # First-observation provenance remains immutable on repeated content.
                content = {key: value for key, value in row.items() if key not in
                           ("observed_at", "available_at", "ingested_at", "ingestion_run_id", "source_version", "source_snapshot_sha256")}
                fingerprint = hashlib.sha256(json.dumps(content, default=str, sort_keys=True).encode()).hexdigest()
                key = (row["entity_id"], row["revision_id"])
                if key in unique:
                    if unique[key][1] != fingerprint:
                        raise ValueError("immutable revision conflict")
                    continue
                unique[key] = (row, fingerprint)
            incoming = pa.Table.from_pylist([dict(row, _fingerprint=fingerprint) for row, fingerprint in unique.values()],
                schema=SCHEMAS[name].append(pa.field("_fingerprint", pa.string())))
            self.connection.register("incoming_batch", incoming)
            try:
                conflict = self.connection.execute("""SELECT 1 FROM incoming_batch i JOIN revisions r
                    USING(entity_id, revision_id) WHERE r.table_name=? AND i._fingerprint<>r.fingerprint LIMIT 1""", [name]).fetchone()
                if conflict:
                    raise ValueError("immutable revision conflict")
                if decisions:
                    self.connection.register("incoming_decisions", pa.table({"entity_id": list(decisions), "decision_us": list(decisions.values())}))
                    if self.connection.execute("SELECT 1 FROM incoming_decisions i JOIN identities d USING(entity_id) WHERE i.decision_us<>d.decision_us LIMIT 1").fetchone():
                        raise ValueError("decision_at is immutable for a feature sample")
                accepted = self.connection.execute("""SELECT i.* FROM incoming_batch i ANTI JOIN
                    (SELECT entity_id, revision_id FROM revisions WHERE table_name=?) r USING(entity_id,revision_id)""", [name]).to_arrow_table()
                if accepted.num_rows == 0:
                    continue
                count = self.connection.execute("SELECT count(*) FROM manifests WHERE starts_with(path, ?)", [str(self.root / name) + "/"]).fetchone()[0]
                if count >= 10_000:
                    raise ValueError("partition limit reached; compaction required")
                path = self.root / name / f"part-{uuid4().hex}.parquet"
                self.connection.register("accepted_batch", accepted)
                self.connection.execute("BEGIN TRANSACTION")
                try:
                    pq.write_table(accepted.drop(["_fingerprint"]).cast(SCHEMAS[name]), path,
                                   compression="zstd", row_group_size=self.batch_size)
                    self.connection.execute("INSERT INTO revisions SELECT ?, entity_id, revision_id, _fingerprint FROM accepted_batch", [name])
                    if decisions:
                        self.connection.execute("INSERT INTO identities SELECT * FROM incoming_decisions ON CONFLICT DO NOTHING")
                    self.connection.execute("INSERT INTO manifests VALUES (?)", [str(path)])
                    self.connection.execute("COMMIT")
                except BaseException:
                    self.connection.execute("ROLLBACK")
                    path.unlink(missing_ok=True)
                    raise
                self._refresh_view(name)
                total += accepted.num_rows
            finally:
                for relation in ("incoming_batch", "incoming_decisions", "accepted_batch"):
                    self.connection.unregister(relation)
        return total

    def compact(self, name):
        """Atomically replace active files, preserving every immutable revision.

        Retired files are deliberately retained for other readers and audit/recovery;
        they are never selected by new manifests. Offline garbage collection is separate.
        """
        if name not in SCHEMAS:
            raise ValueError("unknown table")
        prefix = str(self.root / name) + "/"
        old_count = self.connection.execute("SELECT count(*) FROM manifests WHERE starts_with(path, ?)", [prefix]).fetchone()[0]
        rows = self.connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
        if old_count <= 1:
            return {"rows": rows, "old_partitions": old_count, "new_partitions": old_count}
        path = self.root / name / f"compact-{uuid4().hex}.parquet"
        escaped = str(path).replace("'", "''")
        self.connection.execute("BEGIN TRANSACTION")
        try:
            self.connection.execute(f"COPY (SELECT * FROM {name}) TO '{escaped}' (FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE {max(2048, self.batch_size)})")
            self.connection.execute("DELETE FROM manifests WHERE starts_with(path, ?)", [prefix])
            self.connection.execute("INSERT INTO manifests VALUES (?)", [str(path)])
            self._refresh_view(name)
            self.connection.execute("COMMIT")
        except BaseException:
            self.connection.execute("ROLLBACK")
            path.unlink(missing_ok=True)
            raise
        return {"rows": rows, "old_partitions": old_count, "new_partitions": 1}

    @staticmethod
    def _as_of_sql(name, *, training=False):
        if name not in SCHEMAS:
            raise ValueError("unknown table")
        # Filter before ranking: later revisions can never replace past knowledge.
        sample_filter = " AND available_at <= decision_at AND observed_at <= decision_at" if name == "features" and training else ""
        return f"""SELECT * EXCLUDE (_rank) FROM (
          SELECT *, row_number() OVER (PARTITION BY entity_id
          ORDER BY available_at DESC, observed_at DESC, revision_id DESC) AS _rank
          FROM {name} WHERE available_at <= ? AND observed_at <= ? {sample_filter}
        ) WHERE _rank = 1"""

    def iter_as_of(self, name, decision_time):
        cutoff = utc(decision_time)
        reader = self.connection.execute(self._as_of_sql(name), [cutoff, cutoff]).to_arrow_reader(self.batch_size)
        for batch in reader:
            yield batch.cast(SCHEMAS[name])

    def as_of(self, name, decision_time, *, limit=1000):
        if not 1 <= limit <= 100_000:
            raise ValueError("limit must be between 1 and 100000")
        cutoff = utc(decision_time)
        result = self.connection.execute(self._as_of_sql(name) + " ORDER BY entity_id LIMIT ?", [cutoff, cutoff, limit]).to_arrow_table()
        return result.cast(SCHEMAS[name])

    def training_rows(self, decision_time, training_cutoff, *, limit=1000):
        decision, training = utc(decision_time), utc(training_cutoff)
        if training > decision:
            raise ValueError("training cutoff must not follow decision time")
        if not 1 <= limit <= 100_000:
            raise ValueError("limit must be between 1 and 100000")
        sql = f"""WITH f AS ({self._as_of_sql('features', training=True)}),
        l AS ({self._as_of_sql('labels')})
        SELECT f.entity_id, f.event_id, f.player_id, f.target_id, f.feature_name,
               f.value AS feature_value, l.value AS label_value,
               f.available_at AS feature_available_at, l.available_at AS label_available_at,
               f.revision_id AS feature_revision_id, l.revision_id AS label_revision_id
        FROM f JOIN l USING(event_id, player_id, target_id)
        WHERE f.available_at <= f.decision_at AND f.observed_at <= f.decision_at AND f.decision_at <= ?
        ORDER BY f.entity_id LIMIT ?"""
        # Features also stop at training cutoff: later knowledge cannot enter a fit.
        result = self.connection.execute(sql, [training, training, training, training, training, limit]).to_arrow_table()
        schema = pa.schema([pa.field(field.name, pa.timestamp("us", tz="UTC") if pa.types.is_timestamp(field.type) else field.type) for field in result.schema])
        return result.cast(schema)
