//! Regtest-only block producer, verifier and loopback sync peer.
//! No public RPC, wallet import, real network addresses or parent submission.
#![forbid(unsafe_code)]
mod chain;
mod fork;
mod handoff;
mod parent;

#[cfg(test)]
static TEST_SOLVER: std::sync::Mutex<()> = std::sync::Mutex::new(());

use chain::{payment, Action, Block, State, MAX_FRAME, MAX_HEIGHT};
use eq21_regtest::{Registry, FIXTURE};
use snapshot_supply::TARGET_SECONDS;
use std::{
    env,
    error::Error,
    fs::{self, File},
    io::{self, Read, Write},
    net::{Ipv4Addr, SocketAddr, TcpListener, TcpStream},
    path::Path,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

type Result<T> = std::result::Result<T, Box<dyn Error>>;
const MAGIC: &[u8; 8] = b"EQ21LAB2";
const TIMEOUT: Duration = Duration::from_secs(10);
const USAGE: &str = "usage: eq21d merged-claim DIR JOB | merged-redeem DIR 127.0.0.1:PORT JOB | merged-status DIR | merged-serve DIR | merged-sync DIR 127.0.0.1:PORT HEIGHT | merged-rollback DIR HEIGHT | claim DIR | redeem DIR 127.0.0.1:PORT | produce DIR [--paced] | live DIR | mine DIR HEIGHT | status DIR | serve DIR | sync DIR 127.0.0.1:PORT [HEIGHT] | rollback DIR HEIGHT";

fn ensure(ok: bool, message: &'static str) -> Result<()> {
    if ok {
        Ok(())
    } else {
        Err(message.into())
    }
}

struct Chain<'a> {
    dir: &'a Path,
    _lock: File,
    reg: Registry,
    job: Option<&'a Path>,
    states: Vec<State>,
    blocks: Vec<Vec<u8>>,
}

impl<'a> Chain<'a> {
    fn open(dir: &'a Path, merged: bool, job: Option<&'a Path>) -> Result<Self> {
        let fixture = match env::var_os("EQ21_REGTEST_SNAPSHOT") {
            Some(path) => fs::read_to_string(path)?,
            None => FIXTURE.to_owned(),
        };
        let reg = Registry::load(&fixture)?;
        let reg = if merged { reg.with_zcash_parent() } else { reg };
        fs::create_dir_all(dir)?;
        let marker = dir.join(".eq21-regtest");
        if !marker.try_exists()? {
            ensure(
                fs::read_dir(dir)?.next().is_none(),
                "use a dedicated empty node directory",
            )?;
            let mut out = File::create_new(&marker)?;
            out.write_all(&reg.genesis())?;
            out.sync_all()?;
        }
        ensure(marker.symlink_metadata()?.is_file(), "not a regular marker")?;
        let mut lock = File::open(&marker)?;
        lock.try_lock()?;
        let mut network = Vec::new();
        (&mut lock).take(33).read_to_end(&mut network)?;
        ensure(network == reg.genesis(), "foreign data directory")?;

        let mut chain = Self {
            dir,
            _lock: lock,
            states: vec![State::start(&reg, merged)],
            job,
            blocks: vec![],
            reg,
        };
        for h in 1..=MAX_HEIGHT {
            let file = dir.join(format!("{h}.json"));
            if !file.try_exists()? {
                continue;
            }
            ensure(
                h == chain.state().height + 1 && file.symlink_metadata()?.is_file(),
                "gap or non-regular block",
            )?;
            let mut data = Vec::new();
            File::open(file)?
                .take(MAX_FRAME as u64 + 1)
                .read_to_end(&mut data)?;
            ensure(data.len() <= MAX_FRAME, "block too large")?;
            chain.append(serde_json::from_slice(&data)?, false, None)?;
        }
        Ok(chain)
    }

    fn state(&self) -> &State {
        self.states.last().expect("genesis is never removed")
    }

    fn append(&mut self, block: Block, persist: bool, deadline: Option<Instant>) -> Result<()> {
        let encoded = serde_json::to_vec(&block)?;
        ensure(encoded.len() <= MAX_FRAME, "oversize block")?;
        let next = self.state().validate(&self.reg, &block)?;
        if persist {
            let file = self.dir.join(format!("{}.json", block.height));
            let tmp = self
                .dir
                .join(format!(".{}-{}.tmp", block.height, std::process::id()));
            let mut output = File::create_new(&tmp)?;
            output.write_all(&encoded)?;
            output.sync_all()?;
            if let Some(time) = deadline {
                std::thread::sleep(time.saturating_duration_since(Instant::now()));
            }
            // Install atomically without replacing an existing block.
            fs::hard_link(&tmp, &file)?;
            fs::remove_file(tmp)?;
            File::open(self.dir)?.sync_all()?;
            if deadline.is_some() {
                eprintln!(
                    "published {} {}",
                    block.height,
                    SystemTime::now().duration_since(UNIX_EPOCH)?.as_millis()
                );
            }
        }
        self.states.push(next);
        self.blocks.push(encoded);
        Ok(())
    }

    fn rollback(&mut self, height: u32) -> Result<()> {
        ensure(height <= self.state().height, "cannot roll forward")?;
        while self.state().height > height {
            fs::remove_file(self.dir.join(format!("{}.json", self.state().height)))?;
            self.blocks.pop();
            self.states.pop();
        }
        File::open(self.dir)?.sync_all()?;
        Ok(())
    }

    fn listen() -> Result<TcpListener> {
        let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0))?;
        println!("{}", listener.local_addr()?);
        io::stdout().flush()?;
        Ok(listener)
    }

    // A client identifies its last verified block. A matching length alone
    // is not sufficient evidence that the two nodes share a prefix.
    fn range(&self, peer: &mut TcpStream, live: bool) -> Result<std::ops::Range<usize>> {
        peer.set_read_timeout(Some(TIMEOUT))?;
        peer.set_write_timeout(Some(TIMEOUT))?;
        let mut request = [0; 42];
        peer.read_exact(&mut request)?;
        ensure(&request[..8] == MAGIC, "wrong protocol")?;
        let from = usize::from(request[8]);
        let to = usize::from(request[9]);
        if live {
            ensure(
                (from, to) == (0, 2),
                "live mode requires genesis to height 2",
            )?;
        } else {
            ensure(from <= to && to <= self.blocks.len(), "unavailable range")?;
        }
        if request[10..] != self.states[from].locator()? {
            peer.write_all(b"MISMATCH")?;
            return Err("divergent chain".into());
        }
        peer.write_all(MAGIC)?;
        Ok(from..to)
    }

    fn send(peer: &mut TcpStream, frame: &[u8]) -> Result<()> {
        peer.write_all(&(frame.len() as u32).to_be_bytes())?;
        peer.write_all(frame)?;
        Ok(())
    }

    fn respond(&self, mut peer: TcpStream) -> Result<()> {
        let range = self.range(&mut peer, false)?;
        for frame in &self.blocks[range] {
            Self::send(&mut peer, frame)?;
        }
        Ok(())
    }

    fn produce(&mut self, paced: bool, live: bool) -> Result<()> {
        ensure(self.state().height == 0, "produce requires genesis")?;
        let mut stream = if live {
            let (mut peer, _) = Self::listen()?.accept()?;
            self.range(&mut peer, true)?;
            Some(peer)
        } else {
            None
        };
        let actions = payment(&self.reg)?;
        let start = Instant::now();
        for action in actions {
            let block = self.state().solve(&self.reg, action)?;
            let deadline = paced
                .then(|| start + Duration::from_secs(u64::from(block.height) * TARGET_SECONDS));
            self.append(block, true, deadline)?;
            if let Some(peer) = stream.as_mut() {
                Self::send(peer, self.blocks.last().ok_or("missing block")?)?;
            }
        }
        Ok(())
    }

    fn serve(&self) -> Result<()> {
        let listener = Self::listen()?;
        for conn in listener.incoming() {
            if let Err(err) = self.respond(conn?) {
                eprintln!("rejected request: {err}");
            }
        }
        Ok(())
    }

    fn sync(&mut self, addr: SocketAddr, stop: u32) -> Result<()> {
        ensure(
            addr.ip() == Ipv4Addr::LOCALHOST && addr.port() > 0,
            "loopback peers only",
        )?;
        ensure(
            (self.state().height..=MAX_HEIGHT).contains(&stop),
            "invalid range",
        )?;
        let mut peer = TcpStream::connect_timeout(&addr, TIMEOUT)?;
        // Allow time for the peer to prove the payment and solve the next job.
        peer.set_read_timeout(Some(Duration::from_secs(90)))?;
        peer.set_write_timeout(Some(TIMEOUT))?;
        let mut request = MAGIC.to_vec();
        request.extend([self.state().height as u8, stop as u8]);
        request.extend(self.state().locator()?);
        peer.write_all(&request)?;
        let mut magic = [0; 8];
        peer.read_exact(&mut magic)?;
        ensure(magic != *b"MISMATCH", "divergent chain")?;
        ensure(&magic == MAGIC, "wrong protocol")?;
        while self.state().height < stop {
            let mut size = [0; 4];
            peer.read_exact(&mut size)?;
            let n = u32::from_be_bytes(size) as usize;
            ensure((1..=MAX_FRAME).contains(&n), "invalid frame length")?;
            let mut data = vec![0; n];
            peer.read_exact(&mut data)?;
            self.append(serde_json::from_slice(&data)?, true, None)?;
        }
        Ok(())
    }
}

fn run() -> Result<()> {
    let args = env::args().skip(1).collect::<Vec<_>>();
    let [command, dir, rest @ ..] = args.as_slice() else {
        return Err(USAGE.into());
    };
    if command.starts_with("fork-") {
        return fork::run(command, Path::new(dir), rest);
    }
    let merged = command.starts_with("merged-");
    let job = match (command.as_str(), rest) {
        ("merged-claim", [file]) | ("merged-redeem", [_, file]) => Some(Path::new(file)),
        _ => None,
    };
    let mut chain = Chain::open(Path::new(dir), merged, job)?;
    match (command.as_str(), rest) {
        ("status" | "merged-status", []) => (),
        ("merged-claim", [_]) => handoff::claim(&mut chain)?,
        ("merged-redeem", [peer, _]) => handoff::redeem(&mut chain, peer.parse()?)?,
        ("claim", []) => handoff::claim(&mut chain)?,
        ("redeem", [peer]) => handoff::redeem(&mut chain, peer.parse()?)?,
        ("produce", []) => chain.produce(false, false)?,
        ("produce", [flag]) if flag == "--paced" => chain.produce(true, false)?,
        ("live", []) => chain.produce(true, true)?,
        ("mine", [height]) => {
            let height: u32 = height.parse()?;
            ensure(
                (chain.state().height + 1..=MAX_HEIGHT).contains(&height),
                "invalid mining height",
            )?;
            while chain.state().height < height {
                let block = chain.state().solve(&chain.reg, Action::Empty {})?;
                chain.append(block, true, None)?;
            }
        }
        ("serve" | "merged-serve", []) => return chain.serve(),
        ("sync", [peer]) => chain.sync(peer.parse()?, 2)?,
        ("sync" | "merged-sync", [peer, height]) => chain.sync(peer.parse()?, height.parse()?)?,
        ("rollback" | "merged-rollback", [height]) => chain.rollback(height.parse()?)?,
        _ => return Err(USAGE.into()),
    }
    println!("{}", serde_json::to_string(chain.state())?);
    Ok(())
}

fn main() {
    if let Err(err) = run() {
        eprintln!("eq21d: {err}");
        std::process::exit(1);
    }
}
