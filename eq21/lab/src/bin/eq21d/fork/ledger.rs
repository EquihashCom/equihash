//! A bounded Bitcoin regtest prefix followed by two EQ21 blocks.
//! Transparent inputs always resolve against reconstructed unspent outputs.
use super::{ensure, parent, Result};
use bitcoin::{Amount, OutPoint, ScriptBuf, TxOut};
use eq21_ironwood::{check_shield, check_spend, shield_to, Receiver};
use eq21_regtest::{
    digest,
    direct::{sign_example, Payment, Spend},
    history::{self, Coin},
    test_destination, Id,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use snapshot_supply::{child_subsidy, lifetime_bound, CAP, TARGET_SECONDS};
use std::collections::{BTreeMap, BTreeSet};

pub const H: u32 = 102;
pub const ANCHOR: &str = "27fe528ee6aa17b7206ad5ce73585f7cbcdbe4659b423d90db2657e10cdbf1e6";
const FEE: u64 = 10_000;

fn domain() -> Id {
    digest(format!("EQ21/regtest/history/v1/{H}/{ANCHOR}").as_bytes())
}

fn hash(tag: &[u8], data: impl Serialize) -> Result<Id> {
    let mut input = tag.to_vec();
    input.extend(domain());
    input.extend(serde_json::to_vec(&data)?);
    Ok(digest(&input))
}

fn display(mut id: Id) -> String {
    id.reverse();
    hex::encode(id)
}

fn output(amount: u64, script: &str) -> Result<TxOut> {
    let dest = ScriptBuf::from_bytes(hex::decode(script)?);
    ensure(
        dest.is_p2pkh() && hex::encode(dest.as_bytes()) == script,
        "invalid payout",
    )?;
    Ok(TxOut {
        value: Amount::from_sat(amount),
        script_pubkey: dest,
    })
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields, rename_all = "lowercase")]
pub enum Action {
    Split {
        send: Spend,
        amount: u64,
        destination: String,
        shield: Spend,
        deposit: u64,
        bundle: String,
    },
    Withdraw {
        amount: u64,
        destination: String,
        bundle: String,
    },
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Block {
    pub height: u32,
    pub previous: String,
    pub timestamp: u32,
    pub action: Action,
    pub reward: u64,
    pub miner: String,
    pub work: String,
}

impl Block {
    fn id(&self) -> Result<Id> {
        hash(
            b"EQ21/history/block/v1\0",
            (
                self.height,
                &self.previous,
                self.timestamp,
                &self.action,
                self.reward,
                &self.miner,
            ),
        )
    }

    pub fn probe(&self) -> Result<String> {
        let Action::Split {
            send,
            amount,
            destination,
            ..
        } = &self.action
        else {
            return Err("not the inherited payment".into());
        };
        Ok(send.bitcoin_probe(output(*amount, destination)?)?)
    }
}

#[derive(Clone)]
pub struct Ledger {
    pub height: u32,
    pub tip: String,
    time: u32,
    pub parent: Id,
    inherited: OutPoint,
    initial: u64,
    coins: BTreeMap<OutPoint, Coin>,
    records: BTreeMap<OutPoint, Value>,
    spent: BTreeMap<OutPoint, Value>,
    nullifiers: BTreeSet<Id>,
    deposit: Option<(u64, Vec<u8>)>,
    issued: u64,
    rewards: u64,
}

fn sum(coins: &BTreeMap<OutPoint, Coin>) -> Result<u64> {
    coins.values().try_fold(0u64, |a, c| {
        a.checked_add(c.output.value.to_sat())
            .ok_or_else(|| "coin overflow".into())
    })
}

impl Ledger {
    pub fn start(data: &[u8]) -> Result<Self> {
        let btc = history::replay(data, ANCHOR)?;
        ensure(
            btc.height == H && btc.tip == ANCHOR,
            "unexpected fork point",
        )?;
        let initial = sum(&btc.utxos)?;
        lifetime_bound(H, initial)?;
        let mut records = BTreeMap::new();
        let mut spent = BTreeMap::new();
        for (i, block) in btc.blocks.iter().enumerate() {
            for tx in &block.txdata {
                let txid = tx.compute_txid();
                let mut inputs = Vec::new();
                if !tx.is_coinbase() {
                    for input in &tx.input {
                        inputs.push(input.previous_output.to_string());
                        spent.insert(
                            input.previous_output,
                            json!({"height":i,"txid":txid.to_string(),"kind":"bitcoin"}),
                        );
                    }
                }
                for (n, out) in tx.output.iter().enumerate() {
                    let op = OutPoint::new(txid, u32::try_from(n)?);
                    records.insert(op,json!({"chain":"bitcoin","height":i,"block":block.block_hash().to_string(),
                        "outpoint":op.to_string(),"value":out.value.to_sat(),"script":hex::encode(out.script_pubkey.as_bytes()),
                        "coinbase":tx.is_coinbase(),"inputs":inputs,
                        "unspendable":i==0 || out.script_pubkey.is_op_return()}));
                }
            }
        }
        let tx = btc
            .blocks
            .last()
            .and_then(|b| b.txdata.get(1))
            .ok_or("missing Bitcoin transfer")?;
        Ok(Self {
            height: H,
            tip: btc.tip,
            time: btc.time,
            parent: parent::genesis(),
            inherited: OutPoint::new(tx.compute_txid(), 0),
            initial,
            coins: btc.utxos,
            records,
            spent,
            nullifiers: BTreeSet::new(),
            deposit: None,
            issued: 0,
            rewards: 0,
        })
    }

    pub fn trace(&self, op: OutPoint) -> Result<Value> {
        let mut row = self.records.get(&op).ok_or("unknown outpoint")?.clone();
        row["unspent"] = json!(self.coins.contains_key(&op));
        row["spent_by"] = json!(self.spent.get(&op));
        Ok(row)
    }

    pub fn status(&self) -> Result<Value> {
        let mut utxos = Vec::new();
        for op in self.coins.keys() {
            utxos.push(self.trace(*op)?);
        }
        Ok(
            json!({"height":self.height,"tip":self.tip,"timestamp":self.time,"parent_tip":display(self.parent),
            "bitcoin_tip":ANCHOR,"bitcoin_blocks":H+1,"initial":self.initial,"transparent":sum(&self.coins)?,
            "shielded":self.shielded(),"nullifiers":self.nullifiers.len(),"rewards":self.rewards,
            "issued":self.issued,"utxos":utxos}),
        )
    }

    fn shielded(&self) -> u64 {
        self.deposit.as_ref().map_or(0, |d| d.0)
    }

    fn spendable(&self, op: OutPoint) -> Result<&TxOut> {
        let coin = self.coins.get(&op).ok_or("missing or spent input")?;
        ensure(
            !coin.coinbase
                || self.height + 1 >= coin.height.checked_add(100).ok_or("maturity overflow")?,
            "immature coinbase",
        )?;
        Ok(&coin.output)
    }

    pub fn pay(&self, address: &[u8; 43]) -> Result<Action> {
        let prev = self.inherited;
        let other = OutPoint::new(prev.txid, 1);
        let a = self.spendable(prev)?;
        let b = self.spendable(other)?;
        let amount = a.value.to_sat().checked_sub(FEE).ok_or("small input")?;
        let deposit = b.value.to_sat().checked_sub(FEE).ok_or("small deposit")?;
        let destination = hex::encode(test_destination(3).as_bytes());
        let send = sign_example(
            domain(),
            prev,
            a,
            Payment::Transparent(&output(amount, &destination)?),
            FEE,
        )?;
        let bundle = shield_to(address, deposit)?;
        let effects = check_shield(&bundle, deposit)?.effects;
        let shield = sign_example(
            domain(),
            other,
            b,
            Payment::Shield {
                amount: deposit,
                effects,
            },
            FEE,
        )?;
        Ok(Action::Split {
            send,
            amount,
            destination,
            shield,
            deposit,
            bundle: hex::encode(bundle),
        })
    }

    pub fn withdraw(&self, receiver: Receiver) -> Result<Action> {
        let (amount, bundle) = self.deposit.as_ref().ok_or("no note")?;
        let dest = test_destination(2);
        let receipt = receiver.withdraw(bundle, *amount, FEE, dest.as_bytes())?;
        Ok(Action::Withdraw {
            amount: receipt.withdrawn,
            destination: hex::encode(dest.as_bytes()),
            bundle: hex::encode(receipt.spend_bytes()),
        })
    }

    pub fn candidate(&self, action: Action) -> Result<Block> {
        let height = self.height + 1;
        let fees = match action {
            Action::Split { .. } => 2 * FEE,
            Action::Withdraw { .. } => FEE,
        };
        Ok(Block {
            height,
            previous: self.tip.clone(),
            timestamp: self
                .time
                .checked_add(u32::try_from(TARGET_SECONDS)?)
                .ok_or("time overflow")?,
            action,
            reward: child_subsidy(H, height - H) + fees,
            miner: hex::encode(test_destination(4).as_bytes()),
            work: String::new(),
        })
    }

    pub fn mine(&self, action: Action, job: &std::path::Path) -> Result<Block> {
        let mut block = self.candidate(action)?;
        block.work = hex::encode(parent::mine(
            job,
            block.id()?,
            block.height - H,
            self.parent,
        )?);
        Ok(block)
    }

    fn create(
        &mut self,
        b: &Block,
        id: Id,
        out: TxOut,
        kind: &str,
        inputs: &[String],
    ) -> Result<()> {
        let op = OutPoint::new(display(id).parse()?, 0);
        ensure(!self.records.contains_key(&op), "duplicate output")?;
        let coinbase = kind == "reward";
        self.records.insert(op,json!({"chain":"eq21","kind":kind,"height":b.height,"block":hex::encode(b.id()?),
            "outpoint":op.to_string(),"value":out.value.to_sat(),"script":hex::encode(out.script_pubkey.as_bytes()),
            "coinbase":coinbase,"inputs":inputs}));
        self.coins.insert(
            op,
            Coin {
                height: b.height,
                coinbase,
                output: out,
            },
        );
        Ok(())
    }

    fn consume(&mut self, s: &Spend, payment: Payment<'_>, id: Id, kind: &str) -> Result<()> {
        let op = s.input()?;
        let coin = self.spendable(op)?;
        s.verify(domain(), coin, payment, FEE)?;
        self.coins.remove(&op);
        self.spent.insert(
            op,
            json!({"height":self.height+1,"txid":display(id),"kind":kind}),
        );
        Ok(())
    }

    pub fn apply(&self, b: &Block) -> Result<Self> {
        ensure(
            b.height == self.height + 1 && b.height <= H + 2 && b.previous == self.tip,
            "wrong fork parent or height",
        )?;
        ensure(
            b.timestamp.checked_sub(self.time) == Some(u32::try_from(TARGET_SECONDS)?),
            "invalid spacing",
        )?;
        let work = hex::decode(&b.work)?;
        ensure(hex::encode(&work) == b.work, "noncanonical work")?;
        let parent = eq21_miner::merged::verify(&work, b.id()?, b.height - H, self.parent)?;
        self.transition(b, parent)
    }

    // Work is verified before entering this function. Tests also exercise payment
    // rules directly so a stale solution cannot hide a broken input check.
    fn transition(&self, b: &Block, parent: Id) -> Result<Self> {
        let mut next = self.clone();
        let (fees, nfs) = match &b.action {
            Action::Split {
                send,
                amount,
                destination,
                shield,
                deposit,
                bundle,
            } => {
                ensure(self.height == H, "deposit already processed")?;
                let out = output(*amount, destination)?;
                let tx = hash(b"EQ21/send/v1\0", (send, amount, destination))?;
                next.consume(send, Payment::Transparent(&out), tx, "transparent")?;
                next.create(b, tx, out, "transparent", &[send.input()?.to_string()])?;
                let bytes = hex::decode(bundle)?;
                ensure(hex::encode(&bytes) == *bundle, "noncanonical shield")?;
                let verified = check_shield(&bytes, *deposit)?;
                let effects = verified.effects;
                let tx = hash(b"EQ21/shield/v1\0", (shield, deposit, effects))?;
                next.consume(
                    shield,
                    Payment::Shield {
                        amount: *deposit,
                        effects,
                    },
                    tx,
                    "shield",
                )?;
                next.deposit = Some((*deposit, bytes));
                (2 * FEE, verified.nullifiers)
            }
            Action::Withdraw {
                amount,
                destination,
                bundle,
            } => {
                let (deposit, shield) = self.deposit.as_ref().ok_or("missing shield")?;
                ensure(
                    amount.checked_add(FEE) == Some(*deposit),
                    "wrong withdrawal amount",
                )?;
                let out = output(*amount, destination)?;
                let bytes = hex::decode(bundle)?;
                ensure(hex::encode(&bytes) == *bundle, "noncanonical withdrawal")?;
                let verified =
                    check_spend(&bytes, shield, *deposit, FEE, out.script_pubkey.as_bytes())?;
                let tx = hash(b"EQ21/exit/v1\0", verified.effects)?;
                next.create(b, tx, out, "withdrawal", &[])?;
                next.deposit = None;
                (FEE, verified.nullifiers)
            }
        };
        for nf in nfs {
            ensure(next.nullifiers.insert(nf), "repeated nullifier")?;
        }
        let subsidy = child_subsidy(H, b.height - H);
        ensure(b.reward == subsidy + fees, "wrong mining reward")?;
        next.create(
            b,
            hash(
                b"EQ21/reward/v1\0",
                (b.height, b.reward, &b.miner, &b.previous),
            )?,
            output(b.reward, &b.miner)?,
            "reward",
            &[],
        )?;
        next.rewards = self
            .rewards
            .checked_add(b.reward)
            .ok_or("reward overflow")?;
        next.issued = self
            .issued
            .checked_add(subsidy)
            .ok_or("issuance overflow")?;
        let total = sum(&next.coins)?
            .checked_add(next.shielded())
            .ok_or("total overflow")?;
        ensure(
            Some(total) == self.initial.checked_add(next.issued) && total <= CAP,
            "supply mismatch",
        )?;
        next.height = b.height;
        next.time = b.timestamp;
        next.tip = hex::encode(b.id()?);
        next.parent = parent;
        Ok(next)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const RAW: &[u8] = include_bytes!("../../../../fixtures/bitcoin-history.hex");
    fn pair() -> Result<(Block, Block)> {
        Ok((
            serde_json::from_slice(include_bytes!("../../../../fixtures/fork/103.json"))?,
            serde_json::from_slice(include_bytes!("../../../../fixtures/fork/104.json"))?,
        ))
    }

    #[test]
    fn direct_spends_preserve_original_outpoints_and_history() -> Result<()> {
        let initial = Ledger::start(RAW)?;
        let (first, second) = pair()?;
        let send = initial.inherited;
        let shield = OutPoint::new(send.txid, 1);
        assert_eq!(first.previous, ANCHOR);
        assert_eq!(first.height, H + 1);
        assert_eq!(initial.spendable(send)?.value.to_sat(), 3_000_000_000);
        assert_eq!(initial.spendable(shield)?.value.to_sat(), 1_999_990_000);
        let source = initial.trace(send)?["inputs"][0]
            .as_str()
            .ok_or("missing source")?
            .parse()?;
        assert_eq!(initial.trace(source)?["height"], 1);
        assert_eq!(
            initial.trace(source)?["spent_by"]["txid"],
            send.txid.to_string()
        );
        assert!(initial.spendable(source).is_err());
        let paid = initial.apply(&first)?;
        assert_eq!(paid.shielded(), 1_999_980_000);
        assert!(!paid.coins.contains_key(&send) && !paid.coins.contains_key(&shield));
        assert_eq!(paid.trace(send)?["spent_by"]["kind"], "transparent");
        assert_eq!(paid.trace(shield)?["spent_by"]["kind"], "shield");
        assert!(paid.apply(&first).is_err());
        let end = paid.apply(&second)?;
        assert_eq!(end.height, 104);
        assert_eq!(end.nullifiers.len(), 4);
        assert_eq!(end.shielded(), 0);
        assert_eq!(end.rewards, 416_696_666);
        assert_eq!(sum(&end.coins)?, 10_416_666_666);
        assert!(end
            .coins
            .values()
            .any(|c| c.output.value.to_sat() == 1_999_970_000));
        assert!(end
            .coins
            .values()
            .any(|c| c.output.value.to_sat() == 2_999_990_000));
        assert!(end.apply(&second).is_err());
        println!("Bitcoin {ANCHOR} -> EQ21 {} -> {}", paid.tip, end.tip);
        Ok(())
    }

    #[test]
    fn reject_invalid_payments_even_before_work_checks() -> Result<()> {
        let ledger = Ledger::start(RAW)?;
        let (first, second) = pair()?;
        let mut b = first.clone();
        let Action::Split { send, shield, .. } = &mut b.action else {
            panic!("expected direct payment")
        };
        *shield = send.clone();
        assert_eq!(
            ledger
                .transition(&b, ledger.parent)
                .err()
                .ok_or("duplicate authorized")?
                .to_string(),
            "missing or spent input"
        );
        let immature = ledger
            .coins
            .iter()
            .find(|(_, c)| c.coinbase)
            .ok_or("missing coinbase")?
            .0;
        let mut b = first.clone();
        if let Action::Split { send, .. } = &mut b.action {
            send.txid = immature.txid.to_string();
            send.vout = immature.vout;
        }
        assert_eq!(
            ledger
                .transition(&b, ledger.parent)
                .err()
                .ok_or("immature spend")?
                .to_string(),
            "immature coinbase"
        );
        let mut changed = first.clone();
        if let Action::Split { destination, .. } = &mut changed.action {
            *destination = hex::encode(test_destination(8).as_bytes());
        }
        assert!(ledger.transition(&changed, ledger.parent).is_err());
        assert!(ledger.transition(&second, ledger.parent).is_err());
        let mut rich = first.clone();
        rich.reward += 1;
        assert_eq!(
            ledger
                .transition(&rich, ledger.parent)
                .err()
                .ok_or("overpayment")?
                .to_string(),
            "wrong mining reward"
        );
        let mut wrong = first.clone();
        wrong.previous = "00".repeat(32);
        assert!(ledger.apply(&wrong).is_err());
        let mut changed = second;
        if let Action::Withdraw { destination, .. } = &mut changed.action {
            *destination = hex::encode(test_destination(7).as_bytes());
        }
        let after = ledger.apply(&first)?;
        assert!(after.transition(&changed, after.parent).is_err());
        assert_eq!(sum(&ledger.coins)?, 10_000_000_000);
        Ok(())
    }
}
