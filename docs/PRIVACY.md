# Privacy: subject data inventory, retention and erasure

Deleting vault entries alone is **not** GDPR erasure. `POST /v1/erase` on the redaction service runs a tracked workflow across every
store below. The policy is implemented from `convoiq/erasure.py::POLICY`; confirm it with your legal basis before production use.

## Inventory
| Location | Subject data | On erasure | Retention otherwise |
|---|---|---|---|
| Token vault (edge) | raw identifiers, encrypted | deleted; a value shared with another subject is unlinked and kept for them | until erased |
| BigQuery `interactions_fact`, `insights_fact` | pseudonym, analysis, summary | deleted | partition expiry (`retention_days`) |
| BigQuery `compliance_violations_fact`, `agent_qa_fact` | linked by interaction id | deleted | partition expiry |
| BigQuery `actions_audit` | interaction id, parameters, messages, external refs | **retained de-identified**: ids replaced, free text and references cleared; type, status, amount, time, approver kept as financial / action evidence | partition expiry |
| Firestore `status`, `analysis`, `agent_ids` | analysis of each interaction | deleted | 90 days / 1 day TTL |
| Firestore `hitl` | review snapshot with summary | deleted | until erased |
| Firestore `redaction_quarantine` | pseudonym, interaction id | deleted | 30 days |
| Firestore `actions` | pseudonym, action parameters | replaced by a data-free stub that still blocks re-execution | until erased |
| Firestore `credit_ledger` | pseudonym, credit amounts | **retained** until the 30-day window ends (credit cap, fraud prevention) | 31 days TTL |
| CRM / BSS / OSS (connectors) | credits, offers, tickets, notes | **manual**: listed in the request, an operator erases and confirms them | owned by those systems |
| Pub/Sub topics and dead-letter backlog | raw (1 day), derived (7 days), dead letters (14 days, may hold unredacted payloads) | cannot be deleted selectively; expire | as listed |
| Firestore PITR, BigQuery time travel | copies of the above | expire | 7 days |
| Logs and metrics | hashed references, 8-character pseudonym prefixes in some messages | not deleted | platform log retention |
| Retained evidence: `erasure*`, `erased_*`, `legal_holds` | salted-by-tenant hash of the pseudonym, interaction ids, counts, operator | kept as proof of erasure and to block replays | indefinite |

Not covered: interactions ingested without `msisdn` / `customer_ref` have no subject to resolve; copies you export; monitor's in-memory
detector window. Pseudonyms change when the tokenisation key rotates, so erase with the pseudonym that was in force for the data.

## Running an erasure (role `admin`, tenant-scoped)
1. `POST /v1/erase` `{"msisdn": "..."}` or `{"pseudo_id": "..."}` → `200 COMPLETED`, or `202` with `PENDING` / `PARTIAL`.
2. `GET /v1/erase/{request_id}` shows each store's verified acknowledgement for the current attempt.
3. Failed or silent stores are retried by Cloud Scheduler (`POST /v1/erase-retry`) or by repeating step 1; both are safe.
4. If `external-systems` is `MANUAL_REQUIRED`, erase the listed records there and call
   `POST /v1/erase/{request_id}/confirm-external` `{"action_ids": [...], "note": "ticket"}`.
5. `COMPLETED` means every required store acknowledged. The expiring copies in `expiring_copies_days` still age out on their own.

**Legal hold:** `POST /v1/legal-holds` `{"pseudo_id": "...", "active": true, "reason": "..."}` keeps requests `PENDING` and deletes nothing.

**Limits:** BigQuery rejects deletes on rows still in the streaming buffer (up to about 90 minutes), so recent data shows `FAILED`
until a retry succeeds. New pipeline events preserve the original interaction receipt time, so work published after an erasure request
is still rejected when its interaction predates the request. Legacy queued events without that source timestamp fall back to their
event time; after draining any such queue, retry the erasure request to remove data they may have recreated.
