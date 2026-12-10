"""Analytics service: lands every stage into the warehouse (BigQuery in prod) and serves the insight APIs.

All SQL here is dialect-portable (SQLite for local/tests, BigQuery in GCP) through the warehouse helper methods.
Business KPIs are computed from facts, never from LLM text.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Depends, HTTPException, Query, Request

from convoiq import erasure
from convoiq.config import Settings, get_settings
from convoiq.contracts import TOPIC_ACTIONS_RESULT, TOPIC_ANALYZED, TOPIC_ENRICHED, TOPIC_INCIDENTS, Analysis, EnrichedInteraction, EventEnvelope
from convoiq.contracts.events import TOPIC_ERASURE
from convoiq.logging import get_logger
from convoiq.platform.auth import Principal, require, require_tenant
from convoiq.platform.bus import PermanentError
from convoiq.platform.service import add_push_consumer, create_app
from convoiq.platform.warehouse import Warehouse, make_warehouse
from convoiq.services.common import Service
from convoiq.tenancy import tkey

log = get_logger("convoiq.analytics")


def _now() -> datetime:
    return datetime.now(UTC)


STAGE_RANK = {"enriched": 1, "analyzed": 2}


async def set_stage(st, tenant: str, iid: str, stage: str, **extra: Any) -> None:
    """Monotonic status (events can arrive out of order): never move a later stage back to an earlier one."""
    key = tkey(tenant, iid)
    cur = await st.get("status", key) or {}
    if STAGE_RANK.get(cur.get("stage"), 0) > STAGE_RANK.get(stage, 0):
        return
    await st.put("status", key, {**cur, "stage": stage, "at": _now().isoformat(), **extra}, ttl=90 * 86400)


def interaction_row(e: EnrichedInteraction) -> dict[str, Any]:
    top = e.root_causes[0] if e.root_causes else None
    return {"interaction_id": e.interaction_id, "tenant_id": e.tenant_id, "customer_pseudo_id": e.customer_pseudo_id, "channel": e.channel.value,
            "started_at": e.meta.started_at, "ingested_at": _now(), "issue_type": e.issue.issue_type, "issue_confidence": e.issue.confidence,
            "tier": e.tier.value, "sentiment_mean": e.sentiment.mean, "sentiment_delta": e.sentiment.delta,
            "frustration_index": e.sentiment.frustration_index, "sarcasm_score": e.sentiment.sarcasm_score, "resolution_risk": e.resolution_risk,
            "churn_signal_score": e.churn.score, "competitors": ",".join(e.churn.competitor_mentions) or None, "cell_tower_id": e.meta.cell_tower_id,
            "region": e.meta.region, "plan": e.meta.plan, "n_turns": len(e.turns), "injection_score": e.injection_score,
            "top_root_cause": top.tag if top else None, "top_root_cause_prob": top.prob if top else None,
            "language": "code-switched" if e.language.get("code_switched") else "en", "agent_id": e.meta.agent_id,
            "model_versions": json.dumps(e.model_versions), "enrich_latency_ms": e.latency_ms}


def insight_rows(a: Analysis, agent_id: str | None) -> dict[str, list[dict]]:
    now = _now()
    d, c, comp, qa = a.diagnosis, a.churn, a.compliance, a.qa
    insight = {"interaction_id": a.interaction_id, "tenant_id": a.tenant_id, "customer_pseudo_id": a.customer_pseudo_id, "created_at": now,
               "mode": a.mode.value, "tier": a.tier.value, "issue_type": a.issue_type, "summary": a.summary,
               "primary_root_cause": d.primary_tag if d else None, "owner_domain": d.owner_domain if d else None,
               "diagnosis_confidence": d.confidence if d else None, "compliance_score": comp.score if comp else None,
               "n_violations": len(comp.violations) if comp else 0, "churn_risk": c.risk_score if c else None, "churn_band": c.band if c else None,
               "value_at_risk_usd": c.expected_value_at_risk_usd if c else None,
               "est_value_usd": a.value_estimate.get("retention_expected_value_usd"), "faithfulness": a.faithfulness, "degraded": a.degraded,
               "blocked": a.guardrail.blocked, "n_actions": len(a.proposed_actions), "latency_ms": a.latency_ms,
               "llm_calls": a.llm.get("calls"), "llm_cost_usd": a.llm.get("cost_usd"), "analysis_json": a.model_dump_json()}
    viol = [{"interaction_id": a.interaction_id, "tenant_id": a.tenant_id, "created_at": now, "rule_id": v.rule_id, "severity": v.severity.value,
             "systemic": v.systemic, "turn_ids": ",".join(map(str, v.turn_ids)), "agent_id": agent_id, "explanation": v.explanation}
            for v in (comp.violations if comp else [])]
    qa_rows = [{"interaction_id": a.interaction_id, "tenant_id": a.tenant_id, "created_at": now, "agent_id": agent_id, "n_tool_calls": qa.n_tool_calls,
                "n_errors": qa.n_errors, "redundant_calls": qa.redundant_calls, "efficiency": qa.efficiency, "policy_flags": ",".join(qa.policy_flags),
                "compliance_score": comp.score if comp else None}] if qa else []
    return {"insights_fact": [insight], "compliance_violations_fact": viol, "agent_qa_fact": qa_rows}


def build(settings: Settings | None = None, *, bus=None, store=None, warehouse: Warehouse | None = None) -> Service:
    s = settings or get_settings()
    app = create_app("analytics", "Warehouse landing + insight APIs", s, bus=bus, store=store)
    wh = warehouse or make_warehouse(s)
    st = app.state.store
    app.state.warehouse = wh

    async def on_enriched(ev: EventEnvelope) -> None:
        try:
            e = EnrichedInteraction.model_validate(ev.payload)
        except Exception as ex:
            raise PermanentError(f"invalid enriched: {type(ex).__name__}") from ex
        if await erasure.is_erased(st, e.tenant_id, e.customer_pseudo_id, e.interaction_id, e.received_at or ev.occurred_at):
            return
        await wh.insert("interactions_fact", [interaction_row(e)])
        await st.put("agent_ids", tkey(e.tenant_id, e.interaction_id), {"agent_id": e.meta.agent_id}, ttl=86400)
        await set_stage(st, e.tenant_id, e.interaction_id, "enriched", tier=e.tier.value)

    async def on_analyzed(ev: EventEnvelope) -> None:
        try:
            a = Analysis.model_validate(ev.payload)
        except Exception as ex:
            raise PermanentError(f"invalid analysis: {type(ex).__name__}") from ex
        if await erasure.is_erased(st, a.tenant_id, a.customer_pseudo_id, a.interaction_id, a.interaction_received_at or ev.occurred_at):
            return
        meta = await st.get("agent_ids", tkey(a.tenant_id, a.interaction_id)) or {}
        for table, rows in insight_rows(a, meta.get("agent_id")).items():
            await wh.insert(table, rows)
        await st.put("analysis", tkey(a.tenant_id, a.interaction_id), json.loads(a.model_dump_json()), ttl=90 * 86400)
        await set_stage(st, a.tenant_id, a.interaction_id, "analyzed", mode=a.mode.value, n_actions=len(a.proposed_actions))

    async def on_result(ev: EventEnvelope) -> None:
        p = ev.payload
        if await erasure.is_erased(st, p["tenant_id"], p.get("customer_pseudo_id"), p.get("interaction_id"),
                                   p.get("interaction_received_at") or ev.occurred_at):
            return
        key = tkey(p["tenant_id"], p.get("interaction_id", ""))
        stt = await st.get("status", key) or {"stage": "analyzed"}
        acts = stt.get("actions", {})
        acts[p["action_id"]] = {"type": p.get("type"), "status": p.get("status")}
        stt.update(actions=acts, at=_now().isoformat())
        if p.get("interaction_id"):
            await st.put("status", key, stt, ttl=90 * 86400)

    async def on_incident(ev: EventEnvelope) -> None:
        p = ev.payload
        row = {k: p.get(k) for k in ("incident_id", "tenant_id", "detected_at", "cell_tower_id", "region", "issue_type", "window_start", "window_end",
                                     "n_interactions", "expected_rate", "observed_rate", "zscore", "status", "ticket_ref")}
        await wh.insert("network_incidents_fact", [row])

    subject_tables = ("compliance_violations_fact", "agent_qa_fact", "insights_fact", "interactions_fact")    # children first

    async def erase_subject(tenant: str, pid: str, rid: str, requested_at: str) -> dict:
        prm = {"tenant": tenant, "pid": pid}
        mine = f"tenant_id = {wh.p('tenant')} AND customer_pseudo_id = {wh.p('pid')}"
        work = tkey(tenant, rid)
        ids = set((await st.get("erasure_work", work) or {}).get("interaction_ids", []))
        for table in ("interactions_fact", "insights_fact"):
            ids |= {r["interaction_id"] for r in await wh.query(f"SELECT interaction_id FROM {wh.t(table)} WHERE {mine}", prm)}
        async for _, doc in st.scan("analysis", tkey(tenant, "")):
            if doc.get("customer_pseudo_id") == pid:
                ids.add(doc["interaction_id"])
        ordered = sorted(ids)
        # persist the resolved ids BEFORE deleting: a retry after a partial failure must still know what to remove
        await st.put("erasure_work", work, {"interaction_ids": ordered})
        await erasure.tombstone(st, tenant, pid, requested_at, ordered)
        for iid in ordered:
            for coll in ("status", "analysis", "agent_ids"):
                await st.delete(coll, tkey(tenant, iid))
        rows = 0
        for k in range(0, len(ordered), 500):
            chunk = ordered[k:k + 500]
            names = {f"i{n}": v for n, v in enumerate(chunk)}
            where_ids = f"tenant_id = {wh.p('tenant')} AND interaction_id IN ({', '.join(wh.p(n) for n in names)})"
            for table in subject_tables:
                rows += await wh.execute(f"DELETE FROM {wh.t(table)} WHERE {where_ids}", {"tenant": tenant, **names})
            for table in subject_tables:                                               # verify
                left = await wh.query(f"SELECT COUNT(*) AS n FROM {wh.t(table)} WHERE {where_ids}", {"tenant": tenant, **names})
                if left[0]["n"]:
                    raise RuntimeError(f"rows remain in {table}")
        for table in ("interactions_fact", "insights_fact"):
            if (await wh.query(f"SELECT COUNT(*) AS n FROM {wh.t(table)} WHERE {mine}", prm))[0]["n"]:
                raise RuntimeError(f"subject rows remain in {table}")
        await st.delete("erasure_work", work)
        return {"deleted": {"warehouse_rows": rows, "interactions": len(ordered)}}

    erase_handler = add_push_consumer(app, "/pubsub/erasure", erasure.participant("analytics", lambda: app.state.bus, erase_subject))

    subs = {TOPIC_ERASURE: erase_handler,
            TOPIC_ENRICHED: add_push_consumer(app, "/pubsub/enriched", on_enriched),
            TOPIC_ANALYZED: add_push_consumer(app, "/pubsub/analyzed", on_analyzed),
            TOPIC_ACTIONS_RESULT: add_push_consumer(app, "/pubsub/actions-result", on_result),
            TOPIC_INCIDENTS: add_push_consumer(app, "/pubsub/incidents", on_incident)}

    async def ready() -> bool:
        await wh.query(f"SELECT 1 AS ok FROM {wh.t('interactions_fact')} LIMIT 1")
        return True
    app.state.ready_checks["warehouse"] = ready

    def scope(request: Request, p: Principal = Depends(require("analyst", "service"))) -> str:
        """The one tenant an insight query may see (``?tenant=`` is checked against the identity, never trusted)."""
        asked = set(request.query_params.getlist("tenant") + request.query_params.getlist("tenant_id"))
        if len(asked) > 1:
            raise HTTPException(403, "conflicting tenant identifiers")
        return require_tenant(p, request, asked.pop() if asked else None)

    T = Depends(scope)

    def since(days: int, tenant: str) -> dict[str, str]:
        return {"since": (_now() - timedelta(days=days)).isoformat(), "tenant": tenant}

    def where(time_col: str, alias: str = "") -> str:
        """Every insight query starts with this clause: tenant first, then the time window."""
        pre = f"{alias}." if alias else ""
        return f"WHERE {pre}tenant_id = {wh.p('tenant')} AND {pre}{time_col} >= {wh.ts('since')}"

    @app.get("/v1/insights/summary")
    async def summary(days: int = Query(7, ge=1, le=90), tenant: str = T):
        prm = since(days, tenant)
        inter = (await wh.query(
            f"SELECT COUNT(*) AS interactions, AVG(frustration_index) AS avg_frustration, AVG(resolution_risk) AS avg_resolution_risk, "
            f"SUM(CASE WHEN tier = 'TIER2_FAST' THEN 1 ELSE 0 END) AS tier2 FROM {wh.t('interactions_fact')} {where('ingested_at')}", prm))[0]
        ins = (await wh.query(
            f"SELECT COUNT(*) AS analysed, AVG(compliance_score) AS avg_compliance, SUM(n_violations) AS violations, "
            f"SUM(CASE WHEN churn_band = 'HIGH' THEN 1 ELSE 0 END) AS high_churn, SUM(value_at_risk_usd) AS value_at_risk_usd, "
            f"SUM(est_value_usd) AS retention_ev_usd, AVG(faithfulness) AS avg_faithfulness, SUM(CASE WHEN degraded THEN 1 ELSE 0 END) AS degraded, "
            f"SUM(CASE WHEN blocked THEN 1 ELSE 0 END) AS quarantined, SUM(llm_cost_usd) AS llm_cost_usd, AVG(latency_ms) AS avg_latency_ms "
            f"FROM {wh.t('insights_fact')} {where('created_at')}", prm))[0]
        actions = await wh.query(
            f"SELECT type, status, COUNT(*) AS n, SUM(amount_usd) AS usd FROM {wh.t('actions_audit')} "
            f"{where('ts')} GROUP BY type, status ORDER BY n DESC", prm)
        return {"window_days": days, "interactions": inter, "insights": ins, "actions": actions}

    @app.get("/v1/insights/issues")
    async def issues(days: int = Query(7, ge=1, le=90), tenant: str = T):
        return await wh.query(
            f"SELECT {wh.day_bucket('ingested_at')} AS day, issue_type, COUNT(*) AS n FROM {wh.t('interactions_fact')} "
            f"{where('ingested_at')} GROUP BY day, issue_type ORDER BY day, n DESC", since(days, tenant))

    @app.get("/v1/insights/root-causes")
    async def root_causes(days: int = Query(7, ge=1, le=90), tenant: str = T):
        return await wh.query(
            f"SELECT primary_root_cause, owner_domain, COUNT(*) AS n, AVG(diagnosis_confidence) AS avg_confidence "
            f"FROM {wh.t('insights_fact')} {where('created_at')} AND primary_root_cause IS NOT NULL "
            f"GROUP BY primary_root_cause, owner_domain ORDER BY n DESC LIMIT 25", since(days, tenant))

    @app.get("/v1/insights/churn")
    async def churn(days: int = Query(7, ge=1, le=90), tenant: str = T):
        return await wh.query(
            f"SELECT f.competitors AS competitor, COUNT(*) AS n, AVG(i.churn_risk) AS avg_risk, SUM(i.value_at_risk_usd) AS value_at_risk_usd "
            f"FROM {wh.t('interactions_fact')} f JOIN {wh.t('insights_fact')} i "
            f"ON f.interaction_id = i.interaction_id AND f.tenant_id = i.tenant_id "
            f"{where('created_at', 'i')} AND i.churn_band IN ('HIGH', 'MEDIUM') "
            f"GROUP BY f.competitors ORDER BY value_at_risk_usd DESC LIMIT 20", since(days, tenant))

    @app.get("/v1/insights/compliance")
    async def compliance(days: int = Query(7, ge=1, le=90), tenant: str = T):
        return await wh.query(
            f"SELECT rule_id, severity, systemic, COUNT(*) AS n FROM {wh.t('compliance_violations_fact')} "
            f"{where('created_at')} GROUP BY rule_id, severity, systemic ORDER BY n DESC", since(days, tenant))

    @app.get("/v1/insights/agents")
    async def agents(days: int = Query(7, ge=1, le=90), min_n: int = Query(5, ge=1), tenant: str = T):
        # pseudonymous CSR ids; systemic (tooling) violations are already excluded from compliance_score - coaching, not punishment
        return await wh.query(
            f"SELECT agent_id, COUNT(*) AS n, AVG(compliance_score) AS avg_compliance, AVG(efficiency) AS avg_efficiency, SUM(n_errors) AS tool_errors "
            f"FROM {wh.t('agent_qa_fact')} {where('created_at')} AND agent_id IS NOT NULL "
            f"GROUP BY agent_id HAVING COUNT(*) >= {min_n} ORDER BY avg_compliance ASC LIMIT 25", since(days, tenant))

    @app.get("/v1/insights/towers")
    async def towers(days: int = Query(1, ge=1, le=30), tenant: str = T):
        return await wh.query(
            f"SELECT cell_tower_id, region, COUNT(*) AS n FROM {wh.t('interactions_fact')} {where('ingested_at')} "
            f"AND issue_type IN ('NO_SERVICE', 'MOBILE_DATA') AND cell_tower_id IS NOT NULL GROUP BY cell_tower_id, region ORDER BY n DESC LIMIT 15",
            since(days, tenant))

    @app.get("/v1/insights/incidents")
    async def incidents(days: int = Query(7, ge=1, le=90), tenant: str = T):
        return await wh.query(
            f"SELECT * FROM {wh.t('network_incidents_fact')} {where('detected_at')} ORDER BY detected_at DESC LIMIT 50", since(days, tenant))

    @app.get("/v1/interactions/{iid}")
    async def interaction(iid: str, request: Request, p: Principal = Depends(require("analyst", "ingest", "service"))):
        key = tkey(require_tenant(p, request), iid)
        status = await st.get("status", key)
        if status is None:
            raise HTTPException(404, "unknown interaction")
        return {"interaction_id": iid, "status": status, "analysis": await st.get("analysis", key)}

    return Service("analytics", app, subs, state={"warehouse": wh})


def create():
    return build().app
