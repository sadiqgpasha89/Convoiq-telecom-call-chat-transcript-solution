#!/usr/bin/env python
"""Train the statistical name model and its word list.

    python scripts/train_name_model.py [--dictionary /usr/share/dict/american-english]

Writes convoiq/privacy/name_model.json and name_lexicon.txt.gz.  Training data: the synthetic red-team *train* split plus
ordinary text from the committed tau2 corpus (negatives).  The lexicon holds the lower-case entries of a SCOWL word list.
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import random
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
from sklearn.feature_extraction import DictVectorizer  # noqa: E402
from sklearn.linear_model import LogisticRegression  # noqa: E402

from convoiq.data.noise import HINGLISH, SPANGLISH, asr_noise  # noqa: E402
from convoiq.privacy import names  # noqa: E402
from convoiq.privacy.detectors import COMMON_FIRST_SET  # noqa: E402
from convoiq.privacy.name_corpus import build  # noqa: E402
from convoiq.training.datasets import load_tau2  # noqa: E402

SCOWL_NOTICE = ("# Derived from the SCOWL word lists (Debian package wamerican). Copyright 2000-2011 by Kevin Atkinson.\n"
                "# Permission to use, copy, modify, distribute and sell these word lists ... and the output created from them for any\n"
                "# purpose is hereby granted without fee, provided that this copyright and permission notice appear in all copies.\n"
                "# Provided \"as is\" without express or implied warranty.\n")
CODESWITCH_EXTRA = """haan ne bola ki galat mera naam hai aur nahi chal raha ka ko se ke par baare mein thi hui baat arre abhi tak mila kal bhai
hola necesita ayuda con la factura mi nombre es y tengo un problema dice que no hay señal en casa je m'appelle et mon forfait ne marche pas
recharge refund okay yeah gonna wanna lemme kinda gotta alright""".split()
FP_PER_1000_WORDS = 0.5
# people who appear in the tau2 tasks: their turns are not usable as negatives
TAU2_NAMES = re.compile(r"\b(john|smith|jane|sarah|johnson|michael|doe)\b", re.I)


def build_lexicon(dictionary: Path) -> None:
    words = {w.strip() for w in dictionary.read_text(encoding="utf-8").splitlines()}
    lex = {w for w in words if w and w[0].islower()}
    lex |= {w.lower() for w in HINGLISH | SPANGLISH} | set(CODESWITCH_EXTRA)
    lex -= {n for n in COMMON_FIRST_SET}
    with open(names.LEXICON_PATH, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as gz:
        with io.TextIOWrapper(gz, encoding="utf-8") as f:
            f.write(SCOWL_NOTICE + "\n".join(sorted(lex)) + "\n")
    names.lexicon.cache_clear()
    print("lexicon words:", len(lex))


def examples(records: list[dict]):
    X, y = [], []
    for r in records:
        words = list(names.WORD.finditer(r["text"]))
        for i, m in enumerate(words):
            if len(m.group(0)) < 2 or m.group(0).lower() in names.ALLOW or not names.is_latin(m.group(0)):
                continue
            X.append({f: 1 for f in names.features(words, i, r["text"], COMMON_FIRST_SET)})
            y.append(int(any(m.start() < b and a < m.end() for a, b in r["spans"])))
    return X, y


def pseudo_names(records: list[dict], share: float = 0.6) -> list[dict]:
    """Replace names with invented syllable names so the model learns context and "unknown word", not a list of names."""
    rng = random.Random(0)
    onsets, vowels, codas = "b ch d f g h j k kh l m n p r s sh t v w y z th".split(), "a e i o u ai ee ou".split(), ["", "", "n", "r", "l", "sh", "m", "k"]

    def invent() -> str:
        return "".join(rng.choice(onsets) + rng.choice(vowels) + rng.choice(codas) for _ in range(rng.choice([2, 2, 3]))).capitalize()
    out = []
    for r in records:
        if not r["spans"] or rng.random() > share:
            out.append(r)
            continue
        a, b = r["spans"][0]
        name = " ".join(invent() for _ in r["text"][a:b].split())
        if r["text"][a:b].islower():
            name = name.lower()
        out.append({**r, "text": r["text"][:a] + name + r["text"][b:], "spans": [[a, a + len(name)]]})
    return out


def negatives(n_turns: int = 6000, start: int = 0) -> list[dict]:
    rng = np.random.default_rng(start)
    turns = [t["text"] for c in load_tau2()[start::3] for t in c["turns"] if t["role"] in ("customer", "agent") and t["text"]]
    turns = [t for t in turns if not TAU2_NAMES.search(t)]
    pick = [turns[i] for i in rng.choice(len(turns), min(n_turns, len(turns)), replace=False)]
    return [{"text": asr_noise(t, 0.12, k) if k % 3 == 0 else t, "spans": []} for k, t in enumerate(pick)]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dictionary", type=Path, help="rebuild the lexicon from this SCOWL word list")
    a = ap.parse_args()
    if a.dictionary:
        build_lexicon(a.dictionary)
    train = pseudo_names(build("train", n=16000, seed=0)) + negatives()
    X, y = examples(train)
    vec = DictVectorizer()
    clf = LogisticRegression(C=0.5, max_iter=3000).fit(vec.fit_transform(X), y)
    weights = {f: round(float(w), 4) for f, w in zip(vec.feature_names_, clf.coef_[0], strict=True) if abs(w) >= 0.02}
    # Favour recall (a missed name leaks, a false positive only over-redacts): take the lowest threshold that stays within the
    # false-positive budget on ordinary text the model was NOT trained on.  The evaluation split plays no part in this choice.
    model = {"weights": weights, "bias": round(float(clf.intercept_[0]), 4), "threshold_redact": 0.5, "threshold_review": 0.15}
    names.MODEL_PATH.write_text(json.dumps(model, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    names.model.cache_clear()
    unseen = [r["text"] for r in negatives(1500, start=1)]
    n_words = sum(len(t.split()) for t in unseen)
    probs = [p for t in unseen for _, _, p in names.score_tokens(t, COMMON_FIRST_SET)]
    redact = next((t for t in (0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5) if 1000 * sum(p >= t for p in probs) / n_words <= FP_PER_1000_WORDS), 0.5)
    model.update(threshold_redact=redact, threshold_review=round(redact / 3, 3))
    names.MODEL_PATH.write_text(json.dumps(model, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"threshold_redact={redact} fp/1000w={1000 * sum(p >= redact for p in probs) / n_words:.3f}")
    print(f"tokens={len(y)} positives={sum(y)} features kept={len(weights)}")


if __name__ == "__main__":
    main()
