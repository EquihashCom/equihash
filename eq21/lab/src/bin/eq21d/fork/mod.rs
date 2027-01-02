//! Local Bitcoin-prefix node. The receiving peer starts with an empty
//! directory and reconstructs the Bitcoin outputs before accepting EQ21.
mod ledger;
mod session;

use super::{ensure, parent, Chain, Result, MAX_FRAME, TIMEOUT};
use eq21_ironwood::Receiver;
use ledger::{Action, Block, Ledger, H};
use snapshot_supply::TARGET_SECONDS;
use std::{
    fs::{self, File},
    io::{ErrorKind, Read, Write},
    net::{Ipv4Addr, SocketAddr, TcpStream},
    path::Path,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

const MAGIC: &[u8; 8] = b"EQ21BTC1";
const SYNC: &[u8; 8] = b"EQ21HST2";
const USAGE:&str="usage: eq21d fork-init DIR HISTORY | fork-send DIR JOB | fork-redeem DIR PEER JOB | fork-serve DIR | fork-sync DIR PEER | fork-session DIR | fork-status DIR | fork-trace DIR TXID:VOUT | fork-probe DIR | fork-work DIR JOB [ACTION] | fork-solve DIR JOB [ACTION] | fork-check DIR BLOCK | fork-append DIR BLOCK";
const ARCHIVE: &str = "bitcoin-history.hex";
const LIMIT: usize = 256_000;

fn read(path: &Path, max: usize) -> Result<Vec<u8>> {
    ensure(path.symlink_metadata()?.is_file(), "regular file required")?;
    let mut data = Vec::new();
    File::open(path)?
        .take(u64::try_from(max)? + 1)
        .read_to_end(&mut data)?;
    ensure(data.len() <= max, "oversized input")?;
    Ok(data)
}

fn install(dir: &Path, name: &str, data: &[u8], at: Option<Instant>) -> Result<()> {
    let tmp = dir.join(format!(".{name}.tmp"));
    let mut f = File::create_new(&tmp)?;
    f.write_all(data)?;
    f.sync_all()?;
    if let Some(deadline) = at {
        std::thread::sleep(deadline.saturating_duration_since(Instant::now()));
    }
    fs::hard_link(&tmp, dir.join(name))?;
    fs::remove_file(tmp)?;
    File::open(dir)?.sync_all()?;
    Ok(())
}

fn receive(peer: &mut TcpStream, max: usize) -> Result<Vec<u8>> {
    let mut len = [0; 4];
    peer.read_exact(&mut len)?;
    let n = usize::try_from(u32::from_be_bytes(len))?;
    ensure((1..=max).contains(&n), "invalid frame size")?;
    let mut data = vec![0; n];
    peer.read_exact(&mut data)?;
    Ok(data)
}

fn configure(peer: &TcpStream) -> Result<()> {
    peer.set_nonblocking(false)?;
    peer.set_read_timeout(Some(Duration::from_secs(110)))?;
    peer.set_write_timeout(Some(TIMEOUT))?;
    Ok(())
}

fn exchange(
    dir: &Path,
    ledger: &mut Ledger,
    peer: &mut TcpStream,
    local: Option<(Block, Instant)>,
) -> Result<Instant> {
    let (bytes, at) = match local {
        Some((block, at)) => (serde_json::to_vec(&block)?, Some(at)),
        None => (receive(peer, MAX_FRAME)?, None),
    };
    let arrived = Instant::now();
    ensure(bytes.len() <= MAX_FRAME, "oversized block")?;
    let b: Block = serde_json::from_slice(&bytes)?;
    let next = ledger.apply(&b)?;
    install(dir, &format!("{}.json", b.height), &bytes, at)?;
    if at.is_some() {
        eprintln!(
            "published {} {}",
            b.height - H,
            SystemTime::now().duration_since(UNIX_EPOCH)?.as_millis()
        );
        Chain::send(peer, &bytes)?;
    }
    *ledger = next;
    Ok(arrived)
}

fn fresh(dir: &Path) -> Result<()> {
    fs::create_dir_all(dir)?;
    ensure(
        fs::read_dir(dir)?.next().is_none(),
        "use an empty fork directory",
    )
}

fn load(dir: &Path) -> Result<Ledger> {
    let mut ledger = if dir.join("snapshot.dat").try_exists()? {
        ensure(!dir.join(ARCHIVE).try_exists()?, "ambiguous Bitcoin input")?;
        let wanted = read(&dir.join("inputs.txt"), 4096 * 80)?;
        let mut inputs = std::collections::BTreeSet::new();
        for op in std::str::from_utf8(&wanted)?.lines() {
            ensure(
                inputs.insert(op.parse()?) && inputs.len() <= 4096,
                "duplicate or excessive selection",
            )?;
        }
        let file = File::open(dir.join("snapshot.dat"))?;
        ensure(file.metadata()?.is_file(), "regular snapshot required")?;
        Ledger::from_snapshot(file, &inputs)?
    } else {
        Ledger::start(&read(&dir.join(ARCHIVE), LIMIT)?)?
    };
    let mut last = ledger.height;
    for item in fs::read_dir(dir)? {
        let name = item?.file_name();
        if let Some(stem) = name.to_str().and_then(|x| x.strip_suffix(".json")) {
            let h: u32 = stem.parse()?;
            ensure(
                h > ledger.height && h.to_string() == stem,
                "invalid block name",
            )?;
            last = last.max(h);
        }
    }
    for h in ledger.height + 1..=last {
        let path = dir.join(format!("{h}.json"));
        ledger = ledger.apply(&serde_json::from_slice(&read(&path, MAX_FRAME)?)?)?;
    }
    Ok(ledger)
}

fn work(state: &Ledger, job: &Path, action: Action, solve: bool) -> Result<serde_json::Value> {
    let mut block = state.candidate(action)?;
    state.validate_candidate(&block)?;
    let candidate = block.id(state.domain)?;
    let make = if solve { parent::mine } else { parent::prepare };
    block.work = hex::encode(make(
        job,
        candidate,
        block.height - state.base,
        state.parent,
    )?);
    ensure(
        serde_json::to_vec(&block)?.len() <= MAX_FRAME,
        "oversized block",
    )?;
    Ok(serde_json::json!({"candidate":hex::encode(candidate),"block":block}))
}

fn check_block(dir: &Path, state: &Ledger, data: &[u8], append: bool) -> Result<Ledger> {
    ensure(data.len() <= MAX_FRAME, "oversized block")?;
    let next = state.apply(&serde_json::from_slice(data)?)?;
    if append {
        install(dir, &format!("{}.json", next.height), data, None)?;
    }
    Ok(next)
}

fn accept(magic: &[u8; 8]) -> Result<TcpStream> {
    let listener = Chain::listen()?;
    listener.set_nonblocking(true)?;
    let start = Instant::now();
    let mut peer = loop {
        match listener.accept() {
            Ok((s, _)) => break s,
            Err(e) if e.kind() == ErrorKind::WouldBlock && start.elapsed() < TIMEOUT => {
                std::thread::sleep(Duration::from_millis(10))
            }
            Err(e) => return Err(e.into()),
        }
    };
    configure(&peer)?;
    let mut hello = [0; 8];
    peer.read_exact(&mut hello)?;
    ensure(&hello == magic, "wrong fork protocol")?;
    Ok(peer)
}

fn serve(dir: &Path) -> Result<Ledger> {
    let state = load(dir)?;
    ensure(
        state.base == H,
        "peer sync requires the Bitcoin history fixture",
    )?;
    let mut peer = accept(SYNC)?;
    Chain::send(&mut peer, &read(&dir.join(ARCHIVE), LIMIT)?)?;
    peer.write_all(&state.height.to_be_bytes())?;
    for h in H + 1..=state.height {
        Chain::send(&mut peer, &read(&dir.join(format!("{h}.json")), MAX_FRAME)?)?;
    }
    peer.write_all(&hex::decode(&state.tip)?)?;
    peer.write_all(&state.parent)?;
    Ok(state)
}

fn send(dir: &Path, job: &Path) -> Result<Ledger> {
    let mut state = load(dir)?;
    ensure(state.height == H, "fork sender needs Bitcoin tip")?;
    let mut peer = accept(MAGIC)?;
    Chain::send(&mut peer, &read(&dir.join(ARCHIVE), LIMIT)?)?;
    let mut receiver = [0; 43];
    peer.read_exact(&mut receiver)?;
    let at = Instant::now() + Duration::from_secs(TARGET_SECONDS);
    let block = state.mine(state.pay(&receiver)?, job)?;
    exchange(dir, &mut state, &mut peer, Some((block, at)))?;
    exchange(dir, &mut state, &mut peer, None)?;
    peer.write_all(&hex::decode(&state.tip)?)?;
    peer.write_all(&state.parent)?;
    Ok(state)
}

fn download(dir: &Path, addr: SocketAddr, job: Option<&Path>) -> Result<Ledger> {
    ensure(
        addr.ip() == Ipv4Addr::LOCALHOST && addr.port() > 0,
        "loopback only",
    )?;
    fresh(dir)?;
    let mut peer = TcpStream::connect_timeout(&addr, TIMEOUT)?;
    configure(&peer)?;
    peer.write_all(if job.is_some() { MAGIC } else { SYNC })?;
    let archive = receive(&mut peer, LIMIT)?;
    let mut state = Ledger::start(&archive)?;
    install(dir, ARCHIVE, &archive, None)?;
    if let Some(job) = job {
        let wallet = Receiver::generate()?;
        peer.write_all(&wallet.address())?;
        let arrived = exchange(dir, &mut state, &mut peer, None)?;
        let at = arrived + Duration::from_secs(TARGET_SECONDS);
        let block = state.mine(state.withdraw(wallet)?, job)?;
        exchange(dir, &mut state, &mut peer, Some((block, at)))?;
    } else {
        let mut height = [0; 4];
        peer.read_exact(&mut height)?;
        let stop = u32::from_be_bytes(height);
        ensure(
            (H..=H + 100_000).contains(&stop),
            "peer history outside sync limit",
        )?;
        for _ in H + 1..=stop {
            exchange(dir, &mut state, &mut peer, None)?;
        }
    }
    let mut ack = [0; 64];
    peer.read_exact(&mut ack)?;
    ensure(
        hex::encode(&ack[..32]) == state.tip && ack[32..] == state.parent,
        "fork tips diverged",
    )?;
    Ok(state)
}

pub(super) fn run(command: &str, dir: &Path, args: &[String]) -> Result<()> {
    let state = match (command, args) {
        ("fork-init", [file]) => {
            let data = read(Path::new(file), LIMIT)?;
            let ledger = Ledger::start(&data)?;
            fresh(dir)?;
            install(dir, ARCHIVE, &data, None)?;
            ledger
        }
        ("fork-check" | "fork-append", [file]) => check_block(
            dir,
            &load(dir)?,
            &read(Path::new(file), MAX_FRAME)?,
            command == "fork-append",
        )?,
        ("fork-work" | "fork-solve", [job, files @ ..]) if files.len() <= 1 => {
            let action = match files.first() {
                None => Action::Empty {},
                Some(file) => serde_json::from_slice(&read(Path::new(file), MAX_FRAME)?)?,
            };
            println!(
                "{}",
                work(&load(dir)?, Path::new(job), action, command == "fork-solve")?
            );
            return Ok(());
        }
        ("fork-send", [job]) => send(dir, Path::new(job))?,
        ("fork-redeem", [peer, job]) => download(dir, peer.parse()?, Some(Path::new(job)))?,
        ("fork-serve", []) => serve(dir)?,
        ("fork-sync", [peer]) => download(dir, peer.parse()?, None)?,
        ("fork-session", []) => return session::serve(dir),
        ("fork-status", []) => load(dir)?,
        ("fork-trace", [op]) => {
            println!("{}", load(dir)?.trace(op.parse()?)?);
            return Ok(());
        }
        ("fork-probe", []) => {
            ensure(load(dir)?.height > H, "no direct spend")?;
            let b: Block =
                serde_json::from_slice(&read(&dir.join(format!("{}.json", H + 1)), MAX_FRAME)?)?;
            println!("{}", serde_json::to_string(&b.probe()?)?);
            return Ok(());
        }
        _ => return Err(USAGE.into()),
    };
    println!("{}", state.status()?);
    Ok(())
}
