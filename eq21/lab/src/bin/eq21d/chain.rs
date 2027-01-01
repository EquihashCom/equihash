//! Experimental EQ21 regtest state transition. The two-output snapshot, fixed
//! clock and one deposit tree deliberately limit this network to local testing.
use super::{ensure, Result};
use eq21_ironwood::{check_shield, check_spend, roundtrip};
use eq21_miner::{mine_at, verify_at};
use eq21_regtest::{digest, test_destination, Claim, Id, Registry, CLAIM_FEE, EXIT_FEE};
use serde::{Deserialize, Serialize};
use snapshot_supply::{child_subsidy, CAP, TARGET_SECONDS};
use std::collections::BTreeSet;

pub const MAX_HEIGHT: u32 = 24;
pub const MAX_FRAME: usize = 32768;

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields, rename_all = "lowercase")]
pub enum Action {
    Shield {
        claim: Box<Claim>,
        amount: u64,
        bundle: String,
    },
    Unshield {
        amount: u64,
        script: String,
        bundle: String,
    },
    Empty {},
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Block {
    pub height: u32,
    pub timestamp: u32,
    pub previous: String,
    pub action: Action,
    pub reward: u64,
    pub miner: String,
    pub work: String,
}

fn bytes(s: &str) -> Result<Vec<u8>> {
    let b = hex::decode(s)?;
    ensure(hex::encode(&b) == s, "noncanonical hex")?;
    Ok(b)
}

impl Block {
    // Typed fields are re-encoded in a fixed order, regardless of JSON spacing.
    // A different valid mining witness for the same child cannot change its ID.
    fn id(&self, genesis: Id) -> Result<Id> {
        let mut input = b"EQ21/regtest/block/v2\0".to_vec();
        input.extend(genesis);
        input.extend(serde_json::to_vec(&(
            self.height,
            self.timestamp,
            &self.previous,
            &self.action,
            self.reward,
            &self.miner,
        ))?);
        Ok(digest(&input))
    }
}

pub fn payment(reg: &Registry) -> Result<[Action; 2]> {
    let deposit = reg.value(0) - CLAIM_FEE;
    let script = test_destination(2);
    let receipt = roundtrip(deposit, EXIT_FEE, script.as_bytes())?;
    let claim = reg.sign_example(0, receipt.effects);
    Ok([
        Action::Shield {
            claim: Box::new(claim),
            amount: deposit,
            bundle: hex::encode(receipt.shield_bytes()),
        },
        Action::Unshield {
            amount: receipt.withdrawn,
            script: hex::encode(script.as_bytes()),
            bundle: hex::encode(receipt.spend_bytes()),
        },
    ])
}

#[derive(Clone, Serialize)]
pub struct State {
    pub height: u32,
    pub tip: String,
    timestamp: u32,
    reserve: u64,
    shielded: u64,
    transparent: u64,
    rewards: u64,
    claims: usize,
    nullifiers: usize,
    #[serde(skip)]
    claimed: BTreeSet<Id>,
    #[serde(skip)]
    spent: BTreeSet<Id>,
    #[serde(skip)]
    shield: Option<Vec<u8>>,
}

impl State {
    pub fn genesis(reg: &Registry) -> Self {
        Self {
            height: 0,
            tip: hex::encode(reg.genesis()),
            timestamp: reg.genesis_time(),
            reserve: reg.reserve(),
            shielded: 0,
            transparent: 0,
            rewards: 0,
            claims: 0,
            nullifiers: 0,
            claimed: BTreeSet::new(),
            spent: BTreeSet::new(),
            shield: None,
        }
    }

    pub(super) fn deposit(&self) -> Result<(u64, &[u8])> {
        ensure(self.shielded > 0, "no unspent deposit")?;
        Ok((
            self.shielded,
            self.shield.as_deref().ok_or("missing deposit")?,
        ))
    }

    pub fn solve(&self, reg: &Registry, action: Action) -> Result<Block> {
        ensure(self.height < MAX_HEIGHT, "end of test interval")?;
        let height = self.height + 1;
        let fee = match &action {
            Action::Shield { .. } => CLAIM_FEE,
            Action::Unshield { .. } => EXIT_FEE,
            Action::Empty {} => 0,
        };
        let mut block = Block {
            height,
            timestamp: self.timestamp + TARGET_SECONDS as u32,
            previous: self.tip.clone(),
            action,
            reward: child_subsidy(reg.height(), height) + fee,
            miner: hex::encode(test_destination(3).as_bytes()),
            work: String::new(),
        };
        block.work = hex::encode(mine_at(block.id(reg.genesis())?, block.timestamp)?);
        Ok(block)
    }

    /// The peer has neither the prover's wallet nor any trusted receipt.
    /// Reconstruct all effects and validate the complete public bundles.
    pub fn validate(&self, reg: &Registry, b: &Block) -> Result<Self> {
        ensure(
            b.height <= MAX_HEIGHT && b.height == self.height + 1,
            "invalid height",
        )?;
        ensure(b.previous == self.tip, "parent mismatch")?;
        ensure(
            b.timestamp == self.timestamp + TARGET_SECONDS as u32,
            "invalid test clock",
        )?;
        let miner = bytes(&b.miner)?;
        ensure(
            bitcoin::Script::from_bytes(&miner).is_p2pkh(),
            "invalid reward script",
        )?;
        let id = b.id(reg.genesis())?;
        verify_at(id, b.timestamp, &bytes(&b.work)?)?;

        let mut next = self.clone();
        let (fee, nfs) = match &b.action {
            Action::Shield {
                claim,
                amount,
                bundle,
            } => {
                ensure(claim.fee() == CLAIM_FEE, "unexpected claim fee")?;
                let raw = bytes(bundle)?;
                let payment = check_shield(&raw, *amount)?;
                let leaf = reg.authorize(claim, payment.effects, *amount, b.height)?;
                ensure(next.claimed.insert(leaf), "already claimed")?;
                // Only one two-leaf Ironwood tree per test chain. No resets.
                ensure(self.shield.is_none(), "single deposit limit")?;
                next.reserve = self
                    .reserve
                    .checked_sub(amount.checked_add(CLAIM_FEE).ok_or("claim overflow")?)
                    .ok_or("insufficient reserve")?;
                next.shielded = *amount;
                next.shield = Some(raw);
                (CLAIM_FEE, payment.nullifiers)
            }
            Action::Unshield {
                amount,
                script,
                bundle,
            } => {
                let shield = self.shield.as_deref().ok_or("missing deposit")?;
                ensure(
                    amount.checked_add(EXIT_FEE) == Some(self.shielded),
                    "invalid debit",
                )?;
                let spend = check_spend(
                    &bytes(bundle)?,
                    shield,
                    self.shielded,
                    EXIT_FEE,
                    &bytes(script)?,
                )?;
                next.shielded = 0;
                next.transparent = self
                    .transparent
                    .checked_add(*amount)
                    .ok_or("payout overflow")?;
                (EXIT_FEE, spend.nullifiers)
            }
            Action::Empty {} => (0, vec![]),
        };
        for nf in nfs {
            ensure(next.spent.insert(nf), "duplicate nullifier")?;
        }
        ensure(
            b.reward == child_subsidy(reg.height(), b.height) + fee,
            "wrong reward",
        )?;
        next.rewards = self
            .rewards
            .checked_add(b.reward)
            .ok_or("reward overflow")?;
        next.claims = next.claimed.len();
        next.nullifiers = next.spent.len();
        next.height = b.height;
        next.tip = hex::encode(id);
        next.timestamp = b.timestamp;
        let total: u128 = [next.reserve, next.shielded, next.transparent, next.rewards]
            .into_iter()
            .map(u128::from)
            .sum();
        let issued: u64 = (1..=b.height).map(|h| child_subsidy(reg.height(), h)).sum();
        ensure(
            total == u128::from(reg.reserve() + issued) && total <= u128::from(CAP),
            "money supply mismatch",
        )?;
        Ok(next)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use eq21_regtest::FIXTURE;

    fn example(h: u8) -> Block {
        let raw: &[u8] = match h {
            1 => include_bytes!("../../../fixtures/blocks/1.json"),
            2 => include_bytes!("../../../fixtures/blocks/2.json"),
            _ => unreachable!(),
        };
        serde_json::from_slice(raw).unwrap()
    }

    // Recompute valid work for modified data. A stale witness must never
    // hide a broken payment or reward check.
    fn rejected(reg: &Registry, state: &State, mut b: Block, reason: &str) -> Result<()> {
        let id = b.id(reg.genesis())?;
        let witness = mine_at(id, b.timestamp)?;
        verify_at(id, b.timestamp, &witness)?;
        b.work = hex::encode(witness);
        let err = state.validate(reg, &b).err().ok_or("block was accepted")?;
        assert_eq!(err.to_string(), reason);
        Ok(())
    }

    #[test]
    fn replay_public_payment() -> Result<()> {
        let reg = Registry::load(FIXTURE)?;
        let initial = State::genesis(&reg);
        let shielded = initial.validate(&reg, &example(1))?;
        let paid = shielded.validate(&reg, &example(2))?;
        assert_eq!((shielded.shielded, shielded.nullifiers), (4_999_990_000, 2));
        assert_eq!(
            (paid.reserve, paid.shielded, paid.transparent),
            (5_000_000_000, 0, 4_999_980_000)
        );
        assert_eq!(
            (paid.claims, paid.nullifiers, paid.rewards),
            (1, 4, 416_686_666)
        );
        assert_eq!(paid.timestamp - initial.timestamp, 50);
        println!("Revalidated public blocks 1 and 2, tip {}", paid.tip);
        Ok(())
    }

    #[test]
    fn replay_two_node_handoff() -> Result<()> {
        let reg = Registry::load(FIXTURE)?;
        let genesis = State::genesis(&reg);
        let first = serde_json::from_slice(include_bytes!("../../../fixtures/handoff/1.json"))?;
        let second = serde_json::from_slice(include_bytes!("../../../fixtures/handoff/2.json"))?;
        let received = genesis.validate(&reg, &first)?;
        assert_eq!(
            received.tip,
            "d43a0679e2d408c769360d976dd64ddbabf7984609dfe433b97c30754ba3be80"
        );
        assert_eq!(received.deposit()?.0, 4_999_990_000);
        let paid = received.validate(&reg, &second)?;
        assert_eq!(
            paid.tip,
            "2c075d4659792eb9742253dd185c812c0320f63f471b204d558c89436dbf4f52"
        );
        assert_eq!(paid.timestamp - received.timestamp, 25);
        assert_eq!((paid.claims, paid.nullifiers), (1, 4));
        assert_eq!(
            (paid.reserve, paid.transparent, paid.rewards),
            (5_000_000_000, 4_999_980_000, 416_686_666)
        );
        assert!(paid.deposit().is_err());
        println!("Validated A's deposit and B's withdrawal at {}", paid.tip);
        Ok(())
    }

    #[test]
    fn valid_work_does_not_authorize_invalid_payments() -> Result<()> {
        let reg = Registry::load(FIXTURE)?;
        let initial = State::genesis(&reg);
        let shielded = initial.validate(&reg, &example(1))?;
        let paid = shielded.validate(&reg, &example(2))?;
        let mut early = example(1);
        early.timestamp -= 1;
        rejected(&reg, &initial, early, "invalid test clock")?;
        let mut overpaid = example(2);
        overpaid.reward += 1;
        rejected(&reg, &shielded, overpaid, "wrong reward")?;
        let mut duplicate = example(1);
        duplicate.height = 3;
        duplicate.timestamp = paid.timestamp + TARGET_SECONDS as u32;
        duplicate.previous.clone_from(&paid.tip);
        duplicate.reward = child_subsidy(reg.height(), 3) + CLAIM_FEE;
        rejected(&reg, &paid, duplicate, "already claimed")?;

        let mut changed = serde_json::to_value(example(1))?;
        changed["action"]["shield"]["claim"]["expiry"] = 4.into();
        rejected(
            &reg,
            &initial,
            serde_json::from_value(changed)?,
            "claim authorization failed",
        )?;
        let mut payout = example(2);
        if let Action::Unshield { script, .. } = &mut payout.action {
            *script = hex::encode(test_destination(4).as_bytes());
        }
        rejected(&reg, &shielded, payout, "invalid action signature")
    }
}
