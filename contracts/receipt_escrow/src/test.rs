extern crate std;

use super::*;
use soroban_sdk::testutils::storage::Persistent as _;
use soroban_sdk::testutils::{Address as _, Events as _, Ledger as _};
use soroban_sdk::token::{StellarAssetClient, TokenClient};
use soroban_sdk::Event as _;

const START_SEQ: u32 = 1_000;
const MINT: i128 = 10_000;
const AMOUNT: i128 = 100;
const WINDOW: u32 = 8;

/// Shared cross-language vector, also asserted in `tests/test_protocol.py`.
const VECTOR_RECEIPT_HEX: &str = "35d62e0a111c5de8e2e91b276e0abd4bcf492c9067b340492fd796e95295a583";

struct Setup {
    env: Env,
    contract: Address,
    client: ReceiptEscrowClient<'static>,
    token: TokenClient<'static>,
    payer: Address,
    payee: Address,
}

fn setup() -> Setup {
    let env = Env::default();
    env.mock_all_auths();
    env.ledger().set_sequence_number(START_SEQ);

    let admin = Address::generate(&env);
    let sac = env.register_stellar_asset_contract_v2(admin);
    let payer = Address::generate(&env);
    let payee = Address::generate(&env);
    StellarAssetClient::new(&env, &sac.address()).mint(&payer, &MINT);

    let contract = env.register(ReceiptEscrow, ());
    let client = ReceiptEscrowClient::new(&env, &contract);
    let token = TokenClient::new(&env, &sac.address());
    Setup {
        env,
        contract,
        client,
        token,
        payer,
        payee,
    }
}

fn h(env: &Env, byte: u8) -> BytesN<32> {
    BytesN::from_array(env, &[byte; 32])
}

fn lock_id(env: &Env, n: u8) -> BytesN<32> {
    h(env, 0xA0 ^ n)
}

fn request_hash(env: &Env) -> BytesN<32> {
    h(env, 0x22)
}

fn schema_hash(env: &Env) -> BytesN<32> {
    h(env, 0x44)
}

fn response_hash(env: &Env) -> BytesN<32> {
    h(env, 0x33)
}

fn receipt_for(env: &Env, id: &BytesN<32>, response: &BytesN<32>, status: u32) -> BytesN<32> {
    let preimage = receipt_preimage(
        env,
        id,
        &request_hash(env),
        response,
        &schema_hash(env),
        status,
    );
    env.crypto().sha256(&preimage).into()
}

impl Setup {
    fn lock(&self, id: &BytesN<32>, amount: i128, expiry: u32) {
        self.client.pay_and_lock(
            id,
            &self.payer,
            &self.payee,
            &self.token.address,
            &amount,
            &request_hash(&self.env),
            &schema_hash(&self.env),
            &expiry,
        );
    }

    fn try_lock(&self, id: &BytesN<32>, amount: i128, expiry: u32) -> Result<(), EscrowError> {
        self.client
            .try_pay_and_lock(
                id,
                &self.payer,
                &self.payee,
                &self.token.address,
                &amount,
                &request_hash(&self.env),
                &schema_hash(&self.env),
                &expiry,
            )
            .map(|ok| ok.unwrap())
            .map_err(|err| err.unwrap())
    }

    fn try_settle(&self, id: &BytesN<32>, payout: i128) -> Result<(), EscrowError> {
        let response = response_hash(&self.env);
        let receipt = receipt_for(&self.env, id, &response, STATUS_OK);
        self.client
            .try_settle_with_receipt(id, &payout, &response, &STATUS_OK, &receipt)
            .map(|ok| ok.unwrap())
            .map_err(|err| err.unwrap())
    }

    fn try_refund(&self, id: &BytesN<32>) -> Result<(), EscrowError> {
        self.client
            .try_refund_expired(id)
            .map(|ok| ok.unwrap())
            .map_err(|err| err.unwrap())
    }

    fn expiry(&self) -> u32 {
        self.env.ledger().sequence() + WINDOW
    }

    fn set_seq(&self, seq: u32) {
        self.env.ledger().set_sequence_number(seq);
    }

    fn lock_ttl(&self, id: &BytesN<32>) -> u32 {
        self.env.as_contract(&self.contract, || {
            self.env
                .storage()
                .persistent()
                .get_ttl(&DataKey::Lock(id.clone()))
        })
    }

    fn escrow_balance(&self) -> i128 {
        self.token.balance(&self.contract)
    }
}

fn decode_hex(hex: &str) -> [u8; 32] {
    let mut out = [0u8; 32];
    for (i, byte) in out.iter_mut().enumerate() {
        *byte = u8::from_str_radix(&hex[i * 2..i * 2 + 2], 16).unwrap();
    }
    out
}

#[test]
fn receipt_preimage_matches_cross_language_vector() {
    let env = Env::default();
    let preimage = receipt_preimage(
        &env,
        &h(&env, 0x11),
        &h(&env, 0x22),
        &h(&env, 0x33),
        &h(&env, 0x44),
        STATUS_OK,
    );
    assert_eq!(preimage.len(), RECEIPT_PREIMAGE_LEN);
    assert_eq!(
        preimage.slice(0..12),
        Bytes::from_array(&env, RECEIPT_DOMAIN)
    );
    assert_eq!(
        preimage.slice(140..144),
        Bytes::from_array(&env, &[0, 0, 0, 200])
    );
    let digest: BytesN<32> = env.crypto().sha256(&preimage).into();
    assert_eq!(
        digest,
        BytesN::from_array(&env, &decode_hex(VECTOR_RECEIPT_HEX))
    );
}

#[test]
fn happy_path_settles_full_amount_and_stores_receipt() {
    let s = setup();
    let id = lock_id(&s.env, 1);
    let expiry = s.expiry();
    s.lock(&id, AMOUNT, expiry);
    assert_eq!(
        s.env.events().all().filter_by_contract(&s.contract),
        std::vec![LockEvent {
            lock_id: id.clone(),
            payer: s.payer.clone(),
            payee: s.payee.clone(),
            token: s.token.address.clone(),
            amount: AMOUNT,
            expiry_ledger: expiry,
        }
        .to_xdr(&s.env, &s.contract)]
    );
    assert_eq!(s.escrow_balance(), AMOUNT);
    assert_eq!(s.token.balance(&s.payer), MINT - AMOUNT);

    let locked = s.client.get_lock(&id).unwrap();
    assert_eq!(locked.status, Status::Locked);
    assert_eq!(locked.payout, 0);
    assert_eq!(locked.receipt_hash, None);

    s.set_seq(START_SEQ + 3);
    let response = response_hash(&s.env);
    let receipt = receipt_for(&s.env, &id, &response, STATUS_OK);
    s.client
        .settle_with_receipt(&id, &AMOUNT, &response, &STATUS_OK, &receipt);
    assert_eq!(
        s.env.events().all().filter_by_contract(&s.contract),
        std::vec![SettleEvent {
            lock_id: id.clone(),
            payout: AMOUNT,
            remainder: 0,
            receipt_hash: receipt.clone(),
            ledger: START_SEQ + 3,
        }
        .to_xdr(&s.env, &s.contract)]
    );

    let settled = s.client.get_lock(&id).unwrap();
    assert_eq!(settled.status, Status::Settled);
    assert_eq!(settled.payout, AMOUNT);
    assert_eq!(settled.response_hash, Some(response));
    assert_eq!(settled.receipt_hash, Some(receipt));
    assert_eq!(settled.settled_ledger, Some(START_SEQ + 3));
    assert_eq!(s.token.balance(&s.payee), AMOUNT);
    assert_eq!(s.token.balance(&s.payer), MINT - AMOUNT);
    assert_eq!(s.escrow_balance(), 0);
}

#[test]
fn partial_capture_refunds_remainder_in_same_call() {
    let s = setup();
    let id = lock_id(&s.env, 2);
    s.lock(&id, AMOUNT, s.expiry());
    s.try_settle(&id, 70).unwrap();
    let events = s.env.events().all().filter_by_contract(&s.contract);
    let receipt = receipt_for(&s.env, &id, &response_hash(&s.env), STATUS_OK);
    assert_eq!(
        events,
        std::vec![SettleEvent {
            lock_id: id.clone(),
            payout: 70,
            remainder: 30,
            receipt_hash: receipt,
            ledger: START_SEQ,
        }
        .to_xdr(&s.env, &s.contract)]
    );
    assert_eq!(s.token.balance(&s.payee), 70);
    assert_eq!(s.token.balance(&s.payer), MINT - 70);
    assert_eq!(s.escrow_balance(), 0);
    assert_eq!(s.client.get_lock(&id).unwrap().payout, 70);
}

#[test]
fn refund_after_expiry_is_permissionless_and_returns_everything() {
    let s = setup();
    let id = lock_id(&s.env, 3);
    let expiry = s.expiry();
    s.lock(&id, AMOUNT, expiry);

    // Drop every mocked authorization: the crank must succeed with none.
    s.env.set_auths(&[]);
    s.set_seq(expiry + 1);
    s.client.refund_expired(&id);
    assert!(s.env.auths().is_empty());
    assert_eq!(
        s.env.events().all().filter_by_contract(&s.contract),
        std::vec![RefundEvent {
            lock_id: id.clone(),
            payer: s.payer.clone(),
            amount: AMOUNT,
            ledger: expiry + 1,
        }
        .to_xdr(&s.env, &s.contract)]
    );

    let refunded = s.client.get_lock(&id).unwrap();
    assert_eq!(refunded.status, Status::Refunded);
    assert_eq!(refunded.payout, 0);
    assert_eq!(s.token.balance(&s.payer), MINT);
    assert_eq!(s.token.balance(&s.payee), 0);
    assert_eq!(s.escrow_balance(), 0);
}

#[test]
fn settle_allowed_at_expiry_ledger() {
    let s = setup();
    let id = lock_id(&s.env, 4);
    let expiry = s.expiry();
    s.lock(&id, AMOUNT, expiry);
    s.set_seq(expiry);
    assert_eq!(s.try_settle(&id, AMOUNT), Ok(()));
}

#[test]
fn settle_rejected_one_ledger_past_expiry() {
    let s = setup();
    let id = lock_id(&s.env, 5);
    let expiry = s.expiry();
    s.lock(&id, AMOUNT, expiry);
    s.set_seq(expiry + 1);
    assert_eq!(s.try_settle(&id, AMOUNT), Err(EscrowError::Expired));
    assert_eq!(s.escrow_balance(), AMOUNT);
}

#[test]
fn refund_rejected_at_expiry_ledger() {
    let s = setup();
    let id = lock_id(&s.env, 6);
    let expiry = s.expiry();
    s.lock(&id, AMOUNT, expiry);
    s.set_seq(expiry);
    assert_eq!(s.try_refund(&id), Err(EscrowError::NotExpired));
    s.set_seq(expiry + 1);
    assert_eq!(s.try_refund(&id), Ok(()));
}

#[test]
fn adversarial_replayed_lock_id_rejected() {
    let s = setup();
    let id = lock_id(&s.env, 7);
    s.lock(&id, AMOUNT, s.expiry());
    assert_eq!(
        s.try_lock(&id, AMOUNT, s.expiry()),
        Err(EscrowError::AlreadyExists)
    );
    assert_eq!(s.escrow_balance(), AMOUNT);
    assert_eq!(s.token.balance(&s.payer), MINT - AMOUNT);
}

#[test]
fn adversarial_settle_after_refund_and_double_settle_rejected() {
    let s = setup();
    let settled = lock_id(&s.env, 8);
    s.lock(&settled, AMOUNT, s.expiry());
    s.try_settle(&settled, AMOUNT).unwrap();
    assert_eq!(s.try_settle(&settled, AMOUNT), Err(EscrowError::NotLocked));

    let refunded = lock_id(&s.env, 9);
    let expiry = s.expiry();
    s.lock(&refunded, AMOUNT, expiry);
    s.set_seq(expiry + 1);
    s.try_refund(&refunded).unwrap();
    s.set_seq(expiry);
    assert_eq!(s.try_settle(&refunded, AMOUNT), Err(EscrowError::NotLocked));
}

#[test]
fn adversarial_double_refund_and_refund_after_settle_rejected() {
    let s = setup();
    let id = lock_id(&s.env, 10);
    let expiry = s.expiry();
    s.lock(&id, AMOUNT, expiry);
    s.set_seq(expiry + 1);
    s.try_refund(&id).unwrap();
    assert_eq!(s.try_refund(&id), Err(EscrowError::NotLocked));
    assert_eq!(s.token.balance(&s.payer), MINT);

    let settled = lock_id(&s.env, 11);
    let expiry = s.expiry();
    s.lock(&settled, AMOUNT, expiry);
    s.try_settle(&settled, AMOUNT).unwrap();
    s.set_seq(expiry + 1);
    assert_eq!(s.try_refund(&settled), Err(EscrowError::NotLocked));
}

#[test]
fn wrong_receipt_hash_rejected() {
    let s = setup();
    let id = lock_id(&s.env, 12);
    s.lock(&id, AMOUNT, s.expiry());
    let response = response_hash(&s.env);

    let forged = h(&s.env, 0xEE);
    let result = s
        .client
        .try_settle_with_receipt(&id, &AMOUNT, &response, &STATUS_OK, &forged);
    assert_eq!(result, Err(Ok(EscrowError::ReceiptMismatch)));

    // A valid receipt for a different response cannot settle this response.
    let other = receipt_for(&s.env, &id, &h(&s.env, 0x34), STATUS_OK);
    let result = s
        .client
        .try_settle_with_receipt(&id, &AMOUNT, &response, &STATUS_OK, &other);
    assert_eq!(result, Err(Ok(EscrowError::ReceiptMismatch)));

    // A receipt minted for another lock id cannot be replayed here.
    let foreign = receipt_for(&s.env, &lock_id(&s.env, 99), &response, STATUS_OK);
    let result = s
        .client
        .try_settle_with_receipt(&id, &AMOUNT, &response, &STATUS_OK, &foreign);
    assert_eq!(result, Err(Ok(EscrowError::ReceiptMismatch)));
    assert_eq!(s.client.get_lock(&id).unwrap().status, Status::Locked);
}

#[test]
fn non_200_status_code_rejected() {
    let s = setup();
    let id = lock_id(&s.env, 13);
    s.lock(&id, AMOUNT, s.expiry());
    let response = response_hash(&s.env);
    for status in [201u32, 404, 500, 502] {
        let receipt = receipt_for(&s.env, &id, &response, status);
        let result = s
            .client
            .try_settle_with_receipt(&id, &AMOUNT, &response, &status, &receipt);
        assert_eq!(result, Err(Ok(EscrowError::BadStatusCode)));
    }
}

#[test]
fn settle_requires_payee_auth() {
    let s = setup();
    let id = lock_id(&s.env, 14);
    s.lock(&id, AMOUNT, s.expiry());

    s.try_settle(&id, AMOUNT).unwrap();
    let auths = s.env.auths();
    assert_eq!(auths.len(), 1);
    assert_eq!(auths[0].0, s.payee);

    let id = lock_id(&s.env, 15);
    s.lock(&id, AMOUNT, s.expiry());
    s.env.set_auths(&[]);
    let response = response_hash(&s.env);
    let receipt = receipt_for(&s.env, &id, &response, STATUS_OK);
    let result = s
        .client
        .try_settle_with_receipt(&id, &AMOUNT, &response, &STATUS_OK, &receipt);
    assert!(result.is_err());
    assert_eq!(s.client.get_lock(&id).unwrap().status, Status::Locked);
}

#[test]
fn pay_and_lock_requires_payer_auth() {
    let s = setup();
    let id = lock_id(&s.env, 16);
    s.lock(&id, AMOUNT, s.expiry());
    let auths = s.env.auths();
    assert_eq!(auths.len(), 1);
    assert_eq!(auths[0].0, s.payer);

    s.env.set_auths(&[]);
    let result = s.client.try_pay_and_lock(
        &lock_id(&s.env, 17),
        &s.payer,
        &s.payee,
        &s.token.address,
        &AMOUNT,
        &request_hash(&s.env),
        &schema_hash(&s.env),
        &s.expiry(),
    );
    assert!(result.is_err());
}

#[test]
fn non_positive_amount_rejected() {
    let s = setup();
    for amount in [0i128, -1, i128::MIN] {
        assert_eq!(
            s.try_lock(&lock_id(&s.env, 18), amount, s.expiry()),
            Err(EscrowError::BadAmount)
        );
    }
}

#[test]
fn payout_out_of_range_rejected() {
    let s = setup();
    let id = lock_id(&s.env, 19);
    s.lock(&id, AMOUNT, s.expiry());
    for payout in [0i128, -5, AMOUNT + 1] {
        assert_eq!(s.try_settle(&id, payout), Err(EscrowError::BadPayout));
    }
    assert_eq!(s.escrow_balance(), AMOUNT);
}

#[test]
fn expiry_window_bounds_enforced() {
    let s = setup();
    let seq = s.env.ledger().sequence();
    let cases = [
        (seq + MIN_TTL_LEDGERS - 1, Err(EscrowError::BadExpiry)),
        (seq + MIN_TTL_LEDGERS, Ok(())),
        (seq + MAX_TTL_LEDGERS, Ok(())),
        (seq + MAX_TTL_LEDGERS + 1, Err(EscrowError::BadExpiry)),
        (seq, Err(EscrowError::BadExpiry)),
    ];
    for (n, (expiry, expected)) in cases.into_iter().enumerate() {
        assert_eq!(
            s.try_lock(&lock_id(&s.env, 20 + n as u8), AMOUNT, expiry),
            expected
        );
    }
}

#[test]
fn unknown_lock_reports_not_found() {
    let s = setup();
    let id = lock_id(&s.env, 30);
    assert_eq!(s.client.get_lock(&id), None);
    assert_eq!(s.try_settle(&id, AMOUNT), Err(EscrowError::NotFound));
    assert_eq!(s.try_refund(&id), Err(EscrowError::NotFound));
}

#[test]
fn every_write_bumps_persistent_ttl() {
    let s = setup();
    let settled = lock_id(&s.env, 31);
    s.lock(&settled, AMOUNT, s.expiry());
    assert_eq!(s.lock_ttl(&settled), PERSISTENT_TTL_BUMP);

    s.set_seq(START_SEQ + 3);
    s.try_settle(&settled, AMOUNT).unwrap();
    assert!(s.lock_ttl(&settled) >= PERSISTENT_TTL_THRESHOLD);

    let refunded = lock_id(&s.env, 32);
    let expiry = s.expiry();
    s.lock(&refunded, AMOUNT, expiry);
    s.set_seq(expiry + 1);
    s.try_refund(&refunded).unwrap();
    assert!(s.lock_ttl(&refunded) >= PERSISTENT_TTL_THRESHOLD);
}

#[test]
fn escrow_balance_equals_sum_of_open_locks() {
    let s = setup();
    let expiry = s.expiry();
    let ids: std::vec::Vec<BytesN<32>> = (40..45).map(|n| lock_id(&s.env, n)).collect();
    for (i, id) in ids.iter().enumerate() {
        s.lock(id, AMOUNT + i as i128, expiry);
    }
    let open = |s: &Setup| -> i128 {
        ids.iter()
            .map(|id| s.client.get_lock(id).unwrap())
            .filter(|lock| lock.status == Status::Locked)
            .map(|lock| lock.amount)
            .sum()
    };
    let total =
        |s: &Setup| s.token.balance(&s.payer) + s.token.balance(&s.payee) + s.escrow_balance();

    assert_eq!(s.escrow_balance(), open(&s));
    s.try_settle(&ids[0], AMOUNT).unwrap();
    s.try_settle(&ids[1], 50).unwrap();
    assert_eq!(s.escrow_balance(), open(&s));
    assert_eq!(total(&s), MINT);

    s.set_seq(expiry + 1);
    s.try_refund(&ids[2]).unwrap();
    s.try_refund(&ids[3]).unwrap();
    assert_eq!(s.escrow_balance(), open(&s));
    assert_eq!(s.escrow_balance(), AMOUNT + 4);
    assert_eq!(total(&s), MINT);

    s.try_refund(&ids[4]).unwrap();
    assert_eq!(s.escrow_balance(), 0);
    assert_eq!(s.token.balance(&s.payee), AMOUNT + 50);
    assert_eq!(total(&s), MINT);
}
