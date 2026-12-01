"""Annotation record: one adjudicated label set for one de-identified conversation.  No transcript text is stored here."""
from __future__ import annotations

from pydantic import BaseModel, Field

COMPLIANCE_RULES = ["R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9", "R10"]
ASR_BUCKETS = ["text", "wer<10", "wer10-20", "wer>20"]


class Labels(BaseModel):
    """What annotators decide.  ``None`` = could not be judged (kept: it is information, and a reason to abstain)."""
    issue_type: str | None = None
    root_causes: list[str] = Field(default_factory=list)          # multi-cause: a set, not one tag
    resolved: bool | None = None
    churn_within_90d: bool | None = None                          # from the CRM outcome, not from the annotator's reading
    identity_verified: bool | None = None
    compliance: dict[str, bool | None] = Field(default_factory=dict)   # rule id -> violated?
    injection: bool | None = None
    fraud: bool | None = None
    action_appropriate: dict[str, bool | None] = Field(default_factory=dict)   # action type -> would a supervisor have approved it?


class Annotation(BaseModel):
    conv_ref: str                                  # pseudonymous reference into the restricted store, never a customer identifier
    customer_group: str                            # pseudonymous customer key: the unit that must never straddle two splits
    language: str = "und"
    channel: str = "unknown"
    product: str = "unknown"
    region: str = "unknown"
    asr_bucket: str = "text"
    labels: Labels
    annotators: list[str] = Field(default_factory=list)   # annotator ids (pseudonymous); needed to compute agreement
    adjudicated_by: str | None = None
