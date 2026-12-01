"""Free-text name detection: unseen names in ordinary sentences, quarantine of what cannot be judged, edge/cloud agreement.

All names are invented.  Floors sit below the measured values (docs/NAME_DETECTION_REPORT.md): they stop regressions and are not
evidence of accuracy on real calls."""
from __future__ import annotations

import pytest

from convoiq.contracts import RawInteraction, Speaker, Turn
from convoiq.privacy import Redactor, Tokenizer
from convoiq.privacy.name_corpus import NAMES, NEGATIVES, TEMPLATES, build, script_cases
from convoiq.privacy.name_eval import measure
from convoiq.privacy.redactor import verify_attestation
from convoiq.services.redaction import redact_safely

KEY = "unit-test-hmac-key-0123456789abcdef"


def run(text: str, **kw):
    red = Redactor(Tokenizer(KEY), **kw)
    raw = RawInteraction(interaction_id="n-0001", turns=[Turn(i=0, role=Speaker.CUSTOMER, text=text)])
    return redact_safely(red, raw), red


def test_train_and_test_splits_share_no_names_or_templates():
    names = {s: {n for pool in NAMES[s].values() for n in pool} for s in NAMES}
    templates = {s: {t for group in TEMPLATES[s].values() for t in group} for s in TEMPLATES}
    assert not names["train"] & names["test"] and not templates["train"] & templates["test"]


@pytest.mark.parametrize("text,secret", [
    ("apparently Ondine never received the router", "ondine"),
    ("the technician told Chukwuemeka it was the tower", "chukwuemeka"),
    ("my daughter Philippa is on the family plan", "philippa"),
    ("Mrs. Ogunleye is waiting for the technician", "ogunleye"),
    ("my daughter agnieszka is on the family plan", "agnieszka"),
    ("मेरा नाम अरुणिमा है और नेटवर्क बंद है", "अरुणिमा")])
def test_unseen_names_without_the_old_cues_are_removed_or_withheld(text, secret):
    (out, how), _ = run(text)
    assert out is None or secret not in out.turns[0].text.lower(), how


@pytest.mark.parametrize("text", NEGATIVES)
def test_domain_proper_nouns_are_not_names(text):
    (out, _), _ = run(text)
    assert out is not None and out.turns[0].text == text


def test_what_cannot_be_judged_is_withheld_unless_the_policy_allows_it():
    for text in ("the account holder is Анна Петрова", "my name is q z k v today"):
        assert run(text)[0] == (None, "withheld"), text
        assert run(text, name_review="allow")[0][0] is not None
    with pytest.raises(ValueError):
        Redactor(Tokenizer(KEY), name_review="off")


def test_known_names_match_whole_words_only():
    red = Redactor(Tokenizer(KEY))
    assert red.redact_text("the channel is annual", known_names=["Ann"]).text == "the channel is annual"
    assert "Ann" not in red.redact_text("ask Ann about it", known_names=["Ann"]).text


def test_held_out_floors_and_edge_cloud_agreement():
    m = measure(build("test", n=1500, seed=5) + script_cases())
    assert m["recall"] >= 0.82 and m["precision"] >= 0.95, m
    assert m["leakage_rate"] <= 0.22 and m["quarantine_rate"] <= 0.05 and m["negative_false_positive_rate"] <= 0.02, m
    assert m["edge_cloud_disagreements"] == 0


def test_cloud_scan_rejects_a_forged_payload_that_still_contains_a_name():
    (out, _), red = run("hello there")
    out.turns[0].text = "apparently Ondine never received the router"
    problems = verify_attestation(out, red.tok, Redactor(Tokenizer(KEY)))
    assert any("residual" in p for p in problems)


def test_report_contains_no_names():
    from .conftest import ROOT
    text = (ROOT / "docs" / "NAME_DETECTION_REPORT.md").read_text()
    assert not [n for split in NAMES.values() for pool in split.values() for n in pool if f" {n} " in text]
