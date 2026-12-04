#!/usr/bin/env python3
"""Evaluate simple and existing Bayesian controls on a completed Plan 28 run."""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.special import ndtri

from accuracy_experiments import ROOT, Q, load_data, save, score, sha


def fit_blend_weight(y, gbm, bayes):
    """Exact constrained MAE optimum, fit only on calibration predictions."""
    delta = np.asarray(gbm) - np.asarray(bayes)
    mask = delta != 0
    if not mask.any():
        return 1.  # Identical predictions; use the simpler saved GBM artifact.
    breakpoints = (np.asarray(y)[mask] - np.asarray(bayes)[mask]) / delta[mask]
    weights = abs(delta[mask])
    order = np.argsort(breakpoints)
    index = np.searchsorted(np.cumsum(weights[order]), weights.sum() / 2)
    return float(np.clip(breakpoints[order[index]], 0, 1))


def bayesian_forecasts(training, prediction):
    """Use the existing EB recurrence, update only after scoring a whole week.

    No absence update without an actual eligibility/inactive label. New player
    states are retained after their first observation (unlike the old replay's
    ephemeral fallback). This control remains conditional on observed games.
    """
    path = ROOT / 'python/chatpft_modeling/plan26_bayes.py'
    spec = importlib.util.spec_from_file_location('plan28_bayes', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    hist = training.assign(target=training.points)
    prior = module.preseason_prior(hist)
    mean = float(hist.points.mean())
    variance = float(hist.points.var())
    states = {pid: module.WeeklyState(p['prior_mean'], p['prior_var'], p['sigma2'], float(p['n']))
              for pid, p in prior.items()}
    means = np.zeros(len(prediction))
    quantiles = np.zeros((len(prediction), len(Q)))
    for _, group in prediction.groupby(['season', 'week'], sort=True):
        for row in group.itertuples():
            if row.player_id not in states:
                states[row.player_id] = module.WeeklyState(mean, variance, variance)
            mu, sd = states[row.player_id].forecast()
            means[row.Index] = mu
            quantiles[row.Index] = mu + ndtri(Q) * sd
        for row in group.itertuples():
            states[row.player_id].observe(row.points)
    return means, quantiles


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--run', type=Path, required=True)
    ap.add_argument('--data-dir', type=Path, default=ROOT / 'data/nflverse')
    ap.add_argument('--output', type=Path)
    args = ap.parse_args()
    manifest = json.loads((args.run / 'manifest.json').read_text())
    if manifest['status'] != 'complete':
        raise ValueError('Controls require a complete experiment run')
    raw, paths, _ = load_data(args.data_dir, manifest['scoring'], max(manifest['folds']), manifest['cutoff']['last_week'])
    for path in paths:
        key = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)
        if sha(path) != manifest['source_sha256'][key]:
            raise ValueError(f'Run source changed: {path}')
    output = args.output or args.run / 'controls'
    output.mkdir(exist_ok=False)
    (output / Path(__file__).name).write_bytes(Path(__file__).read_bytes())
    (output / 'plan26_bayes.py').write_bytes((ROOT / 'python/chatpft_modeling/plan26_bayes.py').read_bytes())
    rows = []
    for fold in manifest['folds']:
        for position in manifest['positions']:
            scope = raw[raw.position.eq(position) & raw.season.ge(2015)]
            training = scope[scope.season.le(fold - 2)]
            pred = scope[scope.season.isin([fold - 1, fold])].sort_values(['season', 'week', 'player_id']).reset_index(drop=True)
            means, quantiles = bayesian_forecasts(training, pred)
            test_mask = pred.season.eq(fold).to_numpy()
            test = pred[test_mask].copy()
            previous = scope[scope.season.eq(fold - 1)].groupby('player_id').points.mean()
            prior_mean = test.player_id.map(previous).fillna(training.points.mean()).to_numpy()
            fold_dir = args.run / f'{fold}-{position}'
            main_pred = pd.read_csv(fold_dir / 'predictions.csv.gz')
            expected = set(map(tuple, main_pred[main_pred.split.eq('test')][['player_id', 'season', 'week']].to_numpy()))
            actual = set(map(tuple, test[['player_id', 'season', 'week']].to_numpy()))
            if expected != actual:
                raise ValueError('Baseline and candidate test keys differ')
            aligned = main_pred.set_index(['player_id', 'season', 'week']).loc[
                pd.MultiIndex.from_frame(pred[['player_id', 'season', 'week']])]
            gbm = aligned.repaired_mean.to_numpy()
            qgbm = aligned[[f'repaired_q{round(q*100):02d}' for q in Q]].to_numpy()
            cal_mask = ~test_mask
            weight = fit_blend_weight(pred.points.to_numpy()[cal_mask], gbm[cal_mask], means[cal_mask])
            blended = weight * gbm + (1 - weight) * means
            blended_q = weight * qgbm + (1 - weight) * quantiles
            metrics = {'fold': fold, 'position': position, 'models': {
                'position_mean': score(test.points, np.full(len(test), training.points.mean())),
                'prior_season_mean': score(test.points, prior_mean),
                'bayesian_conditional': score(test.points, means[test_mask], quantiles[test_mask]),
                'gbm_bayesian_blend': score(test.points, blended[test_mask], blended_q[test_mask])},
                'blend_fit': {'gbm_weight': weight, 'calibration_season': fold - 1,
                              'calibration_n': int(cal_mask.sum()), 'objective': 'constrained_MAE'}}
            test['bayesian_mean'] = means[test_mask]
            test['prior_season_mean'] = prior_mean
            test['blend_mean'] = blended[test_mask]
            test[['player_id', 'season', 'week', 'points', 'bayesian_mean', 'prior_season_mean', 'blend_mean']].to_csv(output / f'{fold}-{position}.csv.gz', index=False)
            rows.append(metrics)
            print(f'{fold}-{position}: Bayesian MAE {metrics["models"]["bayesian_conditional"]["mae"]:.3f}', flush=True)
    save(output / 'metrics.json', rows)
    save(output / 'manifest.json', {'status': 'complete', 'candidate_status': 'not_promoted',
        'parent_manifest_sha256': sha(args.run / 'manifest.json'), 'scoring': manifest['scoring'],
        'cutoffs': manifest['train_policy'], 'sources': {str(p): sha(p) for p in [Path(__file__), ROOT / 'python/chatpft_modeling/plan26_bayes.py']},
        'limitations': ['Conditional participation; no inferred absence updates', 'No eligibility or active probability claims'],
        'artifact_sha256': {p.name: sha(p) for p in output.iterdir() if p.is_file()}})


if __name__ == '__main__':
    main()
