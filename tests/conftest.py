from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import httpx
import pytest
from fastapi import FastAPI

from orbittoll import protocol
from orbittoll.app import create_app
from orbittoll.config import Settings, native_sac_id
from orbittoll.soroban import InMemoryEscrowBackend, Signer

TOKEN = native_sac_id()
PRICE = 1_000_000
FUNDS = 100 * PRICE


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class Harness:
    app: FastAPI
    backend: InMemoryEscrowBackend
    payer: Signer
    payee: Signer
    client: httpx.AsyncClient
    settings: Settings

    async def quote(self, path: str = "/v1/quote?pair=XLM-USDC") -> protocol.EscrowOffer:
        response = await self.client.get(path)
        assert response.status_code == 402
        return protocol.EscrowOffer.from_challenge(
            protocol.decode_header(response.headers[protocol.PAYMENT_REQUIRED])
        )

    def lock(
        self,
        offer: protocol.EscrowOffer,
        path: str = "/v1/quote?pair=XLM-USDC",
        *,
        token: str | None = None,
        amount: int | None = None,
        expiry_ledgers: int | None = None,
        on_chain_request_hash: bytes | None = None,
        payee: str | None = None,
    ) -> protocol.EscrowPayment:
        url = httpx.URL(path)
        req_hash = protocol.request_hash("GET", url.path, url.query.decode())
        lock_id = protocol.derive_lock_id(self.payer.address, offer.pay_to, req_hash, offer.nonce)
        expiry = self.backend.latest_ledger() + (expiry_ledgers or offer.expiry_ledgers)
        tx = self.backend.pay_and_lock(
            self.payer,
            lock_id,
            payee or offer.pay_to,
            token or offer.asset,
            amount or offer.amount,
            on_chain_request_hash or req_hash,
            offer.schema_hash,
            expiry,
        )
        return protocol.EscrowPayment(
            lock_id=lock_id,
            lock_tx=tx,
            payer=self.payer.address,
            request_hash=req_hash,
            nonce=offer.nonce,
        )


@pytest.fixture
def make_harness() -> Callable[..., Harness]:
    def factory(
        transport_wrapper: Callable[[httpx.AsyncBaseTransport], httpx.AsyncBaseTransport]
        | None = None,
        **overrides: object,
    ) -> Harness:
        settings = Settings(
            backend="memory",
            token_id=TOKEN,
            price_stroops=PRICE,
            timeout_s=0.05,
            **overrides,  # type: ignore[arg-type]
        )
        backend = InMemoryEscrowBackend()
        payer, payee = Signer.random(), Signer.random()
        backend.mint(TOKEN, payer.address, FUNDS)
        holder: dict[str, FastAPI] = {}

        class LateASGI(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                return await httpx.ASGITransport(app=holder["app"]).handle_async_request(request)

        agent_transport: httpx.AsyncBaseTransport = LateASGI()
        if transport_wrapper is not None:
            agent_transport = transport_wrapper(agent_transport)
        app = create_app(
            settings, backend=backend, payer=payer, payee=payee, agent_transport=agent_transport
        )
        holder["app"] = app
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://orbittoll.local"
        )
        return Harness(app, backend, payer, payee, client, settings)

    return factory
