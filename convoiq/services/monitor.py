"""Monitor service: streaming outage detection + drift reports.

Single-instance by design (max_instance_count=1 in Terraform): per-tower sliding windows live in memory and are rebuilt
from the warehouse on cold start.  Scale-out would shard by tower id via Pub/Sub ordering keys (docs/adr/005-monitor-single-instance.md).
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import numpy as np
from fastapi import Depends, Request

from convoiq.anomaly import OutageDetector
from convoiq.config import Settings, get_settings
from convoiq.contracts import (ActionRequest, ActionType, EnrichedInteraction, EventEnvelope, Severity, TOPIC_ACTIONS_PROPOSED, TOPIC_ENRICHED,
                               TOPIC_INCIDENTS)
from convoiq.logging import get_logger
from convoiq.monitor import DriftMonitor
from convoiq.monitor.drift import new_report_id
from convoiq.platform.auth import Principal, effective_tenant, require, require_tenant
from convoiq.platform.bus import PermanentError
from convoiq.platform.metrics import REGISTRY
from convoiq.platform.service import add_push_consumer, create_app
from convoiq.platform.warehouse import Warehouse, make_warehouse
from convoiq.services.common import Service, make_event
from convoiq.tenancy import DEFAULT_TENANT, tkey

log = get_logger("convoiq.monitor")
_inc = REGISTRY.counter("convoiq_incidents_opened_total", "network incidents opened", [])
_open = REGISTRY.gauge("convoiq_incidents_open", "currently open incidents", [])
_drift = REGISTRY.gauge("convoiq_drift_metric", "latest drift metric value", ["metric"])
RESERVOIR = 600


def build(settings: Settings | None = None, *, bus=None, store=None, warehouse: Warehouse | None = None,
          detector: OutageDetector | None = None, drift: DriftMonitor | None = None) -> Service:
    s = settings or get_settings()
    app = create_app("monitor", "Outage detection and drift monitoring", s, bus=bus, store=store)
    wh = warehouse or make_warehouse(s)
    # detector windows, baselines and embedding reservoirs are all per tenant: one tenant's traffic never moves another's alarms
    detectors: dict[str, OutageDetector] = {DEFAULT_TENANT: detector or OutageDetector()}
    state = {"drift": drift, "emb": {}, "seen": {}, "rng": random.Random(7)}
    app.state.detector = detectors[DEFAULT_TENANT]
    app.state.detectors = detectors

    def det_for(tenant: str) -> OutageDetector:
        return detectors.setdefault(tenant, OutageDetector())

    def n_open() -> int:
        return sum(len(d.open_incidents()) for d in detectors.values())

    async def get_drift() -> DriftMonitor | None:
        if state["drift"] is None:
            try:
                state["drift"] = DriftMonitor.from_file(settings=s)
            except Exception as e:
                log.error("drift reference unavailable", error=str(e))
        return state["drift"]

    async def rebuild() -> int:
        """Cold start: replay the last 2h of network complaints into the detector."""
        rows = await wh.query(
            f"SELECT tenant_id, interaction_id, cell_tower_id, region, issue_type, ingested_at FROM {wh.t('interactions_fact')} "
            f"WHERE ingested_at >= {wh.ts('since')} AND cell_tower_id IS NOT NULL ORDER BY ingested_at",
            {"since": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()})
        for r in rows:
            ts = r["ingested_at"] if isinstance(r["ingested_at"], datetime) else datetime.fromisoformat(str(r["ingested_at"]))
            det_for(r["tenant_id"]).observe(r["cell_tower_id"], ts, r["issue_type"], r["interaction_id"], r["region"])
        return len(rows)

    async def startup(_app) -> None:
        try:
            n = await rebuild()
            log.info("detector rebuilt", events=n)
        except Exception as e:      # first boot: tables may not exist yet
            log.warning("detector rebuild skipped", error=str(e))
    state["rebuilt"] = False

    async def publish_incident(tenant: str, inc) -> None:
        _inc.inc()
        bus_ = app.state.bus
        row = inc.as_row(tenant)
        row["detected_at"] = inc.opened_at.isoformat()
        row["window_start"], row["window_end"] = inc.window_start.isoformat(), inc.last_event_at.isoformat()
        await bus_.publish(TOPIC_INCIDENTS, make_event("incident.opened", row, "monitor", ordering_key=inc.tower_id))
        act = ActionRequest.build(inc.incident_id, ActionType.OSS_TICKET, {"tower_id": inc.tower_id, "n_complaints": inc.count,
                                                                         "expected_per_hour": round(inc.expected_rate, 2), "p_value": inc.p_value,
                                                                         "ctx": {"identity_verified": True}},
                                  tenant_id=tenant,
                                  rationale=f"{inc.count} network complaints in 60 min vs {inc.expected_rate:.1f}/h baseline (p={inc.p_value:.1e})",
                                  evidence=[f"incident:{inc.incident_id}"], risk=Severity.MEDIUM)
        await bus_.publish(TOPIC_ACTIONS_PROPOSED, make_event("action.proposed", act.model_dump(mode="json"), "monitor", ordering_key=inc.tower_id))

    async def on_enriched(ev: EventEnvelope) -> None:
        try:
            e = EnrichedInteraction.model_validate(ev.payload)
        except Exception as ex:
            raise PermanentError(f"invalid enriched: {type(ex).__name__}") from ex
        if not state["rebuilt"]:
            state["rebuilt"] = True
            await startup(app)
        ts = e.meta.started_at or ev.occurred_at
        t = e.tenant_id
        inc = det_for(t).observe(e.meta.cell_tower_id, ts, e.issue.issue_type, e.interaction_id, e.meta.region)
        _open.set(n_open())
        if inc:
            await publish_incident(t, inc)
        # reservoir sample of embeddings for MMD drift (uniform over each tenant's stream)
        seen = state["seen"][t] = state["seen"].get(t, 0) + 1
        if e.embedding:
            emb = state["emb"].setdefault(t, [])
            if len(emb) < RESERVOIR:
                emb.append(e.embedding)
            else:
                j = state["rng"].randint(0, seen - 1)
                if j < RESERVOIR:
                    emb[j] = e.embedding

    handler = add_push_consumer(app, "/pubsub/enriched", on_enriched)

    @app.post("/v1/sweep")
    async def sweep(request: Request, p: Principal = Depends(require("service"))):
        tenant = effective_tenant(p, request)
        scoped = [det_for(tenant)] if tenant else list(detectors.values())
        closed = [i for d in scoped for i in d.sweep(datetime.now(timezone.utc))]
        _open.set(n_open())
        return {"closed": [i.incident_id for i in closed], "open": [i.incident_id for d in scoped for i in d.open_incidents()]}

    @app.get("/v1/incidents")
    async def incidents(request: Request, p: Principal = Depends(require("analyst"))):
        tenant = require_tenant(p, request)
        return [i.as_row(tenant) for i in det_for(tenant).open_incidents()]

    async def drift_for(dm: DriftMonitor, tenant: str, hours: int) -> dict:
        w1 = datetime.now(timezone.utc)
        w0 = w1 - timedelta(hours=hours)
        rows = await wh.query(
            f"SELECT issue_type, issue_confidence, sentiment_mean, n_turns, injection_score FROM {wh.t('interactions_fact')} "
            f"WHERE tenant_id = {wh.p('tenant')} AND ingested_at >= {wh.ts('since')}", {"since": w0.isoformat(), "tenant": tenant})
        emb = np.asarray(state["emb"][tenant], float) if state["emb"].get(tenant) else None
        metrics = dm.evaluate(rows, emb, (w0, w1))
        rid = new_report_id()
        await wh.insert("drift_reports", [m.row(tenant, rid, w0, w1) for m in metrics])
        for m in metrics:
            _drift.set(m.value, metric=m.metric)
        rec = dm.recommendation(metrics)
        log.info("drift evaluated", tenant=tenant, recommendation=rec, n_interactions=len(rows),
                 alerts=[m.metric for m in metrics if m.status == "ALERT"])
        report = {"tenant_id": tenant, "report_id": rid, "recommendation": rec, "metrics": [m.__dict__ for m in metrics]}
        await app.state.store.put("drift", tkey(tenant, "latest"), {**report, "at": w1.isoformat()})
        return report

    @app.post("/v1/drift/run")
    async def run_drift(request: Request, hours: int = 24, tenant: str | None = None, p: Principal = Depends(require("service"))):
        """One report per tenant.  A platform identity that names no tenant (Cloud Scheduler) evaluates every tenant seen in the window."""
        dm = await get_drift()
        if dm is None:
            return {"status": "no_reference"}
        scoped = effective_tenant(p, request, tenant)
        if scoped is not None:
            return await drift_for(dm, scoped, hours)
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        found = await wh.query(f"SELECT DISTINCT tenant_id FROM {wh.t('interactions_fact')} WHERE ingested_at >= {wh.ts('since')}", {"since": since})
        names = sorted(r["tenant_id"] for r in found) or [DEFAULT_TENANT]
        return {"reports": [await drift_for(dm, name, hours) for name in names]}

    @app.get("/v1/drift/latest")
    async def latest(request: Request, p: Principal = Depends(require("analyst"))):
        return await app.state.store.get("drift", tkey(require_tenant(p, request), "latest")) or {"status": "none"}

    return Service("monitor", app, {TOPIC_ENRICHED: handler}, state={"detector": detectors[DEFAULT_TENANT], "state": state})


def create():
    return build().app
