"""One offline dispatch of a due Neuroday slot in a fixture workspace.

The injected transport must deduplicate repeatable sync effects by the
dispatch idempotency key within this workspace. The runner has no scheduler,
integration credentials, or network transport.
"""
from dataclasses import dataclass

from neuroday_daily_jobs import SCHEDULES, assert_current, claim, finish
from neuroday_imports import _external_key


@dataclass(frozen=True)
class Dispatch:
    account: int
    job: str
    day: str
    timezone_name: str
    idempotency_key: str
    attempt: int


def _dispatch(ticket, timezone_name):
    return Dispatch(
        account=ticket.account, job=ticket.job, day=ticket.day,
        timezone_name=timezone_name,
        idempotency_key=_external_key("neuroday-daily", ticket.account, ticket.job, ticket.day),
        attempt=ticket.attempt,
    )


async def sync_due(workspace, account, job, timezone_name, *, transport, clock):
    """Claim a retry-safe import and fence completion across interruptions."""
    if job not in SCHEDULES or not SCHEDULES[job].retry_safe:
        raise ValueError("This runner accepts only retry-safe jobs")
    ticket = claim(workspace, account, job, clock(), timezone_name)
    if ticket is None:
        return "not_due"
    def guard(db):
        assert_current(db, ticket, clock())

    try:
        confirmed = await transport(_dispatch(ticket, timezone_name), guard) is True
    except Exception:
        confirmed = False
    if not finish(workspace, ticket, clock(), success=confirmed):
        return "stale"
    return "done" if confirmed else "retry_scheduled"


def run_due(workspace, account, job, timezone_name, *, transport, clock):
    """Claim, dispatch and record a due slot without holding SQLite over I/O.

    A transport returns True only for a confirmed result. A failed or
    ambiguous notification consumes its slot. A repeatable sync uses the
    queue's existing backoff and fencing even after a worker restart.
    """
    workspace.require_fixture_writes()
    if not callable(transport) or not callable(clock):
        raise TypeError("An injected transport and clock are required.")
    ticket = claim(workspace, account, job, clock(), timezone_name)
    if ticket is None:
        return "not_due"
    dispatch = _dispatch(ticket, timezone_name)
    try:
        confirmed = transport(dispatch) is True
    except Exception:
        # Failure details can contain private payload and never leave the runner.
        confirmed = False

    if not confirmed and not SCHEDULES[ticket.job].retry_safe:
        return "consumed"
    if not finish(workspace, ticket, clock(), success=confirmed):
        return "stale"
    return "done" if confirmed else "retry_scheduled"
