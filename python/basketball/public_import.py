"""Import pinned public Parquet/CSV archives using an explicit field map.

No guessed identity joins, implied zeros, or reconstruction from rounded rates.
Public columns vary by release; the mapping is saved with the input artifact.
"""
import csv
import hashlib
import math
from pathlib import Path


def rows(path):
    path=Path(path)
    if path.suffix==".parquet":
        import pyarrow.parquet as pq
        return pq.read_table(path).to_pylist()
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def field(row, spec):
    if isinstance(spec,str):
        value=row[spec]
    elif "constant" in spec:
        value=spec["constant"]
    else:
        value=row[spec["column"]]
        if "split" in spec: value=str(value).split(spec["split"])[spec["index"]]
    if value is None or value=="":
        if isinstance(spec,dict) and spec.get("nullable"): return None
        raise ValueError(f"Missing required public field: {spec}")
    return value


def exact_integer(value):
    number=float(value)
    if not math.isfinite(number) or number<0 or not number.is_integer():
        raise ValueError("Public count must be an exact nonnegative integer")
    return int(number)


def import_public(request):
    crosswalk=request["crosswalk"]
    mapping=request["mapping"]
    sources=[]
    values={}
    for kind in ["games","players","teams"]:
        path=Path(request["files"][kind])
        raw=path.read_bytes()
        source={"id":f"public-{kind}-{hashlib.sha256(raw).hexdigest()}","provider":"sportsdataverse",
                "url":mapping[kind]["url"],"observedAt":request["observedAt"],"sha256":hashlib.sha256(raw).hexdigest(),
                "license":mapping[kind]["license"]}
        sources.append(source)
        values[kind]=[{**{key:field(row,spec) for key,spec in mapping[kind]["fields"].items()},
                       "sourceId":source["id"],"observedAt":source["observedAt"]} for row in rows(path)]
    games=[]
    for row in values["games"]:
        row.update(id=str(row["id"]),season=int(row["season"]),homeTeamId=str(row["homeTeamId"]),awayTeamId=str(row["awayTeamId"]),
                   neutral=str(row["neutral"]).lower() in ["true","1"],durationMinutes=float(row["durationMinutes"]) if row["durationMinutes"] is not None else None,
                   periodId=crosswalk["gamePeriods"].get(str(row["id"])))
        games.append(row)
    players={p["id"]:p for p in crosswalk["players"]}
    observations=[]
    stat_keys=["PTS","REB","AST","ST","BLK","3PTM","FGM","FGA","FTM","FTA"]
    for row in values["players"]:
        pid=str(row["playerId"])
        if pid not in players:
            players[pid]={"id":pid,"fantraxId":None,"name":str(row["name"]),"teamId":str(row["teamId"]),"position":"unknown",
                          "ownership":"context","fantasyTeamId":None,"availability":"unknown","statusObservedAt":None,"eligible":False}
        stats={k:exact_integer(row[k]) for k in stat_keys}
        observations.append({"gameId":str(row["gameId"]),"playerId":pid,"teamId":str(row["teamId"]),"opponentId":str(row["opponentId"]),
                             "sourceId":row["sourceId"],"observedAt":row["observedAt"],"minutes":float(row["minutes"]),
                             "participated":float(row["minutes"])>0,"stats":stats,"threeAttempted":exact_integer(row["threeAttempted"])})
    teams=[]
    for row in values["teams"]:
        teams.append({**row,"gameId":str(row["gameId"]),"teamId":str(row["teamId"]),"opponentId":str(row["opponentId"]),
                      "possessions":float(row["possessions"]),"durationMinutes":float(row["durationMinutes"])})
    return {"schemaVersion":1,"leagueId":crosswalk["leagueId"],"season":crosswalk["season"],"competition":crosswalk["competition"],
            "observedAt":request["observedAt"],"poolComplete":crosswalk["poolComplete"],"coverageNotes":crosswalk["coverageNotes"]+[
                "Pinned public archive import; acquisition timestamp does not establish original historical availability."],
            "sources":sources,"players":list(players.values()),"games":games,"observations":observations,"teamObservations":teams,"periods":crosswalk["periods"]}
