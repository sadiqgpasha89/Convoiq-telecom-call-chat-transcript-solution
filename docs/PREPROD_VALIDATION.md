# Pre-production validation record

This file is the evidence log for the acceptance checks of the pre-production work. A row is **Done** only when it names a run
that can be inspected. Everything else is **Not run**: that is the current state of the cloud and vendor rows, because no GCP
project or vendor sandbox was available when this was written.

| Check | Status | Evidence |
|---|---|---|
| Lint, unit and service tests, generated-infra drift | Done (CI) | GitHub Actions workflow `ci`, jobs `test` |
| `terraform fmt` and `terraform validate` | Done (CI) | job `terraform` (validate needs no credentials; it does not prove a plan or apply works) |
| Docker image builds | Done (CI) | job `docker` (image build only; the container was not started) |
| Connector contract suite against fake vendors | Done (CI) | `tests/v2/test_connectors.py` |
| `terraform plan` / `apply` in an isolated project | **Not run** | needs a GCP project |
| Cloud Run start-up and readiness, Pub/Sub OIDC push, retry and DLQ | **Not run** | |
| Firestore persistence and transactions, BigQuery writes and queries | **Not run** | emulator test `test_firestore_emulator.py` exists but needs the emulator |
| Secret Manager, Cloud Scheduler, Cloud Monitoring alert firing | **Not run** | |
| Docker Compose stack | **Not run** | |
| Cloud Build release, canary, failure injection and automatic rollback | **Not run** | |
| Salesforce sandbox contract run | **Not run** | `pytest tests/v2/test_connector_sandbox.py -k salesforce` |
| ServiceNow sandbox contract run | **Not run** | `pytest tests/v2/test_connector_sandbox.py -k servicenow` |
| Billing/BSS sandbox contract run | **Not run** | no vendor suite yet: `count` for that vendor must be written first |
| Connector rate limits, partial-success recovery against a real vendor | **Not run** | |

## How to complete the Not-run rows

1. **Environment.** Create an isolated project and a state bucket ([SECRETS.md](SECRETS.md)); `terraform apply -target=google_secret_manager_secret.s`,
   `python scripts/provision_secrets.py init ...`, then `terraform apply -var-file=envs/dev.tfvars`. Save the plan output
   (after `python scripts/scan_secrets.py` finds nothing in it) and the apply log.
2. **Smoke.** For each service `GET /healthz` and `/readyz`; ingest one interaction through the gateway with an ID token; confirm
   it reaches `convoiq-analysis` in Firestore and `interactions_fact` in BigQuery; publish a message that fails and confirm it lands in the DLQ.
3. **Release.** `gcloud builds submit --config cloudbuild.yaml`; then deliberately deploy a revision that fails `scripts/canary_check.py` and
   confirm traffic returns to the previous revision.
4. **Connectors.** Per vendor, run the sandbox suite (it refuses production-looking hosts), then add the connector to
   `CONVOIQ_CERTIFIED_CONNECTORS`; only add it to `CONVOIQ_IDEMPOTENT_CONNECTORS` after a concurrent-duplicate run showed one record. Then enable
   it for one tenant and one action type with `POST /v1/connectors/enable` and cite this table row as the evidence.
5. Replace the **Not run** cell with the run link, date and who ran it. Do not edit a row to Done from memory.
