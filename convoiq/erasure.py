"""End-to-end subject erasure (GDPR Art. 17): inventory, request tracking, tombstones and the participant contract.

Flow: the coordinator (redaction service) records a request and publishes ``erasure.requested``.  Every service that holds
subject data finds it by pseudonymous id, deletes or de-identifies it according to ``POLICY``, verifies nothing is left, and
publishes one acknowledgement per attempt.  The request is ``COMPLETED`` only when every required store has acknowledged the
current attempt.  See docs/PRIVACY.md for the data inventory.
"""
from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from convoiq.contracts import EventEnvelope
from convoiq.contracts.events import TOPIC_ERASURE_RESULTS
from convoiq.logging import get_logger
from convoiq.platform.bus import PermanentError
from convoiq.platform.store import Store
from convoiq.services.common import make_event
from convoiq.tenancy import tkey

log = get_logger("convoiq.erasure")

VAULT = "vault"                       # performed by the coordinator itself
REMOTE_STORES = ("analytics", "action-broker", "orchestrator")
REQUIRED_STORES = (VAULT, *REMOTE_STORES)
EXTERNAL = "external-systems"         # CRM / BSS / OSS records: no delete API in the connectors, a person must confirm

# what happens to each kind of record; the participating services implement exactly this table
POLICY: dict[str, str] = {
    "vault": "delete (values shared with another subject are unlinked and kept for that subject)",
    "warehouse.interactions_fact": "delete", "warehouse.insights_fact": "delete",
    "warehouse.compliance_violations_fact": "delete", "warehouse.agent_qa_fact": "delete",
    "warehouse.actions_audit": "retain de-identified (financial and action audit evidence)",
    "store.status": "delete", "store.analysis": "delete", "store.agent_ids": "delete", "store.hitl": "delete",
    "store.redaction_quarantine": "delete",
    "store.actions": "replace with a data-free stub that still blocks re-execution",
    "store.credit_ledger": "retain pseudonymous until the 30-day window expires (fraud prevention: the credit cap)",
}

# copies that cannot be deleted selectively and disappear on their own (days, see infra/terraform)
EXPIRING_COPIES: dict[str, int] = {
    "pubsub raw topic (unredacted)": 1, "pubsub redacted and derived topics": 7, "pubsub dead-letter backlog (may hold unredacted payloads)": 14,
    "firestore point-in-time recovery": 7, "bigquery time travel": 7, "firestore credit ledger": 31,
}


def now() -> datetime:
    return datetime.now(UTC)


def subject_hash(tenant: str, pseudo_id: str) -> str:
    """Stable reference to a subject that can be kept in evidence and logs."""
    return hashlib.sha256(f"erasure|{tenant}|{pseudo_id}".encode()).hexdigest()[:24]


def request_id(tenant: str, pseudo_id: str) -> str:
    return "er-" + subject_hash(tenant, pseudo_id)


# ------------------------------------------------------------------------------------------------ tombstones
async def tombstone(store: Store, tenant: str, pseudo_id: str, requested_at: str, interaction_ids: list[str] | None = None) -> None:
    """Remember an erasure so that late or replayed events cannot recreate the data."""
    await store.put("erased_subjects", tkey(tenant, subject_hash(tenant, pseudo_id)), {"requested_at": requested_at})
    for iid in interaction_ids or []:
        await store.put("erased_interactions", tkey(tenant, iid), {"requested_at": requested_at})


async def is_erased(store: Store, tenant: str, pseudo_id: str | None, interaction_id: str | None, occurred_at: datetime) -> bool:
    """True for an erased interaction, and for anything of an erased subject that happened before the request (later contacts are new data)."""
    if interaction_id and await store.get("erased_interactions", tkey(tenant, interaction_id)) is not None:
        return True
    if not pseudo_id:
        return False
    t = await store.get("erased_subjects", tkey(tenant, subject_hash(tenant, pseudo_id)))
    return t is not None and occurred_at <= datetime.fromisoformat(t["requested_at"])


# ------------------------------------------------------------------------------------------------ participant side
Participant = Callable[[str, str, str, str], Awaitable[dict[str, Any]]]      # (tenant, pseudo_id, request_id, requested_at)


def participant(service: str, bus_of: Callable[[], Any], erase: Participant) -> Callable[[EventEnvelope], Awaitable[None]]:
    """Wrap a service's erase function as an event handler that always reports its outcome and lets the bus retry failures."""
    async def on_erasure(ev: EventEnvelope) -> None:
        p = ev.payload
        try:
            tenant, pid, rid, at, attempt = (p[k] for k in ("tenant_id", "pseudo_id", "request_id", "requested_at", "attempt"))
        except KeyError as e:
            raise PermanentError("invalid erasure request") from e

        async def ack(status: str, **detail: Any) -> None:
            body = {"tenant_id": tenant, "request_id": rid, "attempt": attempt, "store": service, "status": status, "at": now().isoformat(), **detail}
            await bus_of().publish(TOPIC_ERASURE_RESULTS, make_event("erasure.result", body, service, trace_id=ev.trace_id))
        try:
            detail = await erase(tenant, pid, rid, at)
        except Exception as e:
            log.error("erasure failed", store=service, request_id=rid, error=type(e).__name__)
            await ack("FAILED", error=type(e).__name__)         # never the message: it could quote the data
            raise
        await ack("DONE", **detail)

    return on_erasure


# ------------------------------------------------------------------------------------------------ coordinator view
async def view(store: Store, tenant: str, doc: dict) -> dict[str, Any]:
    """Compute the status of a request from the verified acknowledgements."""
    rid = doc["request_id"]
    acks = {a["store"]: a for a in [d async for _, d in store.scan("erasure_acks", tkey(tenant, rid + ":"))]}
    stores: dict[str, Any] = {}
    for name in REQUIRED_STORES:
        a = acks.get(name)
        current = a if a and a["attempt"] == doc["attempt"] else None
        stores[name] = {k: v for k, v in current.items() if k not in ("tenant_id", "request_id", "store", "external")} if current else {"status": "PENDING"}
    # external records reported by any attempt stay outstanding until each one is confirmed
    reported = {x["action_id"]: x for x in (await store.get("erasure_external", tkey(tenant, rid)) or {}).get("records", [])}
    confirmed = set((await store.get("erasure_confirmed", tkey(tenant, rid)) or {}).get("action_ids", []))
    outstanding = [x for aid, x in sorted(reported.items()) if aid not in confirmed]
    if reported:
        stores[EXTERNAL] = {"status": "MANUAL_REQUIRED", "records": outstanding} if outstanding else {"status": "DONE", "confirmed": len(reported)}
    states = [v["status"] for v in stores.values()]
    if doc.get("legal_hold"):
        status = "PENDING"
    elif all(s == "DONE" for s in states):
        status = "COMPLETED"
    elif "FAILED" in states or ("MANUAL_REQUIRED" in states and "PENDING" not in states):
        status = "PARTIAL"
    else:
        status = "PENDING"
    return {"request_id": rid, "subject": doc["subject"], "status": status, "legal_hold": bool(doc.get("legal_hold")), "attempt": doc["attempt"],
            "requested_at": doc["requested_at"], "requested_by": doc["requested_by"], "stores": stores, "expiring_copies_days": EXPIRING_COPIES}
