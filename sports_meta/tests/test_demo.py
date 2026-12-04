import json
from sports_meta.demo import run_demo


def test_full_synthetic_pipeline(tmp_path):
    report = run_demo(tmp_path)
    assert report["oof_rows"] == 360
    assert report["meta_evaluation_rows"] == 60
    assert report["cqr"]["rows"] == 60
    assert report["lineup"]["optimal"]
    assert len(report["lineup"]["assignments"]) == 2
    assert report["quarter_kelly"]["worst_scenario_wealth"] > 0
    assert json.loads((tmp_path / "report.json").read_text())["data_kind"].startswith("synthetic")
