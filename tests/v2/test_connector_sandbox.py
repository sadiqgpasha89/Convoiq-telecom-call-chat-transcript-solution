"""Certification run against a REAL vendor sandbox.  Skipped unless the sandbox is configured; never runs against production.

    CONVOIQ_SANDBOX_SERVICENOW_URL=https://<dev-instance>.service-now.com CONVOIQ_SANDBOX_SERVICENOW_TOKEN=<oauth bearer> \
        pytest tests/v2/test_connector_sandbox.py -k servicenow -v

Salesforce needs a sandbox org with the Case external-id field (``ConvoIQ_Interaction_Id__c``) and four Cases whose value is
``sandbox-int-1`` .. ``sandbox-int-4``.  A passing run is the evidence cited when adding the connector to CONVOIQ_CERTIFIED_CONNECTORS
(and, once duplicate delivery was shown to be harmless under concurrency, CONVOIQ_IDEMPOTENT_CONNECTORS).  See docs/INTEGRATIONS.md.
"""
from __future__ import annotations

import os
import uuid

import httpx
import pytest

from convoiq.config import Settings
from convoiq.connectors import SalesforceConnector, ServiceNowConnector
from convoiq.connectors.contract import run_contract
from convoiq.contracts import ActionRequest, ActionType

from .conftest import arun

RUN = uuid.uuid4().hex[:8]          # makes this run's records identifiable (and removable) in the sandbox
S = Settings(env="local", auth_mode="none")


def creds(name: str):
    url, token = os.getenv(f"CONVOIQ_SANDBOX_{name}_URL"), os.getenv(f"CONVOIQ_SANDBOX_{name}_TOKEN")
    if not (url and token):
        pytest.skip(f"CONVOIQ_SANDBOX_{name}_URL / _TOKEN not set: no sandbox to certify against")
    if any(w in url.lower() for w in ("prod", "login.salesforce.com")):
        pytest.fail("refusing to run the certification suite against what looks like a production host")
    return url, token


def test_servicenow_sandbox_contract():
    url, token = creds("SERVICENOW")

    def make(i, t):
        return ActionRequest.build(f"sandbox-{RUN}-{i}", t, {"tower_id": f"SANDBOX-{RUN}-{i}"}, rationale="ConvoIQ certification run")

    async def count(a):
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{url}/api/now/table/incident", headers={"Authorization": f"Bearer {token}"},
                            params={"sysparm_query": f"correlation_id={a.action_id}", "sysparm_fields": "sys_id"})
            return len(r.json()["result"])

    rep = arun(run_contract(ServiceNowConnector(url, token, S), ActionType.OSS_TICKET, make, count,
                            lambda: ServiceNowConnector(url, "invalid-token", S)))
    assert rep.ok, rep.failed


def test_salesforce_sandbox_contract():
    url, token = creds("SALESFORCE")

    def make(i, t):
        a = ActionRequest.build(f"sandbox-int-{i}", t, {"note": "ConvoIQ certification run"}, rationale="certification")
        return a.model_copy(update={"action_id": f"{RUN}-{i}"})

    async def count(a):
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{url}/services/data/v60.0/query", headers={"Authorization": f"Bearer {token}"},
                            params={"q": f"SELECT Id FROM CaseComment WHERE CommentBody LIKE '%[convoiq:{a.action_id}]%'"})
            return len(r.json()["records"])

    rep = arun(run_contract(SalesforceConnector(url, token, S), ActionType.CRM_NOTE, make, count,
                            lambda: SalesforceConnector(url, "invalid-token", S)))
    assert rep.ok, rep.failed
