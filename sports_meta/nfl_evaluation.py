"""Frozen retrospective NFL home-win research evaluation and paper forecasts.

Source contract: nflreadpy.load_schedules / nflreadr dictionary_schedules:
https://nflreadr.nflverse.com/articles/dictionary_schedules.html
Schedules supply season, game_id, gameday, gametime (US Eastern), home/away
teams and final scores; optional home/away_moneyline are American prices.
Archived revisions and quote timestamps are unproven. These outputs explicitly
carry RETROSPECTIVE_ASSUMPTIONS and cannot authorize wagering promotion.
"""
from collections import defaultdict, deque
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import hashlib
import heapq
import json
import math
import numpy as np
import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
from .lakehouse import utc
from .markets import power_devig, shin_devig, _fit_anchored_residuals, predict_anchored_probabilities

ASSUMPTION = "RETROSPECTIVE_ASSUMPTIONS"
FEATURES = ["elo_diff", "home_recent_for", "away_recent_for", "home_recent_against",
            "away_recent_against", "for_diff", "against_diff", "home_rest", "away_rest",
            "rest_diff", "home_games_known", "away_games_known", "home_indicator"]
CONFIG = {"training_seasons": [2010, 2021], "calibration_season": 2022,
          "validation_season": 2023, "holdout_seasons": [2024, 2025],
          "primary_model": "p_meta", "elo_k": 20, "elo_home_advantage": 65,
          "trailing_games": 5, "score_availability_hours_after_kickoff": 52,
          "decision_hours_before_kickoff": 1, "model_selection": "fixed_before_holdout"}
TEAM_ALIASES = {"STL": "LA", "LAR": "LA", "SD": "LAC", "OAK": "LV"}


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source(path):
    source = pq.ParquetFile(path)
    if not 1 <= source.metadata.num_rows <= 20_000:
        raise ValueError("bounded NFL schedule must contain 1..20000 rows")
    required = ["game_id", "season", "gameday", "gametime", "home_team", "away_team", "home_score", "away_score"]
    if not set(required) <= set(source.schema_arrow.names):
        raise ValueError(f"required schedule columns: {required}")
    selected = required + [name for name in ("home_moneyline", "away_moneyline", "location", "game_type") if name in source.schema_arrow.names]
    return pl.from_arrow(source.read(columns=selected))


def _kickoff(row):
    day = row["gameday"]
    if isinstance(day, datetime):
        day = day.date()
    if isinstance(day, str):
        day = date.fromisoformat(day[:10])
    clock = row["gametime"]
    if not day or not clock:
        raise ValueError("actual kickoff date and time are required; cannot fabricate noon")
    if isinstance(clock, str):
        clock = time.fromisoformat(clock)
    return datetime.combine(day, clock, ZoneInfo("America/New_York")).astimezone(timezone.utc)


def american_to_decimal(value):
    if value is None or not math.isfinite(float(value)) or abs(float(value)) < 100:
        return None
    value = float(value)
    return 1 + value / 100 if value > 0 else 1 + 100 / abs(value)


def build_features(schedule, *, as_of=None, horizon_days=14):
    """Generate only lagged results, never season aggregates or market features.

    For retrospective rows decision=kickoff-1h. For forward rows decision=as_of.
    Result availability is conservatively assumed kickoff+4h duration+48h lag.
    The assumption cannot establish historical publication/revision availability.
    """
    if not isinstance(schedule, pl.DataFrame) or schedule.height > 20_000:
        raise ValueError("bounded Polars schedule required")
    forecast_at = utc(as_of) if as_of is not None else None
    if not 1 <= horizon_days <= 30:
        raise ValueError("forecast horizon must be 1..30 days")
    games = []
    seen = set()
    for raw in schedule.to_dicts():
        row = dict(raw)
        if row["game_id"] in seen:
            raise ValueError("schedule game_id must be unique")
        seen.add(row["game_id"])
        # Missing kickoff rows are future unscheduled placeholders: skip explicitly.
        if not row.get("gameday") or not row.get("gametime"):
            continue
        row["event_time"] = _kickoff(row)
        row["settlement_time"] = row["event_time"] + timedelta(hours=52)
        for field in ("home_score", "away_score"):
            score = row.get(field)
            if score is not None and (not math.isfinite(float(score)) or float(score) < 0 or float(score) != int(float(score))):
                raise ValueError("scores must be nonnegative integers or unknown")
        row["completed"] = row.get("home_score") is not None and row.get("away_score") is not None
        games.append(row)
    games.sort(key=lambda row: (row["event_time"], row["game_id"]))
    ratings = defaultdict(lambda: 1500.0)
    histories = defaultdict(lambda: deque(maxlen=5))
    pending, output = [], []
    last_season = None
    def team(name):
        return TEAM_ALIASES.get(name, name)
    def apply(row):
        home, away = team(row["home_team"]), team(row["away_team"])
        hs, aws = float(row["home_score"]), float(row["away_score"])
        advantage = 0 if row.get("location") == "Neutral" else 65
        expected = 1 / (1 + 10 ** ((ratings[away] - ratings[home] - advantage) / 400))
        actual = 1.0 if hs > aws else 0.0 if hs < aws else .5
        delta = 20 * (actual - expected)
        ratings[home] += delta
        ratings[away] -= delta
        histories[home].append((hs, aws, row["event_time"], row["settlement_time"]))
        histories[away].append((aws, hs, row["event_time"], row["settlement_time"]))
    for serial, row in enumerate(games):
        event = row["event_time"]
        decision = forecast_at if forecast_at is not None and event >= forecast_at else event - timedelta(hours=1)
        # Forward history must never incorporate a result not available at as_of.
        knowledge_cutoff = min(decision, forecast_at) if forecast_at is not None else decision
        while pending and pending[0][0] <= knowledge_cutoff:
            _, _, finished = heapq.heappop(pending)
            apply(finished)
        if last_season is not None and row["season"] != last_season:
            for name in ratings:
                ratings[name] = .75 * ratings[name] + .25 * 1500
        last_season = row["season"]
        if forecast_at is not None:
            include = forecast_at <= event <= forecast_at + timedelta(days=horizon_days) and not row["completed"]
        else:
            include = row["completed"] and 2010 <= row["season"] <= 2025
        if include:
            home, away = team(row["home_team"]), team(row["away_team"])
            hh, ah = histories[home], histories[away]
            def mean(history, position):
                return float(np.mean([item[position] for item in history])) if history else None
            hf, af, ha, aa = mean(hh, 0), mean(ah, 0), mean(hh, 1), mean(ah, 1)
            scheduled_decision = event - timedelta(hours=1)
            hr = min(30., (scheduled_decision - hh[-1][2]).total_seconds() / 86400) if hh else None
            ar = min(30., (scheduled_decision - ah[-1][2]).total_seconds() / 86400) if ah else None
            latest = max([entry[3] for entry in list(hh) + list(ah)], default=None)
            hd, ad = american_to_decimal(row.get("home_moneyline")), american_to_decimal(row.get("away_moneyline"))
            market_power = market_shin = None
            if hd is not None and ad is not None:
                try:
                    market_power, market_shin = float(power_devig([hd, ad])[0]), float(shin_devig([hd, ad])[0])
                except ValueError:
                    # Unknown/underround archived pairs are ineligible market evidence.
                    hd = ad = None
            result = dict(event_id=row["game_id"], season=int(row["season"]), event_time=event,
                decision_at=decision, settlement_time=row["settlement_time"], home_team=row["home_team"],
                away_team=row["away_team"], home_score=row.get("home_score"), away_score=row.get("away_score"),
                outcome=(int(row["home_score"] > row["away_score"]) if row["completed"] and row["home_score"] != row["away_score"] else None),
                is_tie=row["completed"] and row["home_score"] == row["away_score"],
                home_decimal_odds=hd, away_decimal_odds=ad, p_market_power=market_power,
                p_market_shin=market_shin, feature_available_at=latest,
                availability_assumption=ASSUMPTION, elo_diff=ratings[home] - ratings[away],
                home_recent_for=hf, away_recent_for=af, home_recent_against=ha, away_recent_against=aa,
                for_diff=hf-af if hf is not None and af is not None else None,
                against_diff=ha-aa if ha is not None and aa is not None else None,
                home_rest=hr, away_rest=ar, rest_diff=hr-ar if hr is not None and ar is not None else None,
                home_games_known=len(hh), away_games_known=len(ah),
                home_indicator=0. if row.get("location") == "Neutral" else 1.)
            output.append(result)
        # No final outcome of the current game can affect its own feature row.
        if row["completed"] and (forecast_at is None or row["settlement_time"] <= forecast_at):
            heapq.heappush(pending, (row["settlement_time"], serial, row))
    if forecast_at is not None and len(output) > 64:
        raise ValueError("forecast exceeds bounded 64-game horizon")
    return pl.DataFrame(output, infer_schema_length=None) if output else pl.DataFrame()


def _logit(values):
    values = np.clip(values, 1e-6, 1 - 1e-6)
    return np.log(values / (1 - values)).reshape(-1, 1)


def _matrix(frame):
    return frame.select(pl.col(FEATURES).cast(pl.Float32)).to_numpy(order="c")


def _metrics(outcomes, probabilities):
    from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score, accuracy_score
    y, p = np.asarray(outcomes), np.clip(np.asarray(probabilities, dtype=float), 1e-9, 1-1e-9)
    bins = []
    indices = np.minimum((p * 10).astype(int), 9)
    for index in range(10):
        lower = index / 10
        mask = indices == index
        count = int(mask.sum())
        bins.append(dict(lower=round(float(lower), 1), upper=round(float(lower+.1), 1), count=count,
            mean_probability=float(p[mask].mean()) if count else None,
            observed_frequency=float(y[mask].mean()) if count else None))
    return dict(rows=len(y), brier=float(brier_score_loss(y, p)), log_loss=float(log_loss(y, p, labels=[0,1])),
                auc=float(roc_auc_score(y, p)) if len(set(y.tolist())) == 2 else None,
                accuracy=float(accuracy_score(y, p >= .5)), calibration_bins=bins)


def run_evaluation(schedule_path, artifacts_path):
    """Fit fixed 2010..2021, Platt 2022, optional market meta2023; test2024/25."""
    from sklearn.impute import SimpleImputer
    from sklearn.preprocessing import StandardScaler
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from lightgbm import LGBMClassifier
    from threadpoolctl import threadpool_limits
    import joblib
    source = Path(schedule_path)
    directory = Path(artifacts_path)
    directory.mkdir(parents=True, exist_ok=True)
    if (directory / "manifest.json").exists():
        raise ValueError("evaluation artifact directory is immutable; choose a new directory")
    full = build_features(_source(source))
    if full.is_empty():
        raise ValueError("no completed historical games")
    ties = full.filter(pl.col("is_tie"))
    data = full.filter(~pl.col("is_tie"))
    train = data.filter(pl.col("season").is_between(2010,2021))
    calibration = data.filter(pl.col("season") == 2022)
    validation = data.filter(pl.col("season") == 2023)
    holdout = data.filter(pl.col("season").is_in([2024,2025]))
    if min(train.height, calibration.height, validation.height, holdout.height) < 20:
        raise ValueError("each chronological partition needs at least twenty games")
    for earlier, later in ((train,calibration),(calibration,validation),(validation,holdout)):
        if earlier["settlement_time"].max() >= later["decision_at"].min():
            raise ValueError("season partitions overlap label availability and later decisions")
    models = {
        "logistic": make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True), StandardScaler(),
                         LogisticRegression(C=1.0, solver="liblinear", max_iter=500, random_state=17)),
        "lightgbm": make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True),
                         LGBMClassifier(n_estimators=100,num_leaves=15,max_depth=5,min_child_samples=20,
                            learning_rate=.05,max_bin=63,n_jobs=2,random_state=17,deterministic=True,
                            force_col_wise=True,verbosity=-1)),
    }
    x_train, y_train = _matrix(train), train["outcome"].to_numpy()
    x_cal, y_cal = _matrix(calibration), calibration["outcome"].to_numpy()
    calibrators = {}
    with threadpool_limits(limits=2):
        for name, estimator in models.items():
            estimator.fit(x_train, y_train)
            calibrator = LogisticRegression(C=1.0,solver="liblinear",max_iter=200,random_state=17)
            calibrator.fit(_logit(estimator.predict_proba(x_cal)[:,1]), y_cal)
            calibrators[name] = calibrator
    evaluation = full.filter(pl.col("season").is_between(2023,2025))
    x_eval = _matrix(evaluation)
    with threadpool_limits(limits=2):
        for name, estimator in models.items():
            raw = estimator.predict_proba(x_eval)[:,1]
            calibrated = calibrators[name].predict_proba(_logit(raw))[:,1]
            evaluation = evaluation.with_columns(pl.Series("p_"+name+"_raw",raw),pl.Series("p_"+name,calibrated))
    home_rate = float(train["outcome"].mean())
    evaluation = evaluation.with_columns(pl.lit(home_rate).alias("p_home_constant"),
        pl.when(pl.col("season")==2023).then(pl.lit("validation")).otherwise(pl.format("holdout-{}",pl.col("season"))).alias("split"))
    meta_rows = evaluation.filter((pl.col("season")==2023) & pl.col("p_market_power").is_not_null() & pl.col("outcome").is_not_null())
    meta = None
    meta_anchored = None
    if meta_rows.height >= 100 and meta_rows["outcome"].n_unique()==2:
        meta_x = np.column_stack([_logit(meta_rows[column].to_numpy()).ravel() for column in ("p_logistic","p_lightgbm","p_market_power")])
        meta = LogisticRegression(C=1.0,solver="liblinear",max_iter=200,random_state=17)
        with threadpool_limits(limits=2):
            meta.fit(meta_x,meta_rows["outcome"].to_numpy())
        z_market_train = _logit(meta_rows["p_market_power"].to_numpy()).ravel()
        z_base_train = np.column_stack([_logit(meta_rows[col].to_numpy()).ravel() for col in ("p_logistic","p_lightgbm")])
        meta_anchored = _fit_anchored_residuals(z_market_train, z_base_train, meta_rows["outcome"].to_numpy(), l2_penalty=500.0)
    meta_predictions=[]
    anchored_predictions=[]
    for row in evaluation.select("season","p_logistic","p_lightgbm","p_market_power").iter_rows(named=True):
        if meta is not None and row["season"]>=2024 and row["p_market_power"] is not None:
            features=np.array([_logit(np.array([row[column]])).item() for column in ("p_logistic","p_lightgbm","p_market_power")]).reshape(1,-1)
            meta_predictions.append(float(meta.predict_proba(features)[0,1]))
            zm = _logit(np.array([row["p_market_power"]])).ravel()
            zb = np.array([_logit(np.array([row[col]])).item() for col in ("p_logistic","p_lightgbm")]).reshape(1,-1)
            anchored_predictions.append(float(predict_anchored_probabilities(meta_anchored, zm, zb)[0]))
        else:
            meta_predictions.append(None)
            anchored_predictions.append(None)
    evaluation=evaluation.with_columns(
        pl.Series("p_meta",meta_predictions,dtype=pl.Float64),
        pl.Series("p_meta_anchored",anchored_predictions,dtype=pl.Float64),
    )
    # Features are exported for audit, but model selection is fixed before holdout.
    source_hash=file_sha256(source)
    generated=datetime.now(timezone.utc)
    bundle=dict(models=models,calibrators=calibrators,meta=meta,meta_anchored=meta_anchored,home_rate=home_rate,features=FEATURES,config=CONFIG)
    model_path=directory/"models.joblib"
    joblib.dump(bundle,model_path,compress=3)
    metrics={}
    probability_columns=["p_home_constant","p_logistic_raw","p_lightgbm_raw","p_logistic","p_lightgbm","p_meta","p_meta_anchored","p_market_power","p_market_shin"]
    for season in (2023,2024,2025):
        period=evaluation.filter((pl.col("season")==season) & pl.col("outcome").is_not_null())
        metrics[str(season)]={}
        if period.is_empty():
            continue
        for column in probability_columns:
            eligible=period.filter(pl.col(column).is_not_null())
            if eligible.height:
                metrics[str(season)][column]=_metrics(eligible["outcome"].to_numpy(),eligible[column].to_numpy())
        shared=period.filter(pl.col("p_market_power").is_not_null())
        if shared.height:
            metrics[str(season)]["matched_market_rows"]={column:_metrics(shared["outcome"].to_numpy(),shared[column].to_numpy()) for column in ("p_home_constant","p_logistic","p_lightgbm","p_market_power")}
    manifest=dict(status="research_only_forward_paper_advisory",availability=ASSUMPTION,
        source_sha256=source_hash,model_sha256=file_sha256(model_path),generated_at=generated.isoformat(),features=FEATURES,
        configuration=CONFIG,train_cutoff=train["settlement_time"].max().isoformat(),calibration_cutoff=calibration["settlement_time"].max().isoformat(),
        meta_cutoff=validation["settlement_time"].max().isoformat() if meta else None,
        train_rows=train.height,calibration_rows=calibration.height,meta_rows=meta_rows.height if meta else 0,
        excluded_ties={str(year):ties.filter(pl.col("season")==year).height for year in range(2010,2026)},
        primary_model="p_meta",promotion="not_authorized",assumptions=[
            "Archived final-score revisions are unknown; assumed usable kickoff+52h (4h game duration plus48h reporting lag).",
            "Archived moneylines have no quote timestamps; assumed available at kickoff-1h only for retrospective market comparison.",
            "No holdout tuning: fixed base2010-2021, calibration2022, market meta2023; holdout2024 and2025 reported separately.",
            "Base training labels/features are odds-free; historical scores may reflect later corrections."])
    evaluation=evaluation.with_columns(pl.col("p_meta").alias("p_home"),pl.col("home_decimal_odds").alias("decimal_home"),pl.col("away_decimal_odds").alias("decimal_away"),pl.col("event_time").alias("start_at"),pl.col("settlement_time").alias("settled_at"))
    evaluation.write_parquet(directory/"predictions.parquet",compression="zstd")
    report=dict(manifest=manifest,metrics=metrics)
    (directory/"report.json").write_text(json.dumps(report,indent=2,allow_nan=False))
    (directory/"manifest.json").write_text(json.dumps(manifest,indent=2,allow_nan=False))
    return report


def forecast_upcoming(schedule_path, artifacts_path, *, as_of, horizon_days=14):
    """Current forward paper forecasts; no archived moneyline timestamp assumption."""
    import joblib
    from threadpoolctl import threadpool_limits
    cutoff=utc(as_of)
    source=Path(schedule_path)
    directory=Path(artifacts_path)
    manifest=json.loads((directory/"manifest.json").read_text())
    snapshot=json.loads(source.with_name("snapshot.json").read_text())
    if utc(snapshot["observed_at"])>cutoff or utc(manifest["generated_at"])>cutoff:
        raise ValueError("snapshot and model must exist at the forecast decision time")
    if snapshot["sha256"]!=file_sha256(source) or manifest["model_sha256"]!=file_sha256(directory/"models.joblib"):
        raise ValueError("forecast source or trained artifact digest mismatch")
    if utc(manifest["calibration_cutoff"])>=cutoff or (manifest["meta_cutoff"] and utc(manifest["meta_cutoff"])>=cutoff):
        raise ValueError("forecast precedes model fit cutoffs")
    bundle=joblib.load(directory/"models.joblib")
    frame=build_features(_source(source),as_of=cutoff,horizon_days=horizon_days)
    if frame.is_empty():
        return pa.table({"event_id":pa.array([],type=pa.string())})
    with threadpool_limits(limits=2):
        for name,estimator in bundle["models"].items():
            raw=estimator.predict_proba(_matrix(frame))[:,1]
            probability=bundle["calibrators"][name].predict_proba(_logit(raw))[:,1]
            frame=frame.with_columns(pl.Series("p_"+name,probability))
    # Current acquisition observation establishes conservative price availability;
    # this does not establish any historical quote timestamp.
    meta_predictions=[]
    anchored_predictions=[]
    meta_anchored = bundle.get("meta_anchored")
    for row in frame.select("p_logistic","p_lightgbm","p_market_power").iter_rows(named=True):
        if bundle["meta"] is not None and row["p_market_power"] is not None:
            features=np.array([_logit(np.array([row[column]])).item() for column in ("p_logistic","p_lightgbm","p_market_power")]).reshape(1,-1)
            meta_predictions.append(float(bundle["meta"].predict_proba(features)[0,1]))
        else:
            meta_predictions.append(None)
        if meta_anchored is not None and row["p_market_power"] is not None:
            zm = _logit(np.array([row["p_market_power"]])).ravel()
            zb = np.array([_logit(np.array([row[col]])).item() for col in ("p_logistic","p_lightgbm")]).reshape(1,-1)
            anchored_predictions.append(float(predict_anchored_probabilities(meta_anchored, zm, zb)[0]))
        else:
            anchored_predictions.append(None)
    generated=datetime.now(timezone.utc)
    frame=frame.with_columns(pl.Series("p_meta",meta_predictions,dtype=pl.Float64),
        pl.Series("p_meta_anchored",anchored_predictions,dtype=pl.Float64),
        pl.lit(bundle["home_rate"]).alias("p_home_constant"),
        pl.lit("CURRENT_SNAPSHOT_PAPER_FORECAST").alias("availability_assumption"),
        pl.lit(generated).alias("prediction_available_at"),
        pl.lit(generated).alias("decision_at"),pl.lit(cutoff).alias("information_cutoff"),
        pl.lit(utc(snapshot["observed_at"])).alias("quote_available_at"),
        pl.lit(utc(manifest["generated_at"])).alias("model_available_at"),
        pl.lit(manifest["model_sha256"]).alias("artifact_id"),
        pl.lit(manifest["source_sha256"]).alias("training_source_sha256"),
        pl.lit(snapshot["sha256"]).alias("forecast_source_sha256"),
        pl.lit("paper_advisory_only").alias("status"))
    frame=frame.with_columns(pl.col("p_meta").alias("p_home"),
        pl.col("home_decimal_odds").alias("decimal_home"),pl.col("away_decimal_odds").alias("decimal_away"),
        pl.col("event_time").alias("start_at"),pl.col("settlement_time").alias("settled_at"))
    return frame.filter(pl.col("event_time") > generated).to_arrow()
