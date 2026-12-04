import copy
import hashlib
import json
import unittest
from pathlib import Path

from live_stats import (build_bundle, build_crosswalk, exact_count, fetch_bytes, normalize_game,
                        normalize_observation, normalize_summary, parse_eligible_groups, reconcile_player, apply_fantrax_games)


def stats():return {"PTS":10,"REB":3,"AST":2,"ST":1,"BLK":0,"3PTM":0,"FGM":4,"FGA":8,"FTM":2,"FTA":3}

def rows():
    roster=[{"athlete_id":str(i),"team_id":"10","display_name":name,"team_display_name":"School Alpha"} for i,name in [(1,"Alex One"),(2,"Alex Two"),(3,"Alex Three Jr."),(4,"Alex Four")]]
    pool=[{"ID":f"*f{i}*","Player":name,"Team":"ALP","Position":"G","Status":"FA","GP":"1","MIN":"20",**{k:str(v) for k,v in stats().items()}}
          for i,name in [(1,"Alex One"),(2,"Alex Two"),(3,"Alex Three"),(4,"Alex Four")]]
    observations=[{"playerId":str(i),"participated":True,"minutes":20,"stats":stats(),"threeAttempted":2,"_localDate":"2026-11-13"} for i in [1,2,3,4]]
    return roster,pool,observations


class LiveStatsTests(unittest.TestCase):
    def test_exact_count_rejects_missing_and_fractional_values(self):
        for value in [None,"",.5,-1,float('nan'),True]:
            with self.assertRaises((ValueError,TypeError)):exact_count(value)
        self.assertEqual(exact_count("4"),4)
        with self.assertRaises(ValueError):fetch_bytes("https://unconfigured.invalid/private")

    def test_school_resolves_duplicate_name_and_suffix_needs_stat_corroboration(self):
        roster,pool,observations=rows()
        roster.append({**roster[0],"athlete_id":"99","team_id":"20","team_display_name":"School Beta"})
        matches,unknown,schools=build_crosswalk(pool,roster,observations,{"schoolOverrides":{},"nameAliases":[]},{})
        # Multiple independent anchors establish ALP before resolving the ambiguous Alex One.
        self.assertEqual(len(matches),4);self.assertFalse(unknown)
        self.assertEqual(next(m for m in matches if m['fantraxId']=='f1')['providerId'],'1')
        self.assertIn('suffix-only',next(m for m in matches if m['fantraxId']=='f3')['method'])
        observations[2]['stats']['AST']=99
        matches,unknown,_=build_crosswalk(pool,roster,observations,{"schoolOverrides":{},"nameAliases":[]},{})
        self.assertEqual(len(unknown),1)

    def test_all_colliding_fantrax_ids_are_quarantined(self):
        roster,pool,observations=rows();pool.append({**pool[0],"ID":"*collision*"})
        matches,unknown,_=build_crosswalk(pool,roster,observations,{"schoolOverrides":{},"nameAliases":[]},{})
        self.assertFalse(any(m['providerId']=='1' for m in matches))
        self.assertEqual(sum('collidingFantraxIds' in p for p in unknown),2)

    def test_minutes_disagreement_does_not_reconstruct_or_change_count_stats(self):
        _,pool,observations=rows();original=copy.deepcopy(observations[0]);observations[0]['minutes']=21
        result=reconcile_player(pool[0],[observations[0]])
        self.assertTrue(result['countStatsAgree']);self.assertEqual(result['mismatches'][0]['field'],'MIN')
        self.assertEqual(observations[0]['stats'],original['stats'])
        pool[0]['GP']='2';self.assertFalse(reconcile_player(pool[0],[observations[0]])['countStatsAgree'])

    def test_overtime_and_missing_tip_are_explicit(self):
        game={"game_id":1,"season":2027,"game_date_time":"2026-11-13T23:00:00Z","time_valid":True,"home_id":10,"away_id":20,
              "neutral_site":False,"status_type_state":"post","status_type_name":"STATUS_FINAL","status_type_completed":True,
              "status_period":3,"format_regulation_periods":2,"_sourceId":"s","_observedAt":"2026-11-14T12:00:00Z"}
        normalized=normalize_game(game);self.assertEqual(normalized['durationMinutes'],45)
        game['time_valid']=False
        with self.assertRaises(ValueError):normalize_game(game)
        dnp={"athlete_id":1,"team_id":10,"opponent_team_id":20,"did_not_play":True,"_sourceId":"s","_observedAt":"2026-11-14T12:00:00Z"}
        result=normalize_observation(dnp,normalized);self.assertFalse(result['participated']);self.assertFalse(any(result['stats'].values()))
        dnp['did_not_play']=False
        with self.assertRaises(KeyError):normalize_observation(dnp,normalized)

    def test_documented_live_summary_uses_named_columns_and_final_linescores(self):
        fixture=json.loads(Path('tests/fixtures/basketball-live-summary.json').read_text())
        source={'id':'s','observedAt':'2026-11-16T12:00:00Z'}
        game,players,teams=normalize_summary(fixture,source)
        self.assertEqual(normalize_game(game)['durationMinutes'],40)
        self.assertEqual(players[0]['points'],6);self.assertEqual(players[0]['three_point_field_goals_made'],2)
        self.assertEqual(teams[0]['field_goals_attempted'],66)
        bad=copy.deepcopy(fixture);bad['header']['competitions'][0]['status']['type']['completed']=False
        with self.assertRaises(ValueError):normalize_summary(bad,source)
        overtime=copy.deepcopy(fixture)
        for c in overtime['header']['competitions'][0]['competitors']:c['linescores'].append({'displayValue':'10'})
        self.assertEqual(normalize_game(normalize_summary(overtime,source)[0])['durationMinutes'],45)

    def test_exact_fantrax_correction_requires_team_date_and_score_proof(self):
        game={'id':'espn:g','season':2027,'status':'final','homeTeamId':'10','awayTeamId':'20','startAt':'2026-11-13T23:00:00Z','durationMinutes':40}
        original={'gameId':'espn:g','playerId':'1','teamId':'10','opponentId':'20','sourceId':'public','observedAt':'2026-11-14T12:00:00Z',
                  'participated':True,'minutes':20,'stats':stats(),'threeAttempted':2,'_localDate':'2026-11-13'}
        cols=['Date','Opp','Score','MIN','FGM','FGA','3PTM','3PTA','FTM','FTA','REB','AST','ST','BLK','PTS']
        profile={'fantraxId':'f1','name':'Alex One','team':'School Alpha','profileUrl':'https://www.fantrax.com/player/f1/league/alex-one',
                 'observedAt':'2026-11-15T12:00:00Z','games':[{'fantraxGameId':'fg','values':['Nov 13','BET','W 80-70','21:00',4,8,0,2,2,3,2,2,1,0,10]}]}
        evidence={'leagueId':'league','season':'2026-27','profiles':[profile],'columns':cols}
        matched=[{'fantraxId':'f1','fantraxName':'Alex One','providerId':'1','teamId':'10','teamName':'School Alpha'}]
        teams={'teams':[{'game_id':'g','team_id':'10','team_score':80},{'game_id':'g','team_id':'20','team_score':70}]}
        rows_by_key={('espn:g','1'):original};sources=[]
        changes=apply_fantrax_games(evidence,matched,{'BET':{'teamId':'20'}},{'espn:g':game},rows_by_key,teams,sources,'2026-11-16T12:00:00Z','league',2027)
        self.assertEqual(rows_by_key[('espn:g','1')]['stats']['REB'],2)
        self.assertEqual(original['stats']['REB'],3)
        self.assertEqual(len(changes[0]['differences']),2)
        self.assertEqual(changes[0]['providerSourceId'],'public')
        teams['teams'][0]['team_score']=81
        with self.assertRaises(ValueError):apply_fantrax_games(evidence,matched,{'BET':{'teamId':'20'}},{'espn:g':game},rows_by_key,teams,sources,'2026-11-16T12:00:00Z','league',2027)

    def test_reconcile_decouples_minor_diffs_from_gross_disagreement(self):
        _,pool,observations=rows()
        # Minor diff: Fantrax shows 10.2 PTS vs ESPN 10.0 (diff 0.2 <= max(1.0, 1.53))
        minor_row={**pool[0],"PTS":"10.2"}
        rec=reconcile_player(minor_row,[observations[0]])
        self.assertFalse(rec["countStatsAgree"])
        self.assertTrue(rec["hasStatDiff"])
        self.assertFalse(rec["grossDisagreement"])
        # Gross stat diff: Fantrax shows 15.0 PTS vs ESPN 10.0 (diff 5.0 > max(1.0, 2.25))
        gross_stat_row={**pool[0],"PTS":"15.0"}
        rec_gross=reconcile_player(gross_stat_row,[observations[0]])
        self.assertTrue(rec_gross["grossDisagreement"])
        # Gross GP diff: GP=4 vs 1 played (diff 3 > 2)
        gross_gp_row={**pool[0],"GP":"4"}
        rec_gp=reconcile_player(gross_gp_row,[observations[0]])
        self.assertTrue(rec_gp["grossDisagreement"])

    def test_zero_minute_all_zero_played_row_is_zero_exposure(self):
        game={"id":"espn:g1","durationMinutes":40,"homeTeamId":"10","awayTeamId":"20"}
        zero_row={"athlete_id":"1","team_id":"10","opponent_team_id":"20","did_not_play":False,
                  "minutes":0,"points":0,"rebounds":0,"assists":0,"steals":0,"blocks":0,
                  "three_point_field_goals_made":0,"three_point_field_goals_attempted":0,
                  "field_goals_made":0,"field_goals_attempted":0,"free_throws_made":0,"free_throws_attempted":0,
                  "_sourceId":"s","_observedAt":"2026-11-14T12:00:00Z"}
        obs=normalize_observation(zero_row,game)
        self.assertFalse(obs["participated"])
        self.assertEqual(obs["minutes"],0)

    def test_zero_gp_suffix_matching_and_name_aliases_json(self):
        roster=[
            {"athlete_id":"100","team_id":"52","display_name":"Anchor One","team_display_name":"Florida State Seminoles"},
            {"athlete_id":"101","team_id":"52","display_name":"Anchor Two","team_display_name":"Florida State Seminoles"},
            {"athlete_id":"102","team_id":"52","display_name":"Patrick Ngongba II","team_display_name":"Florida State Seminoles"},
            {"athlete_id":"103","team_id":"52","display_name":"Kam Taylor","team_display_name":"Florida State Seminoles"},
            {"athlete_id":"200","team_id":"183","display_name":"Syr One","team_display_name":"Syracuse Orange"},
            {"athlete_id":"201","team_id":"183","display_name":"Syr Two","team_display_name":"Syracuse Orange"},
            {"athlete_id":"202","team_id":"183","display_name":"Amarri Monroe","team_display_name":"Syracuse Orange"},
        ]
        zero_stats={k:"0" for k in ["GP","MIN","PTS","REB","AST","ST","BLK","3PTM","FGM","FGA","FTM","FTA"]}
        pool=[
            {"ID":"*a1*","Player":"Anchor One","Team":"FSU","Position":"G","Status":"FA",**zero_stats},
            {"ID":"*a2*","Player":"Anchor Two","Team":"FSU","Position":"F/C","Status":"FA",**zero_stats},
            {"ID":"*pn*","Player":"Patrick Ngongba","Team":"FSU","Position":"F/C","Status":"FA",**zero_stats},
            {"ID":"*kt*","Player":"Kameron Taylor","Team":"FSU","Position":"G,F/C","Status":"FA",**zero_stats},
            {"ID":"*s1*","Player":"Syr One","Team":"Syr","Position":"G","Status":"FA",**zero_stats},
            {"ID":"*s2*","Player":"Syr Two","Team":"Syr","Position":"F","Status":"FA",**zero_stats},
            {"ID":"*at*","Player":"Amarri Tice","Team":"Syr","Position":"F/C","Status":"FA",**zero_stats},
        ]
        matches,unknown,_=build_crosswalk(pool,roster,[],{"schoolOverrides":{},"nameAliases":[]},{})
        self.assertFalse(unknown)
        by_fid={m["fantraxId"]:m for m in matches}
        self.assertEqual(by_fid["pn"]["providerId"],"102")
        self.assertIn("0-GP",by_fid["pn"]["method"])
        self.assertEqual(by_fid["kt"]["providerId"],"103")
        self.assertEqual(by_fid["at"]["providerId"],"202")
        self.assertEqual(parse_eligible_groups("G"),["G"])
        self.assertEqual(parse_eligible_groups("F/C"),["F/C"])
        self.assertEqual(parse_eligible_groups("G,F/C"),["G","F/C"])

    def test_build_bundle_boxscore_school_supplement_and_eligible_groups(self):
        import csv, tempfile
        as_of="2026-11-16T12:00:00Z"
        pool_rows=[
            {"ID":"*c1*","Player":"Can One","Team":"CAN","Position":"G","Status":"FA","GP":"1","MIN":"20.0",
             "PTS":"10.2","REB":"3.0","AST":"2.0","ST":"1.0","BLK":"0.0","3PTM":"0.0","FGM":"4.0","FGA":"8.0","FTM":"2.0","FTA":"3.0"},
            {"ID":"*c2*","Player":"Can Two","Team":"CAN","Position":"G,F/C","Status":"FA","GP":"1","MIN":"20.0",
             "PTS":"10.0","REB":"3.0","AST":"2.0","ST":"1.0","BLK":"0.0","3PTM":"0.0","FGM":"4.0","FGA":"8.0","FTM":"2.0","FTA":"3.0"},
        ]
        with tempfile.TemporaryDirectory() as d:
            csv_path=Path(d)/"pool.csv"
            with csv_path.open("w",newline="") as f:
                w=csv.DictWriter(f,fieldnames=list(pool_rows[0].keys()));w.writeheader();w.writerows(pool_rows)
            raw_sha=hashlib.sha256(csv_path.read_bytes()).hexdigest()
            families={
                "games":[{"game_id":"g1","season":2027,"game_date_time":"2026-11-15T20:00:00Z","time_valid":True,
                          "home_id":"300","away_id":"301","home_display_name":"Canisius","away_display_name":"Opp",
                          "neutral_site":False,"status_type_state":"post","status_type_name":"STATUS_FINAL",
                          "status_type_completed":True,"status_period":2,"format_regulation_periods":2,
                          "_sourceId":"s1","_observedAt":as_of}],
                "players":[
                    {"game_id":"g1","athlete_id":"3001","athlete_display_name":"Can One","team_id":"300","team_display_name":"Canisius",
                     "opponent_team_id":"301","athlete_position_abbreviation":"G","did_not_play":False,"minutes":20,
                     "points":10,"rebounds":3,"assists":2,"steals":1,"blocks":0,"three_point_field_goals_made":0,
                     "three_point_field_goals_attempted":2,"field_goals_made":4,"field_goals_attempted":8,
                     "free_throws_made":2,"free_throws_attempted":3,"_sourceId":"s1","_observedAt":as_of},
                    {"game_id":"g1","athlete_id":"3002","athlete_display_name":"Can Two","team_id":"300","team_display_name":"Canisius",
                     "opponent_team_id":"301","athlete_position_abbreviation":"F","did_not_play":False,"minutes":20,
                     "points":10,"rebounds":3,"assists":2,"steals":1,"blocks":0,"three_point_field_goals_made":0,
                     "three_point_field_goals_attempted":2,"field_goals_made":4,"field_goals_attempted":8,
                     "free_throws_made":2,"free_throws_attempted":3,"_sourceId":"s1","_observedAt":as_of},
                ],
                "rosters":[], # Intentionally missing Canisius from rosters_2027!
                "teams":[],
            }
            sources=[{"id":"s1","provider":"sportsdataverse","url":"https://example.invalid","observedAt":as_of,"sha256":"0"*64,"license":"test"}]
            metadata={"csvPath":str(csv_path),"rawSha256":raw_sha,"scope":"all-players","statView":"standard-per-game",
                      "observedAt":as_of,"sourceUrl":"https://example.invalid","leagueId":"l1","season":"2026-27","teamStatuses":{}}
            config={"seasonEndingYears":[2027],"maxFantraxAgeHours":24,"schoolOverrides":{},"nameAliases":[]}
            bundle,audit=build_bundle(families,sources,metadata,config,as_of,[])
            by_fid={p["fantraxId"]:p for p in bundle["players"] if p["fantraxId"]}
            self.assertTrue(by_fid["c1"]["eligible"])
            self.assertEqual(by_fid["c1"]["eligibleGroups"],["G"])
            self.assertEqual(by_fid["c2"]["eligibleGroups"],["G","F/C"])
            m_c1=next(m for m in audit["matched"] if m["fantraxId"]=="c1")
            self.assertIn("stat-reconciliation-diff",m_c1["flags"])


if __name__=='__main__':unittest.main()
