import unittest
import pandas as pd
import numpy as np
from waiver_horizon import forecast_horizon

class Model:
    def __init__(self): self.inputs=[]
    def predict(self, frame):
        self.inputs.append(frame.copy())
        return np.repeat(10.,len(frame))

class HorizonTests(unittest.TestCase):
    def test_future_outcomes_are_rejected(self):
        off=pd.DataFrame([{'season':2026,'week':8}])
        dst=pd.DataFrame([{'season':2026,'week':7}])
        games=pd.DataFrame([{'season':2026,'game_type':'REG','week':8,'home_team':'BUF','away_team':'NE'}])
        with self.assertRaisesRegex(ValueError,'Future outcomes'):
            forecast_horizon([],games,off,dst,off,dst,{}, {},[],[],8,7)

    def test_schedule_byes_opponent_context_and_health_haircut(self):
        games=pd.DataFrame([{'season':2026,'game_type':'REG','week':8,'home_team':'BUF','away_team':'NE'}, {'season':2026,'game_type':'REG','week':10,'home_team':'BUF','away_team':'NYJ'}])
        off=pd.DataFrame([{'season':2026,'week':7,'player_id':'p','opponent_team':'NE','position':'QB','points':17,'opp_allow_roll4':999,'opp_allow_season':999}])
        hist=pd.concat([off,off.assign(opponent_team='NYJ',points=5)],ignore_index=True)
        dst=pd.DataFrame([{'season':2026,'week':7}])
        model=Model()
        forecasts=[{'espnId':'123','player':'p','team':'BUF','position':'QB','status':'Q'}]
        out=forecast_horizon(forecasts,games,off,dst,hist,dst,{'QB':{'final_mean':model, **{f'final_q{q:02d}': Model() for q in [5,10,25,50,75,90,95]}}}, {},['week','opp_allow_roll4'],[],8,7)
        weeks=out['players'][0]['weeks']
        self.assertEqual([w['mean'] for w in weeks[:3]],[5.,0.,10.])
        self.assertEqual(list(model.inputs[0].opp_allow_roll4),[17.,5.])
        self.assertEqual(list(model.inputs[0].week),[8,10])
        self.assertEqual(len(weeks),11)
        healthy = forecast_horizon([{**f, 'status': '—'} for f in forecasts], games,
                                   off, dst, hist, dst,
                                   {'QB': {'final_mean': Model(), **{f'final_q{q:02d}': Model() for q in [5,10,25,50,75,90,95]}}},
                                   {}, ['week','opp_allow_roll4'], [], 8, 7)
        self.assertEqual([w['mean'] for w in healthy['players'][0]['weeks'][:3]], [10., 0., 10.])
        self.assertEqual(forecasts[0]['status'], 'Q')

    def test_injury_horizon_d_o_single_week_and_ir_four_weeks(self):
        games=pd.DataFrame([
            {'season':2026,'game_type':'REG','week':w,'home_team':'BUF','away_team':'NE'}
            for w in range(8, 14)
        ])
        off=pd.DataFrame([{'season':2026,'week':7,'player_id':'p','opponent_team':'NE','position':'WR','points':12,'opp_allow_roll4':12,'opp_allow_season':12}])
        dst=pd.DataFrame([{'season':2026,'week':7}])
        pack={'WR':{'final_mean':Model(), **{f'final_q{q:02d}': Model() for q in [5,10,25,50,75,90,95]}}}
        for status, expected in [('D', [0., 10., 10., 10., 10., 10.]),
                                 ('O', [0., 10., 10., 10., 10., 10.]),
                                 ('IR', [0., 0., 0., 0., 10., 10.])]:
            forecasts=[{'espnId':'123','player':'p','team':'BUF','position':'WR','status':status}]
            out=forecast_horizon(forecasts,games,off,dst,off,dst,pack,{},['week','opp_allow_roll4'],[],8,7)
            self.assertEqual([w['mean'] for w in out['players'][0]['weeks'][:6]], expected)

    def test_conformal_expansion_and_non_dst_clamping_in_horizon(self):
        class SpreadModel:
            def __init__(self, val): self.val = val
            def predict(self, frame): return np.repeat(float(self.val), len(frame))
        games=pd.DataFrame([{'season':2026,'game_type':'REG','week':8,'home_team':'BUF','away_team':'NE'}])
        off=pd.DataFrame([{'season':2026,'week':7,'player_id':'p','opponent_team':'NE','position':'RB','points':5,'opp_allow_roll4':5,'opp_allow_season':5}])
        dst=pd.DataFrame([{'season':2026,'week':7,'team':'BUF','points':5,'def_sacks':1,'def_interceptions':1,'def_fumbles':0,'points_allowed':14,'yards_allowed':250,'opponent_points':14},
                          {'season':2026,'week':7,'team':'NE','points':5,'def_sacks':1,'def_interceptions':1,'def_fumbles':0,'points_allowed':14,'yards_allowed':250,'opponent_points':14}])
        rb_pack={'final_mean':SpreadModel(2.0), 'final_q05':SpreadModel(-1.0), 'final_q10':SpreadModel(0.0),
                 'final_q25':SpreadModel(1.0), 'final_q50':SpreadModel(2.0), 'final_q75':SpreadModel(3.0),
                 'final_q90':SpreadModel(4.0), 'final_q95':SpreadModel(5.0), 'conformal_offset':4.0}
        dst_pack={'final_mean':SpreadModel(2.0), 'final_q05':SpreadModel(-1.0), 'final_q10':SpreadModel(0.0),
                  'final_q25':SpreadModel(1.0), 'final_q50':SpreadModel(2.0), 'final_q75':SpreadModel(3.0),
                  'final_q90':SpreadModel(4.0), 'final_q95':SpreadModel(5.0), 'conformal_offset':4.0}
        rb_out=forecast_horizon([{'espnId':'1','player':'p','team':'BUF','position':'RB','status':'—'}],
                                games,off,dst,off,dst,{'RB':rb_pack},{},['week'],[],8,7)
        rb_q=rb_out['players'][0]['weeks'][0]['quantiles']
        self.assertGreaterEqual(rb_q['5'], 0.0)
        self.assertGreaterEqual(rb_q['10'], 0.0)
        self.assertEqual(rb_q['90'], 8.0)  # 4.0 + 4.0 * (0.9 - 0.5)/0.4
        self.assertEqual(list(rb_q.values()), sorted(rb_q.values()))
        dst_out=forecast_horizon([{'espnId':'2','player':'BUF','team':'BUF','position':'DST','status':'—'}],
                                 games,off,dst,off,dst,{},dst_pack,[],['week'],8,7)
        dst_q=dst_out['players'][0]['weeks'][0]['quantiles']
        self.assertLess(dst_q['5'], 0.0)  # DST allowed negative quantiles


class RelationshipTests(unittest.TestCase):
    def test_role_and_covariance_evidence_uses_only_paired_completed_games(self):
        from waiver_horizon import roster_relationships
        rows=[]
        for week in range(1,9):
            common={'season':2026,'week':week,'game_id':f'g{week}','team':'BUF','season_points_avg':5.}
            if week<=6: rows.append({**common,'player_id':'lead','position':'RB','points':20.,'touches':15.})
            rows.append({**common,'player_id':'backup','position':'RB','points':15.+week-7 if week>=7 else 2.,'touches':15. if week>=7 else 1.})
            rows.append({**common,'player_id':'q','position':'QB','points':20.+week,'touches':0.})
            rows.append({**common,'player_id':'wr','position':'WR','points':10.+2*week,'touches':5.})
            rows.append({**common,'player_id':'te','position':'TE','points':6.+1.5*week,'touches':4.})
        history=pd.DataFrame(rows)
        games=pd.DataFrame([{'season':2026,'week':w,'game_type':'REG','game_id':f'g{w}','home_team':'BUF','away_team':'NE'} for w in range(1,10)])
        forecasts=[{'espnId':'1','player':'lead','position':'RB','team':'BUF','teamId':'7'},
                    {'espnId':'2','player':'backup','position':'RB','team':'BUF','available':True},
                    {'espnId':'3','player':'q','position':'QB','team':'BUF','teamId':'7'},
                    {'espnId':'4','player':'wr','position':'WR','team':'BUF','available':True},
                    {'espnId':'5','player':'te','position':'TE','team':'BUF','available':True}]
        args=(forecasts,games,pd.DataFrame(),history,{(9,'BUF'):'NE'},9,8)
        handcuffs,correlations=roster_relationships(*args)
        self.assertEqual(len(handcuffs),1)
        self.assertEqual(handcuffs[0]['gameIds'],['g7','g8'])
        self.assertEqual(handcuffs[0]['probability'],.25)
        self.assertEqual(handcuffs[0]['conditionalWeeks'][0]['mean'],15.5)
        self.assertEqual(handcuffs[0]['conditionalWeeks'][1]['mean'],0.)
        self.assertEqual(len(correlations), 2)
        self.assertEqual({c['receiverPlayerId'] for c in correlations}, {'4', '5'})
        self.assertEqual(correlations[0]['sampleGames'],8)
        future=history.iloc[-1:].assign(week=9,game_id='g9',points=-100000.)
        repeated=roster_relationships(forecasts,games,pd.DataFrame(),pd.concat([history,future]),{(9,'BUF'):'NE'},9,8)
        self.assertEqual((handcuffs,correlations),repeated)

if __name__=='__main__': unittest.main()
