"""Advisory DFS MILP and scenario-based correlated quarter-Kelly allocation."""
from dataclasses import dataclass
import math

import numpy as np
from scipy.optimize import minimize
from threadpoolctl import threadpool_limits

from .lakehouse import utc


@dataclass(frozen=True)
class Player:
    player_id: str
    team: str
    positions: tuple[str, ...]
    salary: int
    projection: float
    available_at: object
    event_start_at: object


def optimize_lineup(players, slots, *, salary_cap, decision_at, max_per_team=None,
                    excluded=(), timeout_ms=5000):
    """Assign one eligible player per slot, never duplicate a player.

    This solves a configurable single-slate ruleset, not a claim that default
    constraints implement every contest. Locked players must be handled before
    this call; events already started are excluded. No submissions are made.
    """
    from ortools.linear_solver import pywraplp
    players, slots = list(players), list(slots)
    decision = utc(decision_at)
    if not 1 <= len(players) <= 1000 or not 1 <= len(slots) <= 30:
        raise ValueError("bounded player pool and roster slots required")
    if type(salary_cap) is not int or salary_cap <= 0 or not 1 <= timeout_ms <= 60_000:
        raise ValueError("invalid salary cap or solve timeout")
    if max_per_team is not None and (type(max_per_team) is not int or max_per_team < 1):
        raise ValueError("invalid team limit")
    if len({p.player_id for p in players}) != len(players):
        raise ValueError("player identities must be unique")
    if any(not slot or any(not isinstance(pos, str) or not pos for pos in slot) for slot in slots):
        raise ValueError("each slot requires a nonempty collection of eligible positions")
    for p in players:
        if not p.player_id or not p.team or not p.positions or type(p.salary) is not int or p.salary <= 0:
            raise ValueError("invalid player identity, positions or salary")
        if type(p.projection) not in (float, int) or not math.isfinite(p.projection):
            raise ValueError("projection must be finite")
        utc(p.available_at)
        utc(p.event_start_at)
    eligible = [p for p in players if p.player_id not in set(excluded)
                and utc(p.available_at) <= decision < utc(p.event_start_at)]
    solver = pywraplp.Solver.CreateSolver("SCIP")
    if solver is None:
        raise RuntimeError("OR-Tools SCIP backend is unavailable")
    solver.SetNumThreads(1)
    solver.SetTimeLimit(timeout_ms)
    x = {(i, s): solver.BoolVar(f"x_{i}_{s}") for i, p in enumerate(eligible)
         for s, positions in enumerate(slots) if set(p.positions) & set(positions)}
    for s in range(len(slots)):
        solver.Add(solver.Sum(v for (i, slot), v in x.items() if slot == s) == 1)
    for i in range(len(eligible)):
        solver.Add(solver.Sum(v for (player, s), v in x.items() if player == i) <= 1)
    solver.Add(solver.Sum(eligible[i].salary * v for (i, s), v in x.items()) <= salary_cap)
    if max_per_team is not None:
        for team in {p.team for p in eligible}:
            solver.Add(solver.Sum(v for (i, s), v in x.items() if eligible[i].team == team) <= max_per_team)
    solver.Maximize(solver.Sum(eligible[i].projection * v for (i, s), v in x.items()))
    status = solver.Solve()
    if status not in (pywraplp.Solver.OPTIMAL, pywraplp.Solver.FEASIBLE):
        raise ValueError("no feasible lineup found within the solve budget")
    assigned = sorted((s, eligible[i]) for (i, s), variable in x.items() if variable.solution_value() > 0.5)
    total_salary = sum(p.salary for s, p in assigned)
    if len(assigned) != len(slots) or len({p.player_id for s, p in assigned}) != len(slots) or total_salary > salary_cap:
        raise RuntimeError("solver result failed roster validation")
    return {"assignments": [{"slot": s, "player_id": p.player_id} for s, p in assigned],
            "salary": total_salary, "projection": sum(p.projection for s, p in assigned),
            "optimal": status == pywraplp.Solver.OPTIMAL,
            "best_bound": solver.Objective().BestBound(), "decision_at": decision.isoformat()}


def quarter_kelly(returns, *, scenario_probabilities=None, max_exposure=0.5,
                  max_asset_fraction=0.1):
    """Maximize E[log(1+R f)] jointly, then deploy one quarter of that f.

    R contains net returns per dollar staked in JOINT scenarios, preserving
    dependence. Return -1 means total stake loss; pushes are 0. Cash earns 0.
    max_exposure and max_asset_fraction constrain FULL Kelly; deployed quarter
    exposure is therefore at most a quarter of these limits. No live bets.
    """
    r = np.asarray(returns)
    if r.ndim != 2 or not 1 <= r.shape[0] <= 100_000 or not 1 <= r.shape[1] <= 64:
        raise ValueError("returns must be bounded joint scenarios by assets")
    r = r.astype(np.float64, copy=False)
    if not np.isfinite(r).all() or (r < -1).any():
        raise ValueError("finite limited-loss net returns required")
    if not 0 < max_exposure < 1 or not 0 < max_asset_fraction <= max_exposure:
        raise ValueError("exposure limits must preserve positive cash wealth")
    weights = np.full(len(r), 1 / len(r)) if scenario_probabilities is None else np.asarray(scenario_probabilities, dtype=float)
    if weights.shape != (len(r),) or not np.isfinite(weights).all() or (weights < 0).any() or not np.isclose(weights.sum(), 1, atol=1e-10):
        raise ValueError("scenario probabilities must be a normalized nonnegative vector")
    weights = weights / weights.sum()

    def objective(f):
        wealth = 1 + r @ f
        if np.any(wealth <= 0):
            return np.inf
        return -float(weights @ np.log(wealth))

    def gradient(f):
        return -(r.T @ (weights / (1 + r @ f)))

    with threadpool_limits(limits=2):
        solution = minimize(objective, np.zeros(r.shape[1]), jac=gradient, method="SLSQP",
            bounds=[(0, max_asset_fraction)] * r.shape[1],
            constraints=[{"type": "ineq", "fun": lambda f: max_exposure - f.sum(),
                          "jac": lambda f: -np.ones_like(f)}],
            options={"maxiter": 300, "ftol": 1e-12})
    full = np.maximum(solution.x, 0)
    if not solution.success or full.sum() > max_exposure + 1e-8 or (full > max_asset_fraction + 1e-8).any():
        raise RuntimeError(f"Kelly optimization failed feasibility/convergence: {solution.message}")
    fractions = 0.25 * full
    if objective(full) > 1e-9:
        raise RuntimeError("optimizer produced worse expected log growth than cash")
    return {"full_kelly": full, "fractions": fractions,
            "scenario_probabilities": None if scenario_probabilities is None else weights,
            "cash_fraction": float(1 - fractions.sum()),
            "expected_log_growth": -objective(fractions),
            "worst_scenario_wealth": float((1 + r @ fractions).min()),
            "converged": True}


def kelly_monte_carlo(returns, allocation, *, paths=2000, periods=100, seed=17):
    """Same sampled joint scenarios for full and quarter allocations, bounded.

    Simulations characterize this supplied scenario distribution only. Smaller
    realized loss is not guaranteed in every path or under misspecification.
    """
    r = np.asarray(returns, dtype=float)
    full, quarter = np.asarray(allocation["full_kelly"]), np.asarray(allocation["fractions"])
    if not 1 <= paths <= 10_000 or not 1 <= periods <= 1000 or r.ndim != 2:
        raise ValueError("invalid simulation dimensions")
    if r.shape[1] != len(full) or len(full) != len(quarter) or not np.isfinite(r).all():
        raise ValueError("scenario/allocation mismatch")
    gains = np.column_stack((r @ full, r @ quarter))
    if np.any(gains <= -1):
        raise ValueError("scenario permits bankruptcy")
    rng = np.random.default_rng(seed)
    log_wealth = np.zeros((paths, 2))
    peaks = np.zeros_like(log_wealth)
    drawdowns = np.zeros_like(log_wealth)
    weights = allocation.get("scenario_probabilities")
    if weights is not None:
        weights = np.asarray(weights, dtype=float)
        if weights.shape != (len(r),) or not np.isfinite(weights).all() or (weights < 0).any() or not np.isclose(weights.sum(), 1):
            raise ValueError("scenario probabilities do not match simulation returns")
    for _ in range(periods):
        log_wealth += np.log1p(gains[rng.choice(len(r), size=paths, p=weights)])
        peaks = np.maximum(peaks, log_wealth)
        drawdowns = np.maximum(drawdowns, -np.expm1(log_wealth - peaks))
    return {"paths": paths, "periods": periods,
            "one_period_variance_full": float(np.average((gains[:, 0] - np.average(gains[:, 0], weights=weights))**2, weights=weights)),
            "one_period_variance_quarter": float(np.average((gains[:, 1] - np.average(gains[:, 1], weights=weights))**2, weights=weights)),
            "median_max_drawdown_full": float(np.median(drawdowns[:, 0])),
            "median_max_drawdown_quarter": float(np.median(drawdowns[:, 1])),
            "probability_terminal_loss_full": float(np.mean(log_wealth[:, 0] < 0)),
            "probability_terminal_loss_quarter": float(np.mean(log_wealth[:, 1] < 0))}
