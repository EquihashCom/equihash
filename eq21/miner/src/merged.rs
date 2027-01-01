//! Narrow NU8 local dual-winner trial. Only height 1 and 2, one transparent
//! V6 coinbase, no other transactions. The independent Zcash node validates
//! parent rewards, history and difficulty. EQ21 enforces its own target.
use super::{
    fixture_target, solve, suffix, ParentHeader, Target, Template, CHILD_BITS, PARENT_HEADER_BYTES,
};
use wcash_zcash_aux::MERGED_MINING_MARKER;

const MAGIC: &[u8; 8] = b"EQ21ZEC1";
const OFFSET: usize = MAGIC.len() + 32;
const SCRIPT_START: usize = 58;
const SCRIPT_LEN: usize = 62;
const END: usize = SCRIPT_START + SCRIPT_LEN;
const OUTPUT: usize = END + 5;
const TX_LEN: usize = OUTPUT + 34 + 4;
const WITNESS_LEN: usize = OFFSET + PARENT_HEADER_BYTES + 1 + TX_LEN;

/// Fields from a private getblocktemplate. All hashes are in wire order.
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
    fn template(&self, height: u32) -> Result<Template, String> {
        let op = match height {
            1 => 0x51,
            2 => 0x52,
            _ => return Err("expected first two parent heights".into()),
        };
        let tx = &self.coinbase;
        if tx.len() != TX_LEN
            || tx[58] != op
            || tx[59] != 16
            || &tx[60..76] != "🦓: EQ21Parent".as_bytes()
            || tx[76..80] != MERGED_MINING_MARKER
            || tx[OUTPUT + 8..OUTPUT + 12] != [25, 0x76, 0xa9, 0x14]
            || tx[OUTPUT + 32..OUTPUT + 34] != [0x88, 0xac]
        {
            return Err("unexpected private V6 coinbase layout".into());
        }
        let template = Template::v6(
            &tx[SCRIPT_START..END],
            &tx[OUTPUT..OUTPUT + 34],
            self.time,
            self.previous,
            self.history,
            self.bits,
            height,
        );
        if template.coinbase != *tx {
            return Err("noncanonical parent coinbase".into());
        }
        Ok(template)
    }

    /// Cross-check the template's original commitments, then replace only
    /// the reserved auxiliary suffix. The V6 txid stays unchanged.
    pub fn mine(
        mut self,
        candidate: [u8; 32],
        height: u32,
        txid: [u8; 32],
        commitments: [u8; 32],
    ) -> Result<Vec<u8>, String> {
        let before = self.template(height)?;
        if before.input[36..68] != txid || before.input[68..100] != commitments {
            return Err("template roots mismatch".into());
        }
        self.coinbase[76..END].copy_from_slice(&suffix(candidate));
        let template = self.template(height)?;
        if template.input[36..68] != txid || template.input[68..100] == commitments {
            return Err("unexpected commitment update".into());
        }
        let header = solve(&template.input, target(self.bits)?)?;
        let mut result = Vec::with_capacity(WITNESS_LEN);
        result.extend(MAGIC);
        result.extend(self.history);
        result.extend(header.as_bytes());
        result.push(1);
        result.extend(self.coinbase);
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
    if work.len() != WITNESS_LEN
        || !work.starts_with(MAGIC)
        || work[OFFSET + PARENT_HEADER_BYTES] != 1
    {
        return Err("wrong merged work format".into());
    }
    let raw = &work[OFFSET..OFFSET + PARENT_HEADER_BYTES];
    let header = ParentHeader::decode(raw).map_err(|e| e.to_string())?;
    let tx = &work[OFFSET + PARENT_HEADER_BYTES + 1..];
    if tx[76..END] != suffix(candidate) {
        return Err("different child commitment".into());
    }
    let job = Job {
        previous,
        time: u32::from_le_bytes(raw[100..104].try_into().map_err(|_| "short time")?),
        bits: header.advertised_n_bits(),
        history: work[8..OFFSET].try_into().map_err(|_| "short history")?,
        coinbase: tx.to_vec(),
    };
    if height == 1 && job.history != [0; 32] {
        return Err("unexpected initial history root".into());
    }
    if raw[..108] != job.template(height)?.input {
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
