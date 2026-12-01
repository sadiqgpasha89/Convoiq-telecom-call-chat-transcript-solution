"""On-disk model registry: ``<root>/<name>/model.joblib`` + ``card.json``."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

import joblib

MODEL_NAMES = ("issue", "rootcause", "resolution", "churn", "injection", "embedder", "case_index")


def save_model(name: str, model: Any, card: dict[str, Any], root: str | Path) -> Path:
    d = Path(root) / name
    d.mkdir(parents=True, exist_ok=True)
    path = d / "model.joblib"
    joblib.dump(model, path, compress=3)
    card = {**card, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "trained_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    (d / "card.json").write_text(json.dumps(card, indent=1, default=float))
    return path


def load_model(name: str, root: str | Path) -> tuple[Any, dict[str, Any]]:
    """Load one model after checking it against the hash in its card.  Only load directories you trust: this unpickles."""
    d = Path(root) / name
    card = json.loads((d / "card.json").read_text())
    path = d / "model.joblib"
    if hashlib.sha256(path.read_bytes()).hexdigest() != card.get("sha256"):
        raise ValueError(f"model {name!r}: file does not match the hash recorded in card.json")
    return joblib.load(path), card
