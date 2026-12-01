"""Connector contract suite.  Run it against a fake vendor in CI and against a real vendor sandbox to certify a connector.

``run_contract`` exercises one connector through the behaviours the action broker relies on and returns a list of failures
(empty = the connector honours the contract).  The caller supplies how to observe the vendor system:

* ``make_action(n, type)``  -> an ``ActionRequest`` whose ``action_id`` is unique per ``n``,
* ``side_effects(action)``  -> how many records the vendor holds for that action (the duplicate check),
* ``break_auth``/``fail_next`` hooks are optional; checks that need them are reported as *skipped*, never as passed.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from convoiq.connectors.base import Connector
from convoiq.contracts import ActionRequest, ActionType


@dataclass
class ContractReport:
    connector: str
    passed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed


async def run_contract(conn: Connector, action_type: ActionType, make_action: Callable[[int, ActionType], ActionRequest],
                       side_effects: Callable[[ActionRequest], Awaitable[int]],
                       with_bad_credentials: Callable[[], Connector] | None = None,
                       with_transient_failure: Callable[[], Awaitable[Connector]] | None = None) -> ContractReport:
    rep = ContractReport(conn.name)

    def check(name: str, cond: bool, detail: str = "") -> None:
        (rep.passed if cond else rep.failed).append(name if cond else f"{name}: {detail}".rstrip(": "))

    a = make_action(1, action_type)
    first = await conn.execute(a)
    check("success returns a reference", first.ok and bool(first.external_ref), first.message)

    # duplicate delivery: the same action twice (and once concurrently-ish) must leave exactly one record behind
    second = await conn.execute(a)
    n = await side_effects(a)
    check("duplicate request does not duplicate the side effect", n == 1, f"{n} records for one action_id")
    check("duplicate request reports success", second.ok, second.message)
    if first.ok and second.ok:
        check("duplicate request returns the same reference", first.external_ref == second.external_ref,
              f"{first.external_ref!r} vs {second.external_ref!r}")

    b = make_action(2, action_type)
    check("a different action creates its own record", (await conn.execute(b)).ok and await side_effects(b) == 1)

    if with_bad_credentials:
        r = await with_bad_credentials().execute(make_action(3, action_type))
        check("rejected credentials are a permanent failure", not r.ok and not r.retryable, f"ok={r.ok} retryable={r.retryable}")
    else:
        rep.skipped.append("rejected credentials are a permanent failure")

    if with_transient_failure:
        bad = await with_transient_failure()
        r = await bad.execute(make_action(4, action_type))
        check("a vendor outage is retryable, not final", not r.ok and r.retryable, f"ok={r.ok} retryable={r.retryable}")
    else:
        rep.skipped.append("a vendor outage is retryable, not final")
    return rep
