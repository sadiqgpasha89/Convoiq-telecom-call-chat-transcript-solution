"""Token vault: reversible lookup for authorised, audited re-identification (edge/sovereign zone only).

The cloud analytics plane never has access to the vault.  Values are encrypted at rest with Fernet
(AES-128-CBC + HMAC); in production the key is a CMEK-wrapped secret.  ``erase_subject`` implements
GDPR Art.17 "right to erasure": deleting the vault entries makes every downstream token permanently
un-resolvable without touching the analytical history.
"""
from __future__ import annotations

import functools
import sqlite3
import threading
import time
from typing import Protocol

from cryptography.fernet import Fernet, MultiFernet

from convoiq.logging import get_logger
from convoiq.platform.metrics import REGISTRY
from convoiq.privacy.tokenizer import normalise
from convoiq.tenancy import DEFAULT_TENANT
from convoiq.tokens import is_legacy_token

log = get_logger("convoiq.vault")
_collisions = REGISTRY.counter("convoiq_vault_token_collisions_total", "SECURITY: token already bound to a different identifier", ["type"])


_latency = REGISTRY.histogram("convoiq_vault_op_seconds", "vault operation latency", ["op"])
_errors = REGISTRY.counter("convoiq_vault_errors_total", "vault operation failures", ["op", "kind"])
_KINDS = {"ResourceExhausted": "throttled", "TooManyRequests": "throttled", "Aborted": "contention", "DeadlineExceeded": "timeout",
          "TimeoutError": "timeout", "ServiceUnavailable": "unavailable"}
PAGE = 500                      # erasure reads this many documents at a time


def _measured(op: str):
    """Latency and failure-kind metrics for a vault method.  Collisions and legacy refusals are outcomes, not faults."""
    def wrap(fn):
        @functools.wraps(fn)
        def inner(*args, **kw):
            t0 = time.perf_counter()
            try:
                return fn(*args, **kw)
            except (TokenCollisionError, LegacyTokenError):
                raise
            except Exception as e:
                _errors.inc(op=op, kind=_KINDS.get(type(e).__name__, "error"))
                raise
            finally:
                _latency.observe(time.perf_counter() - t0, op=op)
        return inner
    return wrap


class TokenCollisionError(Exception):
    """A token is already bound to another identifier.  The payload must be withheld."""


class LegacyTokenError(Exception):
    """Version-1 tokens can hide collisions (first write won), so they are never resolved."""


def _same_identifier(typ: str, value: str, tenant: str, other_typ: str, other_value: str, other_tenant: str) -> bool:
    return (typ, tenant) == (other_typ, other_tenant) and normalise(typ, value) == normalise(typ, other_value)


def _report_collision(typ: str, token: str, tenant: str) -> None:
    _collisions.inc(type=typ)
    log.error("SECURITY token collision: vault write refused", token_type=typ, token=token, tenant=tenant)


class TokenVault(Protocol):
    def put(self, token: str, typ: str, value: str, subject: str | None = None, tenant: str = DEFAULT_TENANT) -> None: ...
    def get(self, token: str, actor: str, purpose: str, tenant: str = DEFAULT_TENANT) -> str | None: ...
    def erase_subject(self, subject: str, tenant: str = DEFAULT_TENANT) -> int: ...
    def count_subject(self, subject: str, tenant: str = DEFAULT_TENANT) -> int: ...


def _fernet(key):
    """One Fernet key, or a list with the current key first: new values use the first, any listed key decrypts (rotation)."""
    keys = [key] if isinstance(key, str | bytes) else list(key)
    return MultiFernet([Fernet(k) for k in keys]) if len(keys) > 1 else Fernet(keys[0])


class SqliteVault:
    def __init__(self, key: str | bytes | list | tuple | None = None, path: str = ":memory:"):
        self._f = _fernet(key or Fernet.generate_key())
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("CREATE TABLE IF NOT EXISTS vault(token TEXT PRIMARY KEY, typ TEXT, value BLOB, subject TEXT, ts REAL, "
                             f"tenant TEXT NOT NULL DEFAULT '{DEFAULT_TENANT}')")
            self._db.execute("CREATE TABLE IF NOT EXISTS vault_audit(ts REAL, actor TEXT, purpose TEXT, token TEXT, found INT)")
            self._db.execute("CREATE INDEX IF NOT EXISTS ix_subject ON vault(subject)")
            if "tenant" not in {r[1] for r in self._db.execute("PRAGMA table_info(vault)")}:      # upgrade a pre-tenancy file
                self._db.execute(f"ALTER TABLE vault ADD COLUMN tenant TEXT NOT NULL DEFAULT '{DEFAULT_TENANT}'")
                self._db.commit()
            # one value can belong to several subjects (a shared phone, a common name): erasure is per subject
            self._db.execute("CREATE TABLE IF NOT EXISTS vault_subjects(token TEXT, subject TEXT, tenant TEXT, PRIMARY KEY(token, subject, tenant))")
            self._db.execute("INSERT OR IGNORE INTO vault_subjects SELECT token, subject, tenant FROM vault WHERE subject IS NOT NULL")
            self._db.commit()

    @_measured("put")
    def put(self, token: str, typ: str, value: str, subject: str | None = None, tenant: str = DEFAULT_TENANT) -> None:
        enc = self._f.encrypt(value.encode())
        with self._lock:
            row = self._db.execute("SELECT typ, value, tenant FROM vault WHERE token=?", (token,)).fetchone()
            if row is None:
                self._db.execute("INSERT INTO vault(token, typ, value, subject, ts, tenant) VALUES(?,?,?,?,?,?)",
                                 (token, typ, enc, subject, time.time(), tenant))
            elif not _same_identifier(typ, value, tenant, row[0], self._f.decrypt(row[1]).decode(), row[2]):
                self._db.execute("INSERT INTO vault_audit VALUES(?,?,?,?,?)", (time.time(), "system", "token-collision", token, 1))
                self._db.commit()
                _report_collision(typ, token, tenant)
                raise TokenCollisionError(f"token collision for type {typ}")
            if subject is not None:
                self._db.execute("INSERT OR IGNORE INTO vault_subjects VALUES(?,?,?)", (token, subject, tenant))
            self._db.commit()

    @_measured("get")
    def get(self, token: str, actor: str, purpose: str, tenant: str = DEFAULT_TENANT) -> str | None:
        legacy = is_legacy_token(token)
        with self._lock:
            row = self._db.execute("SELECT value FROM vault WHERE token=? AND tenant=?", (token, tenant)).fetchone()
            self._db.execute("INSERT INTO vault_audit VALUES(?,?,?,?,?)", (time.time(), actor, purpose, token, int(bool(row) and not legacy)))
            self._db.commit()
        if row and legacy:
            raise LegacyTokenError("version-1 token cannot be resolved safely")
        return self._f.decrypt(row[0]).decode() if row else None

    @_measured("erase")
    def erase_subject(self, subject: str, tenant: str = DEFAULT_TENANT) -> int:
        """Unlink the subject from its values and delete every value no other subject holds.  Returns the number deleted."""
        with self._lock:
            tokens = [r[0] for r in self._db.execute("SELECT token FROM vault_subjects WHERE subject=? AND tenant=?", (subject, tenant))]
            self._db.execute("DELETE FROM vault_subjects WHERE subject=? AND tenant=?", (subject, tenant))
            n = 0
            for token in tokens:
                other = self._db.execute("SELECT subject FROM vault_subjects WHERE token=? AND tenant=? LIMIT 1", (token, tenant)).fetchone()
                if other is None:
                    n += self._db.execute("DELETE FROM vault WHERE token=? AND tenant=?", (token, tenant)).rowcount
                else:                                  # still needed by someone else: drop only the link to the erased subject
                    self._db.execute("UPDATE vault SET subject=? WHERE token=? AND subject=?", (other[0], token, subject))
            self._db.commit()
            return n

    @_measured("count")
    def count_subject(self, subject: str, tenant: str = DEFAULT_TENANT) -> int:
        """Values still linked to the subject (0 after a successful erasure)."""
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM vault_subjects WHERE subject=? AND tenant=?", (subject, tenant)).fetchone()[0]

    def audit_log(self) -> list[tuple]:
        with self._lock:
            return list(self._db.execute("SELECT * FROM vault_audit ORDER BY ts"))


class FirestoreVault:
    """Durable vault for Cloud Run (the sqlite file would vanish with the instance).  Same encryption + audit semantics.

    Note: written against the public google-cloud-firestore API; not exercised against a live project in this repo's CI.
    """

    timeout = 5.0                       # deadline of each Firestore call, seconds

    def __init__(self, project: str, key: str | bytes | list | tuple, prefix: str = "convoiq", timeout: float = 5.0):
        from google.cloud import firestore  # lazy
        self.timeout = timeout
        self._fs = firestore
        self._db = firestore.Client(project=project)
        self._f = _fernet(key)
        self._v, self._a = f"{prefix}_vault", f"{prefix}_vault_audit"

    @_measured("put")
    def put(self, token: str, typ: str, value: str, subject: str | None = None, tenant: str = DEFAULT_TENANT) -> None:
        from google.api_core.exceptions import AlreadyExists
        ref = self._db.collection(self._v).document(token)
        try:                                   # create() is atomic: of two concurrent writers exactly one wins, the other compares
            ref.create({"typ": typ, "value": self._f.encrypt(value.encode()), "subjects": [subject] if subject else [],
                        "ts": time.time(), "tenant": tenant}, timeout=self.timeout)
            return
        except AlreadyExists:
            doc = ref.get(timeout=self.timeout).to_dict()
        if not _same_identifier(typ, value, tenant, doc["typ"], self._f.decrypt(doc["value"]).decode(), doc.get("tenant", DEFAULT_TENANT)):
            self._db.collection(self._a).add({"ts": time.time(), "actor": "system", "purpose": "token-collision", "token": token,
                                              "found": True, "tenant": tenant}, timeout=self.timeout)
            _report_collision(typ, token, tenant)
            raise TokenCollisionError(f"token collision for type {typ}")
        if subject:
            ref.update({"subjects": self._fs.ArrayUnion([subject])}, timeout=self.timeout)

    @_measured("get")
    def get(self, token: str, actor: str, purpose: str, tenant: str = DEFAULT_TENANT) -> str | None:
        legacy = is_legacy_token(token)
        snap = self._db.collection(self._v).document(token).get(timeout=self.timeout)
        doc = snap.to_dict() if snap.exists else None
        found = doc is not None and doc.get("tenant", DEFAULT_TENANT) == tenant      # entries without a tenant predate tenancy
        self._db.collection(self._a).add({"ts": time.time(), "actor": actor, "purpose": purpose, "token": token,
                                          "found": found and not legacy, "tenant": tenant}, timeout=self.timeout)
        if found and legacy:
            raise LegacyTokenError("version-1 token cannot be resolved safely")
        return self._f.decrypt(doc["value"]).decode() if found else None

    def _pages(self, field: str, op: str, value: str):
        """Matches of one query, ``PAGE`` at a time (cursor pagination: memory stays bounded however many there are)."""
        query = self._db.collection(self._v).where(field, op, value).limit(PAGE)
        last = None
        while True:
            page = list((query.start_after(last) if last is not None else query).stream(timeout=self.timeout))
            yield from page
            if len(page) < PAGE:
                return
            last = page[-1]

    @_measured("erase")
    def erase_subject(self, subject: str, tenant: str = DEFAULT_TENANT) -> int:
        n = 0
        for d in self._pages("subjects", "array_contains", subject):
            doc = d.to_dict() or {}
            if doc.get("tenant", DEFAULT_TENANT) != tenant:
                continue
            if set(doc.get("subjects", [])) <= {subject}:
                d.reference.delete(timeout=self.timeout)
                n += 1
            else:
                d.reference.update({"subjects": self._fs.ArrayRemove([subject])}, timeout=self.timeout)
        for d in self._pages("subject", "==", subject):               # entries written before the subject list existed
            if (d.to_dict() or {}).get("tenant", DEFAULT_TENANT) == tenant:
                d.reference.delete(timeout=self.timeout)
                n += 1
        return n

    @_measured("count")
    def count_subject(self, subject: str, tenant: str = DEFAULT_TENANT) -> int:
        queries = (("subjects", "array_contains"), ("subject", "=="))
        return sum((d.to_dict() or {}).get("tenant", DEFAULT_TENANT) == tenant for f, op in queries for d in self._pages(f, op, subject))


def make_vault(settings) -> TokenVault:
    """sqlite for local/tests, Firestore on GCP.  The Fernet key must be supplied in non-local environments."""
    if settings.store_backend == "firestore":
        return FirestoreVault(settings.gcp_project, settings.vault_keys, timeout=settings.vault_rpc_timeout_s)
    return SqliteVault(settings.vault_keys or None, settings.sqlite_path.replace(".db", "-vault.db") if settings.sqlite_path != ":memory:" else ":memory:")
