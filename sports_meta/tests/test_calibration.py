from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from scipy.special import ndtri

from sports_meta.calibration import ChronologicalCQR, GaussianCopula, TemporalBlock, interval_metrics


def block(start, n, prefix, seed=7):
    rng = np.random.default_rng(seed)
    x = rng.normal(size=(n, 2))
    y = 2 * x[:, 0] + rng.normal(size=n)
    base = datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(days=start)
    decisions = [base + timedelta(minutes=i) for i in range(n)]
    return TemporalBlock(x, y, [f"{prefix}-{i}" for i in range(n)], decisions,
                         [d - timedelta(hours=1) for d in decisions],
                         [d + timedelta(hours=1) for d in decisions])


def test_temporal_guards_and_synthetic_calibration():
    train, cal, future = block(0, 120, "train"), block(3, 40, "cal"), block(6, 60, "test")
    model = ChronologicalCQR(confidence=0.9).fit(train, cal, as_of="2024-01-06T00:00:00Z")
    point, intervals = model.predict(future.x, event_ids=future.event_ids, decision_at=future.decision_at,
                                     feature_available_at=future.feature_available_at)
    metrics = interval_metrics(future.y, intervals)
    assert point.shape == (60,) and intervals.shape == (60, 2)
    assert 0 <= metrics["coverage"] <= 1 and metrics["mean_width"] > 0
    with pytest.raises(ValueError):
        model.predict(future.x, event_ids=train.event_ids[:60], decision_at=future.decision_at,
                      feature_available_at=future.feature_available_at)
    late = list(train.feature_available_at)
    late[0] = train.decision_at[0] + timedelta(seconds=1)
    with pytest.raises(ValueError, match="feature unavailable"):
        TemporalBlock(train.x, train.y, train.event_ids, train.decision_at, late, train.label_available_at).checked()
    late_label = list(train.label_available_at)
    late_label[0] = cal.decision_at[0] + timedelta(seconds=1)
    with pytest.raises(ValueError, match="precede calibration"):
        ChronologicalCQR().fit(TemporalBlock(train.x, train.y, train.event_ids, train.decision_at,
                                             train.feature_available_at, late_label), cal,
                               as_of="2024-01-06T00:00:00Z")
    with pytest.raises(ValueError, match="overlap"):
        ChronologicalCQR().fit(train, TemporalBlock(cal.x, cal.y, train.event_ids[:40], cal.decision_at,
                                                    cal.feature_available_at, cal.label_available_at),
                               as_of="2024-01-06T00:00:00Z")


def test_copula_marginals_and_latent_correlation():
    copula = GaussianCopula([[1, .6], [.6, 1]], [ndtri, ndtri], seed=42)
    sample = np.concatenate(list(copula.batches(20000, batch_size=2000)))
    assert np.all(np.abs(sample.mean(axis=0)) < 0.05)
    assert np.all(np.abs(sample.std(axis=0) - 1) < 0.05)
    assert abs(np.corrcoef(sample.T)[0, 1] - .6) < .04
    with pytest.raises(ValueError, match="positive semidefinite"):
        GaussianCopula([[1, 1.1], [1.1, 1]], [ndtri, ndtri])
