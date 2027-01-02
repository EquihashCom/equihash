//! Additional state-machine vectors. Only the scanner can supply the selected
//! UTXOs outside this module's tests.
use super::*;
use bitcoin::secp256k1::SecretKey;
use eq21_miner::merged::fixture_job;
use eq21_regtest::direct::sign_with_key;

const RAW: &[u8] = include_bytes!("../../../../fixtures/bitcoin-history.hex");

fn solve(state: &Ledger, action: Action) -> Result<Block> {
    let mut b = state.candidate(action)?;
    state.validate_candidate(&b)?;
    let slot = b.height - state.base;
    let (job, txid, commitments) = fixture_job(state.parent, slot, b.timestamp);
    let _guard = crate::TEST_SOLVER.lock().unwrap();
    b.work = hex::encode(job.mine(b.id(state.domain)?, slot, txid, commitments)?);
    Ok(b)
}

fn send(state: &Ledger, op: OutPoint, key: &SecretKey, dest: u8) -> Result<Action> {
    let coin = state.spendable(op)?;
    let amount = coin
        .value
        .to_sat()
        .checked_sub(FEE)
        .ok_or("small payment")?;
    let destination = hex::encode(test_destination(dest).as_bytes());
    let pay = output(amount, &destination)?;
    let send = sign_with_key(state.domain, op, coin, Payment::Transparent(&pay), FEE, key)?;
    Ok(Action::Send {
        send,
        amount,
        destination,
    })
}

fn key(n: u8) -> SecretKey {
    let mut bytes = [0; 32];
    bytes[31] = n;
    SecretKey::from_slice(&bytes).unwrap()
}

fn created(state: &Ledger, kind: &str) -> Result<OutPoint> {
    state
        .records
        .iter()
        .find_map(|(op, row)| (row["kind"] == kind && row["height"] == state.height).then_some(*op))
        .ok_or_else(|| "output missing".into())
}

#[test]
fn selected_outpoints_bind_the_snapshot_and_preserve_the_reserve() -> Result<()> {
    let base = Ledger::start(RAW)?;
    let op = base.inherited.unwrap();
    // Supply the same controlled test outpoint to two *different* domains.
    // This is an authorization vector, not a live Bitcoin spend.
    let selected = Ledger::from_selection(
        2_007_789_800_887_204,
        BTreeMap::from([(op, base.coins[&op].clone())]),
    )?;
    assert_ne!(base.domain, selected.domain);
    assert_eq!(selected.height, 965_000);
    assert_eq!(selected.status()?["bitcoin_blocks"], 0);
    assert!(selected.spendable(OutPoint::new(op.txid, 1)).is_err());
    let wrong = selected.candidate(send(&base, op, &key(1), 9)?)?;
    assert!(selected.validate_candidate(&wrong).is_err());
    let first = solve(&selected, send(&selected, op, &key(1), 9)?)?;
    let next = selected.apply(&first)?;
    assert_eq!(next.issued, 13_020_833);
    assert_eq!(next.reserved, selected.reserved);
    assert_eq!(next.transparent()?, selected.initial + next.issued);
    assert!(next.spendable(op).is_err());
    assert!(next.spendable(created(&next, "reward")?).is_err());
    assert!(Ledger::from_snapshot(&b"bad"[..], &BTreeSet::from([op])).is_err());
    Ok(())
}

#[test]
fn independent_payment_shield_exit_and_respend_with_new_work() -> Result<()> {
    let mut state = Ledger::start(RAW)?;
    let mut peer = Ledger::start(RAW)?;
    let op = state.inherited.unwrap();
    let payment = send(&state, op, &key(1), 7)?;
    let first = solve(&state, payment.clone())?;
    state = state.apply(&first)?;
    peer = peer.apply(&first)?;
    assert!(state
        .validate_candidate(&state.candidate(payment)?)
        .is_err());
    let paid = created(&state, "transparent")?;
    let coin = state.spendable(paid)?;
    let deposit = coin.value.to_sat() - FEE;
    let wallet = Receiver::generate()?;
    let bundle = shield_to(&wallet.address(), deposit)?;
    let effects = check_shield(&bundle, deposit)?.effects;
    let shield = sign_with_key(
        state.domain,
        paid,
        coin,
        Payment::Shield {
            amount: deposit,
            effects,
        },
        FEE,
        &key(7),
    )?;
    let second = solve(
        &state,
        Action::Shield {
            shield,
            deposit,
            bundle: hex::encode(&bundle),
        },
    )?;
    state = state.apply(&second)?;
    peer = peer.apply(&second)?;
    assert_eq!(state.shielded(), 2_999_980_000);
    let note = state.deposits.keys().next().unwrap().clone();
    let dest = test_destination(11);
    let receipt = wallet.withdraw(&bundle, deposit, FEE, dest.as_bytes())?;
    let action = Action::Exit {
        note,
        amount: receipt.withdrawn,
        destination: hex::encode(dest.as_bytes()),
        bundle: hex::encode(receipt.spend_bytes()),
    };
    let third = solve(&peer, action.clone())?;
    let mut altered = third.clone();
    altered.timestamp += 1;
    assert!(state.apply(&altered).is_err());
    state = state.apply(&third)?;
    peer = peer.apply(&third)?;
    assert_eq!(state.shielded(), 0);
    assert!(state.validate_candidate(&state.candidate(action)?).is_err());
    let withdrawn = created(&state, "withdrawal")?;
    assert_eq!(state.spendable(withdrawn)?.value.to_sat(), 2_999_970_000);
    let fourth = solve(&state, send(&state, withdrawn, &key(11), 12)?)?;
    state = state.apply(&fourth)?;
    peer = peer.apply(&fourth)?;
    let fifth = solve(&peer, Action::Empty {})?;
    state = state.apply(&fifth)?;
    peer = peer.apply(&fifth)?;
    assert_eq!(state.status()?, peer.status()?);
    assert_eq!(state.height, H + 5);
    assert_eq!(state.nullifiers.len(), 4);
    assert_eq!(state.rewards, state.issued + 4 * FEE);
    assert_eq!(state.transparent()?, state.initial + state.issued);
    println!(
        "Five private slots, final height {}, child {}, parent {}",
        state.height,
        state.tip,
        display(state.parent)
    );
    Ok(())
}
