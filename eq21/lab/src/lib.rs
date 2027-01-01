//! Isolated EQ21 exercise. Only the two public regtest UTXOs in fixtures/ exist.
//! This intentionally has no network, seed import, BTC spend or consensus wire format.
use bitcoin::{
    hashes::{sha256, Hash},
    secp256k1::{Secp256k1, SecretKey},
    Address, Network, PrivateKey, ScriptBuf,
};
use serde::{Deserialize, Serialize};
use snapshot_supply::lifetime_bound;

pub type Id = [u8; 32];
pub const FIXTURE: &str = include_str!("../fixtures/snapshot.json");
pub const CLAIM_FEE: u64 = 10_000;
pub const EXIT_FEE: u64 = 10_000;

pub fn digest(bytes: &[u8]) -> Id {
    sha256::Hash::hash(bytes).to_byte_array()
}

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize, Debug)]
#[serde(deny_unknown_fields)]
struct Coin {
    txid: String,
    vout: u32,
    scriptpubkey: String,
    value: u64,
    height: u32,
    prev_mtp: u32,
    coinbase: bool,
}

fn id(value: &str) -> Result<Id, &'static str> {
    let mut bytes = [0; 32];
    hex::decode_to_slice(value, &mut bytes).map_err(|_| "expected a 32-byte ID")?;
    if hex::encode(bytes) != value {
        return Err("noncanonical ID");
    }
    Ok(bytes)
}

impl Coin {
    // RPC display order for txid. Fixed-size fields in this P2WPKH-only exercise.
    fn leaf(&self) -> Result<Id, &'static str> {
        let script = hex::decode(&self.scriptpubkey).map_err(|_| "invalid script")?;
        if script.len() != 22
            || !script.starts_with(&[0, 20])
            || hex::encode(&script) != self.scriptpubkey
        {
            return Err("expected native P2WPKH");
        }
        let mut data = b"EQ21/regtest/leaf/v1\0".to_vec();
        data.extend(id(&self.txid)?);
        data.extend(self.vout.to_le_bytes());
        data.extend(self.value.to_le_bytes());
        data.extend(self.height.to_le_bytes());
        data.extend(self.prev_mtp.to_le_bytes());
        data.push(self.coinbase as u8);
        data.extend(script);
        Ok(digest(&data))
    }
}

#[derive(Deserialize, Debug, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct Snapshot {
    network: String,
    height: u32,
    block_hash: String,
    confirmed_height: u32,
    confirmed_hash: String,
    confirmed_mtp: u32,
    count: u32,
    total_sats: u64,
    utxos: [Coin; 2],
}

fn pair(left: Id, right: Id) -> Id {
    let mut data = b"EQ21/regtest/pair/v1\0".to_vec();
    data.extend(left);
    data.extend(right);
    digest(&data)
}

pub struct Registry {
    snapshot: Snapshot,
    root: Id,
    domain: Id,
}

impl Registry {
    pub fn load(json: &str) -> Result<Self, &'static str> {
        let s: Snapshot = serde_json::from_str(json).map_err(|_| "malformed test snapshot")?;
        if s.network != "regtest"
            || s.count != 2
            || s.height.checked_add(100) != Some(s.confirmed_height)
        {
            return Err("wrong network, count or confirmation depth");
        }
        let [left, right] = &s.utxos;
        if (&left.txid, left.vout) >= (&right.txid, right.vout) {
            return Err("duplicate or unsorted outpoint");
        }
        let mut total = 0u64;
        for c in &s.utxos {
            if c.height == 0
                || c.height > s.height
                || c.prev_mtp > s.confirmed_mtp
                || c.value == 0
                || (c.coinbase && s.confirmed_height - c.height < 100)
            {
                return Err("invalid source output");
            }
            total = total.checked_add(c.value).ok_or("reserve overflow")?;
        }
        if s.total_sats != total {
            return Err("reserve mismatch");
        }
        // Exercise the child monetary model with an artificial H. BTC regtest's
        // own future halving schedule is irrelevant to this lab projection.
        lifetime_bound(s.height, total)?;
        let root = pair(left.leaf()?, right.leaf()?);
        let mut data = b"EQ21/regtest/25s-genesis/v2\0".to_vec();
        data.extend(snapshot_supply::TARGET_SECONDS.to_le_bytes());
        data.extend(s.height.to_le_bytes());
        data.extend(id(&s.block_hash)?);
        data.extend(s.confirmed_height.to_le_bytes());
        data.extend(id(&s.confirmed_hash)?);
        data.extend(s.confirmed_mtp.to_le_bytes());
        data.extend(s.count.to_le_bytes());
        data.extend(s.total_sats.to_le_bytes());
        data.extend(root);
        // The registry is pinned out of band. Never trust a claimant's own root.
        if s != serde_json::from_str::<Snapshot>(FIXTURE).expect("bundled test data") {
            return Err("snapshot differs from pinned regtest capture");
        }
        Ok(Self {
            snapshot: s,
            root,
            domain: digest(&data),
        })
    }

    /// Domain-separate the full-parent trial from recorded synthetic work.
    pub fn with_zcash_parent(mut self) -> Self {
        let mut data = b"EQ21/NU8-local-parent/v1\0".to_vec();
        data.extend(self.domain);
        self.domain = digest(&data);
        self
    }

    pub fn genesis(&self) -> Id {
        self.domain
    }
    pub fn reserve(&self) -> u64 {
        self.snapshot.total_sats
    }
    pub fn genesis_time(&self) -> u32 {
        self.snapshot.confirmed_mtp
    }
    pub fn height(&self) -> u32 {
        self.snapshot.height
    }
    pub fn value(&self, slot: usize) -> u64 {
        self.snapshot.utxos[slot].value
    }

    // Public test-vector key 1. The user never supplies credentials.
    pub fn sign_example(&self, slot: usize, effects: Id) -> Claim {
        let mut claim = Claim {
            coin: self.snapshot.utxos[slot].clone(),
            sibling: self.snapshot.utxos[1 - slot].leaf().unwrap(),
            slot,
            effects,
            fee: CLAIM_FEE,
            expiry: 5,
            signature: String::new(),
        };
        let addr = claim.address().unwrap();
        claim.signature = bip322::sign_simple(
            &addr,
            claim.challenge(self.domain).unwrap(),
            &[test_key(1)],
            None,
        )
        .unwrap()
        .to_string();
        claim
    }

    pub fn authorize(
        &self,
        claim: &Claim,
        effects: Id,
        deposit: u64,
        height: u32,
    ) -> Result<Id, &'static str> {
        let leaf = claim.coin.leaf()?;
        let root = match claim.slot {
            0 => pair(leaf, claim.sibling),
            1 => pair(claim.sibling, leaf),
            _ => return Err("invalid index"),
        };
        if root != self.root {
            return Err("invalid membership");
        }
        if height == 0 || height > claim.expiry {
            return Err("claim outside validity window");
        }
        if effects != claim.effects
            || deposit == 0
            || deposit.checked_add(claim.fee) != Some(claim.coin.value)
        {
            return Err("wrong effect or accounting");
        }
        let proof = bip322::verify_simple(
            &claim.address()?,
            claim.challenge(self.domain)?,
            &claim.signature,
        );
        if !proof.is_valid_unconstrained() {
            return Err("claim authorization failed");
        }
        Ok(leaf)
    }
}

fn test_key(i: u8) -> PrivateKey {
    let mut data = [0; 32];
    data[31] = i;
    PrivateKey::new(SecretKey::from_slice(&data).unwrap(), Network::Regtest)
}

pub fn test_destination(index: u8) -> ScriptBuf {
    ScriptBuf::new_p2pkh(&test_key(index).public_key(&Secp256k1::new()).pubkey_hash())
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Claim {
    coin: Coin,
    sibling: Id,
    slot: usize,
    effects: Id,
    fee: u64,
    expiry: u32,
    signature: String,
}

impl Claim {
    fn address(&self) -> Result<Address, &'static str> {
        let script = ScriptBuf::from_hex(&self.coin.scriptpubkey).map_err(|_| "bad script")?;
        Address::from_script(&script, Network::Regtest).map_err(|_| "unknown address")
    }

    fn challenge(&self, domain: Id) -> Result<String, &'static str> {
        Ok(format!(
            "EQ21 regtest claim v1\nchain={}\nleaf={}\nfee={}\nexpiry={}\neffects={}",
            hex::encode(domain),
            hex::encode(self.coin.leaf()?),
            self.fee,
            self.expiry,
            hex::encode(self.effects)
        ))
    }

    pub fn fee(&self) -> u64 {
        self.fee
    }
    pub fn commitment(&self, domain: Id) -> Id {
        let mut raw = self.challenge(domain).unwrap().into_bytes();
        raw.extend(self.sibling);
        raw.extend(self.signature.as_bytes());
        digest(&raw)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn sample() -> (Registry, Claim) {
        let reg = Registry::load(FIXTURE).unwrap();
        let claim = reg.sign_example(0, [9; 32]);
        (reg, claim)
    }

    #[test]
    fn each_outpoint_requires_its_own_authorization() {
        let (reg, one) = sample();
        let first = reg
            .authorize(&one, [9; 32], reg.value(0) - CLAIM_FEE, 1)
            .unwrap();
        let mut two = reg.sign_example(1, [9; 32]);
        assert_ne!(
            first,
            reg.authorize(&two, [9; 32], reg.value(1) - CLAIM_FEE, 1)
                .unwrap()
        );
        two.signature = one.signature;
        assert!(reg
            .authorize(&two, [9; 32], reg.value(1) - CLAIM_FEE, 1)
            .is_err());
    }

    #[test]
    fn change_network_fee_effect_proof_or_expiry() {
        let (mut reg, c) = sample();
        let net = reg.value(0) - CLAIM_FEE;
        let mut altered = c.clone();
        altered.sibling[0] ^= 1;
        assert_eq!(
            reg.authorize(&altered, [9; 32], net, 1),
            Err("invalid membership")
        );
        assert!(reg.authorize(&c, [9; 32], net + 1, 1).is_err());
        assert!(reg.authorize(&c, [9; 32], net, 6).is_err());
        let mut altered = c.clone();
        altered.effects = [8; 32];
        assert_eq!(
            reg.authorize(&altered, [8; 32], net, 1),
            Err("claim authorization failed")
        );
        altered = c.clone();
        altered.fee += 1;
        assert_eq!(
            reg.authorize(&altered, [9; 32], net - 1, 1),
            Err("claim authorization failed")
        );
        reg.domain[0] ^= 1;
        assert_eq!(
            reg.authorize(&c, [9; 32], net, 1),
            Err("claim authorization failed")
        );
    }

    #[test]
    fn reject_untrusted_snapshot() {
        for (key, value) in [
            ("network", serde_json::json!("main")),
            ("total_sats", serde_json::json!(10000000001u64)),
            ("confirmed_height", serde_json::json!(201)),
            ("block_hash", serde_json::json!("00".repeat(32))),
        ] {
            let mut blob: serde_json::Value = serde_json::from_str(FIXTURE).unwrap();
            blob[key] = value;
            assert!(Registry::load(&blob.to_string()).is_err());
        }
        let mut blob: serde_json::Value = serde_json::from_str(FIXTURE).unwrap();
        blob["utxos"][1] = blob["utxos"][0].clone();
        assert_eq!(
            Registry::load(&blob.to_string()).err(),
            Some("duplicate or unsorted outpoint")
        );
    }
}
