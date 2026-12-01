"""Tenant identifiers and tenant-qualified keys (leaf module: no imports from the rest of the package)."""
from __future__ import annotations

import re

DEFAULT_TENANT = "default"
ALL_TENANTS = "*"                       # platform scope: only for service / admin identities, granted explicitly
TENANT_PATTERN = r"^[A-Za-z0-9_.-]{1,64}$"
_TENANT = re.compile(TENANT_PATTERN)


def is_tenant_id(value: object) -> bool:
    return isinstance(value, str) and _TENANT.fullmatch(value) is not None


def tkey(tenant: str, key: str) -> str:
    """Store key namespaced by tenant.  ':' cannot occur in a tenant id, so two tenants can never share a key."""
    if not is_tenant_id(tenant):
        raise ValueError("invalid tenant id")
    return f"{tenant}:{key}"
