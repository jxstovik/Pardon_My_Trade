# ADR-0006: Isolated daily basketball game distributions

Status: Accepted for experimental implementation; model activation requires review.

College basketball has multiple games per fantasy period and category ratios.
The football weekly-outcome updater cannot supply this contract safely.

Keep exact game observations and explicit fantasy-period assignments in the
basketball subsystem. TypeScript owns schemas, adapters, immutable inputs,
execution locks and report provenance; an isolated Python/PyMC package owns
hierarchical fitting and joint statistical simulation. A file-based JSON/NPZ
boundary keeps Python dependencies out of normal football execution.

Every fit freezes its cutoff and includes each latest eligible player-game
version once. Daily refitting restarts from generative priors rather than
reusing a posterior and repeating its evidence. Historical schedule
reconstruction is labeled retrospective, distinct from observed-time replay.

Successful artifacts are content-addressed and hashed. A research pointer is
separate from any approved/active model. Failures retain the last success with
stale status. No platform action or model promotion is a consequence of fitting.
Weekly percentages aggregate sample makes/attempts. Legacy deterministic draft
and weekly reports retain their original contract.

The cost is a separate Python environment and potentially substantial fitting
and historical-acquisition time. ADVI enables daily research updates but needs
sampling-reference checks and chronological interval calibration. Conditional
participation, incomplete input coverage and unresolved fantasy accounting must
remain visible; they cannot be repaired by narrative adjustments.

See [implementation and operations](../basketball/daily-model.md).
