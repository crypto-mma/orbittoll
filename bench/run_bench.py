"""`make bench`: 30-call fault-injection matrix, exact x402 vs OrbitToll escrow.

Both arms call the same upstream (`orbittoll.app.quote_payload`) with the same
schedule: 15 healthy calls interleaved with 5 HTTP 500, 5 corrupt-schema and 5
timeout calls. The exact arm settles before serving, as x402 `exact` does. The
OrbitToll arm runs the real FastAPI paywall and LangGraph agent against the
in-memory twin of `ReceiptEscrow`. Writes `bench/results.json`.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from pydantic import ValidationError

from orbittoll import protocol
from orbittoll.app import Quote, create_app, quote_payload
from orbittoll.config import Settings, native_sac_id
from orbittoll.soroban import (
    EscrowError,
    EscrowErrorCode,
    InMemoryEscrowBackend,
    Signer,
)

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "bench" / "results.json"
MANIFEST = ROOT / "bench" / "tx_manifest.json"
TOKEN = native_sac_id()
PRICE = 1_000_000
FUNDS = 1_000 * PRICE
TIMEOUT_S = 0.05
FAULTS = ("500", "corrupt_schema", "timeout")


def schedule() -> list[str]:
    """Healthy and faulty calls alternate, so no 3 faults in a row trip the breaker."""
    calls = []
    for i in range(15):
        calls += ["none", FAULTS[i % 3]]
    return calls


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    failed = [r for r in rows if r["fault"] != "none"]
    paid_on_failed = sum(r["paid"] for r in failed)
    recovered = sum(r["recovered"] for r in failed)
    unrecovered = paid_on_failed - recovered
    healthy = [r for r in rows if r["fault"] == "none"]
    return {
        "calls": len(rows),
        "healthyCalls": len(healthy),
        "failedCalls": len(failed),
        "healthyDelivered": sum(1 for r in healthy if r["delivered"]),
        "spendOnFailedCallsStroops": paid_on_failed,
        "recoveredStroops": recovered,
        "unrecoveredStroops": unrecovered,
        "unrecoveredSpendPct": round(100.0 * unrecovered / paid_on_failed, 1)
        if paid_on_failed
        else 0.0,
        "receiptsVerified": sum(1 for r in healthy if r.get("receiptVerified")),
        "byFault": {
            fault: {
                "calls": sum(1 for r in failed if r["fault"] == fault),
                "unrecoveredStroops": sum(
                    r["paid"] - r["recovered"] for r in failed if r["fault"] == fault
                ),
            }
            for fault in FAULTS
        },
    }


def exact_upstream() -> FastAPI:
    app = FastAPI()
    counter = iter(range(1, 10_000))

    @app.get("/v1/quote")
    async def quote(pair: str = "XLM-USDC", fault: str = "none") -> Any:
        return await quote_payload(pair, fault, TIMEOUT_S * 4, next(counter))

    return app


async def run_exact(calls: list[str]) -> dict[str, Any]:
    """x402 `exact`: the facilitator settles the transfer, then the resource is served."""
    ledger = InMemoryEscrowBackend()
    payer, payee = Signer.random(), Signer.random()
    ledger.mint(TOKEN, payer.address, FUNDS)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=exact_upstream()), base_url="http://exact.local"
    )
    rows = []
    for fault in calls:
        ledger.transfer(TOKEN, payer.address, payee.address, PRICE)
        delivered = False
        try:
            response = await asyncio.wait_for(
                client.get(f"/v1/quote?pair=XLM-USDC&fault={fault}"), timeout=TIMEOUT_S
            )
            if response.status_code == 200:
                Quote.model_validate(response.json())
                delivered = True
        except (TimeoutError, ValidationError):
            pass
        rows.append({"fault": fault, "paid": PRICE, "recovered": 0, "delivered": delivered})
    await client.aclose()
    summary = summarize(rows)
    summary["receiptsVerified"] = None  # exact has no delivery receipt to verify
    summary["payerNetSpendStroops"] = FUNDS - ledger.balance(TOKEN, payer.address)
    return summary


async def run_orbittoll(calls: list[str]) -> dict[str, Any]:
    settings = Settings(backend="memory", token_id=TOKEN, price_stroops=PRICE, timeout_s=TIMEOUT_S)
    backend = InMemoryEscrowBackend()
    payer, payee = Signer.random(), Signer.random()
    backend.mint(TOKEN, payer.address, FUNDS)
    app = create_app(settings, backend=backend, payer=payer, payee=payee)
    agent = app.state.agent
    rows = []
    for fault in calls:
        state = await agent.run(f"/v1/quote?pair=XLM-USDC&fault={fault}")
        paid = int(state.get("lock_amount", 0))
        outcome = state.get("outcome")
        rows.append(
            {
                "fault": fault,
                "outcome": outcome,
                "paid": paid,
                "recovered": paid if outcome == "refunded" else 0,
                "delivered": outcome == "settled_verified",
                "receiptVerified": bool(state.get("receipt_verified")),
            }
        )
    summary = summarize(rows)
    summary["payerNetSpendStroops"] = FUNDS - backend.balance(TOKEN, payer.address)
    summary["escrowBalanceAfterStroops"] = backend.escrow_balance(TOKEN)
    summary["outcomes"] = {
        o: sum(1 for r in rows if r["outcome"] == o) for o in {r["outcome"] for r in rows}
    }
    summary["recoveryLatencyLedgers"] = settings.expiry_ledgers + 1
    return summary


def run_adversarial() -> list[dict[str, Any]]:
    backend = InMemoryEscrowBackend()
    payer, payee = Signer.random(), Signer.random()
    backend.mint(TOKEN, payer.address, FUNDS)
    req, schema, resp = b"\x01" * 32, b"\x02" * 32, b"\x03" * 32

    def lock(n: int) -> tuple[bytes, int]:
        lock_id = bytes([n]) * 32
        expiry = backend.latest_ledger() + 8
        backend.pay_and_lock(payer, lock_id, payee.address, TOKEN, PRICE, req, schema, expiry)
        return lock_id, expiry

    def attempt(case: str, expected: EscrowErrorCode, call: Any) -> dict[str, Any]:
        try:
            call()
            observed = "ACCEPTED"
        except EscrowError as exc:
            observed = exc.code.name
        return {
            "case": case,
            "expected": expected.name,
            "observed": observed,
            "rejected": observed == expected.name,
        }

    lock(1)
    settle_id, settle_expiry = lock(2)
    early_id, _ = lock(3)
    double_id, double_expiry = lock(4)
    receipt = protocol.receipt_hash(settle_id, req, resp, schema)
    cases = [
        attempt("replay lock_id", EscrowErrorCode.ALREADY_EXISTS, lambda: lock(1)),
        attempt(
            "refund before expiry",
            EscrowErrorCode.NOT_EXPIRED,
            lambda: backend.refund_expired(payee, early_id),
        ),
    ]
    backend.set_ledger(max(settle_expiry, double_expiry) + 1)
    cases.append(
        attempt(
            "settle after expiry",
            EscrowErrorCode.EXPIRED,
            lambda: backend.settle_with_receipt(payee, settle_id, PRICE, resp, 200, receipt),
        )
    )
    backend.refund_expired(payee, double_id)
    cases.append(
        attempt(
            "double refund",
            EscrowErrorCode.NOT_LOCKED,
            lambda: backend.refund_expired(payer, double_id),
        )
    )
    return cases


def receipts(arm: dict[str, Any]) -> str:
    verified = arm["receiptsVerified"]
    return "n/a" if verified is None else f"{verified}/{arm['healthyCalls']}"


async def main() -> int:
    started = time.perf_counter()
    calls = schedule()
    exact = await run_exact(calls)
    orbittoll = await run_orbittoll(calls)
    adversarial = run_adversarial()
    live: list[Any] = []
    if MANIFEST.exists():
        live = json.loads(MANIFEST.read_text()).get("adversarialSimulations", [])

    results = {
        "benchmark": "unrecovered spend on failed paid API calls",
        "n": len(calls),
        "matrix": {"healthy": calls.count("none"), **{f: calls.count(f) for f in FAULTS}},
        "priceStroops": PRICE,
        "slaTimeoutSeconds": TIMEOUT_S,
        "arms": {"exact-x402": exact, "orbittoll": orbittoll},
        "adversarial": {
            "rejected": sum(c["rejected"] for c in adversarial),
            "total": len(adversarial),
            "cases": adversarial,
            "liveTestnetSimulation": live,
        },
        "conditions": (
            "In-process FastAPI over httpx ASGI transport; OrbitToll arm uses the "
            "InMemoryEscrowBackend twin of ReceiptEscrow; exact arm settles on the same "
            "in-memory token ledger before serving."
        ),
        "runtimeSeconds": round(time.perf_counter() - started, 2),
    }
    RESULTS.write_text(json.dumps(results, indent=2) + "\n")

    print(f"{'arm':<12} {'failed':>6} {'paid on failed':>15} {'unrecovered':>12} {'receipts':>9}")
    for name, arm in results["arms"].items():
        print(
            f"{name:<12} {arm['failedCalls']:>6} {arm['spendOnFailedCallsStroops']:>15} "
            f"{arm['unrecoveredSpendPct']:>11}% {receipts(arm):>9}"
        )
    adv = results["adversarial"]
    print(f"adversarial  {adv['rejected']}/{adv['total']} rejected")
    print(f"wrote {RESULTS.relative_to(ROOT)}")

    ok = (
        orbittoll["unrecoveredStroops"] == 0
        and orbittoll["receiptsVerified"] == orbittoll["healthyCalls"]
        and orbittoll["escrowBalanceAfterStroops"] == 0
        and results["adversarial"]["rejected"] == results["adversarial"]["total"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
