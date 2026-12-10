"""Run OrbitToll end to end against the live ReceiptEscrow on Stellar Testnet.

Produces `bench/tx_manifest.json` with every transaction hash verified on Horizon.
Needs `.env` from `scripts/testnet_setup.py`. Takes about three minutes, most of
it waiting for lock windows to expire.

    uv run python scripts/testnet_e2e.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx

from orbittoll import protocol
from orbittoll.app import Quote, create_app
from orbittoll.config import REPO_ROOT, Settings
from orbittoll.soroban import (
    EscrowError,
    LockStatus,
    Signer,
    StellarTestnetBackend,
    explorer_contract_url,
    explorer_tx_url,
)

HORIZON = "https://horizon-testnet.stellar.org"
MANIFEST = REPO_ROOT / "bench" / "tx_manifest.json"
WASM = REPO_ROOT / "target" / "wasm32v1-none" / "release" / "receipt_escrow.wasm"


def log(message: str) -> None:
    print(message, flush=True)


def horizon_tx(tx_hash: str) -> dict[str, Any]:
    response = httpx.get(f"{HORIZON}/transactions/{tx_hash}", timeout=30)
    response.raise_for_status()
    data: dict[str, Any] = response.json()
    return data


def credited_to(tx_hash: str, account: str) -> int:
    """Native stroops credited to `account` by a transaction, from Horizon effects."""
    response = httpx.get(
        f"{HORIZON}/transactions/{tx_hash}/effects", params={"limit": 50}, timeout=30
    )
    response.raise_for_status()
    total = 0
    for effect in response.json()["_embedded"]["records"]:
        if (
            effect["type"] == "account_credited"
            and effect["account"] == account
            and effect.get("asset_type") == "native"
        ):
            whole, _, frac = effect["amount"].partition(".")
            total += int(whole) * 10_000_000 + int(frac.ljust(7, "0"))
    return total


def deploy_txs(payer: str) -> list[dict[str, str]]:
    response = httpx.get(
        f"{HORIZON}/accounts/{payer}/operations",
        params={"order": "asc", "limit": 20},
        timeout=30,
    )
    response.raise_for_status()
    found = []
    for op in response.json()["_embedded"]["records"]:
        function = op.get("function", "")
        if "UploadContractWasm" in function:
            found.append({"function": "upload_wasm", "hash": op["transaction_hash"]})
        elif "CreateContract" in function:
            found.append({"function": "create_contract", "hash": op["transaction_hash"]})
    return found


def expect_rejected(case: str, expected: str, call: Any) -> dict[str, str]:
    try:
        call()
    except EscrowError as exc:
        observed = exc.code.name
        log(f"  adversarial {case}: rejected with {observed}")
        return {"case": case, "expected": expected, "observed": observed}
    raise SystemExit(f"adversarial case {case} was NOT rejected")


async def main() -> None:
    settings = replace(Settings.from_env(), backend="testnet", db_path=":memory:")
    if not (settings.contract_id and settings.payer_secret and settings.payee_secret):
        sys.exit("run scripts/testnet_setup.py first")
    payer, payee = Signer(settings.payer_secret), Signer(settings.payee_secret)
    backend = StellarTestnetBackend(
        settings.contract_id,
        reader_address=payee.address,
        rpc_url=settings.rpc_url,
        network_passphrase=settings.network_passphrase,
    )
    app = create_app(settings, backend=backend, payer=payer, payee=payee)
    agent = app.state.agent
    txs: list[dict[str, Any]] = []

    def record(function: str, scenario: str, tx_hash: str, **extra: Any) -> None:
        txs.append({"function": function, "scenario": scenario, "hash": tx_hash, **extra})
        log(f"  {function:<20} {tx_hash}")

    def show(event: dict[str, Any]) -> None:
        log(f"    [{event['step']}] {event['message']}")

    log(f"contract {settings.contract_id}")

    log("1. Happy path: LangGraph agent -> 402 -> pay_and_lock -> paid retry -> settle")
    happy = await agent.run("/v1/quote?pair=XLM-USDC&fault=none", emit=show)
    if happy.get("outcome") != "settled_verified":
        sys.exit(f"happy path failed: {happy.get('outcome')}")
    record(
        "pay_and_lock",
        "happy path (agent + paywall)",
        happy["lock_tx"],
        lockId=happy["lock_id"],
        amountStroops=happy["lock_amount"],
    )
    record(
        "settle_with_receipt",
        "happy path (agent + paywall)",
        happy["settle_tx"],
        lockId=happy["lock_id"],
        payoutStroops=settings.price_stroops,
        receiptHash=happy["payment_response"]["receiptHash"],
    )

    log("2. Fault path: upstream HTTP 500 -> withheld -> refund_expired by the agent")
    fault = await agent.run("/v1/quote?pair=XLM-USDC&fault=500", emit=show)
    if fault.get("outcome") != "refunded":
        sys.exit(f"fault path failed: {fault.get('outcome')}")
    refunded = credited_to(fault["refund_tx"], payer.address)
    if refunded != fault["lock_amount"]:
        sys.exit(f"refund credited {refunded}, expected {fault['lock_amount']}")
    record(
        "pay_and_lock",
        "fault: upstream 500 (agent + paywall)",
        fault["lock_tx"],
        lockId=fault["lock_id"],
        amountStroops=fault["lock_amount"],
    )
    record(
        "refund_expired",
        "fault: upstream 500 (agent reclaims)",
        fault["refund_tx"],
        lockId=fault["lock_id"],
        refundedStroops=refunded,
    )

    log("3. Partial capture: lock 1.0 XLM, settle 0.7 XLM, 0.3 XLM back in the same tx")
    req_hash = protocol.request_hash("GET", "/v1/quote", "pair=XLM-USDC&mode=partial")
    schema = protocol.schema_hash(Quote)
    partial_id = hashlib.sha256(b"partial|" + os.urandom(16)).digest()
    lock_amount, payout = 10_000_000, 7_000_000
    expiry = backend.latest_ledger() + 30
    lock_tx = backend.pay_and_lock(
        payer, partial_id, payee.address, settings.token_id, lock_amount, req_hash, schema, expiry
    )
    body = protocol.canonical_json(
        {
            "pair": "XLM-USDC",
            "bid": "0.41200",
            "ask": "0.41260",
            "venue": "orbittoll-demo-feed",
            "sequence": 0,
        }
    )
    response_hash = protocol.sha256(body)
    receipt = protocol.receipt_hash(partial_id, req_hash, response_hash, schema)
    adversarial = [
        expect_rejected(
            "replay lock_id",
            "ALREADY_EXISTS",
            lambda: backend.pay_and_lock(
                payer,
                partial_id,
                payee.address,
                settings.token_id,
                lock_amount,
                req_hash,
                schema,
                backend.latest_ledger() + 30,
            ),
        ),
    ]
    settle_tx = backend.settle_with_receipt(payee, partial_id, payout, response_hash, 200, receipt)
    returned = credited_to(settle_tx, payer.address)
    if returned != lock_amount - payout:
        sys.exit(f"partial remainder {returned}, expected {lock_amount - payout}")
    record(
        "pay_and_lock",
        "partial capture (direct)",
        lock_tx,
        lockId=partial_id.hex(),
        amountStroops=lock_amount,
    )
    record(
        "settle_with_receipt",
        "partial capture (direct)",
        settle_tx,
        lockId=partial_id.hex(),
        payoutStroops=payout,
        remainderStroops=returned,
        receiptHash=receipt.hex(),
    )

    log("4. Permissionless refund: payee (not the payer) cranks an expired lock")
    crank_id = hashlib.sha256(b"crank|" + os.urandom(16)).digest()
    crank_amount = 5_000_000
    # MIN_TTL_LEDGERS is 4; leave room for the ledgers that close before inclusion.
    expiry = backend.latest_ledger() + 6
    crank_lock_tx = backend.pay_and_lock(
        payer, crank_id, payee.address, settings.token_id, crank_amount, req_hash, schema, expiry
    )
    adversarial.append(
        expect_rejected(
            "refund before expiry", "NOT_EXPIRED", lambda: backend.refund_expired(payee, crank_id)
        )
    )
    backend.wait_until_ledger(expiry + 1)
    crank_receipt = protocol.receipt_hash(crank_id, req_hash, response_hash, schema)
    adversarial.append(
        expect_rejected(
            "settle after expiry",
            "EXPIRED",
            lambda: backend.settle_with_receipt(
                payee, crank_id, crank_amount, response_hash, 200, crank_receipt
            ),
        )
    )
    crank_tx = backend.refund_expired(payee, crank_id)
    adversarial.append(
        expect_rejected(
            "double refund", "NOT_LOCKED", lambda: backend.refund_expired(payer, crank_id)
        )
    )
    lock = backend.get_lock(crank_id)
    if lock is None or lock.status is not LockStatus.REFUNDED:
        sys.exit("crank refund not recorded on-chain")
    cranked = credited_to(crank_tx, payer.address)
    if cranked != crank_amount:
        sys.exit(f"crank refund credited {cranked}, expected {crank_amount}")
    record(
        "pay_and_lock",
        "permissionless refund (direct)",
        crank_lock_tx,
        lockId=crank_id.hex(),
        amountStroops=crank_amount,
    )
    record(
        "refund_expired",
        "permissionless refund signed by payee",
        crank_tx,
        lockId=crank_id.hex(),
        refundedStroops=cranked,
        caller=payee.address,
    )

    log("5. Verifying every hash on Horizon")
    deploys = deploy_txs(payer.address)
    for entry in [*deploys, *txs]:
        info = horizon_tx(entry["hash"])
        if not info["successful"]:
            sys.exit(f"{entry['hash']} not successful")
        entry.update(
            successful=True,
            ledger=info["ledger"],
            createdAt=info["created_at"],
            url=explorer_tx_url(entry["hash"]),
        )
        log(f"  ok ledger {info['ledger']} {entry['function']} {entry['hash']}")

    manifest = {
        "network": "stellar:testnet",
        "networkPassphrase": settings.network_passphrase,
        "rpcUrl": settings.rpc_url,
        "contractId": settings.contract_id,
        "contractUrl": explorer_contract_url(settings.contract_id),
        "wasmSha256": hashlib.sha256(WASM.read_bytes()).hexdigest() if WASM.exists() else None,
        "token": {"id": settings.token_id, "asset": "native XLM (Stellar Asset Contract)"},
        "accounts": {"payer": payer.address, "payee": payee.address},
        "deployment": deploys,
        "transactions": txs,
        "adversarialSimulations": adversarial,
        "happyPathReceipt": {
            "lockId": happy["lock_id"],
            "requestHash": happy["payment_response"]["requestHash"],
            "responseHash": happy["payment_response"]["responseHash"],
            "schemaHash": happy["payment_response"]["schemaHash"],
            "receiptHash": happy["payment_response"]["receiptHash"],
            "responseBody": happy["body"],
        },
        "verifiedVia": f"{HORIZON}/transactions/<hash> (successful: true)",
        "verifiedAt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n")
    log(f"wrote {MANIFEST.relative_to(REPO_ROOT)}")


if __name__ == "__main__":
    asyncio.run(main())
