"""Token entropy and format, collision detection (forced with a deliberately short token), versioning and erasure of shared values."""
from __future__ import annotations

import sys
import types

import pytest

from convoiq.contracts import RawInteraction, Speaker, Turn
from convoiq.privacy import Redactor, SqliteVault, Tokenizer
from convoiq.privacy.vault import FirestoreVault, LegacyTokenError, TokenCollisionError
from convoiq.services.redaction import redact_safely
from convoiq.tokens import MIN_TOKEN_HEX, TOKEN_RE, is_legacy_token

KEY = "unit-test-hmac-key-0123456789abcdef"


def test_production_tokens_have_128_bits_a_version_and_are_stable():
    tok = Tokenizer(KEY)
    t = tok.token("PHONE", "408-488-0581")
    prefix, digest = t[1:-1].rsplit("_", 1)
    assert prefix == "PII_PHONE_V2K1" and len(digest) >= MIN_TOKEN_HEX == 32 and TOKEN_RE.fullmatch(t)
    assert t == Tokenizer(KEY).token("PHONE", "(408) 488 0581"), "same value and key -> same token"
    rotated = Tokenizer("another-hmac-key-0123456789abcdef", key_version=2).token("PHONE", "408-488-0581")
    assert "_V2K2_" in rotated and rotated != t
    for bad in (6, 31, 65):
        with pytest.raises(ValueError):
            Tokenizer(KEY, token_len=bad)


@pytest.mark.parametrize("typ,a,b", [("PHONE", "four zero eight four eight eight zero five eight one", "nine one nine five five five zero one two three"),
                                     ("PIN", "four eight two one", "one one one one"), ("CVV", "one two three", "three two one")])
def test_spoken_numbers_get_distinct_tokens(typ, a, b):
    """Regression: digit normalisation used to reduce every spoken number to the empty string, i.e. one shared token."""
    tok = Tokenizer(KEY)
    assert tok.token(typ, a) != tok.token(typ, b)
    assert tok.token("PIN", "four eight two one") == tok.token("PIN", "4821")


def _weak() -> Tokenizer:
    return Tokenizer(KEY, token_len=1, allow_weak_tokens=True)


def _colliding_phones(tok: Tokenizer) -> tuple[str, str]:
    seen: dict[str, str] = {}
    for n in range(200):
        v = f"408-488-{n:04d}"
        t = tok.token("PHONE", v)
        if t in seen:
            return seen[t], v
        seen[t] = v
    raise AssertionError("no collision found")


def test_colliding_values_are_rejected_audited_and_never_resolve_to_the_wrong_person():
    tok, vault = _weak(), SqliteVault()
    a, b = _colliding_phones(tok)
    t = tok.token("PHONE", a)
    vault.put(t, "PHONE", a, "alice")
    vault.put(t, "PHONE", a.replace("-", " "), "alice")                      # same identifier, other spelling: fine
    for args in ((t, "PHONE", b, "bob"), (t, "CARD", a, "alice")):
        with pytest.raises(TokenCollisionError):
            vault.put(*args)
    with pytest.raises(TokenCollisionError):
        vault.put(t, "PHONE", a, "alice", "other-tenant")
    assert vault.get(t, "x", "test") == a
    assert sum(row[2] == "token-collision" for row in vault.audit_log()) == 3
    assert vault.erase_subject("bob") == 0 and vault.get(t, "x", "test") == a


def test_a_collision_withholds_the_whole_interaction():
    tok = _weak()
    a, b = _colliding_phones(tok)
    red = Redactor(tok, SqliteVault())

    def raw(i: str, number: str) -> RawInteraction:
        return RawInteraction(interaction_id=i, turns=[Turn(i=0, role=Speaker.CUSTOMER, text=f"my number is {number}")])
    assert redact_safely(red, raw("x-001", a))[1] == "clean"
    assert redact_safely(red, raw("x-002", b)) == (None, "token_collision")


def test_shared_value_survives_until_its_last_subject_is_erased():
    vault = SqliteVault()
    t = Tokenizer(KEY).token("NAME", "John Smith")
    for subject in ("alice", "bob"):
        vault.put(t, "NAME", "John Smith", subject)
    assert vault.erase_subject("alice") == 0 and vault.get(t, "x", "test") == "John Smith"
    assert vault.erase_subject("bob") == 1 and vault.get(t, "x", "test") is None


def test_version_1_tokens_are_recognised_but_never_resolved_or_joined():
    legacy = "<PII_PHONE_A94F21>"
    assert TOKEN_RE.fullmatch(legacy) and is_legacy_token(legacy)
    new = Tokenizer(KEY).token("PHONE", "408-488-0581")
    assert not is_legacy_token(new) and new != legacy
    vault = SqliteVault()
    vault.put(legacy, "PHONE", "408-488-0581", "alice")
    with pytest.raises(LegacyTokenError):
        vault.get(legacy, "x", "test")
    assert vault.erase_subject("alice") == 1


def test_long_digit_runs_cannot_hide_inside_a_fake_token():
    red = Redactor(Tokenizer(KEY))
    out = red.redact_text("<PII_CARD_4111111111111111>").text
    assert "4111111111111111" not in out


def test_redaction_never_pushes_a_valid_turn_over_the_size_limit():
    red = Redactor(Tokenizer(KEY))
    text = ("my number is 408-488-0581. " * 290)[:7990]
    out = red.redact_interaction(RawInteraction(interaction_id="long-1", turns=[Turn(i=0, role=Speaker.CUSTOMER, text=text)]))
    assert len(out.turns[0].text) > 8000
    type(out).model_validate_json(out.model_dump_json())
    with pytest.raises(ValueError):
        Turn(i=0, role=Speaker.CUSTOMER, text="a" * 8001)


# ------------------------------------------------------------------------- Firestore adapter against an in-memory fake
class _Doc:
    def __init__(self, col, key):
        self.col, self.key, self.reference = col, key, self

    def create(self, data, timeout=None):
        from google.api_core.exceptions import AlreadyExists
        if self.key in self.col.docs:
            raise AlreadyExists("exists")
        self.col.docs[self.key] = dict(data)

    def get(self, timeout=None):
        return self

    exists = property(lambda self: self.key in self.col.docs)

    def to_dict(self):
        return dict(self.col.docs[self.key])

    def update(self, changes, timeout=None):
        for field, (op, values) in changes.items():
            have = self.col.docs[self.key].get(field, [])
            self.col.docs[self.key][field] = have + [v for v in values if v not in have] if op == "union" else [v for v in have if v not in values]

    def delete(self, timeout=None):
        self.col.docs.pop(self.key)


class _Query:
    def __init__(self, col, docs, size=None, after=None):
        self.col, self.docs, self.size, self.after = col, docs, size, after

    def limit(self, n):
        return _Query(self.col, self.docs, n, self.after)

    def start_after(self, snap):
        return _Query(self.col, self.docs, self.size, snap.key)

    def stream(self, timeout=None):
        docs = [d for d in self.docs if self.after is None or str(d.key) > str(self.after)]
        return sorted(docs, key=lambda d: str(d.key))[: self.size]


class _Col:
    def __init__(self):
        self.docs: dict = {}

    def document(self, key):
        return _Doc(self, key)

    def add(self, data, timeout=None):
        self.docs[len(self.docs)] = data

    def where(self, field, op, value):
        hit = [k for k, d in self.docs.items() if (value in d.get(field, []) if op == "array_contains" else d.get(field) == value)]
        return _Query(self, [_Doc(self, k) for k in hit])


def test_firestore_vault_detects_collisions_and_keeps_shared_values(monkeypatch):
    from cryptography.fernet import Fernet
    exc = types.ModuleType("google.api_core.exceptions")
    exc.AlreadyExists = type("AlreadyExists", (Exception,), {})
    monkeypatch.setitem(sys.modules, "google.api_core.exceptions", exc)
    cols: dict[str, _Col] = {}
    v = FirestoreVault.__new__(FirestoreVault)
    v._fs = types.SimpleNamespace(ArrayUnion=lambda x: ("union", x), ArrayRemove=lambda x: ("remove", x))
    v._db = types.SimpleNamespace(collection=lambda n: cols.setdefault(n, _Col()))
    v._f, v._v, v._a = Fernet(Fernet.generate_key()), "vault", "audit"
    t = Tokenizer(KEY).token("NAME", "John Smith")
    v.put(t, "NAME", "John Smith", "alice")
    v.put(t, "NAME", "john  smith", "bob")
    with pytest.raises(TokenCollisionError):
        v.put(t, "NAME", "Jane Doe", "eve")
    assert v.erase_subject("alice") == 0 and v.get(t, "x", "test") == "John Smith"
    assert v.erase_subject("bob") == 1 and v.get(t, "x", "test") is None


def test_leak_metric_ignores_digits_inside_tokens_but_still_sees_real_leaks():
    from convoiq.evals.suites.redaction import _leaked
    token = "<PII_CVV_V2K1_" + "AB1234CD" * 4 + ">"
    assert not _leaked("123", "CVV", f"the code is {token}")
    assert _leaked("123", "CVV", f"{token} and 123")
