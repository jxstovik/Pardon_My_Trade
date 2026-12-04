import assert from "node:assert/strict";
import test from "node:test";
import { planWeeklyLineup } from "../src/agents/weekly-lineup.js";
import type { RosterSlotInput } from "../src/agents/types.js";

test("maximizes total score across competing eligible positions and keeps the full roster", () => {
  const roster: RosterSlotInput[] = [
    { playerId: "flexible", slot: "RB", currentSlot: "RB", eligiblePositions: ["RB", "WR", "FLEX"] },
    { playerId: "rb", slot: "RB", currentSlot: "BN", eligiblePositions: ["RB", "FLEX"] },
    { playerId: "wr", slot: "WR", currentSlot: "WR", eligiblePositions: ["WR", "FLEX"] }
  ];
  const result = planWeeklyLineup(roster, [{slot:"RB",count:1},{slot:"WR",count:1}], new Map([["flexible",20],["rb",19],["wr",2]]));
  assert.equal(result.expectedPoints,39);
  assert.equal(result.starters.find(p=>p.playerId==="rb")?.slot,"RB");
  assert.equal(result.starters.find(p=>p.playerId==="flexible")?.slot,"WR");
});

test("freezes locked starters and excludes a locked bench upgrade", () => {
  const roster: RosterSlotInput[] = [
    {playerId:"locked",slot:"RB",currentSlot:"RB",eligiblePositions:["RB","FLEX"],locked:true},
    {playerId:"bench",slot:"RB",currentSlot:"BN",eligiblePositions:["RB","FLEX"],locked:true},
    {playerId:"available",slot:"WR",currentSlot:"FLEX",eligiblePositions:["WR","FLEX"]}
  ];
  const r=planWeeklyLineup(roster,[{slot:"RB",count:1},{slot:"FLEX",count:1}],new Map([["locked",1],["bench",100],["available",5]]));
  assert.deepEqual(r.starters.map(p=>p.playerId).sort(),["available","locked"]);
  assert.deepEqual(r.changes,[]);
});

test("fails closed for incomplete eligibility, unsupported models, impossible locks and vacant positions", () => {
  const p: RosterSlotInput={playerId:"p",slot:"RB",currentSlot:"RB",eligiblePositions:["RB"]};
  const points=new Map([["p",5],["q",10]]);
  assert.throws(()=>planWeeklyLineup([p],[{slot:"QB",count:1}],points),/cannot fill/);
  assert.throws(()=>planWeeklyLineup([{...p,eligiblePositions:[]}],[{slot:"RB",count:1}],points),/eligibility/);
  assert.throws(()=>planWeeklyLineup([p],[{slot:"RB",count:1}],new Map()),/coverage/);
  assert.throws(()=>planWeeklyLineup([{...p,locked:true},{...p,playerId:"q",locked:true}],[{slot:"RB",count:1}],points),/Locked/);
  assert.throws(()=>planWeeklyLineup([p,p],[{slot:"RB",count:1}],points),/Duplicate/);
});

test("preserves an already optimal lineup on tied projections", () => {
  const roster: RosterSlotInput[]=[{playerId:"a",slot:"RB",currentSlot:"RB",eligiblePositions:["RB","FLEX"]},{playerId:"b",slot:"RB",currentSlot:"FLEX",eligiblePositions:["RB","FLEX"]}];
  assert.deepEqual(planWeeklyLineup(roster,[{slot:"RB",count:1},{slot:"FLEX",count:1}],new Map([["a",10],["b",10]])).changes,[]);
});

test("win_probability mode picks high-variance upside as underdog and safe floor as favorite", () => {
  const roster: RosterSlotInput[] = [
    { playerId: "qb", slot: "QB", currentSlot: "QB", eligiblePositions: ["QB"] },
    { playerId: "floor", slot: "WR", currentSlot: "WR", eligiblePositions: ["WR", "FLEX"] },
    { playerId: "boom", slot: "WR", currentSlot: "BN", eligiblePositions: ["WR", "FLEX"] }
  ];
  const counts = [{ slot: "QB" as const, count: 1 }, { slot: "WR" as const, count: 1 }];
  const points = new Map([["qb", 20], ["floor", 12.2], ["boom", 11.8]]);
  const distributions = new Map([
    ["qb", { mean: 20, sd: 2 }],
    ["floor", { mean: 12.2, quantiles: { "10": 10.5, "50": 12.2, "90": 13.9 } }],
    ["boom", { mean: 11.8, quantiles: { "10": 1, "50": 11.8, "90": 24 } }]
  ]);

  const meanDefault = planWeeklyLineup(roster, counts, points);
  assert.equal(meanDefault.starters.find(p => p.slot === "WR")?.playerId, "floor");

  // Heavy underdog vs 42-pt opponent -> high-variance boom player maximizes win probability.
  const underdog = planWeeklyLineup(roster, counts, points, {
    mode: "win_probability",
    distributions,
    opponent: { mean: 42, sd: 3 }
  });
  assert.equal(underdog.starters.find(p => p.slot === "WR")?.playerId, "boom");
  assert.ok((underdog.winProbability ?? 0) > (underdog.currentWinProbability ?? 0));

  // Heavy favorite vs 22-pt opponent -> safe floor player maximizes win probability.
  const favorite = planWeeklyLineup(roster, counts, points, {
    mode: "win_probability",
    distributions,
    opponent: { mean: 22, sd: 2 }
  });
  assert.equal(favorite.starters.find(p => p.slot === "WR")?.playerId, "floor");
});
