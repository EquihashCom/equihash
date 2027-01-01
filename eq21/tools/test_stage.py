#!/usr/bin/env python3
"""Test staging, restricted RPC and archive recovery on a disposable Core node."""

import argparse
import base64
from contextlib import closing, contextmanager
import http.client
import json
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SETUP = runpy.run_path(str(HERE / "stage_core.py"))
ARCHIVE = runpy.run_path(str(HERE / "archive.py"))
BTC = runpy.run_path(str(HERE / "bitcoin_history.py"))
check = ARCHIVE["require"]


@contextmanager
def daemon(command, data, chain, port, ready):
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL) as process:
        try:
            with closing(ARCHIVE["LocalCore"](data, chain, port)) as rpc:
                deadline = time.monotonic() + 40
                while time.monotonic() < deadline:
                    check(process.poll() is None, "staged node exited")
                    try:
                        state = rpc("getblockchaininfo")
                        if state["chain"] == chain and ready(state):
                            break
                    except (FileNotFoundError, ConnectionError, http.client.HTTPException, ValueError):
                        rpc.close()
                    time.sleep(.2)
                else:
                    raise TimeoutError("Staged node did not reach the expected state")
                yield rpc
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
                    raise


def check_offline(home, port):
    cli = [home / "bin/bitcoin-cli", f"-datadir={home / 'data'}",
           "-rpcconnect=127.0.0.1", f"-rpcport={port}", "-rpcclienttimeout=10"]
    info = json.loads(subprocess.check_output([*cli, "getnetworkinfo"], timeout=15))
    check(not info["networkactive"] and info["connections"] == 0, "active network")
    denied = subprocess.run([*cli, "getmemoryinfo"], timeout=15, capture_output=True)
    check(denied.returncode != 0 and b"403" in denied.stderr, "RPC whitelist failed")


def exercise(root, tarball):
    home = root / "core"
    fake = root / "bad.tar.gz"
    fake.write_bytes(b"not a release")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    try:
        SETUP["stage"](fake, home, "regtest", port)
    except ValueError:
        check(not home.exists(), "Bad download created a node directory")
    else:
        raise ValueError("Accepted wrong release")
    SETUP["stage"](tarball, home, "regtest", port)
    try:
        SETUP["stage"](tarball, home, "regtest", port)
    except FileExistsError:
        print("PASS package pin, host check and existing-directory refusal")
    else:
        raise ValueError("Reused an existing node")
    data = home / "data"
    cmd = [home / "bin/bitcoind", f"-datadir={data}", "-mocktime=1700000100",
           "-printtoconsole=0", "-nosettings"]
    # Seed a new private regtest once before starting the restricted reader.
    # No corresponding mainnet bootstrap RPC exists.
    (data / "bitcoin.conf").rename(root / "reader.conf")
    seed = [*cmd, "-conf=/dev/null", "-regtest", "-listen=0", "-networkactive=0",
            "-disablewallet", "-dnsseed=0", "-connect=0", "-fixedseeds=0", "-coinstatsindex",
            "-rpcbind=127.0.0.1", "-rpcallowip=127.0.0.1", f"-rpcport={port}",
            "-rpcwhitelist=__cookie__:submitblock,getblockchaininfo"]
    with daemon(seed, data, "regtest", port, lambda state: state["blocks"] == 0) as rpc:
        cookie = (data / "regtest/.cookie").read_bytes().strip()
        headers = {"Content-Type": "application/json",
                   "Authorization": "Basic " + base64.b64encode(cookie).decode("ascii")}
        for line in BTC["FIXTURE"].read_text().splitlines()[1:]:
            body = json.dumps(dict(jsonrpc="2.0", id=1, method="submitblock", params=[line]))
            rpc.connection.request("POST", "/", body, headers)
            with rpc.connection.getresponse() as reply:
                check(reply.status == 200 and json.loads(reply.read(4096))["result"] is None,
                      "Seed block rejected")
        check(rpc("getblockchaininfo")["bestblockhash"] == BTC["TIP"], "Wrong seed tip")
    (root / "reader.conf").rename(data / "bitcoin.conf")

    def ready(state):
        return state["blocks"] == BTC["HEIGHT"] and not state["initialblockdownload"]

    with daemon(cmd, data, "regtest", port, ready) as rpc:
        check_offline(home, port)
        try:
            rpc("getmemoryinfo")
        except ValueError:
            print("PASS inactive networking, Core cookie method restrictions and client allowlist")
        else:
            raise ValueError("Unexpected RPC client access")
        db = root / "history.db"
        params = (rpc, db, "regtest", BTC["HEIGHT"], BTC["TIP"])
        try:
            ARCHIVE["archive"](*params, reserve_bytes=2**62)
        except ValueError as exc:
            check("free space" in str(exc) and not db.exists(), "Low-space protection failed")
        else:
            raise ValueError("Ignored disk reserve")
        events = []
        partial = ARCHIVE["archive"](*params, limit=40, progress=events.append)
        check(partial["height"] == 39 and len(events) == 1 and events[0]["height"] == 39,
              "wrong archive checkpoint")
        usage = ARCHIVE["shutil"].disk_usage(root)
        # Fail partway through the next batch, after one INSERT. The next
        # invocation must still add 63 blocks starting at height 40.
        with patch.object(ARCHIVE["shutil"], "disk_usage",
                          side_effect=[usage, usage, usage._replace(free=0)]):
            try:
                ARCHIVE["archive"](*params, reserve_bytes=1, progress=events.append)
            except ValueError as exc:
                check("free space" in str(exc) and len(events) == 1, "Uncommitted progress")
            else:
                raise ValueError("Low disk mid-batch was not detected")
        print("PASS disk reserve before import and mid-batch rollback at 40 committed blocks")
        command = [sys.executable, "-IB", HERE / "archive.py", "--local-http", "--datadir", data,
                   "--chain", "regtest", "--rpcport", str(port), "--height", str(BTC["HEIGHT"]),
                   "--anchor", BTC["TIP"], "--db", db, "--progress"]
        result = subprocess.run(command, check=True, capture_output=True, timeout=90)
        final = json.loads(result.stdout)
        check(final["complete"] and final["added"] == 63 and final["tip"] == BTC["TIP"]
              and json.loads(result.stderr)["height"] == 102, "restart mismatch")
        print("PASS restarted importer reached H102 with identical Bitcoin tip")

    # Exercise the actual main chain configuration without any remote peers.
    main = root / "offline-main"
    SETUP["stage"](tarball, main, "main", port)
    main_cmd = [main / "bin/bitcoind", f"-datadir={main / 'data'}", "-nosettings",
                "-printtoconsole=0", "-dnsseed=0", "-fixedseeds=0", "-connect=0"]
    with daemon(main_cmd, main / "data", "main", port, lambda state: state["blocks"] == 0) as rpc:
        check_offline(main, port)
        state = rpc("getblockchaininfo")
        check(not state["pruned"] and state["initialblockdownload"], "Unexpected main chain state")
        try:
            ARCHIVE["check_target"](rpc, "main", 0, state["bestblockhash"])
        except ValueError as exc:
            check("synced archival node" in str(exc), "Wrong incomplete node rejection")
        else:
            raise ValueError("Incomplete node accepted")
        print("PASS offline main configuration, genesis only, incomplete import refused")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tarball", required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="eq21-stage-") as root:
        exercise(Path(root), args.tarball)


if __name__ == "__main__":
    main()
