from datetime import datetime, timedelta, timezone

import pytest
from sports_meta.bankroll import paper_ledger, weekly_bootstrap, evaluate_strategies

BASE = datetime(2024, 1, 1, tzinfo=timezone.utc)


def game(i, decision, start, settled, home=10, away=0, p=.7):
    return dict(event_id=str(i), decision_at=BASE + timedelta(hours=decision), start_at=BASE + timedelta(hours=start),
                settled_at=BASE + timedelta(hours=settled), p_home=p, decimal_home=2., decimal_away=2.,
                home_score=home, away_score=away)


def test_cash_push_and_cost():
    rows = [game(1, 0, 1, 2), game(2, 3, 4, 5, home=3, away=3)]
    cash = paper_ledger(rows, strategy="cash")
    assert cash["ending_bankroll"] == 1000 and cash["bet_count"] == 0
    zero = paper_ledger(rows, strategy="flat")
    cost = paper_ledger(rows, strategy="flat", payout_cost=.02)
    assert zero["bets"][0]["stake"] == 10
    assert zero["bets"][1]["profit"] == 0
    assert zero["ending_bankroll"] == 1010
    assert cost["ending_bankroll"] == pytest.approx(1009.8)
    assert weekly_bootstrap(zero)["resamples"] == 200
    assert len(evaluate_strategies(rows)) == 16


def test_future_outcomes_and_same_timestamp_cannot_change_sizing():
    first = game(1, 0, 1, 10)
    second = game(2, 10, 11, 12)
    original = paper_ledger([first, second], strategy="flat")
    changed = paper_ledger([dict(first, home_score=0, away_score=10), second], strategy="flat")
    original_stakes = {b["event_id"]: b["stake"] for b in original["bets"]}
    changed_stakes = {b["event_id"]: b["stake"] for b in changed["bets"]}
    assert original_stakes == changed_stakes == {"1": 10, "2": 10}
    simultaneous = [game(i, 0, 1, 2) for i in range(30)]
    ledger = paper_ledger(simultaneous, strategy="quarter")
    assert sum(b["stake"] for b in ledger["bets"]) == pytest.approx(200)
    assert all(b["stake"] <= 20 for b in ledger["bets"])
    assert ledger["pending_at_last_decision"] == 10


def test_invalid_data_fail_closed():
    row = game(1, 0, 1, 2)
    for bad in (dict(row, p_home=float("nan")), dict(row, decimal_home=1),
                dict(row, settled_at=BASE), dict(row, home_score=-1)):
        with pytest.raises(ValueError):
            paper_ledger([bad])
    with pytest.raises(ValueError):
        paper_ledger([row, row])


def test_verified_paper_requires_known_inputs_by_decision():
    row = game(1, 0, 1, 2)
    with pytest.raises(ValueError, match="timestamped"):
        paper_ledger([row], dataset_availability_kind="verified_paper")
    verified = dict(row, odds_observed_at=BASE - timedelta(minutes=1),
                    prediction_available_at=BASE)
    assert paper_ledger([verified], dataset_availability_kind="verified_paper")["bet_count"] == 1
    with pytest.raises(ValueError, match="timestamped"):
        paper_ledger([dict(verified, odds_observed_at=BASE + timedelta(seconds=1))],
                     dataset_availability_kind="verified_paper")


def test_simultaneous_settlement_drawdown_is_atomic_and_json_safe():
    import json
    win, loss = game("a", 0, 1, 2), game("b", 0, 1, 2, home=0, away=3)
    first = paper_ledger([win, loss], strategy="flat")
    renamed = paper_ledger([dict(win, event_id="z"), dict(loss, event_id="a")], strategy="flat")
    assert first["max_drawdown"] == renamed["max_drawdown"] == 0
    assert first["ending_bankroll"] == 1000
    assert (first["wins"], first["losses"], first["pushes"]) == (1, 1, 0)
    assert first["max_exposure_fraction"] == pytest.approx(.02)
    assert len(first["equity_timeline"]) == 1
    json.dumps(first, default=str)
    with pytest.raises(ValueError):
        weekly_bootstrap(first, resamples=2001)


def test_asymmetric_odds_shrinkage_reduces_underdog_bets_and_min_edge():
    rows = [
        dict(event_id=f"u{i}", decision_at=BASE + timedelta(hours=i * 3),
             start_at=BASE + timedelta(hours=i * 3 + 1),
             settled_at=BASE + timedelta(hours=i * 3 + 2),
             p_home=0.72, decimal_home=1.25, decimal_away=4.50,
             home_score=20, away_score=10)
        for i in range(5)
    ]
    no_shrink = paper_ledger(rows, strategy="quarter", probability_shrinkage=0.0)
    mid_shrink = paper_ledger(rows, strategy="quarter", probability_shrinkage=0.5)
    high_shrink = paper_ledger(rows, strategy="quarter", probability_shrinkage=0.9)
    assert all(b["side"] == "away" for b in no_shrink["bets"])
    assert no_shrink["bet_count"] == 5
    assert mid_shrink["bet_count"] <= no_shrink["bet_count"]
    assert mid_shrink["turnover"] < no_shrink["turnover"]
    assert high_shrink["bet_count"] == 0 and high_shrink["turnover"] == 0.0

    # min_edge defaults to 0.0 for historical reproduction, and filters small edges when raised
    small_edge_row = [dict(event_id="e1", decision_at=BASE, start_at=BASE + timedelta(hours=1),
                           settled_at=BASE + timedelta(hours=2), p_home=0.505,
                           decimal_home=2.0, decimal_away=2.0, home_score=10, away_score=0)]
    assert paper_ledger(small_edge_row)["bet_count"] == 1
    assert paper_ledger(small_edge_row, min_edge=0.02)["bet_count"] == 0
    with pytest.raises(ValueError):
        paper_ledger(small_edge_row, min_edge=-0.01)
