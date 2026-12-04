import { execFile, spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { createHash, randomUUID } from "node:crypto";
import { appendFile, mkdir, readFile, readdir, rename, rm, writeFile } from "node:fs/promises";
import { promisify } from "node:util";
import { hostname } from "node:os";
import { join, resolve } from "node:path";
import { z } from "zod";
import { type BasketballConfig } from "./contracts.js";
import { ModelRecipeSchema, validateModelBundle } from "./model-contracts.js";
import { atomicJson, contentHash, immutableText } from "./store.js";
import { acquireBasketballLock } from "./lock.js";

const interval = z.tuple([z.number().finite().nullable(),z.number().finite().nullable()]);
const summary = z.object({mean:z.number().finite().nullable(),median:z.number().finite().nullable(),intervals:z.object({"50":interval,"80":interval,"95":interval}),definedDraws:z.number().int().nonnegative()});
export const PredictionsSchema=z.object({schemaVersion:z.literal(1),leagueId:z.string(),season:z.string(),cutoff:z.string(),trainingCutoff:z.string(),
  inputHash:z.string(),engineHash:z.string(),approvalState:z.literal("experimental"),poolComplete:z.boolean(),coverageNotes:z.array(z.string()),
  players:z.array(z.object({playerId:z.string(),fantraxId:z.string(),name:z.string(),gameId:z.string(),teamId:z.string(),opponentId:z.string(),startAt:z.string(),
    periodId:z.string().nullable(),conditionalOnPlaying:z.boolean(),participationProbability:z.null(),flags:z.array(z.string()),statistics:z.record(z.string(),summary)})),
  weekly:z.array(z.object({playerId:z.string(),fantraxId:z.string(),name:z.string(),periodId:z.string(),gameIds:z.array(z.string()),countingRulesVerified:z.boolean(),statistics:z.record(z.string(),summary)})),
  unforecasted:z.array(z.object({playerId:z.string(),fantraxId:z.string(),reason:z.string()})),limitations:z.array(z.string())});
export type Predictions=z.infer<typeof PredictionsSchema>;
const ManifestSchema=z.object({schemaVersion:z.literal(1),runId:z.string().regex(/^[a-f0-9]{64}$/),command:z.enum(["refresh","predict","evaluate"]),
  inputHash:z.string(),recipeHash:z.string(),engineHash:z.string(),cutoff:z.string(),approvalState:z.literal("experimental"),
  files:z.record(z.string(),z.string().regex(/^[a-f0-9]{64}$/))});
const hashBytes=(bytes:Buffer|string)=>createHash("sha256").update(bytes).digest("hex");

export async function verifyModelRun(directory:string) {
  const manifest=ManifestSchema.parse(JSON.parse(await readFile(join(directory,"manifest.json"),"utf8")));
  for(const [name,sha] of Object.entries(manifest.files)) {
    if(!/^[a-z][a-z0-9.-]*$/.test(name)||hashBytes(await readFile(join(directory,name)))!==sha)throw new Error("Model artifact integrity failure");
  }
  return manifest;
}

export function renderPredictions(report:Predictions, previous?:Predictions):string {
  const lines=["# Experimental basketball predictions","",`Cutoff: ${report.cutoff}. Training cutoff: ${report.trainingCutoff}.`,
    "Conditional on playing; research model, pending calibration and promotion review.",
    `Pool coverage: ${report.poolComplete?"declared complete":"partial"}. Input: ${report.inputHash}.`,"",
    "| Player | Opponent | Tip (UTC) | Minutes | PTS mean | PTS 80% interval | Change in PTS |",
    "| --- | --- | --- | ---: | ---: | --- | ---: |"];
  const clean=(s:string)=>s.replace(/[|<>\r\n]/g," ");
  const fmt=(n:number|null|undefined)=>n===undefined||n===null?"unknown":n.toFixed(1);
  for(const row of report.players) {
    const old=previous?.players.find(p=>p.playerId===row.playerId&&p.gameId===row.gameId)?.statistics.PTS.mean;
    const now=row.statistics.PTS.mean;
    lines.push(`| ${clean(row.name)} | ${clean(row.opponentId)} | ${row.startAt} | ${fmt(row.statistics.MIN.mean)} | ${fmt(now)} | ${row.statistics.PTS.intervals["80"].map(fmt).join("–")} | ${old==null||now==null?"new":fmt(now-old)} |`);
  }
  lines.push("","Weekly rows in predictions.json retain means, medians, 50/80/95% intervals, shot attempts and made shots. Percentages are computed within each joint draw.",
    "","## Coverage and limits","",...report.coverageNotes.map(s=>`- ${clean(s)}`),...report.limitations.map(s=>`- ${clean(s)}`),
    ...report.unforecasted.map(p=>`- ${clean(p.fantraxId)}: ${clean(p.reason)}`));
  return lines.join("\n")+"\n";
}

function modelPythonEnvironment() {
  const localCompiler=resolve("data/runtime/gcc-15/bin/g++");
  const compiler=process.env.PMT_BASKETBALL_CXX?.trim()||(existsSync(localCompiler)?localCompiler:undefined);
  const localHeaders=existsSync(resolve("data/runtime/gcc-15/usr/include/python3.14/Python.h"));
  return {...process.env,PYTHONHASHSEED:"0",OMP_NUM_THREADS:"1",OPENBLAS_NUM_THREADS:"1",
    ...(localHeaders?{CPATH:[resolve("data/runtime/gcc-15/usr/include"),resolve("data/runtime/gcc-15/usr/include/python3.14"),process.env.CPATH].filter(Boolean).join(":"),
      LIBRARY_PATH:[resolve("data/runtime/gcc-15/usr/lib/x86_64-linux-gnu"),process.env.LIBRARY_PATH].filter(Boolean).join(":")} : {}),
    XDG_CACHE_HOME:resolve("data/basketball-python-cache"),ARVIZ_DATA:resolve("data/basketball-python-cache/arviz"),
    MPLCONFIGDIR:resolve("data/basketball-python-cache/matplotlib"),
    PYTENSOR_FLAGS:`compiledir=${resolve("data/basketball-python-cache/pytensor")}${compiler?`,cxx=${compiler}`:""}`};
}

export async function invokeModelPython(command:string,requestPath:string,out:string,seconds:number,python?:string) {
  const interpreter=python??process.env.PMT_BASKETBALL_PYTHON??resolve("data/basketball-model-venv/bin/python");
  await new Promise<void>((complete,reject)=>{
    const child=spawn(interpreter,[resolve("python/basketball/run.py"),command,requestPath,out],{
      stdio:["ignore","pipe","pipe"],env:modelPythonEnvironment()});
    let output="",timedOut=false,logs:Promise<void>=Promise.resolve();
    const collect=(chunk:Buffer)=>{output=(output+chunk.toString()).slice(-12000);logs=logs.then(()=>appendFile(join(out,"runtime.log"),chunk,{mode:0o600}));};
    child.stdout.on("data",collect);child.stderr.on("data",collect);
    const timer=setTimeout(()=>{timedOut=true;child.kill("SIGKILL");},seconds*1000);
    child.on("error",error=>{clearTimeout(timer);reject(new Error(`Model interpreter unavailable: ${error.message}. Install python/basketball/requirements.txt in PMT_BASKETBALL_PYTHON.`));});
    child.on("close",async code=>{clearTimeout(timer);try {await logs;}catch(error){reject(error);return;}
      if(code===0&&!timedOut)complete();else reject(new Error(timedOut?`Basketball model exceeded configured runtime: ${output}`:`Basketball model failed (${code}): ${output}`));});
  });
}

async function recordSuccess(directory:string,runId:string,cutoff:string,command:"refresh"|"predict"|"evaluate") {
  if(command!=="evaluate") {
    let prior:{cutoff:string}|undefined;
    try {prior=JSON.parse(await readFile(join(directory,"latest-research.json"),"utf8"));}
    catch(error){if((error as NodeJS.ErrnoException).code!=="ENOENT")throw error;}
    if(!prior||Date.parse(cutoff)>=Date.parse(prior.cutoff))await atomicJson(join(directory,"latest-research.json"),{runId,cutoff,approvalState:"experimental"});
  }
  await atomicJson(join(directory,"last-attempt.json"),{status:"success",runId,cutoff,command});
}

export type ModelRunOptions={command:"refresh"|"predict"|"evaluate";config:BasketballConfig;root:string;input:unknown;recipe:unknown;asOf:Date;
  modelDirectory?:string;evaluationPolicy?:unknown;python?:string};

/** Per-league exclusive writer; successful archives immutable; failures never replace the last success. */
export async function runBasketballModel(options:ModelRunOptions) {
  const directory=resolve(options.root,options.config.leagueId,"models");
  await mkdir(join(directory,"runs"),{recursive:true});
  const lock=await acquireBasketballLock(join(directory,"refresh.lock"),"Basketball model refresh already running or interrupted; inspect refresh.lock before recovery");
  let stage:string|undefined;
  try {
    const bundle=validateModelBundle(options.input,options.asOf),recipe=ModelRecipeSchema.parse(options.recipe);
    if(bundle.leagueId!==options.config.leagueId||bundle.season!==options.config.rules.seasonLabel)throw new Error("Model bundle league/season mismatch");
    const interpreter=options.python??process.env.PMT_BASKETBALL_PYTHON??resolve("data/basketball-model-venv/bin/python");
    const identity=await promisify(execFile)(interpreter,["-c",'import importlib.metadata,json,sys,subprocess,pytensor; cxx=pytensor.config.cxx; print(json.dumps({"python":sys.version,"compiler":cxx,"compilerVersion":subprocess.check_output([cxx,"--version"],text=True) if cxx else None,"packages":{k:importlib.metadata.version(k) for k in ["pymc","numpy","scipy","pytensor","arviz"]}},sort_keys=True))'],{timeout:30000,env:modelPythonEnvironment()});
    const engineFiles=(await readdir(resolve("python/basketball"))).filter(name=>name.endsWith(".py")||name==="requirements.txt").sort();
    const engineHash=contentHash({runtime:JSON.parse(identity.stdout),files:await Promise.all(engineFiles.map(async name=>[name,hashBytes(await readFile(resolve("python/basketball",name)))]))});
    const inputHash=contentHash(bundle),recipeHash=contentHash(recipe),cutoff=options.asOf.toISOString();
    let parentManifest;
    if(options.command==="predict") {
      if(!options.modelDirectory)throw new Error("model-predict requires --model pointing at a verified archived fit");
      parentManifest=await verifyModelRun(resolve(options.modelDirectory));
      if(parentManifest.command!=="refresh"||parentManifest.inputHash!==inputHash||parentManifest.engineHash!==engineHash||parentManifest.recipeHash!==recipeHash)
        throw new Error("Model/input/recipe/code mismatch; model-refresh required");
    }
    if(options.command==="evaluate"&&!options.evaluationPolicy)throw new Error("model-evaluate requires a preregistered --policy");
    const runId=contentHash({command:options.command,inputHash,recipeHash,engineHash,cutoff,parent:parentManifest??null,policy:options.evaluationPolicy??null});
    const out=join(directory,"runs",runId);
    try {const manifest=await verifyModelRun(out);await recordSuccess(directory,runId,cutoff,options.command);return {runId,directory:out,reused:true,manifest};}
    catch(error){if((error as NodeJS.ErrnoException).code!=="ENOENT")throw error;}
    stage=join(directory,`.stage-${lock.token}`);lock.setStage(stage);await mkdir(stage,{recursive:true});
    await writeFile(join(stage,"runtime-identity.json"),identity.stdout,{mode:0o600});
    const request={bundle,recipe,inputHash,engineHash,cutoff,modelDirectory:options.modelDirectory?resolve(options.modelDirectory):null,evaluationPolicy:options.evaluationPolicy??null};
    const requestPath=join(stage,"request.json");await writeFile(requestPath,JSON.stringify(request),{mode:0o600});
    await invokeModelPython(options.command,requestPath,stage,recipe.maxRuntimeSeconds,options.python);
    if(options.command!=="evaluate") {
      const report=PredictionsSchema.parse(JSON.parse(await readFile(join(stage,"predictions.json"),"utf8")));
      if(report.inputHash!==inputHash||report.engineHash!==engineHash||report.leagueId!==bundle.leagueId||report.season!==bundle.season)throw new Error("Python forecast scope/hash mismatch");
      let previous:Predictions|undefined;
      try {
        const pointer=JSON.parse(await readFile(join(directory,"latest-research.json"),"utf8"));
        if(!/^[a-f0-9]{64}$/.test(pointer.runId))throw new Error("Invalid research pointer");
        const prior=join(directory,"runs",pointer.runId);await verifyModelRun(prior);
        previous=PredictionsSchema.parse(JSON.parse(await readFile(join(prior,"predictions.json"),"utf8")));
      }catch(error){if((error as NodeJS.ErrnoException).code!=="ENOENT")throw error;}
      await writeFile(join(stage,"predictions.md"),renderPredictions(report,previous));
    }
    const files:Record<string,string>={};
    for(const name of (await readdir(stage)).sort())files[name]=hashBytes(await readFile(join(stage,name)));
    const manifest={schemaVersion:1 as const,runId,command:options.command,inputHash,recipeHash,engineHash,cutoff,approvalState:"experimental" as const,files};
    await immutableText(join(stage,"manifest.json"),JSON.stringify(manifest,null,2)+"\n");
    await rename(stage,out);stage=undefined;lock.setStage(undefined);
    await recordSuccess(directory,runId,cutoff,options.command);
    return {runId,directory:out,reused:false,manifest};
  } catch(error) {
    await atomicJson(join(directory,"last-attempt.json"),{status:"failed",attemptedAt:new Date().toISOString(),cutoff:options.asOf.toISOString(),
      command:options.command,error:error instanceof Error?error.message:String(error),retainedForecastStale:true});
    throw error;
  } finally {
    await lock.release();
  }
}
