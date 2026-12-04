"""Public exact-count game logs with an audited, collision-intolerant Fantrax crosswalk.

SportsDataverse season archives bootstrap history; public ESPN final-game
summaries bridge the archive's publication delay. No Fantrax credentials leave
the browser. Fantrax data enters only through a verified official export.
"""
from __future__ import annotations

import collections
import csv
import hashlib
import json
import math
import re
import time
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from model import STAT_KEYS, timestamp

RELEASES={"players":("espn_mens_college_basketball_player_boxscores","player_box"),
          "teams":("espn_mens_college_basketball_team_boxscores","team_box"),
          "games":("espn_mens_college_basketball_schedules","mbb_schedule"),
          "rosters":("espn_mens_college_basketball_rosters","rosters")}
LICENSE="SportsDataverse/hoopR.mbb, CC BY 4.0; https://github.com/sportsdataverse/hoopR-mbb-data/blob/main/LICENSE.md; transformed into PMT canonical game logs"
POSITION={"G":"G","PG":"G","SG":"G","F":"F","SF":"F","PF":"F","C":"C"}
PUBLIC_FIELDS={"PTS":"points","REB":"rebounds","AST":"assists","ST":"steals","BLK":"blocks","3PTM":"three_point_field_goals_made",
               "FGM":"field_goals_made","FGA":"field_goals_attempted","FTM":"free_throws_made","FTA":"free_throws_attempted"}
DEFAULT_NAME_ALIASES_PATH=Path(__file__).resolve().parents[2]/"config"/"basketball"/"name-aliases.json"


def parse_eligible_groups(position_value):
    if not position_value:
        return []
    tokens=[t.strip().upper() for t in re.split(r"[,/]+",str(position_value)) if t.strip()]
    groups=[]
    if any(t in {"G","PG","SG"} for t in tokens):
        groups.append("G")
    if any(t in {"F","SF","PF","C","FC","F/C"} for t in tokens):
        groups.append("F/C")
    return groups


def load_name_aliases(config):
    aliases=list(config.get("nameAliases",[]))
    path_value=config.get("nameAliasesPath")
    path=Path(path_value) if path_value else DEFAULT_NAME_ALIASES_PATH
    if path.exists():
        payload=json.loads(path.read_text())
        if isinstance(payload,dict):
            aliases.extend(payload.get("nameAliases",[]))
        elif isinstance(payload,list):
            aliases.extend(payload)
    return aliases


def utc_now(): return datetime.now(timezone.utc).isoformat()
def digest(data): return hashlib.sha256(data).hexdigest()
def name_key(value): return re.sub(r"[^a-z0-9]","",unicodedata.normalize("NFKD",str(value)).encode("ascii","ignore").decode().lower())
def suffix_key(value):
    clean=re.sub(r"[.,]","",str(value)).strip()
    return name_key(re.sub(r"\s+(?:jr|sr|ii|iii|iv|v)$","",clean,flags=re.IGNORECASE))


def id_string(value):
    if value is None: raise ValueError("Missing provider identity")
    if isinstance(value,float) and not value.is_integer(): raise ValueError("Fractional provider identity")
    return str(int(value)) if isinstance(value,(int,float)) else str(value)


def exact_count(value):
    if value is None or isinstance(value,bool): raise ValueError("Missing count is not zero")
    number=float(value)
    if not math.isfinite(number) or number<0 or not number.is_integer(): raise ValueError("Invalid exact count")
    return int(number)


def iso(value):
    if isinstance(value,str): value=datetime.fromisoformat(value.replace("Z","+00:00"))
    if value.tzinfo is None: raise ValueError("Game time requires source timezone")
    return value.astimezone(timezone.utc).isoformat()


def retain_bytes(root, raw, extension):
    path=Path(root)/(digest(raw)+extension)
    path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists():
        if path.read_bytes()!=raw: raise ValueError("Immutable source conflict")
    else:
        with path.open("xb") as handle:handle.write(raw)
        path.chmod(0o600)
    return str(path.resolve())


def fetch_bytes(url):
    if not url.startswith(("https://api.github.com/repos/sportsdataverse/", "https://github.com/sportsdataverse/",
                           "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/")):
        raise ValueError("Unconfigured public source origin")
    for attempt in range(3):
        try:
            request=urllib.request.Request(url,headers={"User-Agent":"PardonMyTrade/0.2 basketball research"})
            with urllib.request.urlopen(request,timeout=45) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code not in [429,500,502,503,504] or attempt==2: raise
            time.sleep(attempt+1)
        except (urllib.error.URLError,TimeoutError):
            if attempt==2: raise
            time.sleep(attempt+1)


def acquire_archives(cache, config, as_of, fetcher=fetch_bytes):
    """Pin release metadata and raw bytes; publication and retrieval clocks stay distinct."""
    root=Path(cache);root.mkdir(parents=True,exist_ok=True)
    sources=[];families=collections.defaultdict(list);receipts=[]
    import pyarrow.parquet as pq
    for family,(tag,prefix) in RELEASES.items():
        url=f"https://api.github.com/repos/sportsdataverse/sportsdataverse-data/releases/tags/{tag}"
        raw=fetcher(url);metadata=json.loads(raw)
        receipt_path=retain_bytes(root,raw,".release.json")
        for season in config["seasonEndingYears"]:
            filename=f"{prefix}_{season}.parquet"
            asset=next((a for a in metadata["assets"] if a["name"]==filename),None)
            if asset is None: raise ValueError(f"Required public season asset unavailable: {filename}")
            if timestamp(asset["updated_at"])>timestamp(as_of): raise ValueError("Future source publication")
            if season==max(config["seasonEndingYears"]) and (timestamp(as_of)-timestamp(asset["updated_at"]))/3600>config["maxPublicationAgeHours"]:
                raise ValueError(f"Current public archive publication stale: {filename}")
            pointer=root/(filename+".receipt.json")
            prior=json.loads(pointer.read_text()) if pointer.exists() else None
            if prior and prior["publishedAt"]==asset["updated_at"] and Path(prior["path"]).exists():
                raw=Path(prior["path"]).read_bytes()
                if digest(raw)!=prior["sha256"]: raise ValueError("Cached public asset hash mismatch")
            else:raw=fetcher(asset["browser_download_url"])
            if len(raw)!=asset["size"]: raise ValueError("Public asset size mismatch")
            expected=asset.get("digest")
            if expected and expected!="sha256:"+digest(raw): raise ValueError("Public asset release digest mismatch")
            path=retain_bytes(root,raw,".parquet")
            observed_at=utc_now()
            source={"id":f"sdv-{family}-{season}-{digest(raw)}","provider":"sportsdataverse","url":asset["browser_download_url"],
                    "observedAt":observed_at,"publishedAt":iso(asset["updated_at"]),"sha256":digest(raw),"license":LICENSE}
            rows=pq.read_table(path).to_pylist()
            for row in rows:
                row["_sourceId"]=source["id"];row["_observedAt"]=observed_at
            sources.append(source);families[family].extend(rows)
            receipt={"family":family,"season":season,"url":source["url"],"publishedAt":source["publishedAt"],"validatedAt":observed_at,
                     "sha256":digest(raw),"path":path,"releaseMetadataPath":receipt_path,"rows":len(rows)}
            pointer.write_text(json.dumps(receipt,indent=2)+"\n");receipts.append(receipt)
    return dict(families),sources,receipts


def normalize_game(row):
    if not row.get("time_valid",False): raise ValueError("Tip instant unverified")
    state=row.get("status_type_state");completed=row.get("status_type_completed") is True
    name=row.get("status_type_name","")
    if completed and state=="post":
        periods=exact_count(row["status_period"]);reg=exact_count(row["format_regulation_periods"])
        if reg!=2 or periods<reg: raise ValueError("Unsupported game duration")
        duration=40+5*(periods-reg);status="final"
    elif name in ["STATUS_CANCELED","STATUS_CANCELLED"]:status="cancelled";duration=None
    elif name=="STATUS_POSTPONED":status="postponed";duration=None
    elif state=="pre":status="scheduled";duration=None
    else: raise ValueError("Game not finalized or scheduled")
    return {"id":"espn:"+id_string(row["game_id"]),"season":exact_count(row["season"]),"startAt":iso(row["game_date_time"]),
            "observedAt":row["_observedAt"],"sourceId":row["_sourceId"],"homeTeamId":id_string(row["home_id"]),
            "awayTeamId":id_string(row["away_id"]),"neutral":bool(row["neutral_site"]),"status":status,"durationMinutes":duration,"periodId":None}


def normalize_observation(row, game):
    if row.get("did_not_play") is True:
        stats={k:0 for k in STAT_KEYS};minutes=0;three=0;participated=False
    else:
        stats={key:exact_count(row[column]) for key,column in PUBLIC_FIELDS.items()}
        three=exact_count(row["three_point_field_goals_attempted"]);minutes=float(row["minutes"])
        if math.isfinite(minutes) and minutes==0 and three==0 and not any(stats.values()):
            minutes=0;participated=False
        else:
            participated=True
            if not math.isfinite(minutes) or not 0<minutes<=game["durationMinutes"]: raise ValueError("Played row lacks supported positive minute exposure")
    if not (stats["3PTM"]<=three<=stats["FGA"] and stats["FGM"]<=stats["FGA"] and stats["FTM"]<=stats["FTA"]
            and stats["3PTM"]<=stats["FGM"] and stats["PTS"]==2*stats["FGM"]+stats["3PTM"]+stats["FTM"]):
        raise ValueError("Incoherent exact box score")
    team=id_string(row["team_id"]);opponent=id_string(row["opponent_team_id"])
    if {team,opponent}!={game["homeTeamId"],game["awayTeamId"]}:raise ValueError("Game/team join mismatch")
    return {"gameId":game["id"],"playerId":id_string(row["athlete_id"]),"teamId":team,"opponentId":opponent,
            "sourceId":row["_sourceId"],"observedAt":row["_observedAt"],"participated":participated,"minutes":minutes,
            "stats":stats,"threeAttempted":three}


def reconcile_player(fantrax, observations):
    played=[r for r in observations if r["participated"]]
    expected=exact_count(fantrax["GP"]);mismatches=[];gp_diff=abs(expected-len(played))
    gross_disagreement=gp_diff>2
    if expected!=len(played):mismatches.append({"field":"GP","fantrax":expected,"provider":len(played)})
    if expected and len(played):
        for field in [*STAT_KEYS,"MIN"]:
            observed=float(fantrax[field]);actual=sum(r["minutes"] if field=="MIN" else r["stats"][field] for r in played)/len(played)
            # One-decimal display envelope is a screening assumption, never an exact total reconstruction.
            if abs(actual-observed)>.05000001 and (len(played)==expected or field!="MIN"):
                mismatches.append({"field":field,"fantrax":observed,"providerMean":actual})
            if field in STAT_KEYS and abs(actual-observed)>max(1.0,0.15*max(abs(observed),abs(actual))):
                gross_disagreement=True
    has_stat_diff=any(m["field"]!="MIN" for m in mismatches)
    return {"fantraxGP":expected,"providerGP":len(played),"countStatsAgree":not has_stat_diff,
            "grossDisagreement":gross_disagreement,"hasStatDiff":has_stat_diff,
            "mismatches":mismatches,"basis":"nearest-tenth display screening; raw exact game counts retained"}


def build_crosswalk(pool, roster, observations, config, metadata):
    by_name=collections.defaultdict(dict);by_id=collections.defaultdict(dict);by_suffix=collections.defaultdict(dict)
    for p in roster:
        pid=id_string(p["athlete_id"]);team=id_string(p["team_id"])
        by_name[name_key(p["display_name"])][(pid,team)]=p;by_id[pid][team]=p
        by_suffix[suffix_key(p["display_name"])][(pid,team)]=p
    anchors=collections.defaultdict(lambda:collections.defaultdict(list))
    for p in pool:
        candidates=by_name.get(name_key(p["Player"]),{})
        if len(candidates)==1:
            (pid,team),_=next(iter(candidates.items()))
            anchors[p["Team"]][team].append({"fantraxId":p["ID"].strip('*'),"providerId":pid,"name":p["Player"]})
    schools={};school_audit={}
    for label,teams in anchors.items():
        if label in ["(N/A)",""]:continue
        if len(teams)==1 and len(next(iter(teams.values())))>=2:
            schools[label]=next(iter(teams));school_audit[label]={"teamId":schools[label],"method":"multiple independent exact-name roster anchors; unanimous school correspondence","anchors":dict(teams)}
    for label,override in config["schoolOverrides"].items():
        known={p["team_display_name"] for p in roster if id_string(p["team_id"])==override["teamId"]}
        if override["teamName"] not in known:raise ValueError("School override contradicts current public roster")
        schools[label]=override["teamId"];school_audit[label]={**override,"method":"authenticated Fantrax school-logo identity plus exact public team name","anchors":dict(anchors.get(label,{}))}
    current_observations=collections.defaultdict(list)
    for row in observations:current_observations[row["playerId"]].append(row)
    all_aliases=load_name_aliases(config)
    aliases_by_fid={a["fantraxId"]:a for a in all_aliases if a.get("fantraxId")}
    aliases_by_name_team={(name_key(a["fantraxName"]),str(a["teamId"])):a for a in all_aliases if not a.get("fantraxId") and a.get("teamId")}
    aliases_by_name_school={(name_key(a["fantraxName"]),a["school"]):a for a in all_aliases if not a.get("fantraxId") and a.get("school")}
    matched=[];unmatched=[];claimed={}
    for p in pool:
        fid=p["ID"].strip('*');team=schools.get(p["Team"]);method="exact normalized name + corroborated current school"
        candidates={(pid,t):r for (pid,t),r in by_name.get(name_key(p["Player"]),{}).items() if t==team}
        if not candidates and team is not None:
            variants={(pid,t):r for (pid,t),r in by_suffix.get(suffix_key(p["Player"]),{}).items() if t==team}
            if len(variants)==1:
                variant_id=next(iter(variants))[0]
                rec=reconcile_player(p,current_observations[variant_id])
                if exact_count(p["GP"])==0:
                    if rec["providerGP"]==0:
                        candidates=variants;method="suffix-only name variant + exact school + 0-GP unique stem"
                elif not rec["grossDisagreement"]:
                    candidates=variants;method="suffix-only name variant + exact school + complete current-season count agreement"
        alias=aliases_by_fid.get(fid)
        if not alias and team is not None:
            alias=aliases_by_name_team.get((name_key(p["Player"]),str(team))) or aliases_by_name_school.get((name_key(p["Player"]),p["Team"]))
        if not candidates and alias:
            if p["Player"]!=alias["fantraxName"] or (alias.get("teamId") and str(team)!=str(alias["teamId"])):
                raise ValueError("Named alias scope mismatch")
            if alias.get("providerId"):
                candidates={(alias["providerId"],team):r for t,r in by_id.get(alias["providerId"],{}).items() if t==team and r["display_name"]==alias["providerName"]}
            else:
                candidates={(pid,t):r for (pid,t),r in by_name.get(name_key(alias["providerName"]),{}).items() if t==team}
            for check in alias.get("gameChecks",[]):
                pid_check=alias.get("providerId") or (next(iter(candidates))[0] if len(candidates)==1 else None)
                if not pid_check:raise ValueError("Named alias provider identity unresolved for game checks")
                actual=[r for r in current_observations[pid_check] if r.get("_localDate")==check["date"]]
                if len(actual)!=1 or any(actual[0]["stats"].get(k,actual[0].get(k))!=v for k,v in check.items() if k not in ["date","fantraxMinutes"]):
                    raise ValueError("Named alias game-count evidence does not match")
            method="reviewed name alias + current school + exact counting-line checks"
        if len(candidates)!=1:
            unmatched.append({"fantraxId":fid,"name":p["Player"],"school":p["Team"],"status":p["Status"],
                              "reason":"school/name absent or ambiguous in current provider roster","nameCandidates":[{"providerId":pid,"teamId":t} for pid,t in by_name.get(name_key(p["Player"]),{})]})
            continue
        (pid,team),r=next(iter(candidates.items()))
        if len(by_id[pid])!=1:
            unmatched.append({"fantraxId":fid,"name":p["Player"],"school":p["Team"],"status":p["Status"],"reason":"provider ID appears on multiple current schools"});continue
        claimed.setdefault(pid,[]).append(fid)
        reconciliation=reconcile_player(p,current_observations[pid])
        matched.append({"fantraxId":fid,"providerId":pid,"fantraxName":p["Player"],"providerName":r["display_name"],"school":p["Team"],"teamId":team,
                        "teamName":r["team_display_name"],"position":p["Position"],"status":p["Status"],"method":method,"reconciliation":reconciliation})
    collisions={pid:ids for pid,ids in claimed.items() if len(ids)>1}
    for row in matched:
        if row["providerId"] in collisions:
            unmatched.append({"fantraxId":row["fantraxId"],"name":row["fantraxName"],"school":row["school"],"status":row["status"],
                              "reason":"multiple Fantrax identities claim one provider athlete; all colliding rows quarantined",
                              "collidingFantraxIds":collisions[row["providerId"]]})
    matched=[row for row in matched if row["providerId"] not in collisions]
    return matched,unmatched,school_audit


def normalize_summary(payload, source):
    """Normalize ESPN by named fields, never by assumed stat-column positions."""
    header=payload["header"];competition=header["competitions"][0]
    status=competition["status"]
    if not status["type"]["completed"]:raise ValueError("Live game is not final")
    competitors=competition["competitors"]
    home=next(c for c in competitors if c["homeAway"]=="home");away=next(c for c in competitors if c["homeAway"]=="away")
    common={"game_id":header["id"],"season":header["season"]["year"],"season_type":header["season"]["type"],
            "game_date_time":competition["date"],"_sourceId":source["id"],"_observedAt":source["observedAt"]}
    game={**common,"time_valid":header.get("timeValid",True),"home_id":home["id"],"away_id":away["id"],
          "neutral_site":competition.get("neutralSite",False),"status_type_state":"post","status_type_name":status["type"]["name"],
          "status_type_completed":True,"status_period":len(home["linescores"]),"format_regulation_periods":payload["format"]["regulation"]["periods"]}
    players=[];teams=[]
    for group in payload["boxscore"]["players"]:
        team=group["team"];opponent=away if str(team["id"])==str(home["id"]) else home
        for section in group["statistics"]:
            keys=section["keys"]
            for player in section["athletes"]:
                athlete=player["athlete"];data=dict(zip(keys,player["stats"],strict=True)) if player.get("stats") else {}
                row={**common,"athlete_id":athlete["id"],"athlete_display_name":athlete["displayName"],"team_id":team["id"],
                     "team_display_name":team["displayName"],"team_location":team.get("location",team["displayName"]),
                     "opponent_team_id":opponent["id"],"athlete_position_abbreviation":athlete.get("position",{}).get("abbreviation","unknown"),
                     "did_not_play":player.get("didNotPlay",False)}
                if not row["did_not_play"]:
                    for pair,left,right in [("fieldGoalsMade-fieldGoalsAttempted","field_goals_made","field_goals_attempted"),
                                            ("threePointFieldGoalsMade-threePointFieldGoalsAttempted","three_point_field_goals_made","three_point_field_goals_attempted"),
                                            ("freeThrowsMade-freeThrowsAttempted","free_throws_made","free_throws_attempted")]:
                        bits=data[pair].split('-')
                        if len(bits)!=2:raise ValueError("Unsupported ESPN shooting pair")
                        row[left],row[right]=map(exact_count,bits)
                    minute=str(data["minutes"])
                    row["minutes"]=sum(float(v)/(60**i) for i,v in enumerate(minute.split(':')))
                    for target,raw_name in [("points","points"),("rebounds","rebounds"),("assists","assists"),("steals","steals"),("blocks","blocks"),("turnovers","turnovers")]:
                        row[target]=exact_count(data[raw_name])
                players.append(row)
    for group in payload["boxscore"]["teams"]:
        team=group["team"];opponent=away if str(team["id"])==str(home["id"]) else home
        data={s["name"]:s["displayValue"] for s in group["statistics"]}
        pairs=data["fieldGoalsMade-fieldGoalsAttempted"].split('-')
        free=data["freeThrowsMade-freeThrowsAttempted"].split('-')
        teams.append({**common,"team_id":team["id"],"opponent_team_id":opponent["id"],"field_goals_attempted":exact_count(pairs[1]),
                      "free_throws_attempted":exact_count(free[1]),"offensive_rebounds":exact_count(data["offensiveRebounds"]),
                      "total_turnovers":exact_count(data["totalTurnovers"]),"team_score":exact_count(next(c for c in competitors if c["id"]==team["id"])["score"]),
                      "team_display_name":team["displayName"]})
    return game,players,teams


def supplement_live(families, sources, cache, config, as_of, fetcher=fetch_bytes):
    now=datetime.fromtimestamp(timestamp(as_of),timezone.utc).astimezone(ZoneInfo("America/New_York"))
    existing={id_string(g["game_id"]):g for g in families["games"]}
    latest=max((timestamp(iso(r["game_date_time"])) for r in families["players"] if exact_count(r["season"])==max(config["seasonEndingYears"])),default=0)
    if latest and timestamp(as_of)-latest>config["maxPublicationAgeHours"]*3600+2*86400:
        raise ValueError("Current archive game coverage unexpectedly old")
    events={};scoreboard_sources=[]
    for back in range(config["liveLookbackDays"]):
        date=(now-timedelta(days=back)).strftime('%Y%m%d')
        url=f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard?dates={date}&groups=50&limit=1000"
        raw=fetcher(url);path=retain_bytes(cache,raw,".espn-scoreboard.json");data=json.loads(raw)
        if len(data.get("events",[]))>=1000:raise ValueError("Public scoreboard potentially truncated")
        observed_at=utc_now()
        source={"id":"espn-scoreboard-"+digest(raw),"provider":"espn","url":url,"observedAt":observed_at,"sha256":digest(raw),"license":"ESPN public game data; retained privately for research; no raw redistribution"}
        sources.append(source);scoreboard_sources.append({"path":path,"date":date,"events":len(data.get("events",[]))})
        for event in data.get("events",[]):
            competition=event["competitions"][0];old=existing.get(event["id"])
            final=event["status"]["type"]["completed"]
            if final:
                # Refresh final summaries in the live lookback even when the archive already has the game.
                events[event["id"]]=event
            else:
                home=next(c for c in competition["competitors"] if c["homeAway"]=="home");away=next(c for c in competition["competitors"] if c["homeAway"]=="away")
                replacement={"game_id":event["id"],"season":event["season"]["year"],"season_type":event["season"]["type"],
                             "game_date_time":competition["date"],"home_id":home["id"],"away_id":away["id"],"time_valid":competition.get("timeValid",False),
                             "neutral_site":competition.get("neutralSite",False),"status_type_state":event["status"]["type"]["state"],
                             "status_type_name":event["status"]["type"]["name"],"status_type_completed":False,
                             "_sourceId":source["id"],"_observedAt":observed_at}
                existing[event["id"]]=replacement
    if len(events)>config["liveMaximumGames"]:raise ValueError("Live summary acquisition exceeds configured bounded scope")
    def summary(event):
        url=f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/summary?event={event['id']}"
        raw=fetcher(url);path=retain_bytes(cache,raw,".espn-summary.json")
        source={"id":"espn-summary-"+digest(raw),"provider":"espn","url":url,"observedAt":utc_now(),"sha256":digest(raw),"license":"ESPN public game data; retained privately for research; no raw redistribution"}
        return normalize_summary(json.loads(raw),source),source,path
    refreshed=[]
    with ThreadPoolExecutor(max_workers=config["liveConcurrency"]) as executor:
        for (game,players,teams),source,path in executor.map(summary,sorted(events.values(),key=lambda e:e["id"])):
            sources.append(source);existing[id_string(game["game_id"])]=game
            gid=id_string(game["game_id"])
            families["players"]=[r for r in families["players"] if id_string(r["game_id"])!=gid]+players
            families["teams"]=[r for r in families["teams"] if id_string(r["game_id"])!=gid]+teams
            refreshed.append({"gameId":gid,"path":path,"sourceId":source["id"],"playerRows":len(players)})
    families["games"]=list(existing.values())
    return {"scoreboards":scoreboard_sources,"finalSummaries":refreshed}



def apply_fantrax_games(evidence, matches, schools, games, observations, families, sources, as_of, league_id, current):
    if not evidence:return []
    if evidence["leagueId"]!=league_id or evidence["season"]!=f"{current-1}-{str(current)[2:]}":raise ValueError("Fantrax game evidence scope mismatch")
    by_fantrax={m["fantraxId"]:m for m in matches}
    scores={}
    for row in families["teams"]:
        if row.get("team_score") is not None:scores[("espn:"+id_string(row["game_id"]),id_string(row["team_id"]))]=exact_count(row["team_score"])
    audited=[]
    for profile in evidence["profiles"]:
        match=by_fantrax.get(profile["fantraxId"])
        if not match:continue
        if profile["name"]!=match["fantraxName"] or profile["team"]!=match["teamName"] or timestamp(profile["observedAt"])>timestamp(as_of):
            raise ValueError("Fantrax profile identity, school or time mismatch")
        if not profile["profileUrl"].startswith(f"https://www.fantrax.com/player/{match['fantraxId']}/{league_id}/"):
            raise ValueError("Fantrax profile URL identity mismatch")
        payload=json.dumps({"columns":evidence["columns"],"profile":profile},sort_keys=True,separators=(',',':')).encode()
        source={"id":"fantrax-games-"+digest(payload),"provider":"fantrax","url":profile["profileUrl"],"observedAt":profile["observedAt"],"sha256":digest(payload),
                "license":"Private authenticated browser field transcription; exact game cells, no reconstructed season totals"}
        sources.append(source)
        for row in profile["games"]:
            fields=dict(zip(evidence["columns"],row["values"],strict=True))
            month=datetime.strptime(fields["Date"].split()[0],'%b').month
            year=current-1 if month>=8 else current
            date=datetime.strptime(f"{fields['Date']} {year}",'%b %d %Y').date().isoformat()
            candidates=[g for g in games.values() if g["season"]==current and g["status"]=="final" and match["teamId"] in [g["homeTeamId"],g["awayTeamId"]]
                        and datetime.fromtimestamp(timestamp(g["startAt"]),ZoneInfo("America/New_York")).date().isoformat()==date]
            if len(candidates)!=1:raise ValueError("Fantrax game date/school join is ambiguous or missing")
            game=candidates[0];team=match["teamId"];opponent=game["awayTeamId"] if game["homeTeamId"]==team else game["homeTeamId"]
            score=re.fullmatch(r"[WL] (\d+)-(\d+)",fields["Score"])
            if not score or scores.get((game["id"],team))!=int(score[1]) or scores.get((game["id"],opponent))!=int(score[2]):
                raise ValueError("Fantrax game score does not corroborate provider game")
            expected=schools.get(fields["Opp"].lstrip('@'),{}).get("teamId")
            if expected and expected!=opponent:raise ValueError("Fantrax game opponent mismatch")
            stats={k:exact_count(fields[k]) for k in STAT_KEYS}
            minutes=sum(float(v)/(60**i) for i,v in enumerate(fields["MIN"].split(':')))
            if not 0<minutes<=game["durationMinutes"] or stats["PTS"]!=2*stats["FGM"]+stats["3PTM"]+stats["FTM"]:
                raise ValueError("Invalid Fantrax game stat identity/exposure")
            canonical={"gameId":game["id"],"playerId":match["providerId"],"teamId":team,"opponentId":opponent,"sourceId":source["id"],
                       "observedAt":source["observedAt"],"participated":True,"minutes":minutes,"stats":stats,"threeAttempted":exact_count(fields["3PTA"]),"_localDate":date}
            old=observations.get((game["id"],match["providerId"]))
            differences=[]
            if old:
                for k in [*STAT_KEYS,"minutes","threeAttempted"]:
                    before=old["stats"][k] if k in STAT_KEYS else old[k]
                    after=stats[k] if k in STAT_KEYS else canonical[k]
                    if before!=after:differences.append({"field":k,"provider":before,"fantrax":after})
            observations[(game["id"],match["providerId"])]=canonical
            audited.append({"fantraxId":match["fantraxId"],"fantraxGameId":row["fantraxGameId"],"providerGameId":game["id"],"date":date,
                            "verified":True,"method":"verified player/school + exact local date + both team scores; opponent checked where named",
                            "differences":differences,"effectiveSourceId":source["id"],"providerSourceId":old["sourceId"] if old else None,
                            "sourceObservedAt":source["observedAt"],"precedence":"exact league-counted Fantrax row; original provider bytes and prior bundle retained"})
    return audited


def build_bundle(families, sources, metadata, config, as_of, periods, weekly_capture=None, game_evidence=None):
    raw=Path(metadata["csvPath"]).read_bytes()
    if digest(raw)!=metadata["rawSha256"]:raise ValueError("Fantrax export hash mismatch")
    if metadata["scope"]!="all-players" or metadata["statView"]!="standard-per-game":raise ValueError("Full current Standard Fantrax export required")
    if timestamp(metadata["observedAt"])>timestamp(as_of) or timestamp(as_of)-timestamp(metadata["observedAt"])>config["maxFantraxAgeHours"]*3600:
        raise ValueError("Fantrax identity/ownership export is stale or future")
    pool=list(csv.DictReader(raw.decode('utf-8-sig').splitlines()))
    required={"ID","Player","Team","Position","Status","GP","MIN",*STAT_KEYS}
    if not pool or not required.issubset(pool[0]):raise ValueError("Incomplete Fantrax export columns")
    if len({r["ID"] for r in pool})!=len(pool):raise ValueError("Duplicate Fantrax export identity")
    quarantined=[];games={};team_names={}
    for row in families["games"]:
        try:
            game=normalize_game(row)
            if game["status"]=="final" and timestamp(game["startAt"])>=timestamp(as_of):raise ValueError("Future final game")
            games[game["id"]]=game
            for side in ["home","away"]:
                if row.get(side+"_display_name"):team_names[id_string(row[side+"_id"])]=row[side+"_display_name"]
        except (KeyError,TypeError,ValueError) as error:
            quarantined.append({"kind":"game","id":str(row.get("game_id")),"reason":str(error)})
    observations={};raw_players={};current=max(config["seasonEndingYears"])
    for row in families["players"]:
        gid="espn:"+id_string(row["game_id"]);game=games.get(gid)
        if not game or game["status"]!="final":continue
        try:
            observation=normalize_observation(row,game);key=(gid,observation["playerId"])
            if key in observations and observations[key]!=observation:raise ValueError("Conflicting duplicate player-game")
            observation["_localDate"]=datetime.fromtimestamp(timestamp(game["startAt"]),ZoneInfo("America/New_York")).date().isoformat()
            observations[key]=observation
            pid=id_string(row["athlete_id"])
            if pid not in raw_players or game["startAt"]>raw_players[pid]["at"]:
                raw_players[pid]={"name":row["athlete_display_name"],"teamId":observation["teamId"],"teamDisplayName":row.get("team_display_name") or team_names.get(observation["teamId"],""),"position":POSITION.get(row.get("athlete_position_abbreviation"),"unknown"),"at":game["startAt"],"season":game["season"]}
        except (KeyError,TypeError,ValueError) as error:
            quarantined.append({"kind":"player-game","gameId":gid,"playerId":str(row.get("athlete_id")),"reason":str(error)})
    current_roster=[r for r in families["rosters"] if exact_count(r["season"])==current]
    roster_ids={id_string(r["athlete_id"]) for r in current_roster}
    for pid,rp in raw_players.items():
        if rp["season"]==current and pid not in roster_ids:
            current_roster.append({"athlete_id":pid,"team_id":rp["teamId"],"display_name":rp["name"],
                                   "team_display_name":rp["teamDisplayName"],"position_abbreviation":rp["position"],"season":current})
    current_observations=[r for r in observations.values() if games[r["gameId"]]["season"]==current]
    matches,unmatched,schools=build_crosswalk(pool,current_roster,current_observations,config,metadata)
    corrections=apply_fantrax_games(game_evidence,matches,schools,games,observations,families,sources,as_of,metadata["leagueId"],current)
    current_by_id=collections.defaultdict(list)
    for row in observations.values():
        if games[row["gameId"]]["season"]==current:current_by_id[row["playerId"]].append(row)
    by_fid={p["ID"].strip('*'):p for p in pool}
    for match in matches:match["reconciliation"]=reconcile_player(by_fid[match["fantraxId"]],current_by_id[match["providerId"]])
    model_players={}
    current_ids={id_string(r["athlete_id"]) for r in current_roster}
    for row in families["rosters"]:
        pid=id_string(row["athlete_id"])
        if pid not in model_players or exact_count(row["season"])==current:
            model_players[pid]={"id":"espn:"+pid,"fantraxId":None,"name":row["display_name"],"teamId":"espn:"+id_string(row["team_id"]),
                                "position":POSITION.get(row.get("position_abbreviation"),"unknown"),"ownership":"context","fantasyTeamId":None,
                                "availability":"unknown","statusObservedAt":None,"eligible":False}
    for pid,row in raw_players.items():
        if pid not in model_players:model_players[pid]={"id":"espn:"+pid,"fantraxId":None,"name":row["name"],"teamId":"espn:"+row["teamId"],
                                                       "position":row["position"],"ownership":"context","fantasyTeamId":None,"availability":"unknown","statusObservedAt":None,"eligible":False}
    for pid,player in model_players.items():
        if pid not in current_ids:
            recent=raw_players.get(pid)
            player["teamId"]="espn:"+recent["teamId"] if recent and recent["season"]==current else "inactive:espn:"+pid
    mismatch_count=0
    for match in matches:
        status=match["status"]
        if status=="FA":ownership="free-agent";fantasy_team=None
        elif re.match(r"^W(?:\s|<|$)",status):ownership="waiver";fantasy_team=None
        elif status in metadata["teamStatuses"]:ownership="rostered";fantasy_team=metadata["teamStatuses"][status]
        else:raise ValueError(f"Unrecognized current Fantrax ownership status: {status}")
        # Identity is retained, while only gross stat/GP disagreement excludes a player from recommendations.
        eligible=not match["reconciliation"]["grossDisagreement"]
        if match["reconciliation"]["hasStatDiff"]:
            match.setdefault("flags",[]).append("stat-reconciliation-diff")
        if not eligible:mismatch_count+=1
        groups=parse_eligible_groups(match["position"])
        updates={"fantraxId":match["fantraxId"],"name":match["fantraxName"],"teamId":"espn:"+match["teamId"],
                 "ownership":ownership,"fantasyTeamId":fantasy_team,"eligible":eligible}
        if groups:
            updates["eligibleGroups"]=groups
        model_players[match["providerId"]].update(**updates)
    for game in games.values():
        for period in periods:
            if timestamp(period["startAt"])<=timestamp(game["startAt"])<timestamp(period["endAt"]):game["periodId"]=period["id"];break
    game_bridge=list(corrections)
    if weekly_capture:
        match_ids={m["fantraxId"]:m for m in matches}
        for player in weekly_capture["players"]:
            match=match_ids.get(player["id"])
            if not match:continue
            for source_game in player.get("games") or []:
                candidates=[g for g in games.values() if g["season"]==current and match["teamId"] in [g["homeTeamId"],g["awayTeamId"]]
                            and datetime.fromtimestamp(timestamp(g["startAt"]),ZoneInfo("America/New_York")).date().isoformat()==source_game["date"]]
                if len(candidates)!=1:continue
                label=source_game["label"];opponent_label=label.split()[0].lstrip('@')
                expected_opponent=schools.get(opponent_label,{}).get("teamId")
                candidate=candidates[0];opponent=candidate["awayTeamId"] if candidate["homeTeamId"]==match["teamId"] else candidate["homeTeamId"]
                verified=expected_opponent==opponent
                game_bridge.append({"fantraxGameId":source_game["id"],"providerGameId":candidate["id"],"fantraxId":player["id"],
                                    "date":source_game["date"],"verified":verified,"method":"school + displayed local date + opponent" if verified else "school/date only; opponent unresolved",
                                    "sourceObservedAt":weekly_capture["observedAt"]})
    team_rows={}
    for row in families["teams"]:
        gid="espn:"+id_string(row["game_id"]);game=games.get(gid)
        if not game or game["status"]!="final":continue
        try:
            possession=exact_count(row["field_goals_attempted"])-exact_count(row["offensive_rebounds"])+exact_count(row["total_turnovers"])+.475*exact_count(row["free_throws_attempted"])
            if possession<=0:raise ValueError("Invalid box-score possession estimate")
            team=id_string(row["team_id"]);opponent=id_string(row["opponent_team_id"])
            if {team,opponent}!={game["homeTeamId"],game["awayTeamId"]}:raise ValueError("Team box join mismatch")
            team_rows[(gid,team)]={"gameId":gid,"teamId":"espn:"+team,"opponentId":"espn:"+opponent,"sourceId":row["_sourceId"],"observedAt":row["_observedAt"],
                                   "possessions":possession,"possessionsBasis":"box-score-estimate","durationMinutes":game["durationMinutes"]}
        except (KeyError,TypeError,ValueError) as error:quarantined.append({"kind":"team-game","gameId":gid,"reason":str(error)})
    for game in games.values():game["homeTeamId"]="espn:"+game["homeTeamId"];game["awayTeamId"]="espn:"+game["awayTeamId"]
    for row in observations.values():
        row.pop("_localDate",None)
        for key in ["playerId","teamId","opponentId"]:row[key]="espn:"+row[key]
    source_fantrax={"id":"fantrax-export-"+metadata["rawSha256"],"provider":"fantrax","url":metadata["sourceUrl"],"observedAt":metadata["observedAt"],"sha256":metadata["rawSha256"],"license":"Private official league CSV; retained locally"}
    notes=[f"Verified identity matches {len(matches)}/{len(pool)}; {len(unmatched)} unresolved identities are quarantined, never guessed.",
           f"{mismatch_count} matched players excluded from recommendations because Fantrax game coverage/count screens disagree.",
           "Exact integer box counts; source-reported minutes can differ from Fantrax and remain explicitly audited.",
           "Possessions are an explicitly labeled box-score estimate: FGA - ORB + TO + 0.475 FTA; not exact possession counts.",
           "Period assignment uses saved Fantrax explicit boundaries; legal counted starts/rounding remain unverified."]
    bundle={"schemaVersion":1,"leagueId":metadata["leagueId"],"season":metadata["season"],"competition":"NCAAB-men","observedAt":as_of,
            "poolComplete":len(unmatched)==0 and mismatch_count==0,"coverageNotes":notes,"sources":[*sources,source_fantrax],"players":list(model_players.values()),
            "games":list(games.values()),"observations":list(observations.values()),"teamObservations":list(team_rows.values()),"periods":periods}
    audit={"schemaVersion":1,"leagueId":metadata["leagueId"],"season":metadata["season"],"generatedAt":as_of,"fantraxObservedAt":metadata["observedAt"],
           "fantraxRawSha256":metadata["rawSha256"],"poolRows":len(pool),"matched":matches,"unmatched":unmatched,"schools":schools,
           "gameMappings":game_bridge,"leagueCorrections":corrections,"quarantinedObservations":quarantined,"teamNames":{"espn:"+k:v for k,v in team_names.items()},
           "limitations":notes,"identityMethod":"Exact normalized name and independently corroborated school; explicit aliases must pass all saved count-line checks."}
    return bundle,audit


def acquire_public(request,out):
    config=request["publicConfig"];metadata=request["fantraxMetadata"];as_of=request["cutoff"]
    families,sources,receipts=acquire_archives(request["cacheDirectory"],config,as_of)
    live=supplement_live(families,sources,request["cacheDirectory"],config,as_of) if request.get("supplementLive",True) else {"disabled":True}
    as_of=utc_now()
    bundle,audit=build_bundle(families,sources,metadata,config,as_of,request["periods"],request.get("weeklyCapture"),request.get("gameEvidence"))
    audit["archiveReceipts"]=receipts;audit["liveAcquisition"]=live
    out=Path(out)
    (out/"bundle.json").write_text(json.dumps(bundle,allow_nan=False,separators=(',',':'))+"\n")
    (out/"mapping-audit.json").write_text(json.dumps(audit,allow_nan=False,indent=2)+"\n")
    summary={"poolRows":audit["poolRows"],"matched":len(audit["matched"]),"unmatched":len(audit["unmatched"]),"players":len(bundle["players"]),
             "games":len(bundle["games"]),"exactPlayerGameRows":len(bundle["observations"]),"teamGameRows":len(bundle["teamObservations"]),
             "freshFinalSummaries":len(live.get("finalSummaries",[])),"sourcePublicationTimes":[r["publishedAt"] for r in receipts],"approvalState":"experimental"}
    (out/"acquisition-summary.json").write_text(json.dumps(summary,indent=2)+"\n")
    print(json.dumps(summary),flush=True)
