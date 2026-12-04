"""Chronological MAPIE CQR and Gaussian copulas for bounded CPU workloads.

CQR intervals are not full predictive distributions. Copula marginals must be
supplied separately as inverse CDFs. Coverage under temporal drift is empirical,
not the exchangeable-data finite-sample theorem.
"""
from dataclasses import dataclass
from typing import Callable, Sequence

import numpy as np
from scipy.special import ndtr
from threadpoolctl import threadpool_limits

from .lakehouse import utc


def _times(values):
    return tuple(utc(value) for value in values)


def _matrix(values, max_rows=100_000):
    array = np.asarray(values)
    if array.ndim != 2 or not 0 < len(array) <= max_rows or not 0 < array.shape[1] <= 128:
        raise ValueError("matrix must have 1..100000 rows and 1..128 features")
    array = array.astype(np.float32, copy=False)
    if not np.isfinite(array).all():
        raise ValueError("features must be finite; fit any imputer on training only")
    return array


@dataclass(frozen=True)
class TemporalBlock:
    x: np.ndarray
    y: np.ndarray
    event_ids: Sequence[str]
    decision_at: Sequence
    feature_available_at: Sequence
    label_available_at: Sequence

    def checked(self):
        x = _matrix(self.x)
        y = np.asarray(self.y, dtype=np.float64)
        if y.shape != (len(x),) or not np.isfinite(y).all():
            raise ValueError("one finite outcome is required per row")
        decisions, features, labels = map(_times, (
            self.decision_at, self.feature_available_at, self.label_available_at))
        if any(len(v) != len(x) for v in (self.event_ids, decisions, features, labels)):
            raise ValueError("temporal metadata length mismatch")
        if any(not isinstance(e, str) or not e for e in self.event_ids):
            raise ValueError("event identities must be nonempty strings")
        if any(f > d for f, d in zip(features, decisions)):
            raise ValueError("feature unavailable at historical decision")
        return x, y, decisions, labels


class ChronologicalCQR:
    """Fits quantile trees on past events; reserves separate later calibration.

    All feature names are supplied explicitly; callers must use the odds-free
    base-feature registry. Labels are never extracted from a feature matrix.
    """

    def __init__(self, confidence=0.9, seed=17):
        if not 0 < confidence < 1:
            raise ValueError("confidence must be between zero and one")
        self.confidence = confidence
        self.seed = seed
        self.model = None

    def fit(self, training: TemporalBlock, calibration: TemporalBlock, *, as_of):
        from lightgbm import LGBMRegressor
        from mapie.regression import ConformalizedQuantileRegressor

        tx, ty, td, tl = training.checked()
        cx, cy, cd, cl = calibration.checked()
        cutoff = utc(as_of)
        if tx.shape[1] != cx.shape[1]:
            raise ValueError("training/calibration feature mismatch")
        if set(training.event_ids) & set(calibration.event_ids):
            raise ValueError("events cannot overlap training and calibration")
        if max(td) >= min(cd) or max(tl) > min(cd):
            raise ValueError("training decisions and labels must precede calibration")
        if max(cd) > cutoff or max(cl) > cutoff:
            raise ValueError("calibration data unavailable at fit cutoff")
        # MAPIE requires sufficient calibration examples for finite quantiles.
        if len(cy) < int(np.ceil(1 / ((1 - self.confidence) / 2))):
            raise ValueError("insufficient calibration rows for finite CQR bounds")
        estimator = LGBMRegressor(objective="quantile", alpha=0.5, n_estimators=100,
            num_leaves=15, max_depth=5, min_child_samples=20, max_bin=63,
            learning_rate=0.05, n_jobs=2, random_state=self.seed,
            deterministic=True, force_col_wise=True, verbosity=-1)
        candidate = ConformalizedQuantileRegressor(estimator,
            confidence_level=self.confidence, prefit=False)
        with threadpool_limits(limits=2):
            candidate.fit(tx, ty).conformalize(cx, cy)
        self.model = candidate
        self.cutoff = cutoff
        self.last_decision = max(cd)
        self.used_events = set(training.event_ids) | set(calibration.event_ids)
        self.n_features = tx.shape[1]
        return self

    def predict(self, x, *, event_ids, decision_at, feature_available_at):
        if self.model is None:
            raise ValueError("fit and calibrate before prediction")
        x = _matrix(x)
        decisions, features = _times(decision_at), _times(feature_available_at)
        if x.shape[1] != self.n_features or any(len(v) != len(x) for v in (event_ids, decisions, features)):
            raise ValueError("prediction metadata or feature shape mismatch")
        if set(event_ids) & self.used_events:
            raise ValueError("prediction events overlap fitting/calibration")
        if any(d < self.cutoff or d <= self.last_decision for d in decisions):
            raise ValueError("prediction must follow calibration and model availability")
        if any(f > d for f, d in zip(features, decisions)):
            raise ValueError("prediction feature unavailable at decision")
        with threadpool_limits(limits=2):
            point, interval = self.model.predict_interval(x, symmetric_correction=True)
        bounds = np.asarray(interval)[:, :, 0]
        if not np.isfinite(bounds).all():
            raise ValueError("nonfinite CQR output")
        # Widen crossed intervals, never shrink a conformal set by reordering.
        lower = np.minimum(bounds[:, 0], bounds[:, 1])
        upper = np.maximum(bounds[:, 0], bounds[:, 1])
        return np.asarray(point), np.column_stack((lower, upper))


def interval_metrics(y, intervals):
    y, bounds = np.asarray(y, dtype=float), np.asarray(intervals, dtype=float)
    if y.ndim != 1 or not len(y) or bounds.shape != (len(y), 2):
        raise ValueError("one interval is required per outcome")
    if not np.isfinite(y).all() or not np.isfinite(bounds).all() or np.any(bounds[:, 0] > bounds[:, 1]):
        raise ValueError("invalid outcomes or intervals")
    return {"coverage": float(np.mean((bounds[:, 0] <= y) & (y <= bounds[:, 1]))),
            "mean_width": float(np.mean(bounds[:, 1] - bounds[:, 0])), "rows": len(y)}


class GaussianCopula:
    """A supplied latent-normal correlation with separately validated marginals.

    Does not equate observed Pearson correlations to latent correlations or
    infer a full marginal CDF from two conformal interval endpoints.
    """

    def __init__(self, correlation, inverse_cdfs: Sequence[Callable], *, seed=17):
        r = np.asarray(correlation, dtype=np.float64)
        d = len(inverse_cdfs)
        if not 1 <= d <= 128 or r.shape != (d, d) or not np.isfinite(r).all():
            raise ValueError("invalid bounded correlation shape")
        if not np.allclose(r, r.T, atol=1e-10) or not np.allclose(np.diag(r), 1, atol=1e-10):
            raise ValueError("correlation must be symmetric with unit diagonal")
        eigenvalues, vectors = np.linalg.eigh(r)
        if eigenvalues.min() < -1e-10:
            raise ValueError("correlation must be positive semidefinite")
        self.factor = vectors @ np.diag(np.sqrt(np.maximum(eigenvalues, 0)))
        self.inverse_cdfs = tuple(inverse_cdfs)
        self.seed = seed

    def batches(self, samples, *, batch_size=4096):
        if type(samples) is not int or not 1 <= samples <= 10_000_000:
            raise ValueError("samples must be in 1..10000000")
        if type(batch_size) is not int or not 1 <= batch_size <= 65536:
            raise ValueError("batch_size must be in 1..65536")
        rng = np.random.default_rng(self.seed)
        for start in range(0, samples, batch_size):
            n = min(batch_size, samples - start)
            with threadpool_limits(limits=2):
                uniforms = ndtr(rng.standard_normal((n, len(self.inverse_cdfs))) @ self.factor.T)
            uniforms = np.clip(uniforms, np.finfo(float).eps, 1 - np.finfo(float).eps)
            output = np.empty_like(uniforms)
            for column, inverse in enumerate(self.inverse_cdfs):
                values = np.asarray(inverse(uniforms[:, column]), dtype=float)
                if values.shape != (n,) or not np.isfinite(values).all():
                    raise ValueError("inverse CDF must return one finite value per sample")
                output[:, column] = values
            yield output
