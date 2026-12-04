#!/usr/bin/env python3
"""Publish compact Plan 28 evidence without copying large local model artifacts."""
import argparse
import hashlib
import json
import math
from pathlib import Path


def pooled(metrics):
    n = sum(m['n'] for m in metrics)
    keys = [k for k in metrics[0] if k not in ['n', 'pinball']]
    result = {'n': n}
    for key in keys:
        if any(m.get(key) is None for m in metrics):
            result[key] = None
        elif key == 'rmse':
            result[key] = math.sqrt(sum(m[key] ** 2 * m['n'] for m in metrics) / n)
        elif key != 'spearman':
            result[key] = sum(m[key] * m['n'] for m in metrics) / n
    # Rank correlations are fold-specific; averaging them is not a pooled rank.
    return result


def compact(value):
    if isinstance(value, list):
        return [compact(v) for v in value]
    if isinstance(value, dict):
        result = {k: compact(v) for k, v in value.items() if k != 'pinball'}
        if 'pinball' in value:
            result['pinball'] = {k: v for k, v in value['pinball'].items()
                                 if any(abs(float(k) - q) < 1e-8 for q in [.05, .1, .25, .5, .75, .9, .95])}
        return result
    return value


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--run', type=Path, required=True)
    ap.add_argument('--output', type=Path, required=True)
    args = ap.parse_args()
    manifest = json.loads((args.run / 'manifest.json').read_text())
    results = json.loads((args.run / 'results.json').read_text())
    controls = json.loads((args.run / 'controls-blend/metrics.json').read_text())
    assert manifest['status'] == 'complete' and len(results) == len(controls) == 24
    for name, digest in manifest['artifact_sha256'].items():
        assert hashlib.sha256((args.run / name).read_bytes()).hexdigest() == digest, name
    groups = {}
    for label, seasons in [('development_2021_2024', [2021, 2022, 2023, 2024]),
                            ('inspected_2025', [2025]), ('inspected_2026_w1_w9', [2026])]:
        rows = [r for r in results if r['fold'] in seasons]
        control_rows = [r for r in controls if r['fold'] in seasons]
        models = {name: pooled([r['models'][name]['all'] for r in rows]) for name in rows[0]['models']}
        models.update({name: pooled([r['models'][name] for r in control_rows]) for name in control_rows[0]['models']})
        groups[label] = {'models': models,
            'position': {pos: {name: pooled([r['models'][name]['all'] for r in rows if r['position'] == pos])
                              for name in rows[0]['models']} for pos in manifest['positions']},
            'point_mae_fold_wins_vs_repaired': {name: sum(r['models'][name]['all']['mae'] < r['models']['repaired']['all']['mae'] for r in rows)
                                               for name in ['role', 'context', 'workload_td']},
            'fold_position_count': len(rows)}
    evidence = {'run_directory': str(args.run), 'manifest': manifest,
                'controls_manifest': json.loads((args.run / 'controls-blend/manifest.json').read_text()),
                'data_audit': json.loads((args.run / 'data-audit.json').read_text()),
                'groups': groups, 'fold_results': results, 'control_results': controls}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(compact(evidence), indent=2, allow_nan=False) + '\n')
    for group, data in groups.items():
        print(group)
        for name in ['rolling_prior', 'position_mean', 'prior_season_mean', 'bayesian_conditional',
                     'gbm_bayesian_blend', 'repaired', 'role', 'context', 'workload_td', 'repaired_conformal', 'repaired_empirical']:
            m = data['models'][name]
            print(f"{name}: N={m['n']} MAE={m['mae']:.4f} RMSE={m['rmse']:.4f} "
                  f"coverage80={m.get('coverage80')} CRPS={m.get('crps_grid201')}")


if __name__ == '__main__':
    main()
