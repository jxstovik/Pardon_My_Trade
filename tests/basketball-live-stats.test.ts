import { test } from "node:test";
import assert from "node:assert/strict";
import { readFile, mkdir, mkdtemp, writeFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { PublicSourceConfigSchema, acquirePublicBasketball } from "../src/basketball/live-stats.js";
import { ConfigSchema } from "../src/basketball/contracts.js";
import { modelCommand } from "../src/basketball/model-cli.js";
import { validateModelBundle } from "../src/basketball/model-contracts.js";
const config=ConfigSchema.parse(JSON.parse(await readFile("config/basketball/banging-3s.json","utf8")));
const publicConfig=JSON.parse(await readFile("config/basketball/public-data.json","utf8"));

test("public data acquisition has bounded sources and explicit reviewed alias evidence",()=>{
  assert.equal(PublicSourceConfigSchema.parse(publicConfig).liveConcurrency,3);
  assert.throws(()=>PublicSourceConfigSchema.parse({...publicConfig,liveConcurrency:100}));
  assert.throws(()=>PublicSourceConfigSchema.parse({...publicConfig,provider:"unknown"}));
  assert.ok(publicConfig.nameAliases[0].gameChecks.length>0);
});

test("stale or foreign Fantrax evidence fails before network acquisition and preserves last success",async()=>{
  const root=await mkdtemp(join(tmpdir(),"pmt-live-source-"));
  try {
    const directory=join(root,config.leagueId,"public-data");await mkdir(directory,{recursive:true});
    const pointer={revision:"prior-input"};await writeFile(join(directory,"current.json"),JSON.stringify(pointer));
    const path=join(root,"metadata.json");
    await writeFile(path,JSON.stringify({leagueId:config.leagueId,season:"2026-27",competition:"NCAAB-men",observedAt:"2025-01-01T00:00:00Z"}));
    const job={provider:"sportsdataverse-espn" as const,publicConfigPath:"config/basketball/public-data.json",fantraxMetadataPath:path,periodsSourcePath:"config/basketball/banging-3s.capture.json"};
    await assert.rejects(acquirePublicBasketball(root,config,job),/Fresh authenticated/);
    assert.deepEqual(JSON.parse(await readFile(join(directory,"current.json"),"utf8")),pointer);
    const attempt=JSON.parse(await readFile(join(directory,"last-attempt.json"),"utf8"));assert.equal(attempt.retainedInputStale,true);
    await writeFile(path,JSON.stringify({leagueId:"foreign",season:"2026-27",competition:"NCAAB-men",observedAt:new Date().toISOString()}));
    await assert.rejects(acquirePublicBasketball(root,config,job),/scope mismatch/);
  }finally{await rm(root,{recursive:true,force:true});}
});

test("source publication and exact-data coverage cannot reach beyond the cutoff",async()=>{
  const bundle=JSON.parse(await readFile("tests/fixtures/basketball-model.json","utf8"));
  bundle.sources[0].publishedAt="2026-11-16T00:00:00Z";
  assert.throws(()=>validateModelBundle(bundle,new Date("2026-11-16T12:00:00Z")),/publication/);
  delete bundle.sources[0].publishedAt;bundle.sources[0].dataThrough="2026-11-17T00:00:00Z";
  assert.throws(()=>validateModelBundle(bundle,new Date("2026-11-16T12:00:00Z")),/coverage exceeds cutoff/);
});

test("Fantrax export import rejects partial and wrongly scoped identity evidence",async()=>{
  const root=await mkdtemp(join(tmpdir(),"pmt-fantrax-export-"));
  try {
    const csv=join(root,"players.csv"),metadata=join(root,"metadata.json");await writeFile(csv,'"ID","Player"\n"*p*","Example"\n');
    await writeFile(metadata,JSON.stringify({leagueId:config.leagueId,season:"2026-27",scope:"first-page",statView:"standard-per-game",sourceUrl:`https://www.fantrax.com/fantasy/league/${config.leagueId}/players`}));
    const values:Record<string,string>={"--csv":csv,"--metadata":metadata};
    await assert.rejects(modelCommand("model-fantrax-import",{value:(flag,fallback)=>values[flag]??fallback,required:flag=>values[flag]},config,root,new Date()),/all-player Standard/);
  }finally{await rm(root,{recursive:true,force:true});}
});
