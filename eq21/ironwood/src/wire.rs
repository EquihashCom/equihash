//! Fixed two-action subset of the V6 Ironwood bundle encoding. Only the
//! public bundle crosses the wire. The outer signature domains are lab-only.
use super::{
    effects, nullifiers, validate, verify_shield, verify_spend, Anchor, Authorized,
    ExtractedNoteCommitment, Flags, Payment, Receipt, IRON,
};
use orchard::{
    note::{Nullifier, TransmittedNoteCiphertext},
    note_encryption::{NoteBytesData, ENC_CIPHERTEXT_SIZE},
    primitives::redpallas::VerificationKey,
    value::ValueCommitment,
    Action, Proof,
};
use std::io::Read;

const ACTION_LEN: usize = 5 * 32 + ENC_CIPHERTEXT_SIZE + 80;
const PROOF_LEN: usize = Proof::expected_proof_size(2);
const _: () = assert!(PROOF_LEN >= 253 && PROOF_LEN <= u16::MAX as usize);
const PROOF_PREFIX: [u8; 3] = [0xfd, PROOF_LEN as u8, (PROOF_LEN >> 8) as u8];
const LEN: usize = 1 + 2 * ACTION_LEN + 1 + 8 + 32 + 3 + PROOF_LEN + 3 * 64;

/// Public effects of one validated bundle. The node must also enforce global
/// nullifier uniqueness across blocks, including padding actions.
#[derive(Debug, PartialEq, Eq)]
pub struct Verified {
    pub effects: [u8; 32],
    pub nullifiers: Vec<[u8; 32]>,
}

impl Receipt {
    /// Encode just the deposit bundle, excluding wallet metadata.
    pub fn shield_bytes(&self) -> Vec<u8> {
        encode(&self.shield)
    }

    /// Encode just the withdrawal bundle without marking the real action.
    pub fn spend_bytes(&self) -> Vec<u8> {
        encode(&self.spend)
    }
}

/// Verify the deposit against an empty tree and the expected claim credit.
pub fn check_shield(bytes: &[u8], deposit: u64) -> Result<Verified, String> {
    let shield = decode(bytes)?;
    let effects = effects(&shield)?;
    verify_shield(&shield, deposit, effects)?;
    Ok(Verified {
        effects,
        nullifiers: nullifiers(&shield),
    })
}

/// Verify the prior deposit and independently derive its two-leaf tree root
/// before accepting a withdrawal to this exact transparent payment.
pub fn check_spend(
    bytes: &[u8],
    shield: &[u8],
    deposit: u64,
    fee: u64,
    destination_script: &[u8],
) -> Result<Verified, String> {
    validate(deposit, fee, destination_script)?;
    let spend = decode(bytes)?;
    let shield = decode(shield)?;
    let outgoing = nullifiers(&spend);
    if nullifiers(&shield).iter().any(|nf| outgoing.contains(nf)) {
        return Err("repeated Ironwood nullifier".into());
    }
    verify_shield(&shield, deposit, effects(&shield)?)?;
    let effects = verify_spend(&spend, &shield, deposit, fee, destination_script)?;
    Ok(Verified {
        effects,
        nullifiers: outgoing,
    })
}

pub(super) fn encode(bundle: &Payment) -> Vec<u8> {
    let mut buf = Vec::with_capacity(LEN);
    buf.push(2);
    for action in bundle.actions() {
        buf.extend(action.cv_net().to_bytes());
        buf.extend(action.nullifier().to_bytes());
        buf.extend(<[u8; 32]>::from(action.rk()));
        buf.extend(action.cmx().to_bytes());
        let note = action.encrypted_note();
        buf.extend(note.epk_bytes);
        buf.extend(note.enc_ciphertext.0);
        buf.extend(note.out_ciphertext);
    }
    buf.push(bundle.flag_byte());
    buf.extend(bundle.value_balance().to_le_bytes());
    buf.extend(bundle.anchor().to_bytes());
    buf.extend(PROOF_PREFIX);
    buf.extend_from_slice(bundle.authorization().proof().as_ref());
    for action in bundle.actions() {
        buf.extend(<[u8; 64]>::from(action.authorization()));
    }
    buf.extend(<[u8; 64]>::from(bundle.authorization().binding_signature()));
    debug_assert_eq!(buf.len(), LEN);
    buf
}

fn field<const N: usize>(input: &mut &[u8]) -> Result<[u8; N], String> {
    let mut bytes = [0u8; N];
    input
        .read_exact(&mut bytes)
        .map_err(|_| "truncated Ironwood bundle")?;
    Ok(bytes)
}

fn action(input: &mut &[u8]) -> Result<Action<()>, String> {
    let cv = Option::from(ValueCommitment::from_bytes(&field(input)?)).ok_or("invalid cv")?;
    let nf = Option::from(Nullifier::from_bytes(&field(input)?)).ok_or("invalid nullifier")?;
    let rk = VerificationKey::try_from(field::<32>(input)?).map_err(|_| "invalid rk")?;
    let cmx =
        Option::from(ExtractedNoteCommitment::from_bytes(&field(input)?)).ok_or("invalid cmx")?;
    let ciphertext = TransmittedNoteCiphertext {
        epk_bytes: field(input)?,
        enc_ciphertext: NoteBytesData(field(input)?),
        out_ciphertext: field(input)?,
    };
    Action::from_parts(nf, rk, cmx, ciphertext, cv, ()).map_err(|e| format!("invalid action {e:?}"))
}

pub(super) fn decode(mut bytes: &[u8]) -> Result<Payment, String> {
    // Neither CompactSize field controls allocation or loop bounds.
    if bytes.len() != LEN || field::<1>(&mut bytes)? != [2] {
        return Err("expected exactly two Ironwood actions and a canonical bundle length".into());
    }
    let first = action(&mut bytes)?;
    let second = action(&mut bytes)?;
    if first.nullifier() == second.nullifier() {
        return Err("duplicate Ironwood nullifier".into());
    }
    let [flag] = field(&mut bytes)?;
    let flags = Flags::from_byte(flag, IRON).ok_or("invalid Ironwood flags")?;
    let balance = i64::from_le_bytes(field(&mut bytes)?);
    let anchor = Option::from(Anchor::from_bytes(field(&mut bytes)?)).ok_or("invalid anchor")?;
    if field::<3>(&mut bytes)? != PROOF_PREFIX {
        return Err("noncanonical Ironwood proof length".into());
    }
    let proof = Proof::new(field::<PROOF_LEN>(&mut bytes)?.to_vec());
    let sig1 = field::<64>(&mut bytes)?;
    let sig2 = field::<64>(&mut bytes)?;
    let binding = field::<64>(&mut bytes)?;
    if !bytes.is_empty() {
        return Err("trailing bytes".into());
    }
    let actions = (
        first.map(|_| sig1.into()),
        vec![second.map(|_| sig2.into())],
    )
        .into();
    Payment::try_from_parts(
        actions,
        flags,
        balance,
        anchor,
        Authorized::from_parts(proof, binding.into()),
        IRON,
    )
    .map_err(|e| format!("invalid Ironwood bundle {e:?}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::roundtrip;

    #[test]
    fn rejects_wrong_sizes_without_proving() {
        let mut data = vec![0u8; LEN + 1];
        data[0] = 2;
        for n in 0..LEN {
            assert!(check_shield(&data[..n], 1).is_err());
        }
        assert!(check_shield(&data, 1).is_err());
        assert!(decode(&data[..LEN]).is_err());
    }

    #[test]
    fn independently_checks_public_bundles() {
        let script = [&[0x76, 0xa9, 0x14][..], &[0x42; 20], &[0x88, 0xac]].concat();
        let deposit = 50_000;
        let fee = 500;
        let receipt = roundtrip(deposit, fee, &script).unwrap();
        let shield = receipt.shield_bytes();
        let spend = receipt.spend_bytes();
        assert_eq!(shield.len(), LEN);
        assert_eq!(spend.len(), LEN);
        assert_eq!(encode(&decode(&shield).unwrap()), shield);
        assert_eq!(encode(&decode(&spend).unwrap()), spend);
        let received = check_shield(&shield, deposit).unwrap();
        assert_eq!(received.effects, receipt.effects);
        assert_eq!(received.nullifiers, receipt.deposit_nullifiers());
        let paid = check_spend(&spend, &shield, deposit, fee, &script).unwrap();
        assert_eq!(paid.effects, receipt.withdrawal);
        assert_eq!(paid.nullifiers, receipt.withdrawal_nullifiers());

        let flags = 1 + 2 * ACTION_LEN;
        let anchor = flags + 1 + 8;
        let proof_len = anchor + 32;
        let signatures = proof_len + 3 + PROOF_LEN;
        // Count, ciphertext, flags, balance, anchor, proof size, proof,
        // both action signatures and the binding signature.
        for i in [
            0,
            1 + 5 * 32,
            flags,
            flags + 1,
            anchor,
            proof_len,
            proof_len + 3,
            signatures,
            signatures + 64,
            signatures + 128,
        ] {
            let mut changed = shield.clone();
            changed[i] ^= 1;
            assert!(check_shield(&changed, deposit).is_err(), "byte {i}");
        }
        let mut duplicate = shield.clone();
        duplicate.copy_within(1..1 + ACTION_LEN, 1 + ACTION_LEN);
        assert!(decode(&duplicate).is_err());
        let mut padded = spend.clone();
        padded.push(0);
        assert!(check_spend(&padded, &shield, deposit, fee, &script).is_err());
        assert!(check_spend(&spend, &shield[..LEN - 1], deposit, fee, &script).is_err());
        let mut wrong_proof = spend.clone();
        wrong_proof[proof_len + 3..signatures].copy_from_slice(&shield[proof_len + 3..signatures]);
        assert!(check_spend(&wrong_proof, &shield, deposit, fee, &script).is_err());
        assert!(check_shield(&shield, deposit + 1).is_err());
        assert!(check_shield(&spend, deposit).is_err());
        assert!(check_spend(&spend, &shield, deposit, fee + 1, &script).is_err());
        let mut destination = script.clone();
        destination[3] ^= 1;
        assert!(check_spend(&spend, &shield, deposit, fee, &destination).is_err());

        // This proof and public value are valid, but the anchor belongs to
        // a different deposit with the exact same amount.
        let other = roundtrip(deposit, fee, &script).unwrap();
        assert_eq!(
            check_spend(&spend, &other.shield_bytes(), deposit, fee, &script).unwrap_err(),
            "incorrect Ironwood withdrawal"
        );
    }
}
