"""Independent adversarial tests of retrospective feature timing and paper safety."""
from datetime import datetime, timedelta, timezone
import polars as pl
import pytest
from sports_meta.nfl_evaluation import build_features


def game(game_id, day, home, away, hs, aws, *, season=2024, clock="13:00"):
    return dict(game_id=game_id, season=season, gameday=day, gametime=clock,
                home_team=home, away_team=away, home_score=hs, away_score=aws,
                home_moneyline=-110, away_moneyline=-110, location="Home")


def test_future_scores_cannot_change_earlier_features():
    games = [game("a", "2024-09-01", "A", "B", 7, 3),
             game("b", "2024-09-08", "A", "C", 10, 13),
             game("c", "2024-09-15", "C", "B", 3, 17)]
    first = build_features(pl.DataFrame(games)).sort("event_id")
    changed = [dict(g) for g in games]
    changed[2].update(home_score=100, away_score=0)
    second = build_features(pl.DataFrame(changed)).sort("event_id")
    columns = ["event_id", "elo_diff", "home_recent_for", "away_recent_for", "feature_available_at"]
    assert first.select(columns).to_dicts() == second.select(columns).to_dicts()
    assert all(r["availability_assumption"] == "RETROSPECTIVE_ASSUMPTIONS" for r in first.to_dicts())


def test_lag_and_tie_update_conservative_history():
    games = [game("a", "2024-09-01", "A", "B", 7, 7),
             game("b", "2024-09-03", "A", "C", 2, 1),
             game("c", "2024-09-08", "A", "C", 3, 4)]
    rows = {r["event_id"]: r for r in build_features(pl.DataFrame(games)).to_dicts()}
    assert rows["a"]["is_tie"] is True and rows["a"]["outcome"] is None
    assert rows["b"]["home_games_known"] == 0
    assert rows["c"]["home_games_known"] == 2
    assert rows["c"]["home_recent_for"] == pytest.approx(4.5)
    assert rows["c"]["feature_available_at"] <= rows["c"]["decision_at"]


def test_equal_kickoffs_do_not_influence_one_another():
    games = [game("a", "2024-09-01", "A", "B", 70, 0),
             game("b", "2024-09-01", "A", "C", 0, 1)]
    rows = build_features(pl.DataFrame(games)).to_dicts()
    assert all(r["home_games_known"] == 0 and r["elo_diff"] == 0 for r in rows)


def test_season_splits_and_future_score_perturbation(tmp_path):
    import pyarrow.parquet as pq
    from sports_meta.nfl_evaluation import run_evaluation
    rows = []
    for season in (2021, 2022, 2023, 2024):
        for i in range(24):
            day = datetime(season, 1, 1) + timedelta(days=i * 3)
            rows.append(game(f"{season}-{i:02d}", day.date().isoformat(), "A", "B",
                             21 if i % 2 == 0 else 7, 7 if i % 2 == 0 else 21, season=season))
    source = tmp_path / "source.parquet"
    pl.DataFrame(rows).write_parquet(source)
    first_report = run_evaluation(source, tmp_path / "first")
    first = pl.read_parquet(tmp_path / "first" / "predictions.parquet").sort("event_id")
    altered = [dict(row) for row in rows]
    altered[-1].update(home_score=100, away_score=0)
    changed = tmp_path / "changed.parquet"
    pl.DataFrame(altered).write_parquet(changed)
    run_evaluation(changed, tmp_path / "second")
    second = pl.read_parquet(tmp_path / "second" / "predictions.parquet").sort("event_id")
    assert first.select("event_id", "p_logistic", "p_lightgbm").to_dicts() == second.select("event_id", "p_logistic", "p_lightgbm").to_dicts()
    assert set(first.filter(pl.col("season") == 2023)["split"].to_list()) == {"validation"}
    assert set(first.filter(pl.col("season") == 2024)["split"].to_list()) == {"holdout-2024"}
    assert first_report["manifest"]["promotion"] == "not_authorized"
    assert first_report["manifest"]["availability"] == "RETROSPECTIVE_ASSUMPTIONS"
    from sports_meta.nfl_evaluation import forecast_upcoming, file_sha256
    import json
    future = datetime.now(timezone.utc) + timedelta(days=2)
    forward = tmp_path / "forward.parquet"
    upcoming = game("future", future.date().isoformat(), "A", "B", None, None, season=2026)
    pl.DataFrame([upcoming]).write_parquet(forward)
    observed = datetime.now(timezone.utc)
    (tmp_path / "snapshot.json").write_text(json.dumps({"observed_at": observed.isoformat(), "sha256": file_sha256(forward)}))
    output = forecast_upcoming(forward, tmp_path / "first", as_of=observed).to_pylist()
    assert len(output) == 1
    result = output[0]
    assert result["information_cutoff"] == observed
    assert result["prediction_available_at"] == result["decision_at"]
    assert result["quote_available_at"] <= result["decision_at"] < result["event_time"]


def test_paper_proposal_and_settlement_are_not_duplicated(tmp_path):
    from sports_meta.paper import PaperLedger
    now = [datetime(2025, 1, 1, tzinfo=timezone.utc)]
    ledger = PaperLedger(tmp_path / "paper.db", clock=lambda: now[0])
    payload = {"quotes": [{"quote_id": "q1", "event_id": "e1", "market": "home_win",
                           "home_win_decimal": 2, "away_decimal": 2, "event_start_at": "2025-01-02T00:00:00Z",
                           "source": "fixture", "source_published_at": None}],
               "predictions": [{"prediction_id": "p1", "event_id": "e1", "market": "home_win",
                                "p_home_win": .7, "model_artifact_id": "model1",
                                "trained_through_at": "2024-01-01T00:00:00Z", "calibrated_through_at": "2024-02-01T00:00:00Z"}]}
    ledger.ingest_snapshot(payload)
    proposal = ledger.proposal(event_id="e1")
    assert proposal is not None
    now[0] += timedelta(seconds=1)
    duplicate = ledger.proposal(event_id="e1")
    assert duplicate is None or duplicate["proposal_id"] == proposal["proposal_id"]
    now[0] = datetime(2025, 1, 3, tzinfo=timezone.utc)
    ledger.settle(proposal_id=proposal["proposal_id"], home_score=7, away_score=3, source="fixture")
    with pytest.raises((ValueError,)):
        ledger.settle(proposal_id=proposal["proposal_id"], home_score=3, away_score=7, source="fixture")


def test_paired_weekly_brier_bootstrap_known_answer():
    from sports_meta.validation import paired_brier_bootstrap
    rows = [{"event_time": datetime(2024, 1, 1, tzinfo=timezone.utc), "outcome": 1, "p_meta": .8, "p_market_power": .6},
            {"event_time": datetime(2024, 1, 8, tzinfo=timezone.utc), "outcome": 0, "p_meta": .2, "p_market_power": .4},
            {"event_time": datetime(2024, 1, 9, tzinfo=timezone.utc), "outcome": None, "p_meta": .1, "p_market_power": .9}]
    result = paired_brier_bootstrap(rows, resamples=50, seed=4)
    assert result["rows"] == 2 and result["weeks"] == 2
    assert result["brier_difference"] == pytest.approx(-.12)
    assert result["weekly_cluster_interval_95"] == pytest.approx([-.12, -.12])
    with pytest.raises(ValueError):
        paired_brier_bootstrap(rows[:1], resamples=50)
    for invalid in (0, 10001, True, 2.5):
        with pytest.raises(ValueError):
            paired_brier_bootstrap(rows, resamples=invalid)
