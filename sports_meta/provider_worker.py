"""Linux-limited provider worker. Invoked only by providers.acquire."""
import json
import os
from pathlib import Path
import resource
import sys


def main():
    resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (90, 90))
    resource.setrlimit(resource.RLIMIT_FSIZE, (128 * 1024**2, 128 * 1024**2))
    from datetime import datetime, timezone
    from importlib.metadata import version
    from uuid import uuid4
    from zoneinfo import ZoneInfo
    import polars as pl
    import pyarrow as pa
    import pyarrow.ipc as ipc
    from .providers import PROVIDERS, validate_request
    sport, request, output = sys.argv[1], json.loads(sys.argv[2]), Path(sys.argv[3])
    validate_request(sport, request)
    if sport == "nfl":
        import nflreadpy as nfl
        frame = nfl.load_player_stats(seasons=[request["season"]], summary_level="week")
        schedule = nfl.load_schedules(seasons=[request["season"]])
        if frame.height > 100_000 or schedule.height > 10_000:
            raise ValueError("NFL upstream season exceeds row limit")
        games = {}
        for row in schedule.iter_rows(named=True):
            if not row.get("gameday") or not row.get("gametime"):
                continue
            kickoff = datetime.fromisoformat(f'{row["gameday"]}T{row["gametime"]}').replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
            key = (row["season"], row["week"], frozenset((row["home_team"], row["away_team"])))
            games[key] = (row["game_id"], kickoff)
        def records():
            for row in frame.iter_rows(named=True):
                game = games.get((row["season"], row["week"], frozenset((row["team"], row["opponent_team"]))))
                if game is None:
                    raise ValueError("NFL stat missing schedule/kickoff; cannot fabricate event time")
                for stat in ("passing_yards", "rushing_yards", "receiving_yards"):
                    yield dict(event_id=game[0], event_time=game[1], event_time_precision="instant", player_id=row["player_id"], stat_name=stat, value=row.get(stat), unit="yards")
    elif sport == "nba":
        from nba_api.stats.endpoints.playergamelog import PlayerGameLog
        start, end = datetime.fromisoformat(request["start"]), datetime.fromisoformat(request["end"])
        season = f"{start.year if start.month >= 7 else start.year-1}-{str((start.year if start.month >= 7 else start.year-1)+1)[-2:]}"
        response = PlayerGameLog(player_id=request["player_id"], season=season,
                    date_from_nullable=start.strftime("%m/%d/%Y"), date_to_nullable=end.strftime("%m/%d/%Y"), timeout=25)
        data = response.player_game_log.get_dict()
        rows = [dict(zip(data["headers"], values)) for values in data["data"]]
        if len(rows) > 20:
            raise ValueError("NBA narrow request exceeded row bound")
        def records():
            for row in rows:
                day = datetime.strptime(row["GAME_DATE"], "%b %d, %Y").replace(tzinfo=timezone.utc)
                if not start.date() <= day.date() <= end.date():
                    raise ValueError("NBA provider ignored date filter")
                for column, stat in (("PTS", "points"), ("REB", "rebounds"), ("AST", "assists")):
                    yield dict(event_id=row["Game_ID"], player_id=str(row["Player_ID"]), event_time=day, event_time_precision="date", stat_name=stat, value=row.get(column), unit="count")
    else:
        from pybaseball import statcast_batter
        # Sole allowed pandas boundary: provider response converts immediately.
        pandas_frame = statcast_batter(start_dt=request["start"], end_dt=request["end"], player_id=request["player_id"])
        if len(pandas_frame) > 5000:
            raise ValueError("MLB narrow request exceeded pitch bound")
        frame = pl.from_pandas(pandas_frame)
        del pandas_frame
        if frame.height:
            day_column = pl.col("game_date")
            frame = frame.with_columns((day_column.str.to_date() if frame.schema["game_date"] == pl.String
                                        else day_column.cast(pl.Date)).alias("game_date"))
        if frame.height and frame.select(pl.col("game_date").cast(pl.Date).min()).item().isoformat() != request["start"]:
            raise ValueError("MLB provider ignored date filter")
        groups = frame.group_by("game_pk", "batter", "game_date").len() if frame.height else []
        def records():
            if not frame.height:
                return
            for row in groups.iter_rows(named=True):
                day = datetime.combine(row["game_date"].date() if isinstance(row["game_date"], datetime) else row["game_date"], datetime.min.time(), timezone.utc)
                if day.date().isoformat() != request["start"]:
                    raise ValueError("MLB provider ignored date filter")
                yield dict(event_id=str(row["game_pk"]), player_id=str(row["batter"]), event_time=day, event_time_precision="date", stat_name="pitches_seen", value=float(row["len"]), unit="count")
    schema = pa.schema([(name, kind) for name, kind in [("event_id", pa.string()), ("player_id", pa.string()), ("event_time", pa.timestamp("us", tz="UTC")), ("event_time_precision", pa.string()), ("stat_name", pa.string()), ("value", pa.float64()), ("unit", pa.string())]])
    from itertools import islice
    iterator, total = iter(records()), 0
    with pa.OSFile(str(output), "wb") as sink, ipc.new_file(sink, schema) as writer:
        while batch := list(islice(iterator, 1000)):
            total += len(batch)
            if total > 300_000:
                raise ValueError("provider canonical row bound exceeded")
            writer.write_table(pa.Table.from_pylist(batch, schema=schema))
    output.with_suffix(".json").write_text(json.dumps({"source_version": version(PROVIDERS[sport]),
        "observed_at": datetime.now(timezone.utc).isoformat(), "ingestion_run_id": uuid4().hex,
        "request": request, "rows": total}))


if __name__ == "__main__":
    main()
