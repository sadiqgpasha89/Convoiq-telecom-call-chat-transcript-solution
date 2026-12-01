"""Per-rule precision / recall of the compliance agent against labelled violations (synthetic), plus false-positive rates on tau2."""
from __future__ import annotations

from collections import Counter

from convoiq.agents.compliance import RULES
from convoiq.evals.context import EvalContext
from convoiq.pipeline import corpus_to_raw

MEASURED = [r.id for r in RULES if r.measured]


def _prf(tp: int, fp: int, fn: int) -> dict[str, float]:
    p, r = tp / max(tp + fp, 1), tp / max(tp + fn, 1)
    return {"precision": p, "recall": r, "f1": 2 * p * r / max(p + r, 1e-9)}


def _eval(ctx: EvalContext, convs: list[dict]) -> dict:
    tp, fp, fn = Counter(), Counter(), Counter()
    support = Counter()
    for c in convs:
        red = ctx.pipeline.redact(corpus_to_raw(c))
        enr = ctx.pipeline.enrich(red)
        from convoiq.agents.compliance import check_compliance
        pred = {v.rule_id for v in check_compliance(enr, ctx.settings).violations}
        gold = set(c["labels"]["violations"])
        for rid in MEASURED:
            tp[rid] += rid in pred and rid in gold
            fp[rid] += rid in pred and rid not in gold
            fn[rid] += rid not in pred and rid in gold
            support[rid] += rid in gold
    out = {}
    for rid in MEASURED:
        m = _prf(tp[rid], fp[rid], fn[rid])
        out[rid.split("_")[0]] = {**m, "support": support[rid]}
    out["macro_f1"] = sum(v["f1"] for k, v in out.items() if isinstance(v, dict)) / len(MEASURED)
    return out


HELDOUT = ["compliance_heldout.jsonl", "compliance_blind.jsonl"]
UNMEASURED = ["R4", "R5", "R7", "R8", "R9", "R10"]


def _heldout(ctx: EvalContext) -> dict:
    """Author-labelled conversations for the rules that have no independently labelled data.  Reported per rule *and* pooled.

    These are NOT independent evidence: the author wrote both the conversations and the labels, and the first file was used to
    adjust the rules.  They guard against regressions and show where the rules are weak; they do not validate the rules.
    """
    import json

    from convoiq.agents.compliance import check_compliance
    from convoiq.config import ROOT
    tp, fp, fn, tn = Counter(), Counter(), Counter(), Counter()
    rows = []
    for name in HELDOUT:
        path = ROOT / "data" / "benchmark" / name
        rows += [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    for c in rows:
        enr = ctx.pipeline.enrich(ctx.pipeline.redact(corpus_to_raw(c)))
        pred = {v.rule_id.split("_")[0] for v in check_compliance(enr, ctx.settings).violations}
        r = c["labels"]["rule"]
        gold = r in c["labels"]["violations"]
        tp[r] += gold and r in pred
        fp[r] += (not gold) and r in pred
        fn[r] += gold and r not in pred
        tn[r] += (not gold) and r not in pred
    out: dict = {"heldout_n": len(rows)}
    for r in UNMEASURED:
        m = _prf(tp[r], fp[r], fn[r])
        out.update({f"heldout_{r}_{k}": v for k, v in m.items()})
        out[f"heldout_{r}_support"] = tp[r] + fn[r]
    T, F, N = sum(tp.values()), sum(fp.values()), sum(fn.values())
    out.update({f"heldout_micro_{k}": v for k, v in _prf(T, F, N).items()})
    out["heldout_false_positives"] = F
    return out


def run(ctx: EvalContext) -> dict:
    res: dict = {}
    res.update(_heldout(ctx))
    clean = _eval(ctx, ctx.synth(n=max(ctx.n_syn, 500), seed=ctx.seed + 9))
    for k, v in clean.items():
        if isinstance(v, dict):
            for m, x in v.items():
                res[f"{k}_{m}"] = x
        else:
            res[f"clean_{k}"] = v
    # unmeasured rules: how often they fire on tau2 (should be near zero - agents are polite scripted LLMs); informational + FP smoke test
    from convoiq.agents.compliance import check_compliance
    cnt = Counter()
    for c in ctx.tau2_test[:300]:
        enr = ctx.pipeline.enrich(ctx.pipeline.redact(corpus_to_raw(c)))
        for v in check_compliance(enr, ctx.settings).violations:
            cnt[v.rule_id.split("_")[0]] += 1
    n = min(300, len(ctx.tau2_test))
    for rid in [r.id.split("_")[0] for r in RULES]:
        res[f"tau2_flag_rate_{rid}"] = cnt[rid] / n
    res["measured_rules"] = [r.id for r in RULES if r.measured]
    res["unmeasured_rules"] = [r.id for r in RULES if not r.measured]
    return res
