#!/usr/bin/env python3
"""Isolated Plan 28 chronological experiments; never edits runtime model stores.

Conditional-on-observed-participation benchmarks, not issued forecasts. Source
stat corrections lack original publication timestamps. Missing stats are unknown.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from causal_features import FEATURES, ROLE_FEATURES, SCHEMA_VERSION, make_offense_features
from calibration import conformal_offset, expand_quantiles

ROOT = Path(__file__).resolve().parents[2]
Q = np.array([.05, .10, .25, .50, .75, .90, .95])
WEIGHTS = np.array([.075, .10, .20, .25, .20, .10, .075])
SEED = 52026


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save(path, value):
    Path(path).write_text(json.dumps(value, indent=2, allow_nan=False) + '\n')


def load_data(data_dir, scoring, last_season, last_week):
    paths = [data_dir / f'stats_player_week_{year}.csv.gz' for year in range(2010, min(last_season, 2025) + 1)]
    if last_season >= 2026:
        paths.append(data_dir / 'stats_player_week_2026.csv')
    parts = [pd.read_csv(p, low_memory=False) for p in paths]
    raw = pd.concat(parts, ignore_index=True, sort=False)
    raw = raw[raw.season_type.eq('REG') & raw.position.isin(['QB', 'RB', 'WR', 'TE'])].copy()
    raw = raw[(raw.season < last_season) | ((raw.season == last_season) & (raw.week <= last_week))]
    raw['points'] = pd.to_numeric(raw.fantasy_points_ppr, errors='coerce')
    if scoring == 'half_ppr':
        raw['points'] -= .5 * raw.receptions
    missing_targets = int(raw.points.isna().sum())
    raw = raw[raw.points.notna()].copy()
    raw['touches'] = raw.carries.fillna(0) + raw.receptions.fillna(0)
    raw['yards'] = raw.passing_yards.fillna(0) + raw.rushing_yards.fillna(0) + raw.receiving_yards.fillna(0)
    if raw.duplicated(['player_id', 'season', 'week']).any():
        raise ValueError('Duplicate player-season-week source rows')
    games = pd.read_csv(data_dir / 'games.csv', low_memory=False)
    # Home and rest are scheduled facts; weather/lines/QB names from postgame
    # files are intentionally excluded because their as-of provenance is unknown.
    schedule = []
    for home in [True, False]:
        side = 'home' if home else 'away'
        frame = games[games.game_type.eq('REG')][['game_id', f'{side}_team', f'{side}_rest']].copy()
        frame.columns = ['game_id', 'team', 'rest']
        frame['is_home'] = int(home)
        schedule.append(frame)
    raw = raw.merge(pd.concat(schedule), on=['game_id', 'team'], how='left', validate='many_to_one')
    return raw, paths + [data_dir / 'games.csv'], missing_targets


def train(x, y, threads, objective='regression', q=None):
    params = {'objective': objective, 'metric': 'l1', 'learning_rate': .035,
              'num_leaves': 15 if q is None else 13, 'min_data_in_leaf': 100,
              'lambda_l2': 3, 'verbosity': -1, 'seed': SEED + (round(q * 100) if q else 0),
              'num_threads': threads, 'deterministic': True, 'force_col_wise': True}
    if q is not None:
        params['alpha'] = q
    return lgb.train(params, lgb.Dataset(x, label=y), num_boost_round=140 if q is None else 110)


def served_quantiles(mean, quantiles):
    values = np.maximum.accumulate(quantiles, axis=1)
    return values + (mean - values @ WEIGHTS)[:, None]


def distribution_samples(quantiles, levels=Q):
    grid = np.linspace(0, 1, 201)
    return np.stack([np.interp(grid, levels, values) for values in quantiles])


def score(y, mean, quantiles=None, levels=Q):
    y = np.asarray(y, dtype=float)
    mean = np.asarray(mean, dtype=float)
    error = mean - y
    correlation = pd.Series(mean).corr(pd.Series(y), method='spearman') if np.std(mean) > 0 else None
    result = {'n': len(y), 'mae': float(np.mean(abs(error))),
              'rmse': float(np.sqrt(np.mean(error ** 2))), 'bias': float(error.mean()),
              'spearman': float(correlation) if correlation is not None and np.isfinite(correlation) else None}
    if quantiles is not None:
        residual = y[:, None] - quantiles
        result['pinball'] = {str(q): float(np.mean(np.maximum(q * residual[:, i], (q - 1) * residual[:, i])))
                             for i, q in enumerate(levels)}
        draws = distribution_samples(quantiles, levels)
        n = draws.shape[1]
        # Exact empirical CRPS for these fixed, equally weighted grid draws.
        result['crps_grid201'] = float(np.mean(np.abs(draws - y[:, None]).mean(axis=1) -
            np.sum(draws * (2 * np.arange(1, n + 1) - n - 1), axis=1) / n ** 2))
        for coverage in [.5, .8, .9, .95]:
            lo, hi = (1 - coverage) / 2, 1 - (1 - coverage) / 2
            label = str(round(coverage * 100))
            if lo < levels[0] - 1e-8 or hi > levels[-1] + 1e-8:
                result['coverage' + label] = None
                result['width' + label] = None
                continue
            lower = np.array([np.interp(lo, levels, v) for v in quantiles])
            upper = np.array([np.interp(hi, levels, v) for v in quantiles])
            result['coverage' + label] = float(np.mean((y >= lower) & (y <= upper)))
            result['width' + label] = float(np.mean(upper - lower))
    return result


def fit_candidate(training, prediction, features, threads, directory, workload=False):
    directory.mkdir()
    x = training[features].fillna(0)
    xp = prediction[features].fillna(0)
    heads = {}
    if workload:
        passing = training.passing_tds.fillna(0)
        other = training.rushing_tds.fillna(0) + training.receiving_tds.fillna(0)
        # Count heads keep touchdown uncertainty separate from non-TD points.
        definitions = [('non_td', training.points - 4 * passing - 6 * other, 'regression', 1),
                       ('passing_td', passing, 'poisson', 4), ('other_td', other, 'poisson', 6)]
        mean = np.zeros(len(prediction))
        for name, target, objective, weight in definitions:
            if objective == 'poisson' and target.sum() == 0:
                continue
            head = train(x, target, threads, objective)
            head.save_model(str(directory / f'{name}.txt'))
            heads[name] = head
            mean += weight * head.predict(xp, num_threads=threads)
    else:
        heads['mean'] = train(x, training.points, threads)
        heads['mean'].save_model(str(directory / 'mean.txt'))
        mean = heads['mean'].predict(xp, num_threads=threads)
    quantiles = []
    for q in Q:
        head = train(x, training.points, threads, 'quantile', float(q))
        head.save_model(str(directory / f'q{round(q*100):02d}.txt'))
        quantiles.append(head.predict(xp, num_threads=threads))
    return mean, served_quantiles(mean, np.column_stack(quantiles))


def calibrated_candidates(ycal, mcal, qcal, mtest, qtest):
    rows = [{'actual': float(y), 'quantiles': {'10': float(q[1]), '90': float(q[5])}}
            for y, q in zip(ycal, qcal)]
    offset = conformal_offset(rows)
    expanded = qtest.copy()
    if offset is not None:
        expanded += offset * (Q - .5)[None, :] / .4
    # Residual distribution is estimated exclusively on prior calibration season.
    # Empirical tails extend beyond fitted p5/p95 without fixed 5% endpoint mass.
    scale_cal = qcal[:, 5] - qcal[:, 1]
    scale_test = qtest[:, 5] - qtest[:, 1]
    positive = scale_cal[scale_cal > 0]
    fallback = float(np.median(positive)) if len(positive) else 1.
    scale_cal = np.where(scale_cal > 0, scale_cal, fallback)
    scale_test = np.where(scale_test > 0, scale_test, fallback)
    residuals = (np.asarray(ycal) - mcal) / scale_cal
    levels = np.linspace(0, 1, 201)
    shape = np.quantile(residuals, levels)
    shape -= np.trapezoid(shape, levels)  # Keep expected-value head unchanged.
    empirical = mtest[:, None] + scale_test[:, None] * shape[None, :]
    return expanded, empirical, levels, {'offset80': offset, 'calibration_n': len(rows),
                                        'residual_scale_fallback': fallback}


def evaluate_candidate(test, mean, quantiles, baseline_mean, levels=Q):
    result = {'all': score(test.points, mean, quantiles, levels), 'subgroups': {}}
    masks = {'cold_start': test.cold_start, 'early_season': test.week.le(4),
             'low_history': test.games_prev.lt(4), 'role_missing': test.role_missing.eq(1)}
    # Fixed baseline cohorts prevent candidate selection changing the denominator.
    order = pd.Series(baseline_mean, index=test.index).groupby(test.week).rank(method='first', ascending=False)
    masks['baseline_top50_per_position'] = order.le(50)
    for label, mask in masks.items():
        mask = np.asarray(mask, dtype=bool)
        if mask.any():
            result['subgroups'][label] = score(test.points.to_numpy()[mask], mean[mask], quantiles[mask], levels)
    # Paired week-block deltas; show variation rather than IID player-week CIs.
    result['paired_week_deltas'] = []
    for week in sorted(test.week.unique()):
        mask = test.week.to_numpy() == week
        delta = np.mean(abs(mean[mask] - test.points.to_numpy()[mask])) - np.mean(abs(baseline_mean[mask] - test.points.to_numpy()[mask]))
        result['paired_week_deltas'].append({'week': int(week), 'n': int(mask.sum()), 'mae_delta': float(delta)})
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--data-dir', type=Path, default=ROOT / 'data/nflverse')
    ap.add_argument('--output', type=Path, required=True)
    ap.add_argument('--folds', default='2021,2022,2023,2024,2025,2026')
    ap.add_argument('--positions', default='QB,RB,WR,TE')
    ap.add_argument('--threads', type=int, default=4)
    ap.add_argument('--scoring', choices=['ppr', 'half_ppr'], default='ppr')
    ap.add_argument('--last-week', type=int, default=9)
    ap.add_argument('--legacy-source', type=Path)
    args = ap.parse_args()
    folds = [int(v) for v in args.folds.split(',')]
    positions = args.positions.split(',')
    if args.threads < 1 or any(p not in ['QB', 'RB', 'WR', 'TE'] for p in positions):
        ap.error('Positive threads and supported skill positions required')
    if not folds or min(folds) < 2017 or max(folds) > 2026 or not 1 <= args.last_week <= 18:
        ap.error('Folds must be within 2017–2026; last-week must be within 1–18')
    args.output.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    sources = [Path(__file__), Path(__file__).with_name('causal_features.py'), Path(__file__).with_name('calibration.py')]
    commit = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    manifest = {'status': 'running', 'candidate_status': 'candidate_not_promoted',
                'built_at': datetime.now(timezone.utc).isoformat(), 'git_commit': commit,
                'python': sys.version, 'platform': platform.platform(), 'versions': {'pandas': pd.__version__, 'numpy': np.__version__, 'lightgbm': lgb.__version__},
                'scoring': args.scoring, 'feature_schema': SCHEMA_VERSION, 'seed': SEED,
                'threads': args.threads, 'folds': folds, 'positions': positions,
                'train_policy': '2015 through V-2; calibration V-1; test V; lagged features update from earlier completed weeks only',
                'cutoff': {'last_season': max(folds), 'last_week': args.last_week},
                'limitations': ['Conditional observed-participation replay; no genuine historical roster/inactive snapshots',
                    'Corrected statistical files lack original available_at timestamps',
                    '2025/2026 are inspected benchmarks, not pristine final holdouts',
                    'No ESPN comparison without matched as-of source snapshots',
                    'PPR/half-PPR skill scoring only; historical K/DST parity unresolved',
                    'Scheduled rest/home treated as published facts; no historical schedule version receipts',
                    '95% coverage unavailable for seven-quantile distributions; available for empirical residual candidate'],
                'stages': {'E0_E1': 'running', 'E2': 'blocked_missing_historical_roster_status_labels',
                           'E3': 'running_lagged_usage_and_td_count_ablation; routes/snaps/redzone_missing',
                           'E4': 'running_home_rest_ablation; timestamped_weather_market_providers_missing',
                           'E5': 'running', 'E6': 'blocked_missing_as_of_lineups_and_eligibility',
                           'E7': 'deferred_until_repaired_baseline_and_eligibility_validation'},
                'features': {'repaired': FEATURES, 'role': FEATURES + ROLE_FEATURES,
                             'context': FEATURES + ROLE_FEATURES + ['is_home', 'rest']}}
    save(args.output / 'manifest.json', manifest)
    try:
        raw, paths, missing = load_data(args.data_dir, args.scoring, max(folds), args.last_week)
        manifest['source_sha256'] = {str(p.relative_to(ROOT)) if p.is_relative_to(ROOT) else str(p): sha(p) for p in paths + sources}
        for p in sources:
            (args.output / p.name).write_bytes(p.read_bytes())
        fixed = make_offense_features(raw)
        legacy = None
        if args.legacy_source:
            # Frozen legacy code is diagnostic only, never eligible for promotion.
            import types
            module = types.ModuleType('plan28_legacy')
            module.__file__ = str(ROOT / 'python/scout/weekly_scout.py')
            exec(compile(args.legacy_source.read_text(), str(args.legacy_source), 'exec'), module.__dict__)
            legacy = module.make_offense_features(raw).set_index(['player_id', 'season', 'week'])
            (args.output / 'legacy_weekly_scout.py').write_bytes(args.legacy_source.read_bytes())
            manifest['legacy_source_sha256'] = sha(args.legacy_source)
            manifest['limitations'].append('Legacy diagnostic intentionally retains contaminated fallback features; exclude from clean performance claims')
        save(args.output / 'data-audit.json', {
            'rows': len(raw), 'missing_targets_excluded': missing, 'duplicate_keys': 0,
            'counts': {str(k): int(v) for k, v in raw.groupby(['season', 'position']).size().items()},
            'role_missing_fraction': float(fixed.role_missing.mean()),
            'status_label_coverage': 0, 'unknown_missing_games': 'not enumerated without roster evidence',
            'role_source_missingness': {c: float(raw[c].isna().mean()) if c in raw else 1. for c in ['target_share', 'air_yards_share', 'passing_tds', 'rushing_tds', 'receiving_tds']}})
        results = []
        for season in folds:
            for pos in positions:
                label = f'{season}-{pos}'
                print(f'[{label}] training through {season-2}; calibrate {season-1}', flush=True)
                scope = fixed[fixed.position.eq(pos) & fixed.season.ge(2015)].copy()
                training = scope[scope.season.le(season - 2)]
                calibration = scope[scope.season.eq(season - 1)]
                test = scope[scope.season.eq(season)]
                if min(len(training), len(calibration), len(test)) == 0:
                    raise ValueError(f'Empty required split: {label}')
                prediction = pd.concat([calibration, test], ignore_index=True)
                ncal = len(calibration)
                fold_dir = args.output / label
                fold_dir.mkdir()
                predictions = prediction[['player_id', 'position', 'team', 'opponent_team', 'season', 'week', 'game_id', 'points', 'cold_start', 'games_prev', 'role_missing']].copy()
                predictions['forecast_type'] = 'conditional_participation_replay'
                predictions['feature_cutoff'] = prediction.season.astype(str) + '-before-W' + prediction.week.astype(str)
                predictions['split'] = ['calibration'] * ncal + ['test'] * len(test)
                base = test.season_points_avg.to_numpy()
                fold_results = {'fold': season, 'position': pos, 'training_rows': len(training), 'calibration_rows': ncal,
                                'test_rows': len(test), 'models': {'rolling_prior': {'all': score(test.points, base)}}}
                for candidate in ['legacy', 'repaired', 'role', 'context', 'workload_td']:
                    if candidate == 'legacy' and legacy is None:
                        continue
                    columns = manifest['features'].get(candidate, manifest['features']['role'] if candidate == 'workload_td' else FEATURES)
                    tr, pr = training, prediction
                    if candidate == 'legacy':
                        tr = legacy.loc[pd.MultiIndex.from_frame(training[['player_id', 'season', 'week']])].reset_index()
                        pr = legacy.loc[pd.MultiIndex.from_frame(prediction[['player_id', 'season', 'week']])].reset_index()
                    mean, quantiles = fit_candidate(tr, pr, columns, args.threads, fold_dir / candidate, candidate == 'workload_td')
                    for name, values in [('mean', mean)] + [(f'q{round(q*100):02d}', quantiles[:, i]) for i, q in enumerate(Q)]:
                        predictions[f'{candidate}_{name}'] = values
                    mcal, mtest = mean[:ncal], mean[ncal:]
                    qcal, qtest = quantiles[:ncal], quantiles[ncal:]
                    fold_results['models'][candidate] = evaluate_candidate(test, mtest, qtest, base)
                    if candidate == 'legacy':
                        continue
                    expanded, empirical, levels, fit = calibrated_candidates(calibration.points, mcal, qcal, mtest, qtest)
                    fold_results['models'][candidate + '_conformal'] = evaluate_candidate(test, mtest, expanded, base)
                    fold_results['models'][candidate + '_empirical'] = evaluate_candidate(test, mtest, empirical, base, levels)
                    save(fold_dir / candidate / 'calibration.json', {**fit, 'calibration_season': season - 1,
                        'max_calibration_season': season - 1, 'test_season': season,
                        'empirical_levels': levels.tolist(), 'empirical_standardized_shape':
                        ((empirical[0] - mtest[0]) / ((qtest[0,5] - qtest[0,1]) if qtest[0,5] > qtest[0,1] else fit['residual_scale_fallback'])).tolist()})
                    for i, q in enumerate(Q):
                        predictions.loc[ncal:, f'{candidate}_conformal_q{round(q*100):02d}'] = expanded[:, i]
                    print(f'  {candidate}: MAE={fold_results["models"][candidate]["all"]["mae"]:.3f}', flush=True)
                predictions.to_csv(fold_dir / 'predictions.csv.gz', index=False)
                save(fold_dir / 'metrics.json', fold_results)
                results.append(fold_results)
                save(args.output / 'results.json', results)
                save(args.output / 'progress.json', {'completed': label, 'completed_folds_positions': len(results), 'total': len(folds)*len(positions)})
        manifest['status'] = 'complete'
        for stage in ['E0_E1', 'E3', 'E4', 'E5']:
            manifest['stages'][stage] = manifest['stages'][stage].replace('running', 'completed')
        manifest['elapsed_seconds'] = time.monotonic() - started
        manifest['artifact_sha256'] = {str(p.relative_to(args.output)): sha(p) for p in args.output.rglob('*') if p.is_file() and p.name != 'manifest.json'}
        save(args.output / 'manifest.json', manifest)
        print(f'Completed {len(results)} position/fold comparisons in {manifest["elapsed_seconds"]:.1f}s; no promotion', flush=True)
    except BaseException as error:
        manifest['status'] = 'failed'
        manifest['error'] = repr(error)
        save(args.output / 'manifest.json', manifest)
        raise


if __name__ == '__main__':
    main()
