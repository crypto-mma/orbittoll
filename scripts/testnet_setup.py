"""Create Testnet keys, fund them with Friendbot and deploy ReceiptEscrow.

Idempotent: values already present in `.env` are kept. Only public addresses are
printed; secrets are written to the gitignored `.env` and nowhere else.

    uv run python scripts/testnet_setup.py
"""

from __future__ import annotations

import os
import subprocess
import sys

import httpx
from dotenv import dotenv_values, set_key
from stellar_sdk import Keypair

from orbittoll.config import REPO_ROOT, native_sac_id
from orbittoll.soroban import TESTNET_PASSPHRASE, explorer_contract_url

ENV_FILE = REPO_ROOT / ".env"
WASM = REPO_ROOT / "target" / "wasm32v1-none" / "release" / "receipt_escrow.wasm"
FRIENDBOT = "https://friendbot.stellar.org"
HORIZON = "https://horizon-testnet.stellar.org"


def ensure_env_file() -> dict[str, str | None]:
    if not ENV_FILE.exists():
        ENV_FILE.write_text((REPO_ROOT / ".env.example").read_text())
    return dotenv_values(ENV_FILE)


def ensure_key(values: dict[str, str | None], name: str) -> Keypair:
    secret = values.get(name)
    if not secret:
        keypair = Keypair.random()
        set_key(ENV_FILE, name, keypair.secret, quote_mode="never")
        return keypair
    return Keypair.from_secret(secret)


def fund(address: str) -> None:
    if httpx.get(f"{HORIZON}/accounts/{address}", timeout=20).status_code == 200:
        print(f"  {address} already funded")
        return
    response = httpx.get(FRIENDBOT, params={"addr": address}, timeout=60)
    response.raise_for_status()
    print(f"  {address} funded by Friendbot")


def deploy(payer: Keypair) -> str:
    if not WASM.exists():
        subprocess.run(["stellar", "contract", "build"], cwd=REPO_ROOT, check=True)
    env = {**os.environ, "STELLAR_ACCOUNT": payer.secret}
    result = subprocess.run(
        ["stellar", "contract", "deploy", "--wasm", str(WASM), "--network", "testnet"],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    contract_id = result.stdout.strip().splitlines()[-1]
    if not contract_id.startswith("C"):
        sys.exit(f"unexpected deploy output: {result.stdout}\n{result.stderr}")
    return contract_id


def main() -> None:
    values = ensure_env_file()
    payer = ensure_key(values, "ORBITTOLL_PAYER_SECRET")
    payee = ensure_key(values, "ORBITTOLL_PAYEE_SECRET")
    print("Funding Testnet accounts")
    fund(payer.public_key)
    fund(payee.public_key)

    token_id = native_sac_id(TESTNET_PASSPHRASE)
    set_key(ENV_FILE, "ORBITTOLL_TOKEN_ID", token_id, quote_mode="never")

    contract_id = values.get("ORBITTOLL_CONTRACT_ID") or ""
    if not contract_id or "--redeploy" in sys.argv:
        print("Deploying ReceiptEscrow to Stellar Testnet")
        contract_id = deploy(payer)
        set_key(ENV_FILE, "ORBITTOLL_CONTRACT_ID", contract_id, quote_mode="never")

    print(f"payer    {payer.public_key}")
    print(f"payee    {payee.public_key}")
    print(f"token    {token_id} (native XLM SAC)")
    print(f"contract {contract_id}")
    print(f"         {explorer_contract_url(contract_id)}")


if __name__ == "__main__":
    main()
