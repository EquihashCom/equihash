//! Read-only Bitcoin Core v2 AssumeUTXO selection for the EQ21 experiment.
//! No coin leaves this module before verification of the entire UTXO set.
//! The commitment authenticates a state, not the history leading to it.

use crate::history::Coin;
use bitcoin::{
    hashes::{sha256d, Hash, HashEngine},
    secp256k1::PublicKey,
    Amount, BlockHash, OutPoint, ScriptBuf, TxOut, Txid,
};
use snapshot_supply::CAP;
use std::{
    collections::{BTreeMap, BTreeSet},
    io::{BufRead, BufReader, Read},
};

// Bitcoin Core v32.2, src/kernel/chainparams.cpp, mainnet AssumeUTXO.
// The byte length and output count additionally pin the reviewed v2 dump.
pub const HEIGHT: u32 = 965_000;
pub const TIP: &str = "00000000000000000001595977e6000ce56129f5c9b4073e31ccc30b90b97da9";
pub const HASH_SERIALIZED: &str =
    "4a8d794337118c0c615b574f817c7306c687584a537184b8d233df42bf477ec2";
pub const COUNT: u64 = 165_734_792;
pub const FILE_BYTES: u64 = 9_468_312_119;
const MAX_OUTPUTS: u64 = 111_111;
const MAX_GROUP_BYTES: usize = 8_000_000;
const MAX_SELECTED: usize = 4096;

struct Pin {
    network: [u8; 4],
    height: u32,
    tip: &'static str,
    count: u64,
    bytes: u64,
    digest: &'static str,
}

const MAIN: Pin = Pin {
    network: [0xf9, 0xbe, 0xb4, 0xd9],
    height: HEIGHT,
    tip: TIP,
    count: COUNT,
    bytes: FILE_BYTES,
    digest: HASH_SERIALIZED,
};

fn read<const N: usize>(input: &mut impl Read) -> Result<[u8; N], String> {
    let mut bytes = [0; N];
    input.read_exact(&mut bytes).map_err(|e| e.to_string())?;
    Ok(bytes)
}

fn compact(input: &mut impl Read) -> Result<u64, String> {
    let (n, min) = match read::<1>(input)?[0] {
        253 => (u64::from(u16::from_le_bytes(read(input)?)), 253),
        254 => (u64::from(u32::from_le_bytes(read(input)?)), 65_536),
        255 => (u64::from_le_bytes(read(input)?), 1 << 32),
        b => return Ok(u64::from(b)),
    };
    if n < min {
        return Err("noncanonical CompactSize".into());
    }
    Ok(n)
}

// Core's disk VARINT uses a biased base-128 representation, unlike CompactSize.
fn var(input: &mut impl Read) -> Result<u64, String> {
    let mut value = 0u64;
    for _ in 0..10 {
        let b = read::<1>(input)?[0];
        value = value
            .checked_mul(128)
            .and_then(|x| x.checked_add(u64::from(b & 127)))
            .ok_or("overflowing VARINT")?;
        if b < 128 {
            return Ok(value);
        }
        value = value.checked_add(1).ok_or("overflowing VARINT")?;
    }
    Err("oversized VARINT".into())
}

fn amount(encoded: u64) -> Result<u64, String> {
    if encoded == 0 {
        return Ok(0);
    }
    let exponent = (encoded - 1) % 10;
    let x = (encoded - 1) / 10;
    if x > CAP {
        return Err("invalid compressed amount".into());
    }
    let mut sats = if exponent == 9 {
        x + 1
    } else {
        (x / 9) * 10 + x % 9 + 1
    };
    for _ in 0..exponent {
        if sats > CAP / 10 {
            return Err("amount overflow".into());
        }
        sats *= 10;
    }
    if sats > CAP {
        return Err("amount above cap".into());
    }
    Ok(sats)
}

// Append a complete script with its uncompressed CompactSize length.
// Return the offset of the script bytes for the selected output.
fn script(input: &mut impl Read, buf: &mut Vec<u8>) -> Result<usize, String> {
    let kind = var(input)?;
    let len: u16 = match kind {
        0 => 25,
        1 => 23,
        2 | 3 => 35,
        4 | 5 => 67,
        6..=10_006 => u16::try_from(kind - 6).map_err(|_| "invalid script length")?,
        _ => return Err("oversized script".into()),
    };
    if len < 253 {
        buf.push(len.to_le_bytes()[0]);
    } else {
        buf.push(253);
        buf.extend(len.to_le_bytes());
    }
    let start = buf.len();
    match kind {
        0 => {
            buf.extend([0x76, 0xa9, 20]);
            buf.extend(read::<20>(input)?);
            buf.extend([0x88, 0xac]);
        }
        1 => {
            buf.extend([0xa9, 20]);
            buf.extend(read::<20>(input)?);
            buf.push(0x87);
        }
        2..=5 => {
            let mut key = [0; 33];
            key[0] = 2 + (kind.to_le_bytes()[0] & 1);
            input.read_exact(&mut key[1..]).map_err(|e| e.to_string())?;
            if kind < 4 {
                // Core preserves the original compressed bytes even if the
                // script never contained a usable public key.
                buf.push(33);
                buf.extend(key);
            } else {
                let key = PublicKey::from_slice(&key).map_err(|e| e.to_string())?;
                buf.push(65);
                buf.extend(key.serialize_uncompressed());
            }
            buf.push(0xac);
        }
        _ => {
            buf.resize(start + usize::from(len), 0);
            input
                .read_exact(&mut buf[start..])
                .map_err(|e| e.to_string())?;
        }
    }
    Ok(start)
}

/// Scan once, returning total satoshis and the requested outpoints present
/// in the verified set. Callers must check membership before each spend.
/// At most 4096 outpoints may be requested in one pass.
pub fn select(
    reader: impl Read,
    wanted: &BTreeSet<OutPoint>,
) -> Result<(u64, BTreeMap<OutPoint, Coin>), String> {
    scan(reader, wanted, &MAIN)
}

fn scan(
    reader: impl Read,
    wanted: &BTreeSet<OutPoint>,
    pin: &Pin,
) -> Result<(u64, BTreeMap<OutPoint, Coin>), String> {
    if wanted.len() > MAX_SELECTED {
        return Err("too many outpoints requested".into());
    }
    let mut input = BufReader::with_capacity(1 << 20, reader).take(pin.bytes);
    if read::<7>(&mut input)? != *b"utxo\xff\x02\x00"
        || read::<4>(&mut input)? != pin.network
        || BlockHash::from_byte_array(read(&mut input)?).to_string() != pin.tip
        || u64::from_le_bytes(read(&mut input)?) != pin.count
    {
        return Err("unexpected snapshot header".into());
    }

    let mut found = BTreeMap::new();
    let mut total = 0u64;
    let mut left = pin.count;
    let mut previous = None;
    let mut digest = sha256d::Hash::engine();
    let mut buf = Vec::new();
    let mut outputs = Vec::new();
    while left > 0 {
        let id = read::<32>(&mut input)?;
        if previous.is_some_and(|prev| prev >= id) {
            return Err("out of order snapshot txid".into());
        }
        previous = Some(id);
        let n = compact(&mut input)?;
        if n == 0 || n > left || n > MAX_OUTPUTS {
            return Err("invalid snapshot output count".into());
        }
        buf.clear();
        outputs.clear();
        for _ in 0..n {
            let index = compact(&mut input)?;
            let code = var(&mut input)?;
            if index >= MAX_OUTPUTS || code >> 1 > u64::from(pin.height) {
                return Err("invalid snapshot index or height".into());
            }
            let index = u32::try_from(index).map_err(|_| "invalid vout")?;
            let code = u32::try_from(code).map_err(|_| "invalid height code")?;
            let sats = amount(var(&mut input)?)?;
            total = total
                .checked_add(sats)
                .filter(|&n| n <= CAP)
                .ok_or("snapshot exceeds cap")?;

            let start = buf.len();
            buf.extend(index.to_le_bytes());
            buf.extend(code.to_le_bytes());
            buf.extend(sats.to_le_bytes());
            let script_start = script(&mut input, &mut buf)?;
            if buf.len() > MAX_GROUP_BYTES {
                return Err("oversized output group".into());
            }
            outputs.push((index, start..buf.len()));
            let op = OutPoint::new(Txid::from_byte_array(id), index);
            if wanted.contains(&op) {
                let output = TxOut {
                    value: Amount::from_sat(sats),
                    script_pubkey: ScriptBuf::from_bytes(buf[script_start..].to_vec()),
                };
                found.insert(
                    op,
                    Coin {
                        output,
                        height: code >> 1,
                        coinbase: code & 1 == 1,
                    },
                );
            }
        }
        // Core v32.2 src/kernel/coinstats.cpp::ApplyHash uses numeric vout
        // order within each txid, independent of the database's VARINT order.
        outputs.sort_unstable_by_key(|o| o.0);
        let mut last = None;
        for (index, range) in &outputs {
            if last == Some(index) {
                return Err("duplicate snapshot outpoint".into());
            }
            last = Some(index);
            digest.input(&id);
            digest.input(&buf[range.clone()]);
        }
        left -= n;
    }
    if input.limit() != 0
        || !input
            .into_inner()
            .fill_buf()
            .map_err(|e| e.to_string())?
            .is_empty()
    {
        return Err("wrong snapshot length or trailing data".into());
    }
    if sha256d::Hash::from_engine(digest).to_string() != pin.digest {
        return Err("Core HASH_SERIALIZED mismatch".into());
    }
    Ok((total, found))
}

#[cfg(test)]
mod tests {
    use super::*;

    // Reconstruct Bitcoin Core 32.1's two-output regtest dump from
    // lab/fixtures/snapshot.json. The digest is from its separate audit.json.
    const SMALL: Pin = Pin {
        network: [0xfa, 0xbf, 0xb5, 0xda],
        height: 102,
        tip: "7928cd339c2f4c63dcac0c106b1a68e43ebe4335d668713fd520eabef8ae00d2",
        count: 2,
        bytes: 170,
        digest: "06a03f02eba90fa1db9231096d4403a7772f16badfdad2fcde6b2b64290e58e1",
    };

    fn vector() -> Vec<u8> {
        hex::decode(concat!(
            "7574786fff0200fabfb5da",
            "d200aef8beea20d53f7168d63543be3ee4681a6b100cacdc634c2f9c33cd2879",
            "0200000000000000",
            "a795db4306c530355de83110a6b05a81db2ad308d80031eb73930b7a55acfbd9",
            "0100804d321c0014751e76e8199196d454941c45d1b3a323f1433bd6",
            "beb62fc002597b8b5f8b92d6cef6644edfb93f2185e6272d86ef2b5768addc0e",
            "010003321c0014751e76e8199196d454941c45d1b3a323f1433bd6"
        ))
        .unwrap()
    }

    #[test]
    fn core_digest_and_selection() {
        let mut data = vector();
        let op: OutPoint = "d9fbac557a0b9373eb3100d808d32adb815ab0a61031e85d3530c50643db95a7:0"
            .parse()
            .unwrap();
        let absent = OutPoint::new(op.txid, 1);
        let wanted = BTreeSet::from([op, absent]);
        let (total, found) = scan(&data[..], &wanted, &SMALL).unwrap();
        assert_eq!(total, 10_000_000_000);
        assert_eq!(found.len(), 1);
        assert!(!found.contains_key(&absent));
        let coin = &found[&op];
        assert!(coin.coinbase && coin.output.script_pubkey.is_p2wpkh());
        assert_eq!(
            (coin.height, coin.output.value.to_sat()),
            (102, 5_000_000_000)
        );
        assert!(select(&data[..], &wanted).is_err());
        // An altered unrequested output must invalidate the entire result.
        *data.last_mut().unwrap() ^= 1;
        assert_eq!(
            scan(&data[..], &wanted, &SMALL).unwrap_err(),
            "Core HASH_SERIALIZED mismatch"
        );
    }

    #[test]
    fn hashes_numeric_vout_order_and_rejects_duplicates() {
        let mut data = vector()[..51].to_vec();
        data.extend([0x42; 32]);
        data.extend([2, 253, 0, 1, 4, 2, 7, 0x52, 3, 4, 1, 7, 0x51]);
        let pin = Pin {
            bytes: 96,
            digest: "32b652c1e64bfeeb9c1bc0447766b5eb7ac1f7c6c9e8c4825b25a7585776330e",
            ..SMALL
        };
        let op = OutPoint::new(Txid::from_byte_array([0x42; 32]), 256);
        let (total, found) = scan(&data[..], &BTreeSet::from([op]), &pin).unwrap();
        assert_eq!((total, found[&op].output.value.to_sat()), (11, 10));
        assert!(!found[&op].coinbase);
        data.splice(84..87, [3]);
        let pin = Pin { bytes: 94, ..pin };
        assert_eq!(
            scan(&data[..], &BTreeSet::new(), &pin).unwrap_err(),
            "duplicate snapshot outpoint"
        );
    }

    #[test]
    fn rejects_malformed_snapshots() {
        let wanted = BTreeSet::new();
        let mut data = vector();
        for offset in [0, 5, 7, 11, 43, 51, 83, 85] {
            let mut bad = data.clone();
            bad[offset] ^= 0xff;
            assert!(scan(&bad[..], &wanted, &SMALL).is_err());
        }
        assert!(scan(&data[..169], &wanted, &SMALL).is_err());
        data.push(0);
        assert!(scan(&data[..], &wanted, &SMALL).is_err());
        assert!(compact(&mut &[253, 252, 0][..]).is_err());
        assert!(var(&mut &[0xff; 10][..]).is_err());
        assert!(amount(u64::MAX).is_err());
        assert!(script(&mut &[0xcd, 0x17][..], &mut Vec::new()).is_err());
    }

    #[test]
    fn reconstructs_special_and_long_scripts() {
        let x = hex::decode("79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798")
            .unwrap();
        for kind in 0..=5 {
            let mut input = vec![kind];
            input.extend(&x[..if kind < 2 { 20 } else { 32 }]);
            let mut bytes = Vec::new();
            let start = script(&mut &input[..], &mut bytes).unwrap();
            assert_eq!(usize::from(bytes[0]), bytes.len() - start);
            let s = ScriptBuf::from_bytes(bytes[start..].to_vec());
            match kind {
                0 => assert!(s.is_p2pkh()),
                1 => assert!(s.is_p2sh()),
                2..=5 => {
                    let key = s.p2pk_public_key().unwrap();
                    assert_eq!(key.compressed, kind < 4);
                    assert_eq!(key.inner.serialize()[0], 2 + (kind & 1));
                }
                _ => unreachable!(),
            }
        }
        let mut input = vec![0x81, 0x03]; // 259 = 253-byte script plus offset 6
        input.extend([0x51; 253]);
        let mut bytes = Vec::new();
        assert_eq!(script(&mut &input[..], &mut bytes).unwrap(), 3);
        assert_eq!(&bytes[..3], &[253, 253, 0]);
        assert_eq!(&bytes[3..], &[0x51; 253]);
    }
}
