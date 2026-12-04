"""Retrospective paper ledger. Outcomes and market timing are supplied by caller.

Sizing is fixed before simulation. Profit-based payout cost is applied only to
winning profit. No borrowing; pending stakes are deducted from available cash.
Retrospective data must never be reported as realized betting returns.
"""
from __future__ import annotations
from collections import defaultdict
from datetime import date, timedelta
from math import isfinite, log
import numpy as np
from .lakehouse import utc
from .markets import power_devig

STRATEGIES = {"cash": 0., "flat": None, "full": 1., "half": .5, "quarter": .25}


def _num(value, name):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not isfinite(value):
        raise ValueError(f"{name} must be finite numeric")
    return float(value)


def paper_ledger(rows, *, strategy="quarter", initial_bankroll=1000., payout_cost=0.,
                 dataset_availability_kind="retrospective_assumptions", probability_shrinkage=0.,
                 min_edge=0.):
    if strategy not in STRATEGIES or dataset_availability_kind not in ("retrospective_assumptions", "verified_paper"):
        raise ValueError("unknown strategy or availability kind")
    initial = _num(initial_bankroll, "initial_bankroll")
    cost = _num(payout_cost, "payout_cost")
    shrink = _num(probability_shrinkage, "probability_shrinkage")
    min_edge_val = _num(min_edge, "min_edge")
    if initial <= 0 or not 0 <= cost < 1 or not 0 <= shrink <= 1 or min_edge_val < 0:
        raise ValueError("invalid bankroll, payout cost, probability shrinkage or min_edge")
    normalized, identifiers = [], set()
    for raw in rows:
        if len(normalized) >= 100_000:
            raise ValueError("ledger supports at most 100000 rows")
        row = dict(raw)
        event = row.get("event_id")
        if not isinstance(event, str) or not event or event in identifiers:
            raise ValueError("event_id must be nonempty and unique")
        identifiers.add(event)
        for field in ("decision_at", "start_at", "settled_at"):
            row[field] = utc(row[field])
        if dataset_availability_kind == "verified_paper":
            for field in ("odds_observed_at", "prediction_available_at"):
                if field not in row or utc(row[field]) > row["decision_at"]:
                    raise ValueError("verified paper requires timestamped odds and prediction available by decision")
        if not row["decision_at"] < row["start_at"] <= row["settled_at"]:
            raise ValueError("require decision before start and settlement at or after start")
        for field in ("p_home", "decimal_home", "decimal_away", "home_score", "away_score"):
            row[field] = _num(row[field], field)
        if not 0 <= row["p_home"] <= 1 or min(row["decimal_home"], row["decimal_away"]) <= 1 or min(row["home_score"], row["away_score"]) < 0:
            raise ValueError("invalid probability, odds or score")
        normalized.append(row)
    normalized.sort(key=lambda r: (r["decision_at"], r["event_id"]))
    cash, pending, ledger, peak, max_drawdown, minimum_equity = initial, [], [], initial, 0., initial
    weekly = defaultdict(float)
    timeline = []
    max_exposure = 0.

    def settle(until=None):
        nonlocal cash, pending, peak, max_drawdown, minimum_equity
        eligible = sorted((b for b in pending if until is None or b["settled_at"] < until),
                          key=lambda b: (b["settled_at"], b["event_id"]))
        remaining = [b for b in pending if until is not None and b["settled_at"] >= until]
        for timestamp, group in groupby(eligible, key=lambda b: b["settled_at"]):
            settled_group = list(group)
            for bet in settled_group:
                if bet["home_score"] == bet["away_score"]:
                    returned, result = bet["stake"], "push"
                else:
                    won = (bet["home_score"] > bet["away_score"]) == (bet["side"] == "home")
                    returned, result = (bet["stake"] * bet["net_odds"], "win") if won else (0., "loss")
                cash += returned
                bet["result"] = result
                bet["profit"] = returned - bet["stake"]
                iso = bet["settled_at"].date().isocalendar()
                weekly[f"{iso.year:04d}-W{iso.week:02d}"] += bet["profit"]
                ledger.append(bet)
            pending = [b for b in pending if b not in settled_group]
            equity = cash + sum(b["stake"] for b in pending)
            minimum_equity = min(minimum_equity, equity)
            peak = max(peak, equity)
            max_drawdown = max(max_drawdown, (peak - equity) / peak)
            timeline.append({"at": timestamp.isoformat(), "cash": cash, "equity": equity,
                             "outstanding": sum(b["stake"] for b in pending)})
        pending = remaining

    from itertools import groupby
    for moment, group in groupby(normalized, key=lambda r: r["decision_at"]):
        settle(moment)
        batch = list(group)
        equity = cash + sum(b["stake"] for b in pending)
        for row in batch:
            try:
                anchor = float(power_devig([row["decimal_home"], row["decimal_away"]])[0])
            except ValueError:
                anchor = 0.5
            p = anchor + (row["p_home"] - anchor) * (1 - shrink)
            candidates = []
            for side, chance, odds in (("home", p, row["decimal_home"]), ("away", 1-p, row["decimal_away"])):
                net_odds = 1 + (odds - 1) * (1 - cost)
                edge = chance * net_odds - 1
                if edge > min_edge_val:
                    candidates.append((edge, side, chance, net_odds))
            if not candidates or strategy == "cash":
                continue
            _, side, chance, net_odds = max(candidates)
            fraction = .01 if strategy == "flat" else STRATEGIES[strategy] * (chance * net_odds - 1) / (net_odds - 1)
            exposure = sum(b["stake"] for b in pending)
            stake = max(0., min(equity * fraction, equity * .02, equity * .20 - exposure, cash))
            if stake <= 1e-12:
                continue
            cash -= stake
            pending.append(dict(row, side=side, stake=stake, net_odds=net_odds, probability=chance))
            max_exposure = max(max_exposure, sum(b["stake"] for b in pending) / equity)
    pending_before_final = len(pending)
    settle()
    profit = cash - initial
    turnover = sum(b["stake"] for b in ledger)
    return {"strategy": strategy, "dataset_availability_kind": dataset_availability_kind,
            "initial_bankroll": initial, "ending_bankroll": cash, "profit": profit,
            "roi": profit / initial, "turnover": turnover, "yield": profit / turnover if turnover else None,
            "max_drawdown": max_drawdown, "log_growth": log(cash / initial) if cash > 0 else float("-inf"),
            "bet_count": len(ledger), "wins": sum(b["result"] == "win" for b in ledger),
            "losses": sum(b["result"] == "loss" for b in ledger), "pushes": sum(b["result"] == "push" for b in ledger),
            "average_stake": turnover / len(ledger) if ledger else 0., "max_exposure_fraction": max_exposure,
            "equity_timeline": timeline, "sizing_note": "All strategies capped at 2% equity per bet and 20% outstanding.", "ruin_threshold": initial * .05, "minimum_equity": minimum_equity, "ruined": minimum_equity <= initial * .05,
            "pending_at_last_decision": pending_before_final, "pending_after_settlement": len(pending),
            "weekly_profit": dict(weekly), "bets": ledger}


def weekly_bootstrap(ledger, *, resamples=200, seed=17, block_weeks=1):
    """Resample adjacent weekly profit blocks, retaining within-week dependence."""
    if type(resamples) is not int or not 1 <= resamples <= 2000 or type(block_weeks) is not int or not 1 <= block_weeks <= 52:
        raise ValueError("positive bootstrap size and block length required")
    profits = ledger["weekly_profit"]
    if not profits:
        return {"resamples": resamples, "block_weeks": block_weeks, "roi_low": 0., "roi_median": 0., "roi_high": 0.}
    first_key, last_key = min(profits), max(profits)
    first = date.fromisocalendar(int(first_key[:4]), int(first_key[6:]), 1)
    last = date.fromisocalendar(int(last_key[:4]), int(last_key[6:]), 1)
    values = []
    while first <= last:
        iso = first.isocalendar()
        values.append(profits.get(f"{iso.year:04d}-W{iso.week:02d}", 0.))
        first += timedelta(days=7)
    values = np.asarray(values, dtype=float)
    rng = np.random.default_rng(seed)
    outcomes = []
    for _ in range(resamples):
        draws = []
        while len(draws) < len(values):
            start = int(rng.integers(len(values)))
            draws.extend(values[(start + j) % len(values)] for j in range(block_weeks))
        outcomes.append(sum(draws[:len(values)]) / ledger["initial_bankroll"])
    low, median, high = np.quantile(outcomes, [.025, .5, .975])
    return {"method": "conditional resampling of fixed realized weekly profit; strategy is not rerun", "resamples": resamples, "block_weeks": block_weeks, "roi_low": float(low),
            "roi_median": float(median), "roi_high": float(high)}


def evaluate_strategies(rows, *, initial_bankroll=1000., dataset_availability_kind="retrospective_assumptions"):
    """Run fixed sizing plus payout-cost and conservative-probability stress cases."""
    rows = list(rows)
    results = {}
    for cost in (0., .01, .02):
        for strategy in STRATEGIES:
            ledger = paper_ledger(rows, strategy=strategy, initial_bankroll=initial_bankroll,
                                  payout_cost=cost, dataset_availability_kind=dataset_availability_kind)
            ledger["weekly_bootstrap"] = weekly_bootstrap(ledger)
            ledger["two_week_block_bootstrap"] = weekly_bootstrap(ledger, block_weeks=2)
            results[f"{strategy}:cost={cost:.2f}"] = ledger
    results["quarter:probability_shrinkage=0.25"] = paper_ledger(rows, initial_bankroll=initial_bankroll,
        probability_shrinkage=.25, dataset_availability_kind=dataset_availability_kind)
    return results
