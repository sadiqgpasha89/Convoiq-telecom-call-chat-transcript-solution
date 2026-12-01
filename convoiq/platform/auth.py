"""Authentication & RBAC.

* ``apikey``  - static keys, **local/test profiles only**: ``CONVOIQ_API_KEYS="k1:ingest|analyst,k2:admin"``
                (only SHA-256 digests are kept in memory; compared in constant time).
* ``oidc``    - Google-signed ID tokens (Cloud Run IAM / IAP / Pub/Sub push / service accounts). The
                token's audience and email are verified; roles come from the ``allowed_service_accounts`` map (email[:role|role]).
* ``none``    - local/test only.  ``Settings.validate_for_runtime`` refuses both outside local/test: deployments use OIDC.

Tenancy: every identity is bound to exactly one tenant by the operator's mapping (``key:roles:tenant`` /
``email:roles:tenant``) or, for IdP tokens without a mapping, by a validated ``tenant_id`` claim.  ``*`` (all tenants) may only be
granted explicitly, and only to ``service`` / ``admin`` identities.  An identity without a tenant is refused by every
tenant-scoped operation.  Tenant ids sent by callers are checked against that binding; they never widen it.

Roles: ``ingest`` (producers), ``analyst`` (read insights), ``approver`` (approve high-risk actions),
``admin`` (everything), ``service`` (internal service-to-service and Pub/Sub push).
"""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, field

from fastapi import Depends, HTTPException, Request

from convoiq.config import Settings, get_settings
from convoiq.logging import bind, get_logger
from convoiq.tenancy import ALL_TENANTS, DEFAULT_TENANT, is_tenant_id

log = get_logger("convoiq.auth")

TENANT_HEADER = "x-convoiq-tenant"          # lets a platform-scoped caller (e.g. the gateway) narrow a call to one tenant
ANONYMOUS = "anonymous-dev"
ROLES = frozenset({"ingest", "analyst", "approver", "admin", "service"})


@dataclass(frozen=True)
class Principal:
    subject: str
    roles: frozenset[str] = field(default_factory=frozenset)
    tenant: str | None = None

    def has(self, *roles: str) -> bool:
        return "admin" in self.roles or any(r in self.roles for r in roles)


def _digest(k: str) -> str:
    return hashlib.sha256(k.encode()).hexdigest()


@dataclass(frozen=True)
class Grant:
    roles: frozenset[str]
    tenant: str | None = None


def _grant(who: str, spec: str, default_roles: frozenset[str]) -> Grant:
    """``roles[:tenant]`` -> Grant.  Rejects malformed tenants and all-tenant grants to ordinary roles."""
    roles_s, sep, tenant = spec.partition(":")
    roles = frozenset(r.strip() for r in roles_s.split("|") if r.strip()) or default_roles
    tenant = tenant.strip()
    if sep and tenant != ALL_TENANTS and not is_tenant_id(tenant):
        raise ValueError(f"invalid tenant for principal {who}")
    if tenant == ALL_TENANTS and not roles <= {"service", "admin"}:
        raise ValueError(f"all-tenant scope is only allowed for service/admin principals ({who})")
    unknown = roles - ROLES
    if unknown:
        raise ValueError(f"unknown role(s) {', '.join(sorted(unknown))} for principal {who}")
    return Grant(roles, tenant or None)


def _add(out: dict[str, Grant], key: str, grant: Grant, who: str) -> None:
    if key in out and out[key] != grant:
        raise ValueError(f"ambiguous duplicate principal {who}")
    out[key] = grant


def parse_principals(spec: str) -> dict[str, Grant]:
    """``"a@x.iam:ingest|analyst:acme,sa@p.iam:service:*"`` -> email -> Grant (an empty role list means ``service``)."""
    out: dict[str, Grant] = {}
    for item in filter(None, (x.strip() for x in spec.split(","))):
        email, _, rest = item.partition(":")
        email = email.strip().lower()
        _add(out, email, _grant(email, rest, frozenset({"service"})), email)
    return out


def principal_map_problems(spec: str) -> list[str]:
    """Strict check for deployed environments: at least one entry, each ``email:roles[:tenant]`` with explicit roles."""
    items = [x.strip() for x in spec.split(",") if x.strip()]
    if not items:
        return ["allowed_service_accounts (principal -> role map) is empty"]
    problems = []
    for item in items:
        email, _, rest = item.partition(":")
        local, _, domain = email.strip().partition("@")
        if not local or not domain or any(c.isspace() for c in email.strip()) or "@" in domain:
            problems.append(f"principal {email!r} is not an email address")
        elif not rest.partition(":")[0].strip(" |"):
            problems.append(f"principal {email!r} has no explicit role")
    try:
        parse_principals(spec)
    except ValueError as e:
        problems.append(str(e))
    return problems


def parse_api_keys(spec: str) -> dict[str, tuple[str, Grant]]:
    """``"key:roles:tenant,..."`` -> SHA-256(key) -> (subject, Grant).  Errors never echo the key."""
    out: dict[str, tuple[str, Grant]] = {}
    for i, item in enumerate(filter(None, (x.strip() for x in spec.split(",")))):
        key, _, rest = item.partition(":")
        sub = f"apikey-{i}"
        digest, grant = _digest(key), _grant(sub, rest, frozenset())
        if digest in out and out[digest][1] != grant:
            raise ValueError(f"ambiguous duplicate API key {sub}")
        out[digest] = (sub, grant)
    return out


class Authenticator:
    def __init__(self, settings: Settings | None = None):
        self.s = settings or get_settings()
        self.keys = parse_api_keys(self.s.api_keys)
        self.principals = parse_principals(self.s.allowed_service_accounts)

    def _bearer(self, request: Request) -> str | None:
        h = request.headers.get("authorization", "")
        if h.lower().startswith("bearer "):
            return h[7:].strip()
        return request.headers.get("x-api-key")

    def authenticate(self, request: Request) -> Principal:
        mode = self.s.auth_mode
        if mode == "none":
            return Principal(ANONYMOUS, frozenset({"admin"}), ALL_TENANTS)
        token = self._bearer(request)
        if not token:
            raise HTTPException(401, "missing credentials", headers={"WWW-Authenticate": "Bearer"})
        if mode == "apikey":
            d = _digest(token)
            for stored, (sub, grant) in self.keys.items():
                if hmac.compare_digest(stored, d):
                    return Principal(sub, grant.roles, grant.tenant)
            raise HTTPException(401, "invalid credentials")
        if mode == "oidc":
            return self._oidc(token)
        raise HTTPException(500, "auth misconfigured")

    def _oidc(self, token: str) -> Principal:
        try:
            from google.auth.transport import requests as greq
            from google.oauth2 import id_token
            claims = id_token.verify_oauth2_token(token, greq.Request(), audience=self.s.oidc_audience)
        except Exception as e:  # signature, audience, expiry...
            log.warning("oidc verification failed", error=type(e).__name__)
            raise HTTPException(401, "invalid token") from e
        email = claims.get("email", "")
        if not claims.get("email_verified", False):
            raise HTTPException(401, "unverified identity")
        grant = self.principals.get(email.lower())
        claim = claims.get("tenant_id")
        if claim is not None and not is_tenant_id(claim):
            raise HTTPException(403, "invalid tenant claim")
        if grant is not None:
            if claim is not None and grant.tenant not in (None, ALL_TENANTS, claim):
                raise HTTPException(403, "ambiguous tenant: claim and mapping disagree")
            return Principal(email, grant.roles, grant.tenant or claim)
        # IdP-issued tokens (Identity Platform / Workforce Identity) may carry a 'roles' claim; Google-signed tokens never do
        roles = frozenset(str(claims.get("roles", "")).split(",")) - {""}
        if not roles:
            raise HTTPException(403, "identity not authorised")
        return Principal(email, roles, claim)       # a claim can name one tenant, never "*"


def effective_tenant(p: Principal, request: Request | None = None, requested: str | None = None) -> str | None:
    """Tenant an operation runs as, or ``None`` for "all tenants" (platform principals that did not narrow the call).

    ``requested`` and the ``X-ConvoIQ-Tenant`` header are untrusted input: they must agree with each other and with the binding.
    """
    header = request.headers.get(TENANT_HEADER) if request is not None else None
    asked = {t for t in (header, requested) if t is not None}
    if len(asked) > 1:
        raise HTTPException(403, "conflicting tenant identifiers")
    tenant = asked.pop() if asked else None
    if tenant is not None and not is_tenant_id(tenant):
        raise HTTPException(403, "invalid tenant identifier")
    if p.tenant == ALL_TENANTS:
        return tenant
    if not p.tenant:
        raise HTTPException(403, "identity has no tenant binding")
    if tenant is not None and tenant != p.tenant:
        raise HTTPException(403, "tenant mismatch")
    return p.tenant


def require_tenant(p: Principal, request: Request | None = None, requested: str | None = None) -> str:
    """Like ``effective_tenant`` but the operation must resolve to exactly one tenant."""
    tenant = effective_tenant(p, request, requested)
    if tenant is None:
        if p.subject == ANONYMOUS:              # auth_mode=none (local development only)
            return DEFAULT_TENANT
        raise HTTPException(403, f"tenant context required ({TENANT_HEADER} header)")
    bind(tenant=tenant)
    return tenant


def require_platform(p: Principal) -> None:
    """For operations that affect every tenant at once."""
    if p.tenant != ALL_TENANTS:
        raise HTTPException(403, "requires all-tenant scope")


def get_authenticator(request: Request) -> Authenticator:
    return request.app.state.auth


def require(*roles: str):
    """FastAPI dependency factory enforcing at least one of ``roles`` (admin always passes)."""
    async def dep(request: Request, auth: Authenticator = Depends(get_authenticator)) -> Principal:
        p = auth.authenticate(request)
        if roles and not p.has(*roles):
            raise HTTPException(403, f"requires role: {'|'.join(roles)}")
        bind(principal=p.subject, tenant=p.tenant)
        request.state.principal = p
        return p
    return dep
