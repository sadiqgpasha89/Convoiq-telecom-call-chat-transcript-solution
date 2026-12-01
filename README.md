# ConvoIQ v2 — Telecom Call & Chat Transcript Intelligence

Microservices on GCP (Cloud Run · Pub/Sub · BigQuery · Firestore · Terraform) that turn support **call and chat transcripts** into
decisions: what broke, who will churn, which conduct rules were violated, and which actions (credit, ticket, retention offer, escalation)
are justified — each claim tied to evidence, each action gated by a deterministic policy and human approval above limits.

> **Status: engineering-complete, not production-proven.** Code, models, evaluation and tests run here. Terraform, Docker, Cloud Build,
> and real GCP/CRM connectors were **written and cross-checked but never executed** in the authoring sandbox. Read
> [docs/KNOWN_LIMITS.md](docs/KNOWN_LIMITS.md) before relying on any number below.

## What it does
| Plane | Capability |
|---|---|
| Privacy | Dual-pass PII/PCI redaction, HMAC tokens, encrypted vault, tracked cross-store GDPR erasure ([docs/PRIVACY.md](docs/PRIVACY.md)), signed attestation checked again in the cloud |
| Understanding | Issue/intent, root-cause hypotheses, sentiment arc, sarcasm cue, churn cues & competitors, code-switching, injection/fraud signals |
| Agents | DAG: context → diagnosis (ML + case votes + RAG + live BSS/OSS verification) → compliance (R1–R10) → QA → churn → summary → action plan; optional LLM behind guards |
| Actions | Policy engine (limits, caps, identity, quarantine, kill switch), approvals (HITL), idempotent connectors, deferral + reconcile, audit in BigQuery |
| Monitoring | Tower outage detector (Poisson + EWMA + CUSUM), drift (PSI/JSD/KS/MMD/OOV), HITL sampling, Prometheus + Cloud Monitoring alerts |
| Infra | Terraform for Cloud Run ×8, Pub/Sub (OIDC push, ordering, DLQ), BigQuery, Firestore, Secret Manager, Scheduler, Cloud Armor LB, NAT; Cloud Build canary release |

Data: **tau2-bench telecom** (MIT; 2,736 simulated conversations, official train/test task split) + **IBM Telco Churn** (Apache-2.0, 7,043 rows) + a
transparent synthetic generator for what no public dataset covers (PII, fraud, injection, outages). See [docs/DATA_CARD.md](docs/DATA_CARD.md).

## Rebuilt components (2026-12-01)
`convoiq/data/`, `convoiq/models/` and `data/` were missing from the first published snapshot (an ignore rule excluded them).
They were **rewritten from the way the rest of the code calls them** and the data was rebuilt from the public sources, so they are
not the original implementation. The synthetic generator, injection / root-cause / resolution model code and the evaluation
numbers differ from the original delivery. The current measurements are in [reports/EVAL_REPORT.md](reports/EVAL_REPORT.md):
**76/79 release gates pass**. The three failing gates, with thresholds left unchanged, are:

| Gate | Measured | Required |
|---|---|---|
| `agents.synth_action_RETENTION_OFFER_precision` | 0.77 | >= 0.80 |
| `anomaly.detection_delay_minutes_max` | 35.8 min | <= 30 min |
| `drift.clean_false_alarm` (injection-attempt rate of the synthetic window) | 1 | 0 |

Training on ASR-style copies fixed the noisy-speech injection gate but lowered leave-one-family-out injection recall
(see [docs/MODEL_CARDS.md](docs/MODEL_CARDS.md)); the policy engine remains the real defence.

## Training pipeline
```bash
make pipeline                          # train -> test -> train-eval -> evaluation gates -> model cards
make pipeline ARGS=--refresh-data      # first rebuild data/ from the pinned tau2-bench and IBM sources
```
The pipeline exits non-zero while any release gate fails. The committed `models/` bundle was trained on all data with the pinned
library versions in `requirements.txt` (Python 3.12). Model files are pickles: load only bundles you trust.

## Quickstart (local, no GCP)
```bash
make install                # requires Python >= 3.12 (CI and the Docker image use 3.13)
make train                  # optional: models/ is committed; retraining takes several CPU minutes
make lint test              # ruff + pytest tests/v2
make run-local              # all services in ONE process; gateway on :8080 (auth off)
make demo                   # in another shell: pushes 60 synthetic conversations, prints insights
make eval                   # trains on tau2 TRAIN split, scores on TEST split, enforces release gates
docker compose up --build   # same stack on Pub/Sub + BigQuery + Firestore emulators (not run by the author)
```
## Deploy to GCP
```bash
python scripts/gen_infra.py                       # regenerate BigQuery/Pub/Sub inputs from code (CI fails if stale)
cd infra/terraform && terraform init && terraform apply -var-file=envs/dev.tfvars
gcloud builds submit --config cloudbuild.yaml     # test -> build (trains models) -> canary -> promote / rollback
```
Details, kill switch, DLQ replay and incident procedures: [docs/RUNBOOK.md](docs/RUNBOOK.md), [infra/terraform/README.md](infra/terraform/README.md).

## Results from the original delivery (superseded: see "Rebuilt components" above)
| Metric | Value | Caveat |
|---|---|---|
| Issue macro-F1 / ECE | 0.997 / 0.004 | simulated customers; real-world will be lower |
| Root cause micro-F1 | 0.80 (any gold cause hit 0.99, exact set 0.14) | multi-cause tickets |
| Resolution AUC (final / first 40 % of the call) | 0.955 / 0.83 | |
| Injection false positives on 9,583 customer turns | 0.01 % | attack recall on unseen families as low as 0.64 (policy engine is the real defence) |
| Redaction recall / leakage (synthetic) | 1.00 / 0 | template-derived, optimistic; names rely on cues |
| Outage detection | 100 % detected, median delay 9.5 min, 0 false alarms | simulated streams |
| Latency (in-process) | p95 169 ms per conversation, ~10 conv/s/thread | not a load test |
| Weak spots | sentiment trend 0.69, sarcasm recall 0.56, fix-selection F1 0.43, churn recall 0.61 at 30 % ASR noise | published, gated at current levels |

Full report: [reports/EVAL_REPORT.md](reports/EVAL_REPORT.md). Business value figures are expected values under stated assumptions, **not** measured uplift.

## Repository map
```
.github/workflows/  CI: lint, generated-infra drift, training, tests, Terraform validate, Docker build; eval gate on main and nightly
convoiq/            package: contracts, privacy, nlp, models, data, agents, guardrails, services (8), platform, evals, value, runtime
data/               tau2 telecom corpus, knowledge base, IBM churn table, licences (NOTICE.md)
models/             production bundle (all data) + MANIFEST.json   (models_eval/ is rebuilt by `make train-eval`)
infra/terraform/    GCP infrastructure (+ generated/ inputs)       scripts/  training pipeline, gen_infra, release, canary, demo
evals/thresholds.yaml   release gates      tests/v2/   test suite      reports/   latest evaluation report
docs/               ARCHITECTURE, SCOPE, KNOWN_LIMITS, RUNBOOK, SECURITY, PRIVACY, DATA_CARD, MODEL_CARDS, SLOS, INTEGRATIONS, MLOPS, adr/
```
[docs/SCOPE.md](docs/SCOPE.md) maps each area of the original specification to what was built, replaced or left out.

## Continuous integration
`.github/workflows/ci.yml` runs on every pull request, on pushes to `main`, nightly and on demand. The **eval gate** runs on `main`,
nightly, and on pull requests labelled `run-eval`; its report is uploaded whether it passes or fails. It currently fails on the three
gates listed under "Rebuilt components".

**Branch protection (repository settings → Branches → rule for `main`):** require a pull request, require status checks and select
`ci-required` (it fails unless `test`, `terraform` and `docker` all succeeded), require branches to be up to date, and do not allow
bypassing. Add `eval-gate` to the required checks only once all gates pass.

## Honest caveats (short list)
1. tau2 data is **LLM-simulated**; synthetic suites are **template-derived** — both overstate real-world accuracy.
2. No real-call benchmark exists: production credits and offers stay in human approval until one passes `scripts/benchmark_gate.py` ([docs/BENCHMARK.md](docs/BENCHMARK.md)).
   Terraform plan/apply, Cloud Build, release scripts and the compose stack: **not executed** (CI runs `terraform validate` and builds the image; see [docs/PREPROD_VALIDATION.md](docs/PREPROD_VALIDATION.md)). Real Salesforce, ServiceNow, billing, Vertex and Anthropic adapters: **not exercised live**.
3. Compliance rules R4, R5, R7, R8, R9, R10 have no independent ground-truth labels; they are marked `validated: false` in every output and covered by author-labelled regression sets only.
4. Outage monitor is single-instance; tenant isolation is logical; Firestore vault latency is unmeasured; key material is created outside Terraform ([docs/SECRETS.md](docs/SECRETS.md)) and has not been exercised in a real project.
5. No audio path (ASR, diarisation); no shadow deployment or automated retraining promotion.

License: Apache-2.0 as declared in `pyproject.toml` (no LICENSE file is included yet — add one); third-party data under their own licenses (`data/NOTICE.md`).
