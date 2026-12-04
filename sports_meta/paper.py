"""Forward-observed, append-only paper-market quote and proposal ledger.

This module never places or routes bets. It records source snapshots, derives
read-only proposals, and accepts later score-based settlement observations.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit
import hashlib
import json
import math
import sqlite3
from .markets import power_devig

MAX_SNAPSHOT_BYTES = 1_048_576
MAX_QUOTE_AGE_SECONDS = 900
MAX_STAKE_FRACTION = Decimal("0.02")
QUARTER_KELLY = Decimal("0.25")
CENT = Decimal("0.01")
DEFAULT_MIN_EDGE = Decimal("0.02")
DEFAULT_MARKET_SHRINKAGE = Decimal("0.5")
DEFAULT_MIN_SETTLEMENT_DELAY_SECONDS = 4 * 3600
QUOTE_FIELDS = {"quote_id", "event_id", "market", "home_win_decimal", "away_decimal",
                "event_start_at", "source", "source_published_at"}
PREDICTION_FIELDS = {"prediction_id", "event_id", "market", "p_home_win", "model_artifact_id",
                     "trained_through_at", "calibrated_through_at"}


def _utc(value: datetime | str, field: str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{field} must be an ISO timestamp with timezone") from exc
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must include an explicit UTC offset")
    return value.astimezone(timezone.utc)


def _text(value: Any, field: str, limit: int = 256) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise ValueError(f"{field} must be a nonempty string of at most {limit} characters")
    return value.strip()


def _decimal(value: Any, field: str, *, minimum: Decimal | None = None,
             maximum: Decimal | None = None) -> Decimal:
    if isinstance(value, bool) or value is None or isinstance(value, (dict, list)):
        raise ValueError(f"{field} must be a finite decimal number")
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} must be a finite decimal number") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    if minimum is not None and result < minimum:
        raise ValueError(f"{field} must be at least {minimum}")
    if maximum is not None and result > maximum:
        raise ValueError(f"{field} must be at most {maximum}")
    return result


def _duplicate_rejecting_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _json_ready(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat().replace("+00:00", "Z")
    if isinstance(value, dict):
        return {key: _json_ready(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(_json_ready(value), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _parse_snapshot_bytes(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise ValueError("snapshot JSON exceeds the 1 MiB limit")
    try:
        payload = json.loads(raw.decode("utf-8"), parse_float=Decimal,
                             object_pairs_hook=_duplicate_rejecting_object,
                             parse_constant=lambda value: (_ for _ in ()).throw(ValueError(f"invalid JSON constant {value}")))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("snapshot must be valid UTF-8 JSON without duplicate keys or non-finite values") from exc
    return validate_snapshot(payload)


def _strict_fields(row: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(row, dict) or set(row) != fields:
        raise ValueError(f"{label} must contain exactly these fields: {sorted(fields)}")
    return row


def validate_snapshot(payload: Any) -> dict[str, Any]:
    """Validate caller-supplied quote and model-prediction rows (no observation times)."""
    if not isinstance(payload, dict) or set(payload) != {"quotes", "predictions"}:
        raise ValueError("snapshot must contain exactly quotes and predictions")
    if not isinstance(payload["quotes"], list) or not isinstance(payload["predictions"], list):
        raise ValueError("quotes and predictions must be arrays")
    if not payload["quotes"] and not payload["predictions"]:
        raise ValueError("snapshot must contain quotes, predictions, or both")
    quotes = []
    quote_ids = set()
    for index, original in enumerate(payload["quotes"]):
        row = _strict_fields(original, QUOTE_FIELDS, f"quotes[{index}]")
        quote_id = _text(row["quote_id"], f"quotes[{index}].quote_id")
        if quote_id in quote_ids:
            raise ValueError(f"duplicate quote_id: {quote_id}")
        quote_ids.add(quote_id)
        event_id = _text(row["event_id"], f"quotes[{index}].event_id")
        market = _text(row["market"], f"quotes[{index}].market")
        if market != "home_win":
            raise ValueError("Phase 2 paper prototype supports only the home_win market")
        home_decimal = _decimal(row["home_win_decimal"], f"quotes[{index}].home_win_decimal", minimum=Decimal("1.000001"))
        away_decimal = _decimal(row["away_decimal"], f"quotes[{index}].away_decimal", minimum=Decimal("1.000001"))
        event_start = _utc(row["event_start_at"], f"quotes[{index}].event_start_at")
        source = _text(row["source"], f"quotes[{index}].source")
        published = None if row["source_published_at"] is None else _utc(row["source_published_at"], f"quotes[{index}].source_published_at")
        quotes.append({"quote_id": quote_id, "event_id": event_id, "market": market,
                       "home_win_decimal": home_decimal, "away_decimal": away_decimal,
                       "event_start_at": event_start, "source": source,
                       "source_published_at": published})
    predictions = []
    prediction_ids = set()
    for index, original in enumerate(payload["predictions"]):
        row = _strict_fields(original, PREDICTION_FIELDS, f"predictions[{index}]")
        prediction_id = _text(row["prediction_id"], f"predictions[{index}].prediction_id")
        if prediction_id in prediction_ids:
            raise ValueError(f"duplicate prediction_id: {prediction_id}")
        prediction_ids.add(prediction_id)
        market = _text(row["market"], f"predictions[{index}].market")
        if market != "home_win":
            raise ValueError("Phase 2 paper prototype supports only the home_win market")
        p_home = _decimal(row["p_home_win"], f"predictions[{index}].p_home_win", minimum=Decimal(0), maximum=Decimal(1))
        trained = _utc(row["trained_through_at"], f"predictions[{index}].trained_through_at")
        calibrated = _utc(row["calibrated_through_at"], f"predictions[{index}].calibrated_through_at")
        predictions.append({"prediction_id": prediction_id,
                            "event_id": _text(row["event_id"], f"predictions[{index}].event_id"),
                            "market": market, "p_home_win": p_home,
                            "model_artifact_id": _text(row["model_artifact_id"], f"predictions[{index}].model_artifact_id"),
                            "trained_through_at": trained, "calibrated_through_at": calibrated})
    return {"quotes": quotes, "predictions": predictions}


@dataclass(frozen=True)
class PaperLedger:
    """Append-only SQLite paper ledger with an injectable UTC clock."""

    path: str | Path
    clock: Callable[[], datetime] = datetime.now
    initial_equity: Any = Decimal("1000.00")

    def __post_init__(self):
        path = Path(self.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path)
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.executescript(_DDL)
            requested_equity = _decimal(self.initial_equity, "initial_equity", minimum=Decimal("0.01"))
            existing = connection.execute("SELECT initial_equity FROM paper_account WHERE account_id=1").fetchone()
            if existing is None:
                connection.execute("INSERT INTO paper_account VALUES (1, ?, ?)",
                                   (str(requested_equity), _iso(self._now())))
            elif Decimal(existing[0]) != requested_equity:
                raise ValueError("starting equity is captured once per ledger and cannot be reset")
            connection.commit()
        finally:
            connection.close()

    def _now(self) -> datetime:
        # datetime.now requires an explicit tz in the default constructor.
        try:
            value = self.clock(timezone.utc)
        except TypeError:
            value = self.clock()
        return _utc(value, "clock")

    def _connect(self):
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def ingest_snapshot_file(self, path: str | Path) -> dict[str, Any]:
        file_path = Path(path)
        with file_path.open("rb") as handle:
            raw = handle.read(MAX_SNAPSHOT_BYTES + 1)
        if len(raw) > MAX_SNAPSHOT_BYTES:
            raise ValueError("snapshot JSON exceeds the 1 MiB limit")
        payload = _parse_snapshot_bytes(raw)
        return self.ingest_snapshot(payload)

    def ingest_snapshot(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        checked = validate_snapshot(dict(payload))
        canonical = _canonical_json(checked)
        if len(canonical.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
            raise ValueError("snapshot JSON exceeds the 1 MiB limit")
        snapshot_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        observed = self._now()
        connection = self._connect()
        try:
            with connection:
                existing = connection.execute("SELECT observed_at, quote_count, prediction_count FROM snapshots WHERE snapshot_hash=?", [snapshot_hash]).fetchone()
                if existing:
                    return {"snapshot_hash": snapshot_hash, "observed_at": existing["observed_at"],
                            "quote_count": existing["quote_count"], "prediction_count": existing["prediction_count"],
                            "inserted": False}
                prepared_quotes = []
                for quote in checked["quotes"]:
                    if quote["source_published_at"] and quote["source_published_at"] > observed:
                        raise ValueError("source_published_at cannot be in the future relative to observation")
                    quote_hash = hashlib.sha256(_canonical_json(quote).encode()).hexdigest()
                    prior_quote = connection.execute("SELECT content_hash FROM quotes WHERE quote_id=? LIMIT 1", [quote["quote_id"]]).fetchone()
                    if prior_quote:
                        if prior_quote[0] != quote_hash:
                            raise ValueError("quote_id is immutable; use a new quote_id for a new source observation")
                        continue
                    prepared_quotes.append((snapshot_hash, quote["quote_id"], quote["event_id"], quote["market"],
                                            str(quote["home_win_decimal"]), str(quote["away_decimal"]),
                                            _iso(quote["event_start_at"]), quote["source"],
                                            _iso(quote["source_published_at"]), _iso(observed), quote_hash))
                prepared_predictions = []
                for prediction in checked["predictions"]:
                    if prediction["trained_through_at"] > observed or prediction["calibrated_through_at"] > observed:
                        raise ValueError("model training/calibration cutoffs cannot be later than observation time")
                    prediction_hash = hashlib.sha256(_canonical_json(prediction).encode()).hexdigest()
                    prior_prediction = connection.execute("SELECT content_hash FROM predictions WHERE prediction_id=? LIMIT 1", [prediction["prediction_id"]]).fetchone()
                    if prior_prediction:
                        if prior_prediction[0] != prediction_hash:
                            raise ValueError("prediction_id is immutable; use a new prediction_id for a revised prediction")
                        continue
                    prepared_predictions.append((snapshot_hash, prediction["prediction_id"], prediction["event_id"],
                                                 prediction["market"], str(prediction["p_home_win"]),
                                                 prediction["model_artifact_id"], _iso(prediction["trained_through_at"]),
                                                 _iso(prediction["calibrated_through_at"]), _iso(observed), prediction_hash))
                connection.execute("INSERT INTO snapshots VALUES (?, ?, ?, ?, ?)",
                                   (snapshot_hash, _iso(observed), len(checked["quotes"]), len(checked["predictions"]), canonical))
                connection.executemany("INSERT INTO quotes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", prepared_quotes)
                connection.executemany("INSERT INTO predictions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", prepared_predictions)
                return {"snapshot_hash": snapshot_hash, "observed_at": _iso(observed),
                        "quote_count": len(checked["quotes"]), "prediction_count": len(checked["predictions"]),
                        "inserted": True}
        finally:
            connection.close()

    def proposal(self, *, event_id: str, quote_max_age_seconds: int = 300,
                 min_edge: Any = DEFAULT_MIN_EDGE,
                 market_shrinkage: Any = DEFAULT_MARKET_SHRINKAGE) -> dict[str, Any] | None:
        """Create one immutable read-only quarter-Kelly paper proposal."""
        event_id = _text(event_id, "event_id")
        if type(quote_max_age_seconds) is not int or not 1 <= quote_max_age_seconds <= MAX_QUOTE_AGE_SECONDS:
            raise ValueError("quote_max_age_seconds must be from 1 through 900")
        min_edge_dec = _decimal(min_edge, "min_edge", minimum=Decimal(0))
        shrinkage_dec = _decimal(market_shrinkage, "market_shrinkage", minimum=Decimal(0), maximum=Decimal(1))
        decision_at = self._now()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("""WITH q AS (
                    SELECT * FROM quotes WHERE event_id=? AND market='home_win'
                    ORDER BY observed_at DESC, quote_id DESC LIMIT 1
                ), p AS (
                    SELECT * FROM predictions WHERE event_id=? AND market='home_win'
                    ORDER BY observed_at DESC, prediction_id DESC LIMIT 1
                )
                SELECT q.*, p.prediction_id, p.p_home_win, p.model_artifact_id,
                       p.trained_through_at, p.calibrated_through_at,
                       p.snapshot_hash AS prediction_snapshot_hash,
                       p.observed_at AS prediction_observed_at
                FROM q JOIN p ON p.event_id=q.event_id AND p.market=q.market""", [event_id, event_id]).fetchone()
            if not row:
                connection.rollback()
                return None
            active_event = connection.execute("""SELECT p.proposal_id FROM proposals p
                WHERE p.event_id=? AND NOT EXISTS (SELECT 1 FROM settlements s WHERE s.proposal_id=p.proposal_id)
                LIMIT 1""", [event_id]).fetchone()
            if active_event:
                existing = connection.execute("SELECT * FROM proposals WHERE proposal_id=?", [active_event[0]]).fetchone()
                connection.commit()
                return dict(existing)
            quote_observed = _utc(row["observed_at"], "quote.observed_at")
            prediction_observed = _utc(row["prediction_observed_at"], "prediction_observed_at")
            starts = _utc(row["event_start_at"], "event_start_at")
            age = (decision_at - quote_observed).total_seconds()
            if starts <= decision_at or age < 0 or age > quote_max_age_seconds or prediction_observed > decision_at:
                connection.rollback()
                return None
            trained = _utc(row["trained_through_at"], "trained_through_at")
            calibrated = _utc(row["calibrated_through_at"], "calibrated_through_at")
            if trained > decision_at or calibrated > decision_at:
                connection.rollback()
                return None
            account = connection.execute("SELECT initial_equity FROM paper_account WHERE account_id=1").fetchone()
            settled_rows = connection.execute("SELECT net_pnl FROM settlements").fetchall()
            bankroll = Decimal(account[0]) + sum((Decimal(entry[0]) for entry in settled_rows), Decimal(0))
            pending_rows = connection.execute("""SELECT p.stake FROM proposals p
                WHERE NOT EXISTS (SELECT 1 FROM settlements s WHERE s.proposal_id=p.proposal_id)""").fetchall()
            pending_stakes = sum((Decimal(entry[0]) for entry in pending_rows), Decimal(0))
            available_cash = bankroll - pending_stakes
            if bankroll < Decimal("0.01") or available_cash < Decimal("0.01"):
                connection.rollback()
                return None
            p_home = Decimal(row["p_home_win"])
            odds = {"home": Decimal(row["home_win_decimal"]), "away": Decimal(row["away_decimal"])}
            try:
                market_p_home = Decimal(str(float(power_devig([float(odds["home"]), float(odds["away"])])[0])))
            except ValueError:
                market_p_home = Decimal("0.5")
            adjusted_p_home = market_p_home + (p_home - market_p_home) * (Decimal(1) - shrinkage_dec)
            probabilities = {"home": adjusted_p_home, "away": Decimal(1) - adjusted_p_home}
            candidates = []
            for side in ("home", "away"):
                probability = probabilities[side]
                decimal_odds = odds[side]
                edge = probability * decimal_odds - Decimal(1)
                if edge <= Decimal(0) or edge < min_edge_dec:
                    continue
                full_kelly = edge / (decimal_odds - Decimal(1))
                fraction = min(full_kelly * QUARTER_KELLY, MAX_STAKE_FRACTION)
                requested_stake = (bankroll * fraction).quantize(CENT, rounding=ROUND_DOWN)
                exposure_room = (bankroll * Decimal("0.20") - pending_stakes).quantize(CENT, rounding=ROUND_DOWN)
                stake = min(requested_stake, exposure_room, available_cash).quantize(CENT, rounding=ROUND_DOWN)
                if stake > 0:
                    candidates.append((stake, side, fraction, probability, decimal_odds, full_kelly, edge))
            if not candidates:
                connection.rollback()
                return None
            stake, side, fraction, probability, decimal_odds, full_kelly, best_edge = max(candidates, key=lambda candidate: candidate[0])
            proposal_core = {
                "snapshot_hash": row["snapshot_hash"], "quote_id": row["quote_id"],
                "prediction_snapshot_hash": row["prediction_snapshot_hash"],
                "prediction_id": row["prediction_id"], "event_id": event_id, "market": "home_win",
                "side": side, "probability": str(probability), "decimal_odds": str(decimal_odds),
                "bankroll": str(bankroll), "available_cash": str(available_cash),
                "pending_stakes_before": str(pending_stakes),
                "full_kelly_fraction": str(full_kelly),
                "quarter_kelly_fraction": str(fraction), "stake": str(stake),
                "decision_at": _iso(decision_at), "model_artifact_id": row["model_artifact_id"],
                "trained_through_at": row["trained_through_at"],
                "calibrated_through_at": row["calibrated_through_at"],
                "action_type": "paper_only_no_bet_placement",
                "min_edge": str(min_edge_dec),
                "market_shrinkage": str(shrinkage_dec),
            }
            digest = hashlib.sha256(_canonical_json(proposal_core).encode()).hexdigest()
            connection.execute("INSERT INTO proposals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (digest, proposal_core["snapshot_hash"], proposal_core["quote_id"], proposal_core["prediction_id"],
                                proposal_core["prediction_snapshot_hash"], event_id, side, str(probability), str(decimal_odds), str(bankroll), str(full_kelly),
                                str(fraction), str(stake), proposal_core["decision_at"], row["model_artifact_id"],
                                row["trained_through_at"], row["calibrated_through_at"], proposal_core["action_type"],
                                str(available_cash), str(pending_stakes)))
            connection.execute("INSERT INTO proposal_metadata VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (digest, str(min_edge_dec), str(shrinkage_dec), str(p_home),
                                str(market_p_home), str(adjusted_p_home), str(best_edge)))
            connection.commit()
            return {"proposal_id": digest, **proposal_core, "raw_p_home": str(p_home),
                    "market_p_home": str(market_p_home), "adjusted_p_home": str(adjusted_p_home),
                    "edge": str(best_edge)}
        finally:
            connection.close()

    def settle(self, *, proposal_id: str, home_score: int, away_score: int,
               source: str, source_published_at: datetime | str | None = None,
               min_settlement_delay_seconds: int = DEFAULT_MIN_SETTLEMENT_DELAY_SECONDS) -> dict[str, Any]:
        """Append a later score-based settlement; never accepts caller observation time."""
        proposal_id = _text(proposal_id, "proposal_id")
        source = _text(source, "source")
        if type(home_score) is not int or type(away_score) is not int or min(home_score, away_score) < 0:
            raise ValueError("scores must be nonnegative integers")
        if type(min_settlement_delay_seconds) is not int or min_settlement_delay_seconds < 0:
            raise ValueError("min_settlement_delay_seconds must be a nonnegative integer")
        published = None if source_published_at is None else _utc(source_published_at, "source_published_at")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            proposal = connection.execute("""SELECT p.proposal_id, p.event_id, p.side, p.stake,
                    q.event_start_at FROM proposals p JOIN quotes q
                    ON q.snapshot_hash=p.snapshot_hash AND q.quote_id=p.quote_id
                    WHERE p.proposal_id=?""", [proposal_id]).fetchone()
            if not proposal:
                raise ValueError("unknown paper proposal")
            prior = connection.execute("SELECT * FROM settlements WHERE proposal_id=?", [proposal_id]).fetchone()
            if prior:
                same = (prior["home_score"] == home_score and prior["away_score"] == away_score
                        and prior["source"] == source and prior["source_published_at"] == _iso(published))
                if not same:
                    raise ValueError("proposal already has a conflicting settlement")
                connection.commit()
                return dict(prior)
            observed = self._now()
            event_start = _utc(proposal["event_start_at"], "event_start_at")
            if observed < event_start:
                raise ValueError("outcome_observed_at cannot predate event_start_at")
            if (observed - event_start).total_seconds() < min_settlement_delay_seconds:
                raise ValueError(f"cannot settle within {min_settlement_delay_seconds}s of event_start_at")
            if published and published > observed:
                raise ValueError("source_published_at cannot postdate outcome observation")
            outcome = "push" if home_score == away_score else ("home" if home_score > away_score else "away")
            if outcome == "push":
                pnl = Decimal(0)
            elif outcome == proposal["side"]:
                # Stake is returned with winnings: net profit equals stake*(odds-1).
                odds = connection.execute("SELECT home_win_decimal, away_decimal FROM quotes JOIN proposals USING(snapshot_hash, quote_id) WHERE proposal_id=?", [proposal_id]).fetchone()
                decimal_odds = Decimal(odds["home_win_decimal"] if proposal["side"] == "home" else odds["away_decimal"])
                pnl = Decimal(proposal["stake"]) * (decimal_odds - 1)
            else:
                pnl = -Decimal(proposal["stake"])
            settlement_id = hashlib.sha256(_canonical_json({
                "proposal_id": proposal_id, "home_score": home_score, "away_score": away_score,
                "source": source, "source_published_at": published, "outcome_observed_at": observed,
            }).encode()).hexdigest()
            connection.execute("INSERT INTO settlements VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (settlement_id, proposal_id, home_score, away_score, outcome,
                                str(pnl), source, _iso(published), _iso(observed)))
            connection.commit()
            return {"settlement_id": settlement_id, "proposal_id": proposal_id,
                    "home_score": home_score, "away_score": away_score, "outcome": outcome,
                    "net_pnl": str(pnl), "source": source,
                    "source_published_at": _iso(published), "outcome_observed_at": _iso(observed)}
        finally:
            connection.close()

    def propose_all(self, *, quote_max_age_seconds: int = 300,
                    min_edge: Any = DEFAULT_MIN_EDGE,
                    market_shrinkage: Any = DEFAULT_MARKET_SHRINKAGE) -> dict[str, Any]:
        """Attempt proposal creation for all eligible events with both quotes and predictions."""
        if type(quote_max_age_seconds) is not int or not 1 <= quote_max_age_seconds <= MAX_QUOTE_AGE_SECONDS:
            raise ValueError("quote_max_age_seconds must be from 1 through 900")
        _decimal(min_edge, "min_edge", minimum=Decimal(0))
        _decimal(market_shrinkage, "market_shrinkage", minimum=Decimal(0), maximum=Decimal(1))
        connection = self._connect()
        try:
            event_rows = connection.execute("""SELECT DISTINCT q.event_id FROM quotes q
                JOIN predictions p ON p.event_id=q.event_id AND p.market=q.market
                WHERE q.market='home_win' ORDER BY q.event_id""").fetchall()
            open_events = {r[0] for r in connection.execute("""SELECT DISTINCT p.event_id FROM proposals p
                WHERE NOT EXISTS (SELECT 1 FROM settlements s WHERE s.proposal_id=p.proposal_id)""").fetchall()}
        finally:
            connection.close()
        proposed, already_open, skipped = [], 0, 0
        for row in event_rows:
            event_id = row["event_id"]
            if event_id in open_events:
                already_open += 1
                continue
            result = self.proposal(event_id=event_id, quote_max_age_seconds=quote_max_age_seconds,
                                   min_edge=min_edge, market_shrinkage=market_shrinkage)
            if result is None:
                skipped += 1
            else:
                proposed.append(result)
        return {"proposed": proposed, "proposed_count": len(proposed),
                "already_open": already_open, "skipped": skipped}

    def proposals(self, *, open_only: bool = False) -> list[dict[str, Any]]:
        connection = self._connect()
        try:
            where = "WHERE NOT EXISTS (SELECT 1 FROM settlements s WHERE s.proposal_id=p.proposal_id)" if open_only else ""
            query = f"""SELECT p.*, m.min_edge, m.market_shrinkage, m.raw_p_home,
                               m.market_p_home, m.adjusted_p_home, m.edge
                        FROM proposals p
                        LEFT JOIN proposal_metadata m ON m.proposal_id=p.proposal_id
                        {where}
                        ORDER BY p.decision_at, p.proposal_id"""
            return [dict(row) for row in connection.execute(query)]
        finally:
            connection.close()

    def status(self) -> dict[str, Any]:
        """Return the single ledger account's read-only balance and open exposure."""
        connection = self._connect()
        try:
            initial_row = connection.execute("SELECT initial_equity, created_at FROM paper_account WHERE account_id=1").fetchone()
            initial = Decimal(initial_row["initial_equity"])
            pnl_rows = connection.execute("SELECT net_pnl FROM settlements").fetchall()
            settled_pnl = sum((Decimal(row["net_pnl"]) for row in pnl_rows), Decimal(0))
            open_rows = connection.execute("""SELECT p.stake FROM proposals p
                WHERE NOT EXISTS (SELECT 1 FROM settlements s WHERE s.proposal_id=p.proposal_id)""").fetchall()
            reserved = sum((Decimal(row["stake"]) for row in open_rows), Decimal(0))
            equity = initial + settled_pnl
            return {"starting_equity": str(initial), "equity": str(equity),
                    "reserved": str(reserved), "cash": str(equity - reserved),
                    "pending_exposure": str(reserved),
                    "pending_event_count": connection.execute("""SELECT count(DISTINCT p.event_id) FROM proposals p
                        WHERE NOT EXISTS (SELECT 1 FROM settlements s WHERE s.proposal_id=p.proposal_id)""").fetchone()[0],
                    "settled_count": len(pnl_rows), "created_at": initial_row["created_at"]}
        finally:
            connection.close()


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value else None


_DDL = """
CREATE TABLE IF NOT EXISTS paper_account (
  account_id INTEGER PRIMARY KEY CHECK(account_id=1),
  initial_equity TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots (
  snapshot_hash TEXT PRIMARY KEY, observed_at TEXT NOT NULL,
  quote_count INTEGER NOT NULL, prediction_count INTEGER NOT NULL,
  payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quotes (
  snapshot_hash TEXT NOT NULL REFERENCES snapshots(snapshot_hash),
  quote_id TEXT NOT NULL, event_id TEXT NOT NULL, market TEXT NOT NULL,
  home_win_decimal TEXT NOT NULL, away_decimal TEXT NOT NULL,
  event_start_at TEXT NOT NULL, source TEXT NOT NULL,
  source_published_at TEXT, observed_at TEXT NOT NULL, content_hash TEXT NOT NULL,
  PRIMARY KEY(snapshot_hash, quote_id), UNIQUE(quote_id)
);
CREATE TABLE IF NOT EXISTS predictions (
  snapshot_hash TEXT NOT NULL REFERENCES snapshots(snapshot_hash),
  prediction_id TEXT NOT NULL, event_id TEXT NOT NULL, market TEXT NOT NULL,
  p_home_win TEXT NOT NULL, model_artifact_id TEXT NOT NULL,
  trained_through_at TEXT NOT NULL, calibrated_through_at TEXT NOT NULL,
  observed_at TEXT NOT NULL, content_hash TEXT NOT NULL,
  PRIMARY KEY(snapshot_hash, prediction_id), UNIQUE(prediction_id)
);
CREATE TABLE IF NOT EXISTS proposals (
  proposal_id TEXT PRIMARY KEY, snapshot_hash TEXT NOT NULL, quote_id TEXT NOT NULL,
  prediction_id TEXT NOT NULL, prediction_snapshot_hash TEXT NOT NULL,
  event_id TEXT NOT NULL, side TEXT NOT NULL,
  probability TEXT NOT NULL, decimal_odds TEXT NOT NULL, bankroll TEXT NOT NULL,
  full_kelly_fraction TEXT NOT NULL, quarter_kelly_fraction TEXT NOT NULL,
  stake TEXT NOT NULL, decision_at TEXT NOT NULL, model_artifact_id TEXT NOT NULL,
  trained_through_at TEXT NOT NULL, calibrated_through_at TEXT NOT NULL,
  action_type TEXT NOT NULL CHECK(action_type='paper_only_no_bet_placement'),
  available_cash TEXT NOT NULL, pending_stakes_before TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settlements (
  settlement_id TEXT PRIMARY KEY, proposal_id TEXT NOT NULL REFERENCES proposals(proposal_id),
  home_score INTEGER NOT NULL, away_score INTEGER NOT NULL, outcome TEXT NOT NULL,
  net_pnl TEXT NOT NULL, source TEXT NOT NULL, source_published_at TEXT,
  outcome_observed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS proposal_metadata (
  proposal_id TEXT PRIMARY KEY REFERENCES proposals(proposal_id),
  min_edge TEXT NOT NULL, market_shrinkage TEXT NOT NULL,
  raw_p_home TEXT NOT NULL, market_p_home TEXT NOT NULL,
  adjusted_p_home TEXT NOT NULL, edge TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_settlement_per_proposal ON settlements(proposal_id);
CREATE TRIGGER IF NOT EXISTS proposal_metadata_no_update BEFORE UPDATE ON proposal_metadata BEGIN SELECT RAISE(ABORT, 'proposal metadata is immutable'); END;
CREATE TRIGGER IF NOT EXISTS proposal_metadata_no_delete BEFORE DELETE ON proposal_metadata BEGIN SELECT RAISE(ABORT, 'proposal metadata is immutable'); END;
CREATE TRIGGER IF NOT EXISTS paper_account_no_update BEFORE UPDATE ON paper_account BEGIN SELECT RAISE(ABORT, 'paper account start is immutable'); END;
CREATE TRIGGER IF NOT EXISTS paper_account_no_delete BEFORE DELETE ON paper_account BEGIN SELECT RAISE(ABORT, 'paper account start is immutable'); END;
CREATE TRIGGER IF NOT EXISTS snapshots_no_update BEFORE UPDATE ON snapshots BEGIN SELECT RAISE(ABORT, 'snapshot manifest is immutable'); END;
CREATE TRIGGER IF NOT EXISTS snapshots_no_delete BEFORE DELETE ON snapshots BEGIN SELECT RAISE(ABORT, 'snapshot manifest is immutable'); END;
CREATE TRIGGER IF NOT EXISTS quotes_no_update BEFORE UPDATE ON quotes BEGIN SELECT RAISE(ABORT, 'quote log is immutable'); END;
CREATE TRIGGER IF NOT EXISTS quotes_no_delete BEFORE DELETE ON quotes BEGIN SELECT RAISE(ABORT, 'quote log is immutable'); END;
CREATE TRIGGER IF NOT EXISTS predictions_no_update BEFORE UPDATE ON predictions BEGIN SELECT RAISE(ABORT, 'prediction log is immutable'); END;
CREATE TRIGGER IF NOT EXISTS predictions_no_delete BEFORE DELETE ON predictions BEGIN SELECT RAISE(ABORT, 'prediction log is immutable'); END;
CREATE TRIGGER IF NOT EXISTS proposals_no_update BEFORE UPDATE ON proposals BEGIN SELECT RAISE(ABORT, 'proposal log is immutable'); END;
CREATE TRIGGER IF NOT EXISTS proposals_no_delete BEFORE DELETE ON proposals BEGIN SELECT RAISE(ABORT, 'proposal log is immutable'); END;
CREATE TRIGGER IF NOT EXISTS settlements_no_update BEFORE UPDATE ON settlements BEGIN SELECT RAISE(ABORT, 'settlement log is immutable'); END;
CREATE TRIGGER IF NOT EXISTS settlements_no_delete BEFORE DELETE ON settlements BEGIN SELECT RAISE(ABORT, 'settlement log is immutable'); END;
"""
