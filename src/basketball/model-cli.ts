import { z } from "zod";
import { acquirePublicBasketball, type PublicSourceJob } from "./live-stats.js";
import { acquireBasketballLock, type BasketballLock } from "./lock.js";
import { readFile, mkdir, writeFile, rm } from "node:fs/promises";
import { createHash } from "node:crypto";
import { extname, join, resolve } from "node:path";
import { type BasketballConfig } from "./contracts.js";
import { validateModelBundle } from "./model-contracts.js";
import { fetchCbbdPages, normalizeCbbd } from "./model-provider.js";
import { runBasketballModel, verifyModelRun, PredictionsSchema, invokeModelPython } from "./model-runner.js";
import { atomicJson, contentHash, immutableText } from "./store.js";
import { WeeklyInputSchema } from "./weekly.js";

type Flags = {value:(flag:string,fallback?:string)=>string|undefined;required:(flag:string)=>string};
const readJson=async(path:string)=>JSON.parse(await readFile(resolve(path),"utf8"));

export async function importModelInput(root:string,config:BasketballConfig,input:unknown,asOf:Date) {
  const bundle=validateModelBundle(input,asOf);
  if(bundle.leagueId!==config.leagueId||bundle.season!==config.rules.seasonLabel)throw new Error("Model input league/season mismatch");
  const revision=contentHash(bundle),directory=join(root,config.leagueId,"model-inputs");
  await mkdir(directory,{recursive:true});
  await immutableText(join(directory,`${revision}.json`),JSON.stringify(bundle,null,2)+"\n");
  await atomicJson(join(directory,"current.json"),{revision});
  return {revision,path:resolve(directory,`${revision}.json`),bundle};
}

export async function readModelInput(root:string,config:BasketballConfig) {
  const directory=join(root,config.leagueId,"model-inputs"),pointer=await readJson(join(directory,"current.json"));
  if(!/^[a-f0-9]{64}$/.test(pointer.revision))throw new Error("Invalid current model input pointer");
  const bundle=await readJson(join(directory,`${pointer.revision}.json`));
  if(contentHash(bundle)!==pointer.revision)throw new Error("Model input hash mismatch");
  return bundle;
}

export async function modelCommand(command:string,flags:Flags,config:BasketballConfig,root:string,asOf:Date) {
  const {value,required}=flags;
  const recipe=await readJson(value("--recipe","config/basketball/model-recipe.json")!);
  if(command==="model-public-fetch") {
    if(value("--as-of"))throw new Error("Live public acquisition cannot backdate --as-of");
    const job:PublicSourceJob={provider:"sportsdataverse-espn",publicConfigPath:resolve(value("--public-config","config/basketball/public-data.json")!),
      fantraxMetadataPath:resolve(value("--fantrax-metadata",join(root,config.leagueId,"fantrax-exports/latest.json"))!),
      periodsSourcePath:resolve(value("--period-source","config/basketball/banging-3s.capture.json")!),
      ...(value("--weekly-input")?{weeklyInputPath:resolve(required("--weekly-input"))}:{}),
      ...(value("--game-evidence")?{gameEvidencePath:resolve(required("--game-evidence"))}:{})};
    const result=await acquirePublicBasketball(root,config,job,value("--python"));
    if(value("--configure-daily")==="yes")await atomicJson(join(root,config.leagueId,"model-source.json"),job);
    return {revision:result.revision,inputHash:result.inputHash,directory:result.directory,summary:result.summary};
  }
  if(command==="model-fantrax-import") {
    const metadata=await readJson(required("--metadata")),bytes=await readFile(resolve(required("--csv")));
    const sha=createHash("sha256").update(bytes).digest("hex"),url=new URL(metadata.sourceUrl);
    if(metadata.leagueId!==config.leagueId||metadata.season!==config.rules.seasonLabel||metadata.scope!=="all-players"||metadata.statView!=="standard-per-game"||
      url.origin!=="https://www.fantrax.com"||!url.pathname.startsWith(`/fantasy/league/${config.leagueId}/players`)||!url.pathname.includes("statusOrTeamFilter=ALL"))
      throw new Error("Verified all-player Standard Fantrax export metadata required");
    if(metadata.rawSha256&&metadata.rawSha256!==sha)throw new Error("Fantrax export bytes do not match metadata");
    if(!Number.isFinite(Date.parse(metadata.observedAt))||Date.parse(metadata.observedAt)>asOf.getTime())throw new Error("Invalid/future Fantrax export observation");
    const directory=join(root,config.leagueId,"fantrax-exports");await mkdir(directory,{recursive:true});
    const csvPath=resolve(directory,`${sha}.csv`);await immutableText(csvPath,bytes.toString("utf8"));
    const saved={...metadata,rawSha256:sha,csvPath};await immutableText(join(directory,`${contentHash(saved)}.json`),JSON.stringify(saved,null,2)+"\n");
    await atomicJson(join(directory,"latest.json"),saved);return {sha256:sha,csvPath,observedAt:saved.observedAt};
  }
  if(command==="model-data-status") {
    const directory=join(root,config.leagueId,"public-data");
    try {
      const pointer=await readJson(join(directory,"current.json"));
      if(!/^[a-f0-9]{64}$/.test(pointer.revision))throw new Error("Invalid public-data revision pointer");
      const out=join(directory,"revisions",pointer.revision),manifest=await readJson(join(out,"manifest.json"));
      const raw=await readFile(join(out,"acquisition-summary.json"));
      if(createHash("sha256").update(raw).digest("hex")!==manifest.files["acquisition-summary.json"])throw new Error("Public-data summary integrity failure");
      const job=await readJson(join(root,config.leagueId,"model-source.json"));
      const metadata=await readJson(job.fantraxMetadataPath),ageHours=(asOf.getTime()-Date.parse(metadata.observedAt))/3600e3;
      const attempt=await readJson(join(directory,"last-attempt.json"));
      return {revision:pointer.revision,inputHash:pointer.inputHash,generatedAt:pointer.generatedAt,summary:JSON.parse(raw.toString("utf8")),
        fantraxObservedAt:metadata.observedAt,fantraxAgeHours:ageHours,stale:ageHours>24||attempt.status!=="success",lastAttempt:attempt,directory:resolve(out)};
    }catch(error){if((error as NodeJS.ErrnoException).code==="ENOENT")return {configured:false,stale:true,reason:"No successful configured public acquisition"};throw error;}
  }
  if(command==="model-status") {
    const directory=join(root,config.leagueId,"models");
    const maybe=async(name:string)=>{try{return await readJson(join(directory,name));}catch(error){if((error as NodeJS.ErrnoException).code==="ENOENT")return null;throw error;}};
    const latest=await maybe("latest-research.json"),attempt=await maybe("last-attempt.json");
    if(latest){if(!/^[a-f0-9]{64}$/.test(latest.runId))throw new Error("Invalid model pointer");await verifyModelRun(join(directory,"runs",latest.runId));}
    const ageHours=latest?(asOf.getTime()-Date.parse(latest.cutoff))/3600e3:null;
    return {latestResearch:latest,lastAttempt:attempt,stale:ageHours===null||ageHours>24||attempt?.status==="failed",ageHours,
      activeModelChanged:false,approvalState:"experimental"};
  }
  if(command==="model-import-public") {
    const crosswalk=await readJson(required("--crosswalk")),mapping=await readJson(required("--mapping"));
    const out=resolve(required("--out"));await mkdir(out,{recursive:true});
    const rawDir=join(root,config.leagueId,"model-inputs","raw");await mkdir(rawDir,{recursive:true});
    const files:Record<string,string>={};
    for(const kind of ["games","players","teams"]) {
      const original=resolve(required(`--${kind}`)),bytes=await readFile(original);
      const sha=createHash("sha256").update(bytes).digest("hex"),path=resolve(rawDir,`${sha}${extname(original)}`);
      try {await writeFile(path,bytes,{flag:"wx",mode:0o600});}
      catch(error){if((error as NodeJS.ErrnoException).code!=="EEXIST")throw error;if(!(await readFile(path)).equals(bytes))throw new Error("Public raw archive conflict");}
      files[kind]=path;
    }
    const request={crosswalk,mapping,observedAt:asOf.toISOString(),files};
    const path=join(out,"public-import-request.json");await immutableText(path,JSON.stringify(request,null,2)+"\n");
    await invokeModelPython("import-public",path,out,120,value("--python"));
    return importModelInput(root,config,await readJson(join(out,"bundle.json")),asOf);
  }
  if(command==="model-import") {
    const saved=await importModelInput(root,config,await readJson(required("--input")),asOf);
    return {revision:saved.revision,path:saved.path,players:saved.bundle.players.length,observations:saved.bundle.observations.length};
  }
  if(command==="model-fetch"||command==="model-daily") {
    const directory=join(root,config.leagueId,"models");await mkdir(directory,{recursive:true});
    const dailyLockPath=join(directory,"daily.lock");
    let dailyLockHandle:BasketballLock|undefined;
    if(command==="model-daily") {
      dailyLockHandle=await acquireBasketballLock(dailyLockPath,"Daily model job already running or interrupted; inspect daily.lock before recovery",{cleanOrphanedStages:false});
    }
    try {
      if(command==="model-daily") {
        let source:PublicSourceJob|undefined;
        try {source=await readJson(join(root,config.leagueId,"model-source.json"));}
        catch(error){if((error as NodeJS.ErrnoException).code!=="ENOENT")throw error;}
        if(source?.provider==="sportsdataverse-espn") {
          if(value("--as-of"))throw new Error("Live public daily acquisition cannot backdate --as-of");
          const acquired=await acquirePublicBasketball(root,config,source,value("--python"));
          return await runBasketballModel({command:"refresh",config,root,input:acquired.bundle,recipe,asOf:new Date(),python:value("--python")});
        }
      }
      let prior;try{prior=await readModelInput(root,config);}catch(error){if((error as NodeJS.ErrnoException).code!=="ENOENT")throw error;}
      let input=prior;
      if(command==="model-fetch"||process.env.CBBD_API_KEY) {
        // Fetching is an actual observation now, never an as-of historical replay.
        if(value("--as-of"))throw new Error("Network acquisition cannot backdate --as-of; import saved inputs for replay");
        const crosswalkPath=value("--crosswalk",join(root,config.leagueId,"model-crosswalk.json"))!;
        const crosswalk=await readJson(crosswalkPath);
        if(Date.now()-Date.parse(crosswalk.observedAt)>86400e3) {
          crosswalk.poolComplete=false;crosswalk.coverageNotes.push("Ownership/eligibility crosswalk older than 24 hours");
        }
        const from=value("--from",new Date(Date.now()-7*86400e3).toISOString().slice(0,10))!;
        const to=value("--to",new Date(Date.now()+14*86400e3).toISOString().slice(0,10))!;
        const pages=await fetchCbbdPages(from,to,process.env.CBBD_API_KEY??"");
        const rawDir=join(root,config.leagueId,"model-inputs","raw");await mkdir(rawDir,{recursive:true});
        for(const page of pages)await immutableText(join(rawDir,`${contentHash(page)}.json`),JSON.stringify(page,null,2)+"\n");
        input=normalizeCbbd(crosswalk,pages,prior);asOf=new Date();
      } else if(value("--input"))input=await readJson(required("--input"));
      if(!input)throw new Error("No current exact game-log bundle. Configure CBBD_API_KEY and a verified crosswalk, or import public archive observations.");
      if(asOf.getTime()-Date.parse(input.observedAt)>86400e3)throw new Error("Model input is older than 24 hours; retaining last successful predictions as stale");
      const saved=await importModelInput(root,config,input,asOf);
      if(command==="model-fetch")return {revision:saved.revision,path:saved.path,activeModelChanged:false};
      return await runBasketballModel({command:"refresh",config,root,input:saved.bundle,recipe,asOf,python:value("--python")});
    } catch(error) {
      await atomicJson(join(directory,"last-attempt.json"),{status:"failed",command,attemptedAt:new Date().toISOString(),error:error instanceof Error?error.message:String(error),retainedForecastStale:true});
      throw error;
    } finally {
      if(dailyLockHandle)await dailyLockHandle.release();
    }
  }
  const input=value("--input")?await readJson(required("--input")):await readModelInput(root,config);
  if(!["model-refresh","model-predict","model-evaluate"].includes(command))throw new Error(`Unknown model command: ${command}`);
  return runBasketballModel({command:command.slice(6) as "refresh"|"predict"|"evaluate",config,root,input,recipe,asOf,
    modelDirectory:value("--model"),evaluationPolicy:value("--policy")?await readJson(required("--policy")):undefined,python:value("--python")});
}

/** The probabilistic lane consumes archived joint samples; the legacy board lane remains unchanged. */
export async function probabilisticWeekly(flags:Flags,config:BasketballConfig,asOf:Date) {
  const directory=resolve(flags.required("--predictions")),manifest=await verifyModelRun(directory);
  const predictions=PredictionsSchema.parse(await readJson(join(directory,"predictions.json")));
  const input=WeeklyInputSchema.parse(await readJson(flags.required("--input")));
  if(predictions.leagueId!==config.leagueId||predictions.season!==config.rules.seasonLabel||input.leagueId!==config.leagueId||input.teamId!==config.teamId||input.season!==predictions.season)
    throw new Error("Probabilistic weekly scope mismatch");
  if(Date.parse(predictions.cutoff)>asOf.getTime()||Date.parse(input.observedAt)>asOf.getTime())throw new Error("Future weekly input/forecast");
  let gameMappings:{fantraxId:string;fantraxGameId:string;providerGameId:string;verified:boolean}[]=[];
  if(flags.value("--game-crosswalk")) {
    const path=resolve(flags.required("--game-crosswalk")),raw=await readFile(path),audit=JSON.parse(raw.toString("utf8"));
    const {dirname,basename}=await import("node:path"),proof=await readJson(join(dirname(path),"manifest.json"));
    if(proof.inputHash!==predictions.inputHash||proof.files[basename(path)]!==createHash("sha256").update(raw).digest("hex"))throw new Error("Game crosswalk is not pinned to prediction input");
    gameMappings=audit.gameMappings;
  }
  const blockers=[...input.unresolvedRules];
  if(asOf.getTime()-Date.parse(predictions.cutoff)>86400e3)blockers.push("forecast older than 24 hours");
  if(asOf.getTime()-Date.parse(input.observedAt)>86400e3)blockers.push("roster observation older than 24 hours");
  if(new Set(input.players.map(p=>p.id)).size!==input.players.length||new Set(input.currentActiveIds).size!==input.currentActiveIds.length)throw new Error("Duplicate weekly identity");
  const selected:{playerId:string;gameId:string}[]=[];
  for(const id of input.currentActiveIds) {
    const player=input.players.find(p=>p.id===id&&p.ownership==="own");
    if(!player)throw new Error("Active identity not owned");
    if(!player.scheduleComplete||!player.games) {blockers.push(`missing schedule: ${id}`);continue;}
    for(const g of player.games.filter(g=>g.state==="scheduled")) {
      const mappings=gameMappings.filter(m=>m.fantraxId===id&&m.fantraxGameId===g.id&&m.verified);
      if(new Set(mappings.map(m=>m.providerGameId)).size>1)throw new Error("Ambiguous physical game crosswalk");
      const gameId=mappings[0]?.providerGameId??g.id;
      const forecast=predictions.players.find(p=>p.fantraxId===id&&p.gameId===gameId);
      if(!forecast){blockers.push(`missing game forecast: ${id}/${g.id}`);continue;}
      if(forecast.name!==player.name)throw new Error("Weekly player name/ID mismatch");
      if(g.date<input.period.firstDate||g.date>input.period.lastDate)throw new Error("Weekly game outside selected period");
      if(!g.startAt||Date.parse(g.startAt)!==Date.parse(forecast.startAt))blockers.push(`unverified game instant: ${g.id}`);
      if(Date.parse(forecast.startAt)<=asOf.getTime())blockers.push(`started game: ${g.id}`);
      selected.push({playerId:forecast.playerId,gameId:forecast.gameId});
    }
  }
  const revision=contentHash({manifest,input,gameMappings,asOf:asOf.toISOString()}),out=resolve(flags.required("--out"),revision);
  await mkdir(out,{recursive:true});
  const request={directory,selected,blockers,leagueId:input.leagueId,season:input.season,period:input.period,
    generatedAt:asOf.toISOString(),predictionRunId:manifest.runId,inputHash:contentHash(input)};
  const path=join(out,"weekly-request.json");await immutableText(path,JSON.stringify(request,null,2)+"\n");
  await invokeModelPython("weekly",path,out,120,flags.value("--python"));
  return {revision,directory:out,blockers,activeModelChanged:false,liveActionsExecuted:0};
}

export const WeeklyOptimizeResponseSchema = z.object({
  periodId: z.string().min(1),
  teamId: z.string().min(1),
  opponentTeamId: z.string().min(1).nullable(),
  categories: z.array(z.string()).min(1),
  currentLineup: z.object({
    playerIds: z.array(z.string()),
    expectedCategoryWins: z.number(),
    matchupWinProbability: z.number(),
    categoryWinProbabilities: z.record(z.string(), z.number())
  }),
  bestLineup: z.object({
    playerIds: z.array(z.string()),
    slots: z.array(z.object({ playerId: z.string(), slot: z.enum(["G", "F/C", "FLEX"]) })),
    expectedCategoryWins: z.number(),
    matchupWinProbability: z.number(),
    categoryWinProbabilities: z.record(z.string(), z.number())
  }),
  addDropRecommendations: z.array(z.object({
    addPlayerId: z.string(),
    dropPlayerId: z.string(),
    deltaExpectedCategoryWins: z.number(),
    expectedCategoryWins: z.number(),
    matchupWinProbability: z.number(),
    bestLineupPlayerIds: z.array(z.string())
  }))
});

/** Invoke Python vectorized H2H 8-category optimizer (`run.py optimize`) per Contract 2. */
export async function probabilisticWeeklyOptimize(flags:Flags,config:BasketballConfig,asOf:Date) {
  const directory=resolve(flags.required("--predictions")),manifest=await verifyModelRun(directory);
  const predictions=PredictionsSchema.parse(await readJson(join(directory,"predictions.json")));
  const input=WeeklyInputSchema.parse(await readJson(flags.required("--input")));
  if(predictions.leagueId!==config.leagueId||predictions.season!==config.rules.seasonLabel||input.leagueId!==config.leagueId||input.teamId!==config.teamId||input.season!==predictions.season)
    throw new Error("Probabilistic weekly-optimize scope mismatch");
  if(Date.parse(predictions.cutoff)>asOf.getTime()||Date.parse(input.observedAt)>asOf.getTime())throw new Error("Future weekly input/forecast");

  const byFantrax=new Map<string,{playerId:string;eligibleGroups?:Array<"G"|"F/C">}>();
  try {
    const req=await readJson(join(directory,"request.json")) as {bundle?:{players?:Array<{id:string;fantraxId:string|null;position:string;eligibleGroups?:Array<"G"|"F/C">}>}};
    for(const p of req.bundle?.players??[]) {
      if(!p.fantraxId)continue;
      const groups:Array<"G"|"F/C">=p.eligibleGroups?.length?p.eligibleGroups:p.position==="G"?["G"]:p.position==="F"||p.position==="C"?["F/C"]:["G","F/C"];
      byFantrax.set(p.fantraxId,{playerId:p.id,eligibleGroups:groups});
    }
  } catch (error) {
    if((error as NodeJS.ErrnoException).code!=="ENOENT")throw error;
  }
  for(const p of predictions.players) {
    if(p.fantraxId && !byFantrax.has(p.fantraxId))byFantrax.set(p.fantraxId,{playerId:p.playerId,eligibleGroups:["G","F/C"]});
  }

  const activeSet=new Set(input.currentActiveIds);
  const mapPlayer=(p:typeof input.players[number])=>{
    const mapped=byFantrax.get(p.id);
    return {
      playerId:mapped?.playerId??p.id,
      fantraxId:p.id,
      name:p.name,
      eligibleGroups:mapped?.eligibleGroups??(["G","F/C"] as Array<"G"|"F/C">),
      currentlyStarted:activeSet.has(p.id)
    };
  };
  const roster=input.players.filter(p=>p.ownership==="own").map(mapPlayer);
  const freeAgents=input.players.filter(p=>p.ownership!=="own").map(({ownership:_o,...p})=>{
    const m=mapPlayer({...p,ownership:"free-agent"} as typeof input.players[number]);
    return {playerId:m.playerId,fantraxId:m.fantraxId,name:m.name,eligibleGroups:m.eligibleGroups};
  });
  const periodId=flags.value("--period")??String(input.period.number);
  const opponentTeamId=flags.value("--opponent")??input.period.opponentTeamId??null;
  const maxAddDrops=Number(flags.value("--max-add-drops","10"));
  if(!Number.isInteger(maxAddDrops)||maxAddDrops<0)throw new Error("Invalid --max-add-drops");

  const revision=contentHash({manifest,input,periodId,opponentTeamId,maxAddDrops,asOf:asOf.toISOString()});
  const out=resolve(flags.required("--out"),revision);
  await mkdir(out,{recursive:true});
  const request={directory,periodId,teamId:input.teamId,opponentTeamId,roster,freeAgents,maxAddDrops};
  const reqPath=join(out,"optimize-request.json");
  await immutableText(reqPath,JSON.stringify(request,null,2)+"\n");
  await invokeModelPython("optimize",reqPath,out,120,flags.value("--python"));
  const result=WeeklyOptimizeResponseSchema.parse(await readJson(join(out,"optimize.json")));
  return {revision,directory:out,optimization:result,activeModelChanged:false,liveActionsExecuted:0};
}
