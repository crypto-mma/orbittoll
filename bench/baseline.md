# Named baseline: x402 `exact` (settle before serve)

The baseline is the standard x402 `exact` payment flow as used for Stellar today:

1. The client requests a paid resource and receives HTTP `402` with `PAYMENT-REQUIRED`.
2. The client signs a transfer for the full price and retries with `PAYMENT-SIGNATURE`.
3. The facilitator verifies and settles the transfer to the seller.
4. The seller serves the response.

Settlement happens at step 3, before the resource exists. If the upstream then fails
(HTTP 5xx), times out, or returns data that does not match its contract, the buyer has
already paid and the scheme has no primitive to hold, void, or refund the payment.

## Primary sources

- Stellar x402 documentation: https://developers.stellar.org/docs/build/agentic-payments/x402
- x402 protocol repository: https://github.com/x402-foundation/x402
- Stellar `exact` facilitator in production use: https://github.com/Vellar-Wallet/vellar-facilitator
- Missing escrow lifecycle on Stellar (`auth-capture` is EVM-only, "no way to hold, capture, void, or refund an x402 payment"): https://github.com/x402-foundation/x402/issues/4122
- No escrowed or refundable payments in the Python SDK: https://github.com/x402-foundation/x402/issues/4219
- Nothing standardizes what happens when a paid result is wrong: https://github.com/x402-foundation/x402/issues/2887
- Settlement at request time leaves the buyer paying before seeing anything: https://github.com/x402-foundation/x402/issues/4593

## How `make bench` models it

`bench/run_bench.py::run_exact` moves the price from payer to payee on a token ledger
before each call, then calls the same upstream as the OrbitToll arm
(`orbittoll.app.quote_payload`). A call counts as delivered only if it returns HTTP 200
within the SLA and validates against the `Quote` schema. Nothing is ever returned on a
failed call, because `exact` has no refund path.

OrbitToll keeps `exact` in `accepts[]` as a compatible fallback and adds the `escrow`
scheme next to it, so a client that only speaks `exact` still interoperates.
