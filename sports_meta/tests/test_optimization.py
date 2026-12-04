import itertools
import numpy as np
import pytest
from sports_meta.optimization import Player, optimize_lineup, quarter_kelly, kelly_monte_carlo


def test_milp_matches_exhaustive_small_slate():
    players = [Player(str(i), str(i % 3), ("A" if i < 3 else "B",), 10 + i, float(i + 3),
                      "2024-01-01T00:00:00Z", "2024-01-03T00:00:00Z") for i in range(6)]
    result = optimize_lineup(players, [("A",), ("B",)], salary_cap=25,
                            decision_at="2024-01-02T00:00:00Z", max_per_team=1)
    feasible = [(a, b) for a, b in itertools.product(players[:3], players[3:])
                if a.salary + b.salary <= 25 and a.team != b.team]
    assert result["optimal"] and result["projection"] == max(a.projection + b.projection for a, b in feasible)
    assert len({p["player_id"] for p in result["assignments"]}) == 2
    with pytest.raises(ValueError):
        optimize_lineup(players, [("A",), ("B",)], salary_cap=1, decision_at="2024-01-02T00:00:00Z")


def test_kelly_analytic_single_bet_and_joint_duplicates():
    # Even-money p=.6: full Kelly is p-q=.2; quarter is .05.
    single = quarter_kelly([[1.], [-1.]], scenario_probabilities=[.6, .4],
                          max_exposure=.8, max_asset_fraction=.5)
    assert single["full_kelly"][0] == pytest.approx(.2, abs=1e-5)
    assert single["fractions"][0] == pytest.approx(.05, abs=1e-5)
    duplicated = quarter_kelly([[1., 1.], [-1., -1.]], scenario_probabilities=[.6, .4],
                              max_exposure=.8, max_asset_fraction=.5)
    assert sum(duplicated["full_kelly"]) == pytest.approx(.2, abs=1e-5)
    negative = quarter_kelly([[1.], [-1.]], scenario_probabilities=[.4, .6])
    assert negative["fractions"][0] == pytest.approx(0, abs=1e-8)


def test_quarter_variance_monte_carlo_and_validation():
    returns = np.array([[1.]] * 60 + [[-1.]] * 40)
    result = quarter_kelly(returns, max_exposure=.8, max_asset_fraction=.5)
    report = kelly_monte_carlo(returns, result, paths=3000, periods=100)
    assert report["one_period_variance_quarter"] == pytest.approx(report["one_period_variance_full"] / 16)
    assert report["median_max_drawdown_quarter"] < report["median_max_drawdown_full"]
    for invalid in ([[float("nan")]], [[-2.]], []):
        with pytest.raises(ValueError):
            quarter_kelly(invalid)
