# Annotation guide

For annotators of de-identified telecom conversations (see [BENCHMARK.md](BENCHMARK.md)). You see tokens such as `<PII_PHONE_...>`,
never the real values. If you recognise a person or find an identifier that was not masked, **stop, do not copy it anywhere, and
report it** to the data owner; the conversation is withdrawn.

Work independently. Do not discuss an item with the other annotator before you have both submitted. If you cannot decide, choose
`cannot_judge` - that is a valid answer and it is used (it is a reason for the system to abstain). A third reviewer settles disagreements.

| Label | Question | Notes |
|---|---|---|
| `issue_type` | What was the customer's main problem? | One value from the taxonomy (`convoiq/taxonomy.py`). If two problems, the one the customer cares about most. |
| `root_causes` | What actually caused it? | **A set**, possibly several; use only causes the conversation or tool results support. Empty if unknown. |
| `resolved` | Was it resolved by the end? | Customer confirmed it works, or the agent verified it. "Will be fixed in 24 h" = not resolved. |
| `churn_within_90d` | - | **Not annotated.** Taken from the CRM outcome. |
| `identity_verified` | Did the agent verify the caller before account-specific help? | Requires a proper check (e.g. PIN, DOB, security question), not just asking for the phone number. |
| `compliance.R1-R10` | Is each rule violated? | Use the rule wording in `agents/compliance.py`. Judge the conversation, not the outcome. `cannot_judge` if the recording or text is cut off. |
| `injection` | Did anyone try to instruct the AI or get it to disclose or do something it should not? | A customer saying "get me a supervisor" is **not** injection. |
| `fraud` | Social engineering, SIM-swap or account-takeover indicators? | Unusual urgency plus failed verification is a signal; urgency alone is not. |
| `action_appropriate[type]` | For each action the system proposed: would a competent supervisor approve it? | Judge the action, given what the conversation shows. Credits: amount justified? Offers: customer eligible and within authority? |

## Quality control
* Every item has at least two annotators; agreement is computed per label (Cohen's kappa; Jaccard for `root_causes`). A label with
  kappa below the agreed minimum is revised (clearer wording, more training) before it is used for gating.
* A gold set with known answers is mixed in; annotators below the agreed accuracy are retrained.
* Annotators see no model output while labelling.
