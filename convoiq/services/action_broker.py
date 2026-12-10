"""Action broker: the only service allowed to cause side effects.  Orchestrator proposes, broker disposes.

For each proposed action: idempotency -> deterministic policy (re-evaluated here, never trusting the proposer) ->
auto-execute | park for human approval | block -> connector call (retry, circuit breaker) -> DEFERRED on outage ->
append-only audit row + result event.  A global kill switch freezes all automation instantly.

Every state change is an atomic compare-and-set on the action record:

    PROPOSED -> BLOCKED_BY_POLICY | PENDING_APPROVAL | EXECUTING
    PENDING_APPROVAL -> EXECUTING | REJECTED
    DEFERRED -> EXECUTING
    EXECUTING -> EXECUTED | FAILED | DEFERRED | BLOCKED_BY_POLICY | NEEDS_REVIEW        (only by the lease owner)

Only the holder of the lease calls a connector.  A claim whose lease expired (crash, restart) is recovered by ``/v1/reconcile``:
repeated with the same idempotency key if the connector is proven idempotent, otherwise handed to a person (NEEDS_REVIEW).
Credits are reserved atomically in a per-tenant, per-customer ledger *before* the call, so concurrent credits cannot pass the cap.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel

from convoiq import erasure
from convoiq.config import Settings, csv_list, get_settings
from convoiq.connectors import ConnectorResult, ConnectorRouter, enablement, make_router
from convoiq.connectors.enablement import is_enabled
from convoiq.contracts import (
    TOPIC_ACTIONS_PROPOSED,
    TOPIC_ACTIONS_RESULT,
    ActionRequest,
    ActionResult,
    ActionStatus,
    ActionType,
    ApprovalDecision,
    EventEnvelope,
)
from convoiq.contracts.events import TOPIC_ERASURE
from convoiq.guardrails.policy import PolicyContext, evaluate
from convoiq.logging import get_logger
from convoiq.platform.auth import Principal, effective_tenant, require, require_platform, require_tenant
from convoiq.platform.bus import PermanentError
from convoiq.platform.metrics import REGISTRY
from convoiq.platform.service import add_push_consumer, create_app
from convoiq.platform.warehouse import Warehouse, make_warehouse
from convoiq.services.common import Service, make_event
from convoiq.tenancy import tkey

log = get_logger("convoiq.broker")
_act = REGISTRY.counter("convoiq_actions_total", "actions by outcome", ["type", "status"])
_usd = REGISTRY.counter("convoiq_credit_executed_usd_total", "credits executed", [])

ROLLING_DAYS = 30
MAX_ATTEMPTS = 5


class Resolution(BaseModel):
    executed: bool
    external_ref: str | None = None
    note: str


class EnableConnector(BaseModel):
    connector: str
    action_types: list[ActionType]
    evidence: str = ""                  # certification run / change ticket the enablement rests on


class DisableConnector(BaseModel):
    connector: str
    action_types: list[ActionType]
    reason: str = ""


class KillSwitch(BaseModel):
    enabled: bool
    reason: str = ""


def build(settings: Settings | None = None, *, bus=None, store=None, warehouse: Warehouse | None = None,
          router: ConnectorRouter | None = None) -> Service:
    s = settings or get_settings()
    app = create_app("action-broker", "Policy-enforced execution of AI-proposed actions", s, bus=bus, store=store)
    wh = warehouse or make_warehouse(s)
    router = router or make_router(s)
    st = app.state.store

    async def kill_switch() -> bool:
        d = await st.get("flags", "kill_switch")
        return s.kill_switch or bool(d and d.get("enabled"))

    def _now() -> datetime:
        return datetime.now(UTC)

    def _window(entries: list[dict]) -> list[dict]:
        cutoff = (_now() - timedelta(days=ROLLING_DAYS)).isoformat()
        return [e for e in entries if e["ts"] >= cutoff]

    # ---- credit ledger: reserve before the call, then keep or release ------------------------------------------------------
    async def credits_30d(tenant: str, pid: str | None, exclude: str | None = None) -> float:
        """Spent plus reserved credit in the rolling window."""
        if not pid:
            return 0.0
        led = await st.get("credit_ledger", tkey(tenant, pid)) or {"entries": []}
        return sum(e["amount"] for e in _window(led["entries"]) if exclude is None or e.get("action_id") != exclude)

    async def reserve_credit(a: ActionRequest) -> bool:
        amount = float(a.amount_usd or 0.0)

        def fn(led):
            entries = _window((led or {}).get("entries", []))
            if any(e.get("action_id") == a.action_id for e in entries):         # a retry reuses its reservation
                return None, True
            if sum(e["amount"] for e in entries) + amount > s.credit_hard_limit_usd + 1e-9:
                return None, False
            entry = {"ts": _now().isoformat(), "amount": amount, "action_id": a.action_id, "state": "reserved"}
            return {"entries": entries + [entry]}, True
        return await st.update("credit_ledger", tkey(a.tenant_id, a.customer_pseudo_id), fn, ttl=(ROLLING_DAYS + 1) * 86400)

    async def settle_credit(a: ActionRequest, spent: bool) -> None:
        def fn(led):
            if led is None:
                return None, None
            entries = _window(led["entries"])
            if spent:
                entries = [{**e, "state": "spent"} if e.get("action_id") == a.action_id else e for e in entries]
            else:
                entries = [e for e in entries if e.get("action_id") != a.action_id or e.get("state") == "spent"]
            return {"entries": entries}, None
        await st.update("credit_ledger", tkey(a.tenant_id, a.customer_pseudo_id), fn, ttl=(ROLLING_DAYS + 1) * 86400)

    # ---- audit: written from the persisted result, so a crash after finalising is repaired later ---------------------------
    async def emit(a: ActionRequest, res: ActionResult) -> None:
        await wh.insert("actions_audit", [{"action_id": a.action_id, "interaction_id": a.interaction_id, "tenant_id": a.tenant_id,
                                           "ts": _now(), "type": a.type.value, "status": res.status.value,
                                           "params_json": json.dumps({k: v for k, v in a.params.items() if k != "note"}, default=str)[:4000],
                                           "amount_usd": a.amount_usd, "risk": a.risk.value, "policy_decisions": "; ".join(res.policy_decisions),
                                           "approver": res.approver, "external_ref": res.external_ref, "message": res.message,
                                           "attempts": res.attempts}])
        _act.inc(type=a.type.value, status=res.status.value)
        await app.state.bus.publish(TOPIC_ACTIONS_RESULT, make_event("action.result", res.model_dump(mode="json"), "action-broker",
                                                                     ordering_key=a.customer_pseudo_id))

    async def flush_audit(key: str) -> None:
        rec = await st.get("actions", key)
        if not rec or rec.get("audited", True):
            return
        await emit(ActionRequest.model_validate(rec["request"]), ActionResult.model_validate(rec["result"]))

        def fn(cur):
            if cur and cur.get("result") == rec["result"]:
                return {**cur, "audited": True}, None
            return None, None
        await st.update("actions", key, fn)

    def result_of(a: ActionRequest, status: ActionStatus, msg: str = "", decisions: list[str] | None = None, ref: str | None = None,
                  approver: str | None = None, attempts: int = 0, target: str | None = None) -> ActionResult:
        return ActionResult(action_id=a.action_id, interaction_id=a.interaction_id, tenant_id=a.tenant_id, type=a.type, status=status,
                            customer_pseudo_id=a.customer_pseudo_id, interaction_received_at=a.interaction_received_at,
                            target_system=target, external_ref=ref, message=msg[:500], policy_decisions=decisions or [], approver=approver,
                            attempts=attempts, executed_at=_now() if status == ActionStatus.EXECUTED else None)

    async def transition(key: str, allowed, change) -> dict | None:
        """Atomic compare-and-set: apply ``change(record)`` only while ``allowed(record)``.  Returns the new record or None."""
        def fn(cur):
            if cur is None or not allowed(cur):
                return None, None
            new = change(cur)
            return new, new
        return await st.update("actions", key, fn)

    async def settle(a: ActionRequest, key: str, allowed, res: ActionResult, **extra) -> ActionResult | None:
        """Persist a result through a guarded transition, then audit it.  None if someone else moved the record first."""
        def change(cur):
            kept = {k: v for k, v in cur.items() if k != "lease"}
            return {**kept, "status": res.status.value, "decisions": res.policy_decisions, "external_ref": res.external_ref,
                    "approver": res.approver, "attempts": res.attempts, "result": res.model_dump(mode="json"), "audited": False, **extra}
        if await transition(key, allowed, change) is None:
            return None
        await flush_audit(key)
        return res

    def claim_change(extra: dict | None = None):
        owner = uuid.uuid4().hex

        def change(cur):
            return {**cur, **(extra or {}), "status": ActionStatus.EXECUTING.value, "attempts": int(cur.get("attempts", 0)) + 1,
                    "lease": {"owner": owner, "until": (_now() + timedelta(seconds=s.action_lease_s)).isoformat()}}
        return owner, change

    def lease_expired(rec: dict) -> bool:
        return rec.get("status") == ActionStatus.EXECUTING.value and datetime.fromisoformat(rec["lease"]["until"]) <= _now()

    def policy_context(a: ActionRequest, spent: float, frozen: bool, open_ticket: bool = False) -> PolicyContext:
        c = a.params.get("ctx") or {}
        return PolicyContext(identity_verified=c.get("identity_verified"), injection_detected=bool(c.get("injection_detected")),
                             fraud_suspected=bool(c.get("fraud_suspected")), credits_last_30d_usd=spent,
                             existing_open_ticket_for_tower=open_ticket, kill_switch=frozen, dry_run=s.connector_mode == "dryrun",
                             review_reasons=list(c.get("review_reasons") or []))

    async def run_claimed(key: str, rec: dict, owner: str) -> ActionResult:
        """Execute an action this worker has claimed.  Hard limits are evaluated again here, at execution time."""
        a = ActionRequest.model_validate(rec["request"])
        decisions, approver, attempts = list(rec.get("decisions") or []), rec.get("approver"), rec["attempts"]
        money = a.type == ActionType.BSS_CREDIT and bool(a.amount_usd) and bool(a.customer_pseudo_id)
        tower = str(a.params["tower_id"]) if a.type == ActionType.OSS_TICKET and a.params.get("tower_id") else None

        def mine(cur):
            return cur.get("status") == ActionStatus.EXECUTING.value and cur.get("lease", {}).get("owner") == owner

        async def finish(status, msg, extra_decisions=None, ref=None, target=None) -> ActionResult:
            res = result_of(a, status, msg, extra_decisions or decisions, ref, approver, attempts, target)
            done = await settle(a, key, mine, res)
            if done is None:                          # lease lost or record erased: never overwrite the new owner's state
                log.error("execution claim lost before the result was stored", action_id=a.action_id, status=status.value)
                return result_of(a, ActionStatus.DUPLICATE, "claim lost")
            return done

        frozen = await kill_switch()
        spent = await credits_30d(a.tenant_id, a.customer_pseudo_id, exclude=a.action_id)
        verdict = evaluate(a, policy_context(a, spent, frozen), s)
        if not verdict.allowed:
            # an already-attempted action may have reached the external system, so a freeze only postpones it
            if frozen and attempts > 1:
                return await finish(ActionStatus.DEFERRED, "; ".join(verdict.reasons))
            return await finish(ActionStatus.BLOCKED_BY_POLICY, "; ".join(verdict.reasons), verdict.reasons)
        conn = router.for_action(a.type)
        if conn is None:
            return await finish(ActionStatus.FAILED, "no connector configured for action type")
        if s.connector_mode == "real" and not await is_enabled(st, a.tenant_id, conn.name, a.type):
            reason = [f"connector {conn.name} is not enabled for tenant {a.tenant_id} and {a.type.value}"]
            return await finish(ActionStatus.BLOCKED_BY_POLICY, reason[0], reason)
        if money and not await reserve_credit(a):
            reason = [f"rolling 30d credit cap ${s.credit_hard_limit_usd:.0f} would be exceeded"]
            return await finish(ActionStatus.BLOCKED_BY_POLICY, reason[0], reason)
        if tower:
            def hold(cur):
                if cur and cur.get("action_id") != a.action_id:
                    return None, False
                return {"ref": (cur or {}).get("ref"), "action_id": a.action_id}, True
            if not await st.update("open_tickets", tkey(a.tenant_id, tower), hold, ttl=6 * 3600):
                reason = ["duplicate: open incident already exists for this cell site"]
                return await finish(ActionStatus.BLOCKED_BY_POLICY, reason[0], reason)
        try:
            r = await conn.execute(a)
        except Exception as e:                         # outcome unknown: keep the reservation, retry with the same key
            log.error("connector raised", action_id=a.action_id, error=type(e).__name__)
            r = ConnectorResult(False, None, type(e).__name__, retryable=True, target=conn.name)
        target = r.target or conn.name
        if r.ok:
            if money:
                await settle_credit(a, spent=True)
                _usd.inc(float(a.amount_usd))
            if tower:
                await st.put("open_tickets", tkey(a.tenant_id, tower), {"ref": r.external_ref, "action_id": a.action_id}, ttl=6 * 3600)
            return await finish(ActionStatus.EXECUTED, r.message, ref=r.external_ref, target=target)
        if r.retryable and attempts < MAX_ATTEMPTS:
            return await finish(ActionStatus.DEFERRED, r.message, target=target)
        if r.retryable and not conn.idempotent or r.retryable and money:
            return await finish(ActionStatus.NEEDS_REVIEW, f"outcome unknown after {attempts} attempts: {r.message}", target=target)
        if not r.retryable:                            # definitely refused: free what was held
            if money:
                await settle_credit(a, spent=False)
            if tower:
                await st.delete("open_tickets", tkey(a.tenant_id, tower))
        return await finish(ActionStatus.FAILED, r.message, target=target)

    async def decide_proposed(key: str, a: ActionRequest) -> ActionResult:
        """First policy decision for a PROPOSED record; safe to run concurrently."""
        tower = a.params.get("tower_id")
        held = await st.get("open_tickets", tkey(a.tenant_id, str(tower))) if tower else None
        d = evaluate(a, policy_context(a, await credits_30d(a.tenant_id, a.customer_pseudo_id, exclude=a.action_id), await kill_switch(),
                                       bool(held and held.get("action_id") != a.action_id)), s)

        def proposed(cur):
            return cur.get("status") == ActionStatus.PROPOSED.value
        duplicate = result_of(a, ActionStatus.DUPLICATE, "already decided")
        if not d.allowed:
            return await settle(a, key, proposed, result_of(a, ActionStatus.BLOCKED_BY_POLICY, "; ".join(d.reasons), d.reasons)) or duplicate
        if d.requires_approval:
            res = result_of(a, ActionStatus.PENDING_APPROVAL, "awaiting human approval", d.reasons)
            return await settle(a, key, proposed, res) or duplicate
        owner, change = claim_change({"decisions": d.reasons})
        rec = await transition(key, proposed, change)
        return await run_claimed(key, rec, owner) if rec else duplicate

    async def handle(a: ActionRequest) -> ActionResult:
        key = tkey(a.tenant_id, a.action_id)
        first = await st.put_if_absent("actions", key, {"request": a.model_dump(mode="json"), "status": ActionStatus.PROPOSED.value,
                                                        "attempts": 0, "created_at": _now().isoformat()})
        if not first:
            existing = await st.get("actions", key) or {}
            if existing.get("status") != ActionStatus.PROPOSED.value:      # PROPOSED = an earlier delivery died before deciding
                await flush_audit(key)
                return result_of(a, ActionStatus.DUPLICATE, f"already {existing.get('status')}")
        return await decide_proposed(key, a)

    async def on_proposed(ev: EventEnvelope) -> None:
        try:
            a = ActionRequest.model_validate(ev.payload)
        except Exception as e:
            raise PermanentError(f"invalid action: {type(e).__name__}") from e
        if await erasure.is_erased(st, a.tenant_id, a.customer_pseudo_id, a.interaction_id,
                                   a.interaction_received_at or ev.occurred_at):
            return
        await handle(a)

    handler = add_push_consumer(app, "/pubsub/actions", on_proposed, dedupe=False)      # the action record de-duplicates

    # ---- subject erasure ------------------------------------------------------------------------------------------
    async def erase_subject(tenant: str, pid: str, rid: str, requested_at: str) -> dict:
        subject = erasure.subject_hash(tenant, pid)
        found, external = [], []
        async for key, d in st.scan("actions", tkey(tenant, "")):
            if (d.get("request") or {}).get("customer_pseudo_id") == pid or d.get("erased_subject") == subject:
                found.append((key, d))
        if any(d.get("status") == ActionStatus.EXECUTING.value and not lease_expired(d) for _, d in found):
            raise RuntimeError("an action of this subject is executing; retry later")
        interactions = sorted({d["request"]["interaction_id"] for _, d in found if "request" in d})
        await erasure.tombstone(st, tenant, pid, requested_at, interactions)
        for key, d in found:
            aid = key.split(":", 1)[1]
            if "request" in d:
                ref = d.get("external_ref")
                stub = {"status": "ERASED", "erased_subject": subject, "external": {"action_id": aid, "type": d["request"]["type"], "external_ref": ref}
                        if ref else None}
                alias = "erased-" + hashlib.sha256(f"{rid}|{aid}".encode()).hexdigest()[:24]
                audit_prm = {"tenant": tenant, "aid": aid, "alias": alias}
                # keep the financial / action evidence, cut every link to the person and every free-text field
                await wh.execute(f"UPDATE {wh.t('actions_audit')} SET action_id = {wh.p('alias')}, interaction_id = {wh.p('alias')}, "
                                 f"params_json = NULL, message = NULL, policy_decisions = NULL, external_ref = NULL "
                                 f"WHERE tenant_id = {wh.p('tenant')} AND action_id = {wh.p('aid')}", audit_prm)
                await st.put("actions", key, stub)          # last: until it succeeds a retry still finds the record
                d = stub
            if d.get("external"):
                external.append(d["external"])
        for iid in interactions:
            left = await wh.query(f"SELECT COUNT(*) AS n FROM {wh.t('actions_audit')} WHERE tenant_id = {wh.p('tenant')} "
                                  f"AND interaction_id = {wh.p('iid')}", {"tenant": tenant, "iid": iid})
            if left[0]["n"]:
                raise RuntimeError("identifiable audit rows remain")
        return {"deidentified": {"actions": len(found)}, "external": external}

    erase_handler = add_push_consumer(app, "/pubsub/erasure", erasure.participant("action-broker", lambda: app.state.bus, erase_subject))

    # ---- human approval API ---------------------------------------------------------------------------------------
    @app.get("/v1/approvals")
    async def pending(request: Request, p: Principal = Depends(require("approver", "service"))):
        tenant = require_tenant(p, request)
        out = []
        async for _, d in st.scan("actions", tkey(tenant, "")):
            if d.get("status") == ActionStatus.PENDING_APPROVAL.value:
                r = d["request"]
                out.append({"action_id": r["action_id"], "type": r["type"], "amount_usd": r.get("amount_usd"), "rationale": r.get("rationale"),
                            "evidence": r.get("evidence"), "risk": r.get("risk"), "reasons": d.get("decisions")})
                if len(out) >= 1000:
                    break
        return out

    @app.post("/v1/approvals/{action_id}", response_model=ActionResult)
    async def decide(action_id: str, body: ApprovalDecision, request: Request, p: Principal = Depends(require("approver", "service"))):
        tenant = require_tenant(p, request)
        key = tkey(tenant, action_id)
        # the gateway (a platform service) forwards the human it authenticated; anyone calling directly is the approver
        forwarded = p.tenant == "*" and "service" in p.roles
        approver = body.approver if forwarded else p.subject
        missing = HTTPException(404, "no pending action with that id")
        rec = await st.get("actions", key)
        if rec is None or "request" not in rec:
            raise missing
        a = ActionRequest.model_validate(rec["request"])
        if a.tenant_id != tenant:                    # defence in depth against a mis-keyed record
            raise missing
        approval = {"approved": body.approved, "by": approver, "at": _now().isoformat()}

        def waiting(cur):
            return cur.get("status") == ActionStatus.PENDING_APPROVAL.value
        if body.approved:
            decisions = list(rec.get("decisions") or []) + [f"approved by {approver}: {body.comment}"]
            owner, change = claim_change({"approval": approval, "approver": approver, "decisions": decisions})
            claimed = await transition(key, waiting, change)
            if claimed:
                return await run_claimed(key, claimed, owner)
        else:
            res = result_of(a, ActionStatus.REJECTED, body.comment or "rejected", rec.get("decisions"), approver=approver)
            if await settle(a, key, waiting, res, approval=approval):
                return res
        # someone decided first: the same decision gets the one existing outcome, the opposite decision a conflict
        rec = await st.get("actions", key) or {}
        if "approval" not in rec:
            raise missing
        if rec["approval"]["approved"] != body.approved:
            raise HTTPException(409, "action was already decided differently")
        await flush_audit(key)
        if rec.get("status") != ActionStatus.EXECUTING.value and rec.get("result"):
            return ActionResult.model_validate(rec["result"])
        return result_of(a, ActionStatus.EXECUTING, "execution in progress", rec.get("decisions"), approver=rec["approval"]["by"],
                         attempts=rec.get("attempts", 0))

    @app.post("/v1/reconcile")
    async def reconcile(request: Request, p: Principal = Depends(require("service", "admin"))):
        """Cloud Scheduler: retry DEFERRED actions, recover abandoned claims and undecided proposals, repair missing audit rows.

        A platform identity that names no tenant sweeps all of them; anyone else only their own.  Each action runs as its own tenant.
        """
        tenant = effective_tenant(p, request)
        n = ok = review = 0
        stale = (_now() - timedelta(seconds=s.action_lease_s)).isoformat()
        async for key, d in st.scan("actions", tkey(tenant, "") if tenant else ""):
            if "request" not in d:
                continue
            await flush_audit(key)
            status = d.get("status")
            if status == ActionStatus.PROPOSED.value and d.get("created_at", "") <= stale:
                n += 1
                res = await decide_proposed(key, ActionRequest.model_validate(d["request"]))
            elif status == ActionStatus.DEFERRED.value or lease_expired(d):
                abandoned = status == ActionStatus.EXECUTING.value
                a = ActionRequest.model_validate(d["request"])
                conn = router.for_action(a.type)

                def still(cur, status=status):
                    return cur.get("status") == status and (status != ActionStatus.EXECUTING.value or lease_expired(cur))
                if abandoned and (conn is None or not conn.idempotent or d["attempts"] >= MAX_ATTEMPTS):
                    res = result_of(a, ActionStatus.NEEDS_REVIEW, "execution claim abandoned: check the external system", d.get("decisions"),
                                    approver=d.get("approver"), attempts=d["attempts"])
                    review += await settle(a, key, still, res) is not None
                    continue
                owner, change = claim_change()
                claimed = await transition(key, still, change)
                if not claimed:
                    continue
                n += 1
                res = await run_claimed(key, claimed, owner)
            else:
                continue
            ok += res.status == ActionStatus.EXECUTED
        return {"retried": n, "executed": ok, "needs_review": review}

    @app.post("/v1/actions/{action_id}/resolve", response_model=ActionResult)
    async def resolve(action_id: str, body: Resolution, request: Request, p: Principal = Depends(require("admin"))):
        """An operator records what the external system shows for a NEEDS_REVIEW action."""
        tenant = require_tenant(p, request)
        key = tkey(tenant, action_id)
        rec = await st.get("actions", key)
        if not rec or rec.get("status") != ActionStatus.NEEDS_REVIEW.value:
            raise HTTPException(404, "no action awaiting review with that id")
        a = ActionRequest.model_validate(rec["request"])
        res = result_of(a, ActionStatus.EXECUTED if body.executed else ActionStatus.FAILED, f"resolved by {p.subject}: {body.note}",
                        rec.get("decisions"), body.external_ref, rec.get("approver"), rec.get("attempts", 0))
        res.attempts += 1                                   # a new audit transition
        if not await settle(a, key, lambda cur: cur.get("status") == ActionStatus.NEEDS_REVIEW.value, res):
            raise HTTPException(409, "action was resolved concurrently")
        if a.type == ActionType.BSS_CREDIT and a.customer_pseudo_id:
            await settle_credit(a, spent=body.executed)
        return res

    def connector_named(name: str):
        c = next((c for c in router.connectors if c.name == name), None)
        if c is None:
            raise HTTPException(404, f"connector {name} is not configured")
        return c

    @app.post("/v1/connectors/enable")
    async def connector_enable(body: EnableConnector, request: Request, p: Principal = Depends(require("admin"))):
        tenant = require_tenant(p, request)
        problems = await enablement.enable(st, tenant, connector_named(body.connector), body.action_types, s, p.subject, body.evidence)
        log.warning("connector enablement", connector=body.connector, tenant=tenant, by=p.subject, denied=bool(problems))
        if problems:
            raise HTTPException(422, {"enabled": False, "problems": problems})
        return {"enabled": True, "connector": body.connector, "action_types": [t.value for t in body.action_types]}

    @app.post("/v1/connectors/disable")
    async def connector_disable(body: DisableConnector, request: Request, p: Principal = Depends(require("admin"))):
        tenant = require_tenant(p, request)
        await enablement.disable(st, tenant, body.connector, body.action_types, p.subject, body.reason)
        log.warning("connector disabled", connector=body.connector, tenant=tenant, by=p.subject)
        return {"enabled": False}

    @app.get("/v1/connectors")
    async def connector_status(request: Request, p: Principal = Depends(require("admin", "service"))):
        tenant = require_tenant(p, request)
        out = []
        for c in router.connectors:
            on = [t.value for t in ActionType if c.supports(t) and await is_enabled(st, tenant, c.name, t)]
            out.append({"connector": c.name, "mode": s.connector_mode, "certified": c.name in csv_list(s.certified_connectors),
                        "idempotent": c.idempotent, "enabled_action_types": on})
        return out

    @app.post("/admin/kill-switch")
    async def set_kill(k: KillSwitch, p: Principal = Depends(require("admin"))):
        require_platform(p)                          # the switch freezes every tenant
        await st.put("flags", "kill_switch", {"enabled": k.enabled, "reason": k.reason, "by": p.subject, "ts": datetime.now(UTC).isoformat()})
        log.warning("kill switch changed", enabled=k.enabled, by=p.subject, reason=k.reason)
        return {"enabled": k.enabled}

    app.state.handle = handle
    return Service("action-broker", app, {TOPIC_ACTIONS_PROPOSED: handler, TOPIC_ERASURE: erase_handler}, state={"handle": handle, "warehouse": wh})


def create():
    return build().app
