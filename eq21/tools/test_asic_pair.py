#!/usr/bin/env python3
"""Socket tests and optional two-validator replay, with no CPU solver."""
import concurrent.futures
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("asic_pair", Path(__file__).with_name("asic_pair.py"))
pool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pool)


def proof(height):
    return bytes.fromhex(pool.fixture(height)["work"])


def params(height, job="abcd"):
    work = proof(height)
    return [pool.WORKER, job, work[140:144].hex(), work[152:180].hex(), work[180:1527].hex()]


def saved_time(height):
    return int.from_bytes(proof(height)[140:144], "little")


@contextlib.contextmanager
def wire(pair, target=pool.CHILD):
    # Only this private, in-memory test harness can request known nonce/time/target.
    client, server = socket.socketpair()
    client.settimeout(120)
    with concurrent.futures.ThreadPoolExecutor(1) as t, server, client:
        result = t.submit(pool.session, server, pair, prefix=bytes(4), target=target,
                          clock=lambda: saved_time(pair.height))
        with client.makefile("rb") as stream:
            def get():
                return json.loads(stream.readline(pool.MAX_LINE))

            def call(method, args):
                client.sendall(json.dumps(dict(id=1, method="mining." + method,
                                               params=args)).encode() + b"\n")
                return get()
            try:
                yield call, get
            finally:
                client.shutdown(socket.SHUT_WR)
                result.result(timeout=120)


class Stratum(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.pair = pool.Pair(self.path, None, None)

    def test_template_and_exact_wire(self):
        first = None
        for height in [103, 104]:
            work = pool.template(first, saved_time(height))
            msg = pool.notify("abcd", work)
            self.assertEqual(bytes.fromhex("".join(msg[1:7])), proof(height)[40:148])
            self.assertEqual(work[148:1527], bytes(1379))
            self.assertIs(msg[-1], True)
            self.assertEqual(pool.submission(params(height), "abcd", work, bytes(4),
                                             pool.CHILD), (0, proof(height)))
            first = proof(height)[40:]
        fresh = bytearray(proof(103)[40:])
        fresh[108] ^= 1
        changed = pool.template(bytes(fresh), saved_time(104))
        self.assertNotEqual(changed[8:40], proof(104)[8:40])
        self.assertNotEqual(changed[44:76], proof(104)[44:76])
        self.assertNotEqual(changed[108:140], proof(104)[108:140])

    def test_wrong_worker_stale_time_and_malformed(self):
        w = self.pair.prepare(saved_time(103))
        for index, value, code in [(0, "other", 24), (1, "old", 21), (2, "abcd", 21),
                                   (3, "00" * 29, 20), (4, "00" * 1347, 20),
                                   (4, "fd4005" + "00" * 1343, 20), (3, None, 20)]:
            p = params(103)
            p[index] = value
            self.assertEqual(pool.submission(p, "abcd", w, bytes(4), pool.SHARE), (code, None))
        self.assertEqual(pool.submission(params(103), "abcd", w, bytes(4), pool.SHARE),
                         (23, None))

    def test_authorization_and_target(self):
        with wire(self.pair) as (call, _):
            self.assertEqual(call("authorize", [pool.WORKER, "x"])["error"][0], 25)
        with wire(self.pair) as (call, _):
            call("subscribe", [])
            self.assertEqual(call("authorize", ["other", "x"])["error"][0], 24)
        with wire(self.pair, pool.SHARE) as (call, get):
            self.assertEqual(call("subscribe", ["Z15"])["result"], [None, "00000000"])
            self.assertIs(call("authorize", [pool.WORKER, "x"])["result"], True)
            target = get()
            self.assertEqual(target["method"], "mining.set_target")
            self.assertEqual(target["params"], [f"{pool.SHARE:064x}"])
            job = get()["params"][0]
            self.assertTrue(call("suggest_target", ["ff" * 32])["result"])
            self.assertEqual(get(), target)
            self.assertEqual(call("submit", params(103, job))["error"][0], 23)
            self.assertEqual(self.pair.height, 103)

    def test_refuse_unknown_disk_state(self):
        (self.path / "104.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            pool.Pair(self.path, None, None)
        with self.assertRaisesRegex(ValueError, "unicast"):
            pool.serve(self.pair, "0.0.0.0", "127.0.0.1", 0)

    def test_invalid_frames_close_without_a_job(self):
        for data in [b"X" * pool.MAX_LINE, b"\xff\n", b"[]\n", b'{"params":null}\n',
                     b'{"id":[0]}\n', b"[" * 1200 + b"]" * 1200 + b"\n"]:
            client, server = socket.socketpair()
            with client, server:
                client.settimeout(2)
                client.sendall(data)
                client.shutdown(socket.SHUT_WR)
                pool.session(server, self.pair, prefix=bytes(4))
                server.shutdown(socket.SHUT_WR)
                self.assertEqual(client.recv(1), b"")
            self.assertEqual(self.pair.height, 103)

    @unittest.skipUnless(os.getenv("EQ21D") and os.getenv("ZEBRAD"), "requires both validators")
    def test_dual_replay_and_peer(self):
        binary = Path(os.environ["EQ21D"]).resolve()
        stock = Path(os.environ["ZEBRAD"]).resolve()
        pair = pool.Pair(self.path, binary, stock)
        with wire(pair) as (call, get):
            call("subscribe", ["test"])
            self.assertTrue(call("authorize", [pool.WORKER, "x"])["result"])
            get()
            job = get()["params"][0]
            good = params(103, job)
            # Exercise EQ21's real Equihash verifier on a bad proof below both targets.
            invalid = bytearray(proof(103))
            for i in range(183, 1527):
                invalid[i] ^= 1
                if int(pool.ZEC["block_hash"](invalid[40:]), 16) <= pool.CHILD:
                    break
                invalid[i] ^= 1
            else:
                self.fail("no negative control available")
            self.assertEqual(call("submit", good[:-1] + [invalid[180:1527].hex()])["error"][0], 20)
            self.assertFalse((self.path / "103.json").exists())
            self.assertTrue(call("submit", good)["result"])
            job2 = get()["params"][0]
            self.assertEqual(call("submit", good)["error"][0], 22)
            self.assertEqual(call("submit", params(104, job))["error"][0], 21)
            self.assertTrue(call("submit", params(104, job2))["result"])
        with pool.ZEC["zebra"](stock, self.path / "negative", pool.ZEC["port"]()) as api:
            pool.ZEC["initialize"](api)
            self.assertEqual(pool.rpc(api, "submitblock", invalid[40:].hex()), "rejected")
            self.assertTrue(pool.ZEC["at_tip"](api, pool.ZEC["GENESIS"]))
        self.assertEqual(pool.Pair(self.path, binary, stock).height, 105)
        state = pair.replicate()
        self.assertEqual(state["height"], 104)
        self.assertEqual(state["shielded"], 0)
        self.assertEqual(state["parent_tip"], pool.ZEC["block_hash"](proof(104)[40:]))
        self.assertEqual(next(o["value"] for o in state["utxos"]
                              if o.get("kind") == "withdrawal"), 1_999_970_000)
        for name in ["103.json", "104.json", "bitcoin-history.hex"]:
            self.assertEqual((self.path / "replica" / name).read_bytes(), (self.path / name).read_bytes())


if __name__ == "__main__":
    unittest.main(verbosity=2)
