"""Rolling-origin evaluation. Actual game minutes/roles never enter forecasts."""
from copy import deepcopy
from datetime import datetime, timezone
import numpy as np
from model import STAT_KEYS, fit, latest, predict, prepare, stat_draws, timestamp


def crps(draws, actual):
    x = np.sort(np.asarray(draws))
    n = len(x)
    return float(np.abs(x-actual).mean() - np.sum((2*np.arange(1,n+1)-n-1)*x)/(n*n))


def metrics(cases):
    output = {}
    for stat in ["MIN", *STAT_KEYS]:
        pairs = [(c["draws"][stat], c["actual"][stat]) for c in cases]
        if not pairs: continue
        errors = [float(np.mean(x))-y for x,y in pairs]
        output[stat] = {"n":len(pairs),"mae":float(np.mean(np.abs(errors))),"rmse":float(np.sqrt(np.mean(np.square(errors)))),
                        "bias":float(np.mean(errors)),"crps":float(np.mean([crps(x,y) for x,y in pairs])),
                        "intervals":{str(level):{
                            "coverage":float(np.mean([np.quantile(x,(1-level/100)/2)<=y<=np.quantile(x,(1+level/100)/2) for x,y in pairs])),
                            "meanWidth":float(np.mean([np.quantile(x,(1+level/100)/2)-np.quantile(x,(1-level/100)/2) for x,y in pairs]))}
                            for level in [50,80,95]}}
    return output


def replay_bundle(bundle, cutoff, horizon_end, reconstruct_history=False):
    value = deepcopy(bundle)
    # Historical status cannot be inferred from today's news or today's school.
    finals = {g["id"]:g for g in value["games"]}
    available = [r for r in value["observations"] if reconstruct_history or timestamp(r["observedAt"])<=timestamp(cutoff)]
    past = [r for r in latest(available,["gameId","playerId"])
            if timestamp(finals[r["gameId"]]["startAt"])<timestamp(cutoff)]
    for p in value["players"]:
        p["availability"],p["statusObservedAt"] = "unknown",None
        stints = sorted([r for r in past if r["playerId"]==p["id"]],key=lambda r:finals[r["gameId"]]["startAt"])
        if stints: p["teamId"] = stints[-1]["teamId"]
    # A reconstructed schedule is explicitly retrospective; do not fabricate historical observation times.
    schedule_source = {"id":"retrospective-schedule","provider":"fixture","url":"https://example.invalid/retrospective-schedule",
                       "observedAt":cutoff,"sha256":"0"*64,"license":"Retrospective reconstruction; historical availability unverified"}
    value["sources"].append(schedule_source)
    if reconstruct_history:
        for row in past:
            row["originalObservedAt"] = row["observedAt"]
            row.update(observedAt=cutoff,sourceId=schedule_source["id"])
        for row in value["teamObservations"]:
            if timestamp(finals[row["gameId"]]["startAt"]) < timestamp(cutoff):
                row["originalObservedAt"] = row["observedAt"]
                row.update(observedAt=cutoff,sourceId=schedule_source["id"])
    for game in value["games"]:
        if reconstruct_history and game["status"]=="final" and timestamp(game["startAt"])<timestamp(cutoff):
            game.update(observedAt=cutoff,sourceId=schedule_source["id"])
        if timestamp(cutoff)<timestamp(game["startAt"])<=timestamp(horizon_end):
            game.update(status="scheduled",durationMinutes=None,observedAt=cutoff,sourceId=schedule_source["id"])
    value["observations"] = past
    value["teamObservations"] = [r for r in value["teamObservations"] if timestamp(r["observedAt"])<=timestamp(cutoff)]
    return value


def baseline_draws(rows, n, rng, kind, current_season, games):
    if kind == "preseason": rows = [r for r in rows if games[r["gameId"]]["season"]<current_season]
    elif kind == "season-to-date": rows = [r for r in rows if games[r["gameId"]]["season"]==current_season]
    if not rows: return None
    mins = np.array([r["minutes"] for r in rows])
    sample_minutes = rng.choice(mins,size=n)
    exposure = max(mins.sum(),1)
    # Explicit bootstrap minutes and overdispersed shooting-volume benchmark.
    counts = np.array([[r["stats"]["FGA"]-r["threeAttempted"],r["threeAttempted"],r["stats"]["FTA"],*[r["stats"][k] for k in ["REB","AST","ST","BLK"]]] for r in rows])
    made = np.array([[r["stats"]["FGM"]-r["stats"]["3PTM"],r["stats"]["3PTM"],r["stats"]["FTM"]] for r in rows])
    simulated = rng.poisson(sample_minutes[:,None]*counts.sum(axis=0)/exposure)
    p = (made.sum(axis=0)+1)/(counts[:,:3].sum(axis=0)+2)
    output = stat_draws(simulated,rng.binomial(simulated[:,:3],p))
    output["MIN"] = sample_minutes
    return output


def evaluate(bundle, recipe, policy):
    if not policy.get("developmentCutoffs") or not policy.get("holdoutCutoffs"):
        raise ValueError("Evaluation requires disjoint development and holdout cutoffs")
    if max(map(timestamp,policy["developmentCutoffs"]))>=min(map(timestamp,policy["holdoutCutoffs"])):
        raise ValueError("Development must precede the untouched holdout")
    if policy["horizonHours"]<=0:
        raise ValueError("Evaluation horizon must be positive")
    games = {g["id"]:g for g in bundle["games"]}
    truth = latest(bundle["observations"],["gameId","playerId"])
    recipes = [{**recipe,**option} for option in policy["candidateParameters"]]
    if not recipes: raise ValueError("At least one preregistered candidate recipe is required")
    def run(cutoffs, configured, ablation=False):
        cases = {key:[] for key in ["candidate","preseason","season-to-date","pooled-minutes-rates"]}
        excluded=[]
        diagnostics=[]
        for cutoff in cutoffs:
            end = datetime.fromtimestamp(timestamp(cutoff)+policy["horizonHours"]*3600,timezone.utc).isoformat()
            replay = replay_bundle(bundle,cutoff,end,policy.get("historicalMode")=="retrospective")
            local_recipe = {**configured,"opponentAdjustment":not ablation and configured["opponentAdjustment"]}
            meta,arrays = fit(replay,cutoff,local_recipe)
            diagnostics.append({"cutoff":cutoff,"inference":meta["diagnostics"]})
            forecast,raw = predict(replay,meta,arrays,cutoff,configured["seed"])
            _,_,past,_ = prepare(replay,cutoff)
            by_id = {p["id"]:p for p in replay["players"]}
            rng = np.random.default_rng(configured["seed"])
            for row in truth:
                game=games[row["gameId"]]
                if not timestamp(cutoff)<timestamp(game["startAt"])<=timestamp(end): continue
                key=(row["playerId"],row["gameId"])
                if key not in raw: excluded.append({"cutoff":cutoff,"playerId":row["playerId"],"gameId":row["gameId"],"reason":"no forecast"});continue
                # Conditional forecasts must be scored on played cases, with DNP coverage reported separately.
                if not row["participated"]:
                    excluded.append({"cutoff":cutoff,"playerId":row["playerId"],"gameId":row["gameId"],"reason":"DNP; conditional model"});continue
                player_rows=[r for r in past if r["playerId"]==row["playerId"] and r["participated"]]
                options={kind:baseline_draws(player_rows,configured["draws"],rng,kind,game["season"],games)
                         for kind in ["preseason","season-to-date","pooled-minutes-rates"]}
                # Identical cases across every benchmark; excluded coverage remains visible.
                if any(v is None for v in options.values()):
                    excluded.append({"cutoff":cutoff,"playerId":row["playerId"],"gameId":row["gameId"],"reason":"benchmark history missing"});continue
                actual={"MIN":row["minutes"],**row["stats"]}
                cohort="sparse-history" if len(player_rows)<5 else "returning"
                if len({r["teamId"] for r in player_rows})>1: cohort="transfer"
                for kind,draws in {"candidate":raw[key],**options}.items():
                    cases[kind].append({"cutoff":cutoff,"playerId":row["playerId"],"gameId":row["gameId"],"draws":draws,"actual":actual,"cohort":cohort})
        return {"diagnostics":diagnostics,"metrics":{k:metrics(v) for k,v in cases.items()},"excluded":excluded,
                "cohorts":{cohort:{k:metrics([c for c in v if c["cohort"]==cohort]) for k,v in cases.items()} for cohort in ["returning","transfer","sparse-history","cold-start"]},
                "caseKeys":[[c["cutoff"],c["playerId"],c["gameId"]] for c in cases["candidate"]]}
    development=[]
    for candidate in recipes:
        result=run(policy["developmentCutoffs"],candidate)
        score=np.mean([v["crps"] for k,v in result["metrics"]["candidate"].items() if k in STAT_KEYS]) if result["caseKeys"] else float("inf")
        development.append((float(score),candidate,result))
    score,selected,dev=min(development,key=lambda x:x[0])
    if not np.isfinite(score): raise ValueError("No shared development cases; evaluation cannot select a model")
    holdout=run(policy["holdoutCutoffs"],selected)
    ablation=run(policy["holdoutCutoffs"],selected,True)
    sampling=None
    if policy.get("samplingCheck"):
        sampling=run(policy["developmentCutoffs"][:1],{**selected,"inference":"nuts"})
    return {"schemaVersion":1,"approvalState":"experimental","promotionDecision":"held-for-human-review",
            "policy":policy,"selectedRecipe":selected,"development":dev,"holdout":holdout,"withoutOpponentAdjustment":ablation,
            "samplingReference":sampling,"selectionMetric":"mean stat CRPS on shared development cases",
            "candidateScores":[{"parameters":c,"score":s} for s,c,_ in development],
            "limitations":["Historical schedules reconstructed from completed games: retrospective statistical study, not proof of executable forecasts.",
                            "No calibrated participation model; DNP cases reported separately.",
                            "Numerical promotion/calibration tolerances require a separately approved evaluation policy."]}
