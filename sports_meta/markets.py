"""Odds conversion and a separately trained chronological market meta-learner.

Base inputs must be explicitly calibrated binary probabilities, with OOF and
calibration provenance. Interval endpoints are never interpreted as a CDF.
"""
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import numpy as np
import polars as pl
import pyarrow as pa
from scipy.optimize import brentq, minimize
from scipy.special import expit
from .lakehouse import utc


def _implied(decimal_odds):
    odds = np.asarray(decimal_odds, dtype=np.float64)
    if odds.ndim != 1 or not 2 <= odds.size <= 100 or not np.isfinite(odds).all() or (odds <= 1).any():
        raise ValueError("supply two to one hundred finite decimal odds greater than one")
    q = 1.0 / odds
    margin = float(q.sum())
    if margin < 1.0 - 1e-12:
        raise ValueError("underround is not supported by overround removal")
    return q, margin


def power_devig(decimal_odds):
    q, margin = _implied(decimal_odds)
    if abs(margin - 1) <= 1e-12:
        return q / margin
    upper = 2.0
    while np.power(q, upper).sum() > 1 and upper < 1e9:
        upper *= 2
    exponent = brentq(lambda power: float(np.power(q, power).sum()) - 1, 1, upper, xtol=1e-12)
    p = np.power(q, exponent)
    return p / p.sum()


def shin_devig(decimal_odds):
    q, margin = _implied(decimal_odds)
    if abs(margin - 1) <= 1e-12:
        return q / margin
    squared = q * q / margin
    def probabilities(insider):
        # Algebraically stable even when insider approaches one.
        return 2 * squared / (np.sqrt(insider * insider + 4 * (1 - insider) * squared) + insider)
    insider = brentq(lambda z: float(probabilities(z).sum()) - 1, 0, 1, xtol=1e-12)
    p = probabilities(insider)
    return p / p.sum()


def _frame(data, max_rows=100_000):
    if not 1 <= max_rows <= 100_000:
        raise ValueError("at most one hundred thousand rows")
    if isinstance(data, pa.Table):
        if not 1 <= data.num_rows <= max_rows:
            raise ValueError("bounded nonempty meta data required")
        return pl.from_arrow(data)
    if isinstance(data, pl.DataFrame) and 1 <= data.height <= max_rows:
        return data
    raise ValueError("supply a bounded Arrow Table or Polars DataFrame")


def _validate(frame, base_columns, market_columns, *, training):
    columns = list(base_columns) + list(market_columns)
    if not base_columns or not market_columns or len(columns) > 16 or len(set(columns)) != len(columns):
        raise ValueError("choose distinct base and market probability columns, at most sixteen")
    names = ["sample_id", "event_id", "event_time", "decision_at", "base_training_cutoff",
             "base_calibration_cutoff", "base_oof", "base_calibrated", "market_available_at"]
    if training:
        names += ["outcome", "outcome_available_at"]
    if any(name not in frame.columns for name in names + columns):
        raise ValueError(f"required meta columns: {names + columns}")
    frame = frame.select(names + columns)
    if any(frame[name].null_count() for name in frame.columns):
        raise ValueError("meta inputs require complete provenance and probabilities")
    if frame["sample_id"].n_unique() != frame.height:
        raise ValueError("meta sample identities must be unique")
    for name in ("sample_id", "event_id"):
        if frame[name].dtype != pl.String or frame.filter(pl.col(name).str.strip_chars() == "").height:
            raise ValueError("meta identities must be nonempty strings")
    temporal = [name for name in names if name.endswith("_at") or name.endswith("_cutoff") or name == "event_time"]
    for name in temporal:
        frame = frame.with_columns(pl.Series(name, [utc(value) for value in frame[name].to_list()], dtype=pl.Datetime("us", "UTC")))
    if frame["base_oof"].dtype != pl.Boolean or not frame["base_oof"].all() or frame["base_calibrated"].dtype != pl.Boolean or not frame["base_calibrated"].all():
        raise ValueError("base probabilities require OOF and calibrated provenance")
    if frame.filter((pl.col("base_training_cutoff") >= pl.col("decision_at")) |
                    (pl.col("base_calibration_cutoff") >= pl.col("decision_at")) |
                    (pl.col("market_available_at") > pl.col("decision_at")) |
                    (pl.col("decision_at") > pl.col("event_time"))).height:
        raise ValueError("meta input violates decision-time availability")
    for name in columns:
        if not frame[name].dtype.is_numeric():
            raise ValueError("probability columns must be numeric")
    values = frame.select(pl.col(columns).cast(pl.Float64)).to_numpy(order="c")
    if not np.isfinite(values).all() or ((values < 0) | (values > 1)).any():
        raise ValueError("explicit calibrated probabilities must lie in [0,1]")
    if training:
        if not frame["outcome"].dtype.is_numeric() or not set(frame["outcome"].unique().to_list()) <= {0, 1}:
            raise ValueError("meta outcome must be binary")
        if frame.filter(pl.col("outcome_available_at") < pl.col("event_time")).height:
            raise ValueError("outcomes cannot be available before events")
    return frame


def _logits(frame, columns):
    probabilities = frame.select(pl.col(columns).cast(pl.Float64)).to_numpy(order="c")
    probabilities = np.clip(probabilities, 1e-6, 1 - 1e-6)
    return np.log(probabilities / (1 - probabilities))


@dataclass
class MetaModel:
    estimator: object
    base_columns: tuple
    market_columns: tuple
    fit_cutoff: datetime
    train_events: frozenset
    last_event_time: datetime
    artifact_sha256: str


def fit_meta(data, base_probability_columns, market_probability_columns, *, fit_cutoff, max_rows=100_000):
    from sklearn.linear_model import LogisticRegression
    from threadpoolctl import threadpool_limits
    cutoff = utc(fit_cutoff)
    frame = _validate(_frame(data, max_rows), base_probability_columns, market_probability_columns, training=True)
    frame = frame.filter((pl.col("outcome_available_at") <= cutoff) &
                         (pl.col("decision_at") < cutoff) & (pl.col("event_time") <= cutoff)).sort("event_time", "sample_id")
    if frame.height < 4 or frame["outcome"].n_unique() != 2:
        raise ValueError("meta fit requires at least four eligible rows and both outcomes")
    columns = list(base_probability_columns) + list(market_probability_columns)
    estimator = LogisticRegression(C=1.0, solver="liblinear", max_iter=200, random_state=17)
    with threadpool_limits(limits=2):
        estimator.fit(_logits(frame, columns), frame["outcome"].to_numpy())
    sink = pa.BufferOutputStream()
    table = frame.to_arrow()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table, max_chunksize=1000)
    digest = hashlib.sha256(sink.getvalue()).hexdigest()
    provenance = json.dumps(dict(data_sha256=digest, fit_cutoff=cutoff.isoformat(), columns=columns,
                                 algorithm="logistic-liblinear-C1-v1"), sort_keys=True)
    return MetaModel(estimator, tuple(base_probability_columns), tuple(market_probability_columns), cutoff,
                     frozenset(frame["event_id"].to_list()), frame["event_time"].max(),
                     hashlib.sha256(provenance.encode()).hexdigest())


@dataclass
class AnchoredMetaModel:
    weights: np.ndarray
    base_columns: tuple
    market_columns: tuple
    fit_cutoff: datetime
    train_events: frozenset
    last_event_time: datetime
    artifact_sha256: str
    l2_penalty: float = 500.0


def _fit_anchored_residuals(z_market, z_base, y, *, l2_penalty=500.0):
    if not np.isfinite(l2_penalty) or l2_penalty <= 0:
        raise ValueError("l2_penalty must be finite and positive")
    residuals = z_base - z_market[:, None]
    y_arr = np.asarray(y, dtype=np.float64)

    def objective(w):
        eta = z_market + residuals @ w
        loss = float(np.sum(np.logaddexp(0.0, eta) - y_arr * eta) + 0.5 * l2_penalty * np.dot(w, w))
        grad = residuals.T @ (expit(eta) - y_arr) + l2_penalty * w
        return loss, grad

    result = minimize(objective, np.zeros(residuals.shape[1], dtype=np.float64), method="L-BFGS-B", jac=True)
    return result.x


def predict_anchored_probabilities(weights, z_market, z_base):
    residuals = z_base - z_market[:, None]
    return expit(z_market + residuals @ weights)


def fit_market_anchored_meta(data, base_probability_columns, market_probability_column, *,
                             fit_cutoff, l2_penalty=500.0, max_rows=100_000):
    market_cols = [market_probability_column] if isinstance(market_probability_column, str) else list(market_probability_column)
    if len(market_cols) != 1:
        raise ValueError("market_anchored_meta requires exactly one market probability column")
    cutoff = utc(fit_cutoff)
    frame = _validate(_frame(data, max_rows), base_probability_columns, market_cols, training=True)
    frame = frame.filter((pl.col("outcome_available_at") <= cutoff) &
                         (pl.col("decision_at") < cutoff) & (pl.col("event_time") <= cutoff)).sort("event_time", "sample_id")
    if frame.height < 4 or frame["outcome"].n_unique() != 2:
        raise ValueError("meta fit requires at least four eligible rows and both outcomes")
    z_market = _logits(frame, market_cols).ravel()
    z_base = _logits(frame, list(base_probability_columns))
    weights = _fit_anchored_residuals(z_market, z_base, frame["outcome"].to_numpy(), l2_penalty=float(l2_penalty))
    sink = pa.BufferOutputStream()
    table = frame.to_arrow()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table, max_chunksize=1000)
    digest = hashlib.sha256(sink.getvalue()).hexdigest()
    provenance = json.dumps(dict(data_sha256=digest, fit_cutoff=cutoff.isoformat(),
                                 columns=list(base_probability_columns) + market_cols,
                                 l2_penalty=float(l2_penalty),
                                 algorithm="anchored-logistic-L2-v1"), sort_keys=True)
    return AnchoredMetaModel(weights, tuple(base_probability_columns), tuple(market_cols), cutoff,
                             frozenset(frame["event_id"].to_list()), frame["event_time"].max(),
                             hashlib.sha256(provenance.encode()).hexdigest(), float(l2_penalty))


def predict_meta(model, data):
    frame = _validate(_frame(data), model.base_columns, model.market_columns, training=False)
    if set(frame["event_id"].to_list()) & model.train_events:
        raise ValueError("meta inference events overlap fitted events")
    if frame.filter((pl.col("decision_at") <= model.fit_cutoff) | (pl.col("event_time") <= model.last_event_time)).height:
        raise ValueError("meta inference must follow the fit cutoff and fitted event groups")
    if isinstance(model, AnchoredMetaModel):
        probability = predict_anchored_probabilities(
            model.weights,
            _logits(frame, list(model.market_columns)).ravel(),
            _logits(frame, list(model.base_columns)),
        )
    else:
        from threadpoolctl import threadpool_limits
        with threadpool_limits(limits=2):
            probability = model.estimator.predict_proba(_logits(frame, list(model.base_columns) + list(model.market_columns)))[:, 1]
    return frame.select("sample_id", "event_id", "decision_at").with_columns(
        pl.Series("probability", probability), pl.lit(model.fit_cutoff).alias("meta_fit_cutoff"),
        pl.lit(model.artifact_sha256).alias("artifact_sha256")).to_arrow()


predict_market_anchored_meta = predict_meta
