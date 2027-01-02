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
    #[serde(skip_serializing_if = "Option::is_none")]
    parent_tip: Option<String>,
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
    #[cfg(test)]
    pub fn genesis(reg: &Registry) -> Self {
        Self::start(reg, false)
    }

    pub fn start(reg: &Registry, merged: bool) -> Self {
        Self {
            height: 0,
            tip: hex::encode(reg.genesis()),
            parent_tip: merged.then(|| {
                let mut h = super::parent::genesis();
                h.reverse();
                hex::encode(h)
            }),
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

    fn parent_hash(&self) -> Result<Option<Id>> {
        self.parent_tip
            .as_ref()
            .map(|tip| {
                let mut raw = [0; 32];
                hex::decode_to_slice(tip, &mut raw)?;
                raw.reverse();
                Ok(raw)
            })
            .transpose()
    }

    // Multiple valid parent headers can commit to the same child block.
    // A peer resuming this lockstep trial must have the same parent too.
    pub(super) fn locator(&self) -> Result<Id> {
        let mut child = [0; 32];
        hex::decode_to_slice(&self.tip, &mut child)?;
        let Some(parent) = self.parent_hash()? else {
            return Ok(child);
        };
        let mut input = b"EQ21/NU8-local-parent/sync/v1\0".to_vec();
        input.extend(child);
        input.extend(parent);
        Ok(digest(&input))
    }

    pub fn solve(&self, reg: &Registry, action: Action) -> Result<Block> {
        self.solve_with_job(reg, action, None)
    }

    pub fn solve_with_job(
        &self,
        reg: &Registry,
        action: Action,
        job: Option<&std::path::Path>,
    ) -> Result<Block> {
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
        let candidate = block.id(reg.genesis())?;
        block.work = hex::encode(match (self.parent_hash()?, job) {
            (Some(prev), Some(path)) => super::parent::mine(path, candidate, height, prev)?,
            (None, None) => mine_at(candidate, block.timestamp)?,
            _ => return Err("wrong work profile".into()),
        });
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
        let mut next = self.clone();
        let work = bytes(&b.work)?;
        if let Some(previous) = self.parent_hash()? {
            let mut hash = eq21_miner::merged::verify(&work, id, b.height, previous)?;
            hash.reverse();
            next.parent_tip = Some(hex::encode(hash));
        } else {
            verify_at(id, b.timestamp, &work)?;
        }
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
    fn replay_merged_payment_and_reject_changed_work() -> Result<()> {
        let reg = Registry::load(FIXTURE)?.with_zcash_parent();
        let start = State::start(&reg, true);
        let first: Block =
            serde_json::from_slice(include_bytes!("../../../fixtures/merged/1.json"))?;
        let mut second: Block =
            serde_json::from_slice(include_bytes!("../../../fixtures/merged/2.json"))?;
        let received = start.validate(&reg, &first)?;
        assert_eq!(
            received.parent_tip.as_deref(),
            Some("2b6b90895a2ad50d00b5929785d62b6f300b514e1e09a06da5294bb0b6461f5b")
        );
        assert_eq!(received.deposit()?.0, 4_999_990_000);
        let paid = received.validate(&reg, &second)?;
        assert_eq!(
            paid.parent_tip.as_deref(),
            Some("15728f7d3eba6338a56a43773d45d2fa94f530e1005d5ca95403fdb017560b8b")
        );
        assert_eq!(
            paid.tip,
            "0a4f2e7c9d521f8344cb3920218923228922e89357d9536ea8f216f83e7a376e"
        );
        assert_eq!(
            (paid.claims, paid.nullifiers, paid.transparent),
            (1, 4, 4_999_980_000)
        );
        assert_eq!(paid.timestamp - received.timestamp, 25);
        let mut stale = received.clone();
        stale.parent_tip.clone_from(&start.parent_tip);
        assert_ne!(received.locator()?, stale.locator()?);
        assert!(stale.validate(&reg, &second).is_err());

        let original = bytes(&second.work)?;
        // Envelope, history, link, nonce, solution, transaction count, leaf and payout.
        for offset in [
            0,
            8,
            40 + 4,
            40 + 108,
            40 + 143,
            40 + 1487,
            40 + 1488 + 80,
            40 + 1488 + 125,
        ] {
            let mut changed = original.clone();
            changed[offset] ^= 1;
            second.work = hex::encode(changed);
            assert!(
                received.validate(&reg, &second).is_err(),
                "accepted mutation at {offset}"
            );
        }
        second.work = hex::encode(&original[1..]);
        assert!(received.validate(&reg, &second).is_err());
        let mut foreign = first;
        foreign.work = example(1).work;
        assert!(start.validate(&reg, &foreign).is_err());
        let mut altered = second;
        altered.work = hex::encode(original);
        altered.reward += 1;
        assert_eq!(
            received
                .validate(&reg, &altered)
                .err()
                .ok_or("accepted changed child")?
                .to_string(),
            "different child commitment"
        );
        Ok(())
    }

    #[test]
    fn valid_work_does_not_authorize_invalid_payments() -> Result<()> {
        let _guard = crate::TEST_SOLVER.lock().unwrap();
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
