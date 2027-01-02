#!/usr/bin/env python3
"""Private bridge tests. Only the optional local integration invokes a solver."""
import concurrent.futures
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import time
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("continuous", Path(__file__).with_name("continuous.py"))
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)
ASIC = bridge.ASIC
ZEC = bridge.ZEC
END = bridge.END


def submit_work(job, work, proof):
    prefix = proof[148:152]
    params = [ASIC["WORKER"], job, proof[140:144].hex(), proof[152:180].hex(), proof[180:END].hex()]
    return ASIC["submission"](params, job, work, prefix, ASIC["CHILD"])


class Bridge(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.args = SimpleNamespace(state=root, stop_height=105, actions=root / "actions")
        self.args.actions.mkdir()
        self.apis = (1, 2, 3)
        self.block = ASIC["fixture"](103)
        raw = bridge.raw_parent(self.block)
        self.start = dict(height=102, tip=self.block["previous"], bitcoin_tip=self.block["previous"],
                          parent_tip=ZEC["GENESIS"])
        self.end = dict(height=103, tip=ASIC["fixture"](104)["previous"],
                        parent_tip=ZEC["block_hash"](raw), rewards=208353333, shielded=1999980000)

    def pool(self):
        with patch.object(bridge.Continuous, "run", return_value=self.start):
            pool = bridge.Continuous(self.args, self.apis)
        pool.proposal = dict(block=self.block, candidate=self.end["tip"])
        return pool

    def test_snapshot_is_never_opened(self):
        chain = self.args.state / "chain"
        chain.mkdir()
        (chain / "snapshot.dat").touch()
        with patch.object(bridge.Continuous, "run") as run:
            with self.assertRaisesRegex(ValueError, "regtest"):
                bridge.Continuous(self.args, self.apis)
            run.assert_not_called()

    def test_session_dispatch_beyond_pair(self):
        # No solving here. A mock child validator checks dispatch of an
        # unpinned third job through the actual ZIP-301 session.
        pool = self.pool()
        pool.state = {"height": 104}
        work = bytes.fromhex(self.block["work"])
        blank = work[:148] + bytes(END - 148) + work[END:]
        pool.proposal["block"] = dict(self.block, height=105, work=blank.hex())

        def accept(block):
            self.assertEqual(block, dict(self.block, height=105))
            pool.state = {"height": 105}
            return True

        client, server = socket.socketpair()
        with client, server, concurrent.futures.ThreadPoolExecutor(1) as executor, \
             patch.object(pool, "prepare", return_value=blank), \
             patch.object(pool, "validate", side_effect=accept):
            client.settimeout(5)
            result = executor.submit(ASIC["session"], server, pool, prefix=work[148:152],
                                     target=ASIC["CHILD"])
            with client.makefile("rb") as stream:
                def receive():
                    return json.loads(stream.readline(ASIC["MAX_LINE"]))

                def call(method, params):
                    packet = dict(id=1, method="mining." + method, params=params)
                    client.sendall(json.dumps(packet).encode() + b"\n")
                    return receive()["result"]

                try:
                    self.assertEqual(call("subscribe", []), [None, work[148:152].hex()])
                    self.assertTrue(call("authorize", [ASIC["WORKER"], "x"]))
                    self.assertEqual(receive()["method"], "mining.set_target")
                    job = receive()["params"][0]
                    self.assertTrue(call("submit", [ASIC["WORKER"], job, work[140:144].hex(),
                                                    work[152:180].hex(), work[180:END].hex()]))
                finally:
                    client.shutdown(socket.SHUT_WR)
                    result.result(timeout=5)

    def test_variable_coinbase_tail(self):
        proof = bytes.fromhex(self.block["work"])
        for length in range(5):
            solved = proof + bytes(length)
            template = solved[:148] + bytes(END - 148) + solved[END:]
            self.assertEqual(submit_work("job", template, solved), (0, solved))
            self.assertEqual(bridge.raw_parent(dict(work=solved.hex())), solved[40:])

    def test_rejected_share_never_submitted(self):
        pool = self.pool()
        with patch.object(pool, "run", return_value=None), patch.object(bridge, "rpc") as rpc:
            self.assertFalse(pool.validate(self.block))
            rpc.assert_not_called()
        self.assertFalse(pool.pending.exists())
        self.assertEqual(pool.height, 103)

    def test_uncertain_parent_halts_reconnect_and_restart(self):
        pool = self.pool()
        calls = []

        def network(api, method, *params):
            if method == "getbestblockhash":
                return self.start["parent_tip"]
            self.assertEqual(method, "submitblock")
            self.assertEqual(json.loads(pool.pending.read_bytes()), self.block)
            calls.append(api)
            if len(calls) == 2:
                raise TimeoutError

        with patch.object(pool, "run", side_effect=[self.end, self.start]) as run, \
             patch.object(bridge, "rpc", side_effect=network):
            with self.assertRaises(TimeoutError):
                pool.validate(self.block)
            self.assertEqual([call.args[0] for call in run.call_args_list], ["check", "status"])
        self.assertEqual(calls, [1, 2])
        with self.assertRaisesRegex(ValueError, "pending"):
            pool.prepare(0)
        with self.assertRaisesRegex(ValueError, "pending"):
            bridge.Continuous(self.args, self.apis)
        self.assertTrue(pool.pending.exists())

    def test_uncertain_child_halts_restart(self):
        pool = self.pool()
        with patch.object(pool, "run", side_effect=[self.end, self.start, TimeoutError]), \
             patch.object(bridge, "submit"):
            with self.assertRaises(TimeoutError):
                pool.validate(self.block)
        with self.assertRaisesRegex(ValueError, "pending"):
            bridge.Continuous(self.args, self.apis)

    def test_stale_parent_or_missing_readback(self):
        raw = bridge.raw_parent(self.block)
        with patch.object(bridge, "rpc", return_value="other") as rpc:
            with self.assertRaisesRegex(ValueError, "tip changed"):
                bridge.submit(self.apis, raw)
            self.assertEqual(rpc.call_count, 1)
        with patch.object(bridge, "rpc", side_effect=[ZEC["GENESIS"]] * 3 + [None, None, "bad"]), \
             patch.dict(ZEC, {"until": lambda *_: None}):
            with self.assertRaisesRegex(ValueError, "readback differs"):
                bridge.submit(self.apis, raw)

    @unittest.skipUnless(os.getenv("EQ21D"), "requires EQ21D")
    def test_session_check_append_and_restart(self):
        binary = Path(os.environ["EQ21D"]).resolve()
        chain = self.args.state / "chain"
        subprocess.run([binary, "fork-init", chain, bridge.HISTORY], check=True,
                       capture_output=True, timeout=30)
        with bridge.child_session(binary, chain) as call:
            initial = call("status")
            self.assertEqual(initial["height"], 102)
            first = ASIC["VECTORS"] / "fork/103.json"
            second = ASIC["VECTORS"] / "fork/104.json"
            self.assertIsNone(call("check", second))
            expected = call("check", first)
            self.assertEqual(call("status"), initial)
            self.assertEqual(call("append", first), expected)
            self.assertEqual(expected["shielded"], 1_999_980_000)
            self.assertIsNone(call("check", first))
            final = call("append", second)
            self.assertEqual(final["shielded"], 0)
        with bridge.child_session(binary, chain) as call:
            self.assertEqual(call("status"), final)

    @unittest.skipUnless(os.getenv("EQ21D"), "requires EQ21D")
    def test_truncated_snapshot_cannot_start(self):
        chain = self.args.state / "chain"
        chain.mkdir()
        (chain / "inputs.txt").write_text("")
        (chain / "snapshot.dat").write_bytes(b"utxo")
        with self.assertRaisesRegex(ValueError, "incomplete child response"):
            with bridge.child_session(os.environ["EQ21D"], chain):
                self.fail("accepted truncated snapshot")

    @unittest.skipUnless(all(os.getenv(k) for k in ("EQ21D", "ZEBRAD", "WOLF_TEMPLATE")),
                         "requires EQ21D, ZEBRAD and WOLF_TEMPLATE")
    def test_fresh_template_solutions_and_replay(self):
        self.args.bin = Path(os.environ["EQ21D"]).resolve()
        stock = Path(os.environ["ZEBRAD"]).resolve()
        wolf = Path(os.environ["WOLF_TEMPLATE"]).resolve()
        for height in (103, 104):
            action = ASIC["fixture"](height)["action"]
            (self.args.actions / f"{height}.json").write_text(json.dumps(action))
        with bridge.parents(stock, wolf) as apis:
            pool = bridge.Continuous(self.args, apis)
            run = pool.run
            # Feed the same real Wolf template to the persistent validator.
            session = self.enterContext(bridge.child_session(self.args.bin, pool.chain))
            pool = bridge.Continuous(self.args, apis, session)

            def local_worker(command, *paths):
                proposal = session(command, *paths)
                if command == "work":
                    # Solve the same fresh job in an isolated test only.
                    solved = run("solve", *paths)
                    self.assertEqual(solved["candidate"], proposal["candidate"])
                    self.proof = bytes.fromhex(solved["block"]["work"])
                return proposal

            with patch.object(pool, "run", side_effect=local_worker):
                for height in (103, 104, 105):
                    self.assertFalse(pool.done)
                    work = pool.prepare(0)
                    code, solved = submit_work(str(height), work, self.proof)
                    self.assertEqual((code, solved), (0, self.proof))
                    self.assertTrue(pool.validate(pool.solved(solved)))
                    self.assertEqual(pool.state["height"], height)
                    self.assertFalse(pool.pending.exists())
            self.assertTrue(pool.done)
            pool.state = run("status")
            self.assertEqual(pool.state["issued"], 625000000)
            self.assertEqual(pool.state["shielded"], 0)
        live = ZEC["LIVE"]
        with live["child"](self.args.bin, "fork-serve", pool.chain) as source:
            deadline = time.monotonic() + 90
            endpoint = live["endpoint"](source, deadline)
            result = subprocess.run([self.args.bin, "fork-sync", self.args.state / "late", endpoint],
                                    capture_output=True, check=True, timeout=70)
            self.assertEqual(json.loads(result.stdout), pool.state)
            self.assertEqual(live["finish"](source, "archive", deadline)[0], pool.state)
        with bridge.parents(stock, wolf) as apis:
            self.assertEqual(bridge.Continuous(self.args, apis).state, pool.state)


if __name__ == "__main__":
    unittest.main(verbosity=2)
