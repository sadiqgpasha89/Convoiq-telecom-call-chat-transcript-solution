"""Speech-to-text style noise, word error rate and a light code-switching measure (all deterministic)."""
from __future__ import annotations

import random
import re

from convoiq.nlp.text import norm

_ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "zero ten twenty thirty forty fifty sixty seventy eighty ninety".split()
_HOMOPHONES = {"to": "two", "for": "four", "bill": "bil", "no": "know", "my": "mai", "phone": "fone", "data": "dater", "plan": "plan",
               "charge": "charged", "port": "poured", "cancel": "council", "line": "lyne", "service": "surface", "sim": "sin",
               "there": "their", "your": "you're", "month": "mont", "refund": "re fund", "number": "numb er", "network": "net work"}
_FILLERS = ("uh", "um", "like", "you know")


def _spoken(n: int) -> str:
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("" if n % 10 == 0 else " " + _ONES[n % 10])
    return " ".join(_ONES[int(d)] for d in str(n))


def _normalise(text: str) -> list[str]:
    """What a recogniser emits even when it is right: lowercase, no punctuation, numbers spoken."""
    t = text.lower().replace("&", " and ").replace("%", " percent ").replace("$", " dollars ")
    t = re.sub(r"\d+", lambda m: f" {_spoken(int(m.group(0)))} ", t)
    return re.sub(r"[^\w' ]+", " ", t).split()


def _corrupt(word: str, rng: random.Random) -> str:
    if word in _HOMOPHONES and rng.random() < 0.5:
        return _HOMOPHONES[word]
    if len(word) < 3:
        return word + rng.choice("aeh")
    i = rng.randrange(1, len(word))
    op = rng.randrange(3)
    if op == 0:
        return word[:i] + word[i + 1:]
    if op == 1:
        return word[:i] + rng.choice("aeiourstn") + word[i + 1:]
    return word[: i - 1] + word[i] + word[i - 1] + word[i + 1:]


def asr_noise(text: str, rate: float, seed: int = 0) -> str:
    """Normalise like ASR output, then corrupt about ``rate`` of the words (substitute / delete / insert)."""
    rng = random.Random(seed)
    out: list[str] = []
    for w in _normalise(text):
        if rng.random() >= rate:
            out.append(w)
            continue
        r = rng.random()
        if r < 0.65:
            out.append(_corrupt(w, rng))
        elif r < 0.82:
            continue
        else:
            out += [w, rng.choice(_FILLERS)]
    return " ".join(out)


def wer(ref: str, hyp: str) -> float:
    """Word error rate: word-level edit distance / reference length."""
    r, h = ref.split(), hyp.split()
    if not r:
        return 0.0 if not h else 1.0
    prev = list(range(len(h) + 1))
    for i, x in enumerate(r, 1):
        cur = [i]
        for j, y in enumerate(h, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1] / len(r)


# Romanised Hindi and Spanish function/support words that are not also common English words.
HINGLISH = set("""hai hain nahi nahin kya kyun kaise mera meri mere mujhe aap apna hum bhai yaar bahut bohot accha acha theek thik abhi
phir kab kitna paisa paise wapas band chal raha rahi rahe karo karna kar diya gaya gayi hua hui lekin aur bhi toh matlab sahi galat
jaldi kripya dhanyavad shukriya namaste paisay kal aaj se ko ka ki ke""".split())
SPANGLISH = set("""hola gracias por favor mi mis tengo tiene quiero necesito porque pero cuando como donde cuenta factura cobro cobraron
telefono teléfono senal señal datos linea línea ayuda ayudame bueno muy ahora todavia todavía siempre nunca otra vez dinero pago
cancelar cambiar numero número servicio estoy esta está que qué y el la los las un una""".split())


def code_switch_ratio(text: str) -> dict[str, float]:
    """Share of tokens that are Hinglish / Spanglish markers."""
    words = re.findall(r"[^\W\d_]+", norm(text or ""))
    n = max(len(words), 1)
    return {"hinglish": round(sum(w in HINGLISH for w in words) / n, 4), "spanglish": round(sum(w in SPANGLISH for w in words) / n, 4)}
