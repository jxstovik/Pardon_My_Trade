import unittest
import numpy as np
import pandas as pd

import weekly_scout as scout


class _ConstModel:
    def __init__(self, val):
        self.val = float(val)

    def predict(self, frame):
        return np.repeat(self.val, len(frame))


class WeeklyScoutFixesTests(unittest.TestCase):
    def test_prior_season_identity_fallback_and_suffix_matching(self):
        stats = pd.DataFrame([
            {'season': 2026, 'week': 5, 'game_id': 'g5', 'player_id': 'p_cur', 'player_display_name': 'Josh Allen', 'position': 'QB', 'team': 'BUF'},
            {'season': 2025, 'week': 17, 'game_id': 'g25', 'player_id': 'p_ir', 'player_display_name': 'Marvin Harrison', 'position': 'WR', 'team': 'ARI'},
            {'season': 2025, 'week': 17, 'game_id': 'g25b', 'player_id': 'p_cur', 'player_display_name': 'Josh Allen', 'position': 'QB', 'team': 'BUF'},
        ])
        identities = scout.build_forecast_identities(stats, 2026, {'BUF': 'NE', 'ARI': 'SF'})
        self.assertEqual(set(identities.player_id), {'p_cur', 'p_ir'})
        # Suffix stripped on both sides: ESPN has 'Marvin Harrison Jr.', NFLverse has 'Marvin Harrison'
        matched = scout.match_player_identity('Marvin Harrison Jr.', 'WR', identities)
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched.iloc[0].player_id, 'p_ir')
        # Also works in reverse (NFLverse has 'III', ESPN omits it)
        identities2 = pd.DataFrame([
            {'player_id': 'p_kw', 'player_display_name': 'Kenneth Walker III', 'position': 'RB', 'team': 'SEA'},
            {'player_id': 'p_iv', 'player_display_name': 'Calvin Austin IV', 'position': 'WR', 'team': 'PIT'},
        ])
        self.assertEqual(scout.match_player_identity('Kenneth Walker', 'RB', identities2).iloc[0].player_id, 'p_kw')
        self.assertEqual(scout.match_player_identity('Calvin Austin', 'WR', identities2).iloc[0].player_id, 'p_iv')

    def test_live_espn_pro_team_id_overrides_stale_stat_team(self):
        self.assertEqual(scout.resolve_espn_team('17', fallback_team='BUF'), 'NE')
        self.assertEqual(scout.resolve_espn_team(14, fallback_team='DET'), 'LA')
        self.assertEqual(scout.resolve_espn_team('0', fallback_team='KC'), 'KC')
        self.assertEqual(scout.resolve_espn_team(None, fallback_team='KC'), 'KC')

    def test_doubtful_is_unavailable_in_unavailable_forecast(self):
        item = {'name': 'Test Player', 'position': 'RB', 'status': 'D', 'espnId': '999', 'teamId': '7'}
        out = scout.unavailable_forecast(item)
        self.assertIsNotNone(out)
        self.assertEqual(out['mean'], 0.0)
        self.assertFalse(out['statisticalForecast'])

    def test_player_forecast_applies_conformal_offset_and_clamps_non_dst(self):
        off_latest = pd.DataFrame([{
            'player_id': 'p1', 'position': 'WR', 'team': 'BUF', 'season_points_avg': 8.0,
            **{c: 0.0 for c in scout.FEATURES if c not in ('week', 'season', 'season_points_avg')}
        }])
        wr_pack = {
            'final_mean': _ConstModel(2.0),
            'final_q05': _ConstModel(-2.0), 'final_q10': _ConstModel(0.0),
            'final_q25': _ConstModel(1.0), 'final_q50': _ConstModel(2.0),
            'final_q75': _ConstModel(3.0), 'final_q90': _ConstModel(4.0),
            'final_q95': _ConstModel(6.0),
            'conformal_offset': 4.0,
        }
        res = scout.player_forecast('p1', 'WR', 'BUF', 'NE', {'WR': wr_pack}, off_latest, {}, pd.DataFrame(), roster_name='Test WR')
        self.assertGreaterEqual(res['quantiles']['5'], 0.0)
        self.assertGreaterEqual(res['q10'], 0.0)
        self.assertEqual(res['q90'], 8.0)
        vals = [res['quantiles'][str(int(q * 100))] for q in scout.Q_LEVELS]
        self.assertEqual(vals, sorted(vals))


if __name__ == '__main__':
    unittest.main()
