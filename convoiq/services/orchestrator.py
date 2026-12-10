"""Orchestrator service: multi-agent analysis of enriched interactions -> insights + *proposed* actions."""
from __future__ import annotations

from datetime import UTC, datetime

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel

from convoiq import erasure
from convoiq.agents import AgentDeps, Orchestrator
from convoiq.agents.tools import HttpTelecomTools, TelecomContext
from convoiq.config import Settings, get_settings
from convoiq.contracts import TOPIC_ACTIONS_PROPOSED, TOPIC_ANALYZED, TOPIC_ENRICHED, Analysis, EnrichedInteraction, EventEnvelope
from convoiq.contracts.events import TOPIC_ERASURE
from convoiq.hitl import COLL as HITL_COLL
from convoiq.hitl import HitlQueue, review_reasons
from convoiq.logging import get_logger
from convoiq.models.bundle import ModelBundle
from convoiq.platform.auth import Principal, require, require_tenant
from convoiq.platform.bus import PermanentError
from convoiq.platform.service import add_push_consumer, create_app
from convoiq.services.common import Service, TokenProvider, make_event
from convoiq.tenancy import tkey

log = get_logger("convoiq.orchestrator.svc")


class Verdict(BaseModel):
    root_cause_correct: bool | None = None
    compliance_correct: bool | None = None
    comment: str = ""


class AnalyzeRequest(BaseModel):
    interaction: EnrichedInteraction
    publish: bool = False


def build(settings: Settings | None = None, *, bus=None, store=None, bundle: ModelBundle | None = None,
          tools: TelecomContext | None = None, llm=None) -> Service:
    s = settings or get_settings()
    app = create_app("orchestrator", "Multi-agent analysis and action planning", s, bus=bus, store=store)
    bundle = bundle or ModelBundle.load(s)
    if tools is None:
        tools = HttpTelecomTools(s.telecom_sim_url, s, token_provider=TokenProvider(s, s.telecom_sim_url))
    deps = AgentDeps.build(s, bundle, tools, llm)
    store_ = app.state.store

    async def budget_ok() -> bool:
        d = await store_.get("llm_budget", datetime.now(UTC).strftime("%Y-%m-%d")) or {"usd": 0.0}
        return d["usd"] < s.llm_daily_budget_usd

    async def on_cost(c: float) -> None:       # soft cap (non-atomic); hard cap = Vertex quota + billing alert
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        d = await store_.get("llm_budget", day) or {"usd": 0.0}
        d["usd"] = d["usd"] + c
        await store_.put("llm_budget", day, d, ttl=3 * 86400)

    deps.budget_ok, deps.on_cost = budget_ok, on_cost
    orch = Orchestrator(deps)
    hitl = HitlQueue(store_)
    app.state.orchestrator, app.state.hitl = orch, hitl

    async def ready() -> bool:
        return bundle.issue is not None
    app.state.ready_checks["models"] = ready

    async def run(enr: EnrichedInteraction, trace_id: str | None = None, publish: bool = True) -> Analysis:
        a = await orch.analyze(enr)
        reasons = review_reasons(a, s.hitl_sample_rate)
        if reasons:
            await hitl.enqueue(a, reasons)
        if publish:
            bus_ = app.state.bus
            await bus_.publish(TOPIC_ANALYZED, make_event("interaction.analyzed", a.model_dump(mode="json"), "orchestrator",
                                                          ordering_key=a.customer_pseudo_id, trace_id=trace_id))
            for act in a.proposed_actions:
                await bus_.publish(TOPIC_ACTIONS_PROPOSED, make_event("action.proposed", act.model_dump(mode="json"), "orchestrator",
                                                                      ordering_key=a.customer_pseudo_id, trace_id=trace_id))
        return a

    async def on_enriched(ev: EventEnvelope) -> None:
        try:
            enr = EnrichedInteraction.model_validate(ev.payload)
        except Exception as e:
            raise PermanentError(f"invalid enriched interaction: {type(e).__name__}") from e
        if await erasure.is_erased(store_, enr.tenant_id, enr.customer_pseudo_id, enr.interaction_id, enr.received_at or ev.occurred_at):
            return
        await run(enr, ev.trace_id)

    handler = add_push_consumer(app, "/pubsub/enriched", on_enriched)

    async def erase_subject(tenant: str, pid: str, rid: str, requested_at: str) -> dict:
        found = [(k, d) async for k, d in store_.scan(HITL_COLL, tkey(tenant, "")) if d.get("customer_pseudo_id") == pid]
        await erasure.tombstone(store_, tenant, pid, requested_at, [d["interaction_id"] for _, d in found])
        for key, _ in found:
            await store_.delete(HITL_COLL, key)
        return {"deleted": {"reviews": len(found)}}

    erase_handler = add_push_consumer(app, "/pubsub/erasure", erasure.participant("orchestrator", lambda: app.state.bus, erase_subject))

    @app.post("/v1/analyze", response_model=Analysis)
    async def analyze(req: AnalyzeRequest, request: Request, p: Principal = Depends(require("ingest", "service", "analyst"))):
        require_tenant(p, request, req.interaction.tenant_id)
        return await run(req.interaction, publish=req.publish)

    @app.get("/v1/hitl/pending")
    async def pending(request: Request, p: Principal = Depends(require("analyst", "approver"))):
        return await hitl.pending(require_tenant(p, request))

    @app.post("/v1/hitl/{review_id}")
    async def review(review_id: str, v: Verdict, request: Request, p: Principal = Depends(require("analyst", "approver"))):
        doc = await hitl.resolve(require_tenant(p, request), review_id, p.subject, v.model_dump())
        if doc is None:
            raise HTTPException(404, "review not found or already resolved")
        return doc

    @app.get("/v1/hitl/stats")
    async def stats(request: Request, p: Principal = Depends(require("analyst", "approver"))):
        return await hitl.stats(require_tenant(p, request))

    return Service("orchestrator", app, {TOPIC_ENRICHED: handler, TOPIC_ERASURE: erase_handler}, state={"orch": orch, "run": run, "deps": deps})


def create():
    return build().app
