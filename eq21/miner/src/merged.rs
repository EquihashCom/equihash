//! Narrow NU8 local dual-winner trial. One transparent
//! V6 coinbase, no other transactions. The independent Zcash node validates
//! parent rewards, history and difficulty. EQ21 enforces its own target.
use super::{
    fixture_target, solve, suffix, ParentHeader, Target, Template, CHILD_BITS, PARENT_HEADER_BYTES,
};
use wcash_zcash_aux::{MERGED_MINING_MARKER, MINER_DATA_COMMITMENT_BYTES};

const MAGIC: &[u8; 8] = b"EQ21ZEC1";
const OFFSET: usize = MAGIC.len() + 32;
const SCRIPT_START: usize = 58;
const TX_START: usize = OFFSET + PARENT_HEADER_BYTES + 1;
const TAG: &[u8] = "\x10🦓: EQ21Parent".as_bytes();

// The height comes from the verified predecessor, never from the witness.
// Rebuild the minimal positive Script number (Zebra's BIP34 convention).
struct Layout {
    height: u32,
    prefix: Vec<u8>,
    carrier: usize,
    end: usize,
    output: usize,
    tx_len: usize,
}

impl Layout {
    fn new(height: u32) -> Result<Self, String> {
        let bytes = height.to_le_bytes();
        let size: u8 = match height {
            1..=16 => 0,
            17..=0x7f => 1,
            0x80..=0x7fff => 2,
            0x8000..=0x7f_ffff => 3,
            0x80_0000..=0x7fff_ffff => 4,
            _ => return Err("invalid Zcash parent height".into()),
        };
        let mut prefix = vec![if size == 0 { 0x50 + bytes[0] } else { size }];
        prefix.extend_from_slice(&bytes[..usize::from(size)]);
        let carrier = SCRIPT_START + prefix.len() + TAG.len();
        let end = carrier + MINER_DATA_COMMITMENT_BYTES;
        let output = end + 5; // sequence, then one output
        Ok(Self {
            height,
            prefix,
            carrier,
            end,
            output,
            tx_len: output + 34 + 4,
        })
    }
}

/// Fields from a private getblocktemplate. All hashes are in wire order.
#[derive(Clone)]
pub struct Job {
    pub previous: [u8; 32],
    pub history: [u8; 32],
    pub bits: u32,
    pub time: u32,
    pub coinbase: Vec<u8>,
}

fn target(bits: u32) -> Result<Target, String> {
    // Canonical positive exponent-32 compacts used on this isolated network.
    if !(0x2000_8000..=0x207f_ffff).contains(&bits) {
        return Err("unexpected local parent target".into());
    }
    let mut le = [0; 32];
    le[29..].copy_from_slice(&bits.to_le_bytes()[..3]);
    Target::from_le_bytes(le).map_err(|e| e.to_string())
}

impl Job {
    fn template(&self, layout: &Layout) -> Result<Template, String> {
        if layout.height == 1 && self.history != [0; 32] {
            return Err("unexpected initial history root".into());
        }
        let tx = &self.coinbase;
        let data = SCRIPT_START + layout.prefix.len();
        let out = layout.output;
        // The carrier is the sole marker, with tree size 1 and nonce 0.
        if tx.len() != layout.tx_len
            || tx[SCRIPT_START..data] != layout.prefix
            || &tx[data..layout.carrier] != TAG
            || tx[layout.carrier..layout.carrier + 4] != MERGED_MINING_MARKER
            || tx[data..layout.end]
                .windows(4)
                .filter(|w| *w == MERGED_MINING_MARKER)
                .count()
                != 1
            || tx[layout.end - 8..layout.end - 4] != 1u32.to_le_bytes()
            || tx[layout.end - 4..layout.end] != 0u32.to_le_bytes()
            || tx[out + 8..out + 12] != [25, 0x76, 0xa9, 0x14]
            || tx[out + 32..out + 34] != [0x88, 0xac]
        {
            return Err("unexpected private V6 coinbase layout".into());
        }
        let template = Template::v6(
            &tx[SCRIPT_START..layout.end],
            &tx[out..out + 34],
            self.time,
            self.previous,
            self.history,
            self.bits,
            layout.height,
        );
        if template.coinbase != *tx {
            return Err("noncanonical parent coinbase".into());
        }
        Ok(template)
    }

    /// Cross-check the template's original commitments, then replace only
    /// the reserved auxiliary suffix. The V6 txid stays unchanged.
    /// Returns the 108-byte Equihash input and exact patched coinbase.
    pub fn prepare(
        &self,
        candidate: [u8; 32],
        height: u32,
        txid: [u8; 32],
        commitments: [u8; 32],
    ) -> Result<([u8; 108], Vec<u8>), String> {
        target(self.bits)?;
        let layout = Layout::new(height)?;
        let before = self.template(&layout)?;
        if before.input[36..68] != txid || before.input[68..100] != commitments {
            return Err("template roots mismatch".into());
        }
        let mut patched = self.clone();
        patched.coinbase[layout.carrier..layout.end].copy_from_slice(&suffix(candidate));
        let template = patched.template(&layout)?;
        if template.input[36..68] != txid || template.input[68..100] == commitments {
            return Err("unexpected commitment update".into());
        }
        Ok((template.input, template.coinbase))
    }

    /// Solve the same prepared work on a local CPU, then verify the result.
    pub fn mine(
        self,
        candidate: [u8; 32],
        height: u32,
        txid: [u8; 32],
        commitments: [u8; 32],
    ) -> Result<Vec<u8>, String> {
        let (input, coinbase) = self.prepare(candidate, height, txid, commitments)?;
        let header = solve(&input, target(self.bits)?)?;
        let mut result = Vec::with_capacity(TX_START + coinbase.len());
        result.extend(MAGIC);
        result.extend(self.history);
        result.extend(header.as_bytes());
        result.push(1);
        result.extend(coinbase);
        verify(&result, candidate, height, self.previous)?;
        Ok(result)
    }
}

/// Recompute the exact child leaf and both parent roots from the public
/// witness. Parent acceptance must separately be checked through submitblock.
pub fn verify(
    work: &[u8],
    candidate: [u8; 32],
    height: u32,
    previous: [u8; 32],
) -> Result<[u8; 32], String> {
    let layout = Layout::new(height)?;
    if work.len() != TX_START + layout.tx_len
        || !work.starts_with(MAGIC)
        || work[OFFSET + PARENT_HEADER_BYTES] != 1
    {
        return Err("wrong merged work format".into());
    }
    let raw = &work[OFFSET..OFFSET + PARENT_HEADER_BYTES];
    let header = ParentHeader::decode(raw).map_err(|e| e.to_string())?;
    let tx = &work[TX_START..];
    if tx[layout.carrier..layout.end] != suffix(candidate) {
        return Err("different child commitment".into());
    }
    let job = Job {
        previous,
        time: u32::from_le_bytes(raw[100..104].try_into().map_err(|_| "short time")?),
        bits: header.advertised_n_bits(),
        history: work[8..OFFSET].try_into().map_err(|_| "short history")?,
        coinbase: tx.to_vec(),
    };
    if raw[..108] != job.template(&layout)?.input {
        return Err("parent linkage or roots mismatch".into());
    }
    header
        .validate_work(fixture_target(CHILD_BITS)?)
        .map_err(|e| e.to_string())?;
    header
        .check_target(target(job.bits)?)
        .map_err(|e| e.to_string())?;
    Ok(header.block_hash().into_le_bytes())
}

/// Synthetic history, payout and target for disposable solver tests only.
/// Invalid parent heights produce an empty job which preparation rejects.
#[doc(hidden)]
pub fn fixture_job(previous: [u8; 32], height: u32, time: u32) -> (Job, [u8; 32], [u8; 32]) {
    let mut job = Job {
        previous,
        history: if height == 1 { [0; 32] } else { super::HISTORY },
        bits: super::PARENT_BITS,
        time,
        coinbase: vec![],
    };
    let Ok(layout) = Layout::new(height) else {
        return (job, [0; 32], [0; 32]);
    };
    let mut script = layout.prefix;
    script.extend_from_slice(TAG);
    script.extend(
        wcash_zcash_aux::miner_data_commitment([0x11; 32], &[], 0, 0)
            .expect("single-leaf template placeholder uses index zero"),
    );
    let mut output = 1u64.to_le_bytes().to_vec();
    output.extend([25, 0x76, 0xa9, 0x14]);
    output.extend([0x33; 20]);
    output.extend([0x88, 0xac]);
    let template = Template::v6(
        &script,
        &output,
        time,
        previous,
        job.history,
        job.bits,
        height,
    );
    job.coinbase = template.coinbase;
    let mut txid = [0; 32];
    let mut commitments = [0; 32];
    txid.copy_from_slice(&template.input[36..68]);
    commitments.copy_from_slice(&template.input[68..100]);
    (job, txid, commitments)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::SOLVER_TEST;
    const PREV: [u8; 32] = [0x54; 32];
    const TIME: u32 = 1_800_000_075;

    #[test]
    fn canonical_coinbase_boundaries() {
        // Zebra's BIP34 boundary vectors include sign-bit padding at each width.
        for (height, wire) in [
            (1, "51"),
            (2, "52"),
            (3, "53"),
            (16, "60"),
            (17, "0111"),
            (127, "017f"),
            (128, "028000"),
            (32_767, "02ff7f"),
            (32_768, "03008000"),
            (8_388_607, "03ffff7f"),
            (8_388_608, "0400008000"),
            (0x7fff_ffff, "04ffffff7f"),
        ] {
            let layout = Layout::new(height).unwrap();
            assert_eq!(hex::encode(&layout.prefix), wire);
            assert_eq!(TX_START + layout.tx_len, 1690 + wire.len() / 2);
            let (mut job, txid, commitments) = fixture_job(PREV, height, TIME);
            let candidate = [0x21; 32];
            assert!(job.prepare(candidate, height, txid, commitments).is_ok());
            assert!(job
                .prepare(candidate, height, [0; 32], commitments)
                .is_err());
            assert!(job.prepare(candidate, height, txid, [0; 32]).is_err());
            assert!(job.template(&layout).is_ok());
            for offset in [
                16,
                SCRIPT_START - 1,
                SCRIPT_START,
                layout.carrier - 1,
                layout.carrier,
                layout.end - 8,
                layout.end - 1,
                layout.output + 8,
            ] {
                job.coinbase[offset] ^= 1;
                assert!(
                    job.template(&layout).is_err(),
                    "height {height} byte {offset}"
                );
                job.coinbase[offset] ^= 1;
            }
            job.coinbase[layout.carrier + 4..layout.carrier + 8]
                .copy_from_slice(&MERGED_MINING_MARKER);
            assert!(job.template(&layout).is_err());
        }
        for height in [0, 0x8000_0000, u32::MAX] {
            assert!(Layout::new(height).is_err());
        }
    }

    #[test]
    fn solve_later_parent_heights_and_reject_mutations() {
        let _guard = SOLVER_TEST.lock().unwrap();
        for height in [3, 17] {
            let (job, txid, commitments) = fixture_job(PREV, height, TIME);
            let previous = job.previous;
            let layout = Layout::new(height).unwrap();
            let candidate = [0x21; 32];
            let (input, coinbase) = job.prepare(candidate, height, txid, commitments).unwrap();
            let mut work = job.mine(candidate, height, txid, commitments).unwrap();
            assert_eq!(work[OFFSET..OFFSET + 108], input);
            assert_eq!(work[TX_START..], coinbase);
            let hash = verify(&work, candidate, height, previous).unwrap();
            let header = ParentHeader::decode(&work[OFFSET..TX_START - 1]).unwrap();
            assert_eq!(header.block_hash().into_le_bytes(), hash);
            assert_eq!(header.merkle_root(), txid);
            assert_ne!(header.block_commitments_hash(), commitments);
            assert!(verify(&work, candidate, height + 1, previous).is_err());
            assert!(verify(&work, candidate, height, [0; 32]).is_err());
            assert!(verify(&work, [0; 32], height, previous).is_err());
            for len in 0..work.len() {
                assert!(verify(&work[..len], candidate, height, previous).is_err());
            }
            for offset in [
                0,
                8,
                OFFSET + 104,
                OFFSET + 143,
                TX_START - 1,
                TX_START + layout.carrier + 4,
                TX_START + layout.output + 15,
            ] {
                work[offset] ^= 1;
                assert!(verify(&work, candidate, height, previous).is_err());
                work[offset] ^= 1;
            }
            work.push(0);
            assert!(verify(&work, candidate, height, previous).is_err());
        }
    }
}
