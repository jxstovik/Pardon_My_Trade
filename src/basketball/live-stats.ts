import { readFile, mkdir, readdir, rename, rm, writeFile } from "node:fs/promises";
import { createHash, randomUUID } from "node:crypto";
import { join, resolve } from "node:path";
import { z } from "zod";
import { type BasketballConfig } from "./contracts.js";
import { validateModelBundle } from "./model-contracts.js";
import { invokeModelPython } from "./model-runner.js";
import { atomicJson, contentHash, immutableText } from "./store.js";
import { acquireBasketballLock } from "./lock.js";

const readJson=async(path:string)=>JSON.parse(await readFile(path,"utf8"));
export const PublicSourceConfigSchema=z.object({
  schemaVersion:z.literal(1),provider:z.literal("sportsdataverse-espn"),seasonEndingYears:z.array(z.number().int()).min(1),
  maxPublicationAgeHours:z.number().positive(),maxFantraxAgeHours:z.number().positive(),liveLookbackDays:z.number().int().min(1).max(7),
  liveConcurrency:z.number().int().min(1).max(4),liveMaximumGames:z.number().int().positive().max(500),
  schoolOverrides:z.record(z.string(),z.object({teamId:z.string(),teamName:z.string(),fantraxLogo:z.string()}).strict()),
  nameAliases:z.array(z.object({fantraxId:z.string(),fantraxName:z.string(),providerId:z.string(),providerName:z.string(),teamId:z.string(),
    evidenceUrls:z.array(z.url()).min(1),verification:z.string(),gameChecks:z.array(z.record(z.string(),z.union([z.string(),z.number()])))}).strict()),
  documentation:z.string()
}).strict();
export type PublicSourceJob={provider:"sportsdataverse-espn";publicConfigPath:string;fantraxMetadataPath:string;periodsSourcePath:string;weeklyInputPath?:string;gameEvidencePath?:string};

/** Acquisition is a read-only provider operation. It cannot change an active model or a lineup. */
export async function acquirePublicBasketball(root:string,config:BasketballConfig,job:PublicSourceJob,python?:string) {
  const directory=resolve(root,config.leagueId,"public-data");await mkdir(directory,{recursive:true});
  const lock=await acquireBasketballLock(join(directory,"acquire.lock"),"Public data acquisition running or interrupted; inspect acquire.lock");
  const stage=join(directory,`.stage-${lock.token}`);lock.setStage(stage);await mkdir(stage,{recursive:true});
  try {
    const publicConfig=PublicSourceConfigSchema.parse(await readJson(resolve(job.publicConfigPath)));
    const metadata=await readJson(resolve(job.fantraxMetadataPath));
    if(!Number.isFinite(Date.parse(metadata.observedAt))||Date.parse(metadata.observedAt)>Date.now())throw new Error("Invalid/future Fantrax export observation");
    if(metadata.leagueId!==config.leagueId||metadata.season!==config.rules.seasonLabel||metadata.competition!=="NCAAB-men")throw new Error("Fantrax export scope mismatch");
    if(new Date().getTime()-Date.parse(metadata.observedAt)>publicConfig.maxFantraxAgeHours*3600e3)throw new Error("Fresh authenticated full Fantrax export required");
    const capture=await readJson(resolve(job.periodsSourcePath));
    if(capture.leagueId!==config.leagueId)throw new Error("Period source league mismatch");
    const periods=capture.leagueInfo.scoringPeriods.map((p:{number:number;startDate:string;endDate:string})=>({id:String(p.number),
      startAt:new Date(p.startDate).toISOString(),endAt:new Date(p.endDate).toISOString(),countingRulesVerified:false}));
    const weeklyCapture=job.weeklyInputPath?await readJson(resolve(job.weeklyInputPath)):null;
    if(weeklyCapture && (weeklyCapture.leagueId!==config.leagueId||weeklyCapture.season!==config.rules.seasonLabel))throw new Error("Weekly mapping scope mismatch");
    const gameEvidence=job.gameEvidencePath?await readJson(resolve(job.gameEvidencePath)):null;
    const request={gameEvidence,publicConfig,fantraxMetadata:metadata,cutoff:new Date().toISOString(),cacheDirectory:join(directory,"raw"),periods,weeklyCapture};
    await writeFile(join(stage,"acquisition-request.json"),JSON.stringify(request,null,2)+"\n",{mode:0o600});
    await invokeModelPython("acquire-public",join(stage,"acquisition-request.json"),stage,600,python);
    const bundle=validateModelBundle(await readJson(join(stage,"bundle.json")),new Date());
    const audit=await readJson(join(stage,"mapping-audit.json")),summary=await readJson(join(stage,"acquisition-summary.json"));
    if(bundle.leagueId!==config.leagueId||bundle.season!==config.rules.seasonLabel||audit.fantraxRawSha256!==metadata.rawSha256)throw new Error("Acquired provider/input scope mismatch");
    if(!audit.matched.length)throw new Error("No verified Fantrax/provider identities; retaining prior input");
    const inputHash=contentHash(bundle),revision=contentHash({inputHash,audit,request});
    const out=join(directory,"revisions",revision);await mkdir(join(directory,"revisions"),{recursive:true});
    const files:Record<string,string>={};
    for(const name of await readdir(stage))files[name]=createHash("sha256").update(await readFile(join(stage,name))).digest("hex");
    await immutableText(join(stage,"manifest.json"),JSON.stringify({schemaVersion:1,revision,inputHash,files},null,2)+"\n");
    await rename(stage,out);lock.setStage(undefined);
    const inputs=resolve(root,config.leagueId,"model-inputs");await mkdir(inputs,{recursive:true});
    await immutableText(join(inputs,`${inputHash}.json`),JSON.stringify(bundle,null,2)+"\n");
    await atomicJson(join(inputs,"current.json"),{revision:inputHash});
    await atomicJson(join(directory,"current.json"),{revision,inputHash,generatedAt:bundle.observedAt});
    await atomicJson(join(directory,"last-attempt.json"),{status:"success",revision,generatedAt:bundle.observedAt});
    // Stable identities and their evidence remain inspectable without treating partial coverage as complete.
    await atomicJson(resolve(root,config.leagueId,"model-crosswalk.json"),{schemaVersion:1,leagueId:config.leagueId,season:bundle.season,
      competition:bundle.competition,observedAt:metadata.observedAt,poolComplete:bundle.poolComplete,coverageNotes:bundle.coverageNotes,
      players:bundle.players.filter(p=>p.fantraxId!==null),periods:bundle.periods,gamePeriods:Object.fromEntries(bundle.games.filter(g=>g.periodId!==null).map(g=>[g.id,g.periodId])),
      auditRevision:revision,providerNamespace:"espn"});
    return {revision,inputHash,directory:out,summary,bundle};
  } catch(error) {
    await atomicJson(join(directory,"last-attempt.json"),{status:"failed",attemptedAt:new Date().toISOString(),retainedInputStale:true,error:error instanceof Error?error.message:String(error)});
    throw error;
  } finally {await lock.release();}
}
