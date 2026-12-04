from datetime import datetime, timedelta, timezone
import numpy as np
import polars as pl
import pytest
from sports_meta.markets import (power_devig, shin_devig, fit_meta,
                                 fit_market_anchored_meta, predict_meta)


@pytest.mark.parametrize("devig", [power_devig, shin_devig])
def test_devig_probability_axioms(devig):
    assert devig([1.9, 1.9]) == pytest.approx([.5, .5])
    assert devig([2., 2.]) == pytest.approx([.5, .5])
    p = devig([2., 3., 4.])
    assert p.sum() == pytest.approx(1) and np.all(p > 0) and p[0] > p[1] > p[2]
    for odds in ([3., 3.], [1., 2.], [np.nan, 2.]):
        with pytest.raises(ValueError):
            devig(odds)


def meta_rows():
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    return pl.DataFrame([dict(sample_id=str(i), event_id=str(i), event_time=base + timedelta(days=i, hours=1),
        decision_at=base + timedelta(days=i), base_training_cutoff=base - timedelta(days=1),
        base_calibration_cutoff=base - timedelta(hours=1), base_oof=True, base_calibrated=True,
        market_available_at=base + timedelta(days=i, minutes=-1), outcome=i % 2,
        outcome_available_at=base + timedelta(days=i, hours=4),
        fundamental=.3 if i % 2 == 0 else .7, market=.4 if i % 2 == 0 else .6) for i in range(12)])


def test_meta_future_cutoff_and_overlap():
    data = meta_rows()
    model = fit_meta(data.head(8), ["fundamental"], ["market"], fit_cutoff="2024-01-08T06:00:00Z")
    result = predict_meta(model, data.tail(4))
    assert result.num_rows == 4
    assert all(0 < row["probability"] < 1 for row in result.to_pylist())
    with pytest.raises(ValueError):
        predict_meta(model, data.head(1))
    with pytest.raises(ValueError):
        fit_meta(data.with_columns(pl.lit(False).alias("base_oof")), ["fundamental"], ["market"],
                 fit_cutoff="2024-02-01T00:00:00Z")
    with pytest.raises(ValueError):
        fit_meta(data.with_columns((pl.col("decision_at") + pl.duration(hours=1)).alias("market_available_at")),
                 ["fundamental"], ["market"], fit_cutoff="2024-02-01T00:00:00Z")
    changed = data.with_columns(pl.when(pl.col("sample_id").cast(pl.Int64) >= 8).then(1-pl.col("outcome"))
                               .otherwise(pl.col("outcome")).alias("outcome"))
    unchanged = fit_meta(changed, ["fundamental"], ["market"], fit_cutoff="2024-01-08T06:00:00Z")
    assert model.estimator.coef_ == pytest.approx(unchanged.estimator.coef_)


def test_market_anchored_meta_sharp_market_noisy_base_preserves_brier_and_slope():
    rng = np.random.default_rng(42)
    n = 400
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    z_market = rng.normal(0.0, 1.0, size=n)
    p_market = 1.0 / (1.0 + np.exp(-z_market))
    z_base = z_market + rng.normal(0.0, 1.5, size=n)
    p_base = 1.0 / (1.0 + np.exp(-z_base))
    outcomes = rng.binomial(1, p_market)
    rows = [
        dict(
            sample_id=str(i), event_id=str(i),
            event_time=base + timedelta(days=i, hours=1),
            decision_at=base + timedelta(days=i),
            base_training_cutoff=base - timedelta(days=1),
            base_calibration_cutoff=base - timedelta(hours=1),
            base_oof=True, base_calibrated=True,
            market_available_at=base + timedelta(days=i, minutes=-1),
            outcome=int(outcomes[i]),
            outcome_available_at=base + timedelta(days=i, hours=4),
            fundamental=float(p_base[i]),
            market=float(p_market[i]),
        )
        for i in range(n)
    ]
    frame = pl.DataFrame(rows)
    train, test = frame.head(200), frame.tail(200)
    cutoff = base + timedelta(days=199, hours=12)
    model = fit_market_anchored_meta(train, ["fundamental"], "market", fit_cutoff=cutoff, l2_penalty=500.0)
    pred = pl.from_arrow(predict_meta(model, test))
    p_pred = pred["probability"].to_numpy()
    p_mkt_test = test["market"].to_numpy()
    y_test = test["outcome"].to_numpy()

    brier_anchored = float(np.mean((p_pred - y_test) ** 2))
    brier_market = float(np.mean((p_mkt_test - y_test) ** 2))
    assert brier_anchored <= brier_market + 1e-3

    # Check logit slope relative to sharp market is not compressed < 1
    z_pred = np.log(np.clip(p_pred, 1e-6, 1 - 1e-6) / (1 - np.clip(p_pred, 1e-6, 1 - 1e-6)))
    z_mkt_test = np.log(np.clip(p_mkt_test, 1e-6, 1 - 1e-6) / (1 - np.clip(p_mkt_test, 1e-6, 1 - 1e-6)))
    slope = float(np.cov(z_pred, z_mkt_test, ddof=0)[0, 1] / np.var(z_mkt_test))
    assert slope >= 0.99

    with pytest.raises(ValueError):
        predict_meta(model, train.head(1))
