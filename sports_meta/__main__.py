"""CPU sports meta pipeline: ingestion, news, and synthetic integration CLI."""
import argparse
import json
from pathlib import Path
from .arrow_demo import arrow_buffer_demo
from .lakehouse import Lakehouse


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="data/sports-meta")
    parser.add_argument("--spill-directory")
    parser.add_argument("--batch-size", type=int, default=1000)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("fixture")
    commands.add_parser("arrow-demo")
    demo = commands.add_parser("demo")
    demo.add_argument("--output", default="data/sports-meta-demo")
    news = commands.add_parser("news")
    news.add_argument("--document", required=True, help="NewsDocument fields in a JSON file")
    news.add_argument("--players", nargs="+", required=True)
    news.add_argument("--gguf", required=True)
    news.add_argument("--output", required=True)
    compact = commands.add_parser("compact")
    compact.add_argument("--table", required=True)
    provider = commands.add_parser("import-provider")
    provider.add_argument("--sport", choices=("nfl", "nba", "mlb"), required=True)
    provider.add_argument("--request", required=True, help="JSON request; NFL season, NBA/MLB player_id/start/end")
    provider.add_argument("--allow-network", action="store_true")
    capture = commands.add_parser("capture-schedule")
    capture.add_argument("--output", required=True)
    capture.add_argument("--allow-network", action="store_true")
    evaluate = commands.add_parser("evaluate-nfl")
    evaluate.add_argument("--snapshot", required=True)
    evaluate.add_argument("--output", required=True)
    bankroll = commands.add_parser("evaluate-bankroll")
    bankroll.add_argument("--predictions", required=True)
    bankroll.add_argument("--output", required=True)
    bankroll.add_argument("--model-report")
    forecast = commands.add_parser("forecast-nfl")
    forecast.add_argument("--snapshot", required=True)
    forecast.add_argument("--artifacts", required=True)
    forecast.add_argument("--output", required=True)
    forecast.add_argument("--as-of")
    for name in ("paper-ingest", "paper-propose", "paper-propose-all", "paper-proposals", "paper-status", "paper-settle", "paper-settle-schedule"):
        paper = commands.add_parser(name)
        paper.add_argument("--ledger", required=True)
        paper.add_argument("--initial-equity", default="1000.00")
        if name == "paper-ingest":
            paper.add_argument("--snapshot", required=True)
        elif name == "paper-propose":
            paper.add_argument("--event", required=True)
            paper.add_argument("--quote-max-age-seconds", type=int, default=300)
            paper.add_argument("--min-edge", default="0.02")
            paper.add_argument("--market-shrinkage", default="0.5")
        elif name == "paper-propose-all":
            paper.add_argument("--quote-max-age-seconds", type=int, default=300)
            paper.add_argument("--min-edge", default="0.02")
            paper.add_argument("--market-shrinkage", default="0.5")
        elif name == "paper-proposals":
            paper.add_argument("--open", action="store_true")
        elif name == "paper-settle":
            paper.add_argument("--proposal", required=True)
            paper.add_argument("--home-score", type=int, required=True)
            paper.add_argument("--away-score", type=int, required=True)
            paper.add_argument("--source", required=True)
            paper.add_argument("--source-published-at")
        elif name == "paper-settle-schedule":
            paper.add_argument("--snapshot", required=True)
    inspect = commands.add_parser("inspect")
    inspect.add_argument("--table", default="events")
    inspect.add_argument("--at", default="2024-09-10T00:00:00Z")
    inspect.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    if args.command == "capture-schedule":
        from .prototype import capture_schedule
        print(json.dumps(capture_schedule(args.output, allow_network=args.allow_network)))
        return
    if args.command == "evaluate-nfl":
        from .nfl_evaluation import run_evaluation
        report=run_evaluation(args.snapshot,args.output)
        print(json.dumps({"report": str(Path(args.output)/"report.json"), "primary_model": report["manifest"]["primary_model"], "promotion": report["manifest"]["promotion"]}))
        return
    if args.command == "evaluate-bankroll":
        from .validation import evaluate_bankroll
        evaluate_bankroll(args.predictions,args.output,model_report_path=args.model_report)
        print(json.dumps({"report": str(Path(args.output)/"validation.json")}))
        return
    if args.command == "forecast-nfl":
        from .prototype import forecast_to_file
        print(json.dumps(forecast_to_file(args.snapshot,args.artifacts,args.output,as_of=args.as_of)))
        return
    if args.command.startswith("paper-"):
        from .paper import PaperLedger
        ledger=PaperLedger(args.ledger,initial_equity=args.initial_equity)
        if args.command=="paper-ingest":
            from .prototype import ingest_paper_file
            result=ingest_paper_file(ledger,args.snapshot)
        elif args.command=="paper-propose":
            result=ledger.proposal(event_id=args.event,quote_max_age_seconds=args.quote_max_age_seconds,min_edge=args.min_edge,market_shrinkage=args.market_shrinkage)
        elif args.command=="paper-propose-all":
            result=ledger.propose_all(quote_max_age_seconds=args.quote_max_age_seconds,min_edge=args.min_edge,market_shrinkage=args.market_shrinkage)
        elif args.command=="paper-proposals":
            result=ledger.proposals(open_only=args.open)
        elif args.command=="paper-settle":
            result=ledger.settle(proposal_id=args.proposal,home_score=args.home_score,away_score=args.away_score,source=args.source,source_published_at=args.source_published_at)
        elif args.command=="paper-settle-schedule":
            from .prototype import settle_from_schedule
            result=settle_from_schedule(ledger,args.snapshot)
        else:
            result=ledger.status()
        print(json.dumps(result,default=str))
        return
    if args.command == "demo":
        from .demo import run_demo
        report = run_demo(args.output)
        print(json.dumps({"report": str(Path(args.output) / "report.json"),
                          "oof_rows": report["oof_rows"], "cqr": report["cqr"],
                          "meta_brier": report["meta_brier"], "data_kind": report["data_kind"]}))
        return
    if args.command == "news":
        from .news import NewsDocument
        from .semif import score_availability
        document = Path(args.document)
        if document.stat().st_size > 100_000:
            parser.error("news document exceeds size limit")
        report = score_availability(NewsDocument(**json.loads(document.read_text())),
                                    args.players, gguf=args.gguf)
        with Path(args.output).open("x") as handle:
            json.dump(report, handle, indent=2)
        print(json.dumps({"output": args.output, "assessments": len(report["assessments"])}))
        return
    if args.command == "arrow-demo":
        print(json.dumps(arrow_buffer_demo()))
        return
    with Lakehouse(args.root, spill_directory=args.spill_directory, batch_size=args.batch_size) as lake:
        if args.command == "compact":
            print(json.dumps(lake.compact(args.table)))
        elif args.command == "import-provider":
            from .providers import import_provider
            print(json.dumps({"appended": import_provider(lake, args.sport, json.loads(args.request), allow_network=args.allow_network)}))
        elif args.command == "fixture":
            counts = {}
            with (Path(__file__).parent / "fixtures" / "nfl.jsonl").open() as handle:
                for line in handle:
                    item = json.loads(line)
                    table = item.pop("table")
                    counts[table] = counts.get(table, 0) + lake.ingest(table, [item])
            print(json.dumps({"appended": counts}))
        else:
            print(json.dumps(lake.as_of(args.table, args.at, limit=args.limit).to_pylist(), default=str))


if __name__ == "__main__":
    main()
