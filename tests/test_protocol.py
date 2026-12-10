from __future__ import annotations

import pytest
from pydantic import BaseModel

from orbittoll import protocol

# Same vector as VECTOR_RECEIPT_HEX in contracts/receipt_escrow/src/test.rs.
VECTOR = {
    "lock_id": bytes([0x11]) * 32,
    "req_hash": bytes([0x22]) * 32,
    "response_hash": bytes([0x33]) * 32,
    "schema_digest": bytes([0x44]) * 32,
}
VECTOR_RECEIPT_HEX = "35d62e0a111c5de8e2e91b276e0abd4bcf492c9067b340492fd796e95295a583"


def test_receipt_matches_rust_contract_vector() -> None:
    preimage = protocol.receipt_preimage(**VECTOR, status_code=200)
    assert len(preimage) == protocol.RECEIPT_PREIMAGE_LEN == 144
    assert preimage[:12] == b"orbittoll-v1"
    assert preimage[12:44] == VECTOR["lock_id"]
    assert preimage[140:] == b"\x00\x00\x00\xc8"
    assert protocol.receipt_hash(**VECTOR).hex() == VECTOR_RECEIPT_HEX


def test_receipt_rejects_wrong_lengths() -> None:
    with pytest.raises(ValueError, match="lock_id"):
        protocol.receipt_preimage(b"short", *list(VECTOR.values())[1:], status_code=200)


def test_status_code_changes_receipt() -> None:
    assert protocol.receipt_hash(**VECTOR, status_code=500).hex() != VECTOR_RECEIPT_HEX


def test_request_hash_ignores_query_order_but_binds_values() -> None:
    a = protocol.request_hash("get", "/v1/quote", "pair=XLM-USDC&fault=none")
    b = protocol.request_hash("GET", "/v1/quote", "fault=none&pair=XLM-USDC")
    c = protocol.request_hash("GET", "/v1/quote", "fault=none&pair=BTC-USDC")
    d = protocol.request_hash("GET", "/v1/quote2", "fault=none&pair=XLM-USDC")
    assert a == b
    assert len({a, c, d}) == 3


def test_request_hash_canonicalizes_json_bodies() -> None:
    a = protocol.request_hash("POST", "/x", "", b'{"b": 1, "a": [1, 2]}')
    b = protocol.request_hash("POST", "/x", "", b'{"a":[1,2],"b":1}')
    c = protocol.request_hash("POST", "/x", "", b'{"a":[2,1],"b":1}')
    assert a == b != c


def test_lock_id_binds_both_parties_and_nonce() -> None:
    req = bytes(32)
    base = protocol.derive_lock_id("GPAYER", "GPAYEE", req, b"\x01" * 32)
    assert base != protocol.derive_lock_id("GOTHER", "GPAYEE", req, b"\x01" * 32)
    assert base != protocol.derive_lock_id("GPAYER", "GOTHER", req, b"\x01" * 32)
    assert base != protocol.derive_lock_id("GPAYER", "GPAYEE", req, b"\x02" * 32)


def test_schema_hash_tracks_schema_changes() -> None:
    class A(BaseModel):
        x: int

    class B(BaseModel):
        x: str

    assert protocol.schema_hash(A) != protocol.schema_hash(B)
    assert protocol.schema_hash(A) == protocol.schema_hash(A)


def test_headers_round_trip_as_unpadded_base64url() -> None:
    offer = protocol.EscrowOffer(
        asset="CASSET",
        amount=42,
        pay_to="GPAYEE",
        contract="CCONTRACT",
        nonce=b"\x07" * 32,
        expiry_ledgers=8,
        schema_hash=b"\x09" * 32,
    )
    encoded = protocol.encode_header(offer.challenge("http://x/v1/quote"))
    assert "=" not in encoded and "+" not in encoded and "/" not in encoded
    decoded = protocol.decode_header(encoded)
    assert [a["scheme"] for a in decoded["accepts"]] == ["escrow", "exact"]
    assert protocol.EscrowOffer.from_challenge(decoded) == offer

    payment = protocol.EscrowPayment(
        lock_id=b"\x01" * 32,
        lock_tx="ab",
        payer="GPAYER",
        request_hash=b"\x02" * 32,
        nonce=b"\x03" * 32,
    )
    assert protocol.EscrowPayment.from_header(payment.to_header()) == payment


@pytest.mark.parametrize(
    "header",
    ["not base64!", protocol.encode_header({"scheme": "exact"}), protocol.encode_header([])],  # type: ignore[arg-type]
)
def test_malformed_payment_headers_raise(header: str) -> None:
    with pytest.raises(ValueError):
        protocol.EscrowPayment.from_header(header)
