"""Offline tests. Use saved header bytes and simulated RPC, never contact a network."""
import concurrent.futures
import contextlib
import io
import importlib.util
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("probe", Path(__file__).with_name("testnet_probe.py"))
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
spec = importlib.util.spec_from_file_location("client", Path(__file__).with_name("check_testnet_probe.py"))
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)


class Probe(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        vector = Path(__file__).resolve().parents[1] / "lab/fixtures/fork/103.json"
        self.raw = bytes.fromhex(json.loads(vector.read_bytes())["work"])[40:]
        self.now = int.from_bytes(self.raw[100:104], "little")
        self.tip = self.raw[4:36][::-1].hex()
        self.coin = self.raw[1488:]
        self.calls = []
        self.case = "ok"

    def rpc(self, method, *args):
        self.calls.append(method)
        if method == "getinfo":
            return {"testnet": self.case != "main"}
        if method == "getblockhash":
            return {0: probe.GENESIS, 4803004: probe.CHECKPOINT,
                    4803005: probe.digest(self.raw[:1487]).hex()}[args[0]]
        if method == "getblockchaininfo":
            return dict(chain="test", blocks=4803004, bestblockhash=self.tip)
        if method == "getpeerinfo":
            return [] if self.case == "offline" else [{}]
        if method == "getblockheader":
            return dict(time=self.now)
        if method == "getbestblockhash":
            return self.tip if self.case != "stale" else "ff" * 32
        if method == "getblocktemplate":
            if args[0]["mode"] == "proposal":
                block = bytes.fromhex(args[0]["data"])
                self.assertEqual(block[:108], self.raw[:108])
                self.assertEqual(block[108:1487], bytes(32) + bytes.fromhex("fd4005") + bytes(1344))
                self.assertEqual(block[1487:], self.raw[1487:] + probe.TAG)
                return "rejected" if self.case == "reject" else None
            tag = b"" if self.case == "untagged" else probe.TAG
            commit = self.raw[68:100][::-1].hex()
            return dict(version=4, height=4803005, previousblockhash=self.tip, mintime=self.now,
                        curtime=self.now, maxtime=self.now + 30, bits=self.raw[104:108][::-1].hex(),
                        target=hex(1 if self.case == "target" else 0x6b851d << 232),
                        defaultroots=dict(merkleroot=self.raw[36:68][::-1].hex(), blockcommitmentshash=commit),
                        blockcommitmentshash=commit, coinbasetxn=dict(data=(self.coin + tag).hex()),
                        transactions=[])
        if method == "submitblock":
            self.assertEqual(args[0], self.raw.hex())
            if self.case == "timeout":
                raise TimeoutError
            return "rejected" if self.case == "bad" else None
        if method == "getblock":
            return self.raw.hex() if args[1] == 0 else {"height": 4803005}
        self.fail(method)

    def test_reject_bad_jobs(self):
        for case in ("main", "offline", "untagged", "target", "stale", "reject"):
            self.case = case
            with self.assertRaises(ValueError, msg=case):
                probe.make_job(self.rpc, self.now)
        self.assertNotIn("submitblock", self.calls)

    def test_submit_and_reconcile(self):
        job, _ = probe.make_job(self.rpc, self.now)
        work = job[:8] + self.raw[108:1487]
        for case, result in [("stale", b"stale"), ("bad", b"invalid"), ("ok", b"accepted")]:
            self.case = case
            folder = self.root / case
            folder.mkdir()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(probe.submit(self.rpc, folder, job, self.raw[1487:], work), result)
            if case == "ok":
                self.assertTrue((folder / "accepted").exists())
                self.assertEqual(probe.submit(self.rpc, folder, job, self.raw[1487:], work), b"duplicate")
        self.case = "timeout"
        with self.assertRaises(TimeoutError):
            probe.submit(self.rpc, self.root, job, self.raw[1487:], work)
        self.assertTrue((self.root / "pending").exists())
        self.assertFalse((self.root / "accepted").exists())

    def test_worker(self):
        job, _ = probe.make_job(self.rpc, self.now)
        received = []

        def ask(data):
            if data == b"get":
                return job
            received.append(data)
            return b"low"

        a, b = socket.socketpair()
        a.settimeout(5)
        with concurrent.futures.ThreadPoolExecutor(1) as pool, a, b, a.makefile("rb") as f:
            task = pool.submit(probe.worker, b, ask)

            def send(method, args):
                a.sendall(json.dumps(dict(id=1, method="mining." + method, params=args)).encode() + b"\n")
                return json.loads(f.readline(4096))

            prefix = bytes.fromhex(send("subscribe", [])["result"][1])
            self.assertTrue(send("authorize", [probe.WORKER, "x"])["result"])
            self.assertEqual(json.loads(f.readline())["params"], [job[8:40].hex()])
            packet = json.loads(f.readline())["params"]
            self.assertEqual(bytes.fromhex("".join(packet[1:7])), self.raw[:108])
            good = [probe.WORKER, packet[0], packet[5], "00" * 28, "fd4005" + "00" * 1344]
            for index, value, code in [(0, "other", 24), (1, "old", 21), (3, "", 20), (4, "", 20)]:
                p = good.copy()
                p[index] = value
                self.assertEqual(send("submit", p)["error"][0], code)
            self.assertEqual(send("submit", good)["error"][0], 23)
            self.assertEqual(received, [job[:8] + prefix + bytes.fromhex("".join(good[3:]))])
            a.shutdown(socket.SHUT_WR)
            task.result(timeout=5)

    def test_external_checker_against_worker(self):
        job, _ = probe.make_job(self.rpc, self.now)
        for tip in [self.tip, "ff" * 32]:
            a, b = socket.socketpair()
            with concurrent.futures.ThreadPoolExecutor(1) as pool, a, b:
                task = pool.submit(probe.worker, b, lambda _: job)
                with patch.object(client.socket, "create_connection", return_value=a), \
                        patch.object(client.time, "time", return_value=self.now):
                    if tip == self.tip:
                        self.assertEqual(client.handshake("offline", tip), job)
                    else:
                        with self.assertRaisesRegex(ValueError, "previous block"):
                            client.handshake("offline", tip)
                task.result(timeout=5)


    def test_exact_broker_job_required(self):
        job, _ = probe.make_job(self.rpc, self.now)
        state = dict(reference=probe.BTC, tip=self.tip, height=4_803_004)
        response = json.dumps(state) + "\n" + job.hex() + "\n"
        with patch.object(client, "handshake", return_value=job):
            self.assertEqual(client.confirm("offline", response), 4_803_005)
            with self.assertRaisesRegex(ValueError, "invalid broker response"):
                client.confirm("offline", response[:-4])
        for offset in [0, 8, 40, 44, 76, 108, 140, 144]:
            changed = bytearray(job)
            changed[offset] ^= 1
            with patch.object(client, "handshake", return_value=bytes(changed)):
                self.assertIsNone(client.confirm("offline", response))

    def test_incomplete_frames(self):
        for frame in [b'{}', b'[]\n', b' ' * 4094 + b'{}\n']:
            with self.assertRaises(ValueError):
                client.receive(io.BytesIO(frame))

    def test_rotating_jobs_retry_only_once(self):
        ok = client.subprocess.CompletedProcess([], 0, stdout="stub")
        with patch.object(client.subprocess, "run", return_value=ok) as status, \
                patch.object(client, "confirm", side_effect=[client.TipChanged(), None]), \
                patch("sys.argv", ["check", "--ssh-host", "unused", "--ip", "unused"]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(client.main(), 2)
            self.assertEqual(status.call_count, 2)
            self.assertNotIn("PASS", output.getvalue())

    def test_pending_never_probes_public_port(self):
        pending = client.subprocess.CompletedProcess([], 2, stdout="Waiting for qualified Testnet job")
        with patch.object(client.subprocess, "run", return_value=pending), \
                patch.object(client, "handshake") as request, \
                patch("sys.argv", ["check", "--ssh-host", "unused", "--ip", "unused"]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(client.main(), 2)
            request.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
