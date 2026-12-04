"""Held-out model comparisons and explicitly retrospective bankroll evaluation."""
from collections import defaultdict
import hashlib
import json
from pathlib import Path

import numpy as np
import polars as pl
import pyarrow.parquet as pq

from .bankroll import evaluate_strategies


def paired_brier_bootstrap(rows, *, model="p_meta", baseline="p_market_power", resamples=2000, seed=17):
    """Paired weekly-cluster bootstrap; positive difference favors the baseline.

    Descriptive interval assumes sampled weeks represent the population. It
    does not correct unknown quote timing, revisions, drift, or model selection.
    """
    groups = defaultdict(list)
    for row in rows:
        if row.get("outcome") is None or row.get(model) is None or row.get(baseline) is None:
            continue
        y, p, q = row["outcome"], row[model], row[baseline]
        if y not in (0, 1) or not all(np.isfinite(v) and 0 <= v <= 1 for v in (p, q)):
            raise ValueError("invalid binary probability comparison")
        key = row["event_time"].date().isocalendar()[:2]
        groups[key].append((p-y)**2 - (q-y)**2)
    if len(groups) < 2 or type(resamples) is not int or not 1 <= resamples <= 10_000:
        raise ValueError("need at least two observed weeks and bounded bootstrap")
    sums = np.array([sum(groups[k]) for k in sorted(groups)])
    counts = np.array([len(groups[k]) for k in sorted(groups)])
    rng = np.random.default_rng(seed)
    draws = np.empty(resamples)
    for i in range(resamples):
        selected = rng.integers(len(groups), size=len(groups))
        draws[i] = sums[selected].sum() / counts[selected].sum()
    low, high = np.quantile(draws, [.025, .975])
    return {"model": model, "baseline": baseline, "rows": int(counts.sum()),
            "weeks": len(groups), "brier_difference": float(sums.sum()/counts.sum()),
            "weekly_cluster_interval_95": [float(low), float(high)],
            "resamples": resamples, "interpretation": "negative favors model; retrospective assumptions remain"}


def evaluate_bankroll(predictions_path, output, *, model_report_path=None):
    path, output = Path(predictions_path), Path(output)
    if (output / "validation.json").exists():
        raise ValueError("validation artifact is immutable; choose a new output directory")
    file = pq.ParquetFile(path)
    if not 1 <= file.metadata.num_rows <= 20_000:
        raise ValueError("bounded prediction artifact required")
    frame = pl.from_arrow(file.read()).filter(pl.col("season").is_in([2024, 2025]))
    if frame.is_empty():
        raise ValueError("no held-out 2024/2025 predictions")
    output.mkdir(parents=True, exist_ok=True)
    report = {"availability_kind": "RETROSPECTIVE_ASSUMPTIONS",
              "primary_probability": "p_meta", "initial_bankroll_units": 1000,
              "prediction_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
              "periods": {}, "promotion": "not_authorized",
              "limitations": [
                  "Archived quote publication times and historical revisions are unverified.",
                  "Retrospective decision is kickoff minus1h; result availability kickoff plus52h.",
                  "Initial protocol described minus5min/plus48h; implementation used minus1h/plus52h before the first holdout run. No subsequent holdout tuning.",
                  "Primary meta-model was named in the root protocol before results; alternatives are diagnostics.",
                  "All Kelly variants share a 2% per-bet and 20% outstanding cap; these are capped variants, not unconstrained Kelly.",
                  "Weekly PnL bootstrap is conditional resampling of this path, not a rerun of the sizing policy or a proven profit confidence interval.",
                  "Paper outcomes do not include limits, execution rejection, taxes, or live price movement."]}
    ledgers_for_plot = {}
    for period, subset in (("2024", frame.filter(pl.col("season") == 2024)),
                           ("2025", frame.filter(pl.col("season") == 2025)), ("combined", frame)):
        if subset.is_empty():
            continue
        eligible = subset.filter(pl.col("p_meta").is_not_null() & pl.col("decimal_home").is_not_null() & pl.col("decimal_away").is_not_null())
        evaluations = evaluate_strategies(eligible.to_dicts())
        summary = {"scheduled_rows": subset.height, "eligible_priced_predictions": eligible.height,
                   "ties_retained_as_pushes": int(eligible["is_tie"].sum()),
                   "brier_vs_market": paired_brier_bootstrap(eligible.to_dicts()), "strategies": {}}
        for key, ledger in evaluations.items():
            summary["strategies"][key] = {k:v for k,v in ledger.items() if k not in ("bets", "weekly_profit", "equity_timeline")}
            if key in ("quarter:cost=0.00", "quarter:cost=0.02", "flat:cost=0.00", "full:cost=0.00"):
                destination = output / f"ledger-{period}-{key.replace(':','-').replace('=','-')}.json"
                destination.write_text(json.dumps(ledger, indent=2, default=str, allow_nan=False))
            if period == "combined" and key in ("quarter:cost=0.00", "flat:cost=0.00", "full:cost=0.00"):
                ledgers_for_plot[key] = ledger
        report["periods"][period] = summary
    if model_report_path is not None:
        report["model_metrics"] = json.loads(Path(model_report_path).read_text())["metrics"]
    (output / "validation.json").write_text(json.dumps(report, indent=2, default=str, allow_nan=False))
    _figures(frame, ledgers_for_plot, output)
    _markdown(report, output)
    return report


def _figures(frame, ledgers, output):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.5))
    for column, label in (("p_meta", "Meta-model"), ("p_market_power", "Market")):
        data = frame.filter(pl.col(column).is_not_null() & pl.col("outcome").is_not_null())
        y, p = data["outcome"].to_numpy(), data[column].to_numpy()
        xs, ys = [], []
        bins = np.minimum((p*10).astype(int), 9)
        for b in range(10):
            selected = bins == b
            if selected.sum():
                xs.append(p[selected].mean()); ys.append(y[selected].mean())
        axes[0].plot(xs, ys, "o-", label=label)
    axes[0].plot([0,1], [0,1], "--", color="gray", linewidth=1)
    axes[0].set(xlabel="Predicted home-win probability", ylabel="Observed home-win frequency", title="2024–2025 reliability (non-ties)")
    for key, ledger in ledgers.items():
        # Reconstruct settlement-group equity from audited bets; no future marks.
        changes = defaultdict(float)
        for bet in ledger["bets"]:
            changes[bet["settled_at"]] += bet["profit"]
        times = sorted(changes)
        values = 1000 + np.cumsum([changes[t] for t in times])
        axes[1].step(times, values, where="post", label=key.split(":")[0].capitalize())
    axes[1].axhline(1000, color="gray", linestyle="--", label="Cash")
    axes[1].set(ylabel="Paper bankroll units", title="Retrospective capped sizing; zero payout cost")
    for ax in axes:
        ax.legend(); ax.grid(alpha=.2)
    fig.autofmt_xdate()
    fig.suptitle("Archived-data research evaluation — unverified historical quote timing", fontsize=11)
    fig.tight_layout()
    fig.savefig(output / "validation.png", dpi=160)
    plt.close(fig)


def _markdown(report, output):
    lines = ["# NFL prototype validation", "", "Historical research simulation, not realized betting returns.", "",
             "Training: 2010–2021. Probability calibration: 2022. Market meta fit: 2023. Held-out seasons: 2024 and 2025.", "",
             "| Season | Meta Brier | Market Brier | Quarter ending units | Quarter ROI | Quarter max drawdown | Bets |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for year in ("2024", "2025"):
        if year not in report["periods"]:
            continue
        metrics = report.get("model_metrics", {}).get(year, {})
        ledger = report["periods"][year]["strategies"]["quarter:cost=0.00"]
        lines.append(f"| {year} | {metrics.get('p_meta',{}).get('brier',float('nan')):.4f} | {metrics.get('p_market_power',{}).get('brier',float('nan')):.4f} | {ledger['ending_bankroll']:.2f} | {ledger['roi']:.1%} | {ledger['max_drawdown']:.1%} | {ledger['bet_count']} |")
    lines += ["", "![Reliability and paper bankroll](validation.png)", "", "## Interpretation", "",
              "The test set is not used to retune or select a winning strategy. A positive paper return alone does not establish a forecasting edge over market probabilities.", ""]
    combined = report["periods"].get("combined")
    if combined:
        comparison = combined["brier_vs_market"]
        low, high = comparison["weekly_cluster_interval_95"]
        quarter = combined["strategies"]["quarter:cost=0.00"]
        full = combined["strategies"]["full:cost=0.00"]
        cost = combined["strategies"]["quarter:cost=0.02"]
        lines += [f"Across both seasons, meta minus market Brier loss is {comparison['brier_difference']:.6f} "
                  f"(paired weekly bootstrap 95% interval [{low:.6f}, {high:.6f}]; negative favors meta).",
                  "", f"Quarter-Kelly ends at {quarter['ending_bankroll']:.2f} units ({quarter['roi']:.2%}), "
                  f"with {quarter['max_drawdown']:.2%} maximum drawdown across {quarter['bet_count']} bets. "
                  f"Capped full Kelly returns {full['roi']:.2%}, with {full['max_drawdown']:.2%} drawdown.",
                  "", f"Charging 2% of winning profit and resizing/reselecting before each decision yields "
                  f"{cost['roi']:.2%} quarter-Kelly return across {cost['bet_count']} bets. "
                  "This changes the accepted bets as well as payouts, so cost-stress returns need not decrease monotonically.", ""]
    for item in report["limitations"]:
        lines.append("- " + item)
    lines += ["", "Full cost/shrinkage comparisons, paired model-loss intervals, and audited bet ledgers accompany this report in JSON."]
    (output / "validation.md").write_text("\n".join(lines) + "\n")
