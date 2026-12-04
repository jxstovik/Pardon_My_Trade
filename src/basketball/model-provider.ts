import { createHash } from "node:crypto";
import { z } from "zod";
import { contentHash } from "./store.js";
import { type ModelBundle, type ModelPlayer, ModelPlayerSchema, validateModelBundle } from "./model-contracts.js";

export const ModelCrosswalkSchema = z.object({
  schemaVersion:z.literal(1), leagueId:z.string().min(1), season:z.string().min(1),
  competition:z.literal("NCAAB-men"), observedAt:z.iso.datetime({offset:true}), poolComplete:z.boolean(),
  coverageNotes:z.array(z.string()), players:z.array(ModelPlayerSchema),
  periods:z.array(z.object({id:z.string().min(1),startAt:z.iso.datetime({offset:true}),endAt:z.iso.datetime({offset:true}),countingRulesVerified:z.boolean()}).strict()),
  gamePeriods:z.record(z.string(),z.string())
}).strict();
const numericId = z.union([z.string().min(1),z.number().int()]).transform(String);
const shot = z.object({made:z.number().int().nonnegative(),attempted:z.number().int().nonnegative()});
const boxPlayer = z.object({athleteId:numericId,name:z.string(),position:z.string().nullable().optional(),minutes:z.number().nonnegative(),
  points:z.number().int().nonnegative(),assists:z.number().int().nonnegative(),steals:z.number().int().nonnegative(),blocks:z.number().int().nonnegative(),
  rebounds:z.object({total:z.number().int().nonnegative()}),fieldGoals:shot,threePointFieldGoals:shot,freeThrows:shot});
const game = z.object({id:numericId,season:z.number().int(),startDate:z.iso.datetime({offset:true}),startTimeTbd:z.boolean(),
  homeTeamId:numericId,awayTeamId:numericId,neutralSite:z.boolean(),status:z.enum(["scheduled","in_progress","final","postponed","cancelled"])});
const box = z.object({gameId:numericId,teamId:numericId,opponentId:numericId,gameMinutes:z.number().nullable(),players:z.array(boxPlayer)});
const teamBox = z.object({gameId:numericId,teamId:numericId,opponentId:numericId,gameMinutes:z.number().nullable(),teamStats:z.object({possessions:z.number().nullable()})});
export type ProviderPage = {endpoint:"/games"|"/games/players"|"/games/teams"; url:string; observedAt:string; raw:string};

/** Adapter for the provider's documented /games, /games/players and /games/teams responses. */
export function normalizeCbbd(crosswalkInput:unknown, pages:ProviderPage[], prior?:ModelBundle):ModelBundle {
  prior=prior?structuredClone(prior):undefined;
  const crosswalk=ModelCrosswalkSchema.parse(crosswalkInput);
  if(new Set(crosswalk.players.map(p=>p.id)).size!==crosswalk.players.length)throw new Error("Provider crosswalk identity collision");
  const mapped=crosswalk.players.flatMap(p=>p.fantraxId===null?[]:[p.fantraxId]);
  if(new Set(mapped).size!==mapped.length)throw new Error("Fantrax crosswalk collision");
  if(prior && (prior.leagueId!==crosswalk.leagueId||prior.season!==crosswalk.season||prior.competition!==crosswalk.competition))throw new Error("Prior model bundle scope mismatch");
  const observedAt=pages.map(p=>p.observedAt).sort((a,b)=>Date.parse(a)-Date.parse(b)).at(-1);
  if(!observedAt||Date.parse(crosswalk.observedAt)>Date.parse(observedAt))throw new Error("Missing provider pages or future crosswalk");
  const sources=new Map(prior?.sources.map(s=>[s.id,s])??[]);
  const games=new Map(prior?.games.map(g=>[g.id,g])??[]);
  const players=new Map<string,ModelPlayer>(prior?.players.map(p=>[p.id,p])??[]);
  const observations=[...(prior?.observations??[])], teamObservations=[...(prior?.teamObservations??[])];
  const observationVersions=new Map(observations.map(row=>[`${row.gameId}/${row.playerId}/${row.observedAt}`,contentHash(row)]));
  const teamVersions=new Map(teamObservations.map(row=>[`${row.gameId}/${row.teamId}/${row.observedAt}`,contentHash(row)]));
  const ordered=[...pages].sort((a,b)=>Date.parse(a.observedAt)-Date.parse(b.observedAt)||Number(a.endpoint!=="/games")-Number(b.endpoint!=="/games"));
  const quarantined:string[]=[];
  for(const page of ordered) {
    const sha256=createHash("sha256").update(page.raw).digest("hex"),sourceId=`cbbd-${sha256}-${Date.parse(page.observedAt)}`;
    sources.set(sourceId,{id:sourceId,provider:"cbbd",url:page.url,observedAt:page.observedAt,sha256,license:"https://collegebasketballdata.com/terms; private retained input"});
    const json:unknown=JSON.parse(page.raw),seenPage=new Set<string>();
    if(page.endpoint==="/games")for(const g of z.array(game).parse(json)) {
      if(seenPage.has(g.id))throw new Error("Duplicate provider game");seenPage.add(g.id);
      if(g.status==="in_progress"||g.startTimeTbd) {quarantined.push(`${g.id}: in-progress or unknown tip instant`);continue;}
      const id=`cbbd:${g.id}`;
      games.set(id,{id,season:g.season,startAt:g.startDate,observedAt:page.observedAt,sourceId,homeTeamId:g.homeTeamId,awayTeamId:g.awayTeamId,
        neutral:g.neutralSite,status:g.status,durationMinutes:g.status==="final"?(games.get(id)?.durationMinutes??null):null,
        periodId:crosswalk.gamePeriods[id]??null});
    }
    if(page.endpoint==="/games/players")for(const rawRow of z.array(z.unknown()).parse(json)) {
      const parsed=box.safeParse(rawRow);
      if(!parsed.success) {quarantined.push("incomplete player box excluded");continue;}
      const b=parsed.data,g=games.get(`cbbd:${b.gameId}`);
      const pageKey=`${b.gameId}/${b.teamId}`;
      if(seenPage.has(pageKey)||new Set(b.players.map(p=>p.athleteId)).size!==b.players.length)throw new Error("Duplicate provider box identity");seenPage.add(pageKey);
      if(!g||g.status!=="final"||!b.gameMinutes)continue;
      g.durationMinutes=b.gameMinutes;
      for(const p of b.players) {
        const previous=players.get(p.athleteId);
        // Current school is taken from latest observed game, then overridden by explicit current crosswalk.
        if(!previous)players.set(p.athleteId,{id:p.athleteId,fantraxId:null,name:p.name,teamId:b.teamId,
          position:p.position==="G"?"G":p.position==="C"?"C":p.position==="F"?"F":"unknown",ownership:"context",fantasyTeamId:null,
          availability:"unknown",statusObservedAt:null,eligible:false});
        const stats={PTS:p.points,REB:p.rebounds.total,AST:p.assists,ST:p.steals,BLK:p.blocks,"3PTM":p.threePointFieldGoals.made,
          FGM:p.fieldGoals.made,FGA:p.fieldGoals.attempted,FTM:p.freeThrows.made,FTA:p.freeThrows.attempted};
        const row={gameId:g.id,playerId:p.athleteId,teamId:b.teamId,opponentId:b.opponentId,sourceId,observedAt:page.observedAt,
          participated:p.minutes>0,minutes:p.minutes,stats,threeAttempted:p.threePointFieldGoals.attempted};
        const versionKey=`${row.gameId}/${row.playerId}/${row.observedAt}`,sha=contentHash(row),previousVersion=observationVersions.get(versionKey);
        if(previousVersion&&previousVersion!==sha)throw new Error("Conflicting player-game version");
        if(!previousVersion){observations.push(row);observationVersions.set(versionKey,sha);}
      }
    }
    if(page.endpoint==="/games/teams")for(const rawRow of z.array(z.unknown()).parse(json)) {
      const parsed=teamBox.safeParse(rawRow);if(!parsed.success){quarantined.push("incomplete team box excluded");continue;}
      const b=parsed.data,g=games.get(`cbbd:${b.gameId}`);
      if(!g||g.status!=="final"||!b.gameMinutes||!b.teamStats.possessions)continue;
      g.durationMinutes=b.gameMinutes;
      const row={gameId:g.id,teamId:b.teamId,opponentId:b.opponentId,sourceId,observedAt:page.observedAt,possessions:b.teamStats.possessions,durationMinutes:b.gameMinutes};
      const versionKey=`${row.gameId}/${row.teamId}/${row.observedAt}`,sha=contentHash(row),previousVersion=teamVersions.get(versionKey);
      if(previousVersion&&previousVersion!==sha)throw new Error("Conflicting team-game version");
      if(!previousVersion){teamObservations.push(row);teamVersions.set(versionKey,sha);}
    }
  }
  for(const [id,g] of games)if(g.status==="final"&&g.durationMinutes===null){games.delete(id);quarantined.push(`${id}: final game duration unavailable`);}
  const lastStint=new Map<string,{teamId:string;start:number}>();
  for(const row of observations) {
    const start=Date.parse(games.get(row.gameId)!.startAt),priorStint=lastStint.get(row.playerId);
    if(!priorStint||start>priorStint.start)lastStint.set(row.playerId,{teamId:row.teamId,start});
  }
  for(const player of players.values()) {
    const latest=lastStint.get(player.id);if(latest)player.teamId=latest.teamId;
  }
  for(const player of crosswalk.players)players.set(player.id,player);
  return validateModelBundle({schemaVersion:1,leagueId:crosswalk.leagueId,season:crosswalk.season,competition:crosswalk.competition,
    observedAt,poolComplete:crosswalk.poolComplete,coverageNotes:[...crosswalk.coverageNotes,...new Set(quarantined)],
    sources:[...sources.values()],players:[...players.values()],games:[...games.values()],observations,teamObservations,periods:crosswalk.periods},new Date(observedAt));
}

/** Small date windows and explicit cap checks prevent silently truncated historical queries. */
export async function fetchCbbdPages(from:string,to:string,key:string,fetcher:typeof fetch=fetch):Promise<ProviderPage[]> {
  if(!key)throw new Error("CBBD_API_KEY is not configured; use a saved bundle or public archive import");
  const first=Date.parse(`${from}T00:00:00Z`),last=Date.parse(`${to}T00:00:00Z`);
  if(!Number.isFinite(first)||!Number.isFinite(last)||first>last||last-first>370*86400e3)throw new Error("Invalid provider date range (maximum 371 days per import)");
  const pages:ProviderPage[]=[];
  for(let day=first;day<=last;day+=86400e3)for(const endpoint of ["/games","/games/players","/games/teams"] as const) {
    const url=new URL(`https://api.collegebasketballdata.com${endpoint}`);
    url.searchParams.set("startDateRange",new Date(day).toISOString());
    url.searchParams.set("endDateRange",new Date(day+86400e3-1).toISOString());
    let response:Response|undefined;
    for(let attempt=0;attempt<3;attempt++) {
      response=await fetcher(url,{headers:{Authorization:`Bearer ${key}`},signal:AbortSignal.timeout(30000)});
      if(response.ok||!(response.status===429||response.status>=500)||attempt===2)break;
      await new Promise(done=>setTimeout(done,1000*(attempt+1)));
    }
    if(!response)throw new Error("No CBBD response");
    if(!response.ok)throw new Error(`CBBD ${endpoint} HTTP ${response.status}; retained forecast unchanged`);
    const raw=await response.text(),rows:unknown=JSON.parse(raw);
    if(!Array.isArray(rows)||rows.length>=(endpoint==="/games"?3000:1000))throw new Error("Provider response potentially truncated; narrow the request");
    pages.push({endpoint,url:url.toString(),raw,observedAt:new Date().toISOString()});
  }
  return pages;
}
