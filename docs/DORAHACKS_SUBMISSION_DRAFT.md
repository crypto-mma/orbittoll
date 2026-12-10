# DoraHacks submission draft: OrbitToll

Ready to paste into the Stellar Hacks: Full Orbit BUIDL form. Replace `<REPO_URL>` with the public repository link before submitting.

---

## Project name

OrbitToll

## Tagline (one line)

Refundable x402 payments for AI agents: Soroban escrow that pays an API only for a verified, schema-valid answer and refunds everything else.

## Links

- Repository: `<REPO_URL>` (MIT)
- Testnet contract: https://stellar.expert/explorer/testnet/contract/CBYOCC3HFKWSVLVQ5J7P2YYJYOKOET66Y7ICGCZ44YLYDEMECN7HFS37
- Contract ID: `CBYOCC3HFKWSVLVQ5J7P2YYJYOKOET66Y7ICGCZ44YLYDEMECN7HFS37`
- Network: Stellar Testnet (`Test SDF Network ; September 2015`), token: native XLM Stellar Asset Contract `CDLZFC3SYJYDZT7K67VZ75HPJVIEUVNIXF47ZG2FB2RMQQVU2HHGCYSC`

## Problem

AI agents now pay for APIs per call with HTTP 402 (x402). The `exact` scheme used on Stellar settles the payment before the API has produced anything. If the API then returns HTTP 500, times out, or sends malformed data, the agent has paid and has no way to get the money back. The x402 project tracks this as open work: Stellar has no way to "hold, capture, void, or refund an x402 payment" (x402#4122), Python servers "can't offer escrowed or refundable payments" (x402#4219), and nothing defines what happens when a paid result is wrong (x402#2887).

## Solution

OrbitToll adds an `escrow` scheme next to `exact` in the standard x402 v2 `accepts[]` list and backs it with a Soroban contract, `ReceiptEscrow`:

1. The agent locks the price in the contract with `pay_and_lock`, bound to the exact request (method, path, sorted query, body), both parties, a server nonce and the response schema.
2. The seller's FastAPI middleware checks the lock on-chain, runs the handler under a timeout and validates the response against its Pydantic schema.
3. Only for a schema-valid HTTP 200 does the seller call `settle_with_receipt`. The contract recomputes a 144-byte SHA-256 receipt over lock, request, response, schema and status, and pays out only if it matches. Partial capture returns the remainder to the payer in the same transaction.
4. On a 5xx, timeout or schema failure the seller never settles. After the lock window (8 ledgers by default), anyone can call `refund_expired` and 100% of the lock returns to the payer.
5. The agent re-hashes the raw response body and checks it against both the `PAYMENT-RESPONSE` header and the receipt stored on-chain; a mismatch quarantines the seller.

No external verifier or arbiter is involved: the contract checks the receipt itself, and refunds need no one's permission.

## How Stellar is used

- Rust Soroban contract (`soroban-sdk` 25) deployed on Stellar Testnet: `require_auth` for payer and payee, ledger-sequence expiry with disjoint settle/refund windows, Persistent storage with TTL bumps, checks-effects-interactions ordering, typed contract errors and `#[contractevent]` events.
- SEP-41 transfers of native XLM through its Stellar Asset Contract.
- On-chain `env.crypto().sha256` receipt verification.
- Python client over Soroban RPC (simulate, prepare, sign, send, poll) using `stellar-sdk`, plus Horizon verification of every transaction.

## On-chain proof (Stellar Testnet, all `successful: true` on Horizon)

| Function | Scenario | Transaction |
|---|---|---|
| `pay_and_lock` | happy path (agent + paywall) | https://stellar.expert/explorer/testnet/tx/8089e98dd2098365303f82cb1f55bf761cccf294913283c4f5df65a68c97dbe7 |
| `settle_with_receipt` | happy path, receipt verified on-chain | https://stellar.expert/explorer/testnet/tx/07b9cc6db35b86865ac86d2d288e82b59ce9187435e46d3bb3496b9cade7e828 |
| `pay_and_lock` | fault: upstream HTTP 500 | https://stellar.expert/explorer/testnet/tx/be6ab3b50fc916ba5baf1326e839c46176d9bf96132400530512966b31a0097d |
| `refund_expired` | agent reclaims 100% after expiry | https://stellar.expert/explorer/testnet/tx/633eca76fb5d0afe0ff84000d3da944a385c8fb089800a350dbd864c6ab3fcc9 |
| `pay_and_lock` | partial capture, lock 1.0 XLM | https://stellar.expert/explorer/testnet/tx/cd3c7641641bd0c67a9f5860de7e74078920b15205c0e26b78187669a62a1a96 |
| `settle_with_receipt` | 0.7 XLM to payee, 0.3 XLM back to payer in one tx | https://stellar.expert/explorer/testnet/tx/edc17cd96dc0f026aa2885d774e57c61740bc8d69912db2fddd743df7693044b |
| `pay_and_lock` | permissionless refund, lock 0.5 XLM | https://stellar.expert/explorer/testnet/tx/7da847b2927925a5542c893ca16fef98dc2bee7fef77109bb8a6860e0cbba734 |
| `refund_expired` | called by the payee, refund goes to payer | https://stellar.expert/explorer/testnet/tx/d6ae884ef28e6ceb88ac899ef0e1fd434da54b82b8e1e7ce62e16a4727cc8e09 |

Deployment: upload https://stellar.expert/explorer/testnet/tx/d8c6b9553134babbd90c006a48c072b946e607ef40690cbaf514753d1e6a597c, create https://stellar.expert/explorer/testnet/tx/319cb5b9cfda296e1b180ec791cc965b0c19fe10d5ac4d7bf23219c05c14ecd9. Full machine-readable record: `bench/tx_manifest.json`.

## Results

`make bench`, 30 calls at 1,000,000 stroops each (15 healthy, 5 HTTP 500, 5 corrupt schema, 5 timeout), same upstream for both arms:

| | x402 `exact` | OrbitToll |
|---|---|---|
| Unrecovered spend on failed calls | 100.0% (15,000,000 stroops) | 0.0% |
| Healthy calls delivered | 15/15 | 15/15 |
| Receipts verified | n/a | 15/15 |
| Payer net spend | 30,000,000 | 15,000,000 |

Adversarial suite: 4/4 rejected (replayed lock, settle after expiry, refund before expiry, double refund), in unit tests and against the live contract.

## Market fit

- Sellers add one decorator to a FastAPI route: `@orbittoll_paywall(price, response_schema=Model)`.
- Buyers get a LangGraph agent with deterministic spend guardrails (per-call cap, session budget, allowlist, max open locks, 3-strike circuit breaker) that works with no LLM API key and never exposes its signing key to graph state.
- `exact` stays in `accepts[]`, so existing x402 clients keep working while escrow-aware agents get refunds.
- Targets the Python agent ecosystem that the open x402 issues say is unserved on Stellar.

## Technical quality

- Contract: about 310 lines of Rust, 20 tests (happy path, partial capture, permissionless refund, ledger boundaries on both sides of expiry, auth, invalid inputs, TTL, balance conservation, events, cross-language receipt vector), `cargo clippy -D warnings` clean.
- Python: 64 tests (receipt vector shared with Rust, middleware gates including concurrent replay and query tampering, LangGraph end-to-end, adversarial suite), `ruff` and strict `mypy` clean.
- CI runs contract tests, lint, Python tests, the benchmark and a repository hygiene check.

## How to run

```
uv sync
make test bench
make demo        # http://127.0.0.1:8402
```

Live Testnet: `make testnet-setup` then `make testnet-e2e` (Friendbot funds fresh keys; about 3 minutes).

## Limitations

Testnet only and unaudited. A refund waits for the lock window (about 45 to 55 seconds by default). The receipt proves the seller committed to a specific schema-valid response, not that the data is true. The benchmark runs on an in-memory twin of the contract; the live Testnet run exercises each path once.

## Team

crypto-mma (solo). All work was built during Stellar Hacks: Full Orbit, after 2026-12-11 01:00 KST.
