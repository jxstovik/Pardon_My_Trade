import { z } from "zod";
import { instant } from "./contracts.js";
import { StatLineSchema } from "./categories.js";

const id = z.string().min(1);
const count = z.number().int().nonnegative();
export const ModelSourceSchema = z.object({
  id, provider: z.enum(["cbbd", "sportsdataverse", "espn", "fixture", "fantrax"]), url: z.url(),
  observedAt: instant, publishedAt: instant.optional(), dataThrough: instant.optional(), sha256: z.string().regex(/^[a-f0-9]{64}$/), license: z.string().min(1)
}).strict();
export const ModelPlayerSchema = z.object({
  id, fantraxId: id.nullable(), name: id, teamId: id, position: z.enum(["G", "F", "C", "unknown"]),
  eligibleGroups: z.array(z.enum(["G", "F/C"])).optional(),
  ownership: z.enum(["rostered", "free-agent", "waiver", "context"]), fantasyTeamId: id.nullable(),
  availability: z.enum(["unknown", "available", "out"]), statusObservedAt: instant.nullable(),
  eligible: z.boolean()
}).strict();
export const ModelGameSchema = z.object({
  id, season: z.number().int(), startAt: instant, observedAt: instant, sourceId: id,
  homeTeamId: id, awayTeamId: id, neutral: z.boolean(),
  status: z.enum(["scheduled", "final", "postponed", "cancelled"]),
  durationMinutes: z.number().min(40).max(100).nullable(), periodId: id.nullable()
}).strict();
export const GameObservationSchema = z.object({
  gameId: id, playerId: id, teamId: id, opponentId: id, sourceId: id, observedAt: instant,
  participated: z.boolean(), minutes: z.number().nonnegative(),
  stats: StatLineSchema.and(z.record(z.string(), count)), threeAttempted: count
}).strict().superRefine((row, ctx) => {
  if (row.threeAttempted > row.stats.FGA || row.stats["3PTM"] > row.threeAttempted)
    ctx.addIssue({code:"custom",message:"Invalid three-point attempts"});
  if (!row.participated && (row.minutes !== 0 || Object.values(row.stats).some(v => v !== 0) || row.threeAttempted !== 0))
    ctx.addIssue({code:"custom",message:"DNP must have zero exposure and production"});
  if (row.participated && row.minutes <= 0) ctx.addIssue({code:"custom",message:"Played row requires positive minutes"});
});
export const TeamObservationSchema = z.object({
  gameId: id, teamId: id, opponentId: id, sourceId: id, observedAt: instant,
  possessions: z.number().positive(), possessionsBasis:z.enum(["observed","box-score-estimate"]).optional(), durationMinutes: z.number().min(40).max(100)
}).strict();
export const ModelBundleSchema = z.object({
  schemaVersion: z.literal(1), leagueId: id, season: id, competition: z.literal("NCAAB-men"),
  observedAt: instant, poolComplete: z.boolean(), coverageNotes: z.array(z.string()),
  sources: z.array(ModelSourceSchema).min(1), players: z.array(ModelPlayerSchema).min(1),
  games: z.array(ModelGameSchema), observations: z.array(GameObservationSchema), teamObservations: z.array(TeamObservationSchema),
  periods: z.array(z.object({id, startAt: instant, endAt: instant, countingRulesVerified: z.boolean()}).strict())
}).strict();
export type ModelBundle = z.infer<typeof ModelBundleSchema>;
export type ModelPlayer = z.infer<typeof ModelPlayerSchema>;

/** Validate joins before a cutoff is frozen. Never infer identity from a name. */
export function validateModelBundle(input: unknown, asOf: Date): ModelBundle {
  const bundle = ModelBundleSchema.parse(input), cutoff = asOf.getTime();
  if (!Number.isFinite(cutoff) || Date.parse(bundle.observedAt) > cutoff) throw new Error("Future/invalid model bundle cutoff");
  for (const [label, rows] of [["player",bundle.players],["game",bundle.games],["source",bundle.sources],["period",bundle.periods]] as const)
    if (new Set(rows.map(r=>r.id)).size !== rows.length) throw new Error(`Duplicate ${label} identity`);
  const mapped = bundle.players.flatMap(p=>p.fantraxId === null ? [] : [p.fantraxId]);
  if (new Set(mapped).size !== mapped.length) throw new Error("Fantrax crosswalk collision");
  const players = new Map(bundle.players.map(p=>[p.id,p])), games = new Map(bundle.games.map(g=>[g.id,g]));
  const sources = new Map(bundle.sources.map(s=>[s.id,s]));
  for(const source of bundle.sources) {
    if(source.publishedAt&&Date.parse(source.publishedAt)>Date.parse(source.observedAt))throw new Error("Source publication follows observation");
    if(source.dataThrough&&Date.parse(source.dataThrough)>cutoff)throw new Error("Source outcome coverage exceeds cutoff");
  }
  const checkTime = (at:string,sourceId:string) => {
    const source = sources.get(sourceId);
    if (!source || Date.parse(at)>cutoff || Date.parse(source.observedAt)>cutoff || Date.parse(at)>Date.parse(source.observedAt))
      throw new Error("Missing source or future observation");
  };
  for (const p of bundle.players) if (p.statusObservedAt && Date.parse(p.statusObservedAt)>cutoff) throw new Error("Future player status");
  for (const period of bundle.periods) if(Date.parse(period.endAt)<=Date.parse(period.startAt)) throw new Error("Invalid period bounds");
  for (const g of bundle.games) {
    checkTime(g.observedAt,g.sourceId);
    if(g.homeTeamId===g.awayTeamId)throw new Error("Game opponents must differ");
    if(g.status==="final" && (Date.parse(g.startAt)>=cutoff || g.durationMinutes===null)) throw new Error("Final game has no elapsed time/duration");
    if(g.periodId!==null) {
      const p=bundle.periods.find(p=>p.id===g.periodId);
      if(!p)throw new Error("Unknown game period");
      // Physical date and fantasy accounting are separate; assigned periods are explicit source evidence.
    }
  }
  const versions = new Set<string>();
  for (const row of bundle.observations) {
    checkTime(row.observedAt,row.sourceId);
    const g=games.get(row.gameId);
    if(!players.has(row.playerId)||!g||g.status!=="final")throw new Error("Observation needs an identified player and final game");
    if(Date.parse(row.observedAt)<Date.parse(g.startAt))throw new Error("Box score observed before game");
    if(![g.homeTeamId,g.awayTeamId].includes(row.teamId)||![g.homeTeamId,g.awayTeamId].includes(row.opponentId)||row.teamId===row.opponentId)
      throw new Error("Observation team/opponent mismatch");
    if(row.minutes>g.durationMinutes!)throw new Error("Player minutes exceed game duration");
    const key=`${row.gameId}/${row.playerId}/${row.observedAt}`;
    if(versions.has(key))throw new Error("Duplicate player-game version"); versions.add(key);
  }
  const teamVersions = new Set<string>();
  for(const row of bundle.teamObservations) {
    checkTime(row.observedAt,row.sourceId); const g=games.get(row.gameId);
    if(!g||g.status!=="final"||Date.parse(row.observedAt)<Date.parse(g.startAt)||row.durationMinutes!==g.durationMinutes||
      ![g.homeTeamId,g.awayTeamId].includes(row.teamId)||![g.homeTeamId,g.awayTeamId].includes(row.opponentId)||row.teamId===row.opponentId)
      throw new Error("Invalid team observation");
    const key=`${row.gameId}/${row.teamId}/${row.observedAt}`;
    if(teamVersions.has(key))throw new Error("Duplicate team-game version");teamVersions.add(key);
  }
  return bundle;
}

export const ModelRecipeSchema = z.object({
  schemaVersion:z.literal(1), version:id, seed:z.number().int().nonnegative(), draws:z.number().int().min(100).max(10000),
  iterations:z.number().int().min(10), learningRate:z.number().positive().max(.1),
  stateScale:z.number().positive(), priorScale:z.number().positive(),
  forecastDays:z.number().int().min(1).max(28).default(14),minibatchSize:z.number().int().positive().default(4096),
  inference:z.enum(["advi","nuts"]), nutsTune:z.number().int().positive(),
  opponentAdjustment:z.boolean(), maxRuntimeSeconds:z.number().int().positive()
}).strict();
export type ModelRecipe = z.infer<typeof ModelRecipeSchema>;
