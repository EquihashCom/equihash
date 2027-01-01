//! Two locally solved synthetic blocks. The bridge is the signed Ironwood
//! effects digest. This in-memory accounting test is not a node or wire format.
use bitcoin::{consensus::serialize, Amount, ScriptBuf, TxOut};
use eq21_ironwood::{roundtrip, Receipt};
use eq21_miner::{mine, verify};
use eq21_regtest::{digest, test_destination, Claim, Id, Registry, CLAIM_FEE, EXIT_FEE, FIXTURE};
use snapshot_supply::child_subsidy;
use std::collections::BTreeSet;

#[derive(Clone, PartialEq, Eq, Debug)]
struct Ledger {
    tip: Id,
    height: u32,
    reserve: u64,
    claimed: BTreeSet<Id>,
    deposit: Option<Id>,
    pool: u64,
    spent: BTreeSet<Id>,
    payouts: Vec<TxOut>,
    rewards: Vec<TxOut>,
}

fn pay(amount: u64, script: ScriptBuf) -> TxOut {
    TxOut {
        value: Amount::from_sat(amount),
        script_pubkey: script,
    }
}

impl Ledger {
    fn new(reg: &Registry) -> Self {
        Self {
            tip: reg.genesis(),
            height: 0,
            reserve: reg.reserve(),
            claimed: BTreeSet::new(),
            deposit: None,
            pool: 0,
            spent: BTreeSet::new(),
            payouts: vec![],
            rewards: vec![],
        }
    }

    fn check_budget(&self, reg: &Registry) {
        let issued: u128 = (1..=self.height)
            .map(|h| u128::from(child_subsidy(reg.height(), h)))
            .sum();
        let public: u128 = self
            .rewards
            .iter()
            .chain(&self.payouts)
            .map(|o| u128::from(o.value.to_sat()))
            .sum();
        assert_eq!(
            public + u128::from(self.reserve) + u128::from(self.pool),
            u128::from(reg.reserve()) + issued
        );
    }
}

#[derive(Copy, Clone)]
enum Action<'a> {
    Claim(&'a Claim),
    Exit(&'a ScriptBuf),
}

struct Demo<'a> {
    reg: &'a Registry,
    // Constructed only after verifying both bundles and decrypting the note.
    receipt: &'a Receipt,
}

impl Demo<'_> {
    // Build on a copy. No state becomes visible until work also verifies.
    fn stage(&self, old: &Ledger, action: Action) -> Result<Ledger, String> {
        let reg = self.reg;
        let mut next = old.clone();
        next.height += 1;
        let mut block = b"EQ21/regtest/child/v1\0".to_vec();
        block.extend(old.tip);
        block.extend(next.height.to_le_bytes());
        let r = self.receipt;
        let fee = match action {
            Action::Claim(claim) => {
                let leaf = reg.authorize(claim, r.effects, r.deposit, next.height)?;
                if !next.claimed.insert(leaf) {
                    return Err("duplicate claim".into());
                }
                r.verify_deposit()?;
                for nf in r.deposit_nullifiers() {
                    if !next.spent.insert(nf) {
                        return Err("duplicate deposit nullifier".into());
                    }
                }
                if next.deposit.is_some() {
                    return Err("demo holds one note".into());
                }
                next.reserve = next
                    .reserve
                    .checked_sub(r.deposit + claim.fee())
                    .ok_or("reserve exhausted")?;
                next.pool = r.deposit;
                next.deposit = Some(r.effects);
                block.push(1);
                block.extend(claim.commitment(reg.genesis()));
                claim.fee()
            }
            Action::Exit(script) => {
                for nf in r.withdrawal_nullifiers() {
                    if !next.spent.insert(nf) {
                        return Err("duplicate nullifier".into());
                    }
                }
                if next.deposit.take() != Some(r.effects) || next.pool != r.deposit {
                    return Err("note not on this branch".into());
                }
                r.verify_destination(script.as_bytes())?;
                if !script.is_p2pkh() || r.withdrawn.checked_add(EXIT_FEE) != Some(next.pool) {
                    return Err("wrong exit".into());
                }
                let payout = pay(r.withdrawn, script.clone());
                next.pool = 0;
                block.push(2);
                block.extend(r.withdrawal);
                block.extend(r.nullifier);
                block.extend(serialize(&payout));
                next.payouts.push(payout);
                EXIT_FEE
            }
        };
        // Reward and destination are fixed before the solver sees the job.
        let subsidy = child_subsidy(reg.height(), next.height);
        let reward = pay(
            subsidy.checked_add(fee).ok_or("reward overflow")?,
            test_destination(3),
        );
        block.extend(serialize(&reward));
        next.rewards.push(reward);
        next.tip = digest(&block);
        next.check_budget(reg);
        Ok(next)
    }

    fn accept(&self, old: &Ledger, action: Action, witness: &[u8]) -> Result<Ledger, String> {
        let next = self.stage(old, action)?;
        verify(next.tip, witness)?;
        Ok(next)
    }
}

#[test]
fn core_claim_mine_shield_spend_unshield_and_replay() -> Result<(), String> {
    let file = std::env::var_os("EQ21_REGTEST_SNAPSHOT")
        .map(std::fs::read_to_string)
        .transpose()
        .map_err(|err| err.to_string())?;
    let reg = Registry::load(file.as_deref().unwrap_or(FIXTURE))?;
    let genesis = Ledger::new(&reg);
    println!(
        "Bitcoin Core regtest H={} | two outputs | {} sats reserved",
        reg.height(),
        reg.reserve()
    );

    let dest = test_destination(2);
    let funds = reg.value(0) - CLAIM_FEE;
    // Precompute a linked, verified pair of bundles offline. Inclusion order
    // is enforced separately by the laboratory ledger.
    let receipt = roundtrip(funds, EXIT_FEE, dest.as_bytes())?;
    let demo = Demo {
        reg: &reg,
        receipt: &receipt,
    };
    let signed = reg.sign_example(0, receipt.effects);
    let mut changed = receipt.clone();
    changed.effects[0] ^= 1;
    let wrong = reg.sign_example(0, changed.effects);
    let tampered = Demo {
        reg: &reg,
        receipt: &changed,
    };
    assert!(tampered.stage(&genesis, Action::Claim(&wrong)).is_err());
    let claim = Action::Claim(&signed);
    let exit = Action::Exit(&dest);
    assert_eq!(
        demo.stage(&genesis, exit).unwrap_err(),
        "note not on this branch"
    );
    let first = demo.stage(&genesis, claim)?;
    let proof1 = mine(first.tip)?;
    let shielded = demo.accept(&genesis, claim, &proof1)?;
    assert_eq!(shielded.reserve, 5_000_000_000);
    assert_eq!(shielded.pool, 4_999_990_000);
    assert_eq!(shielded.rewards[0].value.to_sat(), 208_343_333);
    println!(
        "Block 1 | signed claim | {} units in Ironwood | {} bytes of lab work",
        shielded.pool,
        proof1.len()
    );
    assert_eq!(demo.stage(&shielded, claim).unwrap_err(), "duplicate claim");
    assert!(demo
        .stage(&shielded, Action::Exit(&test_destination(4)))
        .is_err());

    let second = demo.stage(&shielded, exit)?;
    assert!(demo.accept(&shielded, exit, &proof1).is_err());
    let proof2 = mine(second.tip)?;
    let end = demo.accept(&shielded, exit, &proof2)?;
    assert_eq!(end.pool, 0);
    assert_eq!(end.payouts, [pay(4_999_980_000, dest.clone())]);
    assert_eq!(end.rewards[1].value.to_sat(), 208_343_333);
    assert_eq!(demo.stage(&end, exit).unwrap_err(), "duplicate nullifier");
    // Same value, different outpoint and valid new Bitcoin signature. The
    // original Ironwood bundle still must not be accepted a second time.
    let other = reg.sign_example(1, receipt.effects);
    assert_eq!(
        demo.stage(&end, Action::Claim(&other)).unwrap_err(),
        "duplicate deposit nullifier"
    );
    println!(
        "Block 2 | {} units to transparent P2PKH | {} bytes of lab work",
        receipt.withdrawn,
        proof2.len()
    );
    // Recreate from genesis, using saved witnesses and the preverified receipt.
    // This tests branch accounting, not persistent database undo or peer sync.
    let restored = demo.accept(&Ledger::new(&reg), claim, &proof1)?;
    assert_eq!(restored, shielded);
    assert_eq!(demo.accept(&restored, exit, &proof2)?, end);
    println!(
        "Replayed two blocks | {} units reserved | two rewards incl. fees | budget conserved",
        end.reserve
    );
    Ok(())
}
