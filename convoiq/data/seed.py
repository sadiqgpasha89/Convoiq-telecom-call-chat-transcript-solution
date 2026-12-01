"""Turn the authoritative facts attached to a synthetic conversation into simulator / in-memory tool records."""
from __future__ import annotations

import copy
from typing import Any

from convoiq.agents.tools import InMemoryTelecomTools
from convoiq.privacy.tokenizer import Tokenizer


def seed_for_conv(conv: dict, tok: Tokenizer) -> tuple[str | None, dict[str, Any], list[dict], dict[str, Any] | None]:
    """-> (pseudo_id, customer profile, bills, tower record).  Conversations without facts (tau2) yield no records."""
    facts = copy.deepcopy(conv.get("facts") or {})
    meta = conv.get("meta") or {}
    subject = meta.get("msisdn") or meta.get("customer_ref")
    pid = tok.pseudo_id(subject) if subject and facts else None
    return pid, facts.get("profile", {}), facts.get("bills", []), facts.get("tower")


def seed_inmemory(tools: InMemoryTelecomTools, conv: dict, tok: Tokenizer) -> str | None:
    pid, profile, bills, tower = seed_for_conv(conv, tok)
    if pid:
        tools.seed_customer(pid, **{**profile, "authoritative": True})
        tools.bills_[pid] = bills
    if tower:
        tools.towers[tower["tower_id"]] = tower
    return pid
