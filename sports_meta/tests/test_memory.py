"""Small smoke check; larger opt-in runs use the same sampled process-tree monitor."""
import sys

from sports_meta.tests.rss_monitor import run


def test_small_ingestion_sampled_process_tree_rss():
    result = run([sys.executable, "-m", "sports_meta.tests.stress_worker", "1000"], timeout=120)
    assert result["exit_code"] == 0
    assert result["samples"] > 0
    assert result["stopped"] is None
    assert result["peak_rss_bytes"] <= 4 * 1024**3
