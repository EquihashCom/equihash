//! Reconstruct the spendable Bitcoin state from the complete, pinned Core
//! regtest prefix. Only this small fixture's script and locktime profile is
//! supported. Bitcoin Core separately validates the original blocks.

use bitcoin::{
    absolute, consensus,
    constants::genesis_block,
    ecdsa,
    script::Builder,
    secp256k1::{Message, Secp256k1},
    sighash::SighashCache,
    transaction, Block, CompressedPublicKey, EcdsaSighashType, Network, OutPoint, ScriptBuf,
    Transaction, TxOut,
};
use snapshot_supply::{CAP, COIN};
use std::collections::{BTreeMap, BTreeSet};

const LAST: u32 = 102;
const BLOCK_COUNT: usize = 103;
const MAX_HEX: usize = 8192;
const MATURITY: u32 = 100;

#[derive(Clone, Debug)]
pub struct Coin {
    pub output: TxOut,
    pub height: u32,
    pub coinbase: bool,
}

#[derive(Clone, Debug)]
pub struct History {
    pub height: u32,
    pub tip: String,
    pub time: u32,
    pub utxos: BTreeMap<OutPoint, Coin>,
    pub blocks: Vec<Block>,
}

fn checked_add(sum: u64, value: u64) -> Result<u64, String> {
    sum.checked_add(value)
        .filter(|&v| v <= CAP)
        .ok_or_else(|| "Bitcoin value out of range".into())
}

// The fixture contains a final, single-input native SegWit payment. Check
// ordinary Bitcoin BIP143 authorization against the actual earlier output.
fn spend(tx: &Transaction, coin: &Coin, height: u32) -> Result<u64, String> {
    let [input] = tx.input.as_slice() else {
        return Err("expected one regtest input".into());
    };
    if coin.coinbase && height.checked_sub(coin.height).is_none_or(|n| n < MATURITY) {
        return Err("immature Bitcoin coinbase".into());
    }
    if tx.version != transaction::Version::TWO
        || tx.lock_time != absolute::LockTime::ZERO
        || !input.sequence.is_final()
        || !input.script_sig.is_empty()
        || input.witness.len() != 2
    {
        return Err("unsupported regtest spend".into());
    }
    let sig = ecdsa::Signature::from_slice(&input.witness[0]).map_err(|e| e.to_string())?;
    let mut normalized = sig.signature;
    normalized.normalize_s();
    if sig.sighash_type != EcdsaSighashType::All || sig.signature != normalized {
        return Err("expected low-S SIGHASH_ALL".into());
    }
    let key = CompressedPublicKey::from_slice(&input.witness[1]).map_err(|e| e.to_string())?;
    let output = &coin.output;
    if input.witness[1] != key.to_bytes()
        || ScriptBuf::new_p2wpkh(&key.wpubkey_hash()) != output.script_pubkey
    {
        return Err("Bitcoin input key mismatch".into());
    }
    let hash = SighashCache::new(tx)
        .p2wpkh_signature_hash(0, &output.script_pubkey, output.value, sig.sighash_type)
        .map_err(|e| e.to_string())?;
    Secp256k1::verification_only()
        .verify_ecdsa(&Message::from(hash), &sig.signature, &key.0)
        .map_err(|_| "invalid inherited Bitcoin signature")?;
    Ok(output.value.to_sat())
}

fn connect(
    block: &Block,
    height: u32,
    utxos: &mut BTreeMap<OutPoint, Coin>,
    seen: &mut BTreeSet<bitcoin::Txid>,
) -> Result<(), String> {
    let Some((reward, payments)) = block.txdata.split_first() else {
        return Err("empty Bitcoin block".into());
    };
    let prefix = Builder::new().push_int(i64::from(height)).into_script();
    if !reward.is_coinbase()
        || reward.version != transaction::Version::TWO
        || reward.lock_time.to_consensus_u32().checked_add(1) != Some(height)
        || reward.input[0].sequence != bitcoin::Sequence::ENABLE_LOCKTIME_NO_RBF
        || !(2..=100).contains(&reward.input[0].script_sig.len())
        || !reward.input[0]
            .script_sig
            .as_bytes()
            .starts_with(prefix.as_bytes())
        || payments.len() != usize::from(height == LAST)
    {
        return Err("unexpected regtest block layout or coinbase height".into());
    }
    let mut minted = 0;
    let mut fees = 0;
    for (index, tx) in block.txdata.iter().enumerate() {
        let txid = tx.compute_txid();
        let coinbase = index == 0;
        if !seen.insert(txid) || tx.output.is_empty() || tx.is_coinbase() != coinbase {
            return Err("duplicate or malformed Bitcoin transaction".into());
        }
        let value = tx
            .output
            .iter()
            .try_fold(0, |sum, out| checked_add(sum, out.value.to_sat()))?;
        if coinbase {
            minted = value;
        } else {
            let [input] = tx.input.as_slice() else {
                return Err("expected one Bitcoin input".into());
            };
            let coin = utxos
                .remove(&input.previous_output)
                .ok_or("missing Bitcoin output")?;
            let available = spend(tx, &coin, height)?;
            fees = checked_add(
                fees,
                available.checked_sub(value).ok_or("Bitcoin overspend")?,
            )?;
        }
        for (n, output) in tx.output.iter().enumerate() {
            if output.script_pubkey.is_op_return() {
                continue;
            }
            if !output.script_pubkey.is_p2wpkh() {
                return Err("unsupported inherited script".into());
            }
            let outpoint = OutPoint::new(txid, u32::try_from(n).map_err(|_| "vout overflow")?);
            let coin = Coin {
                output: output.clone(),
                height,
                coinbase,
            };
            if utxos.insert(outpoint, coin).is_some() {
                return Err("duplicate Bitcoin outpoint".into());
            }
        }
    }
    // Regtest's first subsidy halving is at 150, beyond this fork boundary.
    if minted > checked_add(50 * COIN, fees)? {
        return Err("excessive Bitcoin coinbase".into());
    }
    Ok(())
}

/// Rebuild all outputs and preserve the exact historical blocks. The expected
/// tip must be supplied by the fork rules independently of the input stream.
pub fn replay(raw: &[u8], expected_tip: &str) -> Result<History, String> {
    if raw.len() > BLOCK_COUNT * (MAX_HEX + 1)
        || !raw.ends_with(b"\n")
        || raw.iter().filter(|&&c| c == b'\n').count() != BLOCK_COUNT
    {
        return Err("expected exactly 103 newline-terminated Bitcoin blocks".into());
    }
    let genesis = genesis_block(Network::Regtest);
    let mut blocks: Vec<Block> = Vec::with_capacity(BLOCK_COUNT);
    let mut utxos = BTreeMap::new();
    let mut seen = BTreeSet::new();
    let mut tip = genesis.block_hash();
    for (height, line) in (0..=LAST).zip(raw.split(|&c| c == b'\n')) {
        if line.is_empty() || line.len() > MAX_HEX {
            return Err("invalid Bitcoin block length".into());
        }
        let bytes = hex::decode(line).map_err(|e| e.to_string())?;
        let block: Block = consensus::deserialize(&bytes).map_err(|e| e.to_string())?;
        if consensus::encode::serialize_hex(&block).as_bytes() != line {
            return Err("noncanonical Bitcoin block encoding".into());
        }
        if height == 0 {
            if block != genesis {
                return Err("wrong Bitcoin regtest genesis".into());
            }
            // Genesis's output is never part of the spendable set.
            blocks.push(block);
            continue;
        }
        let mut times: Vec<_> = blocks
            .iter()
            .rev()
            .take(11)
            .map(|b| b.header.time)
            .collect();
        times.sort_unstable();
        if block.header.prev_blockhash != tip
            || block.header.time <= times[times.len() / 2]
            || block.header.bits != genesis.header.bits
            || block.header.version.to_consensus() < 4
        {
            return Err(format!("invalid regtest header at height {height}"));
        }
        tip = block
            .header
            .validate_pow(genesis.header.target())
            .map_err(|e| e.to_string())?;
        if !block.check_merkle_root() || !block.check_witness_commitment() {
            return Err(format!("invalid Bitcoin commitments at height {height}"));
        }
        connect(&block, height, &mut utxos, &mut seen)?;
        blocks.push(block);
    }
    if tip.to_string() != expected_tip {
        return Err("wrong Bitcoin fork point".into());
    }
    let time = blocks.last().ok_or("missing tip")?.header.time;
    Ok(History {
        height: LAST,
        tip: tip.to_string(),
        time,
        utxos,
        blocks,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use bitcoin::Amount;

    const RAW: &[u8] = include_bytes!("../fixtures/bitcoin-history.hex");
    const TIP: &str = "27fe528ee6aa17b7206ad5ce73585f7cbcdbe4659b423d90db2657e10cdbf1e6";

    #[test]
    fn inherited_outputs_follow_bitcoin_history() -> Result<(), String> {
        let h = replay(RAW, TIP)?;
        assert_eq!(
            (h.blocks.len(), h.height, h.time),
            (103, 102, 1_700_000_018)
        );
        let payment = &h.blocks[102].txdata[1];
        assert_eq!(
            payment.compute_txid().to_string(),
            "c076ee1481f936278d3753bc19de83123456e5b3fe54a33174197e81dbde6f72"
        );
        let source = OutPoint::new(h.blocks[1].txdata[0].compute_txid(), 0);
        assert_eq!(payment.input[0].previous_output, source);
        assert!(!h.utxos.contains_key(&source));
        assert_eq!(h.utxos.len(), 3);
        for (vout, satoshis) in [(0, 3_000_000_000), (1, 1_999_990_000)] {
            let coin = &h.utxos[&OutPoint::new(payment.compute_txid(), vout)];
            assert_eq!(
                (coin.height, coin.coinbase, coin.output.value.to_sat()),
                (102, false, satoshis)
            );
        }
        let reward = &h.utxos[&OutPoint::new(h.blocks[102].txdata[0].compute_txid(), 0)];
        assert!(reward.coinbase);
        assert_eq!(reward.output.value.to_sat(), 5_000_010_000);
        Ok(())
    }

    #[test]
    fn rejects_gaps_wrong_tip_and_tampered_witness() -> Result<(), String> {
        assert!(replay(&RAW[1..], TIP).is_err());
        assert!(replay(&RAW[..RAW.len() - 1], TIP).is_err());
        assert!(replay(RAW, "unknown").is_err());
        let lines: Vec<_> = RAW.split_inclusive(|&c| c == b'\n').collect();
        let mut gap = lines.clone();
        gap.remove(50);
        assert!(replay(&gap.concat(), TIP).is_err());
        let mut reordered = lines;
        reordered.swap(50, 51);
        assert!(replay(&reordered.concat(), TIP).is_err());
        let mut altered = RAW.to_vec();
        let byte = &mut altered[RAW.len() - 10];
        *byte = if *byte == b'0' { b'1' } else { b'0' };
        assert!(replay(&altered, TIP).unwrap_err().contains("commitments"));
        Ok(())
    }

    #[test]
    fn validates_bitcoin_spend_independently_of_the_block_hash() -> Result<(), String> {
        let h = replay(RAW, TIP)?;
        let mut tx = h.blocks[102].txdata[1].clone();
        let coin = Coin {
            output: h.blocks[1].txdata[0].output[0].clone(),
            height: 1,
            coinbase: true,
        };
        assert!(spend(&tx, &coin, 100).is_err());
        assert_eq!(spend(&tx, &coin, 101)?, 50 * COIN);
        tx.output[0].value = Amount::from_sat(29 * COIN);
        assert_eq!(
            spend(&tx, &coin, 102).unwrap_err(),
            "invalid inherited Bitcoin signature"
        );
        let mut excess = h.blocks[1].clone();
        excess.txdata[0].output[0].value = Amount::from_sat(50 * COIN + 1);
        assert_eq!(
            connect(&excess, 1, &mut BTreeMap::new(), &mut BTreeSet::new()).unwrap_err(),
            "excessive Bitcoin coinbase"
        );
        Ok(())
    }
}
