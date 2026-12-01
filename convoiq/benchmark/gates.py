"""Promotion gate: may high-impact actions run automatically?  Fails closed.

Input is a benchmark *report* (numbers computed from approved real data inside the restricted zone; it contains no conversation
text) and the agreed thresholds (``evals/benchmark_thresholds.yaml``).  Each threshold yields one of:

* ``pass`` / ``fail``  - the report has the metric and it does / does not meet the threshold,
* ``not_agreed``       - the threshold is still null, so nothing can pass it,
* ``no_data``          - the report lacks the metric.

``allowed`` is true only when every threshold passes and the split had no leakage problems.  Anything else keeps humans in the loop.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

THRESHOLDS = Path(__file__).resolve().parents[2] / "evals" / "benchmark_thresholds.yaml"


@dataclass
class GateResult:
    allowed: bool
    decisions: list[dict] = field(default_factory=list)
    report_id: str = ""            # hash of the report that passed; set it as CONVOIQ_BENCHMARK_REPORT_ID

    def failing(self) -> list[dict]:
        return [d for d in self.decisions if d["verdict"] != "pass"]


def _walk(spec: dict[str, Any], prefix: str = ""):
    for k, v in spec.items():
        if isinstance(v, dict):
            yield from _walk(v, f"{prefix}{k}.")
        else:
            yield f"{prefix}{k}", v


def _lookup(report: dict, path: list[str]):
    cur: Any = report
    for p in path:
        if not isinstance(cur, dict) or p not in cur:
            return None
        cur = cur[p]
    return cur


def _target(path: str) -> tuple[list[str], str]:
    """Threshold name -> (where its metric lives in the report, comparison)."""
    parts = path.split(".")
    leaf = parts[-1]
    if leaf == "min_labelled_conversations":
        return ["n_conversations"], "min"
    if leaf == "min_agreement_kappa":
        return ["agreement", "min_kappa"], "min"
    if parts[0] == "fairness":
        return ["fairness", leaf.removeprefix("max_")], "max"
    section, name, metric = parts[0], parts[1], leaf
    base = metric.removeprefix("min_").removeprefix("max_")
    return [section, name, base], ("min" if metric.startswith("min_") else "max")


def evaluate(report: dict, thresholds: dict | None = None) -> GateResult:
    spec = thresholds if thresholds is not None else yaml.safe_load(THRESHOLDS.read_text())
    decisions = []
    for path, limit in _walk(spec):
        where, kind = _target(path)
        value = _lookup(report, where)
        if limit is None:
            verdict = "not_agreed"
        elif value is None:
            verdict = "no_data"
        else:
            verdict = "pass" if (value >= limit if kind == "min" else value <= limit) else "fail"
        decisions.append({"gate": path, "limit": limit, "value": value, "verdict": verdict})
    leak = report.get("leakage_problems")
    if leak is None or leak:
        decisions.append({"gate": "split.no_leakage", "limit": 0, "value": leak, "verdict": "no_data" if leak is None else "fail"})
    allowed = bool(decisions) and all(d["verdict"] == "pass" for d in decisions)
    rid = hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest()[:16] if allowed else ""
    return GateResult(allowed, decisions, rid)
