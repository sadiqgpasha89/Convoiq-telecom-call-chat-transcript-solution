"""Name-redaction measurements.  Reports aggregate numbers only: no input text or name is ever written out."""
from __future__ import annotations

import json
import random
import re
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from convoiq.contracts import RawInteraction, Speaker, Turn
from convoiq.privacy import names
from convoiq.privacy.detectors import COMMON_FIRST_SET, NameDetector
from convoiq.privacy.name_corpus import NAMES, build, script_cases
from convoiq.privacy.redactor import Redactor, verify_attestation
from convoiq.privacy.tokenizer import Tokenizer
from convoiq.services.redaction import redact_safely
from convoiq.tokens import TOKEN_RE

KEY = "name-evaluation-key-not-for-production"


def measure(records: list[dict]) -> dict[str, Any]:
    """Run each record through the full edge policy (two passes, quarantine) and the cloud re-scan."""
    red = Redactor(Tokenizer(KEY))
    gold = found = leaked = withheld = named = disagreements = tp = predicted = negative = negative_hit = 0
    detector = NameDetector()
    for i, r in enumerate(records):
        raw = RawInteraction(interaction_id=f"eval-{i:07d}", turns=[Turn(i=0, role=Speaker.CUSTOMER, text=r["text"])])
        out, _ = redact_safely(red, raw)
        spans = [s for s in detector.detect(r["text"], _no_cue()) if s.type == "NAME"]
        predicted += len(spans)
        tp += sum(any(s.start < b and a < s.end for a, b in r["spans"]) for s in spans)
        if not r["spans"]:
            negative += 1
            negative_hit += bool(spans)
        else:
            named += 1
            gold += len(r["spans"])
            found += sum(any(s.start < b and a < s.end for s in spans) for a, b in r["spans"])
        if out is None:
            withheld += 1
            continue
        remaining = TOKEN_RE.sub(" ", out.turns[0].text).lower()
        parts = [p for a, b in r["spans"] for p in r["text"][a:b].lower().split() if len(p.strip(".")) > 1]
        leaked += any(re.search(rf"(?<![^\W\d_]){re.escape(p)}(?![^\W\d_])", remaining) for p in parts)
        disagreements += bool(verify_attestation(out, red.tok, Redactor(Tokenizer(KEY)), require_signature=True))
    n = len(records)
    return {"records": n, "recall": _ratio(found, gold), "precision": _ratio(tp, predicted), "leakage_rate": _ratio(leaked, named),
            "quarantine_rate": _ratio(withheld, n), "negative_false_positive_rate": _ratio(negative_hit, negative),
            "edge_cloud_disagreements": disagreements}


def _no_cue():
    from convoiq.privacy.detectors import Cue
    return Cue()


def _ratio(a: int, b: int) -> float | None:
    return round(a / b, 4) if b else None


def slices(records: list[dict]) -> dict[str, dict]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        groups["all"].append(r)
        groups[f"category={r['category']}"].append(r)
        groups[f"language={r['language']}"].append(r)
        groups[f"channel={r['channel']}"].append(r)
        groups[f"noise={r['noise']}"].append(r)
    return {k: measure(v) for k, v in sorted(groups.items())}


def held_out(n: int = 4000, seed: int = 1) -> dict[str, dict]:
    return slices(build("test", n=n, seed=seed) + script_cases())


# ---------------------------------------------------------------- real call transcripts (local file, never committed)
def callcenter(zip_path: Path, max_files: int = 600, seed: int = 0) -> dict[str, Any]:
    """CallCenterEN transcripts (CC BY-NC 4.0, non-commercial research use) already carry ``[PERSON_NAME]`` placeholders.

    Held-out synthetic names are put into those slots, giving real ASR context with known positions.  Words outside the slots that
    are flagged are counted as false positives (an upper bound: some may be names the source redaction missed).
    """
    rng = random.Random(seed)
    pools = NAMES["test"]
    detector = NameDetector()
    slots = found = words = false_hits = 0
    withheld = segments = 0
    red = Redactor(Tokenizer(KEY))
    with zipfile.ZipFile(zip_path) as z:
        files = sorted(f for f in z.namelist() if f.endswith(".json") and not f.startswith("__MACOSX"))[:max_files]
        for name in files:
            toks = json.loads(z.read(name))["text"].split()
            for k in range(0, len(toks), 40):                      # segments of about one speaker turn
                text, spans, i = "", [], 0
                chunk = toks[k:k + 40]
                while i < len(chunk):
                    t = chunk[i]
                    m = re.match(r"^\[([A-Z_]+)\](.*)$", t)
                    if not m:
                        text += t + " "
                    elif m.group(1) == "PERSON_NAME":
                        person = rng.choice(pools[rng.choice(["common", "uncommon", "translit"])])
                        spans.append((len(text), len(text) + len(person)))
                        text += person + m.group(2) + " "
                        while i + 1 < len(chunk) and chunk[i].endswith("]") and chunk[i + 1].startswith("[PERSON_NAME]"):
                            i += 1                                 # consecutive placeholders are one person
                    else:
                        text += "something" + m.group(2) + " "    # other redacted entities: neutral filler
                    i += 1
                hits = [s for s in detector.detect(text, _no_cue()) if s.type == "NAME"]
                slots += len(spans)
                found += sum(any(s.start < b and a < s.end for s in hits) for a, b in spans)
                false_hits += sum(not any(s.start < b and a < s.end for a, b in spans) for s in hits)
                words += len(text.split())
                segments += 1
                withheld += bool(red.residual_scan(red.redact_text(text).text))
    return {"files": len(files), "segments": segments, "words": words, "name_slots": slots, "recall": _ratio(found, slots),
            "false_positives_per_1000_words": round(1000 * false_hits / max(words, 1), 3), "segment_quarantine_rate": _ratio(withheld, segments)}


__all__ = ["callcenter", "held_out", "measure", "slices", "COMMON_FIRST_SET", "names"]
