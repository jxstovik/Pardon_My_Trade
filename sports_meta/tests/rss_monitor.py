"""Run a command and sample its process-tree RSS (including native allocations).

RSS is summed across the root and descendants. Shared pages may be counted more
than once; brief peaks between samples and processes that exit between samples
can be missed. This is evidence, not a hard kernel-enforced memory limit.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time

import psutil


def run(command: list[str], interval: float = 0.05, ceiling: int = 4 * 1024**3,
        timeout: float = 600) -> dict:
    start = time.monotonic()
    proc = subprocess.Popen(command)
    root = psutil.Process(proc.pid)
    peak = 0
    samples = 0
    stopped = None
    while proc.poll() is None:
        try:
            processes = [root, *root.children(recursive=True)]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            processes = []
        total = 0
        for process in processes:
            try:
                total += process.memory_info().rss
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        peak = max(peak, total)
        samples += 1
        if total > ceiling or time.monotonic() - start > timeout:
            stopped = "sampled RSS ceiling exceeded" if total > ceiling else "timeout"
            for process in reversed(processes):
                try:
                    process.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            break
        time.sleep(interval)
    return {"command": command, "exit_code": proc.wait(), "peak_rss_bytes": peak,
            "samples": samples, "interval_seconds": interval, "stopped": stopped,
            "elapsed_seconds": round(time.monotonic() - start, 3)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=0.05)
    parser.add_argument("--ceiling-gib", type=float, default=4)
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.command and args.command[0] == "--":
        args.command = args.command[1:]
    if args.interval <= 0 or args.ceiling_gib <= 0 or args.timeout <= 0 or not args.command:
        parser.error("positive interval, ceiling and timeout, and a command are required")
    result = run(args.command, args.interval, int(args.ceiling_gib * 1024**3), args.timeout)
    result["ceiling_bytes"] = int(args.ceiling_gib * 1024**3)
    print(json.dumps(result), flush=True)
    return int(result["stopped"] is not None or result["exit_code"] != 0 or result["peak_rss_bytes"] > result["ceiling_bytes"])


if __name__ == "__main__":
    sys.exit(main())
