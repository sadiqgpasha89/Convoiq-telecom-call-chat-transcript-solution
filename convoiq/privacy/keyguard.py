"""Refuse to start when the tokenisation key changed but its version did not.

Tokens carry the key version and customer pseudonyms derive from the key.  A rotation must therefore raise
``CONVOIQ_PII_KEY_VERSION`` together with the key.  A key swapped without a version bump would silently give every customer a
new pseudonym while old and new tokens look alike; this check turns that into a startup failure.
"""
from __future__ import annotations

import hashlib
import hmac

COLL = "convoiq_meta"
KEY = "pii_key"


class PiiKeyMismatch(RuntimeError):
    pass


def fingerprint(key: str | bytes) -> str:
    """Not reversible and not usable as the key: an HMAC of a constant label."""
    k = key.encode() if isinstance(key, str) else key
    return hmac.new(k, b"convoiq|pii-key-fingerprint", hashlib.sha256).hexdigest()[:16]


async def check_pii_key(store, key: str | bytes, version: int) -> str:
    """-> "first-run" | "unchanged" | "rotated".  Raises PiiKeyMismatch for a changed key under the same version."""
    fp = fingerprint(key)
    prior = await store.get(COLL, KEY)
    if prior is None:
        if not await store.put_if_absent(COLL, KEY, {"fp": fp, "version": version}):
            return await check_pii_key(store, key, version)          # lost a race with another instance: compare to the winner
        return "first-run"
    if prior["version"] == version:
        if prior["fp"] != fp:
            raise PiiKeyMismatch(f"the tokenisation key changed but CONVOIQ_PII_KEY_VERSION is still {version}; "
                                 "raise the version with the new key (docs/SECRETS.md) or restore the previous key")
        return "unchanged"
    if version < prior["version"]:
        raise PiiKeyMismatch(f"CONVOIQ_PII_KEY_VERSION {version} is lower than the recorded {prior['version']}")

    def advance(cur):
        if cur and cur["version"] >= version:
            return None, None                      # another instance already advanced it
        return {"fp": fp, "version": version}, None
    await store.update(COLL, KEY, advance)
    return "rotated"
