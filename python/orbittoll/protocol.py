"""Canonical hashing and x402 v2 header codecs shared by server, agent and contract.

Every hash here is byte-exact with the Soroban contract (`receipt_preimage` in
`contracts/receipt_escrow/src/lib.rs`) and with the browser verifier in
`static/index.html`.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode

from pydantic import BaseModel

RECEIPT_DOMAIN = b"orbittoll-v1"
RECEIPT_PREIMAGE_LEN = 144
STATUS_OK = 200
X402_VERSION = 2
NETWORK = "stellar:testnet"

PAYMENT_REQUIRED = "PAYMENT-REQUIRED"
PAYMENT_SIGNATURE = "PAYMENT-SIGNATURE"
PAYMENT_RESPONSE = "PAYMENT-RESPONSE"
X_PAYMENT = "X-PAYMENT"


def sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def canonical_json(value: Any) -> bytes:
    """Sorted keys, no whitespace, UTF-8. The same bytes are hashed and served."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def canonical_query(query: str) -> str:
    pairs = sorted(parse_qsl(query, keep_blank_values=True))
    return urlencode(pairs, quote_via=quote, safe="-._~")


def canonical_body(body: bytes) -> bytes:
    if not body:
        return b""
    try:
        return canonical_json(json.loads(body))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return body


def request_hash(method: str, path: str, query: str = "", body: bytes = b"") -> bytes:
    """sha256(METHOD \\n path \\n sorted-query \\n || canonical body)."""
    head = f"{method.upper()}\n{path}\n{canonical_query(query)}\n".encode()
    return sha256(head + canonical_body(body))


def derive_lock_id(payer: str, payee: str, req_hash: bytes, nonce: bytes) -> bytes:
    """Binds a lock to both parties, the exact request and a server-issued nonce."""
    return sha256(f"{payer}|{payee}|".encode() + req_hash + nonce)


def schema_hash(model: type[BaseModel]) -> bytes:
    return sha256(canonical_json(model.model_json_schema()))


def receipt_preimage(
    lock_id: bytes,
    req_hash: bytes,
    response_hash: bytes,
    schema_digest: bytes,
    status_code: int,
) -> bytes:
    for name, part in (
        ("lock_id", lock_id),
        ("request_hash", req_hash),
        ("response_hash", response_hash),
        ("schema_hash", schema_digest),
    ):
        if len(part) != 32:
            raise ValueError(f"{name} must be 32 bytes, got {len(part)}")
    preimage = (
        RECEIPT_DOMAIN
        + lock_id
        + req_hash
        + response_hash
        + schema_digest
        + status_code.to_bytes(4, "big")
    )
    assert len(preimage) == RECEIPT_PREIMAGE_LEN
    return preimage


def receipt_hash(
    lock_id: bytes,
    req_hash: bytes,
    response_hash: bytes,
    schema_digest: bytes,
    status_code: int = STATUS_OK,
) -> bytes:
    return sha256(receipt_preimage(lock_id, req_hash, response_hash, schema_digest, status_code))


def encode_header(value: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(canonical_json(value)).rstrip(b"=").decode()


def decode_header(value: str) -> dict[str, Any]:
    padded = value + "=" * (-len(value) % 4)
    try:
        decoded = json.loads(base64.urlsafe_b64decode(padded))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("header is not base64url JSON") from exc
    if not isinstance(decoded, dict):
        raise ValueError("header must decode to a JSON object")
    return decoded


def _hex32(value: Any, field: str) -> bytes:
    try:
        raw = bytes.fromhex(str(value))
    except ValueError as exc:
        raise ValueError(f"{field} is not hex") from exc
    if len(raw) != 32:
        raise ValueError(f"{field} must be 32 bytes")
    return raw


@dataclass(frozen=True)
class EscrowOffer:
    """The `escrow` entry of a `PAYMENT-REQUIRED` challenge."""

    asset: str
    amount: int
    pay_to: str
    contract: str
    nonce: bytes
    expiry_ledgers: int
    schema_hash: bytes
    max_timeout_seconds: int = 60
    network: str = NETWORK

    def accept_entry(self) -> dict[str, Any]:
        return {
            "scheme": "escrow",
            "network": self.network,
            "asset": self.asset,
            "amount": str(self.amount),
            "payTo": self.pay_to,
            "maxTimeoutSeconds": self.max_timeout_seconds,
            "extra": {
                "contract": self.contract,
                "nonce": self.nonce.hex(),
                "expiryLedgers": self.expiry_ledgers,
                "schemaHash": self.schema_hash.hex(),
                "receiptAlg": RECEIPT_DOMAIN.decode(),
            },
        }

    def challenge(self, resource: str) -> dict[str, Any]:
        """Full x402 v2 body: `escrow` first, plain `exact` kept as a fallback."""
        exact = {
            "scheme": "exact",
            "network": self.network,
            "asset": self.asset,
            "amount": str(self.amount),
            "payTo": self.pay_to,
            "maxTimeoutSeconds": self.max_timeout_seconds,
        }
        return {
            "x402Version": X402_VERSION,
            "resource": resource,
            "accepts": [self.accept_entry(), exact],
        }

    @classmethod
    def from_challenge(cls, challenge: dict[str, Any]) -> EscrowOffer:
        for entry in challenge.get("accepts", []):
            if entry.get("scheme") != "escrow":
                continue
            extra = entry.get("extra", {})
            return cls(
                asset=str(entry["asset"]),
                amount=int(entry["amount"]),
                pay_to=str(entry["payTo"]),
                contract=str(extra["contract"]),
                nonce=_hex32(extra["nonce"], "nonce"),
                expiry_ledgers=int(extra["expiryLedgers"]),
                schema_hash=_hex32(extra["schemaHash"], "schemaHash"),
                max_timeout_seconds=int(entry.get("maxTimeoutSeconds", 60)),
                network=str(entry.get("network", NETWORK)),
            )
        raise ValueError("challenge has no escrow entry")


@dataclass(frozen=True)
class EscrowPayment:
    """The `PAYMENT-SIGNATURE` (or v1 `X-PAYMENT`) payload sent on retry."""

    lock_id: bytes
    lock_tx: str
    payer: str
    request_hash: bytes
    nonce: bytes
    network: str = NETWORK

    def to_header(self) -> str:
        return encode_header(
            {
                "x402Version": X402_VERSION,
                "scheme": "escrow",
                "network": self.network,
                "payload": {
                    "lockId": self.lock_id.hex(),
                    "lockTx": self.lock_tx,
                    "payer": self.payer,
                    "requestHash": self.request_hash.hex(),
                    "nonce": self.nonce.hex(),
                },
            }
        )

    @classmethod
    def from_header(cls, value: str) -> EscrowPayment:
        data = decode_header(value)
        if data.get("scheme") != "escrow":
            raise ValueError(f"unsupported scheme: {data.get('scheme')!r}")
        payload = data.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("payload missing")
        try:
            return cls(
                lock_id=_hex32(payload["lockId"], "lockId"),
                lock_tx=str(payload.get("lockTx", "")),
                payer=str(payload["payer"]),
                request_hash=_hex32(payload["requestHash"], "requestHash"),
                nonce=_hex32(payload["nonce"], "nonce"),
                network=str(data.get("network", NETWORK)),
            )
        except KeyError as exc:
            raise ValueError(f"payload field missing: {exc.args[0]}") from exc
