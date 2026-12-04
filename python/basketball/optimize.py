"""Vectorized H2H 8-category fantasy basketball lineup and add/drop optimizer."""
from __future__ import annotations

import itertools
import json
from pathlib import Path

import numpy as np

CATEGORIES = ["PTS", "REB", "AST", "ST", "BLK", "3PTM", "FG%", "FT%"]
RAW_STATS = ["PTS", "REB", "AST", "ST", "BLK", "3PTM", "FGM", "FGA", "FTM", "FTA"]


def _normalize_groups(groups):
    out = []
    for g in groups or []:
        if g in ("G", "F/C") and g not in out:
            out.append(g)
    return out


def is_legal_lineup_groups(groups_list):
    """Exact O(n) check for 4 G / 4 F-C / 2 Flex 10-man lineup legality."""
    if len(groups_list) != 10:
        return False
    g_only = 0
    fc_only = 0
    both = 0
    flex_only = 0
    for groups in groups_list:
        has_g = "G" in groups
        has_fc = "F/C" in groups
        if has_g and has_fc:
            both += 1
        elif has_g:
            g_only += 1
        elif has_fc:
            fc_only += 1
        else:
            flex_only += 1
    overflow = max(0, g_only - 4) + max(0, fc_only - 4) + flex_only
    return g_only + both >= 4 and fc_only + both >= 4 and overflow <= 2


def assign_lineup_slots(players_with_groups):
    """Return [{playerId, slot}] for a legal 10-player lineup (4 G / 4 F-C / 2 Flex)."""
    g_only, fc_only, both, flex_only = [], [], [], []
    for pid, groups in players_with_groups:
        has_g = "G" in groups
        has_fc = "F/C" in groups
        if has_g and has_fc:
            both.append(pid)
        elif has_g:
            g_only.append(pid)
        elif has_fc:
            fc_only.append(pid)
        else:
            flex_only.append(pid)
    slots = []
    g_count = 0
    fc_count = 0
    for pid in g_only:
        if g_count < 4:
            slots.append({"playerId": pid, "slot": "G"})
            g_count += 1
        else:
            slots.append({"playerId": pid, "slot": "FLEX"})
    for pid in fc_only:
        if fc_count < 4:
            slots.append({"playerId": pid, "slot": "F/C"})
            fc_count += 1
        else:
            slots.append({"playerId": pid, "slot": "FLEX"})
    for pid in flex_only:
        slots.append({"playerId": pid, "slot": "FLEX"})
    for pid in both:
        if g_count < 4:
            slots.append({"playerId": pid, "slot": "G"})
            g_count += 1
        elif fc_count < 4:
            slots.append({"playerId": pid, "slot": "F/C"})
            fc_count += 1
        else:
            slots.append({"playerId": pid, "slot": "FLEX"})
    return slots


def enumerate_legal_lineups(roster):
    """Return list of 10-index tuples forming legal 4 G / 4 F-C / 2 Flex lineups."""
    groups = [_normalize_groups(p.get("eligibleGroups")) for p in roster]
    legal = []
    for combo in itertools.combinations(range(len(roster)), 10):
        if is_legal_lineup_groups([groups[i] for i in combo]):
            legal.append(combo)
    return legal


def _to_category_tensor(totals):
    """Convert (..., D, 10) raw stat totals into (..., D, 8) H2H category values."""
    cats = np.empty((*totals.shape[:-1], 8), dtype=np.float64)
    cats[..., :6] = totals[..., :6]
    fgm, fga = totals[..., 6], totals[..., 7]
    ftm, fta = totals[..., 8], totals[..., 9]
    cats[..., 6] = np.divide(fgm, fga, out=np.full_like(fgm, np.nan, dtype=np.float64), where=fga > 0)
    cats[..., 7] = np.divide(ftm, fta, out=np.full_like(ftm, np.nan, dtype=np.float64), where=fta > 0)
    return cats


def score_against_opponent(team_cats, opp_cats):
    """Vectorized per-draw comparison.

    team_cats: (M, D, 8)
    opp_cats: (D, 8)
    Returns (expected_wins (M,), matchup_win_prob (M,), cat_win_probs (M, 8)).
    """
    opp = opp_cats[None, :, :]
    both_nan = np.isnan(team_cats) & np.isnan(opp)
    team_nan = np.isnan(team_cats) & ~np.isnan(opp)
    opp_nan = ~np.isnan(team_cats) & np.isnan(opp)
    wins = np.where(both_nan, 0.5, np.where(team_nan, 0.0, np.where(opp_nan, 1.0, (team_cats > opp) + 0.5 * (team_cats == opp))))
    cat_win_probs = wins.mean(axis=1)  # (M, 8)
    draw_totals = wins.sum(axis=-1)    # (M, D)
    expected_wins = draw_totals.mean(axis=1)
    matchup_win_prob = (draw_totals > 4.0).mean(axis=1) + 0.5 * (draw_totals == 4.0).mean(axis=1)
    return expected_wins, matchup_win_prob, cat_win_probs


def load_period_draws(directory, period_id):
    """Load per-player summed draws of shape (D, 10) for period_id."""
    source = Path(directory)
    predictions = json.loads((source / "predictions.json").read_text())
    index = json.loads((source / "draw-index.json").read_text())
    with np.load(source / "draws.npz", allow_pickle=False) as saved:
        values = saved["values"]
    n_draws = values.shape[1]
    stat_idx = [index["statistics"].index(s) for s in RAW_STATS]
    keys = {tuple(k): i for i, k in enumerate(index["keys"])}
    by_player = {}
    fantrax_to_player = {}
    for row in predictions["players"]:
        if row["periodId"] != period_id:
            continue
        k = (row["playerId"], row["gameId"])
        if k not in keys:
            continue
        draws = values[keys[k]][:, stat_idx].astype(np.float64)
        pid = row["playerId"]
        if pid not in by_player:
            by_player[pid] = draws.copy()
        else:
            by_player[pid] += draws
        if row.get("fantraxId"):
            fantrax_to_player[row["fantraxId"]] = pid
    return by_player, fantrax_to_player, n_draws


def _player_tensor(players, by_player, fantrax_to_player, n_draws):
    if not players:
        return np.zeros((0, n_draws, 10), dtype=np.float64)
    arr = np.zeros((len(players), n_draws, 10), dtype=np.float64)
    for i, p in enumerate(players):
        pid = p.get("playerId")
        fid = p.get("fantraxId")
        if pid in by_player:
            arr[i] = by_player[pid]
        elif fid and fid in fantrax_to_player and fantrax_to_player[fid] in by_player:
            arr[i] = by_player[fantrax_to_player[fid]]
        elif pid in fantrax_to_player and fantrax_to_player[pid] in by_player:
            arr[i] = by_player[fantrax_to_player[pid]]
    return arr


def _evaluate_lineups(combos, player_draws, opp_cats):
    n_players, n_draws, _ = player_draws.shape
    mask = np.zeros((len(combos), n_players), dtype=np.float64)
    for m, combo in enumerate(combos):
        mask[m, list(combo)] = 1.0
    totals = (mask @ player_draws.reshape(n_players, -1)).reshape(len(combos), n_draws, 10)
    cats = _to_category_tensor(totals)
    ew, mwp, cwp = score_against_opponent(cats, opp_cats)
    return cats, ew, mwp, cwp


def _format_metrics(player_ids, ew, mwp, cwp_row):
    return {
        "playerIds": list(player_ids),
        "expectedCategoryWins": float(ew),
        "matchupWinProbability": float(mwp),
        "categoryWinProbabilities": {cat: float(cwp_row[i]) for i, cat in enumerate(CATEGORIES)},
    }


def optimize_matchup(request):
    """Run vectorized H2H 8-category lineup & add/drop optimization."""
    period_id = request["periodId"]
    team_id = request["teamId"]
    opponent_team_id = request.get("opponentTeamId")
    roster = request["roster"]
    free_agents = request.get("freeAgents", [])
    opponent_roster = request.get("opponentRoster", [])
    max_add_drops = int(request.get("maxAddDrops", 10))

    by_player, fantrax_to_player, n_draws = load_period_draws(request["directory"], period_id)
    roster_draws = _player_tensor(roster, by_player, fantrax_to_player, n_draws)

    roster_combos = enumerate_legal_lineups(roster)
    if not roster_combos:
        raise ValueError("Roster has no legal 4 G / 4 F-C / 2 Flex 10-man lineup")

    # Build baseline / opponent category draws (n_draws, 8)
    if by_player:
        pool_stack = np.stack(list(by_player.values()), axis=0)  # (P, D, 10)
        # League-median reference 10-man lineup
        median_player = np.median(pool_stack, axis=0) * 10.0  # (D, 10)
        baseline_cats = _to_category_tensor(median_player)
    else:
        baseline_cats = np.zeros((n_draws, 8), dtype=np.float64)

    opp_combos = enumerate_legal_lineups(opponent_roster) if opponent_roster else []
    if opponent_team_id and opp_combos:
        opp_draws = _player_tensor(opponent_roster, by_player, fantrax_to_player, n_draws)
        opp_cats_all, opp_ew, opp_mwp, _ = _evaluate_lineups(opp_combos, opp_draws, baseline_cats)
        opp_best_idx = int(np.lexsort((opp_mwp, opp_ew))[-1])
        opp_cats = opp_cats_all[opp_best_idx]
    else:
        opp_cats = baseline_cats

    cats_all, ew_all, mwp_all, cwp_all = _evaluate_lineups(roster_combos, roster_draws, opp_cats)
    best_idx = int(np.lexsort((mwp_all, ew_all))[-1])
    best_combo = roster_combos[best_idx]
    best_ids = [roster[i]["playerId"] for i in best_combo]
    best_slots = assign_lineup_slots([(roster[i]["playerId"], _normalize_groups(roster[i].get("eligibleGroups"))) for i in best_combo])
    best_lineup = {
        **_format_metrics(best_ids, ew_all[best_idx], mwp_all[best_idx], cwp_all[best_idx]),
        "slots": best_slots,
    }

    started_indices = tuple(i for i, p in enumerate(roster) if p.get("currentlyStarted"))
    if len(started_indices) == 10 and started_indices in set(roster_combos):
        cur_idx = roster_combos.index(started_indices)
    else:
        # Fallback: legal lineup with maximal overlap with currentlyStarted (or best lineup)
        started_set = set(started_indices)
        if started_set:
            cur_idx = max(range(len(roster_combos)), key=lambda m: (len(started_set.intersection(roster_combos[m])), ew_all[m]))
        else:
            cur_idx = best_idx
    cur_ids = [roster[i]["playerId"] for i in roster_combos[cur_idx]]
    current_lineup = _format_metrics(cur_ids, ew_all[cur_idx], mwp_all[cur_idx], cwp_all[cur_idx])

    # Evaluate add/drop pairs
    add_drops = []
    if free_agents:
        fa_draws = _player_tensor(free_agents, by_player, fantrax_to_player, n_draws)
        roster_groups = [_normalize_groups(p.get("eligibleGroups")) for p in roster]
        nine_combos = list(itertools.combinations(range(len(roster)), 9))
        for fa_idx, fa in enumerate(free_agents):
            fa_group = _normalize_groups(fa.get("eligibleGroups"))
            # Precompute which 9-player subsets are legal with fa
            valid_nine = [c for c in nine_combos if is_legal_lineup_groups([*[roster_groups[i] for i in c], fa_group])]
            if valid_nine:
                # Score all valid 9-player subsets + fa once!
                aug_draws = np.concatenate([roster_draws, fa_draws[fa_idx:fa_idx + 1]], axis=0)
                fa_pos = len(roster)
                aug_combos = [(*c, fa_pos) for c in valid_nine]
                _, aug_ew, aug_mwp, _ = _evaluate_lineups(aug_combos, aug_draws, opp_cats)
            else:
                aug_ew = np.empty(0)
                aug_mwp = np.empty(0)
            for drop_idx, drop_p in enumerate(roster):
                # Best lineup without drop_idx among existing roster
                best_without_drop = None
                for m, combo in enumerate(roster_combos):
                    if drop_idx not in combo:
                        cand = (float(ew_all[m]), float(mwp_all[m]), [roster[i]["playerId"] for i in combo])
                        if best_without_drop is None or cand[:2] > best_without_drop[:2]:
                            best_without_drop = cand
                # Best lineup with fa and without drop_idx
                best_with_fa = None
                for k, c in enumerate(valid_nine):
                    if drop_idx not in c:
                        cand = (float(aug_ew[k]), float(aug_mwp[k]), [*[roster[i]["playerId"] for i in c], fa["playerId"]])
                        if best_with_fa is None or cand[:2] > best_with_fa[:2]:
                            best_with_fa = cand
                best_pair = None
                for cand in (best_without_drop, best_with_fa):
                    if cand is not None and (best_pair is None or cand[:2] > best_pair[:2]):
                        best_pair = cand
                if best_pair is None:
                    continue
                new_ew, new_mwp, new_ids = best_pair
                add_drops.append({
                    "addPlayerId": fa["playerId"],
                    "dropPlayerId": drop_p["playerId"],
                    "deltaExpectedCategoryWins": new_ew - float(ew_all[best_idx]),
                    "expectedCategoryWins": new_ew,
                    "matchupWinProbability": new_mwp,
                    "bestLineupPlayerIds": new_ids,
                })
        add_drops.sort(key=lambda r: (r["deltaExpectedCategoryWins"], r["matchupWinProbability"]), reverse=True)
        add_drops = add_drops[:max_add_drops]

    return {
        "periodId": period_id,
        "teamId": team_id,
        "opponentTeamId": opponent_team_id,
        "categories": CATEGORIES,
        "currentLineup": current_lineup,
        "bestLineup": best_lineup,
        "addDropRecommendations": add_drops,
    }
