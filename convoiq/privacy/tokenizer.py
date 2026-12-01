"""Deterministic pseudonymisation tokens (HMAC-SHA256) - the "format-preserving token" of the spec.

``<PII_CARD_V2K1_...>`` is a *keyed* 128-bit hash of the normalised value: the same card/phone always maps to the same token
under one key and tenant (so repeat contacts and cross-channel sessions can be joined downstream) but the value cannot be
recovered or brute-forced without the key, which never leaves the sovereign zone.  The format is defined in ``convoiq.tokens``.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Sequence

from convoiq.privacy.detectors import DIGIT_WORDS
from convoiq.tenancy import DEFAULT_TENANT, is_tenant_id
from convoiq.tokens import MIN_TOKEN_HEX, TOKEN_FORMAT, TOKEN_RE  # noqa: F401  (TOKEN_RE is re-exported)

_DIGIT_WORD = re.compile(r"\b(" + "|".join(DIGIT_WORDS) + r")\b", re.I)


def _digits(value: str) -> str:
    """Digits of a typed or spoken number ("four zero eight" -> "408"); text without any digit stays itself."""
    spoken = _DIGIT_WORD.sub(lambda m: DIGIT_WORDS[m.group(1).lower()], value)
    return re.sub(r"\D", "", spoken) or value.strip().lower()


_NORMALISERS = {
    "PHONE": lambda v: _digits(v)[-10:],
    "CARD": _digits,
    "SSN": _digits,
    "IMEI": _digits,
    "ACCOUNT": _digits,
    "PIN": _digits,
    "CVV": _digits,
    "EMAIL": lambda v: v.strip().lower(),
    "NAME": lambda v: re.sub(r"\s+", " ", v.strip().lower()),
    "ADDRESS": lambda v: re.sub(r"[\s,.]+", " ", v.strip().lower()),
}


def normalise(typ: str, value: str) -> str:
    """Canonical form of a value: two spellings with the same canonical form are the same identifier."""
    return _NORMALISERS.get(typ, lambda v: v.strip().lower())(value)


class Tokenizer:
    def __init__(self, key: bytes | str, token_len: int = MIN_TOKEN_HEX, key_version: int = 1, allow_weak_tokens: bool = False,
                 attestation_keys: Sequence[bytes | str] | None = None):
        """``allow_weak_tokens`` exists only so tests can force collisions with a very short token.

        ``attestation_keys`` are the keys for redaction attestations, current first.  The first one signs; all of them verify,
        so a rotation can overlap: add the new key first, switch signers, then drop the old key once in-flight payloads are
        gone.  Without it the root key is used (local development).
        """
        if isinstance(key, str):
            key = key.encode()
        self._attest = tuple(k.encode() if isinstance(k, str) else k for k in (attestation_keys or ()) if k)
        if any(len(k) < 16 for k in self._attest):
            raise ValueError("attestation key must be at least 16 bytes")
        if len(key) < 16:
            raise ValueError("tokenisation key must be at least 16 bytes")
        if not (MIN_TOKEN_HEX <= token_len <= 64 or (allow_weak_tokens and 1 <= token_len <= 64)):
            raise ValueError(f"token_len must be between {MIN_TOKEN_HEX} and 64 hex characters")
        if not 1 <= key_version <= 999999:
            raise ValueError("key_version must be between 1 and 999999")
        self._key = key
        self.n = token_len
        self.key_version = key_version
        self.allow_weak = allow_weak_tokens

    def for_tenant(self, tenant: str) -> Tokenizer:
        """Tokeniser whose tokens and pseudonyms are private to one tenant: the same value in two tenants cannot be joined.

        The default tenant keeps the root key, so existing pseudonyms stay valid.  Attestation signatures always use the
        root key (``sign`` / ``verify`` on the root instance).
        """
        if tenant == DEFAULT_TENANT:
            return self
        if not is_tenant_id(tenant):
            raise ValueError("invalid tenant id")
        derived = hmac.new(self._key, f"tenant|{tenant}".encode(), hashlib.sha256).digest()
        return Tokenizer(derived, self.n, self.key_version, self.allow_weak, attestation_keys=self._attest)

    def normalise(self, typ: str, value: str) -> str:
        return normalise(typ, value)

    def token(self, typ: str, value: str) -> str:
        msg = f"v{TOKEN_FORMAT}|{typ}|{normalise(typ, value)}".encode()
        digest = hmac.new(self._key, msg, hashlib.sha256).hexdigest()
        return f"<PII_{typ}_V{TOKEN_FORMAT}K{self.key_version}_{digest[: self.n].upper()}>"

    def pseudo_id(self, value: str, namespace: str = "cust") -> str:
        """Stable pseudonymous customer id from an MSISDN / customer number."""
        norm = re.sub(r"\D", "", value)[-10:] or value.strip().lower()
        return hmac.new(self._key, f"{namespace}|{norm}".encode(), hashlib.sha256).hexdigest()[:20]

    def _sig(self, key: bytes, content_sha256: str, interaction_id: str) -> str:
        return hmac.new(key, f"attest|{interaction_id}|{content_sha256}".encode(), hashlib.sha256).hexdigest()

    def sign(self, content_sha256: str, interaction_id: str) -> str:
        return self._sig((self._attest or (self._key,))[0], content_sha256, interaction_id)

    def verify(self, content_sha256: str, interaction_id: str, signature: str | None) -> bool:
        if not signature:
            return False
        ok = False
        for k in self._attest or (self._key,):       # no early exit: the time taken does not reveal which key matched
            ok |= hmac.compare_digest(self._sig(k, content_sha256, interaction_id), signature)
        return ok
