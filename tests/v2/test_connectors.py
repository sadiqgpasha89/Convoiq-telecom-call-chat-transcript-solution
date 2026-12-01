"""Connector contract suite against fake vendors, plus the per-tenant enablement gate.

The fakes follow the public shapes of each vendor's API (ServiceNow wraps results in {"result": ...}; Salesforce answers SOQL with
{"records": [...]}) but they are NOT the vendors: passing here is a regression check, not certification.  Certification runs the
same ``run_contract`` against a vendor sandbox - see ``tests/v2/test_connector_sandbox.py``."""
from __future__ import annotations

import json
import re
import urllib.parse

import httpx
import pytest

from convoiq.config import Settings
from convoiq.connectors import BillingConnector, SalesforceConnector, ServiceNowConnector
from convoiq.connectors.contract import run_contract
from convoiq.connectors.enablement import preflight
from convoiq.contracts import ActionRequest, ActionStatus, ActionType

from .conftest import arun
from .test_action_concurrency import System, credit

TOKEN = "sandbox-token-0123456789"
S = Settings(env="local", auth_mode="none", circuit_fail_threshold=50)


class Vendor:
    """Shared fake: bearer auth, an outage switch, and a log of every request."""

    def __init__(self, token=TOKEN):
        self.token, self.down, self.requests = token, False, []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle), base_url="https://vendor.test")

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.requests.append((req.method, req.url.path))
        if req.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"error": "unauthorized"})
        if self.down:
            return httpx.Response(503, json={"error": "unavailable"})
        return self.route(req)

    def route(self, req):          # pragma: no cover - overridden
        raise NotImplementedError


class FakeServiceNow(Vendor):
    """Table API. Ignores Idempotency-Key, like the real thing; correlation_id is the only de-duplication handle."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.rows: list[dict] = []

    def route(self, req):
        if req.url.path != "/api/now/table/incident":
            return httpx.Response(404)
        if req.method == "GET":
            q = dict(urllib.parse.parse_qsl(req.url.query.decode()))
            m = re.fullmatch(r"correlation_id=(.+)", q.get("sysparm_query", ""))
            rows = [r for r in self.rows if not m or r["correlation_id"] == m.group(1)][: int(q.get("sysparm_limit", "10"))]
            return httpx.Response(200, json={"result": [{"sys_id": r["sys_id"]} for r in rows]})
        body = json.loads(req.content)
        row = {**body, "sys_id": f"sn{len(self.rows) + 1:030d}"}
        self.rows.append(row)
        return httpx.Response(201, json={"result": {"sys_id": row["sys_id"], "number": f"INC{len(self.rows):07d}"}})

    def count(self, a):
        return sum(r["correlation_id"] == a.action_id for r in self.rows)


class FakeSalesforce(Vendor):
    def __init__(self, interactions=(), **kw):
        super().__init__(**kw)
        self.cases = {i: f"500{n:015d}" for n, i in enumerate(interactions, 1)}
        self.comments: list[dict] = []

    def route(self, req):
        path = req.url.path
        if path.endswith("/query"):
            soql = dict(urllib.parse.parse_qsl(req.url.query.decode()))["q"]
            if "FROM Case WHERE" in soql:
                iid = re.search(r"= '([^']+)'", soql).group(1)
                return httpx.Response(200, json={"records": [{"Id": self.cases[iid]}] if iid in self.cases else []})
            marker = re.search(r"LIKE '%(.+)%'", soql).group(1)
            hit = [c for c in self.comments if marker in c["CommentBody"]]
            return httpx.Response(200, json={"records": [{"Id": c["Id"]} for c in hit[:1]]})
        if path.endswith("/sobjects/CaseComment") and req.method == "POST":
            c = {**json.loads(req.content), "Id": f"00a{len(self.comments) + 1:015d}"}
            self.comments.append(c)
            return httpx.Response(201, json={"id": c["Id"], "success": True, "errors": []})
        return httpx.Response(200, json={})

    def count(self, a):
        return sum(f"[convoiq:{a.action_id}]" in c["CommentBody"] for c in self.comments)


class FakeBilling(Vendor):
    """Adjustments API.  ``honours_key`` False models a vendor that would double-credit on a retry."""

    def __init__(self, honours_key=True, **kw):
        super().__init__(**kw)
        self.honours_key, self.rows, self.by_key = honours_key, [], {}

    def route(self, req):
        key = req.headers.get("idempotency-key")
        if self.honours_key and key in self.by_key:
            return httpx.Response(200, json=self.by_key[key])
        row = {"id": f"adj-{len(self.rows) + 1}", "key": key}
        self.rows.append(row)
        self.by_key[key] = {"id": row["id"]}
        return httpx.Response(201, json={"id": row["id"]})

    def count(self, a):
        return sum(r["key"] == a.action_id for r in self.rows)


def mk(i: int, t: ActionType) -> ActionRequest:
    p = {"tower_id": f"T{i}"} if t == ActionType.OSS_TICKET else {"reason": "outage"}
    return ActionRequest.build(f"int-{i}", t, p, rationale="contract", customer_pseudo_id="cust-1", amount_usd=5.0 if t == ActionType.BSS_CREDIT else None)


def contract(make, vendor, t, **kw):
    async def side_effects(a):
        return vendor.count(a)

    async def broken():
        v = type(vendor)()
        v.down = True
        return make(v, token=TOKEN)

    return arun(run_contract(make(vendor, token=TOKEN), t, mk, side_effects, lambda: make(vendor, token="wrong"), broken, **kw))


def sn(v, token):
    return ServiceNowConnector("https://vendor.test", token, S, v.client)


def sf(v, token):
    return SalesforceConnector("https://vendor.test", token, S, v.client)


def bill(v, token):
    return BillingConnector("https://vendor.test", token, S, v.client)


def test_servicenow_meets_the_contract_and_deduplicates_on_correlation_id():
    v = FakeServiceNow()
    rep = contract(sn, v, ActionType.OSS_TICKET)
    assert rep.ok, rep.failed
    assert not rep.skipped and len(rep.passed) == 7
    assert len([r for r in v.rows]) == 2          # two distinct actions, each created once despite the repeat


def test_salesforce_meets_the_contract_and_finds_the_case_by_external_id():
    class V(FakeSalesforce):
        def __init__(self, **kw):
            super().__init__(interactions=("int-1", "int-2", "int-3", "int-4"), **kw)
    v = V()
    rep = contract(sf, v, ActionType.CRM_NOTE)
    assert rep.ok, rep.failed


def test_salesforce_refuses_when_no_case_matches_and_never_writes():
    v = FakeSalesforce(interactions=())
    r = arun(sf(v, TOKEN).execute(mk(1, ActionType.CRM_NOTE)))
    assert not r.ok and not r.retryable and "no Case" in r.message and v.comments == []


def test_salesforce_rejects_identifiers_that_could_alter_the_query():
    v = FakeSalesforce(interactions=("x",))
    a = ActionRequest.build("x' OR Id != '", ActionType.CRM_NOTE, {}, rationale="r")
    r = arun(sf(v, TOKEN).execute(a))
    assert not r.ok and not r.retryable and v.requests == []


def test_billing_meets_the_contract_when_the_vendor_honours_the_idempotency_key():
    rep = contract(bill, FakeBilling(), ActionType.BSS_CREDIT)
    assert rep.ok, rep.failed


def test_the_suite_catches_a_vendor_that_would_double_credit():
    rep = contract(bill, FakeBilling(honours_key=False), ActionType.BSS_CREDIT)
    assert not rep.ok and any("duplicate" in f for f in rep.failed)


def test_error_semantics():
    v = FakeServiceNow()
    c = sn(v, TOKEN)
    for status, retryable in [(401, False), (403, False), (404, False), (409, False), (422, False), (408, True), (425, True),
                              (429, True), (500, True), (503, True)]:
        v.route = lambda req, s=status: httpx.Response(s) if req.method == "POST" else httpx.Response(200, json={"result": []})
        r = arun(c.execute(mk(status, ActionType.OSS_TICKET)))
        assert not r.ok and r.retryable is retryable, (status, r)
    v.route = lambda req: httpx.Response(200, json={}) if req.method == "POST" else httpx.Response(200, json={"result": []})
    assert arun(c.execute(mk(9, ActionType.OSS_TICKET))).retryable      # accepted without a reference: outcome unknown
    transport_error = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectTimeout("t"))))
    r = arun(ServiceNowConnector("https://vendor.test", TOKEN, S, transport_error).execute(mk(1, ActionType.OSS_TICKET)))
    assert not r.ok and r.retryable                                      # a timeout may have been applied remotely


# ------------------------------------------------------------------------------------------ enablement
def real(**kw):
    return Settings(env="local", auth_mode="none", connector_mode="real", **kw)


def test_preflight_lists_every_reason_a_connector_cannot_be_enabled():
    s = Settings(env="dev", connector_mode="real")
    c = BillingConnector("http://insecure.test", "", s, FakeBilling().client)
    problems = arun(preflight(c, [ActionType.BSS_CREDIT, ActionType.OSS_TICKET], s))
    text = " | ".join(problems)
    assert "certification gate" in text and "does not support oss_ticket" in text.lower() or "does not support OSS_TICKET" in text
    assert "not proven idempotent" in text and "no credential" in text and "https" in text
    assert arun(preflight(c, [], s)) == ["the action-type allow-list is empty"]


def test_preflight_passes_only_when_certified_idempotent_credentialed_and_healthy():
    s = real(certified_connectors="billing", idempotent_connectors="billing")
    v = FakeBilling()
    v.route = lambda req: httpx.Response(200, json={})
    c = BillingConnector("https://vendor.test", TOKEN, s, v.client)
    assert c.idempotent and arun(preflight(c, [ActionType.BSS_CREDIT], s)) == []
    v.token = "rotated"                                                  # the vendor now rejects our credential
    assert "credentials rejected" in " ".join(arun(preflight(c, [ActionType.BSS_CREDIT], s)))
    v.token, v.down = TOKEN, True
    assert "health check failed" in " ".join(arun(preflight(c, [ActionType.BSS_CREDIT], s)))


def test_real_mode_blocks_until_enabled_per_tenant_and_action_type_then_applies_once():
    v = FakeServiceNow()
    s = real(certified_connectors="servicenow")
    conn = ServiceNowConnector("https://vendor.test", TOKEN, s, v.client)
    x = System(conn, **s.model_dump(include={"connector_mode", "certified_connectors"}))
    a = ActionRequest.build("i-1", ActionType.OSS_TICKET, {"tower_id": "T9"}, rationale="outage", evidence=["turn:1"])

    r = arun(x.handle(a))
    assert r.status == ActionStatus.BLOCKED_BY_POLICY and "not enabled" in r.message and v.rows == []      # nothing left the building

    denied = arun(x.http.post("/v1/connectors/enable", json={"connector": "servicenow", "action_types": ["ESCALATE_FRAUD", "OSS_TICKET"]}))
    assert denied.status_code == 200                                                                       # supported, certified, healthy
    other = arun(x.http.post("/v1/connectors/enable", json={"connector": "salesforce", "action_types": ["CRM_NOTE"]}))
    assert other.status_code == 404
    status = arun(x.http.get("/v1/connectors")).json()[0]
    assert status["certified"] and sorted(status["enabled_action_types"]) == ["ESCALATE_FRAUD", "OSS_TICKET"]

    arun(x.http.post("/v1/connectors/disable", json={"connector": "servicenow", "action_types": ["OSS_TICKET"], "reason": "incident"}))
    b = ActionRequest.build("i-2", ActionType.OSS_TICKET, {"tower_id": "T8"}, rationale="outage", evidence=["turn:1"])
    assert arun(x.handle(b)).status == ActionStatus.BLOCKED_BY_POLICY                                      # disabled again
    audit = arun(x.store.list("connector_enablement_audit"))
    assert [e["action"] for e in sorted(audit, key=lambda e: e["ts"])] == ["enable", "disable"]


def test_enable_is_refused_for_an_uncertified_connector_and_the_refusal_is_audited():
    v = FakeServiceNow()
    conn = ServiceNowConnector("https://vendor.test", TOKEN, real(), v.client)
    x = System(conn, connector_mode="real")
    r = arun(x.http.post("/v1/connectors/enable", json={"connector": "servicenow", "action_types": ["OSS_TICKET"]}))
    assert r.status_code == 422 and "certification gate" in json.dumps(r.json())
    assert [e["action"] for e in arun(x.store.list("connector_enablement_audit"))] == ["enable-denied"]
    a = ActionRequest.build("i-1", ActionType.OSS_TICKET, {"tower_id": "T1"}, rationale="o", evidence=["turn:1"])
    assert arun(x.handle(a)).status == ActionStatus.BLOCKED_BY_POLICY and v.rows == []


def test_simulated_and_dryrun_modes_are_not_gated():
    x = System()                                                         # the default: simulated connector, no enablement needed
    assert arun(x.handle(credit(1, 10.0))).status == ActionStatus.EXECUTED
    assert Settings().connector_mode == "simulated"                      # the default stays non-production


def test_enablement_is_tenant_scoped():
    v = FakeServiceNow()
    s = real(certified_connectors="servicenow")
    conn = ServiceNowConnector("https://vendor.test", TOKEN, s, v.client)
    x = System(conn, connector_mode="real", certified_connectors="servicenow")
    assert arun(x.http.post("/v1/connectors/enable", json={"connector": "servicenow", "action_types": ["OSS_TICKET"]})).status_code == 200
    other = ActionRequest.build("i-1", ActionType.OSS_TICKET, {"tower_id": "T1"}, tenant_id="globex", rationale="o", evidence=["turn:1"])
    assert arun(x.handle(other)).status == ActionStatus.BLOCKED_BY_POLICY      # default tenant's enablement does not extend to globex
    own = ActionRequest.build("i-2", ActionType.OSS_TICKET, {"tower_id": "T2"}, rationale="o", evidence=["turn:1"])
    assert arun(x.handle(own)).status == ActionStatus.EXECUTED


@pytest.mark.parametrize("name", ["simulated", "dryrun", "real"])
def test_connector_mode_default_is_never_real(name):
    assert Settings().connector_mode != "real" and Settings(connector_mode=name).connector_mode == name
