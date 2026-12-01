"""Build the ConvoIQ corpus from a clone of sierra-research/tau2-bench (MIT).

    python -m convoiq.data.tau2_corpus --tau2-dir ../tau2-bench

Writes ``data/corpus`` (conversations, tickets, remediation map), ``data/kb`` (policy + troubleshooting docs),
``data/reference/tau2_split_tasks.json``, ``data/samples`` and a copy of the upstream licence.  The conversations are the
telecom text trajectories of six agent runs (114 base tasks x 4 trials each); they are LLM-simulated.
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import re
import shutil
from collections import Counter
from pathlib import Path

from convoiq.config import ROOT
from convoiq.taxonomy import TAU2_CATEGORY_TO_ISSUE, TAU2_ROOT_CAUSES

RUNS = {
    "claude-3-7-sonnet-20250219_telecom_default": "claude37",
    "gpt-4.1-2025-04-14_telecom_default": "gpt41",
    "o4-mini-2025-04-16_telecom_default": "o4mini",
    "gpt-4.1-2025-04-14_telecom-workflow_default": "gpt41wf",
    "o4-mini-2025-04-16_telecom-workflow_default": "o4miniwf",
    "gpt-4.1-mini-2025-04-14_telecom_base": "gpt41mini",
}
RUN_SUFFIX = "_gpt-4.1-2025-04-14_4trials.json"
KB_DOCS = ("main_policy.md", "tech_support_manual.md", "tech_support_workflow.md")
MAX_TEXT = 4000
_TASK = re.compile(r"^\[(?P<cat>\w+)\](?P<faults>.*?)(?:\[PERSONA:(?P<persona>\w+)\])?$")
_ROLE = {"assistant": "agent", "user": "customer", "tool": "tool"}


def parse_task_id(task_id: str) -> tuple[str, list[str]]:
    """'[mms_issue]a|b[PERSONA:Easy]' -> (issue type, known root-cause tags)."""
    m = _TASK.match(task_id)
    if not m:
        raise ValueError(f"unrecognised tau2 telecom task id: {task_id!r}")
    faults = [f for f in m.group("faults").split("|") if f in TAU2_ROOT_CAUSES]
    return TAU2_CATEGORY_TO_ISSUE[m.group("cat")].value, faults


def convert_turns(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        role = _ROLE.get(m.get("role"))
        if role is None:
            continue
        calls = [{"name": c["name"], "arguments": c.get("arguments") or {}, "requestor": c.get("requestor") or m.get("role")}
                 for c in (m.get("tool_calls") or [])]
        turn = {"i": len(out), "role": role, "text": (m.get("content") or "")[:MAX_TEXT], "tool_calls": calls}
        if role == "tool":
            turn["requestor"] = m.get("requestor")
            turn["is_error"] = bool(m.get("error"))
        out.append(turn)
    return out[:500]


def _gold(task: dict) -> dict[str, list[dict]]:
    gold: dict[str, list[dict]] = {"assistant_actions": [], "user_actions": []}
    for a in (task.get("evaluation_criteria") or {}).get("actions") or []:
        gold[f"{a.get('requestor', 'assistant')}_actions"].append({"name": a["name"]})
    return gold


def convert_simulation(sim: dict, task: dict, run: str) -> dict:
    issue, causes = parse_task_id(sim["task_id"])
    reward = (sim.get("reward_info") or {}).get("reward")
    return {"conv_id": f"tau2-{run}-{sim['id']}", "source": "tau2", "run": run, "task_id": sim["task_id"], "trial": sim.get("trial"),
            "channel": "CHAT_APP", "issue_type": issue, "root_causes": causes,
            "outcome": {"resolved": reward == 1.0, "termination": sim.get("termination_reason")},
            "gold": _gold(task), "meta": {}, "turns": convert_turns(sim["messages"])}


def convert_ticket(task: dict) -> dict:
    issue, causes = parse_task_id(task["id"])
    instr = (task.get("user_scenario") or {}).get("instructions") or {}
    gold = _gold(task)
    return {"ticket_id": task["id"], "issue_type": issue, "root_causes": causes, "text": task.get("ticket") or "",
            "reason_for_call": instr.get("reason_for_call") or "",
            "gold_actions": [{"name": a["name"], "requestor": r} for r in ("assistant", "user") for a in gold[f"{r}_actions"]]}


def remediation_map(tickets: list[dict], max_fixes: int = 4, min_support: float = 0.85) -> dict[str, list[str]]:
    """root cause -> ``requestor:action`` fixes that the gold solutions apply specifically when that cause is present.

    An action qualifies when it appears in at least ``min_support`` of the tickets with the cause and clearly more often
    than in tickets without it (tickets combine several faults, so raw frequency alone would leak other causes' fixes).
    """
    acts = [{f"{a['requestor']}:{a['name']}" for a in t["gold_actions"]} for t in tickets]
    out: dict[str, list[str]] = {}
    for cause in sorted({c for t in tickets for c in t["root_causes"]}):
        inside = [a for a, t in zip(acts, tickets, strict=True) if cause in t["root_causes"]]
        outside = [a for a, t in zip(acts, tickets, strict=True) if cause not in t["root_causes"]]
        cin, cout = Counter(x for a in inside for x in a), Counter(x for a in outside for x in a)
        scored = []
        for action, n in cin.items():
            support = n / len(inside)
            lift = support - (cout[action] / len(outside) if outside else 0.0)
            if support >= min_support and lift >= 0.3:
                scored.append((-lift, -support, action))
        if scored:
            out[cause] = [a for *_, a in sorted(scored)[:max_fixes]]
    return out


def _write_gz(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # mtime=0 keeps the file byte-identical across rebuilds (the model data hash depends on it)
    with open(path, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as gz:
        with io.TextIOWrapper(gz, encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")


def build(tau2_dir: Path, out: Path = ROOT / "data") -> dict[str, int]:
    domain = tau2_dir / "data" / "tau2" / "domains" / "telecom"
    results = tau2_dir / "data" / "tau2" / "results" / "final"
    tasks = json.loads((domain / "tasks.json").read_text(encoding="utf-8"))
    by_id = {t["id"]: t for t in tasks}
    split = json.loads((domain / "split_tasks.json").read_text(encoding="utf-8"))

    convs: list[dict] = []
    for name, run in RUNS.items():
        d = json.loads((results / (name + RUN_SUFFIX)).read_text(encoding="utf-8"))
        convs += [convert_simulation(s, by_id[s["task_id"]], run) for s in d["simulations"]]
    convs.sort(key=lambda c: c["conv_id"])
    tickets = sorted((convert_ticket(t) for t in tasks), key=lambda t: t["ticket_id"])
    train = set(split["train"])

    _write_gz(out / "corpus" / "tau2_telecom_conversations.jsonl.gz", convs)
    _write_gz(out / "corpus" / "tau2_telecom_tickets.jsonl.gz", tickets)
    # the shipped map is learned from TRAIN tickets only, so test-task gold actions never reach the agents
    rem = remediation_map([t for t in tickets if t["ticket_id"] in train])
    (out / "corpus" / "remediation_map.json").write_text(json.dumps(rem, indent=1, sort_keys=True) + "\n")
    (out / "reference").mkdir(parents=True, exist_ok=True)
    (out / "reference" / "tau2_split_tasks.json").write_text(
        json.dumps({k: sorted(split[k]) for k in ("train", "test")}, indent=1) + "\n")
    (out / "kb").mkdir(parents=True, exist_ok=True)
    for doc in KB_DOCS:
        shutil.copyfile(domain / doc, out / "kb" / doc)
    shutil.copyfile(tau2_dir / "LICENSE", out / "LICENSE.tau2-bench")
    (out / "samples").mkdir(parents=True, exist_ok=True)
    step = max(1, len(convs) // 60)
    (out / "samples" / "tau2_conversations_sample.jsonl").write_text(
        "".join(json.dumps(c, ensure_ascii=False, sort_keys=True) + "\n" for c in convs[::step][:60]), encoding="utf-8")
    return {"conversations": len(convs), "tickets": len(tickets), "remediation_causes": len(rem)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tau2-dir", required=True, type=Path)
    ap.add_argument("--out", type=Path, default=ROOT / "data")
    a = ap.parse_args()
    print(build(a.tau2_dir, a.out))


if __name__ == "__main__":
    main()
