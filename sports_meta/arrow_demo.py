"""Demonstrate Arrow/Polars primitive-buffer sharing without Pandas."""
import pyarrow as pa
import polars as pl


def arrow_buffer_demo():
    original = pa.array([1.0, 2.0, 3.0], type=pa.float64())
    frame = pl.from_arrow(pa.table({"value": original}), rechunk=False)
    returned = frame.to_arrow().column("value").chunk(0)
    return {"input_address": original.buffers()[1].address,
            "output_address": returned.buffers()[1].address,
            "shared": original.buffers()[1].address == returned.buffers()[1].address,
            "values": returned.to_pylist()}
