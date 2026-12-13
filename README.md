# OrbitToll

**Refundable x402 payments for AI agents on Stellar.** An agent's payment is locked in a Soroban escrow. The API gets paid only after its paywall has checked that the answer is a schema-valid HTTP 200 and the contract has verified the SHA-256 receipt for that answer on-chain. If the API fails, times out or returns broken data, anyone can return the full lock to the agent once it expires.

**Live interactive demo (instant, no install):** [https://crypto-mma.github.io/orbittoll/](https://crypto-mma.github.io/orbittoll/)

MIT licensed. Rust `soroban-sdk` contract plus a Python FastAPI / LangGraph package.

| What judges can verify in 60 seconds | Where |
|---|---|
| Interactive demo: click VERIFIED (Settled) vs TAMPERED / Fault (100% Refund) + live WebCrypto SHA-256 verifier | [crypto-mma.github.io/orbittoll](https://crypto-mma.github.io/orbittoll/) |
| `ReceiptEscrow` live on Stellar Testnet | [`CBYOCC3H...HFS37`](https://stellar.expert/explorer/testnet/contract/CBYOCC3HFKWSVLVQ5J7P2YYJYOKOET66Y7ICGCZ44YLYDEMECN7HFS37) |
| Real `pay_and_lock`, `settle_with_receipt`, `refund_expired` transactions, all `successful: true` on Horizon | [Live Testnet proof](#live-testnet-proof) and [`bench/tx_manifest.json`](bench/tx_manifest.json) |
| Unrecovered spend on failed calls: **100.0% with x402 `exact` vs 0.0% with OrbitToll** (n=30) | [Benchmark](#benchmark-make-bench) and [`bench/results.json`](bench/results.json) |
| 4/4 adversarial attacks rejected, in tests and against the live contract | [Security model](#security-model) |
| 3-command repro, no keys needed for the demo | [Quickstart](#quickstart) |
| 90-second captioned walkthrough | [Demo video](https://youtu.be/TEHrj25MwLI) |

Judging map: **Functionality** (live contract, verified transactions, working paywall, agent and UI), **Innovation** (verifier-free `escrow` scheme inside x402 `accepts[]`, on-chain receipt check, partial capture, permissionless refund), **Market fit** (2-line FastAPI decorator and a LangGraph buyer for the open x402 issues below, benchmarked against `exact`), **Code quality** (focused contract, 97 tests, strict lint and types, CI).

## The problem

x402 `exact` settles before the resource exists. When a paid API returns HTTP 500, times out, or answers with malformed JSON, the agent has already paid and there is no protocol primitive to hold, void or refund the payment. This is open upstream:

- [x402#4122](https://github.com/x402-foundation/x402/issues/4122): Stellar has `exact` but "no way to hold, capture, void, or refund an x402 payment".
- [x402#4219](https://github.com/x402-foundation/x402/issues/4219): "A Python resource server can't offer escrowed or refundable payments."
- [x402#2887](https://github.com/x402-foundation/x402/issues/2887): nobody standardizes "what happens when the thing an agent paid for turns out to be wrong".

OrbitToll is that missing piece for Stellar, built for the Python agent stack: FastAPI sellers and LangGraph buyers.

## How it works

```
 LangGraph buyer agent                   FastAPI seller (@orbittoll_paywall)          Soroban ReceiptEscrow
 ---------------------                   -----------------------------------          ---------------------
 plan -> call_or_quote  ---- GET ---->   402 PAYMENT-REQUIRED
                                         accepts: [escrow, exact], nonce, schemaHash
 guard (budget, allowlist,
   expiry<=60, open locks,
   3-strike breaker)
 lock_escrow  ------------------------------------------------------------------>  pay_and_lock
                                                                                     payer -> escrow (SAC transfer)
 retry_paid_call -- GET + PAYMENT-SIGNATURE ->
                                         SQLite claim(lock_id)        409 on replay
                                         check lock: status, payee, token,
                                           amount, request_hash, schema_hash,
                                           expiry >= now + margin  <---------------  get_lock
                                         run handler (timeout) + Pydantic gate
                                         200 + valid schema:
                                           receipt = sha256(144-byte preimage) --->  settle_with_receipt
                                                                                     verifies sha256 on-chain,
                                                                                     payout -> payee,
                                                                                     remainder -> payer
                                         5xx / timeout / bad schema:
                                           withhold, never settle
 verify_receipt  <-- 200 + PAYMENT-RESPONSE (receiptHash)
   recompute from raw body, compare header + on-chain Lock.receipt_hash
   mismatch -> quarantine payee
 reclaim_expired (on fault) ---- wait for expiry_ledger + 1 ------------------->  refund_expired
                                                                                     anyone may call,
                                                                                     100% -> payer
```

Canonical receipt, byte-identical in Rust, Python and the browser:

```
receipt_hash = sha256( "orbittoll-v1" (12B) || lock_id (32B) || request_hash (32B)
                       || response_hash (32B) || schema_hash (32B) || u32_be(status_code) (4B) )   = 144 bytes
```

`request_hash` covers method, path, sorted query and canonical body, so a lock for `?pair=XLM-USDC` cannot pay for `?pair=BTC-USDC`. `lock_id = sha256(payer | payee | request_hash | server_nonce)` binds the lock to both parties and one challenge. Both sides of the x402 v2 exchange use base64url JSON headers: `PAYMENT-REQUIRED`, `PAYMENT-SIGNATURE` (v1 `X-PAYMENT` accepted) and `PAYMENT-RESPONSE`.

## Live Testnet proof

Contract `CBYOCC3HFKWSVLVQ5J7P2YYJYOKOET66Y7ICGCZ44YLYDEMECN7HFS37` on Stellar Testnet (`Test SDF Network ; September 2015`), holding native XLM through its Stellar Asset Contract `CDLZFC3SYJYDZT7K67VZ75HPJVIEUVNIXF47ZG2FB2RMQQVU2HHGCYSC`. WASM sha256 `437ddfd4e871e0de39dc1b462cc486154933dbea3fd4f1bd6790659f2d8d4d7d`.

Every hash below was produced by `make testnet-e2e` (the real agent, paywall and `StellarTestnetBackend`) and confirmed `successful: true` at `https://horizon-testnet.stellar.org/transactions/<hash>`. Re-check any time with `make verify-testnet`.

| # | Function | Scenario | Ledger | Transaction |
|---|---|---|---|---|
| 0 | upload wasm | deployment | 6179632 | [`d8c6b955...1e6a597c`](https://stellar.expert/explorer/testnet/tx/d8c6b9553134babbd90c006a48c072b946e607ef40690cbaf514753d1e6a597c) |
| 0 | create contract | deployment | 6179633 | [`319cb5b9...5c14ecd9`](https://stellar.expert/explorer/testnet/tx/319cb5b9cfda296e1b180ec791cc965b0c19fe10d5ac4d7bf23219c05c14ecd9) |
| 1 | `pay_and_lock` | happy path: agent + paywall, 0.1 XLM | 6179689 | [`8089e98d...8c97dbe7`](https://stellar.expert/explorer/testnet/tx/8089e98dd2098365303f82cb1f55bf761cccf294913283c4f5df65a68c97dbe7) |
| 2 | `settle_with_receipt` | happy path: receipt verified on-chain | 6179690 | [`07b9cc6d...ade7e828`](https://stellar.expert/explorer/testnet/tx/07b9cc6db35b86865ac86d2d288e82b59ce9187435e46d3bb3496b9cade7e828) |
| 3 | `pay_and_lock` | fault: upstream HTTP 500 | 6179691 | [`be6ab3b5...31a0097d`](https://stellar.expert/explorer/testnet/tx/be6ab3b50fc916ba5baf1326e839c46176d9bf96132400530512966b31a0097d) |
| 4 | `refund_expired` | fault: agent reclaims 100% (1,000,000 stroops) | 6179700 | [`633eca76...6ab3fcc9`](https://stellar.expert/explorer/testnet/tx/633eca76fb5d0afe0ff84000d3da944a385c8fb089800a350dbd864c6ab3fcc9) |
| 5 | `pay_and_lock` | partial capture: lock 1.0 XLM | 6179701 | [`cd3c7641...a62a1a96`](https://stellar.expert/explorer/testnet/tx/cd3c7641641bd0c67a9f5860de7e74078920b15205c0e26b78187669a62a1a96) |
| 6 | `settle_with_receipt` | partial capture: 0.7 XLM to payee, 0.3 XLM back in the same tx | 6179702 | [`edc17cd9...7693044b`](https://stellar.expert/explorer/testnet/tx/edc17cd96dc0f026aa2885d774e57c61740bc8d69912db2fddd743df7693044b) |
| 7 | `pay_and_lock` | permissionless refund: lock 0.5 XLM | 6179703 | [`7da847b2...0cbba734`](https://stellar.expert/explorer/testnet/tx/7da847b2927925a5542c893ca16fef98dc2bee7fef77109bb8a6860e0cbba734) |
| 8 | `refund_expired` | signed by the payee, not the payer: 100% back to payer | 6179710 | [`d6ae884e...27cc8e09`](https://stellar.expert/explorer/testnet/tx/d6ae884ef28e6ceb88ac899ef0e1fd434da54b82b8e1e7ce62e16a4727cc8e09) |

Refund and remainder amounts are checked against Horizon `account_credited` effects, not just contract state. The fault refund landed 9 ledgers (45 s) after its lock; the happy-path settle landed 5 s after its lock. The same run sent the 4 adversarial calls to the live contract; each was rejected in simulation with the expected `Error(Contract, #N)` and no fee was spent.

## Benchmark (`make bench`)

Same upstream, same 30-call schedule (15 healthy interleaved with 5 HTTP 500, 5 corrupt schema, 5 SLA timeout), 1,000,000 stroops per call. Named baseline: x402 `exact`, settle before serve ([`bench/baseline.md`](bench/baseline.md)).

| Arm | Failed calls | Paid on failed calls | Recovered | **Unrecovered spend** | Healthy delivered | Receipts verified |
|---|---|---|---|---|---|---|
| `exact-x402` | 15 | 15,000,000 | 0 | **100.0%** | 15/15 | n/a |
| OrbitToll | 15 | 15,000,000 | 15,000,000 | **0.0%** | 15/15 | 15/15 |

Adversarial suite: **4/4 rejected** (replay `lock_id` -> `AlreadyExists`, settle after expiry -> `Expired`, refund before expiry -> `NotExpired`, double refund -> `NotLocked`). Payer net spend: 30,000,000 stroops with `exact`, 15,000,000 with OrbitToll (only the 15 good answers). Escrow balance after the run: 0. Conditions and limits: [`bench/README.md`](bench/README.md).

## Quickstart

Requires Rust 1.85+, Python 3.11+ and [`uv`](https://docs.astral.sh/uv/). The demo needs no keys: the agent runs against the in-memory twin of the contract, and the page shows the live Testnet proof above.

```bash
uv sync                # 1. install
make test bench        # 2. cargo test + pytest + the 30-call benchmark
make demo              # 3. open http://127.0.0.1:8402
```

The UI streams the LangGraph run over SSE (Happy path, Fault: HTTP 500, Fault: corrupt schema, Fault: timeout) next to the escrow ledger it produces, with the agent budget meter and a WebCrypto receipt verifier. In this mode the agent runs against the in-memory twin of the contract, so its transactions are simulated and the page says so. The verifier opens on the real Testnet settlement receipt (ledger 6179690): change one byte of the body and `VERIFIED` flips to `TAMPERED`. After a local run it shows that run's receipt and labels it as simulated; `Load Testnet receipt` brings the real one back. The fault log spells out the paywall's status mapping (`upstream returned 500 -> paywall answered 502 (upstream_5xx), payment not settled`), and `Reset demo` (`POST /api/reset`) clears the ledger, budget, strikes and denylist without restarting the server.

Run everything against Stellar Testnet yourself (about 3 minutes; Friendbot funds the keys):

```bash
brew install stellar-cli          # or: cargo install --locked stellar-cli
rustup target add wasm32v1-none
make testnet-setup    # build WASM, create + fund payer/payee, deploy, write .env (gitignored)
make testnet-e2e      # happy, fault+refund, partial capture, permissionless refund, adversarial
ORBITTOLL_BACKEND=testnet make demo   # the UI buttons now send real Testnet transactions
```

Configuration lives in `.env`; [`.env.example`](.env.example) lists every variable. Only ephemeral Testnet keys ever go there.

## How Stellar Soroban is used

| Piece | File |
|---|---|
| Escrow state machine, `require_auth`, ledger-sequence expiry, CEI ordering, Persistent storage with TTL bumps, typed `#[contracterror]`, `#[contractevent]` events | [`contracts/receipt_escrow/src/lib.rs`](contracts/receipt_escrow/src/lib.rs): `pay_and_lock` [L153](contracts/receipt_escrow/src/lib.rs#L153), `settle_with_receipt` [L212](contracts/receipt_escrow/src/lib.rs#L212), `refund_expired` [L278](contracts/receipt_escrow/src/lib.rs#L278), `get_lock` [L309](contracts/receipt_escrow/src/lib.rs#L309) |
| On-chain receipt check with `env.crypto().sha256` over the 144-byte preimage | `receipt_preimage` [L118](contracts/receipt_escrow/src/lib.rs#L118), status 200 check [L234](contracts/receipt_escrow/src/lib.rs#L234), sha256 check [L245](contracts/receipt_escrow/src/lib.rs#L245), CEI write [L250](contracts/receipt_escrow/src/lib.rs#L250) |
| SEP-41 transfers through the native XLM Stellar Asset Contract | `token::Client` in `lib.rs` |
| 20 contract tests: happy, partial capture, permissionless refund, disjoint ledger boundaries, auth, bad inputs, TTL, balance conservation, events, cross-language vector | [`contracts/receipt_escrow/src/test.rs`](contracts/receipt_escrow/src/test.rs) |
| Soroban RPC client: simulate, prepare, sign, send, poll; contract errors mapped to typed Python errors | [`python/orbittoll/soroban.py`](python/orbittoll/soroban.py#L345) `StellarTestnetBackend` |
| Deterministic twin with identical semantics for offline tests and the bench | [`python/orbittoll/soroban.py`](python/orbittoll/soroban.py#L145) `InMemoryEscrowBackend` |
| Deploy with `stellar contract deploy`, fund with Friendbot | [`scripts/testnet_setup.py`](scripts/testnet_setup.py) |
| Live end-to-end run and Horizon verification | [`scripts/testnet_e2e.py`](scripts/testnet_e2e.py) |

## Using it in your own service

```python
from orbittoll.middleware import PaywallContext, orbittoll_paywall

app.state.orbittoll = PaywallContext(backend=backend, payee=payee_signer, token=xlm_sac_id)


@app.get("/v1/quote")
@orbittoll_paywall(
    1_000_000, response_schema=Quote, expiry_ledgers=8, safety_margin_ledgers=2, timeout_s=5.0
)
async def quote(request: Request, pair: str) -> Quote: ...
```

Buyers use `OrbitTollAgent` ([`agent.py`](python/orbittoll/agent.py)), a LangGraph `StateGraph` whose spending decisions are plain Python (`Guardrails`): per-call cap, session budget, payee and contract allowlist, `expiryLedgers <= 60`, at most 3 open locks, a 3-strike circuit breaker and a denylist. It needs no LLM API key. The secret key stays inside `Signer` and never enters graph state, events or logs (tested).

## Security model

- **Replay**: a `lock_id` can be created once on-chain (`AlreadyExists`) and claimed once by the server (SQLite `PRIMARY KEY` insert; concurrent duplicates get `409`, tested with 6 parallel retries).
- **Binding**: the server recomputes `request_hash` and `lock_id` from the live request and checks every lock field on-chain: `status`, `payee`, `token`, `amount >= price`, `request_hash`, `schema_hash`, `expiry_ledger >= current + safety_margin`.
- **Settle only on a good answer**: the contract accepts a receipt only for `status_code == 200` and a matching preimage; the server never submits one after a 5xx, timeout or schema failure.
- **Disjoint windows**: settle is valid while `seq <= expiry_ledger`, refund only when `seq > expiry_ledger`, so the two can never race.
- **No stuck funds**: `refund_expired` is permissionless and always pays the original payer.
- **CEI**: lock status is written before any token transfer in `settle_with_receipt` and `refund_expired`.
- **Lost responses**: if the paid retry fails in transport (`httpx.ReadTimeout`, `ConnectError` and other `httpx.HTTPError`s), the agent records `transport_error:<name>`, takes a strike and reclaims the lock after expiry, so no lock or reserved budget leaks.

### What is checked on-chain and what is checked off-chain

The contract never sees the response JSON. It checks hashes and lock state; JSON schema checks run in Python.

| Where | What it checks |
|---|---|
| On-chain, `settle_with_receipt` in [`lib.rs`](contracts/receipt_escrow/src/lib.rs#L212) | Payee signature (`require_auth`), lock status is `Locked`, `seq <= expiry_ledger`, `0 < payout <= amount`, `status_code == 200` ([L234](contracts/receipt_escrow/src/lib.rs#L234)), and `sha256` of the 144-byte preimage `"orbittoll-v1" \|\| lock_id \|\| request_hash \|\| response_hash \|\| schema_hash \|\| u32_be(status_code)` equals the submitted receipt ([L245](contracts/receipt_escrow/src/lib.rs#L245)). `request_hash` and `schema_hash` come from the stored lock, not from the caller. The lock is closed before any transfer ([L250](contracts/receipt_escrow/src/lib.rs#L250)). |
| Off-chain, seller [`middleware.py`](python/orbittoll/middleware.py#L317) | Runs the handler under a timeout, requires HTTP 200 and validates the body against the route's Pydantic schema before it calls `settle_with_receipt`. A `dict`, a Pydantic model or a rendered `JSONResponse` all work; streaming, file and non-JSON responses are never settled (`unhashable_response`). |
| Off-chain, buyer [`agent.py`](python/orbittoll/agent.py#L342) | Recomputes the receipt from the raw body it received and compares it with the `PAYMENT-RESPONSE` header and the receipt stored in the on-chain lock. A mismatch quarantines the payee; failed calls add strikes and 3 strikes trip the circuit breaker. |
| Off-chain, browser verifier ([`index.html`](python/orbittoll/static/index.html#L1234)) | Recomputes the same receipt with WebCrypto, so anyone can check a receipt by hand. |

So the receipt proves which body the seller was paid for, under which schema hash, with status 200. Whether that body matched the schema was decided by the seller's middleware, and the buyer can re-check it from the body.

## Code quality

`make lint` runs `cargo fmt --check`, `cargo clippy --all-targets -- -D warnings`, `ruff check` and strict `mypy`. `make test` runs 20 Rust tests and 77 Python tests (protocol vectors, middleware gates including `JSONResponse` handlers, LangGraph end-to-end including transport errors, the demo's reset endpoint, adversarial suite); 2 more live Testnet checks run with `make verify-testnet`. CI: [`.github/workflows/ci.yml`](.github/workflows/ci.yml). `make verify-hygiene` scans tracked files for leaked local paths, emails and secret keys.

## Honest limitations

- Testnet only, unaudited. Do not use with real funds.
- The demo runs buyer and seller in one process with two keys; production would split them.
- The `exact` entry in `accepts[]` is advertised for interop; this server settles only `escrow` (any x402 facilitator can serve `exact`).
- A refund waits for the lock window: about 9 ledgers (45 to 55 s) with the default `expiry_ledgers=8`.
- The contract verifies the receipt hash and status 200, not the JSON itself: schema validation runs off-chain in the seller middleware (see [the table above](#what-is-checked-on-chain-and-what-is-checked-off-chain)). The receipt proves which body was paid for; it does not prove the data is true.
- The bench uses the in-memory twin; the live Testnet run covers each path once, not the full 30-call matrix.

## Fresh work

Everything in this repository was written for Stellar Hacks: Full Orbit, after 2026-12-11 01:00 KST. The contract was deployed and every transaction above was sent on 2026-12-11 KST (2026-12-10 UTC).

## License

[MIT](LICENSE)
