//! Input from the disposable local Zcash template coordinator. Only the
//! miner reads this file. Peers verify the proof from the block itself.
use super::{ensure, Result, MAX_FRAME};
use eq21_miner::merged::Job;
use eq21_regtest::Id;
use serde::Deserialize;
use std::{
    fs::File,
    io::{ErrorKind, Read},
    path::Path,
    time::{Duration, Instant},
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Task {
    previous: String,
    history: String,
    bits: String,
    time: u32,
    coinbase: String,
    txid: String,
    commitments: String,
}

fn raw(display: &str) -> Result<Id> {
    let mut h = [0; 32];
    hex::decode_to_slice(display, &mut h)?;
    h.reverse();
    Ok(h)
}

pub(super) fn genesis() -> Id {
    raw("05a60a92d99d85997cce3b87616c089f6124d7342af37106edc76126334a2c38")
        .expect("the fixed testnet genesis hash has 32 bytes")
}

fn task(path: &Path, prev: Id) -> Result<(Job, Id, Id)> {
    let start = Instant::now();
    let file = loop {
        match File::open(path) {
            Ok(f) => break f,
            Err(e)
                if e.kind() == ErrorKind::NotFound && start.elapsed() < Duration::from_secs(40) =>
            {
                std::thread::sleep(Duration::from_millis(20))
            }
            Err(e) => return Err(e.into()),
        }
    };
    ensure(file.metadata()?.is_file(), "job must be a regular file")?;
    let mut input = Vec::new();
    file.take(u64::try_from(MAX_FRAME)? + 1)
        .read_to_end(&mut input)?;
    ensure(input.len() <= MAX_FRAME, "oversize job")?;
    let task: Task = serde_json::from_slice(&input)?;
    ensure(raw(&task.previous)? == prev, "parent job has stale tip")?;
    let job = Job {
        previous: prev,
        time: task.time,
        bits: u32::from_str_radix(&task.bits, 16)?,
        coinbase: hex::decode(task.coinbase)?,
        history: raw(&task.history)?,
    };
    Ok((job, raw(&task.txid)?, raw(&task.commitments)?))
}

pub(super) fn mine(path: &Path, candidate: Id, height: u32, prev: Id) -> Result<Vec<u8>> {
    let (job, txid, commitments) = task(path, prev)?;
    Ok(job.mine(candidate, height, txid, commitments)?)
}

pub(super) fn prepare(path: &Path, candidate: Id, height: u32, prev: Id) -> Result<Vec<u8>> {
    let (job, txid, commitments) = task(path, prev)?;
    let (input, coinbase) = job.prepare(candidate, height, txid, commitments)?;
    let mut work = b"EQ21ZEC1".to_vec();
    work.extend(job.history);
    work.extend(input);
    work.extend([0; 32 + 1347]);
    work.push(1);
    work.extend(coinbase);
    Ok(work)
}
