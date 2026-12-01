"""Two-tenant isolation: authentication binding, every gateway / analytics / approval / action route, events, keys and jobs."""
from __future__ import annotations

import json
import sys
import types

import pytest
from fastapi import HTTPException

from convoiq.config import Settings
from convoiq.contracts import ActionRequest, ActionStatus, ActionType
from convoiq.contracts.events import TOPIC_ACTIONS_PROPOSED, TOPIC_DLQ, TOPIC_ENRICHED
from convoiq.data.seed import seed_for_conv
from convoiq.data.synth import generate
from convoiq.pipeline import corpus_to_raw
from convoiq.platform.auth import Authenticator, Principal, effective_tenant, parse_api_keys, parse_principals, require_tenant
from convoiq.platform.bus import encode_push
from convoiq.platform.store import MemoryStore, SqliteStore
from convoiq.privacy import Redactor, SqliteVault, Tokenizer
from convoiq.privacy.tokenizer import TOKEN_RE
from convoiq.runtime.local import LocalSystem
from convoiq.services.common import make_event

from .conftest import MODELS, arun, needs_models

JSON = {"content-type": "application/json"}
KEYS = ",".join([f"{t}-{r}:{r}:{t}" for t in ("acme", "globex") for r in ("ingest", "analyst", "approver", "admin", "service")]
                + ["platform-svc:service:*", "root:admin:*", "unbound:ingest|analyst|approver|service"])


def H(key: str, **extra: str) -> dict:
    return {"authorization": f"Bearer {key}", **JSON, **extra}


# ------------------------------------------------------------------------------------------------ binding rules
def test_grants_reject_malformed_ambiguous_and_over_broad_tenants():
    assert parse_api_keys("k:analyst:acme")
    assert parse_principals("sa@p.iam:service:*")["sa@p.iam"].tenant == "*"
    for bad in ("a@x:analyst:*", "a@x:approver:*", "a@x:analyst:has space", "a@x:analyst:", "a@x:analyst:a:b",
                "a@x:analyst:acme,a@x:analyst:globex"):
        with pytest.raises(ValueError):
            parse_principals(bad)
    with pytest.raises(ValueError):
        parse_api_keys("k:analyst:acme,k:analyst:globex")


def test_effective_tenant_is_derived_from_the_identity_and_fails_closed():
    acme = Principal("u", frozenset({"analyst"}), "acme")
    assert effective_tenant(acme) == "acme" and effective_tenant(acme, requested="acme") == "acme"
    for principal, asked in ((acme, "globex"), (acme, "*"), (Principal("u", frozenset({"analyst"})), None),
                             (Principal("u", frozenset({"analyst"})), "acme")):
        with pytest.raises(HTTPException) as e:
            effective_tenant(principal, requested=asked)
        assert e.value.status_code == 403
    platform = Principal("svc", frozenset({"service"}), "*")
    assert effective_tenant(platform, requested="globex") == "globex"
    with pytest.raises(HTTPException):
        require_tenant(platform)                    # a platform identity must still say which tenant it acts for


@pytest.mark.parametrize("mapping,claim,expected", [
    ("a@x:analyst:acme", None, "acme"), ("a@x:analyst:acme", "acme", "acme"), ("a@x:analyst:acme", "globex", 403),
    ("a@x:analyst", "globex", "globex"), ("a@x:analyst", None, None), ("a@x:analyst", "*", 403), ("a@x:analyst", "bad tenant", 403),
    ("", "acme", "acme")])
def test_oidc_tenant_comes_from_mapping_or_validated_claim(monkeypatch, mapping, claim, expected):
    claims = {"email": "a@x", "email_verified": True, "roles": "analyst", **({"tenant_id": claim} if claim else {})}

    def mod(name, **attrs):
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, m)
        return m
    idt = mod("google.oauth2.id_token", verify_oauth2_token=lambda *a, **k: dict(claims))
    treq = mod("google.auth.transport.requests", Request=lambda: None)
    mod("google.oauth2", id_token=idt)
    mod("google.auth.transport", requests=treq)
    mod("google.auth", transport=sys.modules["google.auth.transport"])
    auth = Authenticator(Settings(auth_mode="oidc", oidc_audience="aud", allowed_service_accounts=mapping))
    if expected == 403:
        with pytest.raises(HTTPException) as e:
            auth._oidc("t")
        assert e.value.status_code == 403
    else:
        assert auth._oidc("t").tenant == expected


# ------------------------------------------------------------------------------------------------ keys and data stores
def test_tokens_pseudonyms_and_vault_entries_are_private_to_a_tenant():
    vault = SqliteVault()
    red = Redactor(Tokenizer("unit-test-hmac-key-0123456789abcdef"), vault)
    conv = next(c for c in generate(200, seed=3) if c["labels"]["pii"])
    a, g = (red.redact_interaction(corpus_to_raw(conv, tenant=t)) for t in ("acme", "globex"))
    assert a.customer_pseudo_id != g.customer_pseudo_id
    ta, tg = ({m.group(0) for t in r.turns for m in TOKEN_RE.finditer(t.text)} for r in (a, g))
    assert ta and not ta & tg
    token = sorted(ta)[0]
    assert vault.get(token, "x", "test", "acme") is not None
    assert vault.get(token, "x", "test", "globex") is None
    assert vault.erase_subject(a.customer_pseudo_id, "globex") == 0
    assert vault.erase_subject(a.customer_pseudo_id, "acme") > 0
    assert vault.get(sorted(tg)[0], "x", "test", "globex") is not None


@pytest.mark.parametrize("store", [MemoryStore, SqliteStore])
def test_store_prefix_listing_does_not_treat_underscore_as_a_wildcard(store):
    async def main():
        st = store()
        await st.put("c", "a_b:1", {"v": 1})
        await st.put("c", "axb:1", {"v": 2})
        assert await st.list("c", prefix="a_b:") == [{"v": 1}]
    arun(main())


def test_action_ids_differ_between_tenants_and_default_is_unchanged():
    def build(**kw):
        return ActionRequest.build("i-1", ActionType.CRM_NOTE, {"note": "n"}, **kw).action_id
    assert len({build(), build(tenant_id="acme"), build(tenant_id="globex")}) == 3
    assert build() == build(tenant_id="default")


# ------------------------------------------------------------------------------------------------ end to end
def make_system(bundle) -> LocalSystem:
    return LocalSystem(Settings(env="local", auth_mode="apikey", api_keys=KEYS, service_api_key="platform-svc",
                                connector_mode="simulated", models_dir=str(MODELS)), bundle=bundle)


async def load(s: LocalSystem, tenant: str, convs: list[dict]) -> list[str]:
    sim, gw, ids = s.client("sim"), s.client("gateway"), []
    for c in convs:
        pid, prof, bills, tower = seed_for_conv(c, s.redactor.tok.for_tenant(tenant))
        if pid:
            r = await sim.post("/admin/seed/customer", json={"pseudo_id": pid, "profile": prof, "bills": bills}, headers=H("root"))
            assert r.status_code == 204, r.text
        if tower:
            await sim.post("/admin/seed/tower", json=tower, headers=H("root"))
        raw = corpus_to_raw(c, tenant=tenant)
        r = await gw.post("/v1/interactions", content=raw.model_dump_json(), headers=H(f"{tenant}-ingest"))
        assert r.status_code == 202, r.text
        ids.append(raw.interaction_id)
    return ids


def billing(n: int, seed: int) -> list[dict]:
    return [c for c in generate(500, seed=seed) if c["labels"]["family"] == "billing_dispute" and not c["labels"]["injection"]][:n]


@needs_models
def test_ingest_is_stamped_from_the_identity_and_mismatches_are_rejected(bundle):
    async def main():
        s = make_system(bundle)
        gw = s.client("gateway")
        raw = corpus_to_raw(billing(1, 5)[0], tenant="globex")
        body = json.loads(raw.model_dump_json())
        for path, payload in (("/v1/interactions", body), ("/v1/interactions/batch", {"interactions": [body]}),
                              ("/v1/analyze", {"interaction": body}),
                              ("/v1/interactions/redacted", json.loads(s.redactor.redact_interaction(raw).model_dump_json()))):
            r = await gw.post(path, json=payload, headers=H("acme-ingest"))
            assert r.status_code == 403, (path, r.text)
            assert (await gw.post(path, json=payload, headers=H("unbound"))).status_code == 403, path
        spoof = await gw.post("/v1/interactions", json=body, headers=H("globex-ingest", **{"x-convoiq-tenant": "acme"}))
        assert spoof.status_code == 403
        assert s.bus.log == [], "a rejected request publishes nothing"
        mixed = {"interactions": [{**body, "tenant_id": "acme", "interaction_id": "ok-1"}, body]}
        assert (await gw.post("/v1/interactions/batch", json=mixed, headers=H("acme-ingest"))).status_code == 403
        assert s.bus.log == [], "a mixed batch is rejected as a whole"
        del body["tenant_id"]
        assert (await gw.post("/v1/interactions", json=body, headers=H("acme-ingest"))).status_code == 202
        assert s.bus.log and all(e.payload["tenant_id"] == "acme" for _, e in s.bus.log if _ != TOPIC_DLQ)
        assert (await gw.post("/v1/analyze", json={"interaction": body}, headers=H("acme-analyst"))).status_code == 200
    arun(main())


@needs_models
def test_insights_and_interactions_never_cross_tenants(bundle):
    async def main():
        s = make_system(bundle)
        shared = billing(8, 21)
        ids = await load(s, "acme", shared)
        await load(s, "globex", shared[:3])                       # same interaction ids on purpose
        gw = s.client("gateway")

        async def summary(t):
            return (await gw.get("/v1/insights/summary", headers=H(f"{t}-analyst"))).json()
        assert (await summary("acme"))["interactions"]["interactions"] == 8
        assert (await summary("globex"))["interactions"]["interactions"] == 3
        for name in ("summary", "issues", "root-causes", "churn", "compliance", "agents", "towers", "incidents"):
            url = f"/v1/insights/{name}"
            assert (await gw.get(url, headers=H("acme-analyst"))).status_code == 200, name
            for q in ("tenant=globex", "tenant_id=globex", "tenant=acme&tenant=globex"):
                assert (await gw.get(f"{url}?{q}", headers=H("acme-analyst"))).status_code == 403, (name, q)
            assert (await gw.get(url, headers=H("unbound"))).status_code == 403, name
            direct = s.client("analytics")
            assert (await direct.get(f"{url}?tenant=globex", headers=H("acme-analyst"))).status_code == 403, name
            assert (await direct.get(url, headers=H("platform-svc"))).status_code == 403, "service role alone names no tenant"
        n = (await gw.get("/v1/insights/issues", headers=H("globex-analyst"))).json()
        assert sum(r["n"] for r in n) == 3
        mine, theirs = ids[0], ids[5]
        assert (await gw.get(f"/v1/interactions/{mine}", headers=H("globex-analyst"))).json()["analysis"]["tenant_id"] == "globex"
        assert (await gw.get(f"/v1/interactions/{theirs}", headers=H("globex-analyst"))).status_code == 404
        assert (await gw.get(f"/v1/interactions/{theirs}", headers=H("acme-analyst"))).status_code == 200
        assert (await gw.get(f"/v1/interactions/{theirs}", headers=H("globex-analyst", **{"x-convoiq-tenant": "acme"}))).status_code == 403
        assert (await s.client("sim").get("/admin/records/sim_note", headers=H("acme-analyst"))).status_code == 403
    arun(main())


@needs_models
def test_approvals_and_actions_are_tenant_scoped(bundle):
    async def main():
        s = make_system(bundle)
        await load(s, "acme", billing(25, 13))
        gw, broker, sim = s.client("gateway"), s.client("broker"), s.client("sim")
        pending = (await gw.get("/v1/approvals", headers=H("acme-approver"))).json()
        assert pending
        a = pending[0]["action_id"]
        assert (await gw.get("/v1/approvals", headers=H("globex-approver"))).json() == []
        credits = len((await sim.get("/admin/records/sim_credit", headers=H("root"))).json())
        body = {"action_id": a, "approved": True, "approver": "x"}
        for client, key, extra in ((gw, "globex-approver", {}), (broker, "globex-approver", {}), (broker, "globex-service", {}),
                                   (broker, "platform-svc", {"x-convoiq-tenant": "globex"})):
            r = await client.post(f"/v1/approvals/{a}", json=body, headers=H(key, **extra))
            assert r.status_code == 404, (key, r.text)
        for client, key, extra in ((gw, "globex-approver", {"x-convoiq-tenant": "acme"}), (broker, "platform-svc", {}), (gw, "unbound", {})):
            assert (await client.post(f"/v1/approvals/{a}", json=body, headers=H(key, **extra))).status_code == 403, key
        assert len((await sim.get("/admin/records/sim_credit", headers=H("root"))).json()) == credits, "no cross-tenant side effect"
        ok = await gw.post(f"/v1/approvals/{a}", json=body, headers=H("acme-approver"))
        assert ok.status_code == 200 and ok.json()["status"] == "EXECUTED" and ok.json()["tenant_id"] == "acme", ok.text
        for url, key in (("/admin/kill-switch", "acme-admin"),):
            assert (await broker.post(url, json={"enabled": True}, headers=H(key))).status_code == 403
        assert (await broker.post("/admin/kill-switch", json={"enabled": False}, headers=H("root"))).status_code == 200
    arun(main())


@needs_models
def test_credit_ledger_and_reconcile_are_tenant_scoped(bundle):
    async def main():
        s = make_system(bundle)
        broker_store, handle = s.broker.app.state.store, s.broker.app.state.handle
        pid = "same-pseudonym"
        await broker_store.put("credit_ledger", "acme:" + pid, {"entries": [{"ts": "2999-01-01T00:00:00+00:00", "amount": 1e6}]})

        def credit(tenant):
            return ActionRequest.build("i-1", ActionType.BSS_CREDIT, {"ctx": {"identity_verified": True}}, tenant_id=tenant, amount_usd=20.0,
                                       evidence=["turn:1"], customer_pseudo_id=pid)
        await s.sim.app.state.sim.seed_customer(pid, {}, [])
        assert (await handle(credit("acme"))).status == ActionStatus.BLOCKED_BY_POLICY
        assert (await handle(credit("globex"))).status == ActionStatus.EXECUTED, "another tenant's spend must not count"
        for t in ("acme", "globex"):
            a = ActionRequest.build(f"d-{t}", ActionType.CRM_NOTE, {"note": "n"}, tenant_id=t)
            await broker_store.put("actions", f"{t}:{a.action_id}", {"request": a.model_dump(mode="json"), "status": "DEFERRED", "attempts": 1})
        broker = s.client("broker")
        assert (await broker.post("/v1/reconcile", headers=H("acme-service"))).json()["retried"] == 1
        assert (await broker.post("/v1/reconcile", headers=H("platform-svc"))).json()["retried"] == 1
        assert (await broker.post("/v1/reconcile", headers=H("unbound"))).status_code == 403
    arun(main())


@needs_models
def test_push_events_are_checked_against_the_identity_and_must_name_a_tenant(bundle):
    async def main():
        s = make_system(bundle)
        act = ActionRequest.build("i-9", ActionType.CRM_NOTE, {"note": "n"}, tenant_id="acme")
        ev = make_event("action.proposed", act.model_dump(mode="json"), "test")
        broker = s.client("broker")
        for key in ("globex-service", "unbound"):
            assert (await broker.post("/pubsub/actions", json=encode_push(ev), headers=H(key))).status_code == 403, key
        assert (await broker.post("/pubsub/actions", json=encode_push(ev), headers=H("acme-service"))).status_code == 204
        bare = act.model_dump(mode="json")
        del bare["tenant_id"]
        await s.bus.publish(TOPIC_ACTIONS_PROPOSED, make_event("action.proposed", bare, "test"))
        assert any("tenant_id" in e.payload["reason"] for e in s.bus.events(TOPIC_DLQ)), "no silent default tenant"
        poison = encode_push(make_event("action.proposed", bare, "test"))
        assert (await broker.post("/pubsub/actions", json=poison, headers=H("platform-svc"))).status_code == 204, "ack, do not redeliver"
        assert (await broker.post("/pubsub/actions", json=poison, headers=H("unbound"))).status_code == 403
    arun(main())


@needs_models
def test_hitl_incidents_and_drift_are_per_tenant(bundle):
    async def main():
        s = make_system(bundle)
        await load(s, "acme", generate(60, seed=31))
        orch, mon = s.client("orchestrator"), s.client("monitor")
        assert (await orch.get("/v1/hitl/pending", headers=H("globex-analyst"))).json() == []
        mine = (await orch.get("/v1/hitl/pending", headers=H("acme-analyst"))).json()
        assert mine and all(d["tenant_id"] == "acme" for d in mine)
        rid = mine[0]["review_id"]
        assert (await orch.post(f"/v1/hitl/{rid}", json={}, headers=H("globex-analyst"))).status_code == 404
        assert (await orch.get("/v1/hitl/stats", headers=H("globex-analyst"))).json()["pending"] == 0
        assert any(t == TOPIC_ENRICHED for t, _ in s.bus.log)
        assert set(s.monitor.app.state.detectors) <= {"default", "acme"}
        assert (await mon.post("/v1/drift/run?tenant=acme", headers=H("globex-service"))).status_code == 403
        assert [r["tenant_id"] for r in (await mon.post("/v1/drift/run", headers=H("platform-svc"))).json()["reports"]] == ["acme"]
        assert (await mon.get("/v1/drift/latest", headers=H("globex-analyst"))).json() == {"status": "none"}
        assert (await mon.get("/v1/drift/latest", headers=H("acme-analyst"))).json()["tenant_id"] == "acme"
        assert (await mon.get("/v1/incidents", headers=H("unbound"))).status_code == 403
    arun(main())


@needs_models
def test_privacy_and_stage_routes_reject_other_tenants(bundle):
    async def main():
        s = make_system(bundle)
        conv = billing(1, 5)[0]
        raw = corpus_to_raw(conv, tenant="acme")
        red_client = s.client("redaction")
        body = json.loads(raw.model_dump_json())
        assert (await red_client.post("/v1/redact", json=body, headers=H("globex-ingest"))).status_code == 403
        red = await red_client.post("/v1/redact", json=body, headers=H("acme-ingest"))
        assert red.status_code == 200, red.text
        enr = await s.client("enrichment").post("/v1/enrich", json={"interaction": red.json()}, headers=H("globex-ingest"))
        assert enr.status_code == 403
        enr = await s.client("enrichment").post("/v1/enrich", json={"interaction": red.json()}, headers=H("acme-ingest"))
        orch = s.client("orchestrator")
        assert (await orch.post("/v1/analyze", json={"interaction": enr.json()}, headers=H("globex-analyst"))).status_code == 403
        token = TOKEN_RE.search(red.text).group(0)
        ask = {"token": token, "purpose": "test"}
        assert (await red_client.post("/v1/reidentify", json=ask, headers=H("globex-admin"))).status_code == 404
        gone = await red_client.post("/v1/erase", json={"pseudo_id": red.json()["customer_pseudo_id"]}, headers=H("globex-admin"))
        assert gone.json()["tokens_erased"] == 0
        assert (await red_client.post("/v1/reidentify", json=ask, headers=H("acme-admin"))).status_code == 200
    arun(main())
