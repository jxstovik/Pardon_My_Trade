"""Compatibility entrypoint using the resource-limited acquisition subprocess.

nflreadpy still materializes one full season upstream, inside the worker's hard
address-space/CPU/file limits. This API exposes normalized Arrow batches only.
"""
import pyarrow as pa
import pyarrow.ipc as ipc
from .providers import acquire


def player_stats_batches(season, *, allow_network=False, batch_size=1000):
    if not 1 <= batch_size <= 100_000:
        raise ValueError("invalid batch_size")
    with acquire("nfl", {"season": season}, allow_network=allow_network) as (path, provenance):
        with pa.memory_map(str(path), "r") as handle:
            reader = ipc.open_file(handle)
            for index in range(reader.num_record_batches):
                batch = reader.get_batch(index)
                for offset in range(0, batch.num_rows, batch_size):
                    yield dict(provenance, source="nflreadpy.load_player_stats", season=season,
                               batch=batch.slice(offset, batch_size))
