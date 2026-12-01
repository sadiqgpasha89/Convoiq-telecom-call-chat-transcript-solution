"""Per-tenant, per-action-type enablement of a real connector (docs/INTEGRATIONS.md).

With ``CONNECTOR_MODE=real`` nothing reaches a vendor system until an admin has enabled that connector for that tenant and
action type.  Enabling is audited and only succeeds when the preflight passes:

* the connector has passed its certification gate (``CONVOIQ_CERTIFIED_CONNECTORS``, set after the sandbox contract suite),
* credentials are configured, the base URL is https outside local development, and a live call is accepted with them,
* every requested action type is one the connector supports (the allow-list), and money-moving types need a connector that is
  proven idempotent (``CONVOIQ_IDEMPOTENT_CONNECTORS``).
"""
from __future__ import annotations

from datetime import UTC, datetime

from convoiq.config import Settings, csv_list
from convoiq.contracts import ActionType
from convoiq.tenancy import tkey

COLL = "connector_enablement"
AUDIT = "connector_enablement_audit"
MONEY = {ActionType.BSS_CREDIT, ActionType.RETENTION_OFFER}


def ekey(tenant: str, connector: str, action_type: str) -> str:
    return tkey(tenant, f"{connector}:{action_type}")


async def is_enabled(store, tenant: str, connector: str, action_type: ActionType) -> bool:
    rec = await store.get(COLL, ekey(tenant, connector, action_type.value))
    return bool(rec and rec.get("enabled"))


async def preflight(conn, action_types: list[ActionType], s: Settings) -> list[str]:
    """Problems that must be fixed before this connector may act for a tenant.  Empty = ready."""
    problems: list[str] = []
    name = getattr(conn, "name", "?")
    if not action_types:
        return ["the action-type allow-list is empty"]
    if name not in csv_list(s.certified_connectors):
        problems.append(f"{name} has not passed its certification gate (sandbox contract suite; then set CONVOIQ_CERTIFIED_CONNECTORS)")
    for t in action_types:
        if not conn.supports(t):
            problems.append(f"{name} does not support {t.value}")
        elif t in MONEY and not conn.idempotent:
            problems.append(f"{t.value} moves money and {name} is not proven idempotent (CONVOIQ_IDEMPOTENT_CONNECTORS)")
    if not getattr(conn, "token", ""):
        problems.append("no credential is configured")
    base = getattr(conn, "base", "")
    if not s.is_local and not base.startswith("https://"):
        problems.append("the base URL must be https")
    if not problems:                                         # only call the vendor once the cheap checks pass
        ok, detail = await conn.health()
        if not ok:
            problems.append(f"health check failed: {detail}")
    return problems


async def enable(store, tenant: str, conn, action_types: list[ActionType], s: Settings, by: str, evidence: str) -> list[str]:
    problems = await preflight(conn, action_types, s)
    now = datetime.now(UTC).isoformat()
    if problems:
        await store.put(AUDIT, tkey(tenant, f"{now}:{conn.name}:denied"), {"tenant": tenant, "connector": conn.name, "by": by,
                                                                        "action": "enable-denied", "problems": problems, "ts": now})
        return problems
    for t in action_types:
        await store.put(COLL, ekey(tenant, conn.name, t.value), {"enabled": True, "by": by, "ts": now, "evidence": evidence[:500]})
    await store.put(AUDIT, tkey(tenant, f"{now}:{conn.name}:enable"), {"tenant": tenant, "connector": conn.name, "by": by, "action": "enable",
                                                                    "types": [t.value for t in action_types], "evidence": evidence[:500], "ts": now})
    return []


async def disable(store, tenant: str, connector: str, action_types: list[ActionType], by: str, reason: str) -> None:
    now = datetime.now(UTC).isoformat()
    for t in action_types:
        await store.delete(COLL, ekey(tenant, connector, t.value))
    await store.put(AUDIT, tkey(tenant, f"{now}:{connector}:disable"), {"tenant": tenant, "connector": connector, "by": by, "action": "disable",
                                                                      "types": [t.value for t in action_types], "reason": reason[:500], "ts": now})
