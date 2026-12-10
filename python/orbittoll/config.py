"""Environment-driven settings. Secrets stay in `.env`, which is never committed."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv
from stellar_sdk import Asset

from orbittoll.soroban import TESTNET_PASSPHRASE, TESTNET_RPC_URL

REPO_ROOT = Path(__file__).resolve().parents[2]


def native_sac_id(network_passphrase: str = TESTNET_PASSPHRASE) -> str:
    """Contract address of the native XLM Stellar Asset Contract on a network."""
    return str(Asset.native().contract_id(network_passphrase))


@dataclass(frozen=True)
class Settings:
    backend: str = "memory"
    rpc_url: str = TESTNET_RPC_URL
    network_passphrase: str = TESTNET_PASSPHRASE
    contract_id: str = ""
    token_id: str = ""
    payer_secret: str = field(default="", repr=False)
    payee_secret: str = field(default="", repr=False)
    price_stroops: int = 1_000_000
    expiry_ledgers: int = 8
    safety_margin_ledgers: int = 2
    timeout_s: float = 5.0
    db_path: str = ":memory:"

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Settings:
        load_dotenv(env_file or REPO_ROOT / ".env", override=False)
        passphrase = os.getenv("ORBITTOLL_NETWORK_PASSPHRASE") or TESTNET_PASSPHRASE
        return cls(
            backend=os.getenv("ORBITTOLL_BACKEND", "memory"),
            rpc_url=os.getenv("ORBITTOLL_RPC_URL") or TESTNET_RPC_URL,
            network_passphrase=passphrase,
            contract_id=os.getenv("ORBITTOLL_CONTRACT_ID", ""),
            token_id=os.getenv("ORBITTOLL_TOKEN_ID") or native_sac_id(passphrase),
            payer_secret=os.getenv("ORBITTOLL_PAYER_SECRET", ""),
            payee_secret=os.getenv("ORBITTOLL_PAYEE_SECRET", ""),
            price_stroops=int(os.getenv("ORBITTOLL_PRICE_STROOPS", "1000000")),
            expiry_ledgers=int(os.getenv("ORBITTOLL_EXPIRY_LEDGERS", "8")),
            timeout_s=float(os.getenv("ORBITTOLL_TIMEOUT_S", "5.0")),
            db_path=os.getenv("ORBITTOLL_DB_PATH", ":memory:"),
        )
