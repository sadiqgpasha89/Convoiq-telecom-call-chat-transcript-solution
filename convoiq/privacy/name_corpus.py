"""Synthetic red-team corpus for name detection.  Every sentence is a template; every name is drawn from invented combinations.

``train`` and ``test`` use disjoint name pools AND disjoint sentence templates, so test results measure generalisation to unseen
names in unseen phrasing.  It is still synthetic: it does not replace a privacy-approved labelled dataset of real calls.
"""
from __future__ import annotations

import random
import zlib

from convoiq.data.noise import asr_noise

NAMES = {
    "train": {
        "common": "John Mary Robert Linda Michael Susan David Karen James Laura Daniel Emma Kevin Rachel Brian Nicole Steven Megan".split(),
        "uncommon": "Thaddeus Isolde Leopold Ottoline Barnaby Clementine Evander Seraphina Lysander Rosalind Ambrose Wilhelmina "
                    "Peregrine Anouk Casimir Elowen Ignatius Marisol".split(),
        "translit": "Oluwaseun Chidinma Bartholomew Siddharth Nandakumar Xiaoming Yevgenia Abdulrahman Thi Huong Przemyslaw Rajalakshmi "
                    "Kwabena Meenakshi Tariq Olumide Zeynep Ngozi Aravind Dmitry".split(),
        "surname": "Okafor Lindqvist Venkataraman Kowalczyk Haverford Adeyemi Castellanos Pemberton Yamamoto Rahman Delacroix Mbeki "
                   "Thornbury Iyer Novakova Fitzgerald Achterberg Obi Sandhu Moreau".split(),
    },
    "test": {
        "common": "Anthony Jessica Matthew Ashley Joshua Amanda Andrew Stephanie Ryan Heather Jacob Melissa Nathan Rebecca Patrick Olivia".split(),
        "uncommon": "Ozias Philippa Quentin Verity Leofric Ondine Cassius Tamsin Hesper Lucian Marigold Alaric Eulalie Gideon Sunniva Crispin".split(),
        "translit": "Ifeanyi Adaeze Venkatesh Harpreet Jiahui Svetlana Mohammedali Quoc Bao Agnieszka Subramaniam Yaw Lakshmipriya Faisal "
                    "Temitope Elif Chukwuemeka Karthikeyan Anastasiya".split(),
        "surname": "Nwachukwu Bergstrom Raghunathan Wisniewski Ashcombe Ogunleye Villanueva Crowhurst Takahashi Siddiqui Beaumont Dlamini "
                   "Harrowgate Subbiah Horakova Gallagher Vandermeer Eze Grewal Lefevre".split(),
    },
}

# {n} = name. Categories follow the red-team list: cue-free, embedded, honorific, abbreviation, cue, code-switched.
TEMPLATES = {
    "train": {
        "cue": ["my name is {n}", "Hi, this is {n} calling about my bill", "you are speaking with {n}", "please call me {n}"],
        "nocue": ["{n} said the internet was down again", "I think {n} already paid the invoice last week", "so {n} and I share this line",
                  "when {n} tried the app it crashed", "the account belongs to {n} actually", "can you add {n} to the plan",
                  "yesterday {n} could not send any pictures", "{n} here, my phone has no signal", "I spoke with someone, {n} I think, about it",
                  "thanks {n}, that fixed it", "okay {n} let me check that for you", "the sim was ordered by {n} on the phone"],
        "kin": ["my wife {n} uses that number", "my son {n} dropped the phone", "ask my neighbour {n} about the outage"],
        "honorific": ["we have a ticket from Mr. {n} about roaming", "Dr {n} wants a callback", "is this Ms. {n} on the line"],
        "abbrev": ["the bill is under J. {n}", "{n} R. signed the contract", "it was agent {n} who promised a credit"],
        "codeswitch": ["haan {n} ne bola ki bill galat hai", "mera naam {n} hai aur network nahi chal raha", "hola, {n} necesita ayuda con la factura",
                       "mi nombre es {n} y tengo un problema", "bhai {n} ka phone band hai"],
    },
    "test": {
        "cue": ["hello my name is {n} and I have a question", "it's {n} on the other end", "I need to speak to {n} please", "they put me through to talk to {n}"],
        "nocue": ["apparently {n} never received the router", "we moved house so {n} changed the address", "{n} is the one who noticed the charge",
                  "I was telling {n} that the signal drops indoors", "could {n} be listed on this account too", "last night {n} lost all data",
                  "right, {n}, one moment while I look", "the technician told {n} it was the tower", "so basically {n} wants to cancel",
                  "no worries {n}, have a good one", "it is {n} again about yesterday", "put the refund in the account of {n} please"],
        "kin": ["my daughter {n} is on the family plan", "his brother {n} set up the modem", "our landlord {n} reported the fault"],
        "honorific": ["Mrs. {n} is waiting for the technician", "please transfer the line for Mr {n}", "a message for Miss {n} about the upgrade"],
        "abbrev": ["send it to A. {n} at the office", "{n} K. is the account holder", "my colleague {n} M. has the same issue"],
        "codeswitch": ["arre {n} ko abhi tak refund nahi mila", "je m'appelle {n} et mon forfait ne marche pas", "dice {n} que no hay señal en casa",
                       "kal {n} se baat hui thi recharge ke baare mein", "{n} ke number par internet slow hai"],
    },
}
NEGATIVES = [
    "my Premium Plan renews next month", "the iPhone shows no service near Boston", "I use Verizon for work and your company at home",
    "please reset the APN settings on the Galaxy", "the bill from March is higher than February", "we were in France for a week with roaming on",
    "Unlimited Plus costs more than Basic Plan", "the Family Share plan covers four lines", "is TelcoCare open on Sunday",
    "my data saver was on the whole time", "I will check the cell tower in your area now", "can I pay the overdue balance today",
    "the order from the web shop never arrived", "toggle airplane mode and restart the device", "Is there an outage in Chicago this morning",
]
SCRIPT_CASES = {                     # (sentence, name)
    "hi-Deva": ("मेरा नाम {n} है और नेटवर्क बंद है", ["अरुणिमा", "देवेश", "सुहासिनी", "विक्रांत"]),
    "ar": ("اسمي {n} والانترنت لا يعمل", ["ياسمين", "طارق", "لمياء", "هيثم"]),
    "zh": ("你好，我叫{n}，我的手机没有信号", ["王思远", "李若彤", "张浩然"]),
    "ru": ("меня зовут {n} и связь пропала", ["Светлана", "Григорий", "Алевтина"]),
}


def _record(category: str, language: str, text: str, name: str | None) -> dict:
    span = None
    if name:
        i = text.index(name)
        span = [i, i + len(name)]
    return {"category": category, "language": language, "channel": "chat", "noise": 0.0, "text": text, "spans": [span] if span else [], "name": name}


def _person(rng: random.Random, pools: dict, category: str) -> str:
    if category == "abbrev":
        return rng.choice(pools["surname"])
    kind = rng.choices(["common", "uncommon", "translit"], weights=[3, 4, 4])[0]
    first = rng.choice(pools[kind])
    return f"{first} {rng.choice(pools['surname'])}" if rng.random() < (0.55 if category == "honorific" else 0.3) else first


def _voice(rec: dict, rate: float) -> dict:
    """ASR-style copy: lower case, no punctuation, words around (and sometimes inside) the name corrupted."""
    before, name, after = rec["text"], rec["name"], ""
    if name:
        i, j = rec["spans"][0]
        before, after = rec["text"][:i], rec["text"][j:]
    seed = zlib.crc32(rec["text"].encode())
    parts = [asr_noise(before, rate, seed), asr_noise(name, rate / 2, seed + 1) if name else "", asr_noise(after, rate, seed + 2)]
    text = " ".join(p for p in parts if p)
    spans = []
    if name and parts[1]:
        k = len(parts[0]) + (1 if parts[0] else 0)
        spans = [[k, k + len(parts[1])]]
    return {**rec, "text": text, "spans": spans, "name": parts[1] or None, "channel": "voice", "noise": rate}


def build(split: str, n: int = 4000, seed: int = 0, noise_rates: tuple[float, ...] = (0.0, 0.1, 0.25)) -> list[dict]:
    rng = random.Random(f"names:{split}:{seed}")
    pools, templates = NAMES[split], TEMPLATES[split]
    out: list[dict] = []
    for _ in range(n):
        if rng.random() < 0.2:
            rec = _record("negative", "en", rng.choice(NEGATIVES), None)
        else:
            category = rng.choices(list(templates), weights=[2, 6, 2, 1, 1, 2])[0]
            name = _person(rng, pools, category)
            rec = _record(category, "mixed" if category == "codeswitch" else "en", rng.choice(templates[category]).replace("{n}", name), name)
        voice = rng.random() < 0.45
        out.append(_voice(rec, rng.choice(noise_rates)) if voice else rec)
    return out


def script_cases() -> list[dict]:
    return [_record("script", lang, template.replace("{n}", n), n) for lang, (template, names) in SCRIPT_CASES.items() for n in names]
