from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace

import httpx
import pytest

from orbittoll import protocol
from orbittoll.agent import GuardPolicy, OrbitTollAgent
from orbittoll.soroban import LockStatus

from .conftest import FUNDS, PRICE, TOKEN, Harness

pytestmark = pytest.mark.anyio
HAPPY = "/v1/quote?pair=XLM-USDC&fault=none"
FAULT = "/v1/quote?pair=XLM-USDC&fault=500"


def agent_of(h: Harness) -> OrbitTollAgent:
    agent: OrbitTollAgent = h.app.state.agent
    return agent


async def test_happy_path_verifies_receipt_end_to_end(make_harness: Callable[..., Harness]) -> None:
    h = make_harness()
    agent = agent_of(h)
    seen: list[dict[str, object]] = []
    state = await agent.run(HAPPY, emit=seen.append)
    assert state["outcome"] == "settled_verified"
    assert state["receipt_verified"] is True
    assert [e["step"] for e in state["events"]] == [
        "plan",
        "call_or_quote",
        "guard",
        "lock_escrow",
        "retry_paid_call",
        "verify_receipt",
        "report",
    ]
    assert seen == state["events"]
    lock = h.backend.get_lock(bytes.fromhex(state["lock_id"]))
    assert lock is not None and lock.status is LockStatus.SETTLED
    assert agent.guard.spent == PRICE and not agent.guard.open_locks
    assert h.backend.balance(TOKEN, h.payee.address) == PRICE


@pytest.mark.parametrize("fault", ["500", "corrupt_schema", "timeout"])
async def test_fault_path_reclaims_the_full_lock(
    make_harness: Callable[..., Harness], fault: str
) -> None:
    h = make_harness()
    agent = agent_of(h)
    state = await agent.run(f"/v1/quote?pair=XLM-USDC&fault={fault}")
    assert state["outcome"] == "refunded"
    assert [e["step"] for e in state["events"]][-3:] == [
        "reclaim_expired",
        "reclaim_expired",
        "report",
    ]
    lock = h.backend.get_lock(bytes.fromhex(state["lock_id"]))
    assert lock is not None and lock.status is LockStatus.REFUNDED
    assert h.backend.balance(TOKEN, h.payer.address) == FUNDS
    assert h.backend.balance(TOKEN, h.payee.address) == 0
    assert agent.guard.spent == 0 and not agent.guard.open_locks


async def test_session_budget_cap_blocks_before_any_lock(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness()
    agent = agent_of(h)
    agent.guard.policy = replace(agent.guard.policy, session_budget=PRICE - 1)
    state = await agent.run(HAPPY)
    assert (state["outcome"], state["decision"]) == ("denied", "session_budget_exceeded")
    assert h.backend.locks() == {}
    assert h.backend.balance(TOKEN, h.payer.address) == FUNDS


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"max_per_call": PRICE - 1}, "per_call_cap_exceeded"),
        ({"allowed_payees": frozenset({"GSOMEONEELSE"})}, "payee_not_allowlisted"),
        ({"allowed_contracts": frozenset({"CSOMEOTHER"})}, "contract_not_allowlisted"),
        ({"max_expiry_ledgers": 7}, "expiry_window_too_long"),
        ({"max_open_locks": 0}, "too_many_open_locks"),
    ],
)
async def test_guard_rejections(
    make_harness: Callable[..., Harness], change: dict[str, object], reason: str
) -> None:
    h = make_harness()
    agent = agent_of(h)
    agent.guard.policy = replace(agent.guard.policy, **change)  # type: ignore[arg-type]
    state = await agent.run(HAPPY)
    assert (state["outcome"], state["decision"]) == ("denied", reason)
    assert h.backend.locks() == {}


async def test_three_strike_circuit_breaker_denylists_payee(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness()
    agent = agent_of(h)
    for _ in range(3):
        assert (await agent.run(FAULT))["outcome"] == "refunded"
    assert h.payee.address in agent.guard.denylist
    state = await agent.run(HAPPY)
    assert (state["outcome"], state["decision"]) == ("denied", "payee_denylisted")
    assert len(h.backend.locks()) == 3
    assert h.backend.balance(TOKEN, h.payer.address) == FUNDS


async def test_success_resets_strikes(make_harness: Callable[..., Harness]) -> None:
    h = make_harness()
    agent = agent_of(h)
    for path in (FAULT, FAULT, HAPPY, FAULT, FAULT):
        await agent.run(path)
    assert agent.guard.strikes[h.payee.address] == 2
    assert h.payee.address not in agent.guard.denylist


class TamperingTransport(httpx.AsyncBaseTransport):
    """A man in the middle that flips one byte of every successful response body."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self.inner.handle_async_request(request)
        if response.status_code != 200:
            return response
        body = bytearray(await response.aread())
        body[body.index(b"0.41200")] = ord("9")
        return httpx.Response(200, headers=response.headers, content=bytes(body))


async def test_tampered_response_quarantines_payee(make_harness: Callable[..., Harness]) -> None:
    h = make_harness(transport_wrapper=TamperingTransport)
    agent = agent_of(h)
    state = await agent.run(HAPPY)
    assert state["outcome"] == "receipt_mismatch"
    assert state["receipt_verified"] is False
    assert h.payee.address in agent.guard.denylist
    assert (await agent.run(HAPPY))["decision"] == "payee_denylisted"


async def test_secret_key_never_enters_state_or_events(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness()
    agent = agent_of(h)
    state = await agent.run(HAPPY)
    secret = agent.signer._keypair.secret
    assert secret not in json.dumps(state, default=str)
    assert secret not in repr(agent.__dict__)


def test_policy_defaults_match_spec() -> None:
    policy = GuardPolicy(allowed_payees=frozenset(), allowed_contracts=frozenset())
    assert (policy.max_expiry_ledgers, policy.max_open_locks, policy.strike_limit) == (60, 3, 3)


class DroppingTransport(httpx.AsyncBaseTransport):
    """Fails every paid retry with a transport error, optionally after the seller answered."""

    def __init__(
        self, inner: httpx.AsyncBaseTransport, error: type[httpx.HTTPError], after: bool
    ) -> None:
        self.inner = inner
        self.error = error
        self.after = after

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if protocol.PAYMENT_SIGNATURE not in request.headers:
            return await self.inner.handle_async_request(request)
        if self.after:
            await (await self.inner.handle_async_request(request)).aread()
        raise self.error("dropped by test transport", request=request)


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError])
async def test_transport_error_on_paid_retry_refunds_the_lock(
    make_harness: Callable[..., Harness], error: type[httpx.HTTPError]
) -> None:
    h = make_harness(transport_wrapper=lambda inner: DroppingTransport(inner, error, False))
    agent = agent_of(h)
    state = await agent.run(HAPPY)
    reason = f"transport_error:{error.__name__}"
    assert state["outcome"] == "refunded"
    assert state["payment_response"] == {"settled": False, "reason": reason}
    assert reason in [e["message"] for e in state["events"]]
    lock = h.backend.get_lock(bytes.fromhex(state["lock_id"]))
    assert lock is not None and lock.status is LockStatus.REFUNDED
    assert h.backend.balance(TOKEN, h.payer.address) == FUNDS
    assert h.backend.escrow_balance(TOKEN) == 0
    assert agent.guard.open_locks == {}
    assert agent.guard.spent == 0
    assert agent.guard.strikes[h.payee.address] == 1
    assert h.payee.address not in agent.guard.denylist


async def test_response_lost_after_settle_counts_the_payout(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness(
        transport_wrapper=lambda inner: DroppingTransport(inner, httpx.ReadTimeout, True)
    )
    agent = agent_of(h)
    state = await agent.run(HAPPY)
    assert state["outcome"] == "reclaim_failed"
    lock = h.backend.get_lock(bytes.fromhex(state["lock_id"]))
    assert lock is not None and lock.status is LockStatus.SETTLED
    assert agent.guard.open_locks == {}
    assert agent.guard.spent == PRICE
