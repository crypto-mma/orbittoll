"""Escrow backends: a deterministic in-memory twin and a live Soroban RPC client.

Both implement `EscrowBackend` with the same state machine, error codes and
ledger-window semantics as `contracts/receipt_escrow/src/lib.rs`.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass, replace
from enum import IntEnum
from typing import Any, Protocol

from stellar_sdk import Keypair, SorobanServer, TransactionBuilder, TransactionEnvelope, scval
from stellar_sdk import xdr as stellar_xdr
from stellar_sdk.soroban_rpc import GetTransactionStatus, SendTransactionStatus

from orbittoll.protocol import receipt_hash as receipt_hash_of

MIN_TTL_LEDGERS = 4
MAX_TTL_LEDGERS = 720
STATUS_OK = 200

TESTNET_RPC_URL = "https://soroban-testnet.stellar.org"
TESTNET_PASSPHRASE = "Test SDF Network ; September 2015"
EXPLORER = "https://stellar.expert/explorer/testnet"


class LockStatus(IntEnum):
    LOCKED = 0
    SETTLED = 1
    REFUNDED = 2


class EscrowErrorCode(IntEnum):
    ALREADY_EXISTS = 1
    NOT_FOUND = 2
    NOT_LOCKED = 3
    EXPIRED = 4
    NOT_EXPIRED = 5
    BAD_AMOUNT = 6
    BAD_EXPIRY = 7
    BAD_PAYOUT = 8
    BAD_STATUS_CODE = 9
    RECEIPT_MISMATCH = 10


class EscrowError(Exception):
    """A contract-level rejection, carrying the same code as `EscrowError` in Rust."""

    def __init__(self, code: EscrowErrorCode) -> None:
        super().__init__(code.name)
        self.code = code


class BackendError(RuntimeError):
    """Transport or submission failure unrelated to contract rules."""


@dataclass(frozen=True)
class LockRecord:
    payer: str
    payee: str
    token: str
    amount: int
    payout: int
    request_hash: bytes
    schema_hash: bytes
    expiry_ledger: int
    status: LockStatus
    response_hash: bytes | None = None
    receipt_hash: bytes | None = None
    settled_ledger: int | None = None


class Signer:
    """Holds a Stellar secret key and never exposes it, not even in `repr`."""

    __slots__ = ("_keypair",)

    def __init__(self, secret: str) -> None:
        self._keypair = Keypair.from_secret(secret)

    @classmethod
    def random(cls) -> Signer:
        return cls(Keypair.random().secret)

    @property
    def address(self) -> str:
        return str(self._keypair.public_key)

    def sign(self, envelope: TransactionEnvelope) -> None:
        envelope.sign(self._keypair)

    def __repr__(self) -> str:
        return f"Signer({self.address})"


class EscrowBackend(Protocol):
    contract_id: str
    simulated: bool

    def latest_ledger(self) -> int: ...

    def wait_until_ledger(self, target: int, timeout_s: float = 120.0) -> int: ...

    def pay_and_lock(
        self,
        payer: Signer,
        lock_id: bytes,
        payee: str,
        token: str,
        amount: int,
        request_hash: bytes,
        schema_hash: bytes,
        expiry_ledger: int,
    ) -> str: ...

    def settle_with_receipt(
        self,
        payee: Signer,
        lock_id: bytes,
        payout: int,
        response_hash: bytes,
        status_code: int,
        receipt_hash: bytes,
    ) -> str: ...

    def refund_expired(self, caller: Signer, lock_id: bytes) -> str: ...

    def get_lock(self, lock_id: bytes) -> LockRecord | None: ...


def explorer_tx_url(tx_hash: str) -> str:
    return f"{EXPLORER}/tx/{tx_hash}"


def explorer_contract_url(contract_id: str) -> str:
    return f"{EXPLORER}/contract/{contract_id}"


class InMemoryEscrowBackend:
    """Deterministic twin of `ReceiptEscrow` with its own token ledger.

    Each write runs at the current ledger and then advances it by one, the way
    consecutive transactions land in consecutive ledgers on a real network.
    """

    simulated = True

    def __init__(self, contract_id: str = "SIMULATED-RECEIPT-ESCROW", start_ledger: int = 1_000):
        self.contract_id = contract_id
        self._ledger = start_ledger
        self._locks: dict[bytes, LockRecord] = {}
        self._balances: dict[tuple[str, str], int] = {}
        self._tx_count = 0
        self._mutex = threading.Lock()

    # Test and bench helpers -------------------------------------------------

    def mint(self, token: str, address: str, amount: int) -> None:
        with self._mutex:
            self._credit(token, address, amount)

    def balance(self, token: str, address: str) -> int:
        return self._balances.get((token, address), 0)

    def escrow_balance(self, token: str) -> int:
        return self.balance(token, self.contract_id)

    def set_ledger(self, sequence: int) -> None:
        self._ledger = sequence

    def advance(self, ledgers: int = 1) -> int:
        self._ledger += ledgers
        return self._ledger

    def locks(self) -> dict[bytes, LockRecord]:
        return dict(self._locks)

    # EscrowBackend ----------------------------------------------------------

    def latest_ledger(self) -> int:
        return self._ledger

    def wait_until_ledger(self, target: int, timeout_s: float = 120.0) -> int:
        if self._ledger < target:
            self._ledger = target
        return self._ledger

    def pay_and_lock(
        self,
        payer: Signer,
        lock_id: bytes,
        payee: str,
        token: str,
        amount: int,
        request_hash: bytes,
        schema_hash: bytes,
        expiry_ledger: int,
    ) -> str:
        with self._mutex:
            seq = self._ledger
            if amount <= 0:
                raise EscrowError(EscrowErrorCode.BAD_AMOUNT)
            if lock_id in self._locks:
                raise EscrowError(EscrowErrorCode.ALREADY_EXISTS)
            if not seq + MIN_TTL_LEDGERS <= expiry_ledger <= seq + MAX_TTL_LEDGERS:
                raise EscrowError(EscrowErrorCode.BAD_EXPIRY)
            self.transfer(token, payer.address, self.contract_id, amount)
            self._locks[lock_id] = LockRecord(
                payer=payer.address,
                payee=payee,
                token=token,
                amount=amount,
                payout=0,
                request_hash=request_hash,
                schema_hash=schema_hash,
                expiry_ledger=expiry_ledger,
                status=LockStatus.LOCKED,
            )
            return self._commit("pay_and_lock", lock_id)

    def settle_with_receipt(
        self,
        payee: Signer,
        lock_id: bytes,
        payout: int,
        response_hash: bytes,
        status_code: int,
        receipt_hash: bytes,
    ) -> str:
        with self._mutex:
            lock = self._load(lock_id)
            if payee.address != lock.payee:
                raise BackendError("authorization failed: settle must be signed by the payee")
            seq = self._ledger
            if lock.status is not LockStatus.LOCKED:
                raise EscrowError(EscrowErrorCode.NOT_LOCKED)
            if seq > lock.expiry_ledger:
                raise EscrowError(EscrowErrorCode.EXPIRED)
            if not 0 < payout <= lock.amount:
                raise EscrowError(EscrowErrorCode.BAD_PAYOUT)
            if status_code != STATUS_OK:
                raise EscrowError(EscrowErrorCode.BAD_STATUS_CODE)
            expected = receipt_hash_of(
                lock_id, lock.request_hash, response_hash, lock.schema_hash, status_code
            )
            if expected != receipt_hash:
                raise EscrowError(EscrowErrorCode.RECEIPT_MISMATCH)
            self._locks[lock_id] = replace(
                lock,
                status=LockStatus.SETTLED,
                payout=payout,
                response_hash=response_hash,
                receipt_hash=receipt_hash,
                settled_ledger=seq,
            )
            self.transfer(lock.token, self.contract_id, lock.payee, payout)
            remainder = lock.amount - payout
            if remainder > 0:
                self.transfer(lock.token, self.contract_id, lock.payer, remainder)
            return self._commit("settle_with_receipt", lock_id)

    def refund_expired(self, caller: Signer, lock_id: bytes) -> str:
        with self._mutex:
            lock = self._load(lock_id)
            if lock.status is not LockStatus.LOCKED:
                raise EscrowError(EscrowErrorCode.NOT_LOCKED)
            if self._ledger <= lock.expiry_ledger:
                raise EscrowError(EscrowErrorCode.NOT_EXPIRED)
            self._locks[lock_id] = replace(lock, status=LockStatus.REFUNDED)
            self.transfer(lock.token, self.contract_id, lock.payer, lock.amount)
            return self._commit("refund_expired", lock_id)

    def get_lock(self, lock_id: bytes) -> LockRecord | None:
        return self._locks.get(lock_id)

    # Internals --------------------------------------------------------------

    def _load(self, lock_id: bytes) -> LockRecord:
        lock = self._locks.get(lock_id)
        if lock is None:
            raise EscrowError(EscrowErrorCode.NOT_FOUND)
        return lock

    def _credit(self, token: str, address: str, amount: int) -> None:
        key = (token, address)
        self._balances[key] = self._balances.get(key, 0) + amount

    def transfer(self, token: str, source: str, dest: str, amount: int) -> None:
        if self.balance(token, source) < amount:
            raise BackendError(f"insufficient balance for {source}")
        self._credit(token, source, -amount)
        self._credit(token, dest, amount)

    def _commit(self, op: str, lock_id: bytes) -> str:
        self._tx_count += 1
        seed = f"{op}|{lock_id.hex()}|{self._ledger}|{self._tx_count}".encode()
        self._ledger += 1
        return hashlib.sha256(seed).hexdigest()


_CONTRACT_ERROR = re.compile(r"Error\(Contract, #(\d+)\)")


def _raise_contract_error(message: str) -> None:
    match = _CONTRACT_ERROR.search(message)
    if match:
        raise EscrowError(EscrowErrorCode(int(match.group(1))))
    raise BackendError(message)


def _decode_lock(value: stellar_xdr.SCVal) -> LockRecord | None:
    native: Any = scval.to_native(value)
    if native is None:
        return None
    fields = {str(k): v for k, v in native.items()}

    def opt_bytes(key: str) -> bytes | None:
        raw = fields.get(key)
        return bytes(raw) if raw is not None else None

    return LockRecord(
        payer=str(fields["payer"].address),
        payee=str(fields["payee"].address),
        token=str(fields["token"].address),
        amount=int(fields["amount"]),
        payout=int(fields["payout"]),
        request_hash=bytes(fields["request_hash"]),
        schema_hash=bytes(fields["schema_hash"]),
        expiry_ledger=int(fields["expiry_ledger"]),
        status=LockStatus(int(fields["status"])),
        response_hash=opt_bytes("response_hash"),
        receipt_hash=opt_bytes("receipt_hash"),
        settled_ledger=(
            int(fields["settled_ledger"]) if fields.get("settled_ledger") is not None else None
        ),
    )


class StellarTestnetBackend:
    """Live `ReceiptEscrow` client over Soroban RPC (simulate, sign, send, poll)."""

    simulated = False

    def __init__(
        self,
        contract_id: str,
        reader_address: str,
        rpc_url: str = TESTNET_RPC_URL,
        network_passphrase: str = TESTNET_PASSPHRASE,
        base_fee: int = 100,
        poll_timeout_s: float = 60.0,
    ) -> None:
        self.contract_id = contract_id
        self.reader_address = reader_address
        self.network_passphrase = network_passphrase
        self.base_fee = base_fee
        self.poll_timeout_s = poll_timeout_s
        self.server = SorobanServer(rpc_url)

    def latest_ledger(self) -> int:
        return int(self.server.get_latest_ledger().sequence)

    def wait_until_ledger(self, target: int, timeout_s: float = 120.0) -> int:
        deadline = time.monotonic() + timeout_s
        while True:
            current = self.latest_ledger()
            if current >= target:
                return current
            if time.monotonic() > deadline:
                raise BackendError(f"ledger {target} not reached within {timeout_s}s")
            time.sleep(2.0)

    def pay_and_lock(
        self,
        payer: Signer,
        lock_id: bytes,
        payee: str,
        token: str,
        amount: int,
        request_hash: bytes,
        schema_hash: bytes,
        expiry_ledger: int,
    ) -> str:
        return self._invoke(
            payer,
            "pay_and_lock",
            [
                scval.to_bytes(lock_id),
                scval.to_address(payer.address),
                scval.to_address(payee),
                scval.to_address(token),
                scval.to_int128(amount),
                scval.to_bytes(request_hash),
                scval.to_bytes(schema_hash),
                scval.to_uint32(expiry_ledger),
            ],
        )

    def settle_with_receipt(
        self,
        payee: Signer,
        lock_id: bytes,
        payout: int,
        response_hash: bytes,
        status_code: int,
        receipt_hash: bytes,
    ) -> str:
        return self._invoke(
            payee,
            "settle_with_receipt",
            [
                scval.to_bytes(lock_id),
                scval.to_int128(payout),
                scval.to_bytes(response_hash),
                scval.to_uint32(status_code),
                scval.to_bytes(receipt_hash),
            ],
        )

    def refund_expired(self, caller: Signer, lock_id: bytes) -> str:
        return self._invoke(caller, "refund_expired", [scval.to_bytes(lock_id)])

    def get_lock(self, lock_id: bytes) -> LockRecord | None:
        source = self.server.load_account(self.reader_address)
        tx = (
            TransactionBuilder(source, self.network_passphrase, self.base_fee)
            .append_invoke_contract_function_op(
                self.contract_id, "get_lock", [scval.to_bytes(lock_id)]
            )
            .set_timeout(30)
            .build()
        )
        sim = self.server.simulate_transaction(tx)
        if sim.error:
            _raise_contract_error(sim.error)
        if not sim.results or sim.results[0].xdr is None:
            raise BackendError("get_lock simulation returned no result")
        return _decode_lock(stellar_xdr.SCVal.from_xdr(sim.results[0].xdr))

    def _invoke(self, signer: Signer, function: str, args: list[stellar_xdr.SCVal]) -> str:
        source = self.server.load_account(signer.address)
        tx = (
            TransactionBuilder(source, self.network_passphrase, self.base_fee)
            .append_invoke_contract_function_op(self.contract_id, function, args)
            .set_timeout(60)
            .build()
        )
        sim = self.server.simulate_transaction(tx)
        if sim.error:
            _raise_contract_error(sim.error)
        prepared = self.server.prepare_transaction(tx, sim)
        signer.sign(prepared)
        sent = self.server.send_transaction(prepared)
        if sent.status != SendTransactionStatus.PENDING:
            raise BackendError(f"{function} rejected by RPC: {sent.status} {sent.error_result_xdr}")
        return self._await(sent.hash, function)

    def _await(self, tx_hash: str, function: str) -> str:
        deadline = time.monotonic() + self.poll_timeout_s
        while time.monotonic() < deadline:
            result = self.server.get_transaction(tx_hash)
            if result.status == GetTransactionStatus.SUCCESS:
                return tx_hash
            if result.status == GetTransactionStatus.FAILED:
                raise BackendError(f"{function} failed on-chain: {tx_hash}")
            time.sleep(1.0)
        raise BackendError(f"{function} not confirmed within {self.poll_timeout_s}s: {tx_hash}")
