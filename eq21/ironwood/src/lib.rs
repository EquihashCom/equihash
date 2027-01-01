//! A single-use Ironwood wallet and verifier for the offline EQ21 lab.
//!
//! This exercises real bundles against a new, empty note tree. The lab signature
//! digests below do not implement Zcash transaction serialization or consensus.
#![forbid(unsafe_code)]

use incrementalmerkletree::{frontier::CommitmentTree, witness::IncrementalWitness};
use orchard::{
    builder::{Builder, BundleType},
    bundle::{Authorized, BundleVersion, Flags, TxVersion},
    circuit::{ProvingKey, VerifyingKey},
    keys::{FullViewingKey, Scope, SpendAuthorizingKey, SpendingKey},
    note::{ExtractedNoteCommitment, NoteVersion},
    tree::{Anchor, MerkleHashOrchard, MerklePath},
    value::NoteValue,
    Bundle,
};
use rand::{
    rngs::{StdRng, SysRng},
    Rng, SeedableRng,
};
use std::sync::LazyLock;

mod wire;
pub use wire::{check_shield, check_spend, Verified};

type Payment = Bundle<Authorized, i64>;
const IRON: BundleVersion = BundleVersion::ironwood_v3();
const MAX_MONEY: u64 = 21_000_000 * 100_000_000;
static PROVER: LazyLock<ProvingKey> = LazyLock::new(|| ProvingKey::build(IRON.circuit_version()));
static VERIFIER: LazyLock<VerifyingKey> =
    LazyLock::new(|| VerifyingKey::build(IRON.circuit_version()));

/// Verified public effects only. No spending keys or note openings are retained.
#[derive(Clone, Debug)]
#[non_exhaustive]
pub struct Receipt {
    pub deposit: u64,
    pub withdrawn: u64,
    /// V6 effects commitment of the deposit, for the outer claim authorization.
    pub effects: [u8; 32],
    /// The recovered note's nullifier, for the lab's spent set.
    pub nullifier: [u8; 32],
    /// Signed digest of the withdrawal bundle, payment, fee and destination.
    pub withdrawal: [u8; 32],
    shield: Payment,
    spend: Payment,
    spent_note: [u8; 32],
}

impl Receipt {
    /// Recheck the deposit proof, every signature and the public claim input.
    pub fn verify_deposit(&self) -> Result<(), String> {
        verify_shield(&self.shield, self.deposit, self.effects)
    }

    /// All nullifiers, including those on padding actions.
    pub fn deposit_nullifiers(&self) -> Vec<[u8; 32]> {
        nullifiers(&self.shield)
    }

    /// All nullifiers, including those on padding actions.
    pub fn withdrawal_nullifiers(&self) -> Vec<[u8; 32]> {
        nullifiers(&self.spend)
    }

    /// Recheck the proofs and the exact proposed transparent payment.
    pub fn verify_destination(&self, destination_script: &[u8]) -> Result<(), String> {
        let fee = self
            .deposit
            .checked_sub(self.withdrawn)
            .ok_or("invalid withdrawal")?;
        validate(self.deposit, fee, destination_script)?;
        self.verify_deposit()?;
        if self.nullifier != self.spent_note
            || self
                .withdrawal_nullifiers()
                .iter()
                .filter(|&&nf| nf == self.nullifier)
                .count()
                != 1
        {
            return Err("receipt does not match the verified bundles".into());
        }
        let digest = verify_spend(
            &self.spend,
            &self.shield,
            self.deposit,
            fee,
            destination_script,
        )?;
        if self.withdrawal != digest {
            return Err("withdrawal digest mismatch".into());
        }
        Ok(())
    }
}

fn nullifiers(bundle: &Payment) -> Vec<[u8; 32]> {
    bundle
        .actions()
        .iter()
        .map(|a| a.nullifier().to_bytes())
        .collect()
}

fn validate(deposit: u64, fee: u64, script: &[u8]) -> Result<(), String> {
    if deposit > MAX_MONEY || deposit <= fee {
        return Err("deposit must be in range and cover a positive payment after fees".into());
    }
    if script.len() != 25
        || !script.starts_with(&[0x76, 0xa9, 0x14])
        || !script.ends_with(&[0x88, 0xac])
    {
        return Err("expected a P2PKH script".into());
    }
    Ok(())
}

// Lab-only domain. The two integers are little-endian u64 and the canonical
// P2PKH script is exactly 25 bytes. The bundle commits to the full pool debit.
fn withdrawal_digest(bundle: [u8; 32], amount: u64, fee: u64, script: &[u8]) -> [u8; 32] {
    let hash = blake2b_simd::Params::new()
        .hash_length(32)
        .personal(b"EQ21-withdraw-v1")
        .to_state()
        .update(&bundle)
        .update(&amount.to_le_bytes())
        .update(&fee.to_le_bytes())
        .update(script)
        .finalize();
    hash.as_bytes().try_into().expect("32-byte digest")
}

fn effects(bundle: &Payment) -> Result<[u8; 32], String> {
    bundle
        .commitment(TxVersion::V6)
        .map(Into::into)
        .map_err(|e| format!("bundle commitment failed {e:?}"))
}

fn verify_shield(shield: &Payment, deposit: u64, digest: [u8; 32]) -> Result<(), String> {
    if !(1..=MAX_MONEY).contains(&deposit)
        || shield.bundle_version() != IRON
        || *shield.flags() != Flags::SPENDS_DISABLED
        || *shield.anchor() != Anchor::empty_tree()
        || *shield.value_balance() != -(deposit as i64)
        || effects(shield)? != digest
    {
        return Err("incorrect Ironwood deposit".into());
    }
    verify_bundle(shield, &digest)
}

// Both callers validate the public amounts and the entire deposit first.
fn verify_spend(
    spend: &Payment,
    shield: &Payment,
    deposit: u64,
    fee: u64,
    script: &[u8],
) -> Result<[u8; 32], String> {
    let mut tree = CommitmentTree::<MerkleHashOrchard, 32>::empty();
    for action in shield.actions() {
        tree.append(MerkleHashOrchard::from_cmx(action.cmx()))
            .map_err(|_| "note tree full")?;
    }
    if spend.bundle_version() != IRON
        || *spend.flags() != Flags::OUTPUTS_DISABLED
        || *spend.anchor() != Anchor::from(tree.root())
        || *spend.value_balance() != deposit as i64
    {
        return Err("incorrect Ironwood withdrawal".into());
    }
    let digest = withdrawal_digest(effects(spend)?, deposit - fee, fee, script);
    verify_bundle(spend, &digest)?;
    Ok(digest)
}

fn verify_bundle(bundle: &Payment, digest: &[u8; 32]) -> Result<(), String> {
    bundle
        .verify_proof(&VERIFIER)
        .map_err(|_| "invalid Ironwood proof")?;
    for action in bundle.actions() {
        action
            .rk()
            .verify(digest, action.authorization())
            .map_err(|_| "invalid action signature")?;
    }
    bundle
        .binding_validating_key()
        .verify(digest, bundle.authorization().binding_signature())
        .map_err(|_| "invalid binding signature".into())
}

fn authorize(
    builder: Builder,
    rng: &mut StdRng,
    keys: &[SpendAuthorizingKey],
    digest: impl Fn([u8; 32]) -> [u8; 32],
) -> Result<(Payment, [u8; 32]), String> {
    let (unsigned, _) = builder
        .build::<i64>(&mut *rng)
        .map_err(|e| format!("bundle construction failed {e:?}"))?
        .ok_or("empty bundle")?;
    let commitment = unsigned
        .commitment(TxVersion::V6)
        .map_err(|e| format!("unsigned commitment failed {e:?}"))?
        .into();
    let sighash = digest(commitment);
    let signed = unsigned
        .create_proof(&PROVER, &mut *rng)
        .map_err(|e| format!("proof construction failed {e:?}"))?
        .apply_signatures(rng, sighash, keys)
        .map_err(|e| format!("authorization failed {e:?}"))?;
    Ok((signed, sighash))
}

// The builder shuffles actions. Append every commitment, including padding
// after the wallet's note, and authenticate the recovered note at its index.
fn inclusion(
    bundle: &Payment,
    position: usize,
    cmx: ExtractedNoteCommitment,
) -> Result<(Anchor, MerklePath), String> {
    let mut tree = CommitmentTree::<MerkleHashOrchard, 32>::empty();
    let mut witness: Option<IncrementalWitness<MerkleHashOrchard, 32>> = None;
    for (i, action) in bundle.actions().iter().enumerate() {
        let leaf = MerkleHashOrchard::from_cmx(action.cmx());
        tree.append(leaf).map_err(|_| "note tree full")?;
        if let Some(w) = witness.as_mut() {
            w.append(leaf).map_err(|_| "witness full")?;
        } else if i == position {
            witness = IncrementalWitness::from_tree(tree.clone());
        }
    }
    let root = tree.root().into();
    let path: MerklePath = witness
        .and_then(|w| w.path())
        .ok_or("missing witness")?
        .into();
    if path.root(cmx) != root {
        return Err("recovered note missing from deposit tree".into());
    }
    Ok((root, path))
}

/// Single-use regtest recipient. The secret only lives in the receiving process.
pub struct Receiver(SpendingKey);

impl Receiver {
    pub fn generate() -> Result<Self, String> {
        let mut rng = StdRng::try_from_rng(&mut SysRng).map_err(|_| "OS randomness unavailable")?;
        let mut bytes = [0; 32];
        rng.fill_bytes(&mut bytes);
        Option::<SpendingKey>::from(SpendingKey::from_bytes(bytes))
            .map(Self)
            .ok_or_else(|| "invalid disposable key".into())
    }

    /// Raw Ironwood receiver for the local test network.
    pub fn address(&self) -> [u8; 43] {
        FullViewingKey::from(&self.0)
            .address_at(0u32, Scope::External)
            .to_raw_address_bytes()
    }

    /// Recover a note solely from its public bundle and the local spending key.
    pub fn withdraw(
        self,
        bytes: &[u8],
        deposit: u64,
        fee: u64,
        destination_script: &[u8],
    ) -> Result<Receipt, String> {
        validate(deposit, fee, destination_script)?;
        let shield = wire::decode(bytes)?;
        let effects = effects(&shield)?;
        verify_shield(&shield, deposit, effects)?;
        let withdrawn = deposit - fee;
        let sk = self.0;
        let fvk = FullViewingKey::from(&sk);
        let recipient = fvk.address_at(0u32, Scope::External);
        let mut rng = StdRng::try_from_rng(&mut SysRng).map_err(|_| "OS randomness unavailable")?;
        let mut recovered = shield.decrypt_outputs_with_keys(&[fvk.to_ivk(Scope::External)]);
        if recovered.len() != 1 {
            return Err("expected exactly one incoming note".into());
        }
        let (position, _, note, to, _) = recovered.pop().ok_or("missing note")?;
        if note.version() != NoteVersion::V3
            || note.value() != NoteValue::from_raw(deposit)
            || to != recipient
        {
            return Err("incorrect recovered note".into());
        }
        let (root, path) = inclusion(&shield, position, note.commitment().into())?;
        let nullifier = note.nullifier(&fvk).to_bytes();
        let mut builder = Builder::new(BundleType::DEFAULT, IRON, Flags::OUTPUTS_DISABLED, root)
            .map_err(|e| format!("withdrawal configuration failed {e:?}"))?;
        builder
            .add_spend(fvk, note, path)
            .map_err(|e| format!("spend creation failed {e:?}"))?;
        let (spend, withdrawal) = authorize(
            builder,
            &mut rng,
            &[SpendAuthorizingKey::from(&sk)],
            |commitment| withdrawal_digest(commitment, withdrawn, fee, destination_script),
        )?;
        let receipt = Receipt {
            deposit,
            withdrawn,
            effects,
            nullifier,
            withdrawal,
            shield,
            spend,
            spent_note: nullifier,
        };
        receipt.verify_destination(destination_script)?;
        Ok(receipt)
    }
}

/// Prove a deposit to another process's public receiver. No spending key
/// or note opening is supplied to the sender.
pub fn shield_to(address: &[u8; 43], deposit: u64) -> Result<Vec<u8>, String> {
    if !(1..=MAX_MONEY).contains(&deposit) {
        return Err("deposit out of range".into());
    }
    let recipient = Option::from(orchard::Address::from_raw_address_bytes(address))
        .ok_or("invalid Ironwood receiver")?;
    let mut rng = StdRng::try_from_rng(&mut SysRng).map_err(|_| "OS randomness unavailable")?;
    let mut builder = Builder::new(
        BundleType::DEFAULT,
        IRON,
        Flags::SPENDS_DISABLED,
        Anchor::empty_tree(),
    )
    .map_err(|e| format!("deposit configuration failed {e:?}"))?;
    builder
        .add_output(None, recipient, NoteValue::from_raw(deposit), [0; 512])
        .map_err(|e| format!("output creation failed {e:?}"))?;
    let (shield, effects) = authorize(builder, &mut rng, &[], |commitment| commitment)?;
    verify_shield(&shield, deposit, effects)?;

    Ok(wire::encode(&shield))
}

/// Single-process convenience wrapper for earlier regtest fixtures.
pub fn roundtrip(deposit: u64, fee: u64, destination_script: &[u8]) -> Result<Receipt, String> {
    validate(deposit, fee, destination_script)?;
    let receiver = Receiver::generate()?;
    let shield = shield_to(&receiver.address(), deposit)?;
    receiver.withdraw(&shield, deposit, fee, destination_script)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn destination() -> Vec<u8> {
        [&[0x76, 0xa9, 0x14][..], &[0x42; 20], &[0x88, 0xac]].concat()
    }

    fn with_other_proof(bundle: &Payment, other: &Payment) -> Payment {
        bundle.clone().map_authorization(
            &mut (),
            |_, _, signature| signature,
            |_, auth| {
                Authorized::from_parts(
                    other.authorization().proof().clone(),
                    auth.binding_signature().clone(),
                )
            },
        )
    }

    #[test]
    fn only_the_intended_wallet_recovers_the_note() {
        let receiver = Receiver::generate().unwrap();
        let other = Receiver::generate().unwrap();
        let bytes = shield_to(&receiver.address(), 50_000).unwrap();
        assert!(other.withdraw(&bytes, 50_000, 500, &destination()).is_err());
        let receipt = receiver
            .withdraw(&bytes, 50_000, 500, &destination())
            .unwrap();
        assert_eq!(receipt.shield_bytes(), bytes);
        receipt.verify_destination(&destination()).unwrap();
        assert!(shield_to(&[0; 43], 50_000).is_err());
    }

    #[test]
    fn rejects_invalid_values_and_scripts_before_proving() {
        for (deposit, fee) in [(0, 0), (1, 1), (1, 2), (MAX_MONEY + 1, 0)] {
            assert!(roundtrip(deposit, fee, &destination()).is_err());
        }
        assert!(roundtrip(1, 0, &[]).is_err());
        assert!(roundtrip(1, 0, &[0; 25]).is_err());
    }

    #[test]
    fn proves_recovers_and_spends_then_rejects_changed_payments() {
        let script = destination();
        let mut receipt = roundtrip(50_000, 500, &script).unwrap();
        assert_eq!((receipt.deposit, receipt.withdrawn), (50_000, 49_500));
        receipt.verify_deposit().unwrap();
        receipt.verify_destination(&script).unwrap();
        let mut seen = std::collections::HashSet::new();
        let incoming = receipt.deposit_nullifiers();
        let outgoing = receipt.withdrawal_nullifiers();
        assert_eq!((incoming.len(), outgoing.len()), (2, 2));
        assert!(outgoing.contains(&receipt.nullifier));
        assert!(incoming
            .into_iter()
            .chain(outgoing)
            .all(|nf| seen.insert(nf)));

        let mut wrong_proof = receipt.clone();
        wrong_proof.shield = with_other_proof(&receipt.shield, &receipt.spend);
        assert_eq!(
            wrong_proof.verify_deposit().unwrap_err(),
            "invalid Ironwood proof"
        );
        let mut wrong_proof = receipt.clone();
        wrong_proof.spend = with_other_proof(&receipt.spend, &receipt.shield);
        assert_eq!(
            wrong_proof.verify_destination(&script).unwrap_err(),
            "invalid Ironwood proof"
        );
        receipt.effects[0] ^= 1;
        assert!(receipt.verify_deposit().is_err());
        receipt.effects[0] ^= 1;
        receipt.deposit += 1;
        assert!(receipt.verify_deposit().is_err());
        receipt.deposit -= 1;
        let mut changed = script.clone();
        changed[3] ^= 1;
        assert_eq!(
            receipt.verify_destination(&changed).unwrap_err(),
            "invalid action signature"
        );
        receipt.withdrawn -= 1;
        assert_eq!(
            receipt.verify_destination(&script).unwrap_err(),
            "invalid action signature"
        );
        receipt.withdrawn += 1;
        receipt.withdrawal[0] ^= 1;
        assert!(receipt.verify_destination(&script).is_err());
        receipt.withdrawal[0] ^= 1;
        receipt.nullifier[0] ^= 1;
        assert!(receipt.verify_destination(&script).is_err());
    }
}
