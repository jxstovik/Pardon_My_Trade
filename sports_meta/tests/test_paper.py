import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from sports_meta.paper import MAX_SNAPSHOT_BYTES, PaperLedger


NOW = datetime(2026, 11, 17, 12, tzinfo=timezone.utc)


class Clock:
    def __init__(self, value=NOW):
        self.value = value

    def __call__(self):
        return self.value


def quote(event="g1", *, quote_id="q1", start=None, home="2.10", away="1.80", published="2026-11-17T11:30:00Z"):
    return {"quote_id": quote_id, "event_id": event, "market": "home_win",
            "home_win_decimal": home, "away_decimal": away,
            "event_start_at": (start or NOW + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            "source": "public-test-feed", "source_published_at": published}


def prediction(event="g1", *, prediction_id="p1", p="0.60", trained="2026-11-17T10:00:00Z",
               calibrated="2026-11-17T10:30:00Z"):
    return {"prediction_id": prediction_id, "event_id": event, "market": "home_win",
            "p_home_win": p, "model_artifact_id": "model-a", "trained_through_at": trained,
            "calibrated_through_at": calibrated}


def ledger(tmp_path, clock=None, initial="1000.00"):
    return PaperLedger(tmp_path / "paper.sqlite", clock=clock or Clock(), initial_equity=initial)


def test_snapshot_content_hash_manifest_and_idempotent_observation(tmp_path):
    clock = Clock()
    paper = ledger(tmp_path, clock)
    payload = {"quotes": [quote()], "predictions": [prediction()]}
    first = paper.ingest_snapshot(payload)
    clock.value += timedelta(minutes=1)
    second = paper.ingest_snapshot(payload)
    assert first["snapshot_hash"] == second["snapshot_hash"]
    assert first["observed_at"] == second["observed_at"] == "2026-11-17T12:00:00Z"
    assert first["inserted"] is True and second["inserted"] is False


def test_separate_quote_and_prediction_snapshots_can_be_paired(tmp_path):
    paper = ledger(tmp_path)
    q = paper.ingest_snapshot({"quotes": [quote()], "predictions": []})
    p = paper.ingest_snapshot({"quotes": [], "predictions": [prediction()]})
    proposal = paper.proposal(event_id="g1")
    assert q["snapshot_hash"] != p["snapshot_hash"]
    assert proposal["snapshot_hash"] == q["snapshot_hash"]
    assert proposal["prediction_snapshot_hash"] == p["snapshot_hash"]


def test_input_cannot_supply_observation_or_decision_times(tmp_path):
    paper = ledger(tmp_path)
    bad_quote = quote()
    bad_quote["observed_at"] = "2020-01-01T00:00:00Z"
    with pytest.raises(ValueError, match="exactly these fields"):
        paper.ingest_snapshot({"quotes": [bad_quote], "predictions": []})
    with pytest.raises(ValueError, match="exactly these fields"):
        paper.ingest_snapshot({"quotes": [quote()], "predictions": [prediction() | {"decision_at": "2020-01-01T00:00:00Z"}]})


def test_json_input_size_is_bounded_and_duplicate_keys_rejected(tmp_path):
    paper = ledger(tmp_path)
    oversized = tmp_path / "large.json"
    oversized.write_bytes(b" " * (MAX_SNAPSHOT_BYTES + 1))
    with pytest.raises(ValueError, match="1 MiB"):
        paper.ingest_snapshot_file(oversized)
    duplicate = tmp_path / "duplicate.json"
    duplicate.write_text('{"quotes":[],"quotes":[],"predictions":[]}')
    with pytest.raises(ValueError, match="valid UTF-8 JSON"):
        paper.ingest_snapshot_file(duplicate)


@pytest.mark.parametrize("change, message", [
    ({"home_win_decimal": "1.0"}, "at least"),
    ({"home_win_decimal": "NaN"}, "finite"),
    ({"market": "spread"}, "only the home_win"),
    ({"source_published_at": "2026-11-17T13:00:00Z"}, "future relative to observation"),
])
def test_bad_quote_fields_fail_closed(tmp_path, change, message):
    paper = ledger(tmp_path)
    row = quote() | change
    with pytest.raises(ValueError, match=message):
        paper.ingest_snapshot({"quotes": [row], "predictions": []})


@pytest.mark.parametrize("change, message", [
    ({"p_home_win": "NaN"}, "finite"),
    ({"p_home_win": "1.01"}, "at most"),
    ({"trained_through_at": "2026-11-17T13:00:00Z"}, "cutoffs cannot be later"),
])
def test_bad_prediction_fields_fail_closed(tmp_path, change, message):
    paper = ledger(tmp_path)
    with pytest.raises(ValueError, match=message):
        paper.ingest_snapshot({"quotes": [], "predictions": [prediction() | change]})


def test_stale_started_and_future_clock_quotes_never_propose(tmp_path):
    clock = Clock()
    paper = ledger(tmp_path, clock)
    paper.ingest_snapshot({"quotes": [quote()], "predictions": [prediction()]})
    clock.value += timedelta(minutes=6)
    assert paper.proposal(event_id="g1", quote_max_age_seconds=300) is None
    with pytest.raises(ValueError, match="1 through 900"):
        paper.proposal(event_id="g1", quote_max_age_seconds=901)

    clock = Clock(NOW + timedelta(minutes=1))
    paper = ledger(tmp_path / "started", clock)
    paper.ingest_snapshot({"quotes": [quote(start=NOW)], "predictions": [prediction()]})
    assert paper.proposal(event_id="g1") is None


def test_quarter_kelly_stake_is_capped_and_bankroll_is_ledger_owned(tmp_path):
    paper = ledger(tmp_path)
    paper.ingest_snapshot({"quotes": [quote()], "predictions": [prediction()]})
    first = paper.proposal(event_id="g1")
    assert first["side"] == "home"
    assert first["stake"] == "20.00"
    assert first["quarter_kelly_fraction"] == "0.02"
    assert first["action_type"] == "paper_only_no_bet_placement"
    assert paper.status()["cash"] == "980.00"
    assert paper.status()["reserved"] == "20.00"
    assert paper.status()["equity"] == "1000.00"

    # Same active event is idempotent and cannot reserve another stake.
    second = paper.proposal(event_id="g1")
    assert second["proposal_id"] == first["proposal_id"]
    assert len(paper.proposals()) == 1
    with pytest.raises(ValueError, match="captured once"):
        PaperLedger(tmp_path / "paper.sqlite", initial_equity="5000")


def test_pending_exposure_cap_limits_number_of_open_events(tmp_path):
    paper = ledger(tmp_path)
    quotes = [quote(f"g{i}", quote_id=f"q{i}") for i in range(11)]
    predictions = [prediction(f"g{i}", prediction_id=f"p{i}") for i in range(11)]
    paper.ingest_snapshot({"quotes": quotes, "predictions": predictions})
    for i in range(10):
        result = paper.proposal(event_id=f"g{i}")
        assert result["stake"] == "20.00"
    assert paper.status()["pending_exposure"] == "200.00"
    assert paper.proposal(event_id="g10") is None


def test_model_cutoffs_must_precede_decision_and_quote_observation(tmp_path):
    clock = Clock()
    paper = ledger(tmp_path, clock)
    paper.ingest_snapshot({"quotes": [quote()], "predictions": [prediction()]})
    clock.value -= timedelta(seconds=1)
    assert paper.proposal(event_id="g1") is None


def test_quote_id_and_prediction_id_are_immutable(tmp_path):
    clock = Clock()
    paper = ledger(tmp_path, clock)
    first = {"quotes": [quote()], "predictions": [prediction()]}
    paper.ingest_snapshot(first)
    clock.value += timedelta(minutes=1)
    changed_quote = quote(home="2.20")
    with pytest.raises(ValueError, match="quote_id is immutable"):
        paper.ingest_snapshot({"quotes": [changed_quote], "predictions": []})
    changed_prediction = prediction(p="0.61")
    with pytest.raises(ValueError, match="prediction_id is immutable"):
        paper.ingest_snapshot({"quotes": [], "predictions": [changed_prediction]})


def test_settlement_waits_for_event_and_is_idempotent_and_conflict_safe(tmp_path):
    clock = Clock()
    paper = ledger(tmp_path, clock)
    paper.ingest_snapshot({"quotes": [quote()], "predictions": [prediction()]})
    proposal = paper.proposal(event_id="g1")
    with pytest.raises(ValueError, match="cannot predate event_start"):
        paper.settle(proposal_id=proposal["proposal_id"], home_score=24, away_score=20, source="scorefeed")
    clock.value = NOW + timedelta(hours=5)
    first = paper.settle(proposal_id=proposal["proposal_id"], home_score=24, away_score=20,
                         source="scorefeed", source_published_at="2026-11-17T16:01:00Z")
    retry = paper.settle(proposal_id=proposal["proposal_id"], home_score=24, away_score=20,
                         source="scorefeed", source_published_at="2026-11-17T16:01:00Z")
    assert first["settlement_id"] == retry["settlement_id"]
    assert first["net_pnl"] == "22.0000"
    assert paper.status()["equity"] == "1022.0000"
    assert paper.status()["reserved"] == "0"
    with pytest.raises(ValueError, match="conflicting settlement"):
        paper.settle(proposal_id=proposal["proposal_id"], home_score=20, away_score=24, source="scorefeed")


def test_settlement_rejects_future_published_time_and_handles_push(tmp_path):
    clock = Clock()
    paper = ledger(tmp_path, clock)
    paper.ingest_snapshot({"quotes": [quote()], "predictions": [prediction()]})
    proposal = paper.proposal(event_id="g1")
    clock.value = NOW + timedelta(hours=5)
    with pytest.raises(ValueError, match="cannot postdate outcome observation"):
        paper.settle(proposal_id=proposal["proposal_id"], home_score=20, away_score=20,
                     source="scorefeed", source_published_at="2026-11-17T18:00:00Z")
    settled = paper.settle(proposal_id=proposal["proposal_id"], home_score=20, away_score=20, source="scorefeed")
    assert settled["outcome"] == "push" and settled["net_pnl"] == "0"


def test_ledger_and_log_rows_are_immutable(tmp_path):
    paper = ledger(tmp_path)
    paper.ingest_snapshot({"quotes": [quote()], "predictions": [prediction()]})
    proposal = paper.proposal(event_id="g1")
    connection = paper._connect()
    try:
        with pytest.raises(Exception, match="immutable"):
            connection.execute("UPDATE proposals SET stake='0' WHERE proposal_id=?", [proposal["proposal_id"]])
        connection.rollback()
        with pytest.raises(Exception, match="immutable"):
            connection.execute("UPDATE paper_account SET initial_equity='5000' WHERE account_id=1")
        connection.rollback()
    finally:
        connection.close()


def test_proposal_guards_abstain_noise_and_longshot_tiny_edge_and_record_audit(tmp_path):
    paper = ledger(tmp_path)
    # 1. Zero / noise edge abstains (fair 50/50 market at 1.90/1.90, p=0.51 -> shrunk to 0.505 -> EV < 0)
    paper.ingest_snapshot({
        "quotes": [quote("noise", quote_id="qn", home="1.90", away="1.90")],
        "predictions": [prediction("noise", prediction_id="pn", p="0.51")],
    })
    assert paper.proposal(event_id="noise") is None

    # 2. Longshot tiny edge abstains (1.25/4.50 -> market p_home~0.785; raw p=0.77 -> shrunk p_away~0.2225 -> EV~0.001 < 0.02)
    paper.ingest_snapshot({
        "quotes": [quote("longshot", quote_id="ql", home="1.25", away="4.50")],
        "predictions": [prediction("longshot", prediction_id="pl", p="0.77")],
    })
    assert paper.proposal(event_id="longshot") is None

    # 3. Genuine edge proposes and records audit metadata
    paper.ingest_snapshot({
        "quotes": [quote("genuine", quote_id="qg", home="2.10", away="1.80")],
        "predictions": [prediction("genuine", prediction_id="pg", p="0.60")],
    })
    prop = paper.proposal(event_id="genuine")
    assert prop is not None
    assert prop["min_edge"] == "0.02"
    assert prop["market_shrinkage"] == "0.5"
    assert Decimal(prop["edge"]) >= Decimal("0.02")
    rows = paper.proposals(open_only=True)
    assert len(rows) == 1
    assert rows[0]["min_edge"] == "0.02"
    assert rows[0]["market_shrinkage"] == "0.5"
    assert rows[0]["raw_p_home"] == "0.60"

    # proposal_metadata is also immutable
    connection = paper._connect()
    try:
        with pytest.raises(Exception, match="immutable"):
            connection.execute("UPDATE proposal_metadata SET min_edge='0' WHERE proposal_id=?", [prop["proposal_id"]])
        connection.rollback()
    finally:
        connection.close()


def test_settlement_delay_guard_rejects_in_progress_scores(tmp_path):
    clock = Clock()
    paper = ledger(tmp_path, clock)
    paper.ingest_snapshot({"quotes": [quote()], "predictions": [prediction()]})
    prop = paper.proposal(event_id="g1")
    # event_start_at is NOW + 1h; at NOW + 3h (2h elapsed < 4h default), settlement must fail
    clock.value = NOW + timedelta(hours=3)
    with pytest.raises(ValueError, match="within 14400s"):
        paper.settle(proposal_id=prop["proposal_id"], home_score=14, away_score=10, source="live")
    # At NOW + 5h (4h elapsed >= 4h default), settlement succeeds
    clock.value = NOW + timedelta(hours=5)
    settled = paper.settle(proposal_id=prop["proposal_id"], home_score=24, away_score=20, source="final")
    assert settled["outcome"] == "home"
    assert paper.proposals(open_only=True) == []
    assert len(paper.proposals(open_only=False)) == 1


def test_propose_all_skips_open_and_ineligible_events(tmp_path):
    paper = ledger(tmp_path)
    paper.ingest_snapshot({
        "quotes": [
            quote("g1", quote_id="q1", home="2.10", away="1.80"),
            quote("g2", quote_id="q2", home="1.90", away="1.90"),
        ],
        "predictions": [
            prediction("g1", prediction_id="p1", p="0.60"),
            prediction("g2", prediction_id="p2", p="0.51"),
        ],
    })
    first = paper.propose_all()
    assert first["proposed_count"] == 1
    assert first["skipped"] == 1
    assert first["already_open"] == 0
    second = paper.propose_all()
    assert second["proposed_count"] == 0
    assert second["already_open"] == 1
