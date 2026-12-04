import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

from optimize import (
    CATEGORIES,
    assign_lineup_slots,
    is_legal_lineup_groups,
    optimize_matchup,
    score_against_opponent,
)

STATS_ORDER = ["MIN", "PTS", "REB", "AST", "ST", "BLK", "3PTM", "FGM", "FGA", "FTM", "FTA"]


def _make_run_dir(root: Path, player_draws: dict, period_id="p1", n_draws=20):
    keys = []
    matrix = []
    pred_players = []
    for pid, stats in player_draws.items():
        gid = f"g_{pid}"
        keys.append([pid, gid])
        row = np.zeros((n_draws, len(STATS_ORDER)), dtype=np.float64)
        for s_idx, stat_name in enumerate(STATS_ORDER):
            if stat_name in stats:
                row[:, s_idx] = stats[stat_name]
        matrix.append(row)
        pred_players.append({
            "playerId": pid,
            "fantraxId": f"fx_{pid}",
            "name": f"Player {pid}",
            "teamId": "espn:1",
            "gameId": gid,
            "opponentId": "espn:2",
            "startAt": "2026-11-21T00:00:00Z",
            "periodId": period_id,
            "conditionalOnPlaying": True,
            "participationProbability": None,
            "flags": [],
            "statistics": {},
        })
    np.savez_compressed(root / "draws.npz", values=np.stack(matrix, axis=0))
    (root / "draw-index.json").write_text(json.dumps({"keys": keys, "statistics": STATS_ORDER}))
    (root / "predictions.json").write_text(json.dumps({"players": pred_players}))


class OptimizeTests(unittest.TestCase):
    def test_lineup_legality_and_slot_assignment(self):
        # 4 G, 4 F/C, 2 G/F/C -> legal
        groups = [["G"]] * 4 + [["F/C"]] * 4 + [["G", "F/C"]] * 2
        self.assertTrue(is_legal_lineup_groups(groups))
        slots = assign_lineup_slots([(f"p{i}", g) for i, g in enumerate(groups)])
        self.assertEqual(len(slots), 10)
        counts = {"G": 0, "F/C": 0, "FLEX": 0}
        for s in slots:
            counts[s["slot"]] += 1
        self.assertEqual(counts, {"G": 4, "F/C": 4, "FLEX": 2})

        # 7 G-only + 3 F/C-only -> illegal (max 6 G-only: 4 G + 2 Flex)
        self.assertFalse(is_legal_lineup_groups([["G"]] * 7 + [["F/C"]] * 3))
        # 6 G-only + 4 F/C-only -> legal
        self.assertTrue(is_legal_lineup_groups([["G"]] * 6 + [["F/C"]] * 4))

    def test_attempt_weighted_percentages_and_scoring(self):
        # 1 lineup, 2 draws, 8 cats
        team_cats = np.array([
            [[100, 40, 20, 10, 5, 10, 0.50, 0.80], [90, 30, 15, 5, 2, 8, np.nan, 0.70]],
        ], dtype=np.float64)
        opp_cats = np.array([
            [95, 40, 25, 8, 5, 12, 0.45, 0.75],
            [95, 40, 25, 8, 5, 12, 0.45, 0.75],
        ], dtype=np.float64)
        ew, mwp, cwp = score_against_opponent(team_cats, opp_cats)
        # Draw 0: wins PTS, ST, FG%, FT% (4); ties REB, BLK (2 * 0.5 = 1) -> 5.0 (>4 -> win)
        # Draw 1: loses all 8 -> 0.0
        self.assertAlmostEqual(ew[0], 2.5)
        self.assertAlmostEqual(mwp[0], 0.5)
        self.assertAlmostEqual(cwp[0, 0], 0.5)  # PTS

    def test_optimize_selects_best_lineup_handles_zero_game_bench_and_ranks_add_drops(self):
        n_draws = 20
        # 12 roster players: 5 G, 5 F/C, 2 G/F/C (one unmapped 0-game bench player)
        p_draws = {}
        roster = []
        # Strong starters (g0..g3, f0..f3, u0) + weak/0-game bench (u1, g4, f4)
        for i in range(4):
            pid = f"g{i}"
            p_draws[pid] = {"PTS": 30, "REB": 6, "AST": 8, "ST": 2, "BLK": 1, "3PTM": 4, "FGM": 10, "FGA": 20, "FTM": 6, "FTA": 7}
            roster.append({"playerId": pid, "eligibleGroups": ["G"], "currentlyStarted": True})
        for i in range(4):
            pid = f"f{i}"
            p_draws[pid] = {"PTS": 25, "REB": 12, "AST": 3, "ST": 1, "BLK": 3, "3PTM": 1, "FGM": 10, "FGA": 18, "FTM": 4, "FTA": 6}
            roster.append({"playerId": pid, "eligibleGroups": ["F/C"], "currentlyStarted": True})
        # u0 is strong flex, u1 is weak, g4 is weak, f4 is unmapped/0-game
        p_draws["u0"] = {"PTS": 28, "REB": 8, "AST": 6, "ST": 2, "BLK": 2, "3PTM": 3, "FGM": 10, "FGA": 18, "FTM": 5, "FTA": 6}
        p_draws["u1"] = {"PTS": 15, "REB": 5, "AST": 3, "ST": 1, "BLK": 1, "3PTM": 1, "FGM": 6, "FGA": 14, "FTM": 2, "FTA": 3}
        p_draws["g4"] = {"PTS": 2, "REB": 1, "AST": 1, "ST": 0, "BLK": 0, "3PTM": 0, "FGM": 1, "FGA": 5, "FTM": 0, "FTA": 2}
        # f4 intentionally omitted from p_draws -> 0-game / unmapped!
        roster.extend([
            {"playerId": "u0", "eligibleGroups": ["G", "F/C"], "currentlyStarted": True},
            {"playerId": "u1", "eligibleGroups": ["G", "F/C"], "currentlyStarted": False},
            {"playerId": "g4", "eligibleGroups": ["G"], "currentlyStarted": True},  # suboptimal starter!
            {"playerId": "f4", "eligibleGroups": ["F/C"], "currentlyStarted": False},
        ])

        # Opponent roster (10 players: beats our best lineup in ~4 categories, loses ~4)
        opp_roster = []
        for i in range(5):
            pid = f"og{i}"
            p_draws[pid] = {"PTS": 27, "REB": 6, "AST": 6, "ST": 2, "BLK": 1, "3PTM": 3, "FGM": 10, "FGA": 19, "FTM": 5, "FTA": 6}
            opp_roster.append({"playerId": pid, "eligibleGroups": ["G"]})
        for i in range(5):
            pid = f"of{i}"
            p_draws[pid] = {"PTS": 25, "REB": 11, "AST": 3, "ST": 1, "BLK": 3, "3PTM": 1, "FGM": 10, "FGA": 19, "FTM": 5, "FTA": 6}
            opp_roster.append({"playerId": pid, "eligibleGroups": ["F/C"]})

        # Free agent fa_star is much better than u1/g4/f4
        p_draws["fa_star"] = {"PTS": 45, "REB": 15, "AST": 12, "ST": 4, "BLK": 4, "3PTM": 6, "FGM": 16, "FGA": 25, "FTM": 7, "FTA": 8}
        p_draws["fa_scrub"] = {"PTS": 1, "REB": 0, "AST": 0, "ST": 0, "BLK": 0, "3PTM": 0, "FGM": 0, "FGA": 5, "FTM": 1, "FTA": 2}
        free_agents = [
            {"playerId": "fa_star", "eligibleGroups": ["G", "F/C"]},
            {"playerId": "fa_scrub", "eligibleGroups": ["G"]},
        ]

        with tempfile.TemporaryDirectory() as d:
            run_dir = Path(d) / "run"
            run_dir.mkdir()
            _make_run_dir(run_dir, p_draws, period_id="p1", n_draws=n_draws)

            req = {
                "directory": str(run_dir),
                "periodId": "p1",
                "teamId": "teamA",
                "opponentTeamId": "teamB",
                "roster": roster,
                "opponentRoster": opp_roster,
                "freeAgents": free_agents,
                "maxAddDrops": 5,
            }
            res = optimize_matchup(req)
            self.assertEqual(res["categories"], CATEGORIES)
            self.assertIn("u0", res["bestLineup"]["playerIds"])
            self.assertIn("u1", res["bestLineup"]["playerIds"])
            self.assertNotIn("g4", res["bestLineup"]["playerIds"])
            self.assertGreaterEqual(res["bestLineup"]["expectedCategoryWins"], res["currentLineup"]["expectedCategoryWins"])
            self.assertEqual(len(res["addDropRecommendations"]), 5)
            top = res["addDropRecommendations"][0]
            self.assertEqual(top["addPlayerId"], "fa_star")
            self.assertGreater(top["deltaExpectedCategoryWins"], 0.0)

            # Test baseline mode (no opponentTeamId) + CLI invocation via run.py optimize
            req_no_opp = {**req, "opponentTeamId": None, "opponentRoster": []}
            req_path = Path(d) / "req.json"
            out_dir = Path(d) / "out"
            req_path.write_text(json.dumps(req_no_opp))
            proc = subprocess.run(
                [sys.executable, "python/basketball/run.py", "optimize", str(req_path), str(out_dir)],
                capture_output=True, text=True, check=True,
            )
            out_json = json.loads((out_dir / "optimize.json").read_text())
            self.assertIsNone(out_json["opponentTeamId"])
            self.assertEqual(len(out_json["bestLineup"]["slots"]), 10)


if __name__ == "__main__":
    unittest.main()
