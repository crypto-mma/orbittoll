"""The 4-case adversarial suite plus ledger-boundary parity with the Rust contract."""

from __future__ import annotations

import pytest

from orbittoll import protocol
from orbittoll.soroban import (
    MAX_TTL_LEDGERS,
    MIN_TTL_LEDGERS,
    BackendError,
    EscrowError,
    EscrowErrorCode,
    InMemoryEscrowBackend,
    LockStatus,
    Signer,
)

TOKEN = "CTOKEN"
AMOUNT = 100
REQ = b"\x22" * 32
SCHEMA = b"\x44" * 32
RESP = b"\x33" * 32


@pytest.fixture
def chain() -> tuple[InMemoryEscrowBackend, Signer, Signer]:
    backend = InMemoryEscrowBackend(start_ledger=1_000)
    payer, payee = Signer.random(), Signer.random()
    backend.mint(TOKEN, payer.address, 10_000)
    return backend, payer, payee


def lock(
    chain: tuple[InMemoryEscrowBackend, Signer, Signer], n: int, window: int = 8
) -> tuple[bytes, int]:
    backend, payer, payee = chain
    lock_id = bytes([n]) * 32
    expiry = backend.latest_ledger() + window
    backend.pay_and_lock(payer, lock_id, payee.address, TOKEN, AMOUNT, REQ, SCHEMA, expiry)
    return lock_id, expiry


def settle(
    chain: tuple[InMemoryEscrowBackend, Signer, Signer], lock_id: bytes, payout: int = AMOUNT
) -> str:
    backend, _, payee = chain
    receipt = protocol.receipt_hash(lock_id, REQ, RESP, SCHEMA)
    return backend.settle_with_receipt(payee, lock_id, payout, RESP, 200, receipt)


def code_of(call: object) -> EscrowErrorCode:
    with pytest.raises(EscrowError) as info:
        call()  # type: ignore[operator]
    return info.value.code


def test_adversarial_replay_lock(chain: tuple[InMemoryEscrowBackend, Signer, Signer]) -> None:
    lock(chain, 1)
    assert code_of(lambda: lock(chain, 1)) is EscrowErrorCode.ALREADY_EXISTS
    assert chain[0].escrow_balance(TOKEN) == AMOUNT


def test_adversarial_settle_after_expiry(
    chain: tuple[InMemoryEscrowBackend, Signer, Signer],
) -> None:
    lock_id, expiry = lock(chain, 2)
    chain[0].set_ledger(expiry + 1)
    assert code_of(lambda: settle(chain, lock_id)) is EscrowErrorCode.EXPIRED


def test_adversarial_refund_before_expiry(
    chain: tuple[InMemoryEscrowBackend, Signer, Signer],
) -> None:
    backend, _, payee = chain
    lock_id, expiry = lock(chain, 3)
    backend.set_ledger(expiry)
    assert code_of(lambda: backend.refund_expired(payee, lock_id)) is EscrowErrorCode.NOT_EXPIRED


def test_adversarial_double_refund(chain: tuple[InMemoryEscrowBackend, Signer, Signer]) -> None:
    backend, payer, payee = chain
    lock_id, expiry = lock(chain, 4)
    backend.set_ledger(expiry + 1)
    backend.refund_expired(payee, lock_id)
    assert code_of(lambda: backend.refund_expired(payer, lock_id)) is EscrowErrorCode.NOT_LOCKED
    assert backend.balance(TOKEN, payer.address) == 10_000


def test_settle_boundary_matches_contract(
    chain: tuple[InMemoryEscrowBackend, Signer, Signer],
) -> None:
    lock_id, expiry = lock(chain, 5)
    chain[0].set_ledger(expiry)
    settle(chain, lock_id)
    lock_rec = chain[0].get_lock(lock_id)
    assert lock_rec is not None and lock_rec.status is LockStatus.SETTLED
    assert lock_rec.settled_ledger == expiry


def test_refund_boundary_matches_contract(
    chain: tuple[InMemoryEscrowBackend, Signer, Signer],
) -> None:
    backend, _, payee = chain
    lock_id, expiry = lock(chain, 6)
    backend.set_ledger(expiry + 1)
    backend.refund_expired(payee, lock_id)
    lock_rec = backend.get_lock(lock_id)
    assert lock_rec is not None and lock_rec.status is LockStatus.REFUNDED


def test_partial_capture_returns_remainder(
    chain: tuple[InMemoryEscrowBackend, Signer, Signer],
) -> None:
    backend, payer, payee = chain
    lock_id, _ = lock(chain, 7)
    settle(chain, lock_id, payout=70)
    assert backend.balance(TOKEN, payee.address) == 70
    assert backend.balance(TOKEN, payer.address) == 10_000 - 70
    assert backend.escrow_balance(TOKEN) == 0


@pytest.mark.parametrize(
    ("window", "ok"),
    [
        (MIN_TTL_LEDGERS - 1, False),
        (MIN_TTL_LEDGERS, True),
        (MAX_TTL_LEDGERS, True),
        (MAX_TTL_LEDGERS + 1, False),
    ],
)
def test_expiry_window_bounds(
    chain: tuple[InMemoryEscrowBackend, Signer, Signer], window: int, ok: bool
) -> None:
    if ok:
        lock(chain, 8, window)
    else:
        assert code_of(lambda: lock(chain, 8, window)) is EscrowErrorCode.BAD_EXPIRY


def test_settle_rejections(chain: tuple[InMemoryEscrowBackend, Signer, Signer]) -> None:
    backend, payer, payee = chain
    lock_id, _ = lock(chain, 9)
    good = protocol.receipt_hash(lock_id, REQ, RESP, SCHEMA)
    assert code_of(lambda: settle(chain, lock_id, payout=0)) is EscrowErrorCode.BAD_PAYOUT
    assert code_of(lambda: settle(chain, lock_id, payout=AMOUNT + 1)) is EscrowErrorCode.BAD_PAYOUT
    assert (
        code_of(lambda: backend.settle_with_receipt(payee, lock_id, AMOUNT, RESP, 500, good))
        is EscrowErrorCode.BAD_STATUS_CODE
    )
    assert (
        code_of(lambda: backend.settle_with_receipt(payee, lock_id, AMOUNT, RESP, 200, bytes(32)))
        is EscrowErrorCode.RECEIPT_MISMATCH
    )
    with pytest.raises(BackendError, match="payee"):
        backend.settle_with_receipt(payer, lock_id, AMOUNT, RESP, 200, good)
    assert code_of(lambda: settle(chain, b"\xff" * 32)) is EscrowErrorCode.NOT_FOUND


def test_non_positive_amount(chain: tuple[InMemoryEscrowBackend, Signer, Signer]) -> None:
    backend, payer, payee = chain
    expiry = backend.latest_ledger() + 8
    assert (
        code_of(
            lambda: backend.pay_and_lock(
                payer, bytes(32), payee.address, TOKEN, 0, REQ, SCHEMA, expiry
            )
        )
        is EscrowErrorCode.BAD_AMOUNT
    )
