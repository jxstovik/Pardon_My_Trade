"""Deterministic synthetic integration of the five phases, never betting advice."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import numpy as np
import polars as pl
from scipy.special import expit
from sklearn.linear_model import LogisticRegression

from .calibration import ChronologicalCQR, GaussianCopula, TemporalBlock, interval_metrics
from .lakehouse import Lakehouse
from .markets import fit_meta, predict_meta, power_devig, shin_devig
from .news import FixtureNewsBackend, NewsDocument, triage_news
from .optimization import Player, optimize_lineup, quarter_kelly, kelly_monte_carlo
from .training import walk_forward_oof


def run_demo(output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(17)
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    rows = []
    for i in range(220):
        decision = base + timedelta(days=i)
        form = float(rng.normal())
        rows.append(dict(sample_id=f"sample-{i}", event_id=f"event-{i}",
            event_time=decision + timedelta(hours=1), decision_at=decision,
            label=float(3 * form + rng.normal()), label_available_at=decision + timedelta(hours=4),
            form=form, form_available_at=decision - timedelta(hours=1)))
    data = pl.DataFrame(rows)
    # Persist the exact synthetic inputs and load fixture source contracts.
    data.write_parquet(output / "synthetic-training.parquet")
    with Lakehouse(output / "lake") as lake:
        with (Path(__file__).parent / "fixtures/nfl.jsonl").open() as source:
            for line in source:
                record = json.loads(line)
                lake.ingest(record.pop("table"), [record])
    article = NewsDocument("synthetic-news", "fixture", "Alex Example has been ruled out.", base)
    news = triage_news(article, FixtureNewsBackend({"summary": "Alex is unavailable.",
        "assessments": [{"player_name": "Alex Example", "event_type": "injury",
                         "availability_probabilities": {"active": 0.0, "limited": 0.0, "out": 1.0},
                         "evidence_quote": "Alex Example has been ruled out."}]}), generated_at=base)
    oof = walk_forward_oof(data, ["form"], allowed_features={"form"},
                          min_train_events=40, validation_events=20)
    pl.from_arrow(oof["oof"]).write_parquet(output / "oof.parquet")
    predictions = pl.from_arrow(oof["oof"]).filter(pl.col("model_id") == "lightgbm-v1").sort("decision_at")
    # Fit a probability calibrator on EARLIER OOF scores, reserve later OOF
    # outcomes for meta training, and keep still later events for evaluation.
    calibrate = predictions.head(60)
    calibrator = LogisticRegression(C=1.0, solver="liblinear", random_state=17).fit(
        calibrate["prediction"].to_numpy().reshape(-1, 1), (calibrate["label"].to_numpy() > 0).astype(int))
    calibration_cutoff = calibrate["label_available_at"].max()
    rest = predictions.slice(60).join(data.select("sample_id", "event_time", "form"), on="sample_id").sort("decision_at")
    base_probabilities = calibrator.predict_proba(rest["prediction"].to_numpy().reshape(-1, 1))[:, 1]
    market_rows = []
    for row, probability in zip(rest.to_dicts(), base_probabilities):
        market_fair = float(expit(row["form"] * 1.5))
        odds = [1 / (market_fair * 1.03), 1 / ((1 - market_fair) * 1.03)]
        # Keep demonstration prices valid even in synthetic tails.
        if min(odds) <= 1:
            odds = [1 / (np.clip(market_fair, .05, .95) * 1.03),
                    1 / ((1 - np.clip(market_fair, .05, .95)) * 1.03)]
        market_rows.append(dict(sample_id=row["sample_id"], event_id=row["event_id"],
            event_time=row["event_time"], decision_at=row["decision_at"],
            base_training_cutoff=row["train_cutoff"], base_calibration_cutoff=calibration_cutoff,
            base_oof=True, base_calibrated=True, market_available_at=row["decision_at"] - timedelta(minutes=1),
            outcome=int(row["label"] > 0), outcome_available_at=row["label_available_at"],
            base_probability=float(probability), market_probability=float(power_devig(odds)[0])))
    meta_data = pl.DataFrame(market_rows)
    fit_rows, future_rows = meta_data.head(60), meta_data.slice(60)
    meta = fit_meta(fit_rows, ["base_probability"], ["market_probability"],
                    fit_cutoff=fit_rows["outcome_available_at"].max())
    meta_predictions = pl.from_arrow(predict_meta(meta, future_rows))
    meta_predictions.write_parquet(output / "meta-predictions.parquet")
    def block(frame):
        return TemporalBlock(frame.select("form").to_numpy(), frame["label"].to_numpy(),
            frame["event_id"].to_list(), frame["decision_at"].to_list(),
            frame["form_available_at"].to_list(), frame["label_available_at"].to_list())
    train, cal, test = block(data.head(100)), block(data.slice(100, 60)), block(data.slice(160))
    cqr = ChronologicalCQR().fit(train, cal, as_of=max(cal.label_available_at))
    point, bounds = cqr.predict(test.x, event_ids=test.event_ids, decision_at=test.decision_at,
                               feature_available_at=test.feature_available_at)
    probabilities = meta_predictions["probability"].head(2).to_numpy()
    # For this synthetic example only, declare a latent correlation of .35.
    # Calibrated intervals themselves are NOT used as marginal distributions.
    copula = GaussianCopula([[1., .35], [.35, 1.]], [lambda u: u, lambda u: u])
    uniforms = np.concatenate(list(copula.batches(10000)))
    returns = np.where(uniforms < probabilities, 1.0, -1.0)
    allocation = quarter_kelly(returns)
    decision = test.decision_at[0]
    players = [Player(f"p{i}", f"team{i % 3}", ("A" if i < 3 else "B",),
                      5000 + 250 * i, float(20 + point[i]), decision - timedelta(minutes=1),
                      decision + timedelta(hours=1)) for i in range(6)]
    lineup = optimize_lineup(players, [("A",), ("B",)], salary_cap=11500,
                            decision_at=decision, max_per_team=1)
    report = {"data_kind": "synthetic integration fixture; not real betting performance",
        "rows": data.height, "news": news.as_dict(), "oof_rows": oof["oof"].num_rows,
        "folds": oof["folds"], "cqr": interval_metrics(test.y, bounds),
        "meta_brier": float(np.mean((meta_predictions["probability"].to_numpy() - future_rows["outcome"].to_numpy())**2)),
        "meta_evaluation_rows": future_rows.height, "shin_example": shin_devig([1.9, 1.9]).tolist(),
        "lineup": lineup, "quarter_kelly": {k: v.tolist() if isinstance(v, np.ndarray) else v for k, v in allocation.items()},
        "kelly_simulation": kelly_monte_carlo(returns, allocation)}
    (output / "report.json").write_text(json.dumps(report, indent=2))
    return report
