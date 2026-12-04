import copy
import json
import unittest
from pathlib import Path

import numpy as np
from model import add_percentages, latest, prepare, predict, stat_draws, summaries
from evaluate import crps, replay_bundle

FIXTURE=json.loads(Path("tests/fixtures/basketball-model.json").read_text())


class BasketballModelTests(unittest.TestCase):
    def test_latest_correction_replaces_one_observation(self):
        rows=copy.deepcopy(FIXTURE["observations"])
        correction=copy.deepcopy(rows[0]);correction["observedAt"]="2026-11-15T11:00:00Z";correction["stats"]["AST"]+=1
        rows.append(correction)
        result=latest(rows,["gameId","playerId"])
        self.assertEqual(len(result),48)
        self.assertEqual(next(r for r in result if r["gameId"]==correction["gameId"] and r["playerId"]==correction["playerId"])["stats"]["AST"],correction["stats"]["AST"])

    def test_cutoff_excludes_later_stats_and_corrections(self):
        bundle=copy.deepcopy(FIXTURE)
        row=copy.deepcopy(bundle["observations"][0]);row.update(observedAt="2026-11-15T12:00:00Z",sourceId="schedule")
        row["stats"]["AST"]=999
        bundle["observations"].append(row)
        _,_,early,_=prepare(bundle,"2026-11-10T12:00:00Z")
        self.assertTrue(early)
        self.assertFalse(any(r["stats"]["AST"]==999 for r in early))
        self.assertFalse(any(r["gameId"]=="g3" for r in early))

    def test_replay_does_not_use_actual_minutes_status_or_future_school(self):
        bundle=copy.deepcopy(FIXTURE)
        bundle["players"][0].update(teamId="future-school",availability="out",statusObservedAt="2026-11-15T12:00:00Z")
        replay=replay_bundle(bundle,"2026-11-10T12:00:00Z","2026-11-14T12:00:00Z")
        self.assertEqual(replay["players"][0]["teamId"],"a")
        self.assertIsNone(replay["players"][0]["statusObservedAt"])
        game=next(g for g in replay["games"] if g["id"]=="g3")
        self.assertEqual(game["status"],"scheduled");self.assertIsNone(game["durationMinutes"])
        self.assertFalse(any(r["gameId"]=="g3" for r in replay["observations"]))

    def test_joint_shooting_and_weighted_percentages(self):
        counts=np.array([[10,5,4,7,3,1,2],[0,0,0,1,0,0,0]])
        makes=np.array([[6,2,3],[0,0,0]])
        values=stat_draws(counts,makes)
        np.testing.assert_equal(values["PTS"],2*values["FGM"]+values["3PTM"]+values["FTM"])
        ratios=add_percentages(values)
        self.assertAlmostEqual(ratios["FG%"][0],8/15)
        self.assertTrue(np.isnan(ratios["FG%"][1]))
        report=summaries(ratios)
        self.assertEqual(report["FG%"]["definedDraws"],1)
        self.assertEqual(report["FG%"]["intervals"]["95"],[8/15,8/15])

    def test_crps_exact_small_sample(self):
        self.assertAlmostEqual(crps(np.array([0,2]),1),.5)
        self.assertEqual(crps(np.ones(100),1),0)

    def test_public_csv_import_requires_explicit_fields_and_preserves_bytes_hash(self):
        import csv
        import tempfile
        from public_import import import_public
        crosswalk={k:FIXTURE[k] for k in ["leagueId","season","competition","players","poolComplete","coverageNotes","periods"]}
        crosswalk["gamePeriods"]={}
        game=FIXTURE["games"][0]
        game={k:game[k] for k in ["id","season","startAt","homeTeamId","awayTeamId","neutral","status","durationMinutes"]}
        original=FIXTURE["observations"][0]
        player={**{k:original[k] for k in ["gameId","playerId","teamId","opponentId","minutes","threeAttempted"]},**original["stats"],"name":"Fixture Player 0"}
        team={k:FIXTURE["teamObservations"][0][k] for k in ["gameId","teamId","opponentId","possessions","durationMinutes"]}
        with tempfile.TemporaryDirectory() as directory:
            files={};mapping={}
            for kind,row in [("games",game),("players",player),("teams",team)]:
                path=Path(directory)/f"{kind}.csv"
                with path.open("w",newline="") as handle:
                    writer=csv.DictWriter(handle,fieldnames=list(row));writer.writeheader();writer.writerow(row)
                files[kind]=str(path)
                mapping[kind]={"url":"https://example.invalid/fixture.csv","license":"Synthetic only","fields":{k:k for k in row}}
            bundle=import_public({"crosswalk":crosswalk,"mapping":mapping,"files":files,"observedAt":"2026-11-16T12:00:00Z"})
            self.assertEqual(bundle["observations"][0]["stats"],original["stats"])
            self.assertEqual(len(bundle["sources"]),3)
            mapping["players"]["fields"]["PTS"]="missing"
            with self.assertRaises(KeyError):import_public({"crosswalk":crosswalk,"mapping":mapping,"files":files,"observedAt":"2026-11-16T12:00:00Z"})

    def test_predict_respects_team_budgets_and_coherent_joint_samples(self):
        from model import load_fit
        import os
        path=os.environ.get("PMT_TEST_MODEL_ARTIFACT")
        if not path:self.skipTest("Set PMT_TEST_MODEL_ARTIFACT to test an actual fitted posterior")
        meta,arrays=load_fit(path)
        report,raw=predict(FIXTURE,meta,arrays,meta["cutoff"],731)
        same,same_raw=predict(FIXTURE,meta,arrays,meta["cutoff"],731)
        self.assertEqual(report,same)
        for rotation in report["rotationDiagnostics"]:self.assertLessEqual(rotation["maxBudgetExcess"],1e-8)
        for key,values in raw.items():
            np.testing.assert_equal(values["PTS"],2*values["FGM"]+values["3PTM"]+values["FTM"])
            self.assertTrue(np.all(values["FGM"]<=values["FGA"]))
            np.testing.assert_equal(values["PTS"],same_raw[key]["PTS"])
        for week in report["weekly"]:
            pts=sum((raw[(week["playerId"],game)]["PTS"] for game in week["gameIds"]),np.zeros(len(arrays["alpha"])))
            self.assertAlmostEqual(week["statistics"]["PTS"]["mean"],np.mean(pts))

    def test_predict_participation_prevents_starter_minute_compression(self):
        # 15-player synthetic team: 8 active starters (10/10 GP) + 7 never-played 0-GP players.
        cutoff="2026-11-20T12:00:00Z"
        week_id=int(1795176000//(7*86400)) # matches week(cutoff)
        from model import timestamp
        wk=int(timestamp(cutoff)//(7*86400))
        players=[]
        observations=[]
        games=[]
        for g_idx in range(10):
            gid=f"g{g_idx}"
            start=f"2026-11-{10+g_idx:02d}T00:00:00Z"
            games.append({"id":gid,"season":2027,"startAt":start,"observedAt":cutoff,"sourceId":"s",
                          "homeTeamId":"t1","awayTeamId":"t2","neutral":False,"status":"final","durationMinutes":40,"periodId":None})
        games.append({"id":"g_sched","season":2027,"startAt":"2026-11-21T00:00:00Z","observedAt":cutoff,"sourceId":"s",
                      "homeTeamId":"t1","awayTeamId":"t2","neutral":False,"status":"scheduled","durationMinutes":None,"periodId":"p1"})
        for i in range(15):
            pid=f"p{i}"
            players.append({"id":pid,"fantraxId":f"f{i}","name":f"Player {i}","teamId":"t1","position":"G",
                            "ownership":"rostered","fantasyTeamId":"ft1","availability":"available","statusObservedAt":cutoff,"eligible":True})
            if i<8:
                for g_idx in range(10):
                    observations.append({"gameId":f"g{g_idx}","playerId":pid,"teamId":"t1","opponentId":"t2","sourceId":"s","observedAt":cutoff,
                                         "participated":True,"minutes":25.0,"stats":{"PTS":10,"REB":2,"AST":2,"ST":1,"BLK":0,"3PTM":1,"FGM":4,"FGA":8,"FTM":1,"FTA":1},"threeAttempted":2})
        # Opponent needs at least one player on roster
        players.append({"id":"opp0","fantraxId":None,"name":"Opp 0","teamId":"t2","position":"G",
                        "ownership":"context","fantasyTeamId":None,"availability":"unknown","statusObservedAt":None,"eligible":False})
        bundle={"schemaVersion":1,"leagueId":"l1","season":"2026-27","competition":"NCAAB-men","observedAt":cutoff,"poolComplete":True,"coverageNotes":[],
                "sources":[{"id":"s","provider":"fixture","url":"https://example.invalid","observedAt":cutoff,"sha256":"0"*64,"license":"test"}],
                "players":players,"games":games,"observations":observations,"teamObservations":[],
                "periods":[{"id":"p1","startAt":"2026-11-20T00:00:00Z","endAt":"2026-11-28T00:00:00Z","countingRulesVerified":True}]}
        n_draws=400
        n_states=len(players)
        state=np.zeros((n_draws,n_states,11),dtype="float32")
        # Set minute logit so raw_mins ~ 25 min (sigmoid(0.51)*40 = 25.0) for all 15 players
        state[:,:,0]=0.51
        state[:,:,1:8]=-2.0
        state[:,:,8:11]=0.0
        arrays={"state":state,"stint_minutes":np.zeros((n_draws,n_states),dtype="float32"),
                "home_effect":np.zeros((n_draws,11),dtype="float32"),"attack":np.zeros((n_draws,2,7),dtype="float32"),
                "defense":np.zeros((n_draws,2,10),dtype="float32"),"alpha":np.full((n_draws,7),10.0,dtype="float32"),
                "minute_sd":np.full(n_draws,0.05,dtype="float32"),"state_sd":np.zeros((n_draws,11),dtype="float32"),
                "pace_center":np.full(n_draws,np.log(70.0),dtype="float32"),"pace_team":np.zeros((n_draws,2),dtype="float32"),
                "pace_sd":np.full(n_draws,0.01,dtype="float32"),"overtime_probability":np.zeros(n_draws,dtype="float32"),
                "overtime_stop":np.ones(n_draws,dtype="float32")}
        meta={"cutoff":cutoff,"players":sorted(players,key=lambda p:p["id"]),
              "states":[[p["id"],wk,p["teamId"]] for p in sorted(players,key=lambda p:p["id"])],
              "stints":[[p["id"],p["teamId"]] for p in sorted(players,key=lambda p:p["id"])],
              "teamKeys":[[2027,"t1"],[2027,"t2"]],
              "observationCounts":{f"p{i}":(10 if i<8 else 0) for i in range(15)},
              "recipe":{"forecastDays":14},"limitations":[]}
        report,_=predict(bundle,meta,arrays,cutoff,731)
        by_pid={r["playerId"]:r for r in report["players"]}
        for i in range(8):
            r=by_pid[f"p{i}"]
            self.assertIsNone(r["participationProbability"])
            # Starters should get ~24 min (not compressed by 20-31% to ~17 min)
            self.assertGreater(r["statistics"]["MIN"]["mean"],22.0)
            self.assertNotIn("zero-current-gp",r["flags"])
        for i in range(8,15):
            r=by_pid[f"p{i}"]
            self.assertIsNone(r["participationProbability"])
            self.assertLess(r["statistics"]["MIN"]["mean"],2.0)
            self.assertIn("zero-current-gp",r["flags"])
            self.assertIn("low-participation-prob",r["flags"])

        # Out player gets exactly 0 minutes
        bundle["players"][0]["availability"]="out"
        meta["players"]=sorted(bundle["players"],key=lambda p:p["id"])
        report_out,_=predict(bundle,meta,arrays,cutoff,731)
        out_row=next(r for r in report_out["players"] if r["playerId"]=="p0")
        self.assertEqual(out_row["statistics"]["MIN"]["mean"],0.0)
        self.assertFalse(out_row["conditionalOnPlaying"])

    def test_fit_excludes_inactive_from_current_states_and_nonoverlapping_loss(self):
        from model import fit
        bundle=copy.deepcopy(FIXTURE)
        bundle["players"].append({"id":"inactive:old1","fantraxId":None,"name":"Old Player","teamId":"inactive:old1",
                                  "position":"G","ownership":"context","fantasyTeamId":None,"availability":"unknown",
                                  "statusObservedAt":None,"eligible":False})
        # Also add a context-only team player not on any target team
        bundle["players"].append({"id":"ctx_only","fantraxId":None,"name":"Ctx Only","teamId":"ctx_team",
                                  "position":"G","ownership":"context","fantasyTeamId":None,"availability":"unknown",
                                  "statusObservedAt":None,"eligible":False})
        recipe={"schemaVersion":1,"version":"test","seed":731,"draws":10,"iterations":20,"learningRate":0.01,
                "stateScale":0.15,"priorScale":0.7,"forecastDays":14,"minibatchSize":4096,"inference":"advi",
                "nutsTune":10,"opponentAdjustment":True,"maxRuntimeSeconds":60}
        meta,arrays=fit(bundle,"2026-11-16T12:00:00Z",recipe)
        exported_pids={s[0] for s in meta["states"]}
        self.assertNotIn("inactive:old1",exported_pids)
        self.assertNotIn("ctx_only",exported_pids)
        self.assertEqual(arrays["state"].shape[1],len(meta["states"]))
        self.assertNotEqual(meta["diagnostics"]["initialLoss"],meta["diagnostics"]["finalLoss"])


if __name__=="__main__":unittest.main()
