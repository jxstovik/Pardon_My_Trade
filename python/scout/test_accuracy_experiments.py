import unittest

import numpy as np

from accuracy_experiments import Q, WEIGHTS, calibrated_candidates, score, served_quantiles
from baseline_experiments import fit_blend_weight, bayesian_forecasts
import pandas as pd


class AccuracyExperiments(unittest.TestCase):
    def test_blend_weight_optimizes_calibration_without_test_labels(self):
        self.assertEqual(fit_blend_weight([2., 2.], [2., 2.], [8., 8.]), 1.)
        self.assertEqual(fit_blend_weight([8., 8.], [2., 2.], [8., 8.]), 0.)
        self.assertEqual(fit_blend_weight([5., 5.], [2., 2.], [8., 8.]), .5)

    def test_bayesian_baseline_scores_before_update_and_retains_rookie_state(self):
        training = pd.DataFrame({'player_id': ['a'] * 4 + ['b'] * 4,
                                 'position': ['QB'] * 8, 'points': [1., 4., 2., 3., 6., 3., 5., 4.]})
        future = pd.DataFrame({'player_id': ['rookie'] * 3, 'position': ['QB'] * 3,
                               'season': [2025] * 3, 'week': [1, 2, 3], 'points': [50., 10., 0.]})
        before, _ = bayesian_forecasts(training, future)
        future.loc[2, 'points'] = 99999
        after, _ = bayesian_forecasts(training, future)
        np.testing.assert_array_equal(before, after)
        self.assertNotEqual(before[0], before[1])

    def test_proper_score_for_point_mass(self):
        result = score([1., 1.], [0., 0.], np.zeros((2, 7)))
        self.assertEqual(result['mae'], 1)
        self.assertAlmostEqual(result['crps_grid201'], 1)
        self.assertEqual(result['coverage80'], 0)
        self.assertIsNone(result['coverage95'])  # No invented tail quantiles.

    def test_served_quantiles_order_and_expected_value(self):
        raw = np.array([[2., 1., 4., 3., 6., 5., 9.]])
        served = served_quantiles(np.array([11.]), raw)
        self.assertTrue((np.diff(served, axis=1) >= 0).all())
        self.assertAlmostEqual(float((served @ WEIGHTS)[0]), 11.)

    def test_calibration_uses_prior_residuals_and_preserves_mean(self):
        cal = np.tile([0., 1., 3., 5., 7., 9., 10.], (20, 1))
        test = cal[:2].copy()
        expanded, empirical, levels, fit = calibrated_candidates(
            np.full(20, 12.), np.full(20, 5.), cal, np.full(2, 5.), test)
        self.assertEqual(fit['offset80'], 3.)
        self.assertAlmostEqual(expanded[0, 1], -2.)
        self.assertAlmostEqual(expanded[0, 5], 12.)
        self.assertTrue((np.diff(empirical, axis=1) >= 0).all())
        self.assertAlmostEqual(float(np.trapezoid(empirical[0], levels)), 5.)
        self.assertAlmostEqual(float(expanded[0] @ WEIGHTS), float(test[0] @ WEIGHTS))


if __name__ == '__main__':
    unittest.main()
