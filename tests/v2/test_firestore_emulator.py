"""Integration tests against the Firestore emulator.  Skipped unless FIRESTORE_EMULATOR_HOST is set:

    gcloud emulators firestore start --host-port=localhost:8681
    FIRESTORE_EMULATOR_HOST=localhost:8681 python -m pytest tests/v2/test_firestore_emulator.py
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest

from .conftest import arun

pytestmark = pytest.mark.skipif(not os.getenv("FIRESTORE_EMULATOR_HOST"), reason="Firestore emulator not running")


def test_vault_roundtrip_collision_and_erasure():
    from cryptography.fernet import Fernet

    from convoiq.privacy.tokenizer import Tokenizer
    from convoiq.privacy.vault import FirestoreVault, TokenCollisionError
    v = FirestoreVault("convoiq-test", Fernet.generate_key(), prefix=f"t{uuid.uuid4().hex[:8]}")
    t = Tokenizer("unit-test-hmac-key-0123456789abcdef").token("PHONE", "408-488-0581")
    v.put(t, "PHONE", "408-488-0581", "alice")
    v.put(t, "PHONE", "408-488-0581", "bob")
    with pytest.raises(TokenCollisionError):
        v.put(t, "PHONE", "408-488-0000", "eve")
    assert v.get(t, "x", "test") == "408-488-0581"
    assert v.erase_subject("alice") == 0 and v.count_subject("alice") == 0
    assert v.erase_subject("bob") == 1 and v.get(t, "x", "test") is None


def test_store_update_is_atomic_and_scan_pages():
    from convoiq.platform.store import FirestoreStore

    async def main():
        st = FirestoreStore("convoiq-test", prefix=f"t{uuid.uuid4().hex[:8]}")

        def bump(d):
            return {"v": (d or {"v": 0})["v"] + 1}, None
        await asyncio.gather(*[st.update("c", "n", bump) for _ in range(10)])
        assert (await st.get("c", "n")) == {"v": 10}
        for i in range(12):
            await st.put("c", f"a:{i:02d}", {"i": i})
        await st.put("c", "b:0", {"i": -1})
        assert [d["i"] async for _, d in st.scan("c", "a:", page=5)] == list(range(12))
        assert len(await st.list("c", prefix="a:", limit=100)) == 12
    arun(main())
