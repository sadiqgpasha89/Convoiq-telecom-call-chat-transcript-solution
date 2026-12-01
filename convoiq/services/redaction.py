"""Redaction service - the privacy boundary.  Raw transcripts enter here and nothing downstream ever sees PII.

* consumes ``convoiq-interactions-raw`` (Pub/Sub push) -> publishes ``convoiq-interactions-redacted``
* dual-pass: if the residual scan still finds identifiers, a strict second pass runs; if findings persist the payload is
  *withheld* (quarantine collection + dead letter) rather than forwarded.
* subject erasure (GDPR Art.17) coordinated across every store (see ``convoiq.erasure``) and audited re-identification (admin only).
Deployable in the sovereign/edge zone (OpenStack/GKE-on-prem) with identical code; only the bus differs.
"""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel

from convoiq import erasure
from convoiq.config import Settings, get_settings
from convoiq.contracts import TOPIC_RAW, TOPIC_REDACTED, EventEnvelope, RawInteraction, RedactedInteraction
from convoiq.contracts.events import TOPIC_ERASURE, TOPIC_ERASURE_RESULTS
from convoiq.logging import get_logger
from convoiq.platform.auth import Principal, effective_tenant, require, require_tenant
from convoiq.platform.bus import PermanentError
from convoiq.platform.metrics import REGISTRY
from convoiq.platform.offload import BoundedPool, PoolBusy, PoolTimeout
from convoiq.platform.service import add_push_consumer, create_app
from convoiq.privacy import Redactor, Tokenizer, make_vault
from convoiq.privacy.keyguard import check_pii_key
from convoiq.privacy.redactor import second_pass
from convoiq.privacy.vault import LegacyTokenError, TokenCollisionError
from convoiq.services.common import Service, make_event
from convoiq.tenancy import tkey

log = get_logger("convoiq.redaction")
_red = REGISTRY.counter("convoiq_redaction_total", "redacted interactions", ["outcome"])
_ent = REGISTRY.counter("convoiq_redaction_entities_total", "entities redacted", ["type"])


class EraseRequest(BaseModel):
    msisdn: str | None = None
    pseudo_id: str | None = None


class ManualAck(BaseModel):
    action_ids: list[str]
    note: str = ""


class LegalHold(BaseModel):
    pseudo_id: str
    active: bool
    reason: str


class ReidRequest(BaseModel):
    token: str
    purpose: str


def redact_safely(redactor: Redactor, raw: RawInteraction) -> tuple[RedactedInteraction | None, str]:
    try:
        red = redactor.redact_interaction(raw)
        if red.attestation.residual_findings == 0:
            return red, "clean"
        red = second_pass(redactor, red)
        if red.attestation.residual_findings == 0:
            return red, "second_pass"
    except TokenCollisionError:               # the vault already logged the security event; never forward an ambiguous token
        return None, "token_collision"
    return None, "withheld"


def build(settings: Settings | None = None, *, bus=None, store=None, redactor: Redactor | None = None) -> Service:
    s = settings or get_settings()
    async def guard_key(application) -> None:
        if not s.is_local:       # local runs use throw-away keys and stores
            await check_pii_key(application.state.store, s.pii_hmac_key, s.pii_key_version)

    app = create_app("redaction", "PII redaction, tokenisation and subject erasure", s, bus=bus, store=store, on_startup=guard_key)
    if redactor is None:
        key = s.pii_hmac_key or "local-dev-hmac-key-0123456789"
        redactor = Redactor(Tokenizer(key, key_version=s.pii_key_version, attestation_keys=s.attestation_keys), make_vault(s), name_review=s.pii_name_review)
    app.state.redactor = redactor
    # every call that touches the (synchronous) vault, and the CPU-heavy redaction, runs here and never on the event loop
    pool = BoundedPool("redaction", s.vault_workers, s.vault_max_pending)
    app.state.pool = pool

    async def offload(fn, *args, timeout: float | None = None):
        return await pool.run(fn, *args, timeout=timeout or s.vault_job_timeout_s)

    async def offload_http(fn, *args):
        try:
            return await offload(fn, *args)
        except (PoolBusy, PoolTimeout) as e:
            raise HTTPException(503, "redaction is overloaded or the vault is slow; retry", headers={"Retry-After": "2"}) from e

    async def publish(red: RedactedInteraction) -> None:
        for k, v in red.attestation.counts.items():
            _ent.inc(v, type=k)
        await app.state.bus.publish(TOPIC_REDACTED, make_event("interaction.redacted", red.model_dump(mode="json"), "redaction",
                                                               ordering_key=red.customer_pseudo_id))

    async def process(raw: RawInteraction) -> str:
        subject = raw.meta.msisdn or raw.meta.customer_ref
        pid = redactor.tok.for_tenant(raw.tenant_id).pseudo_id(subject) if subject else None
        if await erasure.is_erased(app.state.store, raw.tenant_id, pid, raw.interaction_id, raw.received_at):
            _red.inc(outcome="erased_subject")          # a replay of something that was erased: drop it
            return "erased"
        red, how = await offload(redact_safely, redactor, raw)     # busy / slow raises: Pub/Sub redelivers
        _red.inc(outcome=how)
        if red is None:
            reason = "PII token collision" if how == "token_collision" else "residual PII after second pass"
            await app.state.store.put("redaction_quarantine", tkey(raw.tenant_id, raw.interaction_id),
                                      {"interaction_id": raw.interaction_id, "tenant_id": raw.tenant_id, "reason": reason, "customer_pseudo_id": pid},
                                      ttl=30 * 86400)
            raise PermanentError(f"{reason}; payload withheld")
        await publish(red)
        return how

    async def on_raw(ev: EventEnvelope) -> None:
        try:
            raw = RawInteraction.model_validate(ev.payload)
        except Exception as e:
            raise PermanentError(f"invalid raw interaction: {type(e).__name__}") from e
        await process(raw)

    handler = add_push_consumer(app, "/pubsub/raw", on_raw)

    @app.post("/v1/redact", response_model=RedactedInteraction)
    async def redact(raw: RawInteraction, request: Request, p: Principal = Depends(require("ingest", "service"))):
        require_tenant(p, request, raw.tenant_id)
        red, how = await offload_http(redact_safely, redactor, raw)
        _red.inc(outcome=how)
        if red is None:
            raise HTTPException(422, "payload could not be redacted safely")
        return red

    # ---- subject erasure -------------------------------------------------------------------------------------------
    st = app.state.store

    async def erase_vault(tenant: str, pid: str, rid: str, attempt: int, requested_at: str) -> None:
        try:
            await erasure.tombstone(st, tenant, pid, requested_at)
            n = 0
            if redactor.vault:
                n = await offload(redactor.vault.erase_subject, pid, tenant, timeout=s.vault_erase_timeout_s)
                if await offload(redactor.vault.count_subject, pid, tenant):
                    raise RuntimeError("vault entries remain")
            q = 0
            async for key, doc in st.scan("redaction_quarantine", tkey(tenant, "")):
                if doc.get("customer_pseudo_id") == pid:
                    await st.delete("redaction_quarantine", key)
                    q += 1
            ack = {"status": "DONE", "deleted": {"vault": n, "quarantine": q}}
        except Exception as e:
            log.error("erasure failed", store=erasure.VAULT, request_id=rid, error=type(e).__name__)
            ack = {"status": "FAILED", "error": type(e).__name__}
        await st.put("erasure_acks", tkey(tenant, f"{rid}:{erasure.VAULT}"),
                     {"tenant_id": tenant, "request_id": rid, "attempt": attempt, "store": erasure.VAULT, "at": erasure.now().isoformat(), **ack})

    async def run_attempt(tenant: str, doc: dict) -> None:
        """Start one attempt.  Idempotent: every store may receive any number of attempts."""
        rid, pid = doc["request_id"], doc["pseudo_id"]
        doc.update(attempt=doc["attempt"] + 1, requested_at=erasure.now().isoformat(), legal_hold=False)
        await st.put("erasure", tkey(tenant, rid), doc)
        await erase_vault(tenant, pid, rid, doc["attempt"], doc["requested_at"])
        body = {"tenant_id": tenant, "pseudo_id": pid, "request_id": rid, "attempt": doc["attempt"], "requested_at": doc["requested_at"]}
        await app.state.bus.publish(TOPIC_ERASURE, make_event("erasure.requested", body, "redaction", ordering_key=pid))

    async def status_of(tenant: str, rid: str) -> dict:
        doc = await st.get("erasure", tkey(tenant, rid))
        if doc is None:
            raise HTTPException(404, "unknown erasure request")
        out = await erasure.view(st, tenant, doc)
        if out["status"] == "COMPLETED" and doc.get("pseudo_id"):
            await st.put("erasure", tkey(tenant, rid), {**doc, "pseudo_id": None})     # evidence keeps only the subject hash
        out["tokens_erased"] = out["stores"][erasure.VAULT].get("deleted", {}).get("vault", 0)
        return out

    async def on_result(ev: EventEnvelope) -> None:
        p = ev.payload
        tenant, rid, name = p["tenant_id"], p.get("request_id"), p.get("store")
        if not rid or name not in erasure.REMOTE_STORES or await st.get("erasure", tkey(tenant, rid)) is None:
            raise PermanentError("acknowledgement for an unknown erasure request or store")
        key = tkey(tenant, f"{rid}:{name}")
        old = await st.get("erasure_acks", key)
        # a late FAILED or an older attempt must not overwrite newer evidence
        if old and (old["attempt"], old["status"] == "DONE") > (p["attempt"], p["status"] == "DONE"):
            return
        if p.get("external"):
            ekey = tkey(tenant, rid)
            known = {x["action_id"]: x for x in (await st.get("erasure_external", ekey) or {}).get("records", [])}
            known.update({x["action_id"]: x for x in p["external"]})
            await st.put("erasure_external", ekey, {"records": list(known.values())})
        await st.put("erasure_acks", key, p)
        await status_of(tenant, rid)

    results_handler = add_push_consumer(app, "/pubsub/erasure-results", on_result)

    @app.post("/v1/erase")
    async def erase(req: EraseRequest, request: Request, response: Response, p: Principal = Depends(require("admin"))):
        tenant = require_tenant(p, request)
        pid = req.pseudo_id or (redactor.tok.for_tenant(tenant).pseudo_id(req.msisdn) if req.msisdn else None)
        if not pid:
            raise HTTPException(422, "msisdn or pseudo_id required")
        rid = erasure.request_id(tenant, pid)
        doc = await st.get("erasure", tkey(tenant, rid)) or {"request_id": rid, "subject": erasure.subject_hash(tenant, pid), "attempt": 0,
                                                               "requested_at": erasure.now().isoformat()}
        doc.update(pseudo_id=pid, requested_by=p.subject, tenant_id=tenant)
        hold = await st.get("legal_holds", tkey(tenant, doc["subject"]))
        if hold:
            await st.put("erasure", tkey(tenant, rid), {**doc, "legal_hold": True})
        else:
            await run_attempt(tenant, doc)
        out = await status_of(tenant, rid)
        log.warning("subject erasure", subject=doc["subject"], request_id=rid, status=out["status"], by=p.subject)
        response.status_code = 200 if out["status"] == "COMPLETED" else 202
        return {"pseudo_id": pid, **out}

    @app.get("/v1/erase/{rid}")
    async def erase_status(rid: str, request: Request, p: Principal = Depends(require("admin"))):
        return await status_of(require_tenant(p, request), rid)

    @app.post("/v1/erase/{rid}/confirm-external")
    async def confirm_external(rid: str, body: ManualAck, request: Request, p: Principal = Depends(require("admin"))):
        """An operator attests that the listed records were erased in the CRM / BSS / OSS systems."""
        tenant = require_tenant(p, request)
        await status_of(tenant, rid)
        key = tkey(tenant, rid)
        prev = await st.get("erasure_confirmed", key) or {"action_ids": [], "evidence": []}
        prev["action_ids"] = sorted(set(prev["action_ids"]) | set(body.action_ids))
        prev["evidence"].append({"by": p.subject, "at": erasure.now().isoformat(), "note": body.note[:500], "action_ids": body.action_ids})
        await st.put("erasure_confirmed", key, prev)
        return await status_of(tenant, rid)

    @app.post("/v1/legal-holds")
    async def legal_hold(body: LegalHold, request: Request, p: Principal = Depends(require("admin"))):
        tenant = require_tenant(p, request)
        key = tkey(tenant, erasure.subject_hash(tenant, body.pseudo_id))
        if body.active:
            await st.put("legal_holds", key, {"reason": body.reason[:500], "by": p.subject, "at": erasure.now().isoformat()})
        else:
            await st.delete("legal_holds", key)
        log.warning("legal hold changed", subject=key.split(":")[1], active=body.active, by=p.subject)
        return {"active": body.active}

    @app.post("/v1/erase-retry")
    async def retry_erasures(request: Request, p: Principal = Depends(require("service", "admin"))):
        """Cloud Scheduler: re-run requests that are incomplete (failed store, lost message, released legal hold)."""
        scoped = effective_tenant(p, request)
        n = 0
        async for _, doc in st.scan("erasure", tkey(scoped, "") if scoped else ""):
            tenant = doc["tenant_id"]
            if not doc.get("pseudo_id") or await st.get("legal_holds", tkey(tenant, doc["subject"])):
                continue
            out = await erasure.view(st, tenant, doc)
            waiting = [k for k, v in out["stores"].items() if v["status"] in ("PENDING", "FAILED")]
            if doc.get("legal_hold") or waiting:
                await run_attempt(tenant, doc)
                n += 1
            await status_of(tenant, doc["request_id"])
        return {"retried": n}

    @app.post("/v1/reidentify")
    async def reidentify(req: ReidRequest, request: Request, p: Principal = Depends(require("admin"))):
        tenant = require_tenant(p, request)
        if redactor.vault is None:
            raise HTTPException(501, "no vault configured")
        try:
            val = await offload_http(redactor.vault.get, req.token, p.subject, req.purpose, tenant)
        except LegacyTokenError as e:
            raise HTTPException(409, str(e)) from e
        if val is None:
            raise HTTPException(404, "token not found (erased or unknown)")
        return {"value": val}

    return Service("redaction", app, {TOPIC_RAW: handler, TOPIC_ERASURE_RESULTS: results_handler}, state={"process": process})


def create():
    return build().app
