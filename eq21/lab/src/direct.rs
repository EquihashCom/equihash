//! One-input EQ21 regtest spends of inherited P2WPKH and compressed P2PKH outputs.
//! The caller resolves the UTXO, enforces maturity and consumes it exactly
//! once. Shield effects must come from a separately verified Ironwood bundle.
use bitcoin::{
    absolute,
    consensus::serialize,
    ecdsa,
    secp256k1::{ecdsa::Signature, Message, Secp256k1, SecretKey},
    transaction, CompressedPublicKey, OutPoint, ScriptBuf, Sequence, Transaction, TxIn, TxOut,
    Witness,
};
use serde::{Deserialize, Serialize};
use snapshot_supply::CAP;

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Spend {
    pub txid: String,
    pub vout: u32,
    pub pubkey: String,
    pub sig: String,
}

#[derive(Clone, Copy)]
pub enum Payment<'a> {
    Transparent(&'a TxOut),
    Shield { amount: u64, effects: [u8; 32] },
}

// The fork domain and the output kind are explicit. OutPoint and TxOut use
// Bitcoin consensus bytes, including CompactSize-prefixed scripts.
fn message(
    fork: [u8; 32],
    prev: OutPoint,
    coin: &TxOut,
    payment: Payment<'_>,
    fee: u64,
) -> Result<Message, String> {
    if prev.is_null() || coin.value.to_sat() > CAP {
        return Err("invalid input outpoint or value".into());
    }
    let mut bytes = b"EQ21/regtest/direct-spend/v1\0".to_vec();
    bytes.extend(fork);
    bytes.extend(serialize(&prev));
    bytes.extend(serialize(coin));
    bytes.extend(fee.to_le_bytes());
    let amount = match payment {
        Payment::Transparent(output) => {
            if !output.script_pubkey.is_p2pkh() && !output.script_pubkey.is_p2wpkh() {
                return Err("unsupported transparent destination".into());
            }
            bytes.push(0);
            bytes.extend(serialize(output));
            output.value.to_sat()
        }
        Payment::Shield { amount, effects } => {
            bytes.push(1);
            bytes.extend(amount.to_le_bytes());
            bytes.extend(effects);
            amount
        }
    };
    if amount == 0 || amount.checked_add(fee) != Some(coin.value.to_sat()) {
        return Err("spend does not conserve input value".into());
    }
    Ok(Message::from_digest(super::digest(&bytes)))
}

// Match the complete locking script before signing or verifying. The wire
// carries only a compressed public key, even for legacy P2PKH.
fn check_owner(coin: &TxOut, key: &CompressedPublicKey) -> Result<(), String> {
    let expected = if coin.script_pubkey.is_p2wpkh() {
        ScriptBuf::new_p2wpkh(&key.wpubkey_hash())
    } else if coin.script_pubkey.is_p2pkh() {
        ScriptBuf::new_p2pkh(&key.pubkey_hash())
    } else {
        return Err("unsupported inherited output script".into());
    };
    if expected != coin.script_pubkey {
        return Err("wrong key for inherited output".into());
    }
    Ok(())
}

/// Only the public regtest vector can be signed by this lab helper.
pub fn sign_example(
    fork: [u8; 32],
    prev: OutPoint,
    coin: &TxOut,
    payment: Payment<'_>,
    fee: u64,
) -> Result<Spend, String> {
    sign_with_key(fork, prev, coin, payment, fee, &super::test_key(1).inner)
}

/// Authorize a single EQ21 payment with a caller-owned disposable test key.
/// The trusted UTXO and, for shielding, verified bundle effects come from the caller.
pub fn sign_with_key(
    fork: [u8; 32],
    prev: OutPoint,
    coin: &TxOut,
    payment: Payment<'_>,
    fee: u64,
    key: &SecretKey,
) -> Result<Spend, String> {
    let secp = Secp256k1::signing_only();
    let public = CompressedPublicKey(key.public_key(&secp));
    check_owner(coin, &public)?;
    let msg = message(fork, prev, coin, payment, fee)?;
    Ok(Spend {
        txid: prev.txid.to_string(),
        vout: prev.vout,
        pubkey: hex::encode(public.to_bytes()),
        sig: hex::encode(secp.sign_ecdsa(&msg, key).serialize_der()),
    })
}

impl Spend {
    pub fn input(&self) -> Result<OutPoint, String> {
        super::id(&self.txid)?;
        let txid = self.txid.parse().map_err(|_| "invalid transaction ID")?;
        let prev = OutPoint::new(txid, self.vout);
        if prev.is_null() {
            return Err("coinbase input".into());
        }
        Ok(prev)
    }

    fn witness(&self) -> Result<(CompressedPublicKey, Signature), String> {
        if self.pubkey.len() != 66 || !(16..=144).contains(&self.sig.len()) {
            return Err("invalid witness length".into());
        }
        let key =
            CompressedPublicKey::from_slice(&hex::decode(&self.pubkey).map_err(|_| "bad key")?)
                .map_err(|e| e.to_string())?;
        let mut sig = Signature::from_der(&hex::decode(&self.sig).map_err(|_| "bad signature")?)
            .map_err(|e| e.to_string())?;
        // Compare with the input after normalization so high-S signatures fail.
        sig.normalize_s();
        if hex::encode(key.to_bytes()) != self.pubkey
            || hex::encode(sig.serialize_der()) != self.sig
        {
            return Err("noncanonical spend witness".into());
        }
        Ok((key, sig))
    }

    pub fn verify(
        &self,
        fork: [u8; 32],
        coin: &TxOut,
        payment: Payment<'_>,
        fee: u64,
    ) -> Result<(), String> {
        let (key, sig) = self.witness()?;
        check_owner(coin, &key)?;
        let msg = message(fork, self.input()?, coin, payment, fee)?;
        Secp256k1::verification_only()
            .verify_ecdsa(&msg, &sig, &key.0)
            .map_err(|_| "invalid EQ21 spend signature".into())
    }

    /// P2WPKH negative control for Bitcoin Core testmempoolaccept. Keep the same
    /// signature and add the Bitcoin SIGHASH_ALL marker without re-signing.
    pub fn bitcoin_probe(&self, output: TxOut) -> Result<String, String> {
        let (key, sig) = self.witness()?;
        let tx = Transaction {
            version: transaction::Version::TWO,
            lock_time: absolute::LockTime::ZERO,
            input: vec![TxIn {
                previous_output: self.input()?,
                script_sig: ScriptBuf::new(),
                sequence: Sequence::MAX,
                witness: Witness::p2wpkh(&ecdsa::Signature::sighash_all(sig), &key.0),
            }],
            output: vec![output],
        };
        Ok(hex::encode(serialize(&tx)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{test_destination, test_key};
    use bitcoin::{consensus::deserialize, sighash::SighashCache, Amount, EcdsaSighashType};

    const FORK: [u8; 32] = [7; 32];
    const FEE: u64 = 10_000;

    fn fixture() -> (OutPoint, TxOut, TxOut) {
        let prev = OutPoint::new(
            "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
                .parse()
                .unwrap(),
            1,
        );
        let key = test_key(1).public_key(&Secp256k1::new());
        let coin = TxOut {
            value: Amount::from_sat(100_000),
            script_pubkey: ScriptBuf::new_p2wpkh(&key.wpubkey_hash().unwrap()),
        };
        let output = TxOut {
            value: Amount::from_sat(90_000),
            script_pubkey: test_destination(2),
        };
        (prev, coin, output)
    }

    #[test]
    fn reject_replay_both_directions() -> Result<(), String> {
        let (prev, coin, output) = fixture();
        let payment = Payment::Transparent(&output);
        let mut spend = sign_example(FORK, prev, &coin, payment, FEE)?;
        spend.verify(FORK, &coin, payment, FEE)?;
        let raw = hex::decode(spend.bitcoin_probe(output.clone())?).unwrap();
        let tx: Transaction = deserialize(&raw).unwrap();
        assert_eq!(tx.input[0].previous_output, prev);
        assert_eq!(tx.output, vec![output.clone()]);
        let (key, sig) = spend.witness()?;
        assert_eq!(
            tx.input[0].witness[0],
            ecdsa::Signature::sighash_all(sig).to_vec()
        );
        assert_eq!(tx.input[0].witness[1], key.to_bytes());

        let btc_msg = Message::from(
            SighashCache::new(&tx)
                .p2wpkh_signature_hash(0, &coin.script_pubkey, coin.value, EcdsaSighashType::All)
                .unwrap(),
        );
        let secp = Secp256k1::new();
        assert!(secp.verify_ecdsa(&btc_msg, &sig, &key.0).is_err());
        let bitcoin_sig = secp.sign_ecdsa(&btc_msg, &test_key(1).inner);
        secp.verify_ecdsa(&btc_msg, &bitcoin_sig, &key.0).unwrap();
        spend.sig = hex::encode(bitcoin_sig.serialize_der());
        assert!(spend.verify(FORK, &coin, payment, FEE).is_err());
        Ok(())
    }

    #[test]
    fn bind_fork_outpoint_owner_and_effects() -> Result<(), String> {
        let (prev, coin, output) = fixture();
        let shield = |effect| Payment::Shield {
            amount: 90_000,
            effects: [effect; 32],
        };
        let payment = shield(2);
        // Independently serialized vector, including the wire-order txid.
        assert_eq!(
            hex::encode(message(FORK, prev, &coin, payment, FEE)?.as_ref()),
            "7d578579417e5a73e59a81f582ef5d0651aeb408d132158caab04c507447edb9"
        );
        let spend = sign_example(FORK, prev, &coin, payment, FEE)?;
        spend.verify(FORK, &coin, payment, FEE)?;
        assert!(spend.verify([8; 32], &coin, payment, FEE).is_err());
        assert!(spend.verify(FORK, &coin, shield(3), FEE).is_err());
        assert!(spend
            .verify(FORK, &coin, Payment::Transparent(&output), FEE)
            .is_err());
        let mut wrong = spend.clone();
        wrong.vout += 1;
        assert!(wrong.verify(FORK, &coin, payment, FEE).is_err());
        wrong = spend.clone();
        wrong.txid = "cd".repeat(32);
        assert!(wrong.verify(FORK, &coin, payment, FEE).is_err());
        wrong = spend.clone();
        wrong.pubkey = test_key(2).public_key(&Secp256k1::new()).to_string();
        assert!(wrong.verify(FORK, &coin, payment, FEE).is_err());
        let mut other_coin = coin.clone();
        other_coin.value = Amount::from_sat(100_001);
        assert!(spend.verify(FORK, &other_coin, payment, FEE + 1).is_err());
        let mut script = coin.script_pubkey.to_bytes();
        script[2] ^= 1;
        other_coin = coin.clone();
        other_coin.script_pubkey = ScriptBuf::from_bytes(script);
        assert!(spend.verify(FORK, &other_coin, payment, FEE).is_err());
        assert!(sign_example(FORK, prev, &other_coin, payment, FEE).is_err());
        Ok(())
    }

    #[test]
    fn authorize_real_shield_with_a_different_owner() -> Result<(), String> {
        use eq21_ironwood::{check_shield, shield_to, Receiver};

        let (prev, mut legacy, output) = fixture();
        let key = test_key(42);
        let public = key.public_key(&Secp256k1::new());
        legacy.script_pubkey = ScriptBuf::new_p2pkh(&public.pubkey_hash());
        let witness = TxOut {
            value: legacy.value,
            script_pubkey: ScriptBuf::new_p2wpkh(&public.wpubkey_hash().unwrap()),
        };
        let receiver = Receiver::generate()?;
        let amount = output.value.to_sat();
        let bundle = shield_to(&receiver.address(), amount)?;
        let effects = check_shield(&bundle, amount)?.effects;
        let payment = Payment::Shield { amount, effects };
        for (coin, other) in [(&legacy, &witness), (&witness, &legacy)] {
            assert!(sign_example(FORK, prev, coin, payment, FEE).is_err());
            let spend = sign_with_key(FORK, prev, coin, payment, FEE, &key.inner)?;
            spend.verify(FORK, coin, payment, FEE)?;
            assert!(spend.verify(FORK, other, payment, FEE).is_err());
            assert!(spend.verify([8; 32], coin, payment, FEE).is_err());
            let mut changed = effects;
            changed[0] ^= 1;
            let altered = Payment::Shield {
                amount,
                effects: changed,
            };
            assert!(spend.verify(FORK, coin, altered, FEE).is_err());
        }
        let receipt = receiver.withdraw(&bundle, amount, FEE, output.script_pubkey.as_bytes())?;
        assert_eq!(receipt.withdrawn, 80_000);
        Ok(())
    }

    #[test]
    fn reject_legacy_replay_and_unsupported_scripts() -> Result<(), String> {
        let (prev, mut coin, output) = fixture();
        let secp = Secp256k1::new();
        let key = test_key(43);
        let public = key.public_key(&secp);
        coin.script_pubkey = ScriptBuf::new_p2pkh(&public.pubkey_hash());
        let payment = Payment::Transparent(&output);
        let spend = sign_with_key(FORK, prev, &coin, payment, FEE, &key.inner)?;
        spend.verify(FORK, &coin, payment, FEE)?;

        let bitcoin = Transaction {
            version: transaction::Version::TWO,
            lock_time: absolute::LockTime::ZERO,
            input: vec![TxIn {
                previous_output: prev,
                ..Default::default()
            }],
            output: vec![output.clone()],
        };
        let msg = Message::from(
            SighashCache::new(&bitcoin)
                .legacy_signature_hash(0, &coin.script_pubkey, EcdsaSighashType::All.to_u32())
                .unwrap(),
        );
        let (_, eq_sig) = spend.witness()?;
        assert!(secp.verify_ecdsa(&msg, &eq_sig, &public.inner).is_err());
        let bitcoin_sig = secp.sign_ecdsa(&msg, &key.inner);
        secp.verify_ecdsa(&msg, &bitcoin_sig, &public.inner)
            .unwrap();
        let replay = Spend {
            sig: hex::encode(bitcoin_sig.serialize_der()),
            ..spend.clone()
        };
        assert!(replay.verify(FORK, &coin, payment, FEE).is_err());

        let uncompressed = bitcoin::PublicKey::new_uncompressed(public.inner);
        let mut trailing = coin.script_pubkey.clone();
        trailing.push_opcode(bitcoin::opcodes::all::OP_NOP);
        for script in [
            ScriptBuf::new_p2pkh(&uncompressed.pubkey_hash()),
            ScriptBuf::new_p2pk(&public),
            coin.script_pubkey.to_p2sh(),
            trailing,
        ] {
            coin.script_pubkey = script;
            assert!(sign_with_key(FORK, prev, &coin, payment, FEE, &key.inner).is_err());
            assert!(spend.verify(FORK, &coin, payment, FEE).is_err());
        }
        Ok(())
    }

    #[test]
    fn canonical_wire_and_value_limits() -> Result<(), String> {
        let (prev, coin, mut output) = fixture();
        let mut spend = sign_example(FORK, prev, &coin, Payment::Transparent(&output), FEE)?;
        let mut wire = serde_json::to_value(&spend).unwrap();
        wire["amount"] = 100_000.into();
        assert!(serde_json::from_value::<Spend>(wire).is_err());
        output.script_pubkey = test_destination(3);
        assert!(spend
            .verify(FORK, &coin, Payment::Transparent(&output), FEE)
            .is_err());
        spend.txid.make_ascii_uppercase();
        assert!(spend.input().is_err());
        spend.txid = prev.txid.to_string();
        spend.sig.push_str("01");
        assert!(spend.witness().is_err());
        for amount in [0, 1, u64::MAX] {
            output.value = Amount::from_sat(amount);
            assert!(sign_example(FORK, prev, &coin, Payment::Transparent(&output), FEE).is_err());
        }
        Ok(())
    }
}
