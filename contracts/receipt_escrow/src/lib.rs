#![no_std]
// `pay_and_lock` mirrors the x402 escrow fields one-to-one; the generated
// client and args types inherit its 8 parameters.
#![allow(clippy::too_many_arguments)]
//! OrbitToll `ReceiptEscrow`: a refundable escrow for x402 HTTP payments.
//!
//! A payer locks a SEP-41 token amount against a canonical request hash. The
//! payee can capture all or part of it only by presenting a receipt whose
//! SHA-256 preimage binds the lock, request, response, schema and an HTTP 200
//! status. If the payee never settles, anyone can return the full amount to the
//! payer once the expiry ledger has passed.

use soroban_sdk::{
    contract, contracterror, contractevent, contractimpl, contracttype, token, Address, Bytes,
    BytesN, Env,
};

/// Shortest allowed lock window, in ledgers past the current sequence.
pub const MIN_TTL_LEDGERS: u32 = 4;
/// Longest allowed lock window (about one hour at 5 s per ledger).
pub const MAX_TTL_LEDGERS: u32 = 720;
/// Persistent entries are bumped when their TTL drops below this.
pub const PERSISTENT_TTL_THRESHOLD: u32 = 17_280;
/// Persistent entries are bumped up to this TTL.
pub const PERSISTENT_TTL_BUMP: u32 = 34_560;

/// Domain separator that prefixes every receipt preimage.
pub const RECEIPT_DOMAIN: &[u8; 12] = b"orbittoll-v1";
/// Length of the canonical receipt preimage: 12 + 4 * 32 + 4.
pub const RECEIPT_PREIMAGE_LEN: u32 = 144;
/// The only HTTP status a receipt can settle with.
pub const STATUS_OK: u32 = 200;

#[contracttype]
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[repr(u32)]
pub enum Status {
    Locked = 0,
    Settled = 1,
    Refunded = 2,
}

#[contracttype]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Lock {
    pub payer: Address,
    pub payee: Address,
    pub token: Address,
    pub amount: i128,
    pub payout: i128,
    pub request_hash: BytesN<32>,
    pub schema_hash: BytesN<32>,
    pub expiry_ledger: u32,
    pub status: Status,
    pub response_hash: Option<BytesN<32>>,
    pub receipt_hash: Option<BytesN<32>>,
    pub settled_ledger: Option<u32>,
}

#[contracttype]
#[derive(Clone, Debug, Eq, PartialEq)]
pub enum DataKey {
    Lock(BytesN<32>),
}

#[contracterror]
#[derive(Clone, Copy, Debug, Eq, PartialEq, PartialOrd, Ord)]
#[repr(u32)]
pub enum EscrowError {
    AlreadyExists = 1,
    NotFound = 2,
    NotLocked = 3,
    Expired = 4,
    NotExpired = 5,
    BadAmount = 6,
    BadExpiry = 7,
    BadPayout = 8,
    BadStatusCode = 9,
    ReceiptMismatch = 10,
}

#[contractevent(topics = ["orbittoll", "lock"], data_format = "vec")]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct LockEvent {
    #[topic]
    pub lock_id: BytesN<32>,
    pub payer: Address,
    pub payee: Address,
    pub token: Address,
    pub amount: i128,
    pub expiry_ledger: u32,
}

#[contractevent(topics = ["orbittoll", "settle"], data_format = "vec")]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct SettleEvent {
    #[topic]
    pub lock_id: BytesN<32>,
    pub payout: i128,
    pub remainder: i128,
    pub receipt_hash: BytesN<32>,
    pub ledger: u32,
}

#[contractevent(topics = ["orbittoll", "refund"], data_format = "vec")]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct RefundEvent {
    #[topic]
    pub lock_id: BytesN<32>,
    pub payer: Address,
    pub amount: i128,
    pub ledger: u32,
}

/// Builds the 144-byte canonical receipt preimage.
///
/// `"orbittoll-v1" || lock_id || request_hash || response_hash || schema_hash || status_code_be`
pub fn receipt_preimage(
    env: &Env,
    lock_id: &BytesN<32>,
    request_hash: &BytesN<32>,
    response_hash: &BytesN<32>,
    schema_hash: &BytesN<32>,
    status_code: u32,
) -> Bytes {
    let mut preimage = Bytes::from_array(env, RECEIPT_DOMAIN);
    for part in [lock_id, request_hash, response_hash, schema_hash] {
        preimage.append(&Bytes::from(part));
    }
    preimage.extend_from_array(&status_code.to_be_bytes());
    preimage
}

fn load(env: &Env, key: &DataKey) -> Result<Lock, EscrowError> {
    env.storage()
        .persistent()
        .get(key)
        .ok_or(EscrowError::NotFound)
}

fn store(env: &Env, key: &DataKey, lock: &Lock) {
    let storage = env.storage().persistent();
    storage.set(key, lock);
    storage.extend_ttl(key, PERSISTENT_TTL_THRESHOLD, PERSISTENT_TTL_BUMP);
}

#[contract]
pub struct ReceiptEscrow;

#[contractimpl]
impl ReceiptEscrow {
    /// Moves `amount` of `token` from `payer` into escrow under `lock_id`.
    pub fn pay_and_lock(
        env: Env,
        lock_id: BytesN<32>,
        payer: Address,
        payee: Address,
        token: Address,
        amount: i128,
        request_hash: BytesN<32>,
        schema_hash: BytesN<32>,
        expiry_ledger: u32,
    ) -> Result<(), EscrowError> {
        payer.require_auth();
        if amount <= 0 {
            return Err(EscrowError::BadAmount);
        }
        let key = DataKey::Lock(lock_id.clone());
        if env.storage().persistent().has(&key) {
            return Err(EscrowError::AlreadyExists);
        }
        let seq = env.ledger().sequence();
        let earliest = seq.saturating_add(MIN_TTL_LEDGERS);
        let latest = seq.saturating_add(MAX_TTL_LEDGERS);
        if expiry_ledger < earliest || expiry_ledger > latest {
            return Err(EscrowError::BadExpiry);
        }

        let escrow = env.current_contract_address();
        token::Client::new(&env, &token).transfer(&payer, escrow, &amount);

        let lock = Lock {
            payer: payer.clone(),
            payee: payee.clone(),
            token: token.clone(),
            amount,
            payout: 0,
            request_hash,
            schema_hash,
            expiry_ledger,
            status: Status::Locked,
            response_hash: None,
            receipt_hash: None,
            settled_ledger: None,
        };
        store(&env, &key, &lock);

        LockEvent {
            lock_id,
            payer,
            payee,
            token,
            amount,
            expiry_ledger,
        }
        .publish(&env);
        Ok(())
    }

    /// Captures `payout` for the payee against a valid receipt and returns the
    /// remainder of the lock to the payer in the same transaction.
    pub fn settle_with_receipt(
        env: Env,
        lock_id: BytesN<32>,
        payout: i128,
        response_hash: BytesN<32>,
        status_code: u32,
        receipt_hash: BytesN<32>,
    ) -> Result<(), EscrowError> {
        let key = DataKey::Lock(lock_id.clone());
        let mut lock = load(&env, &key)?;
        lock.payee.require_auth();

        if lock.status != Status::Locked {
            return Err(EscrowError::NotLocked);
        }
        let seq = env.ledger().sequence();
        if seq > lock.expiry_ledger {
            return Err(EscrowError::Expired);
        }
        if payout <= 0 || payout > lock.amount {
            return Err(EscrowError::BadPayout);
        }
        if status_code != STATUS_OK {
            return Err(EscrowError::BadStatusCode);
        }
        let preimage = receipt_preimage(
            &env,
            &lock_id,
            &lock.request_hash,
            &response_hash,
            &lock.schema_hash,
            status_code,
        );
        let computed: BytesN<32> = env.crypto().sha256(&preimage).into();
        if computed != receipt_hash {
            return Err(EscrowError::ReceiptMismatch);
        }

        // Effects before interactions: the lock is closed before any transfer.
        let remainder = lock.amount - payout;
        lock.status = Status::Settled;
        lock.payout = payout;
        lock.response_hash = Some(response_hash);
        lock.receipt_hash = Some(receipt_hash.clone());
        lock.settled_ledger = Some(seq);
        store(&env, &key, &lock);

        let token = token::Client::new(&env, &lock.token);
        let escrow = env.current_contract_address();
        token.transfer(&escrow, &lock.payee, &payout);
        if remainder > 0 {
            token.transfer(&escrow, &lock.payer, &remainder);
        }

        SettleEvent {
            lock_id,
            payout,
            remainder,
            receipt_hash,
            ledger: seq,
        }
        .publish(&env);
        Ok(())
    }

    /// Returns the full locked amount to the payer after expiry. Anyone may call it.
    pub fn refund_expired(env: Env, lock_id: BytesN<32>) -> Result<(), EscrowError> {
        let key = DataKey::Lock(lock_id.clone());
        let mut lock = load(&env, &key)?;
        if lock.status != Status::Locked {
            return Err(EscrowError::NotLocked);
        }
        let seq = env.ledger().sequence();
        if seq <= lock.expiry_ledger {
            return Err(EscrowError::NotExpired);
        }

        lock.status = Status::Refunded;
        store(&env, &key, &lock);

        token::Client::new(&env, &lock.token).transfer(
            &env.current_contract_address(),
            &lock.payer,
            &lock.amount,
        );

        RefundEvent {
            lock_id,
            payer: lock.payer,
            amount: lock.amount,
            ledger: seq,
        }
        .publish(&env);
        Ok(())
    }

    /// Read-only view of a lock.
    pub fn get_lock(env: Env, lock_id: BytesN<32>) -> Option<Lock> {
        env.storage().persistent().get(&DataKey::Lock(lock_id))
    }
}

#[cfg(test)]
mod test;
