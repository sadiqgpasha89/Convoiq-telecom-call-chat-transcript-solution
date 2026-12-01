"""All models loaded once per process.  A missing or unloadable model degrades the service instead of crashing it."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from convoiq.config import Settings, get_settings
from convoiq.logging import get_logger
from convoiq.models.classical import ChurnModel, InjectionClassifier, IssueClassifier, LsaEmbedder, ResolutionRiskModel, RootCauseModel
from convoiq.models.registry import MODEL_NAMES, load_model

log = get_logger("convoiq.models")


@dataclass
class ModelBundle:
    issue: IssueClassifier | None = None
    rootcause: RootCauseModel | None = None
    resolution: ResolutionRiskModel | None = None
    churn: ChurnModel | None = None
    injection: InjectionClassifier | None = None
    embedder: LsaEmbedder | None = None
    case_index: Any = None                       # convoiq.rag.cases.CaseIndex
    cards: dict[str, dict[str, Any]] = field(default_factory=dict)
    versions: dict[str, str] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, settings: Settings | None = None, models_dir: str | Path | None = None) -> ModelBundle:
        from convoiq.rag.cases import CaseIndex  # imported late: convoiq.rag imports the embedder from this package

        s = settings or get_settings()
        root = Path(models_dir or s.models_dir)
        b = cls()
        loaded: dict[str, Any] = {}
        for name in MODEL_NAMES:
            try:
                loaded[name], card = load_model(name, root)
            except Exception as e:  # missing, corrupt or version-incompatible
                log.warning("model unavailable", model=name, error=type(e).__name__)
                b.missing.append(name)
                continue
            b.cards[name] = card
            b.versions[name] = f"{card.get('version', '0')}@{card['sha256'][:12]}"
        for name, model in loaded.items():
            if name != "case_index":
                setattr(b, name, model)
        if "case_index" in loaded:
            if b.embedder is None:
                b.missing.append("case_index")
            else:
                idx = loaded["case_index"]
                b.case_index = CaseIndex(idx["vectors"], idx["cases"], b.embedder)
        return b
