"""End-to-end subject erasure: every store, retained audit evidence, partial failure and retry, replay, holds and late events."""
from __future__ import annotations

import json

from convoiq.config import Settings
from convoiq.contracts.events import TOPIC_ACTIONS_PROPOSED, TOPIC_ACTIONS_RESULT, TOPIC_ANALYZED, TOPIC_ENRICHED, TOPIC_RAW
from convoiq.data.seed import seed_for_conv
from convoiq.data.synth import generate
from convoiq.erasure import REQUIRED_STORES
from convoiq.pipeline import corpus_to_raw
from convoiq.platform.bus import encode_push
from convoiq.platform.store import MemoryStore, SqliteStore
from convoiq.runtime.local import LocalSystem
from convoiq.services.common import make_event

from .conftest import MODELS, arun, needs_models

MSISDN = "555-777-0001"
OTHER = "555-777-0002"
TABLES = ("interactions_fact", "insights_fact", "compliance_violations_fact", "agent_qa_fact")


def convs_for(msisdn: str, n: int, seed: int) -> list[dict]:
    out = [c for c in generate(400, seed=seed) if c["labels"]["family"] in ("billing_dispute", "churn_port_out") and not c["labels"]["injection"]]
    for c in out[:n]:
        c["meta"]["msisdn"] = msisdn
    return out[:n]


async def setup(bundle, **settings):
    s = LocalSystem(Settings(env="local", auth_mode="none", connector_mode="simulated", models_dir=str(MODELS), hitl_sample_rate=1.0,
                             **settings), bundle=bundle)
    mine, theirs = convs_for(MSISDN, 6, 41), convs_for(OTHER, 2, 42)
    sim, gw = s.client("sim"), s.client("gateway")
    for c in mine + theirs:
        pid, prof, bills, _ = seed_for_conv(c, s.redactor.tok)
        await sim.post("/admin/seed/customer", json={"pseudo_id": pid, "profile": prof, "bills": bills})
        r = await gw.post("/v1/interactions", content=corpus_to_raw(c).model_dump_json(), headers={"content-type": "application/json"})
        assert r.status_code == 202
    return s, mine, theirs, s.redactor.tok.pseudo_id(MSISDN), s.redactor.tok.pseudo_id(OTHER)


async def footprint(s: LocalSystem, pid: str, ids: list[str]) -> dict[str, int]:
    marks = ",".join(f"'{i}'" for i in ids)
    out = {t: (await s.wh.query(f"SELECT COUNT(*) AS n FROM {t} WHERE interaction_id IN ({marks})"))[0]["n"] for t in (*TABLES, "actions_audit")}
    ast, bst = s.analytics.app.state.store, s.broker.app.state.store
    for coll in ("status", "analysis", "agent_ids"):
        out[coll] = sum([await ast.get(coll, f"default:{i}") is not None for i in ids])
    out["actions"] = sum([(d.get("request") or {}).get("customer_pseudo_id") == pid async for _, d in bst.scan("actions")])
    out["hitl"] = sum([d.get("customer_pseudo_id") == pid async for _, d in s.orchestrator.app.state.store.scan("hitl")])
    out["vault"] = s.vault.count_subject(pid)
    return out


async def erase(s: LocalSystem, **body):
    return await s.client("redaction").post("/v1/erase", json=body or {"msisdn": MSISDN})


async def confirm_external(s: LocalSystem, out: dict) -> dict:
    ids = [x["action_id"] for x in out["stores"]["external-systems"]["records"]]
    r = await s.client("redaction").post(f"/v1/erase/{out['request_id']}/confirm-external", json={"action_ids": ids, "note": "ticket 1"})
    assert r.status_code == 200, r.text
    return r.json()


@needs_models
def test_one_request_erases_every_store_keeps_deidentified_audit_and_other_subjects(bundle):
    async def main():
        s, mine, theirs, pid, other = await setup(bundle)
        ids = [corpus_to_raw(c).interaction_id for c in mine]
        other_ids = [corpus_to_raw(c).interaction_id for c in theirs]
        before, before_other = await footprint(s, pid, ids), await footprint(s, other, other_ids)
        assert all(before[k] > 0 for k in ("interactions_fact", "insights_fact", "agent_qa_fact", "actions_audit", "status", "analysis",
                                           "actions", "hitl", "vault")), before
        totals = (await s.wh.query("SELECT COUNT(*) AS n, SUM(amount_usd) AS usd FROM actions_audit"))[0]

        r = await erase(s)
        out = r.json()
        assert all(out["stores"][name]["status"] == "DONE" for name in REQUIRED_STORES), out
        assert out["tokens_erased"] > 0
        # actions were executed in downstream systems, so the request is honest about it
        assert r.status_code == 202 and out["status"] == "PARTIAL" and out["stores"]["external-systems"]["status"] == "MANUAL_REQUIRED"
        done = await confirm_external(s, out)
        assert done["status"] == "COMPLETED"

        after = await footprint(s, pid, ids)
        assert not any(after.values()), after
        assert await footprint(s, other, other_ids) == before_other, "another subject is untouched"
        kept = (await s.wh.query("SELECT COUNT(*) AS n, SUM(amount_usd) AS usd FROM actions_audit"))[0]
        assert kept == totals, "audit rows and amounts are retained"
        erased = await s.wh.query("SELECT * FROM actions_audit WHERE interaction_id LIKE 'erased-%'")
        assert erased and all(x["params_json"] is None and x["message"] is None and x["external_ref"] is None for x in erased)
        evidence = json.dumps(await s.redaction.app.state.store.list("erasure", limit=10))
        assert MSISDN not in evidence and pid not in evidence, "the retained evidence does not identify the subject"
        got = await s.client("redaction").get(f"/v1/erase/{out['request_id']}")
        assert got.json()["status"] == "COMPLETED"
        assert s.bus.dead_letters == []
    arun(main())


@needs_models
def test_partial_failure_is_reported_retried_and_replay_is_safe(bundle):
    async def main():
        s, mine, _, pid, _ = await setup(bundle)
        ids = [corpus_to_raw(c).interaction_id for c in mine]
        real, broken = s.wh.execute, {"on": True}

        async def flaky(sql, params=None):
            if broken["on"] and sql.startswith("DELETE FROM insights_fact"):
                raise RuntimeError("streaming buffer")
            return await real(sql, params)
        s.wh.execute = flaky
        r = await erase(s)
        out = r.json()
        assert r.status_code == 202 and out["status"] == "PARTIAL"
        assert out["stores"]["analytics"] == {**out["stores"]["analytics"], "status": "FAILED", "error": "RuntimeError"}
        assert (await footprint(s, pid, ids))["insights_fact"] > 0
        broken["on"] = False
        retried = await s.client("redaction").post("/v1/erase-retry")
        assert retried.json()["retried"] == 1
        after = await footprint(s, pid, ids)
        assert not any(after.values()), "the ids resolved before the failure are still known to the retry: " + str(after)
        out = (await s.client("redaction").get(f"/v1/erase/{out['request_id']}")).json()
        done = await confirm_external(s, out)
        assert done["status"] == "COMPLETED"
        for _ in range(2):                                                           # replaying the same request
            again = await erase(s)
            assert again.status_code == 200 and again.json()["status"] == "COMPLETED", again.text
            assert again.json()["request_id"] == out["request_id"] and again.json()["tokens_erased"] == 0
    arun(main())


@needs_models
def test_replayed_and_late_events_cannot_recreate_erased_data_but_new_contacts_are_kept(bundle):
    async def main():
        s, mine, _, pid, _ = await setup(bundle)
        ids = [corpus_to_raw(c).interaction_id for c in mine]
        history = [(t, e) for t, e in s.bus.log
                   if t in (TOPIC_RAW, TOPIC_ENRICHED, TOPIC_ANALYZED, TOPIC_ACTIONS_PROPOSED, TOPIC_ACTIONS_RESULT)]
        await erase(s)
        for topic, ev in history:                       # dead-letter style replay with fresh event ids
            await s.bus.publish(topic, make_event(ev.type, ev.payload, ev.source).model_copy(update={"occurred_at": ev.occurred_at}))
        raw_event = next(e for t, e in history if t == TOPIC_RAW and e.payload["interaction_id"] == ids[0])
        await s.client("redaction").post("/pubsub/raw", json=encode_push(make_event(raw_event.type, raw_event.payload, "replay")))
        late_payload = next(e.payload.copy() for t, e in history
                            if t == TOPIC_ENRICHED and e.payload["customer_pseudo_id"] == pid)
        late_payload["interaction_id"] = "late-inflight"
        await s.bus.publish(TOPIC_ENRICHED, make_event("interaction.enriched", late_payload, "replay"))
        assert not any((await footprint(s, pid, ["late-inflight"])).values()), "late delivery must use the source interaction time"
        late_analysis = next(e.payload.copy() for t, e in history
                             if t == TOPIC_ANALYZED and e.payload["customer_pseudo_id"] == pid)
        late_analysis["interaction_id"] = "late-analysis"
        await s.bus.publish(TOPIC_ANALYZED, make_event("interaction.analyzed", late_analysis, "replay"))
        assert not any((await footprint(s, pid, ["late-analysis"])).values())
        late_action = next(e.payload.copy() for t, e in history
                           if t == TOPIC_ACTIONS_PROPOSED and e.payload["customer_pseudo_id"] == pid)
        late_action.update(interaction_id="late-action", action_id="late-action-erasure")
        await s.bus.publish(TOPIC_ACTIONS_PROPOSED, make_event("action.proposed", late_action, "replay"))
        assert await s.broker.app.state.store.get("actions", "default:late-action-erasure") is None
        late_result = next(e.payload.copy() for t, e in history
                           if t == TOPIC_ACTIONS_RESULT and e.payload["customer_pseudo_id"] == pid)
        late_result["interaction_id"] = "late-result"
        await s.bus.publish(TOPIC_ACTIONS_RESULT, make_event("action.result", late_result, "replay"))
        assert not any((await footprint(s, pid, ["late-result"])).values())
        after = await footprint(s, pid, ids)
        assert not any(after.values()), after
        fresh = corpus_to_raw(mine[0]).model_copy(update={"interaction_id": "after-erasure-1"})
        fresh.received_at = fresh.received_at.replace(year=fresh.received_at.year + 1)
        await s.bus.publish(TOPIC_RAW, make_event("interaction.raw", fresh.model_dump(mode="json"), "gateway"))
        assert (await footprint(s, pid, ["after-erasure-1"]))["interactions_fact"] == 1
    arun(main())


@needs_models
def test_legal_hold_blocks_deletion_until_released(bundle):
    async def main():
        s, mine, _, pid, _ = await setup(bundle)
        ids = [corpus_to_raw(c).interaction_id for c in mine]
        red = s.client("redaction")
        before = await footprint(s, pid, ids)
        await red.post("/v1/legal-holds", json={"pseudo_id": pid, "active": True, "reason": "litigation"})
        out = (await erase(s)).json()
        assert out["status"] == "PENDING" and out["legal_hold"] is True
        assert (await red.post("/v1/erase-retry")).json()["retried"] == 0
        assert await footprint(s, pid, ids) == before
        await red.post("/v1/legal-holds", json={"pseudo_id": pid, "active": False, "reason": "closed"})
        assert (await red.post("/v1/erase-retry")).json()["retried"] == 1
        assert not any((await footprint(s, pid, ids)).values())
    arun(main())


@needs_models
def test_unacknowledged_stores_keep_the_request_pending_and_unknown_acks_are_rejected(bundle):
    async def main():
        s, *_ = await setup(bundle)
        s.bus.deliver = False                           # participants never answer
        r = await erase(s)
        assert r.status_code == 202 and r.json()["status"] == "PENDING"
        assert {r.json()["stores"][n]["status"] for n in REQUIRED_STORES if n != "vault"} == {"PENDING"}
        s.bus.deliver = True
        forged = make_event("erasure.result", {"tenant_id": "default", "request_id": "er-nope", "attempt": 1, "store": "analytics",
                                               "status": "DONE"}, "x")
        await s.client("redaction").post("/pubsub/erasure-results", json=encode_push(forged))
        assert (await s.client("redaction").get("/v1/erase/er-nope")).status_code == 404
    arun(main())


def test_store_scan_returns_every_match_beyond_one_page():
    async def main():
        for st in (MemoryStore(), SqliteStore()):
            for i in range(1203):
                await st.put("c", f"t:{i:05d}", {"i": i})
            await st.put("c", "u:1", {"i": -1})
            assert [d["i"] async for _, d in st.scan("c", "t:")] == list(range(1203))
    arun(main())
