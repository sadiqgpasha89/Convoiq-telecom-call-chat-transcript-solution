# Integrations

`CONNECTOR_MODE` selects what the action broker talks to: `simulated` (the in-repo `telecom-sim`), `dryrun` (log only) or `real`.

| System | Interface | Status |
|---|---|---|
| BSS/OSS/CRM simulator (`telecom-sim`) | REST: customers, bills, towers, credits, offers, tickets, notes, escalations, callbacks, chaos injection | ✅ tested end-to-end |
| Salesforce (cases/notes) | Case lookup by external-id field + CaseComment, de-duplicated on an `[convoiq:<action_id>]` marker | 🔶 contract-tested against a **fake**; sandbox suite written (`tests/v2/test_connector_sandbox.py`), **not run against a real org** |
| ServiceNow (incidents) | Table API; de-duplicated on `correlation_id` (the API ignores `Idempotency-Key`) | 🔶 contract-tested against a **fake**; sandbox suite written, **not run against a real instance** |
| Billing/BSS credits and offers | generic REST with `Idempotency-Key` = `action_id` | 🔶 contract-tested against a fake that honours the key; mapping is tenant-specific and there is **no vendor sandbox suite yet** |
| LLM (Vertex AI Gemini / Anthropic) | `agents/llm.py` adapters behind `GuardedLLM` | 🔶 adapters untested live; default `llm_provider=none` |
| Ingest | REST (single, batch, edge-redacted) → Pub/Sub | ✅ |
| Speech-to-text | **not included** – feed text transcripts (e.g., Google Speech-to-Text with diarisation, Contact Center AI Insights export) | ⛔ |
| BI | BigQuery tables (`platform/schemas.py`); connect Looker Studio/Looker | ⛔ dashboards not built |

## Certification and enablement (real mode)

`CONNECTOR_MODE` defaults to `simulated`; `real` is never a default. With `real`, **nothing reaches a vendor system** until an admin
enables a connector for a tenant and action type (`POST /v1/connectors/enable`, role `admin`, audited in `connector_enablement_audit`).
Enabling runs a preflight and is refused (HTTP 422 with every reason) unless:

1. the connector is in `CONVOIQ_CERTIFIED_CONNECTORS` - added only after `tests/v2/test_connector_sandbox.py` passes against that
   vendor's **sandbox** (it refuses hosts that look like production) and the run is recorded in `docs/PREPROD_VALIDATION.md`;
2. a credential is configured, the base URL is https (outside local development) and a live call with it is accepted - a 401/403 means
   a missing scope, reported as such;
3. every requested action type is one the connector supports (the allow-list);
4. money-moving types (`BSS_CREDIT`, `RETENTION_OFFER`) additionally need the connector in `CONVOIQ_IDEMPOTENT_CONNECTORS`, i.e. a
   sandbox run showed one `Idempotency-Key` is applied at most once.

An action for a tenant/type that is not enabled ends `BLOCKED_BY_POLICY` before any credit is reserved or any call is made.
`POST /v1/connectors/disable` withdraws it; `GET /v1/connectors` lists certification and enablement per connector.

The contract suite (`convoiq/connectors/contract.py`) checks: success returns a reference; a repeated request creates one external
record and returns the same reference; rejected credentials are permanent; an outage is retryable. Error semantics: 5xx and
408/425/429 and transport errors are retryable (the broker defers, then asks a person if the outcome is unknown); every other 4xx is
final. An answer without a reference is treated as outcome-unknown. A failed duplicate lookup is retryable, never a blind write.

Vendor notes found while writing the suite: ServiceNow wraps responses in `{"result": ...}` (the old parser would have lost the
`sys_id`); neither ServiceNow nor Salesforce honours `Idempotency-Key`, so de-duplication is a lookup before the write, which narrows but
cannot close the race between two concurrent first attempts - which is why they stay `idempotent = False` until a sandbox run argues
otherwise. The Salesforce mapping needs an external-id field on Case (`ConvoIQ_Interaction_Id__c`) that this repository does not
create.

## Writing a connector
Implement `Connector` (`supports`, `execute`) so that `execute` is idempotent on `action_id`, returns `retryable=True` for transient failures (the broker then defers and reconciles) and never raises on business errors. Wire it into `connectors/base.py:make_router`/`ConnectorRouter`, add contract tests mirroring the simulator-backed ones in `tests/v2/`.
