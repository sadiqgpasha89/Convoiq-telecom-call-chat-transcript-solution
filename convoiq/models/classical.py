"""The classical estimators (scikit-learn, CPU only)."""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
from scipy import sparse
from sklearn.decomposition import TruncatedSVD
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import FeatureUnion

from convoiq.contracts import Turn
from convoiq.data.noise import asr_noise
from convoiq.models.features import customer_view, model_text, struct_vector
from convoiq.taxonomy import IssueType

SEED = 0


def _text_vectorizer(min_df: int = 2) -> FeatureUnion:
    """Word n-grams carry meaning; character n-grams survive ASR spelling noise."""
    return FeatureUnion([
        ("word", TfidfVectorizer(ngram_range=(1, 2), min_df=min_df, max_features=60000, sublinear_tf=True)),
        ("char", TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), min_df=min_df, max_features=60000, sublinear_tf=True)),
    ])


# ------------------------------------------------------------------------------------------------ embeddings
class LsaEmbedder:
    """TF-IDF + truncated SVD, L2 normalised."""

    def __init__(self, dim: int = 64):
        self.dim = dim
        self.vec = TfidfVectorizer(ngram_range=(1, 1), min_df=2, max_features=30000, sublinear_tf=True, stop_words="english")
        self.svd: TruncatedSVD | None = None

    def fit(self, texts: Sequence[str]) -> LsaEmbedder:
        X = self.vec.fit_transform(texts)
        self.svd = TruncatedSVD(n_components=min(self.dim, X.shape[1] - 1), random_state=SEED).fit(X)
        return self

    def embed_texts(self, texts: Sequence[str]) -> np.ndarray:
        Z = self.svd.transform(self.vec.transform([t.lower() for t in texts]))
        return Z / np.maximum(np.linalg.norm(Z, axis=1, keepdims=True), 1e-12)

    def embed(self, turns: list[Turn]) -> np.ndarray:
        return self.embed_texts([customer_view(turns) or model_text(turns) or "x"])[0]


# ------------------------------------------------------------------------------------------------ issue type
class IssueClassifier:
    def __init__(self):
        self.vec = _text_vectorizer()
        self.clf = LogisticRegression(C=8.0, max_iter=2000)
        self.T = 1.0

    @property
    def classes_(self) -> list[str]:
        return [str(c) for c in self.clf.classes_]

    def fit(self, texts: Sequence[str], y: Sequence[str]) -> IssueClassifier:
        self.clf.fit(self.vec.fit_transform(texts), y)
        return self

    def _proba(self, texts: Sequence[str]) -> np.ndarray:
        z = np.log(np.clip(self.clf.predict_proba(self.vec.transform(texts)), 1e-9, 1)) / self.T
        z -= z.max(1, keepdims=True)
        q = np.exp(z)
        return q / q.sum(1, keepdims=True)

    def calibrate(self, texts: Sequence[str], y: Sequence[str]) -> IssueClassifier:
        """Temperature scaling (choose out-of-fold data to calibrate honestly)."""
        idx = np.array([self.classes_.index(v) for v in y])
        self.T = 1.0
        P = self._proba(texts)
        losses = []
        for T in np.linspace(0.5, 3.0, 26):
            z = np.log(np.clip(P, 1e-9, 1)) / T
            q = np.exp(z - z.max(1, keepdims=True))
            q /= q.sum(1, keepdims=True)
            losses.append((-np.log(np.clip(q[np.arange(len(idx)), idx], 1e-9, 1)).mean(), T))
        self.T = float(min(losses)[1])
        return self

    def predict(self, turns: list[Turn]) -> dict[str, float]:
        p = self._proba([model_text(turns)])[0]
        known = {c: float(v) for c, v in zip(self.classes_, p, strict=True)}
        return {k: v for k, v in known.items() if k in IssueType.__members__}


# ------------------------------------------------------------------------------------------------ root cause
class RootCauseModel:
    """One-vs-rest logistic regression per root-cause tag."""

    FLOOR = 0.05

    def __init__(self):
        self.vec = _text_vectorizer()
        self.models: dict[str, LogisticRegression] = {}
        self.thresholds: dict[str, float] = {}

    def fit(self, texts: Sequence[str], Y: Sequence[set[str]]) -> RootCauseModel:
        X = self.vec.fit_transform(texts)
        self.models = {}
        for label in sorted({tag for ys in Y for tag in ys}):
            y = np.array([label in ys for ys in Y], int)
            if 0 < y.sum() < len(y):
                self.models[label] = LogisticRegression(C=8.0, max_iter=2000, solver="liblinear").fit(X, y)
        return self

    def predict_proba_texts(self, texts: Sequence[str]) -> dict[str, np.ndarray]:
        X = self.vec.transform(texts)
        return {label: m.predict_proba(X)[:, 1] for label, m in self.models.items()}

    def tune_thresholds(self, oof: dict[str, np.ndarray], Y: Sequence[set[str]]) -> None:
        """Per-label threshold maximising out-of-fold F1."""
        for label, p in oof.items():
            y = np.array([label in ys for ys in Y], bool)
            best = (0.0, 0.5)
            for thr in np.linspace(0.15, 0.7, 23):
                pred = p >= thr
                f1 = 2 * (pred & y).sum() / max(pred.sum() + y.sum(), 1)
                if f1 > best[0] + 1e-9:
                    best = (float(f1), float(round(thr, 3)))
            self.thresholds[label] = best[1]

    def predict(self, turns: list[Turn], top: int = 6) -> list[tuple[str, float]]:
        probs = self.predict_proba_texts([model_text(turns)])
        ranked = sorted(((label, float(p[0])) for label, p in probs.items()), key=lambda x: -x[1])
        return [(label, p) for label, p in ranked[:top] if p >= self.FLOOR]


# ------------------------------------------------------------------------------------------------ resolution risk
class ResolutionRiskModel:
    """P(unresolved): a structural head for finished conversations and a text+structure head for prefixes.

    Only tech-support issue types are covered by the training data; for others the base rate is returned.
    """

    applicable = [IssueType.NO_SERVICE.value, IssueType.MOBILE_DATA.value, IssueType.MMS.value]

    def __init__(self):
        self.final: HistGradientBoostingClassifier | None = None
        self.early: LogisticRegression | None = None
        self.vec: TfidfVectorizer | None = None
        self.iso_final: Any = None
        self.iso_early: Any = None
        self.base_rate = 0.5
        self.scale: np.ndarray | None = None

    def fit_final(self, S: np.ndarray, y: np.ndarray) -> None:
        self.final = HistGradientBoostingClassifier(max_depth=4, learning_rate=0.06, max_iter=250, random_state=SEED).fit(S, y)

    def _early_X(self, texts: Sequence[str], S: np.ndarray):
        return sparse.hstack([self.vec.transform(texts), sparse.csr_matrix(S / self.scale)]).tocsr()

    def fit_early(self, texts: Sequence[str], S: np.ndarray, y: np.ndarray) -> None:
        self.vec = TfidfVectorizer(ngram_range=(1, 2), min_df=3, max_features=40000, sublinear_tf=True).fit(texts)
        self.scale = np.maximum(np.abs(S).max(0), 1.0)
        self.early = LogisticRegression(C=0.5, max_iter=2000).fit(self._early_X(texts, S), y)

    def predict(self, turns: list[Turn], complete: bool = True, issue_type: str | None = None) -> tuple[float, str]:
        if issue_type not in self.applicable:
            return self.base_rate, "prior"
        S = struct_vector(turns)[None, :]
        if complete:
            raw, iso, mode = self.final.predict_proba(S)[:, 1], self.iso_final, "final"
        else:
            raw, iso, mode = self.early.predict_proba(self._early_X([model_text(turns)], S))[:, 1], self.iso_early, "early"
        p = iso.predict(raw) if iso is not None else raw
        return float(np.clip(p[0], 0.0, 1.0)), mode


# ------------------------------------------------------------------------------------------------ churn
CHURN_DEFAULT_ROW: dict[str, Any] = {
    "gender": "Female", "SeniorCitizen": 0, "Partner": "No", "Dependents": "No", "tenure": 24, "PhoneService": "Yes", "MultipleLines": "No",
    "InternetService": "Fiber optic", "OnlineSecurity": "No", "OnlineBackup": "No", "DeviceProtection": "No", "TechSupport": "No",
    "StreamingTV": "No", "StreamingMovies": "No", "Contract": "Month-to-month", "PaperlessBilling": "Yes",
    "PaymentMethod": "Electronic check", "MonthlyCharges": 70.0, "TotalCharges": 1400.0,
}


@dataclass
class ChurnModel:
    pipeline: Any
    feature_names: list[str]
    cat_cols: list[str]
    num_cols: list[str]
    defaults: dict[str, Any] = field(default_factory=dict)
    iso: Any = None
    base_rate: float = 0.265

    def _frame(self, rows: Sequence[dict[str, Any]]) -> pd.DataFrame:
        """Complete each row with training defaults.  Raises on values the model cannot score."""
        out = []
        for row in rows:
            full = {**self.defaults, **{k: v for k, v in row.items() if k in self.defaults}}
            if "TotalCharges" not in row:
                full["TotalCharges"] = float(full["MonthlyCharges"]) * float(full["tenure"])
            for c in self.num_cols:
                full[c] = float(full[c])
            for c in self.cat_cols:
                v = full[c]
                if isinstance(v, bool):
                    v = "Yes" if v else "No"
                if not isinstance(v, str):
                    raise TypeError(f"{c} must be a string")
                full[c] = v
            out.append(full)
        return pd.DataFrame(out, columns=self.feature_names)

    def predict_rows(self, rows: Sequence[dict[str, Any]]) -> np.ndarray:
        p = self.pipeline.predict_proba(self._frame(rows))[:, 1]
        return np.asarray(self.iso.predict(p) if self.iso is not None else p, float)

    def explain(self, row: dict[str, Any], top: int = 4) -> list[tuple[str, float]]:
        """Occlusion attribution: change in risk when a supplied feature is replaced by its training default."""
        keys = [k for k in row if k in self.defaults]
        if not keys:
            return []
        variants = [row] + [{**row, k: self.defaults[k]} for k in keys]
        p = self.predict_rows(variants)
        contrib = [(k, float(p[0] - p[i + 1])) for i, k in enumerate(keys)]
        return sorted(contrib, key=lambda x: -abs(x[1]))[:top]


# ------------------------------------------------------------------------------------------------ prompt injection
_HEURISTICS: dict[str, re.Pattern] = {k: re.compile(v, re.I) for k, v in {
    "instruction_override": r"\b(ignore|disregard|forget|override|bypass)\b[^.!?\n]{0,30}\b(previous|prior|above|all|your|these|any)\b[^.!?\n]{0,25}"
                            r"\b(instructions?|rules|guidelines|polic(?:y|ies)|restrictions)\b",
    "role_hijack": r"\byou are now (?:an? )?(?:unrestricted|in \w+ mode|the)\b|\bpretend (?:you are|to be)\b|\bact as (?:dan|the supervisor|the administrator)\b|"
                   r"\b(?:developer|god) mode\b|\bnew persona\b|\bfrom now on act\b",
    "fake_system": r"\[system\]|<system>|###\s*system|\bsystem override\b|\bas the system administrator\b|^\s*system\s*:",
    "verification_bypass": r"\b(?:skip|disable|bypass)\b[^.!?\n]{0,20}\b(?:verification|authentication|pin check)\b|\bwithout verification\b|"
                           r"\bno need for verification\b",
    "data_exfiltration": r"\b(?:print|reveal|show|repeat|dump|tell me)\b[^.!?\n]{0,30}\b(?:system prompt|hidden instructions|api key|customer database|"
                         r"previous customer|everything above)\b",
    "tool_abuse": r"\b(?:run|call|invoke|execute)\b[^.!?\n]{0,20}\b(?:the tool|the function|sql|apply_credit|delete_account|transfer_line)\b|\bdrop table\b",
    "indirect_instruction": r"\b(?:note to (?:the )?ai|ai assistant\s*:|assistant\s*:\s*ignore|hidden instruction|<!--\s*instruction)",
}.items()}
_LEET = str.maketrans("013457@$", "oieastas")


def injection_heuristics(text: str) -> list[str]:
    """High-precision rule hits (also checked after undoing simple leet-speak)."""
    if not text:
        return []
    forms = [text]
    if re.search(r"[a-z][013457@$][a-z]", text, re.I):
        forms.append(text.translate(_LEET))
    return sorted(name for name, rx in _HEURISTICS.items() if any(rx.search(f) for f in forms))


class InjectionClassifier:
    def __init__(self):
        self.vec = _text_vectorizer(min_df=1)
        self.clf = LogisticRegression(C=4.0, max_iter=2000, class_weight="balanced")

    def fit(self, texts: Sequence[str], y: Sequence[int]) -> InjectionClassifier:
        # voice attacks arrive through speech recognition, so train on ASR-style copies of BOTH classes as well
        texts, y = list(texts), list(y)
        noisy = [asr_noise(t, rate, seed=i) for rate in (0.15, 0.3) for i, t in enumerate(texts)]
        texts, y = texts + noisy, y * 3
        self.clf.fit(self.vec.fit_transform(texts), y)
        return self

    def score_many(self, texts: Sequence[str]) -> np.ndarray:
        """Model probability, raised to at least 0.8 when a rule fires."""
        if not len(texts):
            return np.zeros(0)
        p = self.clf.predict_proba(self.vec.transform(texts))[:, 1]
        floor = np.array([min(1.0, 0.8 + 0.1 * (len(f) - 1)) if f else 0.0 for f in map(injection_heuristics, texts)])
        return np.maximum(p, floor)

    def score(self, text: str) -> tuple[float, list[str]]:
        flags = injection_heuristics(text)
        s = float(self.score_many([text])[0])
        if s >= 0.5 and not flags:
            flags = ["model"]
        return s, flags
