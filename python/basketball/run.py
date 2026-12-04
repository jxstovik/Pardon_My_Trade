"""JSON file boundary used by the TypeScript CLI; no credentials or platform writes."""
import argparse
import json
import os
import sys
from pathlib import Path

from model import fit, load_fit, predict, save_fit


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("command",choices=["refresh","predict","evaluate","weekly","optimize","import-public","acquire-public"])
    parser.add_argument("request")
    parser.add_argument("out")
    args=parser.parse_args()
    request=json.loads(Path(args.request).read_text())
    out=Path(args.out)
    out.mkdir(parents=True,exist_ok=True)
    if args.command == "optimize":
        from optimize import optimize_matchup
        result=optimize_matchup(request)
        (out/"optimize.json").write_text(json.dumps(result,allow_nan=False,indent=2)+"\n")
        return
    if args.command == "acquire-public":
        from live_stats import acquire_public
        acquire_public(request,out)
        return
    if args.command == "import-public":
        from public_import import import_public
        (out/"bundle.json").write_text(json.dumps(import_public(request),allow_nan=False,indent=2)+"\n")
        return
    if args.command == "weekly":
        import numpy as np
        from model import add_percentages, summaries
        source=Path(request["directory"])
        index=json.loads((source/"draw-index.json").read_text())
        with np.load(source/"draws.npz",allow_pickle=False) as saved:
            values=saved["values"]
        keys={tuple(key):i for i,key in enumerate(index["keys"])}
        selected=[keys[(r["playerId"],r["gameId"])] for r in request["selected"]]
        if len(set(selected))!=len(selected): raise ValueError("Duplicate weekly player-game")
        combined=values[selected].sum(axis=0) if selected else np.zeros((values.shape[1],len(index["statistics"])))
        totals=summaries(add_percentages({k:combined[:,i] for i,k in enumerate(index["statistics"])}))
        incomplete=any(b.startswith(("missing schedule:","missing game forecast:")) for b in request["blockers"])
        report={**request,"conditionalTotals":None if incomplete else totals,"officialCountedTotals":None,
                "status":"experimental-conditional-selected-lineup","liveActionsExecuted":0,
                "limitations":["No lineup optimization or category-win probability is claimed.",
                                "Official counted totals withheld until active slots, counting and lock rules are verified."]}
        (out/"weekly-report.json").write_text(json.dumps(report,allow_nan=False,indent=2)+"\n")
        lines=["# Experimental weekly basketball forecast","",f"Forecast run: {request['predictionRunId']}.",
               "Conditional selected-lineup totals; official counted appearances remain unverified.","",
               "| Statistic | Mean | 80% interval |","| --- | ---: | --- |"]
        if not incomplete:
            for key,value in totals.items():
                mean="undefined" if value["mean"] is None else f"{value['mean']:.2f}"
                lines.append(f"| {key} | {mean} | {value['intervals']['80']} |")
        lines.extend(["","## Blockers","",*['- '+b for b in request['blockers']]])
        (out/"weekly-report.md").write_text("\n".join(lines)+"\n")
        return
    bundle=request["bundle"]
    if args.command == "refresh":
        meta,arrays=fit(bundle,request["cutoff"],request["recipe"])
        meta["inputHash"]=request["inputHash"]
        meta["engineHash"]=request["engineHash"]
        save_fit(out,meta,arrays)
    elif args.command == "predict":
        meta,arrays=load_fit(request["modelDirectory"])
        if meta["inputHash"]!=request["inputHash"] or meta["engineHash"]!=request["engineHash"]:
            raise ValueError("Prediction model/input/code version mismatch; refresh required")
    else:
        from evaluate import evaluate
        report=evaluate(bundle,request["recipe"],request["evaluationPolicy"])
        (out/"evaluation.json").write_text(json.dumps(report,allow_nan=False,indent=2)+"\n")
        return
    forecast,raw=predict(bundle,meta,arrays,request["cutoff"],request["recipe"]["seed"])
    forecast.update(inputHash=request["inputHash"],engineHash=request["engineHash"])
    (out/"predictions.json").write_text(json.dumps(forecast,allow_nan=False,indent=2)+"\n")
    # Retain joint draws for coherent downstream aggregation and prospective evaluation.
    import numpy as np
    keys=sorted(raw)
    matrix=np.stack([np.stack([raw[key][stat] for stat in ["MIN","PTS","REB","AST","ST","BLK","3PTM","FGM","FGA","FTM","FTA"]],axis=-1) for key in keys]) if keys else np.empty((0,request["recipe"]["draws"],11))
    np.savez_compressed(out/"draws.npz",values=matrix)
    (out/"draw-index.json").write_text(json.dumps({"keys":keys,"statistics":["MIN","PTS","REB","AST","ST","BLK","3PTM","FGM","FGA","FTM","FTA"]})+"\n")


if __name__=="__main__":
    try:
        main()
    except Exception as error:
        print(f"Basketball model failed: {type(error).__name__}: {error}",file=sys.stderr)
        sys.exit(1)
