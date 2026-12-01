"""Inter-annotator agreement.  A label whose agreement is low is not a usable ground truth for gating."""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence


def percent_agreement(a: Sequence, b: Sequence) -> float:
    if len(a) != len(b) or not a:
        raise ValueError("need two equally long, non-empty label lists")
    return sum(x == y for x, y in zip(a, b, strict=True)) / len(a)


def cohens_kappa(a: Sequence, b: Sequence) -> float:
    """Chance-corrected agreement of two annotators on a nominal label.  1 = perfect, 0 = chance, <0 = worse than chance."""
    po = percent_agreement(a, b)
    ca, cb, n = Counter(a), Counter(b), len(a)
    pe = sum(ca[k] * cb.get(k, 0) for k in ca) / (n * n)
    return 1.0 if pe >= 1.0 else (po - pe) / (1.0 - pe)


def set_agreement(a: Sequence[set], b: Sequence[set]) -> float:
    """Mean Jaccard overlap of two annotators' label *sets* (multi-cause root causes)."""
    if len(a) != len(b) or not a:
        raise ValueError("need two equally long, non-empty lists")
    return sum((len(x & y) / len(x | y)) if (x | y) else 1.0 for x, y in zip(a, b, strict=True)) / len(a)


def verdict(kappa: float) -> str:
    """Landis & Koch bands, used only to word the report."""
    return "poor" if kappa < 0.2 else "fair" if kappa < 0.4 else "moderate" if kappa < 0.6 else "substantial" if kappa < 0.8 else "almost perfect"
