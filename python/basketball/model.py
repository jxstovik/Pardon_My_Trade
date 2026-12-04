"""Game-level Bayesian basketball model. All estimation uses a frozen as-of bundle.

Historical observations enter the likelihood once. Daily fitting starts from the
same generative priors, never from yesterday's posterior plus repeated games.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
from pathlib import Path

import numpy as np

VERSION = "basketball-state-space-v2-compact-posterior"
RATE_KEYS = ["twoAttempted", "threeAttempted", "FTA", "REB", "AST", "ST", "BLK"]
STAT_KEYS = ["PTS", "REB", "AST", "ST", "BLK", "3PTM", "FGM", "FGA", "FTM", "FTA"]


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def latest(rows, keys):
    result = {}
    for row in rows:
        key = tuple(row[k] for k in keys)
        if key not in result or timestamp(row["observedAt"]) > timestamp(result[key]["observedAt"]):
            result[key] = row
        elif row["observedAt"] == result[key]["observedAt"] and row != result[key]:
            raise ValueError("Conflicting observation versions")
    return sorted(result.values(), key=lambda r: tuple(str(r[k]) for k in keys))


def prepare(bundle, cutoff):
    """Defense in depth for direct Python callers and historical replay."""
    limit = timestamp(cutoff)
    sources = {s["id"]: s for s in bundle["sources"] if timestamp(s["observedAt"]) <= limit}
    games = {g["id"]: g for g in bundle["games"] if timestamp(g["observedAt"]) <= limit and g["sourceId"] in sources}
    observations = latest([r for r in bundle["observations"]
                           if timestamp(r["observedAt"]) <= limit and r["sourceId"] in sources
                           and r["gameId"] in games and games[r["gameId"]]["status"] == "final"
                           and timestamp(games[r["gameId"]]["startAt"]) < limit], ["gameId", "playerId"])
    teams = latest([r for r in bundle["teamObservations"]
                    if timestamp(r["observedAt"]) <= limit and r["sourceId"] in sources
                    and r["gameId"] in games and games[r["gameId"]]["status"] == "final"
                    and timestamp(games[r["gameId"]]["startAt"]) < limit], ["gameId", "teamId"])
    players = sorted(bundle["players"], key=lambda p: p["id"])
    if len({p["id"] for p in players}) != len(players):
        raise ValueError("Duplicate player identity")
    for row in observations:
        stats = row["stats"]
        if (row["minutes"] < 0 or any(not math.isfinite(v) or v < 0 or int(v) != v for v in stats.values())
                or stats["FGM"] > stats["FGA"] or stats["FTM"] > stats["FTA"]
                or stats["3PTM"] > row["threeAttempted"] or row["threeAttempted"] > stats["FGA"]
                or stats["PTS"] != 2 * stats["FGM"] + stats["3PTM"] + stats["FTM"]):
            raise ValueError("Incoherent game observation")
        if not row["participated"] and (row["minutes"] or any(stats.values())):
            raise ValueError("DNP is not a missing box score")
    return players, games, observations, teams


def dependency_versions():
    from importlib.metadata import version
    return {key:version(key) for key in ["pymc","numpy","scipy","pytensor","arviz"]}


def fit(bundle, cutoff, recipe):
    import pymc as pm
    import pytensor.tensor as pt
    import time
    started=time.monotonic()
    print("model: preparing cutoff-eligible observations",flush=True)

    players, games, all_rows, team_rows = prepare(bundle, cutoff)
    rows = [r for r in all_rows if r["participated"] and r["minutes"] > 0]
    if not rows:
        raise ValueError("No finalized, positive-minute observations before cutoff")
    player_index = {p["id"]: i for i, p in enumerate(players)}
    if any(r["playerId"] not in player_index for r in rows):
        raise ValueError("Observation lacks stable player identity")
    # Team-season context prevents a transfer or new roster inheriting another team's role.
    team_keys = sorted({(g["season"], t) for g in games.values() for t in [g["homeTeamId"], g["awayTeamId"]]})
    ti = {key: i for i, key in enumerate(team_keys)}
    position_index = {key: i for i, key in enumerate(["G", "F", "C", "unknown"])}
    positions = np.array([position_index[p["position"]] for p in players])
    # One state per player/week/school stint, including a forecast state at the cutoff.
    week = lambda at: int(timestamp(at) // (7 * 86400))
    state_keys = {(r["playerId"], week(games[r["gameId"]]["startAt"]), r["teamId"]) for r in rows}
    target_set = {p["id"] for p in players if p["eligible"] and p["fantraxId"] is not None and p["ownership"] != "context"}
    active_teams = {p["teamId"] for p in players if p["id"] in target_set and not p["teamId"].startswith("inactive:")}
    current_players = [
        p for p in players
        if not p["teamId"].startswith("inactive:")
        and (not active_teams or p["id"] in target_set or p["teamId"] in active_teams)
    ]
    if not current_players:
        current_players = [p for p in players if not p["teamId"].startswith("inactive:")]
    if not current_players:
        current_players = list(players)
    for p in current_players:
        state_keys.add((p["id"], week(cutoff), p["teamId"]))
    states = sorted(state_keys)
    si = {key: i for i, key in enumerate(states)}
    current_keys=[(p["id"],week(cutoff),p["teamId"]) for p in current_players]
    current_indices=np.array([si[key] for key in current_keys])
    if recipe["inference"]=="nuts" and len(states)*11*recipe["draws"]*16>1024**3:
        raise ValueError("NUTS reference requires a bounded historical scope; full latent trace would exceed 1 GiB")
    state_player = np.array([player_index[s[0]] for s in states])
    first_state = {}
    starts_list = []
    for i, key in enumerate(states):
        first_state.setdefault(key[0], i)
        starts_list.append(first_state[key[0]])
    starts = np.array(starts_list)
    gaps = np.array([1 if i == starts[i] else max(1, states[i][1] - states[i-1][1]) for i in range(len(states))])
    # New school affects minutes through a distinct team/stint context, not a rate reset.
    stints = sorted({(s[0], s[2]) for s in states})
    stint_index = {key: i for i, key in enumerate(stints)}
    obs_state = np.array([si[(r["playerId"], week(games[r["gameId"]]["startAt"]), r["teamId"])] for r in rows])
    obs_stint = np.array([stint_index[(r["playerId"], r["teamId"])] for r in rows])
    own = np.array([ti[(games[r["gameId"]]["season"], r["teamId"])] for r in rows])
    opp = np.array([ti[(games[r["gameId"]]["season"], r["opponentId"])] for r in rows])
    home = np.array([0 if games[r["gameId"]]["neutral"] else (1 if games[r["gameId"]]["homeTeamId"] == r["teamId"] else -1) for r in rows])
    minutes = np.array([r["minutes"] for r in rows])
    duration = np.array([games[r["gameId"]]["durationMinutes"] for r in rows])
    counts = np.array([[r["stats"]["FGA"]-r["threeAttempted"], r["threeAttempted"], r["stats"]["FTA"],
                        *[r["stats"][k] for k in ["REB", "AST", "ST", "BLK"]]] for r in rows], dtype="int64")
    made = np.array([[r["stats"]["FGM"]-r["stats"]["3PTM"], r["stats"]["3PTM"], r["stats"]["FTM"]] for r in rows], dtype="int64")
    if max(int(counts.max()),int(made.max()))>np.iinfo(np.int32).max:
        raise ValueError("Game count exceeds supported exact inference integer range")
    # Match this pinned PyMC version's observed integer dtype before Minibatch.
    # Casting a symbolic minibatch afterwards hides the recognized data boundary.
    counts=counts.astype("int32");made=made.astype("int32")
    team_lookup = {(r["gameId"], r["teamId"]): r for r in team_rows}
    pace = np.array([team_lookup.get((r["gameId"], r["teamId"]), {}).get("possessions", 70 * games[r["gameId"]]["durationMinutes"] / 40)
                     / (games[r["gameId"]]["durationMinutes"] / 40) for r in rows])
    # Weak centers set units only. Their scales and update sensitivity are versioned research parameters.
    centers = np.array([0., *np.log([.22, .14, .12, .20, .11, .035, .025]), 0., -.5, .9])
    print(f"model: {len(rows)} played rows, {len(players)} players, {len(states)} latent states",flush=True)
    with pm.Model() as model:
        observed_fraction = np.clip(minutes / duration, .005, .995)
        observed_minutes=np.log(observed_fraction/(1-observed_fraction))
        exposure=minutes*pace/70
        batch_size=recipe.get("minibatchSize",4096)
        minibatched=recipe["inference"]=="advi" and len(rows)>batch_size
        if minibatched:
            obs_state,obs_stint,own,opp,home,exposure,counts,made,observed_minutes=pm.Minibatch(
                obs_state,obs_stint,own,opp,home,exposure,counts,made,observed_minutes,batch_size=batch_size)
            from pymc.pytensorf import find_rng_nodes,reseed_rngs
            reseed_rngs(find_rng_nodes([obs_state,counts]),recipe["seed"])
        cohort = pm.Normal("cohort", mu=centers, sigma=1.5, shape=(4, 11))
        player_sd = pm.HalfNormal("player_sd", recipe["priorScale"], shape=11)
        ability = pm.Normal("ability", mu=cohort[positions], sigma=player_sd, shape=(len(players), 11))
        state_sd = pm.HalfNormal("state_sd", recipe["stateScale"], shape=11)
        innovation = pm.Normal("innovation", 0, 1, shape=(len(states), 11)) * state_sd * np.sqrt(gaps[:, None])
        cumulative = pt.cumsum(innovation, axis=0)
        before = pt.concatenate([pt.zeros((1, 11)), cumulative[:-1]], axis=0)[starts]
        state = pm.Deterministic("state", ability[state_player] + cumulative - before)
        stint_minutes = pm.Normal("stint_minutes", 0, .7, shape=len(stints))
        home_effect = pm.Normal("home_effect", 0, .15, shape=11)
        attack_raw = pm.Normal("attack_raw", 0, .2, shape=(len(team_keys), 7))
        attack = pm.Deterministic("attack", attack_raw - pt.mean(attack_raw, axis=0))
        defense_raw = pm.Normal("defense_raw", 0, .2, shape=(len(team_keys), 10))
        defense = pm.Deterministic("defense", (defense_raw - pt.mean(defense_raw, axis=0)) * int(recipe["opponentAdjustment"]))
        minute_sd = pm.HalfNormal("minute_sd", .5)
        minute_eta = state[obs_state, 0] + stint_minutes[obs_stint] + home[:, None][:, 0] * home_effect[0]
        pm.Normal("minutes_observed", minute_eta, minute_sd,observed=observed_minutes,
                  total_size=len(rows) if minibatched else None)
        alpha = pm.HalfNormal("alpha", 10, shape=7)
        rate_eta = state[obs_state, 1:8] + attack[own] + defense[opp, :7] + home[:, None] * home_effect[1:8]
        pm.NegativeBinomial("counts", mu=exposure[:, None] * pt.exp(pt.clip(rate_eta, -12, 5)), alpha=alpha, observed=counts,total_size=(len(rows),None) if minibatched else None)
        # Opponent defense affects 2P/3P accuracy; free-throw accuracy is player-driven.
        shoot_defense = defense[opp, 7:10] * np.array([1, 1, 0])
        shot_eta = state[obs_state, 8:11] + shoot_defense + home[:, None] * home_effect[8:11]
        pm.Binomial("makes", n=counts[:, :3], logit_p=shot_eta, observed=made,total_size=(len(rows),None) if minibatched else None)
        pace_center = pm.Normal("pace_center", math.log(70), .3)
        pace_team_raw = pm.Normal("pace_team_raw", 0, .15, shape=len(team_keys))
        pace_team = pm.Deterministic("pace_team", pace_team_raw - pt.mean(pace_team_raw))
        pace_sd = pm.HalfNormal("pace_sd", .15)
        final_games = [g for g in games.values() if g["status"] == "final" and timestamp(g["startAt"]) < timestamp(cutoff)]
        overtime_count = sum(g["durationMinutes"] > 40 for g in final_games)
        overtime_probability = pm.Beta("overtime_probability", 1+overtime_count, 1+len(final_games)-overtime_count)
        extra_periods = sum(max(0, (g["durationMinutes"]-40)/5-1) for g in final_games)
        overtime_stop = pm.Beta("overtime_stop", 1+overtime_count, 1+extra_periods)
        if team_rows:
            pace_own = [ti[(games[r["gameId"]]["season"], r["teamId"])] for r in team_rows]
            pace_opp = [ti[(games[r["gameId"]]["season"], r["opponentId"])] for r in team_rows]
            pm.Normal("pace_observed", pace_center + pace_team[pace_own] + pace_team[pace_opp], pace_sd,
                      observed=np.log([r["possessions"] * 40 / r["durationMinutes"] for r in team_rows]))
        if recipe["inference"] == "nuts":
            posterior = pm.sample(draws=recipe["draws"], tune=recipe["nutsTune"], chains=2, cores=1,
                                  random_seed=recipe["seed"], progressbar=False, target_accept=.9)
            import arviz as az
            rhat = np.asarray(az.rhat(posterior, var_names=["state"])["state"])
            ess = np.asarray(az.ess(posterior, var_names=["state"])["state"])
            diagnostics = {"method": "nuts", "divergences": int(posterior.sample_stats.diverging.sum()),
                           "maxRhat":float(np.nanmax(rhat)) if np.any(np.isfinite(rhat)) else None,
                           "minEffectiveSamples":float(np.nanmin(ess)) if np.any(np.isfinite(ess)) else None}
        else:
            def progress(approx,losses,iteration):
                if iteration in [1,10,100] or iteration%1000==0:
                    print(f"model: ADVI iteration {iteration}; elapsed {time.monotonic()-started:.1f}s",flush=True)
            print(f"model: compiling ADVI; likelihood batch {batch_size if minibatched else len(rows)}",flush=True)
            approximation = pm.fit(n=recipe["iterations"], random_seed=recipe["seed"], method="advi",
                                   obj_optimizer=pm.adam(learning_rate=recipe["learningRate"]), progressbar=False,callbacks=[progress])
            losses = np.asarray(approximation.hist)
            if not np.all(np.isfinite(losses)):
                raise ValueError("Nonfinite variational objective")
            # Sample only predictive state and global parameters, one joint draw at a time.
            # Sampling every historical innovation into an InferenceData trace scales to tens of GB.
            print("model: drawing compact joint posterior",flush=True)
            from pymc.pytensorf import compile as compile_posterior
            keys=["state","stint_minutes","home_effect","attack","defense","alpha","minute_sd","state_sd","pace_center","pace_team","pace_sd","overtime_probability","overtime_stop"]
            nodes=[model["state"][current_indices]]+[model[key] for key in keys[1:]]
            sample_fn=compile_posterior([],approximation.sample_node(nodes),random_seed=recipe["seed"])
            arrays={}
            for i in range(recipe["draws"]):
                values=sample_fn()
                for key,value in zip(keys,values,strict=True):
                    if key not in arrays:arrays[key]=np.empty((recipe["draws"],*np.shape(value)),dtype="float32")
                    arrays[key][i]=value
            loss_window = max(1, min(100, len(losses) // 2))
            diagnostics = {"method": "advi", "iterations": len(losses), "initialLoss": float(np.mean(losses[:loss_window])),
                           "finalLoss": float(np.mean(losses[-loss_window:])), "calibrated": False,
                           "likelihoodBatchSize":batch_size if minibatched else len(rows),"likelihoodScaling":"full dataset total_size; no history truncation"}
    def samples(key):
        values = posterior.posterior[key]
        return values.stack(sample=("chain", "draw")).transpose("sample", ...).values
    if recipe["inference"]=="nuts":
        arrays = {key: samples(key) for key in ["state", "stint_minutes", "home_effect", "attack", "defense", "alpha", "minute_sd", "state_sd", "pace_center", "pace_team", "pace_sd", "overtime_probability", "overtime_stop"]}
        arrays["state"]=arrays["state"][:,current_indices,:]
        arrays = {k: v[:recipe["draws"]] for k, v in arrays.items()}
    from collections import Counter
    row_counts=Counter(r["playerId"] for r in rows)
    counts_by_player = {p["id"]: row_counts[p["id"]] for p in players}
    missing_pace = sum((r["gameId"], r["teamId"]) not in team_lookup for r in rows)
    meta = {"schemaVersion": 1, "engineVersion": VERSION, "cutoff": cutoff, "dependencies": dependency_versions(), "recipe": recipe, "diagnostics": diagnostics,
            "players": players, "states": [list(s) for s in current_keys], "trainingStateCount":len(states), "posteriorStorage":"current-state-and-globals; ADVI float32 storage", "stints": [list(s) for s in stints],
            "teamKeys": [list(s) for s in team_keys], "trainingRows": len(rows), "observationCounts": counts_by_player,
            "missingPaceRows": missing_pace, "allObservations": len(all_rows), "approvalState": "experimental",
            "limitations": ["Variational uncertainty requires calibration against historical sampling fits and outcomes.",
                             "Participation forecasts are conditional on playing; unknown availability is not clearance.",
                             "Research priors/hyperparameters are versioned, not claimed tuned or approved."]}
    return meta, arrays


def sigmoid(x):
    return 1 / (1 + np.exp(-np.clip(x, -30, 30)))


def summaries(values):
    result = {}
    for key, v in values.items():
        v = np.asarray(v, dtype=float)
        valid = v[np.isfinite(v)]
        if not len(valid):
            result[key] = {"mean": None, "median": None, "intervals": {str(c): [None, None] for c in [50, 80, 95]}, "definedDraws": 0}
            continue
        result[key] = {"mean": float(np.mean(valid)), "median": float(np.median(valid)),
                       "intervals": {str(c): np.quantile(valid, [(1-c/100)/2, (1+c/100)/2]).tolist() for c in [50, 80, 95]},
                       "definedDraws": len(valid)}
    return result


def stat_draws(counts, makes):
    two, three, free = makes.T
    return {"PTS": 2*two+3*three+free, "REB": counts[:,3], "AST": counts[:,4], "ST": counts[:,5], "BLK": counts[:,6],
            "3PTM": three, "FGM": two+three, "FGA": counts[:,0]+counts[:,1], "FTM": free, "FTA": counts[:,2]}


def add_percentages(values):
    result = dict(values)
    for key, made, attempted in [("FG%", "FGM", "FGA"), ("FT%", "FTM", "FTA")]:
        result[key] = np.divide(values[made], values[attempted], out=np.full(len(values[made]), np.nan), where=values[attempted] > 0)
    return result


def predict(bundle, meta, arrays, cutoff, seed):
    if timestamp(cutoff) < timestamp(meta["cutoff"]):
        raise ValueError("Prediction cutoff precedes trained model")
    players, games, observations, _ = prepare(bundle, cutoff)
    if players != meta["players"]:
        raise ValueError("Changed player/status universe requires a model refresh")
    rng = np.random.default_rng(seed)
    n = len(arrays["alpha"])
    pi = {p["id"]: i for i, p in enumerate(players)}
    si = {tuple(s): i for i, s in enumerate(meta["states"])}
    stints = {tuple(s): i for i, s in enumerate(meta["stints"])}
    ti = {tuple(s): i for i, s in enumerate(meta["teamKeys"])}
    week = lambda at: int(timestamp(at) // (7 * 86400))
    target = [p for p in players if p["eligible"] and p["fantraxId"] is not None and p["ownership"] != "context"]
    rows, raw, allocations = [], {}, []
    future_states = {}
    from collections import defaultdict
    rosters=defaultdict(list)
    for player in players:rosters[player["teamId"]].append(player)
    team_minutes=defaultdict(lambda:defaultdict(float))
    player_played_games=defaultdict(int)
    for observation in observations:
        team_minutes[observation["teamId"]][observation["gameId"]]+=observation["minutes"]
        if observation["participated"] and observation["minutes"]>0:
            player_played_games[(observation["playerId"],observation["teamId"],games[observation["gameId"]]["season"])]+=1
    team_played_games=defaultdict(int)
    for g in games.values():
        if g["status"]=="final" and timestamp(g["startAt"])<timestamp(cutoff):
            team_played_games[(g["homeTeamId"],g["season"])]+=1
            team_played_games[(g["awayTeamId"],g["season"])]+=1
    residual_by_team={}
    for team,totals in team_minutes.items():
        recent=sorted(totals,key=lambda gid:games[gid]["startAt"])[-5:]
        residual_by_team[team]=float(np.mean([max(0,1-totals[gid]/(5*games[gid]["durationMinutes"])) for gid in recent]))
    target_ids={p["id"] for p in target}
    horizon_end=timestamp(cutoff)+meta["recipe"].get("forecastDays",14)*86400
    for game in sorted(games.values(), key=lambda g: (g["startAt"], g["id"])):
        if game["status"] != "scheduled" or not timestamp(cutoff)<timestamp(game["startAt"])<=horizon_end:
            continue
        season = game["season"]
        own_idx, opp_idx = ti[(season, game["homeTeamId"])], ti[(season, game["awayTeamId"])]
        logpace = arrays["pace_center"] + arrays["pace_team"][:,own_idx] + arrays["pace_team"][:,opp_idx]
        pace = np.exp(logpace + rng.normal(size=n) * arrays["pace_sd"])
        overtime = rng.binomial(1, arrays["overtime_probability"])
        duration = 40 + 5*overtime*rng.geometric(np.clip(arrays["overtime_stop"], .01, 1))
        duration = np.minimum(duration, 100)
        for team in [game["homeTeamId"], game["awayTeamId"]]:
            roster = rosters[team]
            if not roster or not any(p["id"] in target_ids for p in roster):
                continue
            opponent = game["awayTeamId"] if team == game["homeTeamId"] else game["homeTeamId"]
            own_idx, opp_idx = ti[(season,team)], ti[(season,opponent)]
            home = 0 if game["neutral"] else (1 if team == game["homeTeamId"] else -1)
            team_gp = team_played_games.get((team, season), 0)
            latent, minute_weights, part_info = {}, [], {}
            for p in roster:
                base = arrays["state"][:,si[(p["id"],week(meta["cutoff"]),p["teamId"])],:]
                previous_state,previous_horizon = future_states.get(p["id"],(base,0))
                state = previous_state.copy()
                horizon = max(0, (timestamp(game["startAt"])-timestamp(meta["cutoff"]))/604800)
                state += rng.normal(size=state.shape) * arrays["state_sd"] * math.sqrt(max(0,horizon-previous_horizon))
                future_states[p["id"]] = (state,horizon)
                eta = state[:,0] + arrays["stint_minutes"][:,stints[(p["id"],team)]] + home*arrays["home_effect"][:,0]
                raw_mins = duration*sigmoid(eta+rng.normal(size=n)*arrays["minute_sd"])
                status_fresh = p["statusObservedAt"] is not None and timestamp(cutoff)-timestamp(p["statusObservedAt"]) <= 86400
                player_gp = min(team_gp, player_played_games.get((p["id"], team, season), 0))
                if p["availability"] == "out" and (status_fresh or p["statusObservedAt"] is None):
                    participates = np.zeros(n, dtype=bool)
                    mean_part_prob = 0.0
                else:
                    # Beta(0.25, 0.25) prior updated by current-season appearances avoids 0-GP bench players compressing starters.
                    a_prior = 0.25 + player_gp
                    b_prior = 0.25 + max(0, team_gp - player_gp)
                    part_prob = rng.beta(a_prior, b_prior, size=n)
                    participates = rng.random(n) < part_prob
                    mean_part_prob = float(a_prior / (a_prior + b_prior))
                mins = np.where(participates, raw_mins, 0.0)
                latent[p["id"]] = state
                minute_weights.append(mins)
                part_info[p["id"]] = (player_gp, team_gp, mean_part_prob, float(participates.mean()))
            minutes = np.stack(minute_weights, axis=1)
            # Unmapped rotation remains a real budget, rather than giving known players all 200 minutes.
            residual_fraction=residual_by_team.get(team,.5)
            # Preserve predicted minutes when budget is underfilled; residual absorbs the rest.
            budget = 5*duration*(1-residual_fraction)
            scale = np.minimum(1, np.divide(budget, minutes.sum(axis=1), out=np.ones(n), where=minutes.sum(axis=1)>0))
            minutes *= scale[:,None]
            allocations.append({"gameId":game["id"],"teamId":team,"maxAllocatedMinutes":float(minutes.sum(axis=1).max()),
                                "budgetMaximum":float((5*duration).max()),"maxBudgetExcess":float((minutes.sum(axis=1)-5*duration).max()),
                                "residualRotationFraction":residual_fraction,
                                "meanActiveParticipants":float(sum(part_info[p["id"]][3] for p in roster))})
            for j, p in enumerate(roster):
                if p["id"] not in target_ids:
                    continue
                state = latent[p["id"]]
                rates = state[:,1:8]+arrays["attack"][:,own_idx,:]+arrays["defense"][:,opp_idx,:7]+home*arrays["home_effect"][:,1:8]
                mu = minutes[:,j,None]*pace[:,None]/70*np.exp(np.clip(rates,-12,5))
                alpha = np.maximum(arrays["alpha"],1e-6)
                counts = rng.negative_binomial(alpha, alpha/(alpha+mu))
                shoot = state[:,8:11]+arrays["defense"][:,opp_idx,7:10]*np.array([1,1,0])+home*arrays["home_effect"][:,8:11]
                makes = rng.binomial(counts[:,:3],sigmoid(shoot))
                values = stat_draws(counts,makes)
                values["MIN"] = minutes[:,j]
                key = (p["id"],game["id"])
                raw[key] = values
                flags = ["participation-modeled"]
                if not meta["observationCounts"].get(p["id"]): flags.append("cold-start")
                player_gp, t_gp, mean_part_prob, _ = part_info[p["id"]]
                if t_gp > 0 and player_gp == 0: flags.append("zero-current-gp")
                if mean_part_prob < 0.25: flags.append("low-participation-prob")
                status_fresh = p["statusObservedAt"] is not None and timestamp(cutoff)-timestamp(p["statusObservedAt"]) <= 86400
                if not status_fresh or p["availability"] == "unknown": flags.append("availability-unknown-or-stale")
                if residual_fraction: flags.append("partial-team-rotation")
                rows.append({"playerId":p["id"],"fantraxId":p["fantraxId"],"name":p["name"],"teamId":team,
                             "gameId":game["id"],"opponentId":opponent,"startAt":game["startAt"],"periodId":game["periodId"],
                             "conditionalOnPlaying":not (p["availability"]=="out" and status_fresh),"participationProbability":None,
                             "flags":flags,"statistics":summaries(add_percentages(values)),
                             "absenceScenario":{k:0 for k in ["MIN",*STAT_KEYS]}})
    weekly = []
    for period in bundle["periods"]:
        for p in target:
            selected = [r for r in rows if r["playerId"] == p["id"] and r["periodId"] == period["id"]]
            if not selected:
                continue
            values = {k:sum((raw[(p["id"],r["gameId"])][k] for r in selected),np.zeros(n)) for k in ["MIN",*STAT_KEYS]}
            weekly.append({"playerId":p["id"],"fantraxId":p["fantraxId"],"name":p["name"],"periodId":period["id"],
                           "gameIds":[r["gameId"] for r in selected],"countingRulesVerified":period["countingRulesVerified"],
                           "kind":"remaining-scheduled-games-conditional", "statistics":summaries(add_percentages(values))})
    covered = {r["playerId"] for r in rows}
    return {"schemaVersion":1,"engineVersion":VERSION,"leagueId":bundle["leagueId"],"season":bundle["season"],
            "cutoff":cutoff,"trainingCutoff":meta["cutoff"],"seed":seed,"approvalState":"experimental",
            "poolComplete":bundle["poolComplete"],"coverageNotes":bundle["coverageNotes"],"players":rows,"weekly":weekly,
            "rotationDiagnostics":allocations,"unforecasted":[{"playerId":p["id"],"fantraxId":p["fantraxId"],"reason":"no identified upcoming scheduled game"} for p in target if p["id"] not in covered],
            "limitations":meta["limitations"]+["Weekly totals cover explicitly assigned remaining scheduled games; missing schedules are not zero games.",
                                                    "Future overtime frequency and duration are uncertain, pooled from completed games; simulation is capped at 100 minutes."]}, raw


def save_fit(directory, meta, arrays):
    directory = Path(directory)
    np.savez_compressed(directory / "posterior.npz", **arrays)
    meta["posteriorSha256"] = hashlib.sha256((directory / "posterior.npz").read_bytes()).hexdigest()
    (directory / "model.json").write_text(json.dumps(meta, allow_nan=False, indent=2)+"\n")


def load_fit(directory):
    directory = Path(directory)
    meta = json.loads((directory / "model.json").read_text())
    if hashlib.sha256((directory / "posterior.npz").read_bytes()).hexdigest() != meta["posteriorSha256"]:
        raise ValueError("Posterior artifact hash mismatch")
    with np.load(directory / "posterior.npz", allow_pickle=False) as saved:
        return meta, {k:saved[k] for k in saved.files}
