"""Leakage-controlled train / validation / test split.

The split unit is the *customer*, not the conversation: a customer's repeat contacts share devices, plans, phrasing and outcomes,
so a conversation-level split lets the model see the test customer in training.  Assignment is a hash of the customer key and a
secret-free seed, so it is stable as data grows (an existing customer never moves).  ``check_leakage`` is what CI and the gate run.
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict

from .schema import Annotation

SPLITS = ("train", "validation", "test")


def assign(customer_group: str, fractions: tuple[float, float, float] = (0.7, 0.15, 0.15), seed: str = "convoiq-bench-v1") -> str:
    if abs(sum(fractions) - 1.0) > 1e-9:
        raise ValueError("fractions must sum to 1")
    u = int(hashlib.sha256(f"{seed}|{customer_group}".encode()).hexdigest()[:12], 16) / 16 ** 12
    lo = 0.0
    for name, f in zip(SPLITS, fractions, strict=True):
        lo += f
        if u < lo:
            return name
    return SPLITS[-1]


def split(records: list[Annotation], fractions: tuple[float, float, float] = (0.7, 0.15, 0.15), seed: str = "convoiq-bench-v1") -> dict[str, list[Annotation]]:
    out: dict[str, list[Annotation]] = {s: [] for s in SPLITS}
    for r in records:
        out[assign(r.customer_group, fractions, seed)].append(r)
    return out


def text_fingerprint(text: str) -> str:
    """Near-duplicate key: case, digits and punctuation removed, so a re-transcribed or templated call matches its twin."""
    return hashlib.sha256(re.sub(r"[^a-z ]+", "", re.sub(r"\s+", " ", text.lower())).strip().encode()).hexdigest()[:16]


def check_leakage(splits: dict[str, list[Annotation]], fingerprints: dict[str, str] | None = None) -> list[str]:
    """Problems that make a split invalid.  ``fingerprints`` maps conv_ref -> text_fingerprint (computed in the restricted zone)."""
    problems: list[str] = []
    owner: dict[str, str] = {}
    refs: dict[str, str] = {}
    for name, rows in splits.items():
        for r in rows:
            if owner.setdefault(r.customer_group, name) != name:
                problems.append(f"customer {r.customer_group[:8]}… appears in {owner[r.customer_group]} and {name}")
            if refs.setdefault(r.conv_ref, name) != name:
                problems.append(f"conversation {r.conv_ref[:8]}… appears in {refs[r.conv_ref]} and {name}")
    if fingerprints:
        seen: dict[str, str] = defaultdict(str)
        for name, rows in splits.items():
            for r in rows:
                fp = fingerprints.get(r.conv_ref)
                if fp and seen[fp] and seen[fp] != name:
                    problems.append(f"near-duplicate text shared by {seen[fp]} and {name}")
                if fp:
                    seen[fp] = seen[fp] or name
    for s in SPLITS:
        if not splits.get(s):
            problems.append(f"{s} split is empty")
    return sorted(set(problems))
