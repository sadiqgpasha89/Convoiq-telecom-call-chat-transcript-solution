"""Feature extraction shared by training, enrichment and the agents."""
from __future__ import annotations

import numpy as np

from convoiq.contracts import Speaker, Turn
from convoiq.nlp.sentiment import analyze_sentiment
from convoiq.nlp.text import conversation_text, customer_turns, norm

FIX_PREFIXES = ("toggle_", "set_", "reset_", "reseat_", "reboot_", "grant_", "disconnect_", "enable_", "refuel_", "resume_", "send_", "make_")
STRUCT_NAMES = ["n_turns", "n_customer_turns", "n_agent_turns", "mean_customer_words", "n_tool_calls", "n_distinct_tools", "n_fix_calls",
                "n_user_tool_calls", "n_tool_errors", "n_transfer_calls", "transfer_language", "customer_thanks", "customer_still_broken",
                "customer_confirms_fixed", "last_customer_valence", "mean_customer_valence", "frustration", "last_tool_good", "last_tool_bad"]

_THANKS = ("thank", "appreciate", "great", "perfect", "awesome")
_BROKEN = ("still not", "still no", "not working", "didn't work", "did not work", "doesn't work", "still seeing", "still showing", "same issue")
_FIXED = ("working now", "works now", "is working", "that fixed", "resolved", "excellent", "all set", "back to normal")
_TOOL_GOOD = ("connected", "excellent", "successfully", "can send", "active", "granted")
_TOOL_BAD = ("no service", "cannot", "can't", "poor", "failed", "error", "suspended", "disconnected", "no signal")


def customer_view(turns: list[Turn]) -> str:
    """Normalised customer speech only (what the caller said about the problem)."""
    return " ".join(norm(t.text) for t in customer_turns(turns))


def model_text(turns: list[Turn], max_turns: int | None = None) -> str:
    """Dialogue plus tool-call pseudo-words; ``max_turns`` restricts to a conversation prefix."""
    return conversation_text(turns, include_tools=True, max_turns=max_turns)


def struct_vector(turns: list[Turn]) -> np.ndarray:
    cust = customer_turns(turns)
    agent = [t for t in turns if t.role in (Speaker.AGENT, Speaker.BOT)]
    calls = [tc for t in turns for tc in t.tool_calls]
    tail = " ".join((t.text or "").lower() for t in cust[-2:])
    results = [(t.text or "").lower() for t in turns if t.role == Speaker.TOOL]
    last = " ".join(results[-2:])
    sent = analyze_sentiment(turns)
    values = [
        len(turns), len(cust), len(agent), float(np.mean([len(t.text.split()) for t in cust])) if cust else 0.0,
        len(calls), len({c.name for c in calls}), sum(c.name.startswith(FIX_PREFIXES) for c in calls),
        sum(c.requestor == "user" for c in calls), sum(t.is_error for t in turns), sum("transfer" in c.name for c in calls),
        sum("transfer" in (t.text or "").lower() for t in agent), sum(w in tail for w in _THANKS), sum(w in tail for w in _BROKEN),
        sum(w in tail for w in _FIXED), sent.per_turn[-1] if sent.per_turn else 0.0, sent.mean, sent.frustration_index,
        sum(w in last for w in _TOOL_GOOD), sum(w in last for w in _TOOL_BAD),
    ]
    return np.asarray(values, dtype=float)
