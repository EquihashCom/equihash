//! Isolated EQ21 proof-of-work library. No RPC or wallet access.
//!
//! The caller must validate the payment and commit the child reward in "candidate".
//! The legacy fixture and the separate merged profile use distinct work formats.
//! It does not validate live Zcash proposals, rewards, chain state or EQ21 consensus.
#![forbid(unsafe_code)]

pub mod merged;

use sha2::{Digest, Sha256};
use std::sync::Mutex;
use std::time::{Duration, Instant};
use wcash_zcash_aux::{
    block_commitments_hash, AuxPowProof, ParentHeader, Target, MERGED_MINING_MARKER,
    MINER_DATA_COMMITMENT_BYTES, PARENT_HEADER_BYTES,
};

const LAB_MAGIC: &[u8] = b"EQ21TEST\x01";
const HISTORY: [u8; 32] = [0x22; 32];
const DEFAULT_TIMESTAMP: u32 = 1;
const PARENT_BITS: u32 = 0x207f_ffff;
const CHILD_BITS: u32 = 0x203f_ffff;
const MAX_NONCES: u64 = 32;
const LIMIT: Duration = Duration::from_secs(60);
static SOLVER: Mutex<()> = Mutex::new(());

// Solver tests may run in parallel. Serialize only those tests while keeping
// the non-blocking policy for actual job submission.
#[cfg(test)]
static SOLVER_TEST: Mutex<()> = Mutex::new(());

// Both fixed fixtures use exponent 32. Never derive difficulty from the witness.
fn fixture_target(bits: u32) -> Result<Target, String> {
    if !matches!(bits, CHILD_BITS | PARENT_BITS) {
        return Err("unknown synthetic target".into());
    }
    let mut le = [0u8; 32];
    le[29..].copy_from_slice(&bits.to_le_bytes()[..3]);
    Target::from_le_bytes(le).map_err(|e| e.to_string())
}

fn digest(person: &[u8], data: &[u8]) -> [u8; 32] {
    let hash = blake2b_simd::Params::new()
        .hash_length(32)
        .personal(person)
        .hash(data);
    let mut result = [0; 32];
    result.copy_from_slice(hash.as_bytes());
    result
}

// The Wolf helper's leaf ID and domain are frozen to its original network.
// Preserve the single-leaf suffix layout with a separate lab domain and ID.
fn suffix(candidate: [u8; 32]) -> [u8; MINER_DATA_COMMITMENT_BYTES] {
    let first = Sha256::new()
        .chain_update(b"EQ21/regtest/ZcashAuxPoW/leaf/v1\0")
        .chain_update(*b"EQLB")
        .chain_update(candidate)
        .finalize();
    let mut leaf = Sha256::digest(first);
    leaf.reverse();
    let mut out = [0; MINER_DATA_COMMITMENT_BYTES];
    out[..4].copy_from_slice(&MERGED_MINING_MARKER);
    out[4..36].copy_from_slice(&leaf);
    out[36..40].copy_from_slice(&1u32.to_le_bytes());
    // Final four bytes encode the auxiliary nonce, fixed to zero.
    out
}

struct Template {
    coinbase: Vec<u8>,
    input: [u8; 108],
    history: [u8; 32],
}

impl Template {
    fn new(candidate: [u8; 32], timestamp: u32) -> Self {
        // Construct a single-input, single-output NU8 V6 fixture. Never spend
        // the synthetic output. Its amount is unrelated to any EQ21 subsidy.
        let mut script = vec![3, 0x88, 0x3a, 0x38]; // encoded height 3,685,000
        script.extend_from_slice(b"EQ21-regtest");
        script.extend_from_slice(&suffix(candidate));
        let mut output = 1u64.to_le_bytes().to_vec();
        output.extend_from_slice(&[25, 0x76, 0xa9, 0x14]);
        output.extend_from_slice(&[0x33; 20]);
        output.extend_from_slice(&[0x88, 0xac]);
        Self::from_parts(&script, &output, timestamp)
    }

    // ZIP 229 and ZIP 244 for this exact transparent-only layout. The test
    // below independently checks both digests against a pinned Wolf fixture.
    fn from_parts(script: &[u8], output: &[u8], timestamp: u32) -> Self {
        Self::v6(
            script,
            output,
            timestamp,
            [0x55; 32],
            HISTORY,
            PARENT_BITS,
            3_685_000,
        )
    }

    fn v6(
        script: &[u8],
        output: &[u8],
        timestamp: u32,
        previous: [u8; 32],
        history: [u8; 32],
        bits: u32,
        height: u32,
    ) -> Self {
        let mut tx = Vec::new();
        let branch = 0x42e1_3092u32.to_le_bytes();
        for field in [0x8000_0006u32, 0xd884_b698, 0x42e1_3092, 0, height] {
            tx.extend_from_slice(&field.to_le_bytes());
        }
        let headers = digest(b"ZTxIdHeadersHash", &tx);
        tx.push(1);
        let mut prevout = [0; 36];
        prevout[32..].fill(0xff);
        tx.extend_from_slice(&prevout);
        let start = tx.len();
        tx.push(u8::try_from(script.len()).expect("coinbase script bounded by 100 bytes"));
        tx.extend_from_slice(script);
        let scripts = digest(b"ZTxAuthTransHash", &tx[start..]);
        let sequence = [0xff; 4];
        tx.extend_from_slice(&sequence);
        tx.push(1);
        tx.extend_from_slice(output);
        tx.extend_from_slice(&[0; 4]); // no Sapling, Orchard or Ironwood

        let transparent = digest(
            b"ZTxIdTranspaHash",
            &[
                digest(b"ZTxIdPrevoutHash", &prevout),
                digest(b"ZTxIdSequencHash", &sequence),
                digest(b"ZTxIdOutputsHash", output),
            ]
            .concat(),
        );
        let txid = digest(
            &[&b"ZcashTxHash_"[..], &branch].concat(),
            &[
                headers,
                transparent,
                digest(b"ZTxIdSaplingHash", &[]),
                digest(b"ZTxIdOrchardH_v6", &[]),
                digest(b"ZTxIdIronwd_H_v6", &[]),
            ]
            .concat(),
        );
        let auth = digest(
            &[&b"ZTxAuthHash_"[..], &branch].concat(),
            &[
                scripts,
                digest(b"ZTxAuthSapliH_v6", &[]),
                digest(b"ZTxAuthOrchaH_v6", &[]),
                digest(b"ZTxAuthIrnwdH_v6", &[]),
            ]
            .concat(),
        );
        // Exactly one transaction means both Merkle roots equal their leaves.
        let mut input = [0; 108];
        input[..4].copy_from_slice(&4u32.to_le_bytes());
        input[4..36].copy_from_slice(&previous);
        input[36..68].copy_from_slice(&txid);
        input[68..100].copy_from_slice(&block_commitments_hash(history, auth));
        input[100..104].copy_from_slice(&timestamp.to_le_bytes());
        input[104..].copy_from_slice(&bits.to_le_bytes());
        Self {
            coinbase: tx,
            input,
            history,
        }
    }

    fn proof(&self, header: ParentHeader) -> Result<AuxPowProof, String> {
        AuxPowProof::new(
            self.coinbase.clone(),
            vec![],
            0,
            vec![],
            0,
            self.history,
            vec![],
            0,
            header,
        )
        .map_err(|e| e.to_string())
    }
}

/// Mine the original synthetic fixture with its fixed timestamp of 1.
pub fn mine(candidate: [u8; 32]) -> Result<Vec<u8>, String> {
    mine_at(candidate, DEFAULT_TIMESTAMP)
}

/// Bind the caller's simulated time to the parent header before solving.
/// Try at most 32 nonces on one local CPU worker, checking time between attempts.
/// Use a release build. The caller advances its test clock independently.
pub fn mine_at(candidate: [u8; 32], timestamp: u32) -> Result<Vec<u8>, String> {
    let template = Template::new(candidate, timestamp);
    let header = solve(&template.input, fixture_target(PARENT_BITS)?)?;
    let mut witness = LAB_MAGIC.to_vec();
    witness.extend(
        template
            .proof(header)?
            .encode()
            .map_err(|e| e.to_string())?,
    );
    verify_at(candidate, timestamp, &witness)?;
    Ok(witness)
}

fn solve(input: &[u8; 108], parent: Target) -> Result<ParentHeader, String> {
    let _guard = SOLVER.try_lock().map_err(|_| "lab solver unavailable")?;
    let target = fixture_target(CHILD_BITS)?;
    let started = Instant::now();
    for n in 0..MAX_NONCES {
        if started.elapsed() >= LIMIT {
            return Err("lab time budget exhausted".into());
        }
        let mut nonce = [0; 32];
        nonce[..8].copy_from_slice(&n.to_le_bytes());
        let mut once = Some(nonce);
        for solution in equihash::tromp::solve_200_9(input, || once.take()) {
            let mut bytes = Vec::with_capacity(PARENT_HEADER_BYTES);
            bytes.extend_from_slice(input);
            bytes.extend_from_slice(&nonce);
            bytes.extend_from_slice(&[0xfd, 0x40, 0x05]);
            bytes.extend_from_slice(&solution);
            let header = ParentHeader::decode(&bytes).map_err(|e| e.to_string())?;
            if header.check_target(target).is_err() || header.check_target(parent).is_err() {
                continue;
            }
            return Ok(header);
        }
    }
    Err("lab nonce budget exhausted".into())
}

/// Verify the original synthetic fixture with its fixed timestamp of 1.
pub fn verify(candidate: [u8; 32], witness: &[u8]) -> Result<(), String> {
    verify_at(candidate, DEFAULT_TIMESTAMP, witness)
}

/// Check a synthetic dual winner against an independently supplied child
/// commitment and expected parent time. This is a lab policy only.
pub fn verify_at(candidate: [u8; 32], timestamp: u32, witness: &[u8]) -> Result<(), String> {
    let bytes = witness.strip_prefix(LAB_MAGIC).ok_or("wrong lab domain")?;
    let proof = AuxPowProof::decode(bytes).map_err(|e| e.to_string())?;
    let header = proof.parent_header();
    let template = Template::new(candidate, timestamp);
    if header.as_bytes()[..108] != template.input || proof != template.proof(header.clone())? {
        return Err("wrong lab template, candidate or proof path".into());
    }
    header
        .validate_work(fixture_target(CHILD_BITS)?)
        .map_err(|e| e.to_string())?;
    header
        .check_target(fixture_target(PARENT_BITS)?)
        .map_err(|e| e.to_string())?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matches_wolf_nu8_v6_digests() {
        let hex = include_str!("../../../wcash-zec-parent-nu8/test-vectors/nu8-v6-coinbase.hex");
        let tx = hex::decode(hex.trim()).unwrap();
        let template = Template::from_parts(&tx[58..117], &tx[122..132], DEFAULT_TIMESTAMP);
        assert_eq!(template.coinbase, tx);
        assert_eq!(
            hex::encode(&template.input[36..68]),
            "9853f148d0a90516bad4f9cc3b9353969af3a2807555ab582a74d1afe884a1e5"
        );
        let auth = hex::decode("02f76f5e9c9068666122e5af3f6a0986f33f7df29ec221cc6e9b3207620b2358")
            .unwrap();
        assert_eq!(
            &template.input[68..100],
            &block_commitments_hash(HISTORY, auth.try_into().unwrap())
        );
    }

    #[test]
    fn binds_candidate_to_authorization_root() {
        let first = Template::new([1; 32], DEFAULT_TIMESTAMP);
        let second = Template::new([2; 32], DEFAULT_TIMESTAMP);
        assert_ne!(first.coinbase, second.coinbase);
        assert_eq!(first.input[36..68], second.input[36..68]);
        assert_ne!(first.input[68..100], second.input[68..100]);
        assert!(verify([1; 32], &[]).is_err());
    }

    #[test]
    fn fixed_lab_targets_are_distinct() {
        let child = fixture_target(CHILD_BITS).unwrap();
        let parent = fixture_target(PARENT_BITS).unwrap();
        assert!(!child.includes(parent));
        assert!(parent.includes(child));
        assert!(fixture_target(0).is_err());
    }

    #[test]
    fn solve_and_reject_mismatched_work() {
        let _guard = SOLVER_TEST.lock().unwrap();
        let candidate = [0x21; 32];
        let bytes = mine(candidate).unwrap();
        verify(candidate, &bytes).unwrap();
        let proof = AuxPowProof::decode(&bytes[LAB_MAGIC.len()..]).unwrap();
        let header = proof.parent_header();
        let mut parent = [0; 32];
        parent[29..].copy_from_slice(&[0xff, 0xff, 0x7f]);
        header
            .check_target(Target::from_le_bytes(parent).unwrap())
            .unwrap();
        let mut min_target = [0; 32];
        min_target[0] = 1;
        assert!(header
            .check_target(Target::from_le_bytes(min_target).unwrap())
            .is_err());
        let mut changed = candidate;
        changed[0] ^= 1;
        assert!(verify(changed, &bytes).is_err());
        let h = bytes.len() - PARENT_HEADER_BYTES;
        // WCAZ + version + one-byte length, then V6 transparent coinbase.
        let tx = LAB_MAGIC.len() + 6;
        let reward = tx + 58 + usize::from(bytes[tx + 57]) + 4 + 1;
        assert_eq!(&bytes[reward..reward + 8], &1u64.to_le_bytes());
        for offset in [
            0,
            tx + 8,
            tx + 81,
            reward,
            reward + 12,
            h + 36,
            h + 68,
            h + 104,
            h + 108,
            bytes.len() - 1,
        ] {
            let mut bad = bytes.clone();
            bad[offset] ^= 1;
            assert!(verify(candidate, &bad).is_err(), "changed byte {offset}");
        }
        assert!(verify(candidate, &bytes[..bytes.len() - 1]).is_err());
        let mut trailing = bytes;
        trailing.push(0);
        assert!(verify(candidate, &trailing).is_err());

        // Exercise both APIs in one test so two CPU solvers never run together.
        let time = 1_800_000_025u32;
        let timed = mine_at(candidate, time).unwrap();
        verify_at(candidate, time, &timed).unwrap();
        assert!(verify(candidate, &timed).is_err());
        assert!(verify_at(candidate, time + 25, &timed).is_err());
        let offset = timed.len() - PARENT_HEADER_BYTES + 100;
        assert_eq!(&timed[offset..offset + 4], &time.to_le_bytes());
        let mut altered = timed;
        altered[offset..offset + 4].copy_from_slice(&(time + 25).to_le_bytes());
        assert!(verify_at(candidate, time, &altered).is_err());
        // Even changing the caller's expectation cannot rescue the old work.
        assert!(verify_at(candidate, time + 25, &altered).is_err());
    }
}
