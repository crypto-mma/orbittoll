"""Demo FastAPI app: a paid quote API, an in-process buyer agent and a verification UI.

uv run uvicorn orbittoll.app:create_app --factory --app-dir python --port 8402
"""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict

from orbittoll.agent import GuardPolicy, OrbitTollAgent
from orbittoll.config import REPO_ROOT, Settings
from orbittoll.middleware import PaywallContext, ReplayGuard, orbittoll_paywall
from orbittoll.soroban import (
    EscrowBackend,
    InMemoryEscrowBackend,
    Signer,
    StellarTestnetBackend,
    explorer_contract_url,
    explorer_tx_url,
)

STATIC = Path(__file__).parent / "static"
MANIFEST = REPO_ROOT / "bench" / "tx_manifest.json"
SCENARIOS = {
    "happy": "none",
    "500": "500",
    "corrupt_schema": "corrupt_schema",
    "timeout": "timeout",
}
DEMO_FUNDS = 1_000 * 10_000_000
# Why the paywall withheld payment, in words a viewer can match to the button
# they pressed. The status the agent saw is appended from the event itself.
WITHHELD_CAUSE = {
    "upstream_5xx": "upstream returned 500",
    "schema_invalid": "response failed the Quote schema",
    "timeout": "upstream missed the SLA timeout",
}


class Quote(BaseModel):
    """Response contract for `/v1/quote`; its JSON schema hash is bound on-chain."""

    model_config = ConfigDict(extra="forbid")

    pair: str
    bid: str
    ask: str
    venue: str
    sequence: int


async def quote_payload(pair: str, fault: str, stall_s: float, sequence: int) -> Any:
    """The upstream behind `/v1/quote`: a quote, or one of three injected faults."""
    if fault == "500":
        return JSONResponse({"error": "upstream exploded"}, status_code=500)
    if fault == "timeout":
        await asyncio.sleep(stall_s)
    payload: dict[str, Any] = {
        "pair": pair,
        "bid": "0.41200",
        "ask": "0.41260",
        "venue": "orbittoll-demo-feed",
        "sequence": sequence,
    }
    if fault == "corrupt_schema":
        payload.pop("ask")
        payload["bid"] = None
    return payload


@dataclass
class EscrowBook:
    """Rows for the UI escrow table, fed by agent events."""

    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    current: str = ""

    def record(self, scenario: str, event: dict[str, Any], simulated: bool) -> None:
        step = event["step"]
        lock_id = event.get("lockId")
        if step == "lock_escrow" and lock_id:
            self.rows[lock_id] = {
                "lockId": lock_id,
                "scenario": scenario,
                "status": "Locked",
                "amount": event.get("amount"),
                "expiryLedger": event.get("expiryLedger"),
                "lockTx": event.get("tx"),
                "settleTx": None,
                "refundTx": None,
                "reason": None,
                "simulated": simulated,
            }
            self.current = lock_id
            return
        row = self.rows.get(self.current)
        if row is None:
            return
        if step == "retry_paid_call":
            info = event.get("paymentResponse") or {}
            if not info.get("settled"):
                row["status"] = "Withheld"
                row["reason"] = info.get("reason")
        elif step == "verify_receipt":
            row["status"] = "Settled" if event.get("receiptHash") else "Quarantined"
            row["settleTx"] = event.get("settleTx")
            row["receiptHash"] = event.get("receiptHash")
        elif step == "reclaim_expired" and event.get("tx"):
            row["status"] = "Refunded"
            row["refundTx"] = event.get("tx")

    def list(self) -> list[dict[str, Any]]:
        return list(reversed(self.rows.values()))

    def clear(self) -> None:
        self.rows.clear()
        self.current = ""


def build_backend(settings: Settings) -> tuple[EscrowBackend, Signer, Signer]:
    if settings.backend == "testnet":
        if not (settings.contract_id and settings.payer_secret and settings.payee_secret):
            raise RuntimeError("testnet backend needs ORBITTOLL_CONTRACT_ID and both secrets")
        payer, payee = Signer(settings.payer_secret), Signer(settings.payee_secret)
        backend = StellarTestnetBackend(
            settings.contract_id,
            reader_address=payee.address,
            rpc_url=settings.rpc_url,
            network_passphrase=settings.network_passphrase,
        )
        return backend, payer, payee
    memory = InMemoryEscrowBackend()
    payer, payee = Signer.random(), Signer.random()
    memory.mint(settings.token_id, payer.address, DEMO_FUNDS)
    return memory, payer, payee


def create_app(
    settings: Settings | None = None,
    *,
    backend: EscrowBackend | None = None,
    payer: Signer | None = None,
    payee: Signer | None = None,
    agent_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    if backend is None or payer is None or payee is None:
        backend, payer, payee = build_backend(settings)

    app = FastAPI(title="OrbitToll", version="0.1.0")
    app.state.orbittoll = PaywallContext(
        backend=backend,
        payee=payee,
        token=settings.token_id,
        replay_guard=ReplayGuard(settings.db_path),
    )
    sequence = itertools.count(1)

    @app.get("/v1/quote")
    @orbittoll_paywall(
        settings.price_stroops,
        response_schema=Quote,
        expiry_ledgers=settings.expiry_ledgers,
        safety_margin_ledgers=settings.safety_margin_ledgers,
        timeout_s=settings.timeout_s,
    )
    async def quote(request: Request, pair: str = "XLM-USDC", fault: str = "none") -> Any:
        """A paid market quote with injectable upstream faults."""
        return await quote_payload(pair, fault, settings.timeout_s + 1.0, next(sequence))

    transport = agent_transport or httpx.ASGITransport(app=app)
    http = httpx.AsyncClient(transport=transport, base_url="http://orbittoll.local")
    agent = OrbitTollAgent(
        backend=backend,
        signer=payer,
        http=http,
        policy=GuardPolicy(
            allowed_payees=frozenset({payee.address}),
            allowed_contracts=frozenset({backend.contract_id}),
            max_per_call=settings.price_stroops * 2,
            session_budget=settings.price_stroops * 50,
        ),
    )
    book = EscrowBook()
    app.state.agent = agent
    app.state.book = book

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        ledger = await asyncio.to_thread(backend.latest_ledger)
        return {
            "status": "ok",
            "backend": "memory" if backend.simulated else "testnet",
            "simulated": backend.simulated,
            "network": "stellar:testnet",
            "contractId": backend.contract_id,
            "contractUrl": None
            if backend.simulated
            else explorer_contract_url(backend.contract_id),
            "token": settings.token_id,
            "payer": payer.address,
            "payee": payee.address,
            "priceStroops": settings.price_stroops,
            "expiryLedgers": settings.expiry_ledgers,
            "latestLedger": ledger,
            "budget": agent.guard.snapshot(),
        }

    @app.get("/api/proof")
    async def proof() -> Any:
        if not MANIFEST.exists():
            return {"contractId": None, "transactions": []}
        return json.loads(MANIFEST.read_text())

    @app.get("/api/escrows")
    async def escrows() -> dict[str, Any]:
        ledger = await asyncio.to_thread(backend.latest_ledger)
        return {"currentLedger": ledger, "rows": book.list()}

    @app.post("/api/reset")
    async def reset() -> dict[str, Any]:
        """Clears the demo's escrow table, budget, strikes and denylist.

        Waits for any run in flight. On-chain state and `/api/proof` are untouched.
        """
        await agent.reset()
        book.clear()
        ledger = await asyncio.to_thread(backend.latest_ledger)
        return {"status": "reset", "currentLedger": ledger, "budget": agent.guard.snapshot()}

    @app.get("/api/demo/run")
    async def demo_run(scenario: str = "happy") -> StreamingResponse:
        fault = SCENARIOS.get(scenario)
        if fault is None:
            raise HTTPException(400, f"scenario must be one of {sorted(SCENARIOS)}")
        path = f"/v1/quote?pair=XLM-USDC&fault={fault}"
        return StreamingResponse(
            _stream_run(agent, book, path, scenario, backend.simulated),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    return app


async def _stream_run(
    agent: OrbitTollAgent, book: EscrowBook, path: str, scenario: str, simulated: bool
) -> AsyncIterator[str]:
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    def emit(event: dict[str, Any]) -> None:
        book.record(scenario, event, simulated)
        queue.put_nowait(_with_links(_explain(event), simulated))

    task = asyncio.create_task(agent.run(path, emit=emit))
    while not (task.done() and queue.empty()):
        try:
            event = await asyncio.wait_for(queue.get(), timeout=1.0)
        except TimeoutError:
            yield ": keep-alive\n\n"
            continue
        yield f"data: {json.dumps(event)}\n\n"
    state = task.result()
    summary = {
        "step": "done",
        "outcome": state.get("outcome"),
        "body": state.get("body"),
        "paymentResponse": state.get("payment_response"),
        "budget": agent.guard.snapshot(),
    }
    yield f"data: {json.dumps(summary)}\n\n"


def _explain(event: dict[str, Any]) -> dict[str, Any]:
    """Spells out why a paid call was not settled, e.g. why a 500 shows as 502."""
    info = event.get("paymentResponse") or {}
    reason = info.get("reason")
    if event["step"] != "retry_paid_call" or info.get("settled") or reason not in WITHHELD_CAUSE:
        return event
    message = (
        f"{WITHHELD_CAUSE[reason]} -> paywall answered {event.get('statusCode')} ({reason}), "
        "payment not settled"
    )
    return {**event, "message": message}


def _with_links(event: dict[str, Any], simulated: bool) -> dict[str, Any]:
    if simulated:
        return event
    linked = dict(event)
    for key in ("tx", "settleTx"):
        if linked.get(key):
            linked[f"{key}Url"] = explorer_tx_url(str(linked[key]))
    return linked
