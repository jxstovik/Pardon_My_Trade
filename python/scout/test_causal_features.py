import unittest

import numpy as np
import pandas as pd
from pandas.testing import assert_frame_equal

from causal_features import FEATURES, ROLE_FEATURES, forecast_features, make_offense_features


def sample():
    return pd.DataFrame([
        dict(player_id=p, position='QB', team=t, opponent_team=o,
             season=s, week=w, game_id=f'{s}-{w}-{p}', points=points,
             touches=2, targets=1, attempts=attempts, yards=100)
        for p, t, o, s, w, points, attempts in [
            ('a', 'A', 'X', 2024, 17, 10, 10),
            ('b', 'B', 'Y', 2024, 17, 40, 40),
            ('a', 'A', 'Y', 2025, 1, 20, 20),
            ('b', 'B', 'X', 2025, 1, 50, 50),
            ('a', 'A', 'X', 2025, 2, 30, 30),
            ('b', 'B', 'Y', 2025, 2, 60, 60),
        ]])


class CausalFeatures(unittest.TestCase):
    def test_future_and_same_week_outcomes_do_not_change_features(self):
        d = sample()
        before = make_offense_features(d)
        d.loc[d.season.eq(2025) & d.week.ge(1), ['points', 'attempts', 'yards']] = 99999
        d.loc[d.season.eq(2025) & d.week.gt(1), ['team', 'opponent_team']] = 'FUTURE'
        after = make_offense_features(d)
        keep = (before.season < 2025) | ((before.season == 2025) & (before.week <= 1))
        assert_frame_equal(before.loc[keep, FEATURES], after.loc[keep, FEATURES])

    def test_training_and_serving_match_including_qb_opponent_and_season_reset(self):
        d = sample()
        for season, week in [(2025, 1), (2025, 2)]:
            past = d[(d.season < season) | ((d.season == season) & (d.week < week))]
            identities = d[d.season.eq(season) & d.week.eq(week)]
            expected = make_offense_features(d)
            expected = expected[expected.season.eq(season) & expected.week.eq(week)].sort_values('player_id')
            actual = forecast_features(past, identities, season, week).sort_values('player_id')
            assert_frame_equal(expected[FEATURES + ROLE_FEATURES].reset_index(drop=True),
                               actual[FEATURES + ROLE_FEATURES].reset_index(drop=True))
        a = actual[actual.player_id.eq('a')].iloc[0]
        self.assertEqual(a.prev_pass_attempts, 20)
        self.assertEqual(a.roll4_pass_attempts, 15)
        self.assertEqual(a.season_pass_attempts_avg, 20)
        self.assertEqual(a.opp_allow_roll4, 50)  # Scheduled X, not last game's Y.

    def test_cold_start_unknown_usage_and_future_rejection(self):
        d = sample()
        past = d[d.season.eq(2024)]
        identity = pd.DataFrame([dict(player_id='rookie', position='QB', team='R', opponent_team='X')])
        row = forecast_features(past, identity, 2025, 1).iloc[0]
        self.assertTrue(row.cold_start)
        self.assertTrue(np.isfinite(row[FEATURES + ROLE_FEATURES].astype(float)).all())
        self.assertTrue(pd.isna(row.points))
        with self.assertRaisesRegex(ValueError, 'target/future'):
            forecast_features(d, identity, 2025, 1)

    def test_duplicate_player_week_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            make_offense_features(pd.concat([sample(), sample().iloc[:1]]))


if __name__ == '__main__':
    unittest.main()
