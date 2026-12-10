"""Re-verifies `bench/tx_manifest.json` against live Stellar Testnet.

Skipped by default; run with `make verify-testnet` (ORBITTOLL_LIVE=1).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from orbittoll.soroban import LockStatus, StellarTestnetBackend

MANIFEST = Path(__file__).resolve().parents[1] / "bench" / "tx_manifest.json"
HORIZON = "https://horizon-testnet.stellar.org"

pytestmark = [
    pytest.mark.testnet,
    pytest.mark.skipif(os.getenv("ORBITTOLL_LIVE") != "1", reason="set ORBITTOLL_LIVE=1"),
]


@pytest.fixture(scope="module")
def manifest() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(MANIFEST.read_text())
    return data


def test_every_recorded_transaction_succeeded(manifest: dict[str, Any]) -> None:
    entries = manifest["deployment"] + manifest["transactions"]
    functions = {e["function"] for e in manifest["transactions"]}
    assert {"pay_and_lock", "settle_with_receipt", "refund_expired"} <= functions
    for entry in entries:
        tx = httpx.get(f"{HORIZON}/transactions/{entry['hash']}", timeout=30).json()
        assert tx["successful"] is True, entry["hash"]
        assert tx["ledger"] == entry["ledger"]


def test_settled_lock_carries_the_published_receipt(manifest: dict[str, Any]) -> None:
    receipt = manifest["happyPathReceipt"]
    backend = StellarTestnetBackend(manifest["contractId"], manifest["accounts"]["payee"])
    lock = backend.get_lock(bytes.fromhex(receipt["lockId"]))
    assert lock is not None
    assert lock.status is LockStatus.SETTLED
    assert lock.receipt_hash is not None and lock.receipt_hash.hex() == receipt["receiptHash"]
    assert lock.request_hash.hex() == receipt["requestHash"]
    assert lock.response_hash is not None and lock.response_hash.hex() == receipt["responseHash"]
