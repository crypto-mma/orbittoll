# DoraHacks submission: OrbitToll

Ready to paste into the Stellar Hacks: Full Orbit BUIDL form. One field is still open: the demo video URL (`[YOUTUBE_UNLISTED_DEMO_URL_PENDING]` under [Links](#links)).

---

## Project name

OrbitToll

## One-liner

Refundable x402 payments for AI agents: a Soroban escrow pays an API only for a verified HTTP 200 answer and returns the full payment for everything else.

## Links

- Public repository: https://github.com/crypto-mma/orbittoll (MIT)
- Stellar Testnet contract: https://stellar.expert/explorer/testnet/contract/CBYOCC3HFKWSVLVQ5J7P2YYJYOKOET66Y7ICGCZ44YLYDEMECN7HFS37
- Demo video (89.5 s, 1080p walkthrough, captioned, no voice or face): `[YOUTUBE_UNLISTED_DEMO_URL_PENDING]`
- Local interactive verification UI: `make demo`, then open http://127.0.0.1:8402 (simulated contract backend plus a real Testnet receipt verifier; see [Demo UI](#demo-ui))

Contract ID: `CBYOCC3HFKWSVLVQ5J7P2YYJYOKOET66Y7ICGCZ44YLYDEMECN7HFS37`. Network: Stellar Testnet (`Test SDF Network ; September 2015`). Token: native XLM through its Stellar Asset Contract `CDLZFC3SYJYDZT7K67VZ75HPJVIEUVNIXF47ZG2FB2RMQQVU2HHGCYSC`. WASM sha256: `437ddfd4e871e0de39dc1b462cc486154933dbea3fd4f1bd6790659f2d8d4d7d`.

## Full description

AI agents now pay for APIs per call over HTTP 402 (x402). With the `exact` scheme, the agent pays before the API has produced anything, so a 500, a timeout or broken JSON is money lost. OrbitToll adds an `escrow` scheme to x402 on Stellar. The agent locks the price in a Soroban contract, `ReceiptEscrow`. The seller can take the money only by presenting a SHA-256 receipt for a status-200 answer, and the contract checks that receipt on-chain. If the seller never settles, anyone can return 100% of the lock to the agent once it expires.

It ships as two Python pieces for the agent stack: a FastAPI decorator for sellers (`@orbittoll_paywall(price, response_schema=Model)`) and a LangGraph buyer agent with deterministic spend guardrails. Neither needs an LLM API key or an outside verifier.

## Problem

The `exact` scheme used on Stellar settles the payment before the API has answered. If the API then returns HTTP 500, times out or sends malformed data, the agent has paid and cannot get the money back. The x402 project tracks this as open work:

- x402#4122: Stellar has no way to "hold, capture, void, or refund an x402 payment".
- x402#4219: Python servers "can't offer escrowed or refundable payments".
- x402#2887: nothing defines what happens when a paid result is wrong.

## Solution

OrbitToll puts an `escrow` entry next to `exact` in the standard x402 v2 `accepts[]` list and backs it with `ReceiptEscrow`:

1. The agent calls `pay_and_lock`. The lock is bound to the exact request (method, path, sorted query, body), to both parties, to a server nonce and to the hash of the response schema.
2. The seller's FastAPI middleware reads the lock on-chain and checks every field. It runs the handler under a timeout and validates the response against its Pydantic schema.
3. Only for a schema-valid HTTP 200 does the seller call `settle_with_receipt`. The contract rebuilds the 144-byte receipt preimage from the lock and the submitted response hash. It pays out only if the SHA-256 matches and the status is 200. With partial capture, the remainder goes back to the payer in the same transaction.
4. On a 5xx, a timeout, a schema failure or a lost response, the seller never settles. After the lock window (8 ledgers by default), anyone can call `refund_expired`, and 100% of the lock goes back to the payer.
5. The agent re-hashes the raw response body and compares the result with the `PAYMENT-RESPONSE` header and with the receipt stored on-chain. A mismatch quarantines the seller, and three failed calls trip a circuit breaker.

## Architecture

```
LangGraph buyer agent          FastAPI seller (@orbittoll_paywall)       Soroban ReceiptEscrow
plan -> call_or_quote  --GET-> 402 PAYMENT-REQUIRED (escrow + exact)
guard (budget, allowlist,
  expiry, open locks, strikes)
lock_escrow  -------------------------------------------------------->   pay_and_lock
retry_paid_call --GET + PAYMENT-SIGNATURE->
                               claim lock_id once (SQLite)
                               read the lock and check it  <-----------   get_lock
                               run handler, timeout, Pydantic schema
                               200 + valid: receipt ----------------->   settle_with_receipt
                               otherwise: withhold, never settle          (sha256 + status 200)
verify_receipt <-- 200 + PAYMENT-RESPONSE
reclaim_expired (on any failure) ----------------------------------->   refund_expired (anyone)
```

Receipt, byte-identical in Rust, Python and the browser:

```
receipt_hash = sha256("orbittoll-v1" || lock_id || request_hash || response_hash || schema_hash || u32_be(status_code))
             = sha256 over 12 + 4 * 32 + 4 = 144 bytes
```

### What runs on-chain and what runs off-chain

- On-chain (`ReceiptEscrow.settle_with_receipt` in `contracts/receipt_escrow/src/lib.rs`): the payee's signature, that the lock is still `Locked`, the expiry window (`seq <= expiry_ledger`), `0 < payout <= amount` and `status_code == 200`. It also rebuilds the 144-byte preimage above, taking `request_hash` and `schema_hash` from the stored lock, and requires its SHA-256 to equal the submitted receipt. The lock is closed before any token transfer (checks-effects-interactions). The contract never sees or parses the response JSON.
- Off-chain, seller (`python/orbittoll/middleware.py`): requires HTTP 200 and validates the response JSON against the route's Pydantic schema before it calls `settle_with_receipt`. Streaming, file and non-JSON responses are never settled.
- Off-chain, buyer (`python/orbittoll/agent.py`): recomputes the receipt from the raw body and compares it with the header and the on-chain lock. A mismatch quarantines the payee, and a 3-strike circuit breaker denylists payees whose calls keep failing.
- Off-chain, browser: the demo page recomputes the same receipt with WebCrypto, so anyone can check a receipt by hand.

## How Stellar is used

- A Rust Soroban contract (`soroban-sdk` 25) deployed on Stellar Testnet. It uses `require_auth` for payer and payee, ledger-sequence expiry with settle and refund windows that never overlap, Persistent storage with TTL bumps, checks-effects-interactions ordering, typed contract errors and `#[contractevent]` events.
- SEP-41 transfers of native XLM through its Stellar Asset Contract.
- Receipt verification on-chain with `env.crypto().sha256`.
- A Python client over Soroban RPC (simulate, prepare, sign, send, poll) built on `stellar-sdk`. Every transaction is also checked on Horizon.

## On-chain proof (Stellar Testnet, all 10 `successful: true` on Horizon)

| # | Function | Scenario | Ledger | Transaction |
|---|---|---|---|---|
| 1 | `upload_wasm` | deployment | 6179632 | https://stellar.expert/explorer/testnet/tx/d8c6b9553134babbd90c006a48c072b946e607ef40690cbaf514753d1e6a597c |
| 2 | `create_contract` | deployment | 6179633 | https://stellar.expert/explorer/testnet/tx/319cb5b9cfda296e1b180ec791cc965b0c19fe10d5ac4d7bf23219c05c14ecd9 |
| 3 | `pay_and_lock` | happy path (agent + paywall), 0.1 XLM | 6179689 | https://stellar.expert/explorer/testnet/tx/8089e98dd2098365303f82cb1f55bf761cccf294913283c4f5df65a68c97dbe7 |
| 4 | `settle_with_receipt` | happy path, receipt `68b52c74...1fff` verified on-chain | 6179690 | https://stellar.expert/explorer/testnet/tx/07b9cc6db35b86865ac86d2d288e82b59ce9187435e46d3bb3496b9cade7e828 |
| 5 | `pay_and_lock` | fault: upstream HTTP 500 | 6179691 | https://stellar.expert/explorer/testnet/tx/be6ab3b50fc916ba5baf1326e839c46176d9bf96132400530512966b31a0097d |
| 6 | `refund_expired` | agent reclaims 100% (1,000,000 stroops) after expiry | 6179700 | https://stellar.expert/explorer/testnet/tx/633eca76fb5d0afe0ff84000d3da944a385c8fb089800a350dbd864c6ab3fcc9 |
| 7 | `pay_and_lock` | partial capture, lock 1.0 XLM | 6179701 | https://stellar.expert/explorer/testnet/tx/cd3c7641641bd0c67a9f5860de7e74078920b15205c0e26b78187669a62a1a96 |
| 8 | `settle_with_receipt` | 0.7 XLM to payee, 0.3 XLM back to payer in one tx | 6179702 | https://stellar.expert/explorer/testnet/tx/edc17cd96dc0f026aa2885d774e57c61740bc8d69912db2fddd743df7693044b |
| 9 | `pay_and_lock` | permissionless refund, lock 0.5 XLM | 6179703 | https://stellar.expert/explorer/testnet/tx/7da847b2927925a5542c893ca16fef98dc2bee7fef77109bb8a6860e0cbba734 |
| 10 | `refund_expired` | called by the payee, refund goes to the payer | 6179710 | https://stellar.expert/explorer/testnet/tx/d6ae884ef28e6ceb88ac899ef0e1fd434da54b82b8e1e7ce62e16a4727cc8e09 |

The machine-readable record is `bench/tx_manifest.json`. The same run sent the 4 adversarial calls to the live contract; each was rejected in simulation with the expected contract error, and no fee was spent.

## Benchmark

`make bench` runs 30 calls at 1,000,000 stroops each (15 healthy, 5 HTTP 500, 5 corrupt schema, 5 timeout), with the same upstream for both arms:

| | x402 `exact` | OrbitToll |
|---|---|---|
| Unrecovered spend on failed calls | 100.0% (15,000,000 stroops) | 0.0% |
| Healthy calls delivered | 15/15 | 15/15 |
| Receipts verified | n/a | 15/15 |
| Payer net spend | 30,000,000 | 15,000,000 |

Adversarial suite: 4/4 rejected (replayed lock, settle after expiry, refund before expiry, double refund), both in unit tests and against the live contract.

## Demo UI

`make demo` serves the page at http://127.0.0.1:8402 with no keys. In that mode the buyer agent and the paywall run against an in-memory twin of the contract, so the four buttons (Happy path, Fault: HTTP 500, Fault: corrupt schema, Fault: timeout) send simulated transactions, and the page labels them that way. The receipt verifier opens on the real Testnet settlement from ledger 6179690. The Stellar Expert links in the proof table are the real Testnet transactions listed above. After a local run, the verifier shows that run's receipt and labels it simulated; `Load Testnet receipt` brings the real one back, and changing one byte of the body turns `VERIFIED` into `TAMPERED`. `Reset demo` clears the ledger, budget, strikes and denylist without restarting the server. `ORBITTOLL_BACKEND=testnet make demo` makes the same buttons send real Testnet transactions.

## Reproduce it

Offline, no keys (Rust 1.85+, Python 3.11+, `uv`):

```
git clone https://github.com/crypto-mma/orbittoll && cd orbittoll
uv sync
make test bench        # 20 Rust tests, 76 Python tests, the 30-call benchmark
make lint              # cargo fmt, clippy -D warnings, ruff, mypy --strict
make demo              # http://127.0.0.1:8402
```

Re-check the recorded Testnet transactions on Horizon: `make verify-testnet`.

Fresh run on Stellar Testnet (about 3 minutes; Friendbot funds new keys):

```
brew install stellar-cli          # or: cargo install --locked stellar-cli
rustup target add wasm32v1-none
make testnet-setup                # build WASM, fund payer and payee, deploy, write .env (gitignored)
make testnet-e2e                  # happy path, fault + refund, partial capture, permissionless refund, adversarial
ORBITTOLL_BACKEND=testnet make demo
```

## Market fit

- Sellers add one decorator to a FastAPI route: `@orbittoll_paywall(price, response_schema=Model)`. The handler can return a dict, a Pydantic model or a `JSONResponse`.
- Buyers get a LangGraph agent with deterministic spend guardrails (per-call cap, session budget, allowlist, max open locks, 3-strike circuit breaker). It needs no LLM API key and never puts its signing key in graph state. Transport failures such as timeouts and dropped connections end in a refund, not a crash.
- `exact` stays in `accepts[]`, so existing x402 clients keep working while escrow-aware agents get refunds.
- It targets the Python agent ecosystem, which the open x402 issues describe as unserved on Stellar.

## Technical quality

- Contract: about 310 lines of Rust and 20 tests (happy path, partial capture, permissionless refund, ledger boundaries on both sides of expiry, auth, invalid inputs, TTL, balance conservation, events, cross-language receipt vector). `cargo clippy -D warnings` is clean.
- Python: 76 tests, plus 2 live Testnet checks behind `make verify-testnet`. They cover the receipt vector shared with Rust, the middleware gates (including concurrent replay, query tampering and `JSONResponse` handlers), LangGraph end-to-end runs (including `ReadTimeout` and `ConnectError` on the paid retry), the demo's reset endpoint and the adversarial suite. `ruff` and strict `mypy` are clean.
- CI runs the contract tests, lint, the Python tests, the benchmark and a repository hygiene check.

## Limitations

- Testnet only and unaudited.
- A refund waits for the lock window: about 45 to 55 seconds by default.
- The contract checks the receipt hash and status 200, not the JSON. Schema validation runs off-chain in the seller's middleware. The receipt proves which body was paid for, not that the data is true.
- The benchmark runs on the in-memory twin of the contract. The live Testnet run exercises each path once.

## Team

crypto-mma (solo). All work was built during Stellar Hacks: Full Orbit, after 2026-12-11 01:00 KST.
