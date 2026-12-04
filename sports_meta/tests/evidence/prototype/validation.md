# NFL prototype validation

Historical research simulation, not realized betting returns.

Training: 2010–2021. Probability calibration: 2022. Market meta fit: 2023. Held-out seasons: 2024 and 2025.

| Season | Meta Brier | Market Brier | Quarter ending units | Quarter ROI | Quarter max drawdown | Bets |
|---|---:|---:|---:|---:|---:|---:|
| 2024 | 0.2030 | 0.2000 | 857.14 | -14.3% | 18.4% | 139 |
| 2025 | 0.2115 | 0.2112 | 946.73 | -5.3% | 10.7% | 149 |

![Reliability and paper bankroll](validation.png)

## Interpretation

The test set is not used to retune or select a winning strategy. A positive paper return alone does not establish a forecasting edge over market probabilities.

Across both seasons, meta minus market Brier loss is 0.001649 (paired weekly bootstrap 95% interval [-0.000481, 0.003861]; negative favors meta).

Quarter-Kelly ends at 811.48 units (-18.85%), with 26.43% maximum drawdown across 288 bets. Capped full Kelly returns -37.02%, with 51.04% drawdown.

Charging 2% of winning profit and resizing/reselecting before each decision yields -15.71% quarter-Kelly return across 227 bets. This changes the accepted bets as well as payouts, so cost-stress returns need not decrease monotonically.

- Archived quote publication times and historical revisions are unverified.
- Retrospective decision is kickoff minus1h; result availability kickoff plus52h.
- Initial protocol described minus5min/plus48h; implementation used minus1h/plus52h before the first holdout run. No subsequent holdout tuning.
- Primary meta-model was named in the root protocol before results; alternatives are diagnostics.
- All Kelly variants share a 2% per-bet and 20% outstanding cap; these are capped variants, not unconstrained Kelly.
- Weekly PnL bootstrap is conditional resampling of this path, not a rerun of the sizing policy or a proven profit confidence interval.
- Paper outcomes do not include limits, execution rejection, taxes, or live price movement.

Full cost/shrinkage comparisons, paired model-loss intervals, and audited bet ledgers accompany this report in JSON.
