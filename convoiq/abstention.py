"""Know when not to act: turn model uncertainty and out-of-distribution input into review or abstention.

The models were fitted and checked on English, Hinglish/Spanglish-style code-switching and tau2 / template conversations only
(docs/DATA_CARD.md).  Outside that, or when they are unsure, an automated credit, offer or ticket is a guess.  Two levels:

* ``review``   - propose the action but route it to a person (policy: approval required, with the reasons recorded);
* ``abstain``  - the input is outside what the models cover: do nothing automatic beyond a CRM note and a human escalation.

Thresholds are configuration (``min_issue_confidence`` ...), conservative placeholders until calibrated on real calls
(docs/BENCHMARK.md).  Nothing here can raise an action's limits; it can only add friction.
"""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field

from convoiq.config import Settings
from convoiq.contracts import Diagnosis, EnrichedInteraction, Speaker

OK, REVIEW, ABSTAIN = "ok", "review", "abstain"


@dataclass
class Uncertainty:
    level: str = OK
    reasons: list[str] = field(default_factory=list)

    def raise_to(self, level: str, reason: str) -> None:
        self.reasons.append(reason)
        if level == ABSTAIN or self.level == OK:
            self.level = level


def _non_latin_share(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 0.0
    return sum(not unicodedata.name(c, "LATIN").startswith(("LATIN", "DIGIT")) for c in letters) / len(letters)


def assess(enr: EnrichedInteraction, diag: Diagnosis | None, s: Settings) -> Uncertainty:
    u = Uncertainty()
    customer = [t.text for t in enr.turns if t.role == Speaker.CUSTOMER and t.text]
    if len(customer) < 2:
        u.raise_to(REVIEW, "too little customer speech to judge")
    if customer and _non_latin_share(" ".join(customer)) >= 0.30:
        u.raise_to(ABSTAIN, "customer language/script outside the validated coverage")

    asr = enr.language.get("mean_asr_confidence")
    if asr is not None:
        if asr < s.abstain_asr_confidence:
            u.raise_to(ABSTAIN, f"transcription confidence {asr:.2f} below {s.abstain_asr_confidence:.2f}")
        elif asr < s.min_asr_confidence:
            u.raise_to(REVIEW, f"transcription confidence {asr:.2f} below {s.min_asr_confidence:.2f}")
    if enr.language.get("code_switched"):
        u.raise_to(REVIEW, "code-switched speech: validated on synthetic data only")

    probs = sorted(enr.issue.probs.values(), reverse=True)
    if enr.issue.confidence < s.min_issue_confidence:
        u.raise_to(REVIEW, f"issue confidence {enr.issue.confidence:.2f} below {s.min_issue_confidence:.2f}")
    elif len(probs) >= 2 and probs[0] - probs[1] < s.min_issue_margin:
        u.raise_to(REVIEW, f"issue top-2 margin {probs[0] - probs[1]:.2f} below {s.min_issue_margin:.2f}")
    if diag is not None and diag.primary_tag and diag.confidence < s.min_rootcause_confidence:
        u.raise_to(REVIEW, f"root-cause confidence {diag.confidence:.2f} below {s.min_rootcause_confidence:.2f}")
    return u
