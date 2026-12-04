"""Retrospective prototype temporal contracts; no assertion of wagering quality."""
from datetime import datetime, timedelta, timezone
import json
import math
import polars as pl
import pytest
from sports_meta.nfl_evaluation import (FEATURES, american_to_decimal, build_features,
                                       _metrics, forecast_upcoming, run_evaluation)


def game(identity, day, home='A', away='B', home_score=20, away_score=10, season=2021):
    return dict(game_id=identity,season=season,gameday=day,gametime='13:00',home_team=home,
                away_team=away,home_score=home_score,away_score=away_score,
                home_moneyline=-110,away_moneyline=-110,location='Home')


def test_features_wait_for_52_hour_availability_and_exclude_current_score():
    games=[game('a','2021-01-01'),game('b','2021-01-03'),game('c','2021-01-05')]
    frame=build_features(pl.DataFrame(games))
    assert frame['home_games_known'].to_list()==[0,0,1]
    assert frame.row(2,named=True)['home_recent_for']==20
    assert all(row['feature_available_at'] is None or row['feature_available_at']<=row['decision_at'] for row in frame.to_dicts())
    games[-1]['home_score']=99
    revised=build_features(pl.DataFrame(games))
    assert frame.select(FEATURES).equals(revised.select(FEATURES))
    assert not any('moneyline' in name or 'market' in name for name in FEATURES)


def test_later_revision_cannot_change_earlier_feature_rows():
    games=[game('a','2021-01-01'),game('b','2021-01-08'),game('c','2021-01-15')]
    original=build_features(pl.DataFrame(games))
    games[1]['home_score']=99
    revised=build_features(pl.DataFrame(games))
    assert original.head(2).select(FEATURES).equals(revised.head(2).select(FEATURES))
    assert original.row(2,named=True)['home_recent_for'] != revised.row(2,named=True)['home_recent_for']


def test_tie_history_unknown_scores_and_moneyline_contract():
    games=[game('a','2021-01-01',home_score=10,away_score=10),game('b','2021-01-08',home_score=None,away_score=None)]
    historical=build_features(pl.DataFrame(games))
    assert historical.height==1
    assert historical['is_tie'][0] and historical['outcome'][0] is None
    future=build_features(pl.DataFrame(games),as_of='2021-01-07T00:00:00Z')
    assert future.height==1 and future['home_games_known'][0]==1
    assert american_to_decimal(-200)==1.5
    assert american_to_decimal(200)==3
    assert american_to_decimal(0) is None
    assert american_to_decimal(float('nan')) is None


def test_forecast_rejects_not_yet_observed_snapshot(tmp_path):
    source=tmp_path/'schedules.parquet'
    (tmp_path/'snapshot.json').write_text(json.dumps(dict(observed_at='2026-01-03T00:00:00Z',sha256='fake')))
    artifacts=tmp_path/'artifacts';artifacts.mkdir()
    (artifacts/'manifest.json').write_text(json.dumps(dict(generated_at='2026-01-01T00:00:00Z')))
    with pytest.raises(ValueError,match='must exist'):
        forecast_upcoming(source,artifacts,as_of='2026-01-02T00:00:00Z')


def test_metrics_bins_cover_probabilities_and_duplicate_games_rejected():
    scores=_metrics([0,1,1,0],[.2,.3,.6,.9])
    assert sum(row['count'] for row in scores['calibration_bins'])==4
    assert 0<=scores['brier']<=1
    with pytest.raises(ValueError,match='unique'):
        build_features(pl.DataFrame([game('a','2021-01-01'),game('a','2021-01-01')]))


def test_run_evaluation_produces_p_meta_and_p_meta_anchored(tmp_path):
    rows = []
    # 2021 (train), 2022 (cal), 2023 (val, >=100 rows for meta), 2024 (holdout)
    configs = [(2021, 24, 1), (2022, 24, 1), (2023, 105, 1), (2024, 24, 1)]
    for season, count, _ in configs:
        start = datetime(season, 9, 1, tzinfo=timezone.utc)
        for i in range(count):
            day = (start + timedelta(days=i)).date().isoformat()
            hs, aws = (24, 17) if i % 2 == 0 else (14, 21)
            rows.append(game(f"{season}_{i}", day, home="A" if i % 2 == 0 else "C",
                             away="B" if i % 2 == 0 else "D", home_score=hs, away_score=aws, season=season))
    sched = tmp_path / "schedules.parquet"
    pl.DataFrame(rows).write_parquet(sched)
    out = tmp_path / "eval"
    report = run_evaluation(sched, out)
    assert report["manifest"]["primary_model"] == "p_meta"
    assert "p_meta" in report["metrics"]["2024"]
    assert "p_meta_anchored" in report["metrics"]["2024"]
    preds = pl.read_parquet(out / "predictions.parquet")
    assert "p_meta" in preds.columns and "p_meta_anchored" in preds.columns
