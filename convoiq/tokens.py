"""The PII token format (leaf module shared by the tokeniser, the contracts and every consumer of redacted text).

``<PII_CARD_V2K1_0123...>``: type, format version ``V2``, key version ``K1`` and 32 hex characters (128 bits) of HMAC-SHA256.
Version-1 tokens (``<PII_CARD_A94F21>``, 24 bits) are still *recognised* in historical text, but are never produced and can
never compare equal to a newer token.
"""
from __future__ import annotations

import re

TOKEN_FORMAT = 2
MIN_TOKEN_HEX = 32                      # 128 bits
ANY_TYPE = r"[A-Z0-9]+"
_LEGACY = re.compile(rf"<PII_{ANY_TYPE}_[0-9A-F]{{6}}>")


def token_pattern(types: str = ANY_TYPE) -> str:
    """Regex for current and version-1 tokens; group 1 is the PII type.  Lengths are exact so free text cannot hide inside one."""
    return rf"<PII_({types})_(?:V\d{{1,3}}K\d{{1,6}}_[0-9A-F]{{{MIN_TOKEN_HEX},64}}|[0-9A-F]{{6}})>"


TOKEN_RE = re.compile(token_pattern())


def is_legacy_token(token: str) -> bool:
    return _LEGACY.fullmatch(token) is not None
