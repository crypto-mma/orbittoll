"""LangGraph buyer agent with deterministic spend guardrails.

plan -> call_or_quote -> guard -> lock_escrow -> retry_paid_call
     -> verify_receipt | reclaim_expired -> report

No LLM is needed: the planner is deterministic, and every spending decision is
made by plain Python in `Guardrails`. The secret key lives inside `Signer` and
never enters graph state, events or logs.
"""

from __future__ import annotations

import asyncio
import operator
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, TypedDict, cast

import httpx
from langgraph.graph import END, START, StateGraph

from orbittoll import protocol
from orbittoll.soroban import (
    BackendError,
    EscrowBackend,
    EscrowError,
    LockStatus,
    Signer,
)

Emit = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class GuardPolicy:
    allowed_payees: frozenset[str]
    allowed_contracts: frozenset[str]
    max_per_call: int = 2_000_000
    session_budget: int = 50_000_000
    max_expiry_ledgers: int = 60
    max_open_locks: int = 3
    strike_limit: int = 3


@dataclass
class Guardrails:
    """Budget, allowlist and circuit breaker. Shared by every run of one agent."""

    policy: GuardPolicy
    spent: int = 0
    open_locks: dict[str, int] = field(default_factory=dict)
    strikes: Counter[str] = field(default_factory=Counter)
    denylist: set[str] = field(default_factory=set)

    @property
    def committed(self) -> int:
        return self.spent + sum(self.open_locks.values())

    def check(self, offer: protocol.EscrowOffer) -> str | None:
        p = self.policy
        if offer.pay_to in self.denylist:
            return "payee_denylisted"
        if offer.pay_to not in p.allowed_payees:
            return "payee_not_allowlisted"
        if offer.contract not in p.allowed_contracts:
            return "contract_not_allowlisted"
        if offer.expiry_ledgers > p.max_expiry_ledgers:
            return "expiry_window_too_long"
        if offer.amount > p.max_per_call:
            return "per_call_cap_exceeded"
        if self.committed + offer.amount > p.session_budget:
            return "session_budget_exceeded"
        if len(self.open_locks) >= p.max_open_locks:
            return "too_many_open_locks"
        return None

    def opened(self, lock_id: str, amount: int) -> None:
        self.open_locks[lock_id] = amount

    def closed(self, lock_id: str, paid: int) -> None:
        self.open_locks.pop(lock_id, None)
        self.spent += paid

    def succeeded(self, payee: str) -> None:
        self.strikes[payee] = 0

    def strike(self, payee: str) -> None:
        self.strikes[payee] += 1
        if self.strikes[payee] >= self.policy.strike_limit:
            self.denylist.add(payee)

    def quarantine(self, payee: str) -> None:
        self.denylist.add(payee)

    def reset(self) -> None:
        self.spent = 0
        self.open_locks.clear()
        self.strikes.clear()
        self.denylist.clear()

    def snapshot(self) -> dict[str, Any]:
        return {
            "spent": self.spent,
            "reserved": sum(self.open_locks.values()),
            "budget": self.policy.session_budget,
            "openLocks": len(self.open_locks),
            "strikes": dict(self.strikes),
            "strikeLimit": self.policy.strike_limit,
            "denylist": sorted(self.denylist),
        }


class AgentState(TypedDict, total=False):
    path: str
    request_hash: str
    offer: dict[str, Any]
    decision: str
    lock_id: str
    lock_tx: str
    lock_amount: int
    expiry_ledger: int
    status_code: int
    body: str
    payment_response: dict[str, Any]
    settle_tx: str
    receipt_verified: bool
    refund_tx: str
    outcome: str
    events: Annotated[list[dict[str, Any]], operator.add]


def _event(step: str, message: str, **data: Any) -> dict[str, Any]:
    return {"step": step, "message": message, **data}


class OrbitTollAgent:
    def __init__(
        self,
        *,
        backend: EscrowBackend,
        signer: Signer,
        http: httpx.AsyncClient,
        policy: GuardPolicy,
        refund_wait_s: float = 180.0,
    ) -> None:
        self.backend = backend
        self.signer = signer
        self.http = http
        self.guard = Guardrails(policy)
        self.refund_wait_s = refund_wait_s
        self._emit: Emit | None = None
        self._run_lock = asyncio.Lock()
        self.graph = self._build()

    async def run(self, path: str, emit: Emit | None = None) -> AgentState:
        async with self._run_lock:
            self._emit = emit
            try:
                result = await self.graph.ainvoke({"path": path, "events": []})
            finally:
                self._emit = None
            return cast(AgentState, result)

    async def reset(self) -> None:
        """Clears spend, strikes and the denylist once no run is in flight."""
        async with self._run_lock:
            self.guard.reset()

    def _log(self, step: str, message: str, **data: Any) -> list[dict[str, Any]]:
        event = _event(step, message, **data)
        if self._emit is not None:
            self._emit(event)
        return [event]

    def _build(self) -> Any:
        graph = StateGraph(AgentState)
        graph.add_node("plan", self.plan)
        graph.add_node("call_or_quote", self.call_or_quote)
        graph.add_node("guard", self.guard_node)
        graph.add_node("lock_escrow", self.lock_escrow)
        graph.add_node("retry_paid_call", self.retry_paid_call)
        graph.add_node("verify_receipt", self.verify_receipt)
        graph.add_node("reclaim_expired", self.reclaim_expired)
        graph.add_node("report", self.report)

        graph.add_edge(START, "plan")
        graph.add_edge("plan", "call_or_quote")
        graph.add_conditional_edges(
            "call_or_quote", self._after_quote, {"guard": "guard", "report": "report"}
        )
        graph.add_conditional_edges(
            "guard", self._after_guard, {"lock_escrow": "lock_escrow", "report": "report"}
        )
        graph.add_conditional_edges(
            "lock_escrow",
            self._after_lock,
            {"retry_paid_call": "retry_paid_call", "report": "report"},
        )
        graph.add_conditional_edges(
            "retry_paid_call",
            self._after_paid_call,
            {"verify_receipt": "verify_receipt", "reclaim_expired": "reclaim_expired"},
        )
        graph.add_edge("verify_receipt", "report")
        graph.add_edge("reclaim_expired", "report")
        graph.add_edge("report", END)
        return graph.compile()

    # Nodes ------------------------------------------------------------------

    async def plan(self, state: AgentState) -> dict[str, Any]:
        url = httpx.URL(state["path"])
        req_hash = protocol.request_hash("GET", url.path, url.query.decode())
        return {
            "request_hash": req_hash.hex(),
            "events": self._log("plan", f"GET {state['path']}", requestHash=req_hash.hex()),
        }

    async def call_or_quote(self, state: AgentState) -> dict[str, Any]:
        response = await self.http.get(state["path"])
        if response.status_code != 402:
            return {
                "status_code": response.status_code,
                "body": response.content.decode("utf-8", errors="replace"),
                "outcome": "free",
                "events": self._log(
                    "call_or_quote", f"HTTP {response.status_code} without payment"
                ),
            }
        challenge = protocol.decode_header(response.headers[protocol.PAYMENT_REQUIRED])
        try:
            offer = protocol.EscrowOffer.from_challenge(challenge)
        except (ValueError, KeyError):
            return {
                "outcome": "no_escrow_offer",
                "events": self._log("call_or_quote", "402 without an escrow offer"),
            }
        schemes = [entry.get("scheme") for entry in challenge.get("accepts", [])]
        return {
            "offer": offer.accept_entry(),
            "events": self._log(
                "call_or_quote",
                f"402 Payment Required: {offer.amount} stroops, schemes {schemes}",
                amount=offer.amount,
                payTo=offer.pay_to,
                schemes=schemes,
            ),
        }

    async def guard_node(self, state: AgentState) -> dict[str, Any]:
        offer = self._offer(state)
        reason = self.guard.check(offer)
        if reason is not None:
            return {
                "decision": reason,
                "outcome": "denied",
                "events": self._log("guard", f"denied: {reason}", budget=self.guard.snapshot()),
            }
        return {
            "decision": "approved",
            "events": self._log("guard", "approved", budget=self.guard.snapshot()),
        }

    async def lock_escrow(self, state: AgentState) -> dict[str, Any]:
        offer = self._offer(state)
        req_hash = bytes.fromhex(state["request_hash"])
        lock_id = protocol.derive_lock_id(self.signer.address, offer.pay_to, req_hash, offer.nonce)
        try:
            current = await asyncio.to_thread(self.backend.latest_ledger)
            expiry = current + offer.expiry_ledgers
            tx = await asyncio.to_thread(
                self.backend.pay_and_lock,
                self.signer,
                lock_id,
                offer.pay_to,
                offer.asset,
                offer.amount,
                req_hash,
                offer.schema_hash,
                expiry,
            )
        except (EscrowError, BackendError) as exc:
            return {"outcome": "lock_failed", "events": self._log("lock_escrow", f"failed: {exc}")}
        self.guard.opened(lock_id.hex(), offer.amount)
        return {
            "lock_id": lock_id.hex(),
            "lock_tx": tx,
            "lock_amount": offer.amount,
            "expiry_ledger": expiry,
            "events": self._log(
                "lock_escrow",
                f"locked {offer.amount} stroops until ledger {expiry}",
                lockId=lock_id.hex(),
                tx=tx,
                amount=offer.amount,
                expiryLedger=expiry,
                budget=self.guard.snapshot(),
            ),
        }

    async def retry_paid_call(self, state: AgentState) -> dict[str, Any]:
        offer = self._offer(state)
        payment = protocol.EscrowPayment(
            lock_id=bytes.fromhex(state["lock_id"]),
            lock_tx=state["lock_tx"],
            payer=self.signer.address,
            request_hash=bytes.fromhex(state["request_hash"]),
            nonce=offer.nonce,
        )
        try:
            response = await self.http.get(
                state["path"],
                headers={protocol.PAYMENT_SIGNATURE: payment.to_header()},
                timeout=offer.max_timeout_seconds,
            )
        except httpx.HTTPError as exc:
            # No answer reached the agent, so treat the call as failed and let
            # reclaim_expired return the lock once it expires.
            reason = f"transport_error:{type(exc).__name__}"
            failed = {"settled": False, "reason": reason}
            return {
                "status_code": 0,
                "payment_response": failed,
                "events": self._log("retry_paid_call", reason, paymentResponse=failed),
            }
        header = response.headers.get(protocol.PAYMENT_RESPONSE)
        info = protocol.decode_header(header) if header else {}
        detail = "settled" if info.get("settled") else info.get("reason") or response.text[:80]
        return {
            "status_code": response.status_code,
            "body": response.content.decode("utf-8", errors="replace"),
            "payment_response": info,
            "events": self._log(
                "retry_paid_call",
                f"HTTP {response.status_code}: {detail}",
                statusCode=response.status_code,
                paymentResponse=info,
            ),
        }

    async def verify_receipt(self, state: AgentState) -> dict[str, Any]:
        offer = self._offer(state)
        info = state.get("payment_response", {})
        lock_id = bytes.fromhex(state["lock_id"])
        response_hash = protocol.sha256(state["body"].encode())
        computed = protocol.receipt_hash(
            lock_id, bytes.fromhex(state["request_hash"]), response_hash, offer.schema_hash
        )
        lock = await asyncio.to_thread(self.backend.get_lock, lock_id)
        payout = lock.payout if lock is not None else 0
        self.guard.closed(state["lock_id"], payout)
        checks = {
            "header": info.get("receiptHash") == computed.hex(),
            "onChain": lock is not None
            and lock.status is LockStatus.SETTLED
            and lock.receipt_hash == computed,
        }
        if all(checks.values()):
            self.guard.succeeded(offer.pay_to)
            return {
                "settle_tx": str(info.get("settleTx", "")),
                "receipt_verified": True,
                "outcome": "settled_verified",
                "events": self._log(
                    "verify_receipt",
                    "receipt verified against response body and on-chain lock",
                    receiptHash=computed.hex(),
                    settleTx=info.get("settleTx"),
                    payout=payout,
                    budget=self.guard.snapshot(),
                ),
            }
        self.guard.quarantine(offer.pay_to)
        return {
            "settle_tx": str(info.get("settleTx", "")),
            "receipt_verified": False,
            "outcome": "receipt_mismatch",
            "events": self._log(
                "verify_receipt",
                "receipt mismatch: payee quarantined",
                checks=checks,
                budget=self.guard.snapshot(),
            ),
        }

    async def reclaim_expired(self, state: AgentState) -> dict[str, Any]:
        offer = self._offer(state)
        lock_id = bytes.fromhex(state["lock_id"])
        self.guard.strike(offer.pay_to)
        target = state["expiry_ledger"] + 1
        events = self._log("reclaim_expired", f"waiting for ledger {target} to reclaim")
        try:
            await asyncio.to_thread(self.backend.wait_until_ledger, target, self.refund_wait_s)
            tx = await asyncio.to_thread(self.backend.refund_expired, self.signer, lock_id)
        except (EscrowError, BackendError) as exc:
            lock = await asyncio.to_thread(self.backend.get_lock, lock_id)
            paid = lock.payout if lock is not None else 0
            self.guard.closed(state["lock_id"], paid)
            return {
                "outcome": "reclaim_failed",
                "events": events + self._log("reclaim_expired", f"refund failed: {exc}"),
            }
        self.guard.closed(state["lock_id"], 0)
        return {
            "refund_tx": tx,
            "outcome": "refunded",
            "events": events
            + self._log(
                "reclaim_expired",
                f"refunded {state['lock_amount']} stroops to payer",
                tx=tx,
                budget=self.guard.snapshot(),
            ),
        }

    async def report(self, state: AgentState) -> dict[str, Any]:
        outcome = state.get("outcome", "unknown")
        return {"events": self._log("report", outcome, budget=self.guard.snapshot())}

    # Routing ----------------------------------------------------------------

    @staticmethod
    def _after_quote(state: AgentState) -> Literal["guard", "report"]:
        return "guard" if "offer" in state else "report"

    @staticmethod
    def _after_guard(state: AgentState) -> Literal["lock_escrow", "report"]:
        return "lock_escrow" if state.get("decision") == "approved" else "report"

    @staticmethod
    def _after_lock(state: AgentState) -> Literal["retry_paid_call", "report"]:
        return "retry_paid_call" if "lock_id" in state else "report"

    @staticmethod
    def _after_paid_call(state: AgentState) -> Literal["verify_receipt", "reclaim_expired"]:
        settled = state.get("status_code") == 200 and state.get("payment_response", {}).get(
            "settled"
        )
        return "verify_receipt" if settled else "reclaim_expired"

    @staticmethod
    def _offer(state: AgentState) -> protocol.EscrowOffer:
        return protocol.EscrowOffer.from_challenge({"accepts": [state["offer"]]})
