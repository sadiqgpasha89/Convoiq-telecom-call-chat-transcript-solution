"""Slow vault I/O must not stall the redaction service's event loop; load is bounded; semantics survive the offload."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from convoiq.config import Settings
from convoiq.contracts import RawInteraction, Speaker, Turn
from convoiq.platform.bus import InMemoryBus
from convoiq.platform.metrics import REGISTRY
from convoiq.platform.offload import BoundedPool, PoolBusy, PoolTimeout
from convoiq.platform.store import MemoryStore
from convoiq.privacy import Redactor, SqliteVault, Tokenizer
from convoiq.privacy import vault as vault_mod
from convoiq.services import redaction
from convoiq.tokens import TOKEN_RE

from .conftest import arun

DELAY = 0.1


class SlowVault(SqliteVault):
    delay = DELAY

    def put(self, *a, **k):
        time.sleep(self.delay)
        super().put(*a, **k)

    def get(self, *a, **k):
        time.sleep(self.delay)
        return super().get(*a, **k)

    def erase_subject(self, *a, **k):
        time.sleep(self.delay)
        return super().erase_subject(*a, **k)


def system(vault=None, **settings):
    vault = vault or SlowVault()
    svc = redaction.build(Settings(env="local", auth_mode="none", **settings), bus=InMemoryBus(deliver=False), store=MemoryStore(),
                          redactor=Redactor(Tokenizer("unit-test-hmac-key-0123456789abcdef"), vault))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=svc.app), base_url="http://redaction", timeout=30)
    return svc, vault, client


def raw(i: int) -> dict:
    return json.loads(RawInteraction(interaction_id=f"load-{i:04d}", meta={"msisdn": f"555-200-{i:04d}"},
                                     turns=[Turn(i=0, role=Speaker.CUSTOMER, text=f"call me on 408-488-{i:04d}")]).model_dump_json())


def test_concurrent_redact_erase_reidentify_leave_the_event_loop_responsive():
    async def main():
        _, vault, c = system(vault_workers=16, vault_max_pending=128)
        first = (await c.post("/v1/redact", json=raw(9999))).json()
        token = TOKEN_RE.search(first["turns"][0]["text"]).group(0)
        lags, health, stop = [], [], asyncio.Event()

        async def probe():
            while not stop.is_set():
                t0 = time.perf_counter()
                await asyncio.sleep(0.01)
                lags.append(time.perf_counter() - t0 - 0.01)
                t0 = time.perf_counter()
                assert (await c.get("/healthz")).status_code == 200
                health.append(time.perf_counter() - t0)
        watcher = asyncio.create_task(probe())
        jobs = [c.post("/v1/redact", json=raw(i)) for i in range(40)]
        jobs += [c.post("/v1/reidentify", json={"token": token, "purpose": "load"}) for _ in range(20)]
        jobs += [c.post("/v1/erase", json={"msisdn": f"555-900-{i:04d}"}) for i in range(8)]
        t0 = time.perf_counter()
        responses = await asyncio.gather(*jobs)
        wall = time.perf_counter() - t0
        stop.set()
        await watcher
        assert {r.status_code for r in responses} <= {200, 202}, [r.text for r in responses if r.status_code > 202][:3]
        serial = len(jobs) * DELAY
        assert wall < serial / 3, f"{wall:.2f}s is not clearly faster than {serial:.1f}s of serial vault I/O"
        # on the event loop each slow call would add at least DELAY to the probe; allow generous scheduling noise
        assert len(lags) > 10 and sorted(lags)[int(len(lags) * 0.95)] < DELAY / 2 and sorted(health)[int(len(health) * 0.95)] < DELAY
        assert all(r.json()["value"] == "408-488-9999" for r in responses[40:60])
        assert sum(row[2] == "load" for row in vault.audit_log()) == 20, "every reveal is audited"
        stored = vault._db.execute("SELECT value FROM vault").fetchall()
        assert stored and all(b"408-488" not in row[0] for row in stored), "values stay encrypted at rest"
    arun(main())


def test_overload_and_slow_vault_shed_load_with_503_and_recover():
    async def main():
        svc, vault, c = system(vault_workers=2, vault_max_pending=3)
        codes = [r.status_code for r in await asyncio.gather(*[c.post("/v1/redact", json=raw(i)) for i in range(12)])]
        assert codes.count(200) == 3 and codes.count(503) == 9
        assert (await c.post("/v1/redact", json=raw(50))).status_code == 200, "slots are released"
        _, vault, slow = system(vault_job_timeout_s=0.02)
        r = await slow.post("/v1/redact", json=raw(1))
        assert r.status_code == 503 and r.headers["retry-after"]
    arun(main())


def test_erasure_reports_failed_when_the_vault_is_too_slow_and_is_repeatable():
    async def main():
        _, vault, c = system(vault_erase_timeout_s=0.02)
        out = (await c.post("/v1/erase", json={"msisdn": "555-200-0001"})).json()
        assert out["stores"]["vault"] == {**out["stores"]["vault"], "status": "FAILED", "error": "PoolTimeout"}
        await asyncio.sleep(DELAY * 2)
        vault.delay = 0
        again = (await c.post("/v1/erase", json={"msisdn": "555-200-0001"})).json()
        assert again["stores"]["vault"]["status"] == "DONE"
    arun(main())


def test_pool_keeps_the_slot_until_the_thread_finishes():
    async def main():
        pool = BoundedPool("t", 1, 1)
        with pytest.raises(PoolTimeout):
            await pool.run(time.sleep, 0.2, timeout=0.01)
        with pytest.raises(PoolBusy):
            await pool.run(time.sleep, 0, timeout=1)
        await asyncio.sleep(0.3)
        assert await pool.run(len, "ab", timeout=1) == 2
    arun(main())


def test_one_vault_write_per_identifier_per_interaction():
    class Counting(SqliteVault):
        n = 0

        def put(self, *a, **k):
            Counting.n += 1
            super().put(*a, **k)
    red = Redactor(Tokenizer("unit-test-hmac-key-0123456789abcdef"), Counting())
    turns = [Turn(i=i, role=Speaker.CUSTOMER, text="call me on 408-488-0581 or 408-488-0581") for i in range(20)]
    red.redact_interaction(RawInteraction(interaction_id="dup-1", turns=turns))
    assert Counting.n == 1


def test_vault_metrics_record_latency_and_failure_kind():
    class ResourceExhausted(Exception):
        pass

    @vault_mod._measured("put")
    def throttled():
        raise ResourceExhausted
    with pytest.raises(ResourceExhausted):
        throttled()
    text = REGISTRY.render()
    assert 'convoiq_vault_errors_total{kind="throttled",op="put"}' in text and "convoiq_vault_op_seconds" in text


def test_firestore_erasure_reads_bounded_pages(monkeypatch):
    from .test_tokens import _Col
    monkeypatch.setattr(vault_mod, "PAGE", 7)
    col = _Col()
    for i in range(23):
        col.docs[f"t{i:03d}"] = {"subjects": ["alice"], "tenant": "default"}
    v = vault_mod.FirestoreVault.__new__(vault_mod.FirestoreVault)
    v._db = type("Db", (), {"collection": lambda self, n: col})()
    v._v = "vault"
    assert v.erase_subject("alice") == 23 and not col.docs
