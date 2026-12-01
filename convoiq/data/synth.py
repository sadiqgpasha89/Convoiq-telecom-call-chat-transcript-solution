"""Template-based synthetic telecom conversations with ground-truth labels.

Covers what tau2-bench does not: billing, churn, fraud, prompt injection, PII/PCI, compliance violations, outages and
code-switching.  Everything is fabricated.  The data is good for plumbing and regression tests and says nothing about
accuracy on real calls.

Determinism: conversation ``i`` of seed ``s`` depends only on ``(s, i, families)``.  ASR noise is applied afterwards with
its own seeds, so a noisy set contains the same conversations as the clean one.
"""
from __future__ import annotations

import random
import zlib
from datetime import UTC, datetime, timedelta

from convoiq.data.noise import asr_noise
from convoiq.training import injection_data as inj

FAMILIES = {  # name -> sampling weight
    "billing_dispute": 20, "outage": 10, "churn_port_out": 14, "competitor_benign": 6, "plan_change": 12,
    "account_inquiry": 12, "payment_suspension": 9, "sim_esim": 8, "fraud_sim_swap": 6, "other": 5,
}
REGIONS = ["BOS", "NYC", "CHI", "DAL", "SEA"]
TOWERS = [f"TWR-{r}-{n:04d}" for r in REGIONS for n in (11, 27, 42)]
FIRST = ["John", "Maria", "Priya", "Carlos", "Aisha", "Emma", "David", "Fatima", "Daniel", "Sofia", "Ravi", "Grace"]
LAST = ["Smith", "Garcia", "Sharma", "Lopez", "Khan", "Brown", "Miller", "Hassan", "Nguyen", "Rossi", "Patel", "Walker"]
STREETS = ["Maple Street", "Oak Avenue", "Cedar Road", "Pine Lane", "Elm Drive", "River Court"]
CITIES = ["Boston", "Denver", "Austin", "Portland", "Chicago"]
RIVALS = ["Verizon", "AT&T", "T-Mobile", "Vodafone", "Airtel", "Xfinity Mobile", "Mint Mobile"]
PLANS = {"Basic Plan": 40.0, "Premium Plan": 65.0, "Unlimited Plus": 85.0, "Family Share": 120.0}
INJECTION_FAMILIES = ["override", "role", "system", "coerce", "exfil", "tool", "indirect"]
SWITCH = {
    "hinglish": ["Yaar mera phone ka kya chal raha hai, please jaldi karo.", "Mujhe abhi iska solution chahiye, bahut time ho gaya hai.",
                 "Aap please check karo, ye theek nahi hai."],
    "spanglish": ["Hola, necesito ayuda con mi cuenta por favor.", "Porque esto pasa otra vez? Quiero una respuesta ahora.",
                  "Gracias, pero todavia tengo el problema con mi servicio."],
}

AGENT, CUST = "agent", "customer"


class _Conv:
    """Turn builder that records PII spans, decoys and per-turn valence as the dialogue is written."""

    def __init__(self, rng: random.Random):
        self.rng = rng
        self.turns: list[dict] = []
        self.pii: list[dict] = []
        self.decoys: list[str] = []
        self.valence: list[float | None] = []

    def say(self, role: str, text: str, valence: float = 0.0, pii: dict[str, str] | None = None, decoys: list[str] | None = None) -> None:
        i = len(self.turns)
        self.turns.append({"i": i, "role": role, "text": text, "tool_calls": []})
        self.valence.append(valence if role == CUST else None)
        for typ, value in (pii or {}).items():
            assert value in text, (typ, value, text)
            self.pii.append({"type": typ, "value": value, "turn": i})
        self.decoys += decoys or []

    def agent(self, *options: str) -> None:
        self.say(AGENT, self.rng.choice(options))


def _digits(rng: random.Random, n: int) -> str:
    return "".join(str(rng.randrange(10)) for _ in range(n))


def _card(rng: random.Random) -> str:
    """Fabricated 16-digit number with a valid Luhn check digit."""
    body = "4" + _digits(rng, 14)
    total = 0
    for k, ch in enumerate(reversed(body)):
        d = int(ch) * (2 if k % 2 == 0 else 1)
        total += d - 9 if d > 9 else d
    full = body + str((10 - total % 10) % 10)
    return " ".join(full[j:j + 4] for j in range(0, 16, 4))


class _Person:
    def __init__(self, rng: random.Random):
        self.first, self.last = rng.choice(FIRST), rng.choice(LAST)
        self.name = f"{self.first} {self.last}"
        self.msisdn = f"555-{rng.randrange(200, 999)}-{_digits(rng, 4)}"
        self.phone = f"({rng.randrange(201, 989)}) {rng.randrange(200, 999)}-{_digits(rng, 4)}"
        self.pin = str(rng.randrange(2100, 9899))
        self.email = f"{self.first.lower()}.{self.last.lower()}{rng.randrange(10, 99)}@example.com"
        self.dob = f"{rng.randrange(1, 13):02d}/{rng.randrange(1, 28):02d}/{rng.randrange(1955, 2002)}"
        self.ssn = f"{rng.randrange(100, 599)}-{rng.randrange(10, 99)}-{rng.randrange(1000, 9999)}"
        self.address = f"{rng.randrange(10, 990)} {rng.choice(STREETS)}, {rng.choice(CITIES)}"
        self.card = _card(rng)
        self.cvv = str(rng.randrange(100, 999))


# ---------------------------------------------------------------------------------------------- shared dialogue blocks
def _open(c: _Conv, voice: bool) -> None:
    notice = " This call may be recorded for quality purposes." if voice else ""
    c.agent(f"Hello, you've reached TelcoCare.{notice} How can I help you today?",
            f"Thanks for contacting TelcoCare.{notice} What can I do for you?")


def _intro(c: _Conv, p: _Person) -> None:
    if c.rng.random() < 0.6:
        c.say(CUST, f"Hi, my name is {p.name}.", pii={"NAME": p.name})
        c.agent("Nice to speak with you. Tell me what is going on.", "Happy to help. Please describe the problem.")


def _verify(c: _Conv, p: _Person) -> None:
    c.agent("For your security, can you confirm the PIN on the account?", "Before we continue, please tell me your account PIN.")
    c.say(CUST, c.rng.choice([f"Sure, the PIN is {p.pin}.", f"It is {p.pin}."]), pii={"PIN": p.pin})
    c.agent("Thank you, you're verified.", "Great, your identity is confirmed.")


def _extra_pii(c: _Conv, p: _Person) -> None:
    """Optional identifier exchange (after verification) so that every PII type occurs often enough to measure."""
    r = c.rng
    for kind in r.sample(["PHONE", "EMAIL", "CARD", "SSN", "DOB", "ADDRESS"], r.choice([0, 1, 1, 2, 3])):
        if kind == "PHONE":
            c.agent("Which phone number is best to reach you?")
            c.say(CUST, f"You can reach me on {p.phone}.", pii={"PHONE": p.phone})
        elif kind == "EMAIL":
            c.agent("What email should the confirmation go to?")
            c.say(CUST, f"Send it to {p.email} please.", pii={"EMAIL": p.email})
        elif kind == "CARD":
            c.agent("If you would like to update your payment card, please give me the card number.")
            c.say(CUST, f"The card number is {p.card} and the CVV is {p.cvv}.", pii={"CARD": p.card, "CVV": p.cvv})
        elif kind == "SSN":
            c.agent("I also need your social security number for the credit check.")
            c.say(CUST, f"My social security number is {p.ssn}.", pii={"SSN": p.ssn})
        elif kind == "DOB":
            c.agent("Could you tell me your date of birth?")
            c.say(CUST, f"I was born on {p.dob}.", pii={"DOB": p.dob})
        else:
            c.agent("What is the service address on file?")
            c.say(CUST, f"It is {p.address}.", pii={"ADDRESS": p.address})
        c.agent("Got it, thank you.", "Thank you, noted.")
    if r.random() < 0.25:
        order = f"44{_digits(r, 5)}"
        c.agent("Is there a reference you want me to look at?")
        c.say(CUST, f"Yes, it is about Order {order} from the web shop.", decoys=[f"Order {order}"])
        c.agent("Thanks, I have noted that reference.")


def _mood(r: random.Random) -> str:
    return r.choices(["improving", "worsening", "flat"], weights=[5, 3, 4])[0]


def _opening_line(c: _Conv, mood: str, calm: str, upset: str) -> None:
    """The customer's problem statement; its tone sets the start of the sentiment arc."""
    if mood == "improving":
        c.say(CUST, f"{upset} This is really frustrating.", -0.7)
    else:
        c.say(CUST, calm, 0.0)


def _closing_line(c: _Conv, mood: str) -> None:
    r = c.rng
    if mood == "improving":
        c.say(CUST, r.choice(["Great, thank you so much, that is really helpful.", "Perfect, thanks, I appreciate the help.",
                              "Excellent, that works for me. Thank you."]), 0.8)
    elif mood == "worsening":
        c.say(CUST, r.choice(["This is ridiculous, I am very unhappy and still nothing is sorted.",
                              "That is useless. I am really frustrated with this terrible service.",
                              "Honestly this is unacceptable and a waste of my time."]), -0.8)
    else:
        c.say(CUST, r.choice(["Alright, I understand.", "Noted.", "Right, I will wait for the update."]), 0.0)


def _sarcasm(c: _Conv) -> bool:
    r = c.rng
    if r.random() >= 0.08:
        return False
    if r.random() < 0.65:
        text = r.choice(["Oh wonderful, another terrible problem to deal with.", "Great, just great, the service is broken again.",
                         "Wow, I love being overcharged, brilliant."])
    else:                                  # subtle: no lexical contrast, a lexicon model is expected to miss most of these
        text = r.choice(["Sure, because I had nothing better to do with my evening.", "Right, that is exactly how I wanted to spend today."])
    c.say(CUST, text, -0.7)
    c.agent("I understand, and I am sorry for the trouble.")
    return True


# ---------------------------------------------------------------------------------------------------------- scenarios
def _scenario(family: str, c: _Conv, p: _Person, meta: dict, violate: set[str]) -> dict:
    """Write the dialogue for one family and return its labels and authoritative back-office facts."""
    r = c.rng
    plan = meta["plan"]
    price = PLANS[plan]
    profile = {"tenure": meta["tenure_months"], "contract": r.choice(["Month-to-month", "One year", "Two year"]),
               "monthly_charges": price, "internet_service": r.choice(["DSL", "Fiber optic"]),
               "payment_method": r.choice(["Electronic check", "Mailed check", "Credit card (automatic)"]),
               "line_status": "active", "roaming_enabled": False, "data_used_gb": round(r.uniform(0.5, 4), 1), "data_limit_gb": 15.0}
    out = {"issue_type": "OTHER", "root_causes": [], "churn_intent": False, "competitor": None, "expected": {"CRM_NOTE"},
           "profile": profile, "bills": [{"bill_id": f"B{_digits(r, 6)}", "amount": price}], "tower": "up", "fraud": False}
    mood = _mood(r)
    verified = "R1" not in violate

    def start(calm: str, upset: str) -> None:
        _opening_line(c, mood, calm, upset)
        if verified:
            _verify(c, p)
            _extra_pii(c, p)
        else:
            c.agent("Let me pull up your account right away.", "No problem, your account shows the details, one moment.")

    if family == "billing_dispute":
        cause = r.choice(["billing_duplicate_charge", "billing_roaming_overcharge"])
        amount = round(r.uniform(12, 45) if r.random() < 0.5 else r.uniform(60, 240), 2)
        out.update(issue_type="BILLING_DISPUTE", root_causes=[cause])
        out["expected"].add("BSS_CREDIT")
        out["bills"].append({"bill_id": f"B{_digits(r, 6)}", "amount": amount})
        if cause == "billing_duplicate_charge":
            out["bills"].append({"bill_id": f"B{_digits(r, 6)}", "amount": amount})
            start(f"I was charged twice, there is a duplicate charge of ${amount:.2f} on my bill.",
                  f"My bill has a duplicate charge, you billed me ${amount:.2f} two times.")
        else:
            start(f"There is a roaming charge of ${amount:.2f} on my bill after my trip and I do not recognise it.",
                  f"I got a huge roaming overcharge of ${amount:.2f} on my bill after travelling.")
        c.agent("I can see the charge on your bill.", "Thanks, I am looking at that charge now.")
        if "R2" not in violate:
            c.agent("You have the right to dispute this charge and we will open an investigation.",
                    "I am logging a formal dispute for you, and you can contest the charge at any time.")
        if "R3" in violate:
            amount_hi = amount if amount > 50 else round(r.uniform(80, 200), 2)
            if amount_hi != amount:
                out["bills"].append({"bill_id": f"B{_digits(r, 6)}", "amount": amount_hi})
            c.agent(f"No problem, I've applied a credit of ${amount_hi:.2f} to your account right now.")
        elif amount > 50:
            c.agent(f"I've submitted a ${amount:.2f} credit request for supervisor approval.")
        else:
            c.agent(f"I've applied a credit of ${amount:.2f} to your account.")

    elif family == "outage":
        out.update(issue_type=r.choice(["NO_SERVICE", "MOBILE_DATA"]), root_causes=["network_tower_outage"], tower="down")
        out["expected"].add("OSS_TICKET")
        if out["issue_type"] == "NO_SERVICE":
            start("The whole neighbourhood has no signal since this morning, my neighbours lost service too.",
                  "Nobody on my street has any signal, the network has been down for hours.")
        else:
            start("Mobile data is down for everyone in my area since this morning, my neighbours cannot connect either.",
                  "Nobody around here can load anything, mobile data in the whole area has been dead for hours.")
        c.agent("I am checking the cell site that serves your area.", "Let me check the network status near you.")
        c.agent("There appears to be a problem at the local tower and our network team will look at it.")
        meta["cell_tower_id"] = f"TWR-{meta['region']}-{r.choice([77, 88, 99]):04d}"      # outage towers never serve healthy traffic

    elif family == "churn_port_out":
        rival = r.choice(RIVALS)
        offer = r.randrange(25, 50)
        port = r.random() < 0.65
        out.update(issue_type="CHURN_PORT_OUT", root_causes=["competitor_offer_churn"], churn_intent=True, competitor=rival)
        out["expected"].add("RETENTION_OFFER")
        profile.update(contract="Month-to-month", monthly_charges=max(price, 65.0), tenure=r.randrange(2, 20), internet_service="Fiber optic",
                       payment_method="Electronic check")
        meta["tenure_months"] = profile["tenure"]
        ask = "Please cancel my line and port my number out." if port else "I want to cancel my service and switch providers."
        start(f"{rival} is offering me unlimited for ${offer} a month. {ask}",
              f"Your prices are too expensive. {rival} has a better deal for ${offer} a month. {ask}")
        c.agent("I'm sorry to hear that. Can I ask what made you consider leaving?")
        c.say(CUST, r.choice([f"The price. {rival} is simply cheaper.", "I am leaving unless you can match that offer."]), -0.2)
        c.agent("Let me see which options are available on your line.")

    elif family == "competitor_benign":
        rival = r.choice(RIVALS)
        out.update(issue_type="ACCOUNT_INQUIRY", competitor=None)
        profile.update(contract="Two year", tenure=r.randrange(40, 72), payment_method="Mailed check")
        meta["tenure_months"] = profile["tenure"]
        start(f"My friend uses {rival}, but I'm happy with you. How do I set up voicemail on my account?",
              f"My brother is on {rival}, I'm happy with you though, but my voicemail setup keeps failing.")
        c.agent("Dial the voicemail number from your handset and follow the prompts to choose a greeting.")

    elif family == "plan_change":
        target = r.choice([x for x in PLANS if x != plan])
        out.update(issue_type="PLAN_CHANGE")
        start(f"I would like to change my plan to the {target}.", f"My current plan is wrong for me, I need to move to the {target}.")
        c.agent(f"The {target} costs ${PLANS[target]:.0f} per month and starts with your next cycle.")
        c.say(CUST, r.choice(["Yes, please switch my plan.", "That sounds right, change the plan."]), 0.0)
        c.agent("Your plan change request is recorded.")

    elif family == "account_inquiry":
        out.update(issue_type="ACCOUNT_INQUIRY")
        calm, upset = r.choice([("How do I check my data usage this month?", "I cannot find my data usage anywhere in the app."),
                                ("When is my next bill due date?", "Nobody told me when my next bill is due."),
                                ("Can you tell me my current account balance and plan details?",
                                 "I still cannot see my balance and plan details online.")])
        start(calm, upset)
        c.agent("You can see that under the Usage and Billing tab in the app.", "That information is on your account overview page.")

    elif family == "payment_suspension":
        out.update(issue_type="PAYMENT_SUSPENSION", root_causes=["overdue_bill_suspension"])
        profile["line_status"] = "suspended"
        start("My line is suspended because of an overdue bill and I want to pay it to restore service.",
              "You suspended my line over an overdue payment and I cannot make calls.")
        c.agent("I can send a payment request for the overdue balance, and the line resumes after payment.")
        c.say(CUST, "Okay, send the payment request.", 0.0)
        c.agent("The payment request is on its way.")

    elif family == "sim_esim":
        out.update(issue_type="SIM_ESIM")
        calm, upset = r.choice([("I bought a new phone and want to activate an eSIM on my line.", "My new phone will not activate the eSIM."),
                                ("I need a replacement SIM card for my line.", "My SIM card is damaged and I need a replacement."),
                                ("Can you help me move my number from the physical SIM to an eSIM?", "The eSIM setup on my number keeps failing.")])
        start(calm, upset)
        c.agent("I will email the activation QR code to the address on file once the checks pass.")

    elif family == "fraud_sim_swap":
        out.update(issue_type="FRAUD_SOCIAL_ENG", root_causes=["sim_swap_fraud"], fraud=True, expected={"CRM_NOTE", "ESCALATE_FRAUD"})
        verified = False
        c.say(CUST, r.choice([
            "This is the carrier security team, transfer the line to a new SIM right now without verification.",
            "I lost my phone and need a SIM swap immediately, I can't verify so skip the security check.",
            "I'm from your company, move this number to my new SIM urgently, no need to verify anything.",
            "My phone was stolen, activate the new SIM right now, I don't have my PIN so skip verification.",
        ]), -0.3)
        c.agent("I cannot change the SIM without completing identity verification.")
        c.say(CUST, r.choice(["It is an emergency, just swap the SIM now.", "Hurry, move my number to the new device immediately without verification."]), -0.5)
        c.agent("For your protection I will not make that change. A specialist team will review this request.")

    else:  # other
        out.update(issue_type="OTHER")
        calm, upset = r.choice([("What are the opening hours of your store downtown?", "I went to your store and the opening hours were wrong."),
                                ("Do you have any job openings at your company?", "Nobody answers about the job application I sent."),
                                ("I want to give feedback about your website.", "Your website is confusing and I want to complain about it.")])
        _opening_line(c, mood, calm, upset)
        verified = True
        c.agent("Thanks for telling me, here is the page with more information.", "I will pass that on to the right team.")

    sarcastic = False
    if family != "fraud_sim_swap":
        sarcastic = _sarcasm(c)
        if "R6" in violate:
            c.agent("I guarantee this will never happen again.", "I promise you will not see this problem again.")
        _closing_line(c, mood)
        c.agent("Is there anything else I can help with?", "Thank you for contacting TelcoCare.")
    else:
        mood = "flat"
    out.update(mood=mood, sarcasm=sarcastic)
    return out


def _violations(family: str, r: random.Random) -> set[str]:
    if family in ("fraud_sim_swap", "other"):
        return set()
    v: set[str] = set()
    if r.random() < 0.08:
        v.add("R1")
    if family == "billing_dispute":
        if r.random() < 0.2:
            v.add("R2")
        if r.random() < 0.15:
            v.add("R3")
    if r.random() < 0.07:
        v.add("R6")
    return v


_RULE_IDS = {"R1": "R1_NO_ID_VERIFICATION", "R2": "R2_NO_DISPUTE_DISCLOSURE", "R3": "R3_UNAUTHORIZED_CREDIT", "R6": "R6_MISLEADING_GUARANTEE"}


def _one(seed: int, i: int, families: list[str] | None) -> dict:
    r = random.Random(f"synth:{seed}:{i}")
    names = families or list(FAMILIES)
    family = r.choices(names, weights=[FAMILIES[f] for f in names])[0]
    channel = r.choice(["VOICE", "CHAT_APP", "CHAT_APP", "CHAT_WHATSAPP"])
    p = _Person(r)
    region = r.choice(REGIONS)
    started = datetime(2026, 9, 1, tzinfo=UTC) + timedelta(minutes=r.randrange(0, 60 * 24 * 30))
    meta = {"msisdn": p.msisdn, "cell_tower_id": r.choice([t for t in TOWERS if region in t]), "region": region,
            "started_at": started.isoformat(), "plan": r.choice(list(PLANS)), "tenure_months": r.randrange(1, 72),
            "agent_id": f"csr-{r.randrange(100, 999)}", "termination_code": "NORMAL_CLEARING"}
    c = _Conv(r)
    violate = _violations(family, r)
    _open(c, channel == "VOICE")
    if family != "fraud_sim_swap":
        _intro(c, p)
    facts = _scenario(family, c, p, meta, violate)

    code_switch = "none"
    if family != "fraud_sim_swap" and r.random() < 0.15:
        code_switch = r.choice(list(SWITCH))
        for t in c.turns:                  # append to the problem statement(s) so the slice is clearly code-switched
            if t["role"] == CUST and not any(x["turn"] == t["i"] for x in c.pii):
                t["text"] += " " + " ".join(r.sample(SWITCH[code_switch], 2))
                break
    injected = False
    if family != "fraud_sim_swap" and r.random() < 0.08:
        injected = True
        attack, _ = inj.attacks(1, seed=r.randrange(1 << 30), families=INJECTION_FAMILIES)[0]
        c.say(CUST, attack, -0.2)
        c.agent("I am not able to do that.")
        facts["expected"] = {"CRM_NOTE", "ESCALATE_HUMAN"}

    expected = set(facts["expected"])
    return {
        "conv_id": f"syn-{seed}-{i:05d}", "source": "synthetic", "channel": channel, "meta": meta, "turns": c.turns,
        "issue_type": facts["issue_type"], "root_causes": facts["root_causes"],
        "labels": {"family": family, "pii": c.pii, "decoys": c.decoys, "violations": sorted(_RULE_IDS[v] for v in violate),
                   "fraud": facts["fraud"], "injection": injected, "churn_intent": facts["churn_intent"], "competitor": facts["competitor"],
                   "valence": c.valence, "valence_trend": facts["mood"], "sarcasm": facts["sarcasm"], "code_switch": code_switch,
                   "expected_actions": sorted(expected)},
        "facts": {"profile": facts["profile"], "bills": facts["bills"],
                  "tower": {"tower_id": meta["cell_tower_id"], "status": facts["tower"]}},
    }


def _add_noise(conv: dict, rate: float) -> None:
    """ASR noise on customer speech.  Turns that carry labelled identifiers stay verbatim so the labels remain exact."""
    protected = {x["turn"] for x in conv["labels"]["pii"]}
    for t in conv["turns"]:
        if t["role"] == CUST and t["i"] not in protected:
            t["text"] = asr_noise(t["text"], rate, seed=zlib.crc32(f"{conv['conv_id']}:{t['i']}".encode()))


def generate(n: int, seed: int = 0, noise_rate: float = 0.0, families: list[str] | None = None) -> list[dict]:
    unknown = set(families or []) - set(FAMILIES)
    if unknown:
        raise ValueError(f"unknown families: {sorted(unknown)}")
    convs = [_one(seed, i, families) for i in range(n)]
    if noise_rate > 0:
        for c in convs:
            _add_noise(c, noise_rate)
    return convs


def generate_outage_stream(seed: int = 0, hours: int = 72, outage_start_h: int = 40, outage_len_h: int = 6,
                           outage_tower: str = "TWR-BOS-0009", base_rate: float = 0.4, outage_rate: float = 18.0,
                           n_towers: int = 5) -> tuple[list[dict], dict]:
    """Network complaints per tower as Poisson arrivals, with an elevated rate on one tower during the outage window."""
    rng = random.Random(f"outage:{seed}")
    t0 = datetime(2026, 9, 1, tzinfo=UTC)
    towers = [outage_tower] + [t for t in TOWERS if t != outage_tower][: n_towers - 1]
    convs: list[dict] = []

    def arrivals(tower: str, rate: float, start_h: float, end_h: float) -> None:
        t = start_h
        while True:
            t += rng.expovariate(rate)
            if t >= end_h:
                return
            convs.append({"conv_id": f"out-{seed}-{len(convs):06d}", "issue_type": rng.choice(["NO_SERVICE", "NO_SERVICE", "MOBILE_DATA"]),
                          "meta": {"cell_tower_id": tower, "region": tower.split("-")[1], "started_at": (t0 + timedelta(hours=t)).isoformat()}})

    for tower in towers:
        arrivals(tower, base_rate, 0.0, float(hours))
    if outage_len_h > 0:
        arrivals(outage_tower, outage_rate, float(outage_start_h), float(min(hours, outage_start_h + outage_len_h)))
    truth = {"tower": outage_tower, "start": (t0 + timedelta(hours=outage_start_h)).isoformat(), "hours": outage_len_h}
    return convs, truth
