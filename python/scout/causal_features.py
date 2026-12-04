"""Weekly-cutoff features shared by training, replay, and forecast issuance.

All games in the target week are excluded, including same-week other players.
Missing statistical rows are unknown participation, never synthesized DNPs.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

SCHEMA_VERSION = 'causal-offense-v1'
FEATURES = [
    'week', 'season', 'games_prev', 'prev_points', 'roll4_points', 'roll4_points_sd',
    'season_points_avg', 'career_points_avg', 'career_points_sd',
    'prev_touches', 'roll4_touches', 'season_touches_avg',
    'prev_targets', 'roll4_targets', 'season_targets_avg',
    'prev_pass_attempts', 'roll4_pass_attempts', 'season_pass_attempts_avg',
    'prev_yards', 'roll4_yards', 'season_yards_avg', 'opp_allow_roll4', 'opp_allow_season',
]
ROLE_COLUMNS = ['carries', 'receptions', 'target_share', 'air_yards_share',
                'passing_tds', 'rushing_tds', 'receiving_tds']
ROLE_FEATURES = [f'roll4_{c}' for c in ROLE_COLUMNS] + ['games_since_last', 'role_missing']


def _prior_join(rows, observed, by, values):
    """Strictly earlier weekly aggregates, preserving original row order."""
    left = rows[by + ['_period']].copy()
    left['_row'] = np.arange(len(left))
    if observed.empty:
        return pd.DataFrame(np.nan, index=rows.index, columns=values)
    joined = pd.merge_asof(left.sort_values('_period'),
                           observed[by + ['_period'] + values].sort_values('_period'),
                           on='_period', by=by, allow_exact_matches=False)
    return joined.sort_values('_row')[values].set_axis(rows.index)


def make_offense_features(data):
    required = ['player_id', 'position', 'team', 'opponent_team', 'season', 'week',
                'points', 'touches', 'targets', 'attempts', 'yards']
    missing = set(required) - set(data.columns)
    if missing:
        raise ValueError(f'Missing feature input columns: {sorted(missing)}')
    d = data.sort_values(['player_id', 'season', 'week']).reset_index(drop=True).copy()
    if d.duplicated(['player_id', 'season', 'week']).any():
        raise ValueError('Duplicate player-season-week feature input')
    d['_period'] = (d.season.astype(int) * 100 + d.week.astype(int)).astype('int64')
    observed = d[d.points.notna()].copy()
    # Same-week other games cannot affect cold-start or opponent priors.
    observed['_squared'] = observed.points ** 2
    prior = observed.groupby(['position', '_period'], as_index=False).agg(
        _sum=('points', 'sum'), _count=('points', 'count'), _sq=('_squared', 'sum'))
    prior[['_sum', '_count', '_sq']] = prior.groupby('position')[['_sum', '_count', '_sq']].cumsum()
    prior['_prior_mean'] = prior._sum / prior._count
    prior['_prior_sd'] = np.sqrt(((prior._sq - prior._sum ** 2 / prior._count) /
                                 (prior._count - 1).replace(0, np.nan)).clip(lower=0))
    priors = _prior_join(d, prior, ['position'], ['_prior_mean', '_prior_sd']).fillna(0)
    d['cold_start'] = d.groupby('player_id').cumcount().eq(0)
    # Rolling windows deliberately span seasons; seasonal averages reset.
    for source, target in [('points', 'points'), ('touches', 'touches'),
                           ('targets', 'targets'), ('attempts', 'pass_attempts'),
                           ('yards', 'yards')]:
        group = d.groupby('player_id')[source]
        d['prev_' + target] = group.shift(1)
        d['roll4_' + target] = group.transform(lambda s: s.shift(1).rolling(4, min_periods=1).mean())
        d['season_' + target + '_avg'] = d.groupby(['player_id', 'season'])[source].transform(
            lambda s: s.shift(1).expanding(min_periods=1).mean())
    group = d.groupby('player_id').points
    d['career_points_avg'] = group.transform(lambda s: s.shift(1).expanding(min_periods=1).mean()).fillna(priors._prior_mean)
    d['career_points_sd'] = group.transform(lambda s: s.shift(1).expanding(min_periods=2).std()).fillna(priors._prior_sd)
    d['roll4_points_sd'] = group.transform(lambda s: s.shift(1).rolling(4, min_periods=2).std()).fillna(d.career_points_sd)
    d['games_prev'] = d.groupby('player_id').cumcount()
    for name in ['prev_points', 'roll4_points', 'season_points_avg']:
        d[name] = d[name].fillna(d.career_points_avg)
    # Weekly position totals allowed, joined to the scheduled target opponent.
    allowed = observed.groupby(['season', 'opponent_team', 'position', '_period'], as_index=False).points.sum()
    group = allowed.groupby(['season', 'opponent_team', 'position']).points
    allowed['opp_allow_roll4'] = group.transform(lambda s: s.rolling(4, min_periods=1).mean())
    allowed['opp_allow_season'] = group.transform(lambda s: s.expanding(min_periods=1).mean())
    context = _prior_join(d, allowed, ['season', 'opponent_team', 'position'],
                          ['opp_allow_roll4', 'opp_allow_season'])
    for name in context:
        d[name] = context[name].fillna(priors._prior_mean)
    missing_role = []
    for name in ROLE_COLUMNS:
        if name not in d:
            d[name] = np.nan
        d[name] = pd.to_numeric(d[name], errors='coerce')
        d['roll4_' + name] = d.groupby('player_id')[name].transform(
            lambda s: s.shift(1).rolling(4, min_periods=1).mean())
        missing_role.append(d['roll4_' + name].isna())
    d['role_missing'] = pd.concat(missing_role, axis=1).any(axis=1).astype(int)
    # Gap in schedule weeks (offseason resets); no target-game usage is read.
    previous_week = d.groupby(['player_id', 'season']).week.shift(1)
    d['games_since_last'] = d.week - previous_week
    d[FEATURES + ROLE_FEATURES] = d[FEATURES + ROLE_FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0)
    return d.drop(columns=['_period'])


def forecast_features(history, identities, season, week):
    """Identities must come from an as-of roster or explicitly degraded prior roster.

    Unknown outcomes stay null; future history is rejected instead of silently
    accepted. Forecast identities contain no target labels or target usage.
    """
    if ((history.season > season) | ((history.season == season) & (history.week >= week))).any():
        raise ValueError('Forecast history contains target/future outcomes')
    keys = ['player_id', 'position', 'team', 'opponent_team']
    requests = identities[keys + [c for c in ['player_display_name', 'game_id'] if c in identities]].copy()
    requests['season'] = season
    requests['week'] = week
    for name in ['points', 'touches', 'targets', 'attempts', 'yards'] + ROLE_COLUMNS:
        requests[name] = np.nan
    frame = make_offense_features(pd.concat([history, requests], ignore_index=True, sort=False))
    return frame[(frame.season == season) & (frame.week == week)].reset_index(drop=True)
