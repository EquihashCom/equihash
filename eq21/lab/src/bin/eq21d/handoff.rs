//! Two disposable local nodes alternate production. B sends its public receiver,
//! then only ordinary public blocks and a final tip acknowledgement are exchanged.
//! The address exchange is unauthenticated and strictly for loopback regtest.
use super::{ensure, Action, Block, Chain, Result, MAX_FRAME, TARGET_SECONDS, TIMEOUT};
use eq21_ironwood::{check_shield, shield_to, Receiver};
use eq21_regtest::{test_destination, CLAIM_FEE, EXIT_FEE};
use std::{
    io::{ErrorKind, Read, Write},
    net::{Ipv4Addr, SocketAddr, TcpStream},
    time::{Duration, Instant},
};

const MAGIC: &[u8; 8] = b"EQ21XFR1";
const SLOT: Duration = Duration::from_secs(TARGET_SECONDS);
const PROOF_TIMEOUT: Duration = Duration::from_secs(100);

fn read_block(peer: &mut TcpStream) -> Result<Block> {
    let mut size = [0; 4];
    peer.read_exact(&mut size)?;
    let n = usize::try_from(u32::from_be_bytes(size))?;
    ensure((1..=MAX_FRAME).contains(&n), "invalid handoff block size")?;
    let mut data = vec![0; n];
    peer.read_exact(&mut data)?;
    Ok(serde_json::from_slice(&data)?)
}

fn publish(chain: &mut Chain<'_>, peer: &mut TcpStream, action: Action, at: Instant) -> Result<()> {
    let block = chain
        .state()
        .solve_with_job(&chain.reg, action, chain.job)?;
    chain.append(block, true, Some(at))?;
    Chain::send(peer, chain.blocks.last().ok_or("missing mined block")?)
}

/// A knows the public regtest claim key, but never has B's spending key.
pub(super) fn claim(chain: &mut Chain<'_>) -> Result<()> {
    ensure(chain.state().height == 0, "claim requires genesis")?;
    let listener = Chain::listen()?;
    listener.set_nonblocking(true)?;
    let start = Instant::now();
    let mut peer = loop {
        match listener.accept() {
            Ok((stream, _)) => break stream,
            Err(e) if e.kind() == ErrorKind::WouldBlock && start.elapsed() < TIMEOUT => {
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(e) => return Err(e.into()),
        }
    };
    // Accepted sockets inherit the nonblocking listener mode on macOS.
    peer.set_nonblocking(false)?;
    peer.set_write_timeout(Some(TIMEOUT))?;
    peer.set_read_timeout(Some(TIMEOUT))?;
    let mut hello = [0; 40];
    peer.read_exact(&mut hello)?;
    ensure(
        &hello[..8] == MAGIC && hello[8..] == chain.reg.genesis(),
        "wrong handoff network",
    )?;
    let mut address = [0; 43];
    peer.read_exact(&mut address)?;

    let at = Instant::now() + SLOT;
    let amount = chain
        .reg
        .value(0)
        .checked_sub(CLAIM_FEE)
        .ok_or("insufficient claim")?;
    let bundle = shield_to(&address, amount)?;
    let payment = check_shield(&bundle, amount)?;
    let action = Action::Shield {
        claim: Box::new(chain.reg.sign_example(0, payment.effects)),
        amount,
        bundle: hex::encode(bundle),
    };
    publish(chain, &mut peer, action, at)?;
    peer.set_read_timeout(Some(PROOF_TIMEOUT))?;
    let block = read_block(&mut peer)?;
    ensure(
        matches!(block.action, Action::Unshield { .. }),
        "expected withdrawal",
    )?;
    chain.append(block, true, None)?;
    peer.write_all(&hex::decode(&chain.state().tip)?)?;
    Ok(())
}

/// B validates and persists A's block before attempting trial decryption.
/// The wallet is generated inside this process and discarded on exit.
pub(super) fn redeem(chain: &mut Chain<'_>, addr: SocketAddr) -> Result<()> {
    ensure(chain.state().height == 0, "redeem requires genesis")?;
    ensure(
        addr.ip() == Ipv4Addr::LOCALHOST && addr.port() > 0,
        "loopback peers only",
    )?;
    let wallet = Receiver::generate()?;
    let mut peer = TcpStream::connect_timeout(&addr, TIMEOUT)?;
    peer.set_read_timeout(Some(PROOF_TIMEOUT))?;
    peer.set_write_timeout(Some(TIMEOUT))?;
    peer.write_all(MAGIC)?;
    peer.write_all(&chain.reg.genesis())?;
    peer.write_all(&wallet.address())?;

    let block = read_block(&mut peer)?;
    let at = Instant::now() + SLOT;
    ensure(
        matches!(block.action, Action::Shield { .. }),
        "expected shield",
    )?;
    chain.append(block, true, None)?;
    let (amount, bundle) = chain.state().deposit()?;
    let script = test_destination(2);
    let receipt = wallet.withdraw(bundle, amount, EXIT_FEE, script.as_bytes())?;
    let action = Action::Unshield {
        amount: receipt.withdrawn,
        script: hex::encode(script.as_bytes()),
        bundle: hex::encode(receipt.spend_bytes()),
    };
    publish(chain, &mut peer, action, at)?;
    let mut tip = [0; 32];
    peer.read_exact(&mut tip)?;
    ensure(
        hex::encode(tip) == chain.state().tip,
        "different final tips",
    )
}
