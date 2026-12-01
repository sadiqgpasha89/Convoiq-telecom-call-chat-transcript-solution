"""Action connectors: the only code that writes to enterprise systems (CRM / OSS / BSS / fraud tooling).

Contract: ``execute`` must be *idempotent on action_id* (we pass it as the Idempotency-Key) and returns a typed
result; transient failures are ``retryable=True`` so the broker can DEFER and reconcile instead of losing the action.
The real-system connectors implement public REST shapes (Salesforce sObjects, ServiceNow Table API) but have NOT
been exercised against live tenants from this repository - treat them as integration scaffolds (docs/INTEGRATIONS.md).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from convoiq.config import Settings, csv_list, get_settings
from convoiq.contracts import ActionRequest, ActionType
from convoiq.platform.resilience import CircuitBreaker, retry

RETRYABLE_4XX = {408, 425, 429}          # request timeout, too early, rate limited: try again; every other 4xx is a refusal
_SAFE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,80}")


@dataclass
class ConnectorResult:
    ok: bool
    external_ref: str | None = None
    message: str = ""
    retryable: bool = False
    target: str = ""


class Connector(Protocol):
    name: str
    idempotent: bool          # PROVEN to apply one Idempotency-Key at most once (an abandoned call may then be repeated blindly)
    def supports(self, t: ActionType) -> bool: ...
    async def execute(self, action: ActionRequest) -> ConnectorResult: ...


class DryRunConnector:
    name = "dryrun"
    idempotent = True

    def supports(self, t: ActionType) -> bool:
        return True

    async def execute(self, action: ActionRequest) -> ConnectorResult:
        return ConnectorResult(True, f"dryrun:{action.action_id[:12]}", "dry-run: no external side effects", target="dryrun")


class _RestBase:
    name = "rest"
    types: set[ActionType] = set()
    idempotent = False                       # becomes True only for names in CONVOIQ_IDEMPOTENT_CONNECTORS (proven in a vendor sandbox)
    health_path = "/"                        # authenticated GET used by the enablement preflight; vendors override

    def __init__(self, base_url: str, token: str = "", settings: Settings | None = None, client: httpx.AsyncClient | None = None):
        s = settings or get_settings()
        self.base, self.token = base_url.rstrip("/"), token
        self.client = client or httpx.AsyncClient(timeout=s.connector_timeout_s)
        self.breaker = CircuitBreaker(self.name, s.circuit_fail_threshold, s.circuit_reset_s)
        self.idempotent = type(self).idempotent or self.name in csv_list(s.idempotent_connectors)

    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    async def health(self) -> tuple[bool, str]:
        """Is the target reachable with these credentials?  A 401/403 means missing scope or a bad token, not an outage."""
        try:
            r = await self.client.get(self.base + self.health_path, headers=self.auth_headers())
        except Exception as e:
            return False, f"unreachable: {type(e).__name__}"
        if r.status_code in (401, 403):
            return False, f"credentials rejected (HTTP {r.status_code})"
        return (r.status_code < 500), f"HTTP {r.status_code}"

    async def _lookup(self, path: str, params: dict[str, str]) -> tuple[Any, ConnectorResult | None]:
        """Read used to detect an earlier delivery.  -> (data, None), or (None, the failure to hand back to the broker).

        A refused credential is permanent; anything else that stops us checking is retryable, because writing without knowing
        whether an earlier attempt landed could duplicate the side effect.
        """
        try:
            r = await self.client.get(self.base + path, params=params, headers=self.auth_headers())
        except Exception as e:
            return None, ConnectorResult(False, None, f"lookup failed: {type(e).__name__}", retryable=True, target=self.name)
        if r.status_code in (401, 403):
            return None, ConnectorResult(False, None, f"HTTP {r.status_code} (credentials or scope rejected)", retryable=False, target=self.name)
        if r.status_code != 200:
            return None, ConnectorResult(False, None, f"lookup returned HTTP {r.status_code}", retryable=True, target=self.name)
        try:
            return r.json(), None
        except ValueError:
            return None, ConnectorResult(False, None, "lookup returned invalid JSON", retryable=True, target=self.name)

    def supports(self, t: ActionType) -> bool:
        return t in self.types

    def _headers(self, action: ActionRequest) -> dict[str, str]:
        return {"Idempotency-Key": action.action_id, "Content-Type": "application/json", "X-Interaction-Id": action.interaction_id,
                **self.auth_headers()}

    async def _post(self, path: str, body: dict, action: ActionRequest, ref_key: str = "id") -> ConnectorResult:
        async def once() -> httpx.Response:
            r = await self.client.post(self.base + path, json=body, headers=self._headers(action))
            if r.status_code >= 500 or r.status_code in RETRYABLE_4XX:
                raise httpx.HTTPStatusError("transient", request=r.request, response=r)
            return r

        try:
            r = await self.breaker.call(lambda: retry(once, attempts=3, base=0.2, name=self.name))
        except Exception as e:
            return ConnectorResult(False, None, f"{type(e).__name__}", retryable=True, target=self.name)
        if r.status_code >= 400:
            kind = " (credentials or scope rejected)" if r.status_code in (401, 403) else ""
            return ConnectorResult(False, None, f"HTTP {r.status_code}{kind}", retryable=False, target=self.name)
        try:
            data = r.json() if r.content else {}
        except ValueError:
            data = {}
        if isinstance(data.get("result"), dict):          # ServiceNow wraps the record: {"result": {"sys_id": ...}}
            data = data["result"]
        ref = str(data.get(ref_key) or data.get("sys_id") or data.get("id") or data.get("ref") or "")
        if not ref and r.status_code != 204:
            return ConnectorResult(False, None, "accepted but no reference returned", retryable=True, target=self.name)
        return ConnectorResult(True, ref, "ok", target=self.name)


class SimulatedConnector(_RestBase):
    """Talks to the bundled telecom-sim service (also the contract the real connectors are tested against)."""
    name = "telecom-sim"
    types = set(ActionType)
    idempotent = True                        # SimBackend de-duplicates on the key

    async def execute(self, action: ActionRequest) -> ConnectorResult:
        pid = action.customer_pseudo_id or "unknown"
        t = action.type
        p = {k: v for k, v in action.params.items() if k != "ctx"}
        if t == ActionType.BSS_CREDIT:
            return await self._post(f"/bss/customers/{pid}/credits", {"amount_usd": action.amount_usd, **p}, action, "credit_id")
        if t == ActionType.RETENTION_OFFER:
            return await self._post(f"/bss/customers/{pid}/offers", p, action, "offer_id")
        if t == ActionType.OSS_TICKET:
            return await self._post("/oss/tickets", p, action, "ticket_id")
        if t == ActionType.CRM_NOTE:
            return await self._post(f"/crm/cases/{action.interaction_id}/notes", {"note": p.get("note", ""), "meta": p}, action, "note_id")
        if t in (ActionType.ESCALATE_FRAUD, ActionType.ESCALATE_HUMAN):
            return await self._post("/escalations", {"kind": t.value, "interaction_id": action.interaction_id, **p}, action, "escalation_id")
        return await self._post("/callbacks", {"interaction_id": action.interaction_id, **p}, action, "callback_id")


class SalesforceConnector(_RestBase):
    """CRM_NOTE -> Salesforce CaseComment on the Case whose external-id field equals the interaction id.

    Salesforce does not honour ``Idempotency-Key``: a repeat is detected by looking for the ``[convoiq:<action_id>]`` marker in the
    case's comments before inserting.  That narrows, but cannot close, the race between two concurrent first attempts, so the
    connector stays ``idempotent = False`` until a sandbox run shows otherwise.
    """
    name = "salesforce"
    types = {ActionType.CRM_NOTE, ActionType.ESCALATE_HUMAN, ActionType.CALLBACK_SCHEDULE}
    health_path = "/services/data/v60.0/limits"
    case_field = "ConvoIQ_Interaction_Id__c"   # external-id field on Case (create it in the org; see docs/INTEGRATIONS.md)

    @staticmethod
    def _records(data: Any) -> list[dict]:
        return list(data.get("records") or []) if isinstance(data, dict) else []

    async def execute(self, action: ActionRequest) -> ConnectorResult:
        if not _SAFE_ID.fullmatch(action.interaction_id) or not _SAFE_ID.fullmatch(action.action_id):
            return ConnectorResult(False, None, "identifier not safe for a SOQL query", retryable=False, target=self.name)
        q = "/services/data/v60.0/query"
        found, err = await self._lookup(q, {"q": f"SELECT Id FROM Case WHERE {self.case_field} = '{action.interaction_id}' LIMIT 1"})
        if err:                                 # could not look: not the same as "no such case"
            return err
        case = self._records(found)
        if not case:
            return ConnectorResult(False, None, "no Case carries this interaction id", retryable=False, target=self.name)
        case_id = case[0]["Id"]
        marker = f"[convoiq:{action.action_id}]"
        seen, err = await self._lookup(q, {"q": f"SELECT Id FROM CaseComment WHERE ParentId = '{case_id}' AND CommentBody LIKE '%{marker}%' LIMIT 1"})
        if err:                                 # cannot rule out an earlier delivery: do not risk a second comment
            return err
        earlier = self._records(seen)
        if earlier:
            return ConnectorResult(True, earlier[0]["Id"], "already applied", target=self.name)
        text = str(action.params.get("note") or action.rationale)[:3900 - len(marker) - 1]
        return await self._post("/services/data/v60.0/sobjects/CaseComment",
                                {"ParentId": case_id, "CommentBody": f"{text} {marker}", "IsPublished": False}, action)


class ServiceNowConnector(_RestBase):
    """OSS_TICKET / ESCALATE_FRAUD -> ServiceNow Table API incident.

    The Table API ignores ``Idempotency-Key``; the action id is stored in ``correlation_id`` and looked up before a POST, which
    narrows (but does not close) the race between concurrent first attempts.  Hence ``idempotent`` stays False until proven.
    """
    name = "servicenow"
    types = {ActionType.OSS_TICKET, ActionType.ESCALATE_FRAUD}
    health_path = "/api/now/table/incident?sysparm_limit=1&sysparm_fields=sys_id"

    async def execute(self, action: ActionRequest) -> ConnectorResult:
        p = action.params
        if _SAFE_ID.fullmatch(action.action_id):
            found, err = await self._lookup("/api/now/table/incident", {"sysparm_query": f"correlation_id={action.action_id}",
                                                                        "sysparm_limit": "1", "sysparm_fields": "sys_id"})
            if err:                              # cannot rule out an earlier delivery: do not risk a second incident
                return err
            rows = found.get("result") if isinstance(found, dict) else None
            if rows:
                return ConnectorResult(True, str(rows[0].get("sys_id", "")), "already applied", target=self.name)
        body = {"short_description": f"[ConvoIQ] {action.type.value} {p.get('tower_id', '')}".strip(),
                "description": action.rationale, "category": "network" if action.type == ActionType.OSS_TICKET else "security",
                "urgency": "2", "correlation_id": action.action_id}
        return await self._post("/api/now/table/incident", body, action, "sys_id")


class BillingConnector(_RestBase):
    """BSS_CREDIT / RETENTION_OFFER -> billing platform adjustments API (shape is tenant-specific; adapt mapping here)."""
    name = "billing"
    types = {ActionType.BSS_CREDIT, ActionType.RETENTION_OFFER}

    async def execute(self, action: ActionRequest) -> ConnectorResult:
        pid = action.customer_pseudo_id
        if action.type == ActionType.BSS_CREDIT:
            return await self._post(f"/v1/accounts/{pid}/adjustments", {"type": "CREDIT", "amount": action.amount_usd, "reason": action.params.get("reason")}, action)
        return await self._post(f"/v1/accounts/{pid}/promotions", {"discount_pct": action.params.get("discount_pct"), "months": action.params.get("months")}, action)


class ConnectorRouter:
    def __init__(self, connectors: list[Connector]):
        self.connectors = connectors

    def for_action(self, t: ActionType) -> Connector | None:
        return next((c for c in self.connectors if c.supports(t)), None)


def make_router(settings: Settings | None = None, client: httpx.AsyncClient | None = None) -> ConnectorRouter:
    s = settings or get_settings()
    if s.connector_mode == "dryrun":
        return ConnectorRouter([DryRunConnector()])
    if s.connector_mode == "real":
        cs: list[Connector] = []
        if s.servicenow_url:
            cs.append(ServiceNowConnector(s.servicenow_url, s.servicenow_token, s, client))
        if s.billing_url:
            cs.append(BillingConnector(s.billing_url, s.billing_token, s, client))
        if s.salesforce_url:
            cs.append(SalesforceConnector(s.salesforce_url, s.salesforce_token, s, client))
        return ConnectorRouter(cs)
    token = s.service_api_key if s.auth_mode == "apikey" else ""
    return ConnectorRouter([SimulatedConnector(s.telecom_sim_url, token, s, client)])
