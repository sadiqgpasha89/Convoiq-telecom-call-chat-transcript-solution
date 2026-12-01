"""Precision / recall, calibration and subgroup reporting.  Small cells are suppressed: a rate over a handful of customers is both
statistically meaningless and a re-identification risk."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence

MIN_CELL = 30      # a subgroup with fewer labelled conversations is reported as suppressed, never as a number


def prf(y_true: Sequence[bool], y_pred: Sequence[bool]) -> dict[str, float]:
    tp = sum(t and p for t, p in zip(y_true, y_pred, strict=True))
    fp = sum((not t) and p for t, p in zip(y_true, y_pred, strict=True))
    fn = sum(t and not p for t, p in zip(y_true, y_pred, strict=True))
    p, r = tp / max(tp + fp, 1), tp / max(tp + fn, 1)
    return {"precision": p, "recall": r, "f1": 2 * p * r / max(p + r, 1e-12), "support": tp + fn, "n": len(y_true)}


def brier(y_true: Sequence[bool], prob: Sequence[float]) -> float:
    return sum((float(t) - p) ** 2 for t, p in zip(y_true, prob, strict=True)) / max(len(y_true), 1)


def reliability(y_true: Sequence[bool], prob: Sequence[float], bins: int = 10) -> list[dict]:
    """Per confidence bin: mean predicted probability, observed frequency, count."""
    cells: dict[int, list[tuple[bool, float]]] = defaultdict(list)
    for t, p in zip(y_true, prob, strict=True):
        cells[min(int(p * bins), bins - 1)].append((t, p))
    return [{"bin": b, "n": len(v), "mean_pred": sum(p for _, p in v) / len(v), "observed": sum(t for t, _ in v) / len(v)}
            for b, v in sorted(cells.items())]


def ece(y_true: Sequence[bool], prob: Sequence[float], bins: int = 10) -> float:
    """Expected calibration error: bin-weighted gap between confidence and observed frequency."""
    n = len(y_true)
    return sum(c["n"] / n * abs(c["mean_pred"] - c["observed"]) for c in reliability(y_true, prob, bins)) if n else 0.0


def false_action_rate(actions: Sequence[tuple[bool, bool]]) -> float:
    """Share of AUTOMATED actions that a reviewer judged inappropriate.  ``actions`` = (executed_automatically, appropriate)."""
    auto = [ok for done, ok in actions if done]
    return (len(auto) - sum(auto)) / len(auto) if auto else 0.0


def subgroup_report(rows: Sequence, key: Callable, y_true: Callable, y_pred: Callable, min_cell: int = MIN_CELL) -> dict[str, dict]:
    """``key(row)`` -> subgroup name.  Cells under ``min_cell`` come back as ``{"suppressed": True, "n": ...}``."""
    groups: dict[str, list] = defaultdict(list)
    for r in rows:
        groups[str(key(r))].append(r)
    out: dict[str, dict] = {}
    for g, rs in sorted(groups.items()):
        out[g] = ({"suppressed": True, "n": len(rs)} if len(rs) < min_cell
                  else prf([bool(y_true(r)) for r in rs], [bool(y_pred(r)) for r in rs]))
    return out


def max_gap(report: dict[str, dict], metric: str = "recall") -> float | None:
    """Largest difference of ``metric`` between two reported (non-suppressed) subgroups - the fairness number the gate uses."""
    vals = [v[metric] for v in report.values() if not v.get("suppressed")]
    return (max(vals) - min(vals)) if len(vals) >= 2 else None
