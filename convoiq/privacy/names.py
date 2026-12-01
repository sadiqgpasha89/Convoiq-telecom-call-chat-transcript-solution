"""Context-aware person-name detection for noisy call and chat text.

A small linear token classifier (trained by ``scripts/train_name_model.py``, weights in ``name_model.json``) scores every Latin-script
word from its context, shape and whether it is an ordinary English word.  Pure Python at inference time so it runs in the edge zone.
Deterministic multilingual cues cover a few phrases in other languages and scripts.  Each finding carries a confidence and its
provenance; anything the detector cannot judge is reported as *uncertain* so the redaction policy can withhold the record.
"""
from __future__ import annotations

import gzip
import json
import math
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).parent
MODEL_PATH, LEXICON_PATH = HERE / "name_model.json", HERE / "name_lexicon.txt.gz"

WORD = re.compile(r"[^\W\d_]+(?:['’\-][^\W\d_]+)*")

# frequent proper nouns of the telecom domain that are not people
ALLOW = frozenset("""telcocare verizon vodafone airtel jio sprint tmobile mobile telstra optus xfinity spectrum mint cricket metro boost visible
orange bluetooth ookla speedtest openvpn mbps gbps bouygues android ios iphone ipad pixel galaxy oneplus samsung nokia motorola apple google microsoft whatsapp facebook instagram youtube netflix wifi wi-fi
volte vowifi esim apn imei sim lte pac mms sms vpn english spanish hindi french german arabic monday tuesday wednesday thursday friday
saturday sunday january february march april june july august september october november december boston chicago dallas seattle denver austin
portland france germany spain india mexico canada london paris york texas california florida unlimited premium basic plus family share iot
smartphone lite ultra tablet pro max internet email amex visa mastercard paypal zoom amazon uber gmail yahoo outlook hotmail""".split())

# words that make the neighbouring unknown word very likely to be a person
HONORIFICS = frozenset("mr mrs ms miss mx dr sir madam senor señor señora sra sr shri smt monsieur madame herr frau uncle aunt aunty".split())
KIN = frozenset("""wife husband son daughter mother father mom mum dad brother sister friend colleague neighbour neighbor partner boss
manager landlord tenant grandma grandpa fiance fiancee roommate assistant esposa esposo hijo hija bhai didi beta""".split())
STRONG_CUES = re.compile(
    r"\b(?:my name is|my name's|name is|i am called|i'm called|this is|speaking with|speak to|speak with|talk to|talking to|ask for|"
    r"asking for|call me|called|named|me llamo|mi nombre es|soy|mera naam|mera nam|je m'appelle|ich hei(?:ß|ss)e|meu nome é)\s*[:,]?\s+", re.I)

# phrases in other languages / scripts: group 1 is the name
SCRIPT_CUES = [re.compile(p) for p in (
    r"(?:मेरा नाम|नाम है)\s+([ऀ-ॿ]+(?:\s+(?!है|हैं)[ऀ-ॿ]+)?)",
    r"(?:اسمي|انا اسمي|أنا اسمي)\s+([؀-ۿ]+(?:\s+[؀-ۿ]+)?)",
    r"(?:我叫|我的名字是|我的名字叫)\s*([一-鿿]{2,4})",
    r"(?:меня зовут|Меня зовут)\s+([Ѐ-ӿ]+(?:\s+[А-ЯЁ][Ѐ-ӿ]+)?)",
    r"([぀-ヿ一-鿿]{1,6})(?:と申します|といいます)",
)]
SPELLED = re.compile(r"\b(?:name is|spelled|spelt|spelling is|that is spelled)\s+((?:[A-Za-z][\s.\-]+){2,}[A-Za-z]\b)", re.I)


@lru_cache(maxsize=1)
def lexicon() -> frozenset[str]:
    with gzip.open(LEXICON_PATH, "rt", encoding="utf-8") as f:
        return frozenset(w for w in f.read().split("\n") if w and not w.startswith("#"))


@lru_cache(maxsize=1)
def model() -> dict:
    return json.loads(MODEL_PATH.read_text(encoding="utf-8"))


def is_latin(word: str) -> bool:
    return all(c in "'’-" or unicodedata.name(c, "").startswith("LATIN") for c in word)


CONTRACTIONS = frozenset("m ve ll d re s t".split())


def _known(word: str) -> bool:
    """An ordinary English word (or a contraction / possessive / hyphenation of ordinary words)."""
    base, _, suffix = word.lower().replace("’", "'").partition("'")
    if suffix and suffix not in CONTRACTIONS:
        base = f"{base}'{suffix}"
    lex = lexicon()
    return base == "i" or base in lex or ("-" in base and all(p in lex for p in base.split("-")))


def is_ordinary_word(word: str, gazetteer: frozenset[str]) -> bool:
    return word.lower() not in gazetteer and _known(word)


def _context(word: str) -> str:
    w = word.lower()
    if w in HONORIFICS:
        return "<hon>"
    if w in KIN:
        return "<kin>"
    return w if _known(w) or w in ALLOW else "<unk>"


def features(words: list[re.Match], i: int, text: str, gazetteer: frozenset[str]) -> list[str]:
    m = words[i]
    w = m.group(0)
    low = w.lower()
    known = _known(low)
    gap = text[words[i - 1].end() if i else 0: m.start()]
    start = i == 0 or bool(re.search(r"[.!?\n]", gap)) and _context(words[i - 1].group(0)) != "<hon>"
    shape = "lower" if w.islower() else "upper" if w.isupper() and len(w) > 1 else "title" if w[0].isupper() else "mixed"
    lower_text = not any(c.isupper() for c in text)
    ctx = [_context(words[j].group(0)) if 0 <= j < len(words) else "<pad>" for j in (i - 3, i - 2, i - 1, i + 1, i + 2)]
    f = [f"known={known}", f"shape={shape}", f"start={start}", f"shape={shape}|known={known}", f"shape={shape}|start={start}|known={known}",
         f"nocase={lower_text}|known={known}", f"gaz={low in gazetteer}", f"allow={low in ALLOW}", f"len={min(len(w), 10)}",
         f"p3={ctx[0]}", f"p2={ctx[1]}", f"p1={ctx[2]}", f"n1={ctx[3]}", f"n2={ctx[4]}", f"p21={ctx[1]}_{ctx[2]}",
         f"p1|known={ctx[2]}|{known}", f"n1|known={ctx[3]}|{known}", f"cue={bool(STRONG_CUES.search(text[max(0, m.start() - 30):m.start()] + ''))}|{known}"]
    if not known:
        f += [f"suf2={low[-2:]}", f"suf3={low[-3:]}", f"pre2={low[:2]}"]
    return f


def after_strong_cue(text: str, start: int) -> bool:
    """True if a self-identification / "ask for" phrase ends right before ``start`` (an honorific may sit in between)."""
    head = text[max(0, start - 40): start]
    return any(re.fullmatch(r"(?:(?:mr|mrs|ms|miss|dr)\.?\s+)?", head[m.end():], re.I) for m in STRONG_CUES.finditer(head))


def score_tokens(text: str, gazetteer: frozenset[str]) -> list[tuple[int, int, float]]:
    """(start, end, probability) for every Latin-script word that could be a name."""
    weights, bias = model()["weights"], model()["bias"]
    words = list(WORD.finditer(text))
    out = []
    for i, m in enumerate(words):
        w = m.group(0)
        if len(w) < 2 or w.lower() in ALLOW or not is_latin(w):
            continue
        z = bias + sum(weights.get(f, 0.0) for f in features(words, i, text, gazetteer))
        out.append((m.start(), m.end(), 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))))
    return out


def thresholds() -> tuple[float, float]:
    """(redact, review) probability thresholds chosen on the training split."""
    return model()["threshold_redact"], model()["threshold_review"]


def unsupported_script_words(text: str) -> list[re.Match]:
    """Words in a non-Latin script: the statistical model cannot judge them."""
    return [m for m in WORD.finditer(text) if not is_latin(m.group(0))]
