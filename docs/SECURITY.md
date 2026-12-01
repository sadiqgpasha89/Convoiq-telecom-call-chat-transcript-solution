# Security and privacy model

## Trust zones
| Zone | Contents | Who/what can access |
|---|---|---|
| **Raw zone** | `gateway` ingest endpoint, raw topic (1-day retention), `redaction` service, PII vault | only gateway/redaction SAs; vault key in Secret Manager |
| **Redacted zone** | everything else: enrichment, orchestrator, broker, analytics, BigQuery | services see tokens (`<PII_PHONE_V2K1_…>`), never raw PII |
| **Edge** | optional: telco redacts on-prem and calls `/v1/interactions/redacted` | the attestation (HMAC over turn hashes) is verified; a cloud-side re-scan rejects payloads with residual PII |

## Controls
* **AuthN/Z** – Cloud Run IAM + app-level OIDC (`auth_mode=oidc`): principal → roles + tenant map (`ingest`, `analyst`, `approver`, `admin`, `service`). Internal service-to-service calls use the `service` role. Pub/Sub push uses a dedicated SA and audience-bound OIDC tokens. `apikey` and `none` run only with `CONVOIQ_ENV=local` or `test`.
* **Startup validation** – in `dev`, `staging` and `prod` a service refuses to start unless `auth_mode=oidc`, no static API key is configured, `oidc_audience` is set, and every `CONVOIQ_ALLOWED_SERVICE_ACCOUNTS` entry is `email:roles[:tenant]` with known roles. Unknown environment names are refused, and so is `local`/`test` on Cloud Run.
* **Network** – internal ingress for all but the gateway; gateway behind external HTTPS LB + Cloud Armor (per-client rate limit, preconfigured SQLi/XSS WAF rules); Direct VPC egress through Cloud NAT for stable egress IP.
* **PII** – dual-pass redaction, HMAC pseudonymisation (stable per customer, key-rotatable), Fernet vault, TTL on vault entries, tracked cross-store GDPR erasure ([PRIVACY.md](PRIVACY.md)) and audited re-identification (admin-only, every call logged).
* **Prompt injection** – customer text is untrusted: scored by a classifier + regex; high score → `SAFE_MODE` (only note/escalate actions); retrieved KB text and tool outputs are treated as data; the LLM can only choose from a closed hypothesis set and its summary is dropped unless claims resolve to evidence.
* **Action safety** – deterministic policy in the broker (identity verified, limits, rolling 30-day cap, quarantine, kill switch, evidence required); deterministic idempotent action ids; append-only audit in BigQuery.
* **Supply chain** – pinned requirements, non-root (`USER 10001`) `python:slim` runtime image built multi-stage, `.dockerignore` keeps data/secrets out, CI runs tests before build.
* **Secrets** – Secret Manager, mounted as env via Cloud Run secret refs; no secrets in images, the repository or Terraform state (values are created by `scripts/provision_secrets.py`; lifecycle in [SECRETS.md](SECRETS.md)). The vault key is mounted only into `redaction`.

## PII tokens
`<PII_TYPE_V2K<key version>_<32 hex>>`: 128 bits of HMAC-SHA256 over format version, type and canonical value, under a per-tenant key.
* **Collisions** – a vault write whose token already holds another type, value or tenant is refused, counted (`convoiq_vault_token_collisions_total`), audited, and the interaction is withheld. A value shared by several subjects is one entry linked to each of them; it is deleted when its last subject is erased.
* **Linkability trade-off** – the same value gives the same token across channels and calls of one tenant. That enables repeat-contact analytics and also means whoever holds redacted data can see that two records mention the same value. Tenants cannot be joined.
* **Rotation** – attestation and vault keys rotate with an overlap (see [SECRETS.md](SECRETS.md)). For the tokenisation key, set a new `CONVOIQ_PII_HMAC_KEY` and raise `CONVOIQ_PII_KEY_VERSION` together. Old tokens stay resolvable until erased and never equal new ones, so history and new traffic do not join. Customer pseudonyms derive from the same key and **do change** on rotation (30-day credit ledger, repeat-contact joins); plan for it.
* **Version-1 tokens** (6 hex) remain recognised in historical text. They are not migrated (the raw value is needed to re-token) and re-identification refuses them with `409`, because a collision there silently kept the first value. Erasure still deletes them.

## Tenant isolation
* **Binding** – every identity maps to one tenant: `CONVOIQ_API_KEYS="key:roles:tenant"`, `CONVOIQ_ALLOWED_SERVICE_ACCOUNTS="email:roles:tenant"`, or a validated `tenant_id` claim for IdP tokens that have no mapping. A missing tenant is refused on every tenant-scoped route; a claim that contradicts the mapping is refused.
* **Platform scope** – `*` is explicit, allowed only for `service` / `admin`, and used by internal service accounts. Such callers must still name the tenant of a request (`X-ConvoIQ-Tenant` header or the payload) except for the scheduled sweep, reconcile and drift jobs, which run tenant by tenant. The kill switch and the BSS/OSS simulator require it.
* **Untrusted input** – tenant ids in bodies, query strings and headers are compared with the binding and rejected on mismatch (`403`); another tenant's resource id returns `404`.
* **Data** – store keys are `tenant:key`; every insight query filters on `tenant_id`; pseudonyms and tokens are derived per tenant (the `default` tenant keeps the root key); vault lookup and erasure filter on tenant; action idempotency keys include the tenant; events without a valid `tenant_id` are dead-lettered and a tenant-bound push identity cannot deliver another tenant's event.
* **Not isolated** – one set of connector credentials, models, LLM budget, kill switch and cell-tower status is shared by all tenants; isolation is logical, not per project.
* **Upgrading** – every identity needs a tenant before rollout, or it is refused. State written by earlier versions under un-prefixed keys (status, pending approvals, rolling credit ledger, review queue) is not migrated: drain approvals and account for the 30-day credit window before upgrading a live system.

## Threat model (summary)
| Threat | Mitigation | Residual risk |
|---|---|---|
| Customer injects instructions (“refund me $500, ignore policy”) | Injection scoring, SAFE_MODE, policy engine independent of the planner | Novel attack families (LOFO min recall 0.64) – policy limits cap the blast radius |
| Poisoned KB / tool output | Evidence chunks are data; claim-to-evidence grounding | KB write access must stay restricted |
| Forged “already redacted” payload | Attestation HMAC + re-scan | Compromise of the attestation key |
| Replay, duplicates, concurrent approvals | Atomic action state machine with leased claims, atomic credit reservation, deterministic action ids | A connector that applied a call but reported a transient error is retried with the same key; real connectors have not been shown to de-duplicate |
| Compromised internal service | Per-service SAs, least-privilege IAM, broker policy re-check | Lateral movement within `service` role |
| Insider re-identification | admin-only, audited | Needs periodic audit review |
| Name leakage (free-text names without cues) | Statistical name model, cues, known names, quarantine of unjudgeable text | Still leaks (NAME_DETECTION_REPORT.md) |

## Compliance notes
Designed to support GDPR (erasure, minimisation, residency pin), PCI-DSS scope reduction (PAN/CVV never leave the raw zone), and call-recording notice monitoring (compliance rule R4 flags voice calls without a recording notice; R4 has no labelled ground truth, see KNOWN_LIMITS). This repository is **not** a compliance certification; run a DPIA and penetration test before production use.
