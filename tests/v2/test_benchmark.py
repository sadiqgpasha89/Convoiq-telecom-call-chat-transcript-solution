"""Real-call benchmark machinery, abstention and the validation gate.  All fixtures here are synthetic; they exercise the code, they
are not evidence about real calls."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from convoiq.abstention import ABSTAIN, OK, REVIEW, assess
from convoiq.agents.planner import plan_actions
from convoiq.benchmark import agreement, gates, metrics, split
from convoiq.benchmark.schema import Annotation, Labels
from convoiq.config import Settings
from convoiq.contracts import ActionRequest, ActionType, Channel, EnrichedInteraction, IssuePrediction, Speaker, Turn
from convoiq.guardrails.policy import PolicyContext, evaluate

from .conftest import ROOT


def ann(i: int, customer: str | None = None) -> Annotation:
    return Annotation(conv_ref=f"conv-{i}", customer_group=customer or f"cust-{i // 3}", labels=Labels())


# ------------------------------------------------------------------------------------------- split
def test_split_keeps_every_customer_in_exactly_one_split_and_is_stable_as_data_grows():
    rows = [ann(i) for i in range(900)]
    s = split.split(rows)
    assert split.check_leakage(s) == []
    placed = {r.customer_group: n for n, rs in s.items() for r in rs}
    assert 0.6 < len(s["train"]) / len(rows) < 0.8
    bigger = split.split(rows + [ann(i) for i in range(900, 1800)])
    for n, rs in bigger.items():
        for r in rs:
            if r.customer_group in placed:
                assert placed[r.customer_group] == n            # an existing customer never moves when data is added


def test_leakage_check_finds_shared_customers_duplicates_and_empty_splits():
    a, b = ann(1, "same"), ann(2, "same")
    bad = {"train": [a], "validation": [b], "test": []}
    problems = " | ".join(split.check_leakage(bad))
    assert "appears in train and validation" in problems and "test split is empty" in problems
    dup = {"train": [ann(1)], "validation": [ann(2)], "test": [ann(3)]}
    fp = {"conv-1": split.text_fingerprint("My bill is 45 dollars!"), "conv-2": split.text_fingerprint("my bill is 99 dollars"),
          "conv-3": "unrelated"}
    assert any("near-duplicate" in p for p in split.check_leakage(dup, fp))
    again = {"train": [ann(1)], "validation": [ann(1, "other")], "test": [ann(3)]}
    assert any("conversation" in p for p in split.check_leakage(again))


# ------------------------------------------------------------------------------------------- agreement and metrics
def test_agreement_statistics_have_known_values():
    a = ["x", "x", "y", "y", "x", "y", "x", "y"]
    assert agreement.cohens_kappa(a, a) == 1.0
    assert agreement.cohens_kappa(["x"] * 4 + ["y"] * 4, ["x", "y"] * 4) == 0.0                          # chance-level agreement
    assert round(agreement.cohens_kappa(["a", "a", "b", "b"], ["a", "a", "b", "a"]), 3) == 0.5
    assert agreement.set_agreement([{"a", "b"}, set()], [{"a"}, set()]) == 0.75
    assert agreement.verdict(0.45) == "moderate"
    with pytest.raises(ValueError):
        agreement.percent_agreement([1], [1, 2])


def test_calibration_and_error_metrics():
    y = [True] * 50 + [False] * 50
    assert metrics.ece(y, [0.5] * 100) == 0.0                                                            # honest 50/50
    overconfident = [0.99] * 100
    assert metrics.ece(y, overconfident) > 0.4 and metrics.brier(y, overconfident) > metrics.brier(y, [0.5] * 100)
    m = metrics.prf([True, True, False, False], [True, False, True, False])
    assert (m["precision"], m["recall"], m["support"]) == (0.5, 0.5, 2)
    assert metrics.false_action_rate([(True, True), (True, False), (False, False)]) == 0.5               # only automated ones count
    assert metrics.false_action_rate([(False, False)]) == 0.0


def test_small_subgroups_are_suppressed_not_reported():
    rows = [{"lang": "en", "y": i % 2 == 0, "p": i % 2 == 0} for i in range(60)] + [{"lang": "cy", "y": True, "p": False}] * 5
    rep = metrics.subgroup_report(rows, lambda r: r["lang"], lambda r: r["y"], lambda r: r["p"])
    assert rep["cy"] == {"suppressed": True, "n": 5} and rep["en"]["recall"] == 1.0
    assert metrics.max_gap(rep) is None                                                                  # one reportable group: no gap to speak of
    rep["fr"] = {"precision": 0.5, "recall": 0.7, "f1": 0.6, "support": 40, "n": 80}
    assert round(metrics.max_gap(rep), 3) == 0.3


# ------------------------------------------------------------------------------------------- the gate
GOOD = {"n_conversations": 5000, "agreement": {"min_kappa": 0.82}, "leakage_problems": [], "fairness": {"recall_gap": 0.04},
        "actions": {"BSS_CREDIT": {"precision": 0.99, "false_action_rate": 0.004, "ece": 0.03}},
        "compliance": {"R1": {"precision": 0.97, "recall": 0.95}}}
AGREED = {"min_labelled_conversations": 2000, "min_agreement_kappa": 0.7, "fairness": {"max_recall_gap": 0.1},
          "actions": {"BSS_CREDIT": {"min_precision": 0.98, "max_false_action_rate": 0.01, "max_ece": 0.05}},
          "compliance": {"R1": {"min_precision": 0.95, "min_recall": 0.9}}}


def test_shipped_thresholds_are_all_unagreed_so_the_gate_cannot_pass_by_default():
    res = gates.evaluate(GOOD)                                             # a perfect-looking report, shipped thresholds
    assert not res.allowed and res.report_id == ""
    assert {d["verdict"] for d in res.decisions if d["gate"] != "split.no_leakage"} == {"not_agreed"}
    raw = (ROOT / "evals" / "benchmark_thresholds.yaml").read_text()
    import yaml
    assert all(v is None for _, v in gates._walk(yaml.safe_load(raw)))


def test_gate_passes_only_when_every_agreed_threshold_is_met_by_leak_free_data():
    ok = gates.evaluate(GOOD, AGREED)
    assert ok.allowed and len(ok.report_id) == 16 and not ok.failing()
    assert gates.evaluate(GOOD, AGREED).report_id == ok.report_id                           # deterministic: cites this exact report
    worse = json.loads(json.dumps(GOOD))
    worse["actions"]["BSS_CREDIT"]["false_action_rate"] = 0.02
    res = gates.evaluate(worse, AGREED)
    assert not res.allowed and [d["gate"] for d in res.failing()] == ["actions.BSS_CREDIT.max_false_action_rate"]
    missing = {k: v for k, v in GOOD.items() if k != "compliance"}
    assert {d["verdict"] for d in gates.evaluate(missing, AGREED).failing()} == {"no_data"}
    leaky = {**GOOD, "leakage_problems": ["customer abc appears in train and test"]}
    assert not gates.evaluate(leaky, AGREED).allowed
    assert not gates.evaluate({k: v for k, v in GOOD.items() if k != "leakage_problems"}, AGREED).allowed     # unchecked = not allowed


def test_gate_cli_exit_codes(tmp_path):
    report, spec = tmp_path / "r.json", tmp_path / "t.yaml"
    report.write_text(json.dumps(GOOD))
    import yaml
    spec.write_text(yaml.safe_dump(AGREED))
    run = lambda *a: subprocess.run([sys.executable, str(ROOT / "scripts" / "benchmark_gate.py"), *a], capture_output=True, text=True)   # noqa: E731
    good = run(str(report), "--thresholds", str(spec))
    assert good.returncode == 0 and "CONVOIQ_BENCHMARK_REPORT_ID=" in good.stdout
    default = run(str(report))
    assert default.returncode == 1 and "BLOCKED" in default.stdout and "REPORT_ID" not in default.stdout


# ------------------------------------------------------------------------------------------- abstention
S = Settings(env="local", auth_mode="none")


def enriched(customer=("My bill looks wrong this month.", "It says forty five dollars extra."), conf=0.9, probs=None, asr=None, code=False):
    turns = [Turn(i=i, role=Speaker.CUSTOMER, text=t) for i, t in enumerate(customer)] + [Turn(i=9, role=Speaker.AGENT, text="Let me look.")]
    return EnrichedInteraction(interaction_id="i-1", channel=Channel.CHAT_APP, turns=turns,
                               issue=IssuePrediction(issue_type="BILLING_DISPUTE", confidence=conf, probs=probs or {"BILLING_DISPUTE": conf, "OTHER": 1 - conf}),
                               language={"mean_asr_confidence": asr, "code_switched": code})


def test_confident_in_distribution_input_is_left_alone():
    u = assess(enriched(), None, S)
    assert u.level == OK and u.reasons == []


@pytest.mark.parametrize("kw,expected,fragment", [
    ({"conf": 0.4}, REVIEW, "issue confidence"),
    ({"conf": 0.6, "probs": {"A": 0.35, "B": 0.33, "C": 0.32}}, REVIEW, "margin"),
    ({"asr": 0.7}, REVIEW, "transcription confidence"),
    ({"code": True}, REVIEW, "code-switched"),
    ({"customer": ("Hello",)}, REVIEW, "too little"),
    ({"asr": 0.3}, ABSTAIN, "transcription confidence"),
    ({"customer": ("आपका बिल बहुत ज्यादा है", "मुझे पैसे वापस चाहिए")}, ABSTAIN, "script"),
])
def test_uncertainty_and_out_of_distribution_input_are_flagged(kw, expected, fragment):
    u = assess(enriched(**kw), None, S)
    assert u.level == expected and any(fragment in r for r in u.reasons)


def test_abstaining_proposes_only_a_note_and_a_human_never_money():
    enr = enriched(customer=("आपका बिल बहुत ज्यादा है", "मुझे पैसे वापस चाहिए"), asr=0.3)
    acts = plan_actions(enr, None, None, None, None, {}, "summary", S, quarantine=False)
    assert sorted(a.type.value for a in acts) == ["CRM_NOTE", "ESCALATE_HUMAN"]
    assert "ABSTAINED" in next(a for a in acts if a.type == ActionType.CRM_NOTE).params["note"]


def test_review_level_marks_the_actions_so_policy_routes_them_to_a_person():
    enr = enriched(conf=0.4)
    acts = plan_actions(enr, None, None, None, None, {}, "summary", S, quarantine=False)
    assert acts and all(a.params["ctx"].get("review_reasons") for a in acts)


# ------------------------------------------------------------------------------------------- policy fallbacks
def credit(amount=10.0) -> ActionRequest:
    return ActionRequest.build("i-1", ActionType.BSS_CREDIT, {}, amount_usd=amount, evidence=["turn:1"], customer_pseudo_id="c")


def test_review_reasons_force_human_approval_but_never_loosen_a_block():
    d = evaluate(credit(), PolicyContext(identity_verified=True, review_reasons=["issue confidence 0.40 below 0.55"]), S)
    assert d.allowed and d.requires_approval and any("human review" in r for r in d.reasons)
    blocked = evaluate(credit(10_000), PolicyContext(identity_verified=True, review_reasons=["x"]), S)
    assert not blocked.allowed and not blocked.requires_approval
    assert not evaluate(credit(), PolicyContext(identity_verified=True), S).requires_approval


def test_prod_keeps_money_actions_in_review_until_a_benchmark_has_passed_the_gate():
    prod = dict(env="prod", auth_mode="oidc", oidc_audience="https://x.run.app", pii_hmac_key="k" * 32, attestation_key="a" * 32)
    ctx = PolicyContext(identity_verified=True)
    unvalidated = evaluate(credit(), ctx, Settings(**prod))
    assert unvalidated.requires_approval and any("not yet validated" in r for r in unvalidated.reasons)
    validated = evaluate(credit(), ctx, Settings(**prod, benchmark_report_id="0123456789abcdef"))
    assert not validated.requires_approval
    note = ActionRequest.build("i-1", ActionType.CRM_NOTE, {}, evidence=[])
    assert not evaluate(note, ctx, Settings(**prod)).requires_approval                        # a CRM note is not high-impact
    assert not evaluate(credit(), ctx, S).requires_approval                                   # local development unchanged


# ------------------------------------------------------------------------------------------- unvalidated rules are visible
def test_rules_without_labelled_data_are_marked_unvalidated_in_the_output():
    from convoiq.agents.compliance import RULES, check_compliance
    enr = enriched(customer=("Hi", "I want to speak to a manager now"))
    enr.sentiment.escalation_demands = 1
    res = check_compliance(enr, S)
    assert set(res.unvalidated_rules) == {r.id for r in RULES if not r.measured} and "R7_ESCALATION_IGNORED" in res.unvalidated_rules
    r7 = [v for v in res.violations if v.rule_id.startswith("R7")]
    assert r7 and all(v.validated is False for v in r7)
    assert all(v.validated for v in res.violations if v.rule_id.split("_")[0] in {"R1", "R2", "R3", "R6"})


def test_benchmark_data_files_are_labelled_authored_and_carry_no_real_identifiers():
    import re
    for name in ("compliance_heldout.jsonl", "compliance_blind.jsonl", "benign_requests.jsonl"):
        rows = [json.loads(x) for x in (ROOT / "data" / "benchmark" / name).read_text().splitlines()]
        assert rows and all(r["source"] == "heldout-authored" for r in rows)
        text = " ".join(t["text"] for r in rows for t in r["turns"])
        assert not re.search(r"[\w.]+@[\w.]+\.\w+", text)                                       # no e-mail addresses
