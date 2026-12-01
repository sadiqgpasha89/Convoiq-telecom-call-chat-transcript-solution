#!/usr/bin/env python3
"""Decide whether a benchmark report permits automated high-impact actions.

    python scripts/benchmark_gate.py report.json [--thresholds evals/benchmark_thresholds.yaml]

Exit 0 and print ``CONVOIQ_BENCHMARK_REPORT_ID=<id>`` only if every agreed threshold is met.  Otherwise exit 1 and list what is
failing, missing or not yet agreed.  The report holds aggregate numbers only (see docs/BENCHMARK.md) - never conversation text.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from convoiq.benchmark.gates import evaluate  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("report")
    ap.add_argument("--thresholds")
    a = ap.parse_args(argv)
    spec = yaml.safe_load(Path(a.thresholds).read_text()) if a.thresholds else None
    res = evaluate(json.loads(Path(a.report).read_text()), spec)
    for d in res.failing():
        print(f"{d['verdict']:>10}  {d['gate']}  (limit={d['limit']}, value={d['value']})")
    if res.allowed:
        print(f"CONVOIQ_BENCHMARK_REPORT_ID={res.report_id}")
        return 0
    print(f"BLOCKED: {len(res.failing())} of {len(res.decisions)} gates not passed; high-impact actions stay in human approval")
    return 1


if __name__ == "__main__":
    sys.exit(main())
