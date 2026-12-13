from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from fastapi import Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from orbittoll import protocol
from orbittoll.app import Quote
from orbittoll.middleware import ReplayGuard, orbittoll_paywall, verify_lock
from orbittoll.soroban import LockRecord, LockStatus, Signer

from .conftest import FUNDS, PRICE, TOKEN, Harness

pytestmark = pytest.mark.anyio
PATH = "/v1/quote?pair=XLM-USDC"


async def paid_get(
    h: Harness, payment: protocol.EscrowPayment, path: str = PATH, alias: bool = False
):  # type: ignore[no-untyped-def]
    name = protocol.X_PAYMENT if alias else protocol.PAYMENT_SIGNATURE
    return await h.client.get(path, headers={name: payment.to_header()})


async def test_challenge_offers_escrow_with_exact_fallback(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness()
    response = await h.client.get(PATH)
    assert response.status_code == 402
    challenge = protocol.decode_header(response.headers[protocol.PAYMENT_REQUIRED])
    assert challenge == response.json()
    assert challenge["x402Version"] == 2
    escrow, exact = challenge["accepts"]
    assert escrow["scheme"] == "escrow" and exact["scheme"] == "exact"
    assert escrow["payTo"] == exact["payTo"] == h.payee.address
    assert escrow["asset"] == TOKEN and escrow["amount"] == str(PRICE)
    assert escrow["extra"]["contract"] == h.backend.contract_id
    assert escrow["extra"]["expiryLedgers"] == 8
    assert escrow["extra"]["receiptAlg"] == "orbittoll-v1"


async def test_happy_path_settles_and_returns_verifiable_receipt(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness()
    offer = await h.quote()
    payment = h.lock(offer)
    response = await paid_get(h, payment)
    assert response.status_code == 200
    info = protocol.decode_header(response.headers[protocol.PAYMENT_RESPONSE])
    assert info["settled"] is True and info["statusCode"] == 200
    response_hash = protocol.sha256(response.content)
    expected = protocol.receipt_hash(
        payment.lock_id, payment.request_hash, response_hash, offer.schema_hash
    )
    assert info["receiptHash"] == expected.hex()
    assert info["responseHash"] == response_hash.hex()
    lock = h.backend.get_lock(payment.lock_id)
    assert lock is not None and lock.status is LockStatus.SETTLED
    assert lock.receipt_hash == expected
    assert h.backend.balance(TOKEN, h.payee.address) == PRICE
    assert h.backend.escrow_balance(TOKEN) == 0


async def test_v1_x_payment_alias_is_accepted(make_harness: Callable[..., Harness]) -> None:
    h = make_harness()
    payment = h.lock(await h.quote())
    assert (await paid_get(h, payment, alias=True)).status_code == 200


async def test_overpaid_lock_settles_price_and_refunds_remainder(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness()
    payment = h.lock(await h.quote(), amount=PRICE + 300)
    response = await paid_get(h, payment)
    info = protocol.decode_header(response.headers[protocol.PAYMENT_RESPONSE])
    assert (info["payout"], info["remainder"]) == (str(PRICE), "300")
    assert h.backend.balance(TOKEN, h.payer.address) == FUNDS - PRICE


async def test_replayed_payment_is_rejected_with_409(make_harness: Callable[..., Harness]) -> None:
    h = make_harness()
    payment = h.lock(await h.quote())
    assert (await paid_get(h, payment)).status_code == 200
    replay = await paid_get(h, payment)
    assert replay.status_code == 409
    assert replay.json()["error"] == "lock_already_used"


async def test_concurrent_retries_settle_exactly_once(make_harness: Callable[..., Harness]) -> None:
    h = make_harness()
    payment = h.lock(await h.quote())
    responses = await asyncio.gather(*(paid_get(h, payment) for _ in range(6)))
    codes = sorted(r.status_code for r in responses)
    assert codes == [200, 409, 409, 409, 409, 409]
    assert h.backend.balance(TOKEN, h.payee.address) == PRICE


async def test_wrong_token_is_rejected(make_harness: Callable[..., Harness]) -> None:
    h = make_harness()
    h.backend.mint("CFAKETOKEN", h.payer.address, FUNDS)
    payment = h.lock(await h.quote(), token="CFAKETOKEN")
    response = await paid_get(h, payment)
    assert (response.status_code, response.json()["error"]) == (402, "wrong_token")


async def test_query_change_breaks_the_lock_binding(make_harness: Callable[..., Harness]) -> None:
    h = make_harness()
    payment = h.lock(await h.quote())
    response = await paid_get(h, payment, path="/v1/quote?pair=BTC-USDC")
    assert (response.status_code, response.json()["error"]) == (402, "lock_binding_mismatch")
    lock = h.backend.get_lock(payment.lock_id)
    assert lock is not None and lock.status is LockStatus.LOCKED


async def test_on_chain_request_hash_must_match(make_harness: Callable[..., Harness]) -> None:
    h = make_harness()
    payment = h.lock(await h.quote(), on_chain_request_hash=bytes(32))
    response = await paid_get(h, payment)
    assert (response.status_code, response.json()["error"]) == (402, "request_hash_mismatch")


async def test_lock_too_close_to_expiry_is_rejected(make_harness: Callable[..., Harness]) -> None:
    h = make_harness()
    payment = h.lock(await h.quote(), expiry_ledgers=4)
    h.backend.advance(3)  # expiry is now current + 1, below the 2-ledger safety margin
    response = await paid_get(h, payment)
    assert (response.status_code, response.json()["error"]) == (402, "expiry_too_close")


async def test_underpaid_lock_is_rejected(make_harness: Callable[..., Harness]) -> None:
    h = make_harness()
    payment = h.lock(await h.quote(), amount=PRICE - 1)
    response = await paid_get(h, payment)
    assert (response.status_code, response.json()["error"]) == (402, "insufficient_amount")


async def test_unissued_nonce_is_rejected(make_harness: Callable[..., Harness]) -> None:
    h = make_harness()
    offer = await h.quote()
    payment = h.lock(offer)
    forged = protocol.EscrowPayment(
        lock_id=payment.lock_id,
        lock_tx=payment.lock_tx,
        payer=payment.payer,
        request_hash=payment.request_hash,
        nonce=bytes(32),
    )
    response = await paid_get(h, forged)
    assert (response.status_code, response.json()["error"]) == (402, "unknown_nonce")


@pytest.mark.parametrize(
    ("fault", "status", "reason"),
    [
        ("500", 502, "upstream_5xx"),
        ("corrupt_schema", 422, "schema_invalid"),
        ("timeout", 504, "timeout"),
    ],
)
async def test_faults_are_withheld_then_fully_refunded(
    make_harness: Callable[..., Harness], fault: str, status: int, reason: str
) -> None:
    h = make_harness()
    path = f"/v1/quote?pair=XLM-USDC&fault={fault}"
    payment = h.lock(await h.quote(path), path)
    response = await paid_get(h, payment, path=path)
    assert response.status_code == status
    info = protocol.decode_header(response.headers[protocol.PAYMENT_RESPONSE])
    lock = h.backend.get_lock(payment.lock_id)
    assert lock is not None and lock.status is LockStatus.LOCKED
    assert info == {
        "settled": False,
        "scheme": "escrow",
        "network": "stellar:testnet",
        "lockId": payment.lock_id.hex(),
        "reason": reason,
        "refundAfterLedger": lock.expiry_ledger + 1,
    }
    assert h.backend.balance(TOKEN, h.payee.address) == 0

    h.backend.set_ledger(info["refundAfterLedger"])
    h.backend.refund_expired(h.payee, payment.lock_id)
    assert h.backend.balance(TOKEN, h.payer.address) == FUNDS


def test_replay_guard_claims_are_single_use() -> None:
    guard = ReplayGuard()
    lock_id = b"\x05" * 32
    assert guard.claim(lock_id) is True
    assert guard.claim(lock_id) is False
    guard.mark(lock_id, "settled")
    assert guard.state(lock_id) == "settled"
    nonce = guard.issue_nonce()
    assert guard.nonce_issued(nonce) and not guard.nonce_issued(bytes(32))


def _lock(**changes: object) -> LockRecord:
    fields: dict[str, object] = {
        "payer": "GPAYER",
        "payee": "GPAYEE",
        "token": TOKEN,
        "amount": PRICE,
        "payout": 0,
        "request_hash": b"\x01" * 32,
        "schema_hash": b"\x02" * 32,
        "expiry_ledger": 110,
        "status": LockStatus.LOCKED,
    }
    fields.update(changes)
    return LockRecord(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({}, None),
        ({"status": LockStatus.SETTLED}, "lock_not_open"),
        ({"payee": "GOTHER"}, "wrong_payee"),
        ({"token": "COTHER"}, "wrong_token"),
        ({"amount": PRICE - 1}, "insufficient_amount"),
        ({"request_hash": b"\x09" * 32}, "request_hash_mismatch"),
        ({"schema_hash": b"\x09" * 32}, "schema_hash_mismatch"),
        ({"expiry_ledger": 101}, "expiry_too_close"),
    ],
)
def test_verify_lock_checks_every_field(changes: dict[str, object], reason: str | None) -> None:
    assert (
        verify_lock(
            _lock(**changes),
            payee="GPAYEE",
            token=TOKEN,
            price=PRICE,
            req_hash=b"\x01" * 32,
            schema_digest=b"\x02" * 32,
            current_ledger=100,
            safety_margin_ledgers=2,
        )
        == reason
    )


def test_signer_never_reveals_its_secret() -> None:
    signer = Signer.random()
    assert signer.address in repr(signer)
    assert "S" + signer.address[1:] not in repr(signer)
    assert not hasattr(signer, "secret")


GOOD_QUOTE = {
    "pair": "XLM-USDC",
    "bid": "0.41200",
    "ask": "0.41260",
    "venue": "orbittoll-demo-feed",
    "sequence": 7,
}


def add_response_route(h: Harness, path: str, response: Response) -> None:
    """Mounts a paid route whose handler returns a prebuilt `Response`."""

    async def handler(request: Request) -> Response:
        return response

    h.app.get(path)(orbittoll_paywall(PRICE, response_schema=Quote)(handler))


async def test_json_response_handler_settles_with_valid_receipt(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness()
    path = "/v1/json-quote"
    add_response_route(h, path, JSONResponse(GOOD_QUOTE, status_code=200))
    offer = await h.quote(path)
    payment = h.lock(offer, path)
    response = await paid_get(h, payment, path=path)
    assert response.status_code == 200
    assert response.json() == GOOD_QUOTE
    info = protocol.decode_header(response.headers[protocol.PAYMENT_RESPONSE])
    response_hash = protocol.sha256(response.content)
    assert info["settled"] is True and info["responseHash"] == response_hash.hex()
    expected = protocol.receipt_hash(
        payment.lock_id, payment.request_hash, response_hash, offer.schema_hash
    )
    assert info["receiptHash"] == expected.hex()
    lock = h.backend.get_lock(payment.lock_id)
    assert lock is not None and lock.status is LockStatus.SETTLED
    assert lock.receipt_hash == expected
    assert h.backend.balance(TOKEN, h.payee.address) == PRICE


@pytest.mark.parametrize(
    ("response", "status", "reason"),
    [
        (JSONResponse({**GOOD_QUOTE, "ask": None}), 422, "schema_invalid"),
        (Response(b'{"pair":', media_type="application/json"), 502, "unhashable_response"),
        (PlainTextResponse("0.41260"), 502, "unhashable_response"),
        (
            StreamingResponse(iter([b"{}"]), media_type="application/json"),
            502,
            "unhashable_response",
        ),
        (JSONResponse(GOOD_QUOTE, status_code=201), 502, "upstream_status"),
        (JSONResponse({"error": "boom"}, status_code=503), 502, "upstream_5xx"),
    ],
)
async def test_unsettleable_responses_are_withheld(
    make_harness: Callable[..., Harness], response: Response, status: int, reason: str
) -> None:
    h = make_harness()
    path = "/v1/raw"
    add_response_route(h, path, response)
    payment = h.lock(await h.quote(path), path)
    result = await paid_get(h, payment, path=path)
    assert (result.status_code, result.json()["error"]) == (status, reason)
    lock = h.backend.get_lock(payment.lock_id)
    assert lock is not None and lock.status is LockStatus.LOCKED
    assert h.backend.balance(TOKEN, h.payee.address) == 0
