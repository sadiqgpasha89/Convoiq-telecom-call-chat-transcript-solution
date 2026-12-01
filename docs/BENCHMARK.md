# Real-call benchmark programme

**Status: designed and wired, not executed.** No real telecom conversation, consent record, annotator or labelled outcome exists in
this repository, so none of the numbers a production decision needs have been measured. What exists is the machinery, the gate that
refuses to pass without those numbers, and conservative fallbacks that keep people in the loop until they exist.

## What the evaluation currently is (and is not)

| Evidence | What it shows | What it cannot show |
|---|---|---|
| tau2-bench telecom (LLM-simulated) | held-out behaviour on scripted tech-support tasks | real customers, real ASR, real churn |
| Synthetic suites (template-derived) | plumbing and regression | accuracy on real calls |
| `data/benchmark/*.jsonl` (see below) | regression guard for rules with no labels, and where they are weak | validity: the author wrote both conversations and labels |

The author-written sets: `compliance_heldout.jsonl` (50 conversations; used to adjust the rules), `compliance_blind.jsonl` (25; written
after the adjustment and scored once before any further change) and `benign_requests.jsonl` (24 ordinary requests phrased as commands).
They are fabricated, contain no personal data, and are **not independent**.

Measured on them (`reports/EVAL_REPORT.md`, compliance suite): micro precision 1.00, micro recall 0.89 across R4, R5, R7-R10 after the
fixes. On the blind set **before** the one follow-up fix (a "we record all calls" notice that the rule missed) it scored precision 0.91,
recall 0.83. Remaining known misses: a CVV stated by an agent without a spoken cue (R5); escalation demands phrased as commands
("Get me your supervisor") are scored as prompt injection and quarantined, so R7 is skipped (R7 recall 0.67); port-out intent in plain
words ("moving my number") is not detected, so R9 cannot fire. The injection classifier flags 2 of 24 benign imperatives (8%).

Compliance rules **R4, R5, R7, R8, R9 and R10 remain unvalidated**: every violation they raise carries `validated: false`, and the
compliance result lists them in `unvalidated_rules`, so downstream users and reports see that no independent labels back them.

## The programme to run (needs approval and data)

1. **Lawful basis and consent.** Name the lawful basis (e.g. legitimate interest for quality assurance with a documented balancing
   test, or consent captured at call start) and the jurisdictions, and have the DPO sign off. Record it in the data register, not here.
2. **Sampling.** Stratify by language, channel (voice / chat), product, region, ASR quality bucket (`text`, `wer<10`, `wer10-20`,
   `wer>20`) and outcome, including enough rare cases (fraud, port-out, outage, compliance violations) to measure them.
3. **De-identify before anyone sees it.** Run the redactor, then a manual spot check; annotators work on tokens, never raw PII. Keep the
   mapping from `conv_ref` to the recording in the restricted store only.
4. **Annotate** under [ANNOTATION_GUIDE.md](ANNOTATION_GUIDE.md): at least two independent annotators per item, a third adjudicates
   disagreements. Churn comes from the CRM outcome (90-day port-out / cancellation), not from an annotator's impression.
5. **Split by customer** (`convoiq/benchmark/split.py`): a customer's conversations never straddle train / validation / test;
   `check_leakage` also looks for shared conversations and near-duplicate text. The test split is frozen and used only for gates.
6. **Report** (`convoiq/benchmark/metrics.py`): precision / recall per label and per language, channel, product, region and ASR bucket;
   calibration (reliability bins, ECE, Brier); false-action rate (share of automated actions a reviewer judged inappropriate); label
   agreement (Cohen's kappa; Jaccard for multi-cause root causes). Subgroups under 30 conversations are suppressed, not reported.
7. **Calibrate** with approved data and domain-owner review: churn fusion coefficients (today expert priors, `agents/churn.py`),
   action thresholds, `min_issue_confidence` / `min_asr_confidence` and the compliance policies. Keep what is not yet validated labelled so.
8. **Agree thresholds** in `evals/benchmark_thresholds.yaml` (every value is `null` today - a null can never pass).
9. **Gate**: `python scripts/benchmark_gate.py report.json`. Only when every threshold is met on leak-free data does it print
   `CONVOIQ_BENCHMARK_REPORT_ID=<id>`; set that to enable automatic credits and offers in production.

## What the code already does while this is outstanding

* **Fail closed in production:** with `env=prod` and no `CONVOIQ_BENCHMARK_REPORT_ID`, credits and retention offers always need human
  approval (policy reason "automation is not yet validated on a real-call benchmark").
* **Abstain or review on uncertainty** (`convoiq/abstention.py`, `agents/planner.py`, `guardrails/policy.py`):
  * *abstain* (customer script outside the validated coverage, transcription confidence < 0.50): only a CRM note and a human
    escalation are proposed - never a credit, offer or ticket;
  * *review* (issue confidence < 0.55, top-2 margin < 0.10, root-cause confidence < 0.40, transcription confidence < 0.75, code-switched
    speech, fewer than two customer turns): actions are proposed but require approval, with the reasons recorded.
  The thresholds are placeholders chosen to be conservative; they are not calibrated.
* **Ratchets, not targets:** the weak areas are gated at today's level in `evals/thresholds.yaml` (e.g. `benign_imperative_fp_rate`,
  `heldout_R7_recall`) so they cannot get worse unnoticed. Passing them does not mean the areas are good.

## Data card for the real benchmark (to complete when it exists)

| Field | Value |
|---|---|
| Source and consent | *to be filled by the data owner* |
| Lawful basis, jurisdictions, DPO sign-off | *to be filled* |
| Size, languages, channels, products, regions | *to be filled* |
| De-identification method and residual-risk check | redactor v2 + manual sample; *rate to be measured* |
| Annotators, training, agreement | *to be filled* (kappa per label) |
| Retention | raw: per the call-recording policy; de-identified benchmark: reviewed yearly, deleted on a data-subject erasure request that reaches the source |
| Access | restricted zone only (same boundary as the PII vault); annotators and evaluators by named role; every access logged; no export of transcripts |
| Where results live | aggregate report JSON only (no text), checked in or attached to the release |
| Known gaps | everything not listed above |

**Personal data stays out of the repository and CI.** The checked-in benchmark files are author-written fabrications; the report format
contains aggregates only; `test_benchmark_data_files_are_labelled_authored_and_carry_no_real_identifiers` guards the former.
