import { test } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { existsSync } from "node:fs";
import { readFile, mkdtemp, mkdir, readdir, rm, writeFile } from "node:fs/promises";
import { hostname, tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { acquireBasketballLock } from "../src/basketball/lock.js";
import { ModelPlayerSchema, validateModelBundle } from "../src/basketball/model-contracts.js";
import { fetchCbbdPages, normalizeCbbd } from "../src/basketball/model-provider.js";
import { PredictionsSchema, runBasketballModel, verifyModelRun } from "../src/basketball/model-runner.js";
import { importModelInput, readModelInput, modelCommand, probabilisticWeekly, WeeklyOptimizeResponseSchema } from "../src/basketball/model-cli.js";
import { ConfigSchema } from "../src/basketball/contracts.js";

const config=ConfigSchema.parse(JSON.parse(await readFile("config/basketball/banging-3s.json","utf8")));
const fixture=JSON.parse(await readFile("tests/fixtures/basketball-model.json","utf8"));
const recipe=JSON.parse(await readFile("config/basketball/model-recipe.json","utf8"));
const asOf=new Date("2026-11-16T12:00:00Z");

test("model contracts reject incoherent stats, crosswalk collisions and future evidence",()=>{
  assert.equal(validateModelBundle(fixture,asOf).observations.length,48);
  for(const change of [
    (f:typeof fixture)=>{f.observations[0].stats.PTS++;},
    (f:typeof fixture)=>{f.players[1].fantraxId=f.players[0].fantraxId;},
    (f:typeof fixture)=>{f.observations[0].threeAttempted=99;},
    (f:typeof fixture)=>{f.sources[0].observedAt="2026-11-17T00:00:00Z";},
    (f:typeof fixture)=>{f.observations[0].minutes=41;},
    (f:typeof fixture)=>{f.observations[0].opponentId=f.observations[0].teamId;},
    (f:typeof fixture)=>{f.observations[0].participated=false;},
    (f:typeof fixture)=>{f.observations.push(f.observations[0]);},
    (f:typeof fixture)=>{f.observations[0].stats.AST=.2;}
  ]){const value=structuredClone(fixture);change(value);assert.throws(()=>validateModelBundle(value,asOf));}
});

test("model corrections are versioned rather than duplicate games; DNP differs from missing",()=>{
  const f=structuredClone(fixture),row=structuredClone(f.observations[0]);
  row.observedAt="2026-11-15T11:00:00Z";row.sourceId="schedule";row.stats.AST++;
  f.observations.push(row);
  assert.equal(validateModelBundle(f,asOf).observations.length,49);
  const zero=structuredClone(f.observations[1]);zero.participated=false;zero.minutes=0;zero.threeAttempted=0;
  for(const key of Object.keys(zero.stats))zero.stats[key]=0;
  f.observations[1]=zero;
  assert.equal(validateModelBundle(f,asOf).observations[1].participated,false);
});

test("CBBD acquisition uses bounded daily windows, hides auth from URLs and detects caps",async()=>{
  const calls:string[]=[];
  const pages=await fetchCbbdPages("2026-11-01","2026-11-02","not-a-real-key",async(input,options)=>{
    calls.push(String(input));assert.equal((options?.headers as Record<string,string>).Authorization,"Bearer not-a-real-key");
    return new Response("[]");
  });
  assert.equal(pages.length,6);assert.ok(calls.every(url=>!url.includes("not-a-real-key")));
  await assert.rejects(fetchCbbdPages("2026-11-01","2026-11-01","x",async()=>new Response(JSON.stringify(Array(3000).fill({})))),/truncated/);
  await assert.rejects(fetchCbbdPages("2026-11-01","2026-11-01","x",async()=>new Response("failure",{status:429})),/429/);
});

test("CBBD documented boxes normalize exact shooting and preserve historical school stints",()=>{
  const crosswalk={schemaVersion:1,leagueId:config.leagueId,season:"2026-27",competition:"NCAAB-men",observedAt:"2026-11-15T11:00:00Z",
    poolComplete:false,coverageNotes:[],players:[{...fixture.players[0],id:"1",teamId:"new-school"}],periods:[],gamePeriods:{}};
  const at="2026-11-15T12:00:00Z";
  const pages=[{endpoint:"/games" as const,url:"https://api.collegebasketballdata.com/games",observedAt:at,raw:JSON.stringify([
    {id:1,season:2027,startDate:"2026-11-13T00:00:00Z",startTimeTbd:false,homeTeamId:10,awayTeamId:20,neutralSite:false,status:"final"}])},
  {endpoint:"/games/players" as const,url:"https://api.collegebasketballdata.com/games/players",observedAt:at,raw:JSON.stringify([
    {gameId:1,teamId:10,opponentId:20,gameMinutes:45,players:[{athleteId:1,name:"Fixture Player 0",minutes:30,points:15,assists:2,steals:1,blocks:0,
      rebounds:{total:5},fieldGoals:{made:5,attempted:12},threePointFieldGoals:{made:2,attempted:5},freeThrows:{made:3,attempted:4}}]}])}];
  const result=normalizeCbbd(crosswalk,pages);
  assert.equal(result.observations[0].teamId,"10");assert.equal(result.players[0].teamId,"new-school");assert.equal(result.games[0].durationMinutes,45);
  assert.equal(result.observations[0].stats.PTS,15);
});

test("model input imports are immutable and current pointers verify hashes",async()=>{
  const root=await mkdtemp(join(tmpdir(),"pmt-model-input-"));
  try {
    const first=await importModelInput(root,config,fixture,asOf),second=await importModelInput(root,config,fixture,asOf);
    assert.equal(first.revision,second.revision);assert.deepEqual(await readModelInput(root,config),fixture);
    await writeFile(first.path,"{}");await assert.rejects(readModelInput(root,config),/hash/);
  }finally{await rm(root,{recursive:true,force:true});}
});

test("model writer excludes overlapping runs and records failures without replacing success",async()=>{
  const root=await mkdtemp(join(tmpdir(),"pmt-model-run-"));
  try {
    const bad=structuredClone(fixture);bad.leagueId="wrong";
    await assert.rejects(runBasketballModel({command:"refresh",config,root,input:bad,recipe,asOf}),/mismatch/);
    const attempt=JSON.parse(await readFile(join(root,config.leagueId,"models/last-attempt.json"),"utf8"));
    assert.equal(attempt.retainedForecastStale,true);
    await writeFile(join(root,config.leagueId,"models/refresh.lock"),"{}");
    await assert.rejects(runBasketballModel({command:"refresh",config,root,input:fixture,recipe,asOf}),/already running/);
  }finally{await rm(root,{recursive:true,force:true});}
});

const interpreter=process.env.PMT_BASKETBALL_PYTHON??resolve("data/basketball-model-venv/bin/python");
test("real PyMC fixture fit archives reproducible joint forecasts and never promotes",{skip:!existsSync(interpreter),timeout:180000},async()=>{
  const root=await mkdtemp(join(tmpdir(),"pmt-model-pymc-"));
  try {
    const options={command:"refresh" as const,config,root,input:fixture,recipe:{...recipe,iterations:100,draws:100,minibatchSize:16,maxRuntimeSeconds:150},asOf,python:interpreter};
    const first=await runBasketballModel(options),again=await runBasketballModel(options);
    assert.equal(again.runId,first.runId);assert.equal(again.reused,true);
    await verifyModelRun(first.directory);
    const predictions=PredictionsSchema.parse(JSON.parse(await readFile(join(first.directory,"predictions.json"),"utf8")));
    assert.equal(predictions.players.length,24);assert.equal(predictions.weekly.length,12);assert.equal(predictions.approvalState,"experimental");
    for(const row of predictions.players){const s=row.statistics;assert.ok(Math.abs(s.PTS.mean!-(2*s.FGM.mean!+s["3PTM"].mean!+s.FTM.mean!))<1e-8);}
    const flags={value:(_name:string,fallback?:string)=>fallback,required:()=>{throw new Error("unexpected required flag");}};
    const status=await modelCommand("model-status",flags,config,root,asOf);
    assert.equal((status as {stale:boolean}).stale,false);
    const weekly={schemaVersion:1,leagueId:config.leagueId,teamId:config.teamId,season:"2026-27",boardRevision:"synthetic-no-board",observedAt:asOf.toISOString(),
      sourceUrls:["https://example.invalid/synthetic"],sourceKind:"synthetic",period:{number:3,firstDate:"2026-11-16",lastDate:"2026-11-22",opponentTeamId:null},
      unresolvedRules:["counting/active-slot rules unverified"],candidateScope:"synthetic only",protectedIds:[],currentActiveIds:["f0","f1"],
      players:fixture.players.map((p:{fantraxId:string;name:string;teamId:string},i:number)=>({id:p.fantraxId,name:p.name,school:p.teamId,ownership:i<6?"own":"free-agent",
        availability:"unknown",waiverLabel:null,scheduleComplete:true,games:fixture.games.filter((g:{status:string})=>g.status==="scheduled").map((g:{id:string;startAt:string})=>({id:g.id,date:g.startAt.slice(0,10),label:"synthetic",state:"scheduled",startAt:g.startAt}))}))};
    const weeklyPath=join(root,"weekly.json");await writeFile(weeklyPath,JSON.stringify(weekly));
    const values:Record<string,string>={"--predictions":first.directory,"--input":weeklyPath,"--out":join(root,"weekly"),"--python":interpreter};
    const weeklyResult=await probabilisticWeekly({value:(flag,fallback)=>values[flag]??fallback,required:flag=>values[flag]},config,asOf);
    const weeklyReport=JSON.parse(await readFile(join(weeklyResult.directory,"weekly-report.json"),"utf8"));
    assert.equal(weeklyReport.officialCountedTotals,null);assert.ok(weeklyReport.conditionalTotals.PTS.mean>0);
    // Fantrax physical-game IDs differ from the provider's posterior sample IDs.
    const bridged=structuredClone(weekly),gameMappings=[];
    for(const player of bridged.players)for(const game of player.games){
      const providerGameId=game.id;game.id=`fantrax:${game.id}`;
      gameMappings.push({fantraxId:player.id,fantraxGameId:game.id,providerGameId,verified:true});
    }
    const auditPath=join(root,"mapping-audit.json"),audit=JSON.stringify({gameMappings});
    await writeFile(auditPath,audit);await writeFile(join(root,"manifest.json"),JSON.stringify({inputHash:predictions.inputHash,
      files:{"mapping-audit.json":createHash("sha256").update(audit).digest("hex")}}));
    await writeFile(weeklyPath,JSON.stringify(bridged));values["--game-crosswalk"]=auditPath;
    const joined=await probabilisticWeekly({value:(flag,fallback)=>values[flag]??fallback,required:flag=>values[flag]},config,asOf);
    const joinedReport=JSON.parse(await readFile(join(joined.directory,"weekly-report.json"),"utf8"));
    assert.deepEqual(joinedReport.conditionalTotals,weeklyReport.conditionalTotals);
    await writeFile(auditPath,"{}");
    await assert.rejects(probabilisticWeekly({value:(flag,fallback)=>values[flag]??fallback,required:flag=>values[flag]},config,asOf),/not pinned/);
    const badInput=structuredClone(fixture);badInput.leagueId="wrong";
    await assert.rejects(runBasketballModel({...options,input:badInput}),/mismatch/);
    assert.equal((await modelCommand("model-status",flags,config,root,asOf) as {stale:boolean}).stale,true);
    await runBasketballModel(options);
    assert.equal((await modelCommand("model-status",flags,config,root,asOf) as {stale:boolean}).stale,false);
    await writeFile(join(first.directory,"posterior.npz"),"tampered");
    await assert.rejects(verifyModelRun(first.directory),/integrity/);
  }finally{await rm(root,{recursive:true,force:true});}
});

test("ModelPlayerSchema accepts optional eligibleGroups and WeeklyOptimizeResponseSchema validates Contract 2", () => {
  const base = {
    id: "p1", fantraxId: "fx1", name: "Guard Forward", teamId: "t1", position: "G" as const,
    ownership: "rostered" as const, fantasyTeamId: "ft1", availability: "available" as const,
    statusObservedAt: "2026-11-16T10:00:00Z", eligible: true
  };
  assert.equal(ModelPlayerSchema.parse(base).eligibleGroups, undefined);
  assert.deepEqual(ModelPlayerSchema.parse({ ...base, eligibleGroups: ["G", "F/C"] }).eligibleGroups, ["G", "F/C"]);
  assert.throws(() => ModelPlayerSchema.parse({ ...base, eligibleGroups: ["C"] }));

  const parsed = WeeklyOptimizeResponseSchema.parse({
    periodId: "3",
    teamId: "team-1",
    opponentTeamId: "team-2",
    categories: ["PTS", "REB", "AST", "ST", "BLK", "3PTM", "FG%", "FT%"],
    currentLineup: { playerIds: ["p1"], expectedCategoryWins: 4.1, matchupWinProbability: 0.52, categoryWinProbabilities: { PTS: 0.6 } },
    bestLineup: { playerIds: ["p1"], slots: [{ playerId: "p1", slot: "G" }], expectedCategoryWins: 4.5, matchupWinProbability: 0.61, categoryWinProbabilities: { PTS: 0.65 } },
    addDropRecommendations: [{ addPlayerId: "fa1", dropPlayerId: "p1", deltaExpectedCategoryWins: 0.4, expectedCategoryWins: 4.9, matchupWinProbability: 0.68, bestLineupPlayerIds: ["fa1"] }]
  });
  assert.equal(parsed.bestLineup.slots[0]?.slot, "G");
});

test("acquireBasketballLock reclaims dead-PID same-host lock, cleans orphaned .stage-* dirs, and refuses live lock", async () => {
  const dir = await mkdtemp(join(tmpdir(), "pmt-bball-lock-"));
  try {
    const lockPath = join(dir, "refresh.lock");
    await writeFile(lockPath, JSON.stringify({ token: "dead", pid: 99999999, host: hostname(), startedAt: "2026-11-16T00:00:00Z" }));
    await mkdir(join(dir, ".stage-orphan-123"), { recursive: true });

    const lock = await acquireBasketballLock(lockPath, "busy");
    const entries = await readdir(dir);
    assert.ok(entries.some(e => e.startsWith("refresh.lock.stale-")));
    assert.ok(!entries.some(e => e.startsWith(".stage-orphan-")));
    await assert.rejects(acquireBasketballLock(lockPath, "busy"), /busy/);
    await lock.release();
    assert.ok(!existsSync(lockPath));
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
