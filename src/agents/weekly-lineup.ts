import type { PlayerPosition } from "../models/types.js";
import type { PlayerModel } from "../probabilistic/bayesian-model.js";
import { normalCdf } from "../probabilistic/normal.js";
import type { RosterSlotInput } from "./types.js";
import { optimizeLineup } from "./skills/lineup-optimizer.js";

export interface PlayerScoreDistribution {
  mean: number;
  sd?: number;
  quantiles?: Record<string, number>;
}

export interface OpponentScoreDistribution {
  mean: number;
  sd?: number;
  quantiles?: Record<string, number>;
}

export interface WeeklyLineupOptions {
  mode?: "mean" | "win_probability";
  distributions?: ReadonlyMap<string, PlayerScoreDistribution>;
  opponent?: OpponentScoreDistribution;
}

function distributionVariance(dist: { sd?: number; quantiles?: Record<string, number> } | undefined): number {
  if (!dist) return 0;
  if (typeof dist.sd === "number" && Number.isFinite(dist.sd) && dist.sd >= 0) return dist.sd * dist.sd;
  const q = dist.quantiles;
  if (q) {
    const q90 = q["90"], q10 = q["10"];
    if (typeof q90 === "number" && typeof q10 === "number" && Number.isFinite(q90) && Number.isFinite(q10) && q90 >= q10) {
      const sd = (q90 - q10) / 2.563103131;
      return sd * sd;
    }
    const q75 = q["75"], q25 = q["25"];
    if (typeof q75 === "number" && typeof q25 === "number" && Number.isFinite(q75) && Number.isFinite(q25) && q75 >= q25) {
      const sd = (q75 - q25) / 1.3489795;
      return sd * sd;
    }
  }
  return 0;
}

function matchupWinProbability(totalMean: number, totalVar: number, oppMean: number, oppVar: number): number {
  const denom = Math.sqrt(Math.max(1e-6, totalVar + oppVar));
  return normalCdf((totalMean - oppMean) / denom);
}

function findWinProbOptimalStarters(
  roster: RosterSlotInput[],
  counts: Array<{ slot: PlayerPosition; count: number }>,
  points: ReadonlyMap<string, number>,
  variances: ReadonlyMap<string, number>,
  oppMean: number,
  oppVar: number,
  fallback: RosterSlotInput[]
): RosterSlotInput[] {
  const slotTypes: PlayerPosition[] = [];
  for (const c of counts) {
    for (let i = 0; i < c.count; i += 1) slotTypes.push(c.slot);
  }
  const lockedBySlot = new Map<PlayerPosition, RosterSlotInput[]>();
  const unlockedPool: RosterSlotInput[] = [];
  for (const p of roster) {
    if (p.locked) {
      const slot = p.currentSlot ?? p.slot;
      if (counts.some(c => c.slot === slot)) {
        const list = lockedBySlot.get(slot) ?? [];
        list.push({ ...p, slot });
        lockedBySlot.set(slot, list);
      }
    } else {
      unlockedPool.push(p);
    }
  }

  let bestStarters = fallback;
  let bestWinProb = matchupWinProbability(
    fallback.reduce((s, p) => s + points.get(p.playerId)!, 0),
    fallback.reduce((s, p) => s + (variances.get(p.playerId) ?? 0), 0),
    oppMean,
    oppVar
  );
  let bestMean = fallback.reduce((s, p) => s + points.get(p.playerId)!, 0);

  const slotsNeeded: PlayerPosition[] = [];
  const fixedStarters: RosterSlotInput[] = [];
  for (const c of counts) {
    const locked = lockedBySlot.get(c.slot) ?? [];
    fixedStarters.push(...locked);
    for (let i = locked.length; i < c.count; i += 1) slotsNeeded.push(c.slot);
  }

  // Order slots by fewest eligible unlocked candidates to prune search early.
  const candidatesBySlot = new Map<PlayerPosition, RosterSlotInput[]>();
  for (const slot of new Set(slotsNeeded)) {
    candidatesBySlot.set(
      slot,
      unlockedPool.filter(p => p.eligiblePositions!.includes(slot))
    );
  }
  slotsNeeded.sort((a, b) => (candidatesBySlot.get(a)?.length ?? 0) - (candidatesBySlot.get(b)?.length ?? 0));

  const used = new Set<string>();
  const chosen: RosterSlotInput[] = [...fixedStarters];
  let visited = 0;
  const maxStates = 30_000;

  function search(idx: number, prevSlot: PlayerPosition | undefined, minCandidateIdx: number) {
    if (visited >= maxStates) return;
    if (idx === slotsNeeded.length) {
      visited += 1;
      const mean = chosen.reduce((s, p) => s + points.get(p.playerId)!, 0);
      const variance = chosen.reduce((s, p) => s + (variances.get(p.playerId) ?? 0), 0);
      const wp = matchupWinProbability(mean, variance, oppMean, oppVar);
      if (wp > bestWinProb + 1e-12 || (Math.abs(wp - bestWinProb) <= 1e-12 && mean > bestMean + 1e-8)) {
        bestWinProb = wp;
        bestMean = mean;
        bestStarters = [...chosen];
      }
      return;
    }
    const slot = slotsNeeded[idx]!;
    const candidates = candidatesBySlot.get(slot)!;
    const start = slot === prevSlot ? minCandidateIdx : 0;
    for (let i = start; i < candidates.length; i += 1) {
      const p = candidates[i]!;
      if (used.has(p.playerId)) continue;
      used.add(p.playerId);
      chosen.push({ ...p, slot });
      search(idx + 1, slot, i + 1);
      chosen.pop();
      used.delete(p.playerId);
    }
  }

  search(0, undefined, 0);
  return bestStarters;
}

/** Strict live-write planning boundary around the maximum-weight or matchup win-probability assignment. */
export function planWeeklyLineup(
  roster: RosterSlotInput[],
  counts: Array<{slot: PlayerPosition; count: number}>,
  points: ReadonlyMap<string, number>,
  options?: WeeklyLineupOptions
) {
  if (!counts.length || counts.some(c => ["BN", "IR", "TAXI"].includes(c.slot) || !Number.isInteger(c.count) || c.count < 1) || new Set(counts.map(c => c.slot)).size !== counts.length) throw new Error("Invalid starter slot capacities.");
  if (new Set(roster.map(p => p.playerId)).size !== roster.length) throw new Error("Duplicate owned player identity.");
  for (const p of roster) {
    if (!p.eligiblePositions?.length) throw new Error(`Live eligibility missing for ${p.playerId}.`);
    if (!Number.isFinite(points.get(p.playerId))) throw new Error(`Current-week model coverage missing for ${p.playerId}.`);
  }
  const models = new Map(roster.map(p => [p.playerId, { mu: points.get(p.playerId)! } as PlayerModel]));
  const optimized = optimizeLineup(roster, counts, models, { exactEligibility: true });
  const required = counts.reduce((n, c) => n + c.count, 0);
  if (optimized.starters.length !== required) throw new Error("Owned roster cannot fill every legal starter slot.");
  for (const c of counts) if (optimized.starters.filter(p => p.slot === c.slot).length !== c.count) throw new Error("Starter slot capacity mismatch.");
  for (const p of roster.filter(p => p.locked)) {
    const before = p.currentSlot ?? p.slot;
    const after = optimized.starters.find(s => s.playerId === p.playerId)?.slot ?? "BN";
    if (before !== after) throw new Error(`Locked player cannot move: ${p.playerId}.`);
  }
  const current = roster.filter(p => counts.some(c => c.slot === (p.currentSlot ?? p.slot))).map(p => ({ ...p, slot: p.currentSlot ?? p.slot }));
  const currentPoints = current.reduce((n, p) => n + points.get(p.playerId)!, 0);
  const currentLegal = current.length === required && counts.every(c => current.filter(p => p.slot === c.slot).length === c.count) && current.every(p => p.eligiblePositions!.includes(p.slot));

  let starters: RosterSlotInput[];
  let winProbability: number | undefined;
  let currentWinProbability: number | undefined;
  if (options?.mode === "win_probability") {
    if (!options.opponent || !Number.isFinite(options.opponent.mean)) {
      throw new Error("Opponent score distribution is required for win_probability mode.");
    }
    const variances = new Map(roster.map(p => [p.playerId, distributionVariance(options.distributions?.get(p.playerId))]));
    const oppMean = options.opponent.mean;
    const oppVar = distributionVariance(options.opponent);
    const candidate = findWinProbOptimalStarters(roster, counts, points, variances, oppMean, oppVar, optimized.starters);
    const candidateWp = matchupWinProbability(
      candidate.reduce((s, p) => s + points.get(p.playerId)!, 0),
      candidate.reduce((s, p) => s + (variances.get(p.playerId) ?? 0), 0),
      oppMean,
      oppVar
    );
    currentWinProbability = currentLegal
      ? matchupWinProbability(
          currentPoints,
          current.reduce((s, p) => s + (variances.get(p.playerId) ?? 0), 0),
          oppMean,
          oppVar
        )
      : undefined;
    starters = currentLegal && currentWinProbability !== undefined && Math.abs(currentWinProbability - candidateWp) < 1e-8 ? current : candidate;
    winProbability = matchupWinProbability(
      starters.reduce((s, p) => s + points.get(p.playerId)!, 0),
      starters.reduce((s, p) => s + (variances.get(p.playerId) ?? 0), 0),
      oppMean,
      oppVar
    );
  } else {
    // A tie does not justify a platform move or reshuffling flexible assignments.
    starters = currentLegal && Math.abs(currentPoints - optimized.expectedPoints) < 1e-8 ? current : optimized.starters;
  }

  const changes = roster.flatMap(p => {
    const before = p.currentSlot ?? p.slot;
    const after = starters.find(s => s.playerId === p.playerId)?.slot ?? "BN";
    return before === after ? [] : [{ playerId: p.playerId, from: before, to: after }];
  });
  const expectedPoints = starters.reduce((n, p) => n + points.get(p.playerId)!, 0);
  return {
    starters,
    changes,
    currentLegal,
    currentPoints,
    expectedPoints,
    expectedGain: Math.abs(expectedPoints-currentPoints)<1e-8?0:expectedPoints-currentPoints,
    ...(winProbability !== undefined ? { winProbability, currentWinProbability } : {})
  };
}
