"""Approvals, execution claims and the rolling credit cap under concurrency, crashes and replays.

The store yields to the event loop around every plain read and write so that check-then-act races really interleave; the connector
is slow for the same reason."""
from __future__ import annotations

import asyncio
import threading

import httpx
import pytest

from convoiq.config import Settings
from convoiq.connectors import ConnectorResult, ConnectorRouter
from convoiq.contracts import ActionRequest, ActionStatus, ActionType
from convoiq.platform.bus import InMemoryBus, encode_push
from convoiq.platform.store import MemoryStore, SqliteStore
from convoiq.platform.warehouse import SqliteWarehouse, _row_id
from convoiq.services import action_broker
from convoiq.services.common import make_event

from .conftest import arun


class YieldingStore(MemoryStore):
    async def get(self, coll, key):
        await asyncio.sleep(0)
        out = await super().get(coll, key)
        await asyncio.sleep(0)
        return out

    async def put(self, coll, key, doc, ttl=None):
        await asyncio.sleep(0)
        await super().put(coll, key, doc, ttl)


class Ledger:
    """An external system: ``effects`` are what really happened there."""
    name = "fake"

    def __init__(self, idempotent=True):
        self.idempotent = idempotent
        self.calls: list[str] = []
        self.effects: dict[str, float] = {}
        self.fail: list[str] = []                    # queue of failure modes for the next calls

    def supports(self, t):
        return True

    async def execute(self, a):
        self.calls.append(a.action_id)
        await asyncio.sleep(0.01)
        mode = self.fail.pop(0) if self.fail else None
        if mode == "die-before":
            raise asyncio.CancelledError                       # the process stops mid-call
        if mode == "transient":
            return ConnectorResult(False, None, "503", retryable=True, target=self.name)
        if mode == "refused":
            return ConnectorResult(False, None, "422", retryable=False, target=self.name)
        key = a.action_id if self.idempotent else f"{a.action_id}-{len(self.calls)}"
        self.effects.setdefault(key, float(a.amount_usd or 0))
        if mode == "die-after":
            raise asyncio.CancelledError                       # applied remotely, never recorded here
        return ConnectorResult(True, f"ref-{key[:8]}", "ok", target=self.name)


class System:
    def __init__(self, connector=None, store=None, **settings):
        self.conn = connector or Ledger()
        self.s = Settings(**{"env": "local", "auth_mode": "none", **settings})
        self.store, self.wh, self.bus = store or YieldingStore(), SqliteWarehouse(), InMemoryBus(deliver=False)
        self.restart()

    def restart(self):
        self.svc = action_broker.build(self.s, bus=self.bus, store=self.store, warehouse=self.wh, router=ConnectorRouter([self.conn]))
        self.handle = self.svc.state["handle"]
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.svc.app), base_url="http://broker")

    async def rec(self, a):
        return await self.store.get("actions", f"default:{a.action_id}")

    async def audit(self, a):
        return [r["status"] for r in await self.wh.query("SELECT status FROM actions_audit WHERE action_id = :a", {"a": a.action_id})]

    async def approve(self, a, who="alice", approved=True):
        body = {"action_id": a.action_id, "approved": approved, "approver": who}
        return await self.http.post(f"/v1/approvals/{a.action_id}", json=body)

    async def reconcile(self):
        return (await self.http.post("/v1/reconcile")).json()


def credit(i: int, amount: float, pid: str = "cust-1", verified: bool = True) -> ActionRequest:
    return ActionRequest.build(f"i-{i}", ActionType.BSS_CREDIT, {"ctx": {"identity_verified": verified}}, amount_usd=amount,
                               evidence=["turn:1"], customer_pseudo_id=pid)


async def expire_leases(system):
    async for key, doc in system.store.scan("actions"):
        if doc.get("lease"):
            await system.store.put("actions", key, {**doc, "lease": {**doc["lease"], "until": "2000-01-01T00:00:00+00:00"}})


def test_simultaneous_approvals_make_one_claim_one_side_effect_and_one_outcome():
    async def main():
        x = System()
        a = credit(1, 200.0)
        assert (await x.handle(a)).status == ActionStatus.PENDING_APPROVAL
        responses = await asyncio.gather(*[x.approve(a, f"approver-{n}") for n in range(8)])
        assert all(r.status_code == 200 for r in responses)
        assert len(x.conn.calls) == 1 and len(x.conn.effects) == 1
        assert sorted(await x.audit(a)) == ["EXECUTED", "PENDING_APPROVAL"]
        final = await x.approve(a, "late")
        assert final.json()["status"] == "EXECUTED" and final.json()["approver"] == (await x.rec(a))["approval"]["by"]
        assert (await x.approve(a, "late", approved=False)).status_code == 409
        assert len(x.conn.calls) == 1
    arun(main())


def test_simultaneous_approve_and_reject_have_one_winner():
    async def main():
        x = System()
        a = credit(1, 200.0)
        await x.handle(a)
        r1, r2 = await asyncio.gather(x.approve(a, "yes"), x.approve(a, "no", approved=False))
        assert sorted([r1.status_code, r2.status_code]) == [200, 409]
        executed = (await x.rec(a))["status"] == "EXECUTED"
        assert len(x.conn.effects) == int(executed)
    arun(main())


@pytest.mark.parametrize("approval", [False, True])
def test_concurrent_credits_cannot_pass_the_rolling_cap(approval):
    async def main():
        x = System(credit_auto_limit_usd=0.0 if approval else 500.0)
        actions = [credit(i, 120.0) for i in range(12)]
        results = await asyncio.gather(*[x.handle(a) for a in actions])
        if approval:
            assert all(r.status == ActionStatus.PENDING_APPROVAL for r in results)
            await asyncio.gather(*[x.approve(a) for a in actions])
        assert sum(x.conn.effects.values()) == 480.0, "exactly four $120 credits fit under $500"
        states = [(await x.rec(a))["status"] for a in actions]
        assert states.count("EXECUTED") == 4 and states.count("BLOCKED_BY_POLICY") == 8
        other = await x.handle(credit(99, 120.0, pid="cust-2"))
        assert other.status in (ActionStatus.EXECUTED, ActionStatus.PENDING_APPROVAL), "caps are per customer"
    arun(main())


def test_unknown_outcomes_keep_the_reservation_and_refusals_release_it():
    async def main():
        x = System(credit_auto_limit_usd=500.0)
        x.conn.fail = ["transient"]
        assert (await x.handle(credit(1, 400.0))).status == ActionStatus.DEFERRED
        assert (await x.handle(credit(2, 200.0))).status == ActionStatus.BLOCKED_BY_POLICY, "the deferred $400 may have been paid"
        x.conn.fail = ["refused"]
        assert (await x.handle(credit(3, 100.0))).status == ActionStatus.FAILED
        assert (await x.handle(credit(4, 100.0))).status == ActionStatus.EXECUTED, "a refused credit frees its amount"
        assert (await x.reconcile())["executed"] == 1
        assert sum(x.conn.effects.values()) == 500.0
    arun(main())


@pytest.mark.parametrize("crash", ["die-before", "die-after"])
def test_restart_between_claim_call_and_persistence_applies_the_effect_exactly_once(crash):
    async def main():
        x = System(credit_auto_limit_usd=500.0)
        a = credit(1, 100.0)
        x.conn.fail = [crash]
        with pytest.raises(asyncio.CancelledError):
            await x.handle(a)
        assert (await x.rec(a))["status"] == "EXECUTING"
        x.restart()
        assert (await x.reconcile())["retried"] == 0, "a live lease is respected"
        assert (await x.handle(a)).status == ActionStatus.DUPLICATE
        await expire_leases(x)
        await asyncio.gather(x.reconcile(), x.reconcile(), x.handle(a))
        assert (await x.rec(a))["status"] == "EXECUTED" and list(x.conn.effects.values()) == [100.0]
        assert await x.audit(a) == ["EXECUTED"]
    arun(main())


def test_abandoned_claim_on_an_unproven_connector_goes_to_a_person():
    async def main():
        x = System(Ledger(idempotent=False), credit_auto_limit_usd=500.0)
        a = credit(1, 100.0)
        x.conn.fail = ["die-after"]
        with pytest.raises(asyncio.CancelledError):
            await x.handle(a)
        await expire_leases(x)
        assert (await x.reconcile())["needs_review"] == 1
        assert (await x.reconcile())["needs_review"] == 0 and len(x.conn.calls) == 1, "never repeated blindly"
        assert (await x.handle(credit(2, 450.0))).status == ActionStatus.BLOCKED_BY_POLICY
        r = await x.http.post(f"/v1/actions/{a.action_id}/resolve", json={"executed": True, "external_ref": "ext-1", "note": "found"})
        assert r.json()["status"] == "EXECUTED"
        assert await x.audit(a) == ["NEEDS_REVIEW", "EXECUTED"]
    arun(main())


def test_hard_limits_are_re_evaluated_at_execution_time():
    async def main():
        x = System()
        a = credit(1, 200.0)
        await x.handle(a)
        await x.http.post("/admin/kill-switch", json={"enabled": True, "reason": "t"})
        assert (await x.approve(a)).json()["status"] == "BLOCKED_BY_POLICY"
        assert x.conn.calls == []
    arun(main())


def test_audit_failure_after_the_result_is_repaired_without_a_second_side_effect():
    async def main():
        x = System(credit_auto_limit_usd=500.0)
        a = credit(1, 100.0)
        real, broken = x.wh.insert, {"on": True}

        async def flaky(table, rows):
            if broken["on"]:
                raise RuntimeError("warehouse down")
            return await real(table, rows)
        x.wh.insert = flaky
        push = encode_push(make_event("action.proposed", a.model_dump(mode="json"), "test"))
        assert (await x.http.post("/pubsub/actions", json=push)).status_code == 500
        broken["on"] = False
        assert (await x.http.post("/pubsub/actions", json=push)).status_code == 204
        await x.reconcile()
        assert await x.audit(a) == ["EXECUTED"] and len(x.conn.calls) == 1
    arun(main())


def test_death_before_the_decision_is_recovered_by_redelivery():
    async def main():
        x = System(credit_auto_limit_usd=500.0)
        a = credit(1, 100.0)
        await x.store.put("actions", f"default:{a.action_id}", {"request": a.model_dump(mode="json"), "status": "PROPOSED", "attempts": 0})
        results = await asyncio.gather(*[x.handle(a) for _ in range(6)])
        assert [r.status for r in results].count(ActionStatus.EXECUTED) == 1 and len(x.conn.calls) == 1
    arun(main())


def test_concurrent_tickets_for_one_tower_open_one_incident():
    async def main():
        x = System()
        tickets = [ActionRequest.build(f"i-{i}", ActionType.OSS_TICKET, {"tower_id": "T-1"}, evidence=["turn:1"]) for i in range(6)]
        results = await asyncio.gather(*[x.handle(a) for a in tickets])
        assert [r.status for r in results].count(ActionStatus.EXECUTED) == 1 and len(x.conn.calls) == 1
    arun(main())


def test_sqlite_update_is_atomic_across_connections_and_threads(tmp_path):
    path = str(tmp_path / "s.db")
    stores = [SqliteStore(path) for _ in range(4)]

    def work(st):
        async def go():
            for _ in range(50):
                await st.update("c", "n", lambda d: ({"v": (d or {"v": 0})["v"] + 1}, None))
        asyncio.run(go())
    threads = [threading.Thread(target=work, args=(st,)) for st in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert asyncio.run(stores[0].get("c", "n")) == {"v": 200}


def test_audit_rows_of_one_interaction_get_distinct_bigquery_row_ids():
    rows = [{"tenant_id": "t", "interaction_id": "i", "action_id": x, "status": "EXECUTED", "attempts": 1} for x in ("a", "b")]
    assert len({_row_id("actions_audit", r, 0) for r in rows}) == 2
