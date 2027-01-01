//! Replay solved, synthetic Wolf headers. No solver, pool, or live chain.
//! Keep the NU8 parser, recipient, reward and context checks separate launch gates.
use bitcoin::{
    hashes::{sha256, Hash},
    CompactTarget, Target as BitcoinTarget,
};
use std::path::Path;
use wcash_zcash_aux::{
    auth_data_merkle_root, block_commitments_hash, miner_data_commitment, sha256d_merkle_root,
    validate_miner_data_commitment, AuxPowProof, Target,
};

fn target(bits: u32) -> Target {
    let standard = BitcoinTarget::from_compact(CompactTarget::from_consensus(bits));
    assert_eq!(standard.to_compact_lossy().to_consensus(), bits);
    Target::from_le_bytes(standard.to_le_bytes()).unwrap()
}

fn replay(name: &str, sha: &str, parent_bits: u32, dual: bool) {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../wcash-zcash-aux/test-vectors/nu8");
    let read = |ext: &str| std::fs::read_to_string(dir.join(format!("{name}.{ext}"))).unwrap();
    let vector: serde_json::Value = serde_json::from_str(&read("json")).unwrap();
    let bytes = hex::decode(read("proof.hex").trim()).unwrap();
    assert_eq!(sha256::Hash::hash(&bytes).to_string(), sha);
    let field = |name: &str| -> [u8; 32] {
        hex::decode(vector[name].as_str().unwrap())
            .unwrap()
            .try_into()
            .unwrap()
    };
    let proof = AuxPowProof::decode(&bytes).unwrap();
    assert_eq!(proof.encode().unwrap(), bytes);
    let header = proof.parent_header();
    assert_eq!(header.advertised_n_bits(), parent_bits);
    assert_eq!(header.block_hash().into_le_bytes(), field("parent_hash_le"));
    // Child difficulty is fixed independently of the parent for these test vectors.
    let child = target(0x203f_ffff);
    header
        .validate_work(child)
        .expect("Equihash 200,9 and child target");
    assert_eq!(header.check_target(target(parent_bits)).is_ok(), dual);

    // The two digests below are inputs from upstream vectors, not independently
    // authenticated by the complete Zebra coinbase decoder in this small test.
    let tx_root = sha256d_merkle_root(
        field("coinbase_txid_le"),
        proof.parent_merkle_branch(),
        proof.parent_coinbase_index(),
    )
    .unwrap();
    assert_eq!(tx_root, header.merkle_root());
    let auth_root = auth_data_merkle_root(
        field("coinbase_auth_digest_le"),
        proof.auth_data_merkle_branch(),
        proof.auth_data_coinbase_index(),
    )
    .unwrap();
    assert_eq!(
        block_commitments_hash(proof.chain_history_root(), auth_root),
        header.block_commitments_hash()
    );

    // Fixed layout only for the pinned V6 fixtures. Never parse live data this way.
    let cb = proof.coinbase_bytes();
    let mut source = hex::decode(
        include_str!("../../../wcash-zec-parent-nu8/test-vectors/nu8-v6-coinbase.hex").trim(),
    )
    .unwrap();
    assert_eq!(
        sha256::Hash::hash(&source).to_string(),
        vector["source_coinbase_sha256"]
    );
    // The source is the pre-job template. Wolf replaces its 44-byte suffix.
    source[73..117]
        .copy_from_slice(&miner_data_commitment(field("child_hash_le"), &[], 0, 7).unwrap());
    assert_eq!(cb, source);
    assert_eq!(&cb[8..12], &0x42e13092u32.to_le_bytes());
    assert_eq!(&cb[57..62], &[59, 3, 0x88, 0x3a, 0x38]);
    let data = &cb[62..117];
    let bind = |id| {
        validate_miner_data_commitment(
            data,
            id,
            proof.auxiliary_merkle_branch(),
            proof.auxiliary_index(),
        )
    };
    let mut id = field("child_hash_le");
    bind(id).expect("fixture child");
    id[0] ^= 1;
    assert!(bind(id).is_err());
    let mut malformed = bytes.clone();
    malformed.push(0);
    assert!(AuxPowProof::decode(&malformed).is_err());
    // Isolate the fixed solver-independent verification from target rejection.
    let mut changed = bytes;
    *changed.last_mut().unwrap() ^= 1;
    let invalid = AuxPowProof::decode(&changed).unwrap();
    assert!(invalid.parent_header().validate_work(Target::MAX).is_err());
}

#[test]
fn nu8_v6_dual_winner() {
    replay(
        "nu8-v6-dual",
        "b0713dedd530b032887a34be6cf834c8ca7da509e9c9cdbb161c2d3c728143d6",
        0x207fffff,
        true,
    );
}

#[test]
fn nu8_v6_child_only_winner() {
    replay(
        "nu8-v6-wec-only",
        "f4a485915fb346b1b48e010011c987b4b8ea9d8b6f1e8804067778a4ee31b1a3",
        0x1f00ffff,
        false,
    );
}
