"""FastAPI paywall that serves x402 `escrow` payments and settles only on a valid result.

app.state.orbittoll = PaywallContext(backend=..., payee=..., token=...)

@app.get("/v1/quote")
@orbittoll_paywall(1_000_000, response_schema=Quote)
async def quote(request: Request) -> dict: ...
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, ParamSpec

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from orbittoll import protocol
from orbittoll.soroban import (
    BackendError,
    EscrowBackend,
    EscrowError,
    LockRecord,
    LockStatus,
    Signer,
)

P = ParamSpec("P")
Handler = Callable[P, Awaitable[Any]]


class ReplayGuard:
    """SQLite-backed single-use claims for server nonces and lock ids.

    `claim` relies on the PRIMARY KEY constraint, so two concurrent retries that
    carry the same lock id cannot both pass: the second INSERT fails atomically.
    """

    def __init__(self, path: str = ":memory:") -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._mutex = threading.Lock()
        with self._mutex:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS nonces ("
                "nonce TEXT PRIMARY KEY, issued_at REAL NOT NULL)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS locks ("
                "lock_id TEXT PRIMARY KEY, state TEXT NOT NULL, created_at REAL NOT NULL)"
            )

    def issue_nonce(self) -> bytes:
        nonce = os.urandom(32)
        with self._mutex:
            self._conn.execute(
                "INSERT INTO nonces (nonce, issued_at) VALUES (?, ?)", (nonce.hex(), time.time())
            )
        return nonce

    def nonce_issued(self, nonce: bytes) -> bool:
        with self._mutex:
            row = self._conn.execute(
                "SELECT 1 FROM nonces WHERE nonce = ?", (nonce.hex(),)
            ).fetchone()
        return row is not None

    def claim(self, lock_id: bytes) -> bool:
        try:
            with self._mutex:
                self._conn.execute(
                    "INSERT INTO locks (lock_id, state, created_at) VALUES (?, 'claimed', ?)",
                    (lock_id.hex(), time.time()),
                )
        except sqlite3.IntegrityError:
            return False
        return True

    def mark(self, lock_id: bytes, state: str) -> None:
        with self._mutex:
            self._conn.execute(
                "UPDATE locks SET state = ? WHERE lock_id = ?", (state, lock_id.hex())
            )

    def state(self, lock_id: bytes) -> str | None:
        with self._mutex:
            row = self._conn.execute(
                "SELECT state FROM locks WHERE lock_id = ?", (lock_id.hex(),)
            ).fetchone()
        return str(row[0]) if row else None


@dataclass
class PaywallContext:
    backend: EscrowBackend
    payee: Signer
    token: str
    replay_guard: ReplayGuard = field(default_factory=ReplayGuard)
    network: str = protocol.NETWORK


@dataclass(frozen=True)
class PaywallTerms:
    """What one paid route charges and promises."""

    price: int
    response_schema: type[BaseModel]
    expiry_ledgers: int
    safety_margin_ledgers: int
    timeout_s: float

    @functools.cached_property
    def schema_digest(self) -> bytes:
        return protocol.schema_hash(self.response_schema)


class Fault(Exception):
    def __init__(self, reason: str, status: int) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


def verify_lock(
    lock: LockRecord | None,
    *,
    payee: str,
    token: str,
    price: int,
    req_hash: bytes,
    schema_digest: bytes,
    current_ledger: int,
    safety_margin_ledgers: int,
) -> str | None:
    """Returns why an on-chain lock cannot pay for this call, or None if it can."""
    if lock is None:
        return "lock_not_found"
    checks = (
        (lock.status is LockStatus.LOCKED, "lock_not_open"),
        (lock.payee == payee, "wrong_payee"),
        (lock.token == token, "wrong_token"),
        (lock.amount >= price, "insufficient_amount"),
        (lock.request_hash == req_hash, "request_hash_mismatch"),
        (lock.schema_hash == schema_digest, "schema_hash_mismatch"),
        (lock.expiry_ledger >= current_ledger + safety_margin_ledgers, "expiry_too_close"),
    )
    for ok, reason in checks:
        if not ok:
            return reason
    return None


def _reject(status: int, error: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": error, **extra}, status_code=status)


def orbittoll_paywall(
    amount_stroops: int,
    *,
    response_schema: type[BaseModel],
    expiry_ledgers: int = 8,
    safety_margin_ledgers: int = 2,
    timeout_s: float = 5.0,
) -> Callable[[Handler[P]], Handler[P]]:
    """Charge `amount_stroops` per call through `ReceiptEscrow`.

    The wrapped route must take `request: Request`. It may return a dict, a
    Pydantic model, or a `Response` such as `JSONResponse` whose status is 200,
    whose media type is JSON and whose body is already rendered. Whatever form
    it takes, the payload is checked against `response_schema`, served as
    canonical JSON, and that exact body is hashed into the receipt.

    Anything else is withheld and never settled, so the payer can reclaim the
    lock after expiry: a handler error (`upstream_5xx`), a timeout (`timeout`),
    a `Response` with status 5xx (`upstream_5xx`) or any other non-200 status
    (`upstream_status`), a streaming, file or non-JSON `Response`
    (`unhashable_response`), or a payload that fails the schema (`schema_invalid`).
    """
    terms = PaywallTerms(
        amount_stroops, response_schema, expiry_ledgers, safety_margin_ledgers, timeout_s
    )

    def decorator(handler: Handler[P]) -> Handler[P]:
        @functools.wraps(handler)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> Any:
            request = kwargs.get("request")
            if not isinstance(request, Request):
                raise TypeError("@orbittoll_paywall routes must accept `request: Request`")
            ctx: PaywallContext = request.app.state.orbittoll
            body = await request.body()
            req_hash = protocol.request_hash(
                request.method, request.url.path, request.url.query, body
            )
            header = request.headers.get(protocol.PAYMENT_SIGNATURE) or request.headers.get(
                protocol.X_PAYMENT
            )
            if header is None:
                return _challenge(ctx, request, terms)
            try:
                payment = protocol.EscrowPayment.from_header(header)
            except ValueError as exc:
                return _reject(402, "invalid_payment_header", detail=str(exc))
            return await _serve_paid(
                ctx, terms, payment, req_hash, lambda: handler(*args, **kwargs)
            )

        return wrapper

    return decorator


def _challenge(ctx: PaywallContext, request: Request, terms: PaywallTerms) -> JSONResponse:
    offer = protocol.EscrowOffer(
        asset=ctx.token,
        amount=terms.price,
        pay_to=ctx.payee.address,
        contract=ctx.backend.contract_id,
        nonce=ctx.replay_guard.issue_nonce(),
        expiry_ledgers=terms.expiry_ledgers,
        schema_hash=terms.schema_digest,
        network=ctx.network,
    )
    challenge = offer.challenge(str(request.url))
    return JSONResponse(
        challenge,
        status_code=402,
        headers={protocol.PAYMENT_REQUIRED: protocol.encode_header(challenge)},
    )


async def _serve_paid(
    ctx: PaywallContext,
    terms: PaywallTerms,
    payment: protocol.EscrowPayment,
    req_hash: bytes,
    run_handler: Callable[[], Awaitable[Any]],
) -> Response:
    lock_id = payment.lock_id
    if not ctx.replay_guard.nonce_issued(payment.nonce):
        return _reject(402, "unknown_nonce")
    expected_id = protocol.derive_lock_id(payment.payer, ctx.payee.address, req_hash, payment.nonce)
    if expected_id != lock_id:
        return _reject(402, "lock_binding_mismatch")
    if not ctx.replay_guard.claim(lock_id):
        return _reject(409, "lock_already_used", lockId=lock_id.hex())

    lock, current = await asyncio.gather(
        asyncio.to_thread(ctx.backend.get_lock, lock_id),
        asyncio.to_thread(ctx.backend.latest_ledger),
    )
    problem = verify_lock(
        lock,
        payee=ctx.payee.address,
        token=ctx.token,
        price=terms.price,
        req_hash=req_hash,
        schema_digest=terms.schema_digest,
        current_ledger=current,
        safety_margin_ledgers=terms.safety_margin_ledgers,
    )
    if problem is not None or lock is None:
        ctx.replay_guard.mark(lock_id, "rejected")
        return _reject(402, problem or "lock_not_found", lockId=lock_id.hex())

    try:
        payload = await _run_checked(run_handler, terms)
    except Fault as fault:
        return _withhold(ctx, lock_id, lock, fault)

    body = protocol.canonical_json(payload)
    response_hash = protocol.sha256(body)
    receipt = protocol.receipt_hash(lock_id, req_hash, response_hash, terms.schema_digest)
    try:
        settle_tx = await asyncio.to_thread(
            ctx.backend.settle_with_receipt,
            ctx.payee,
            lock_id,
            terms.price,
            response_hash,
            protocol.STATUS_OK,
            receipt,
        )
    except (EscrowError, BackendError) as exc:
        return _withhold(ctx, lock_id, lock, Fault(f"settle_failed:{exc}", 502))

    ctx.replay_guard.mark(lock_id, "settled")
    receipt_info = {
        "settled": True,
        "scheme": "escrow",
        "network": ctx.network,
        "lockId": lock_id.hex(),
        "settleTx": settle_tx,
        "receiptHash": receipt.hex(),
        "requestHash": req_hash.hex(),
        "responseHash": response_hash.hex(),
        "schemaHash": terms.schema_digest.hex(),
        "statusCode": protocol.STATUS_OK,
        "payout": str(terms.price),
        "remainder": str(lock.amount - terms.price),
    }
    return Response(
        content=body,
        status_code=200,
        media_type="application/json",
        headers={protocol.PAYMENT_RESPONSE: protocol.encode_header(receipt_info)},
    )


async def _run_checked(run_handler: Callable[[], Awaitable[Any]], terms: PaywallTerms) -> Any:
    try:
        result = await asyncio.wait_for(run_handler(), timeout=terms.timeout_s)
    except TimeoutError as exc:
        raise Fault("timeout", 504) from exc
    except Exception as exc:
        raise Fault("upstream_5xx", 502) from exc
    if isinstance(result, Response):
        payload = _json_payload(result)
    elif isinstance(result, BaseModel):
        payload = result.model_dump(mode="json")
    else:
        payload = result
    try:
        terms.response_schema.model_validate(payload)
    except ValidationError as exc:
        raise Fault("schema_invalid", 422) from exc
    return payload


def _json_payload(response: Response) -> Any:
    """Reads the JSON payload of a rendered 200 response, or raises a Fault."""
    if response.status_code >= 500:
        raise Fault("upstream_5xx", 502)
    if response.status_code != 200:
        raise Fault("upstream_status", 502)
    media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    is_json = media_type == "application/json" or media_type.endswith("+json")
    # Streaming and file responses have no rendered `body` to hash.
    body = getattr(response, "body", None)
    if not is_json or not isinstance(body, bytes | memoryview):
        raise Fault("unhashable_response", 502)
    try:
        return json.loads(bytes(body))
    except ValueError as exc:
        raise Fault("unhashable_response", 502) from exc


def _withhold(ctx: PaywallContext, lock_id: bytes, lock: LockRecord, fault: Fault) -> JSONResponse:
    ctx.replay_guard.mark(lock_id, "withheld")
    info = {
        "settled": False,
        "scheme": "escrow",
        "network": ctx.network,
        "lockId": lock_id.hex(),
        "reason": fault.reason,
        "refundAfterLedger": lock.expiry_ledger + 1,
    }
    return JSONResponse(
        {
            "error": fault.reason,
            "lockId": lock_id.hex(),
            "refundAfterLedger": info["refundAfterLedger"],
        },
        status_code=fault.status,
        headers={protocol.PAYMENT_RESPONSE: protocol.encode_header(info)},
    )
