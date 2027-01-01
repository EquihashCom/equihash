#!/usr/bin/env python3
"""Exercise host checks without starting daemons or inspecting real datadirs."""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("preflight", Path(__file__).with_name("preflight.py"))
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


class Preflight(unittest.TestCase):
    def invoke(self, *extra, separate=False):
        def disk(path, minimum):
            return dict(device=2 if separate and path == Path("/index") else 1,
                        free_bytes=10 * preflight.GIB, minimum_bytes=minimum * preflight.GIB)

        with patch.object(preflight.platform, "system", return_value="Linux"), \
             patch.object(preflight, "tools", return_value={"rustc": None}), \
             patch.object(preflight, "volume", side_effect=disk), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = preflight.main(["--core-dir", "/btc", "--archive-dir", "/index", *extra])
        return code, json.loads(output.getvalue())

    def test_informational(self):
        code, report = self.invoke()
        self.assertEqual(code, 0)
        self.assertEqual(report["os"], "Linux")
        self.assertTrue(report["shared_filesystem"])
        self.assertIsNone(report["versions"]["rustc"])

    def test_space(self):
        thresholds = ("--min-core-gib", "6", "--min-archive-gib", "5")
        self.assertEqual(self.invoke(*thresholds)[0], 1)
        self.assertEqual(self.invoke(*thresholds, separate=True)[0], 0)
        self.assertEqual(self.invoke("--min-core-gib", "11", separate=True)[0], 1)
        self.assertEqual(self.invoke("--min-archive-gib", "11", separate=True)[0], 1)
        self.assertEqual(self.invoke("--min-archive-gib", "10")[0], 0)

    def test_version_isolated_from_user_data(self):
        with patch.object(preflight.subprocess, "run") as run:
            run.return_value.stdout = b"Bitcoin Core daemon version v32.1.0 bitcoind\n"
            preflight.version("/trusted/bitcoind")
            self.assertEqual(run.call_args.args[0], [
                "/trusted/bitcoind", "-datadir=/", "-conf=/dev/null", "-nosettings", "--version"])
            self.assertEqual(run.call_args.kwargs["env"]["HOME"], "/")
            self.assertEqual(run.call_args.kwargs["cwd"], "/")

    def test_core(self):
        for version, code in [("32.1.0", 0), ("32.10.0", 1), ("32.1.1", 1), ("32.1.0rc1", 1)]:
            lines = ["Bitcoin Core daemon version v32.1.0 bitcoind",
                     f"Bitcoin Core RPC client version v{version}"]
            with patch.object(preflight, "version", side_effect=lines):
                self.assertEqual(self.invoke("--bin-dir", "/bin")[0], code)
        with patch.object(preflight, "version", return_value=None):
            self.assertEqual(self.invoke("--bin-dir", "/bin")[0], 1)


if __name__ == "__main__":
    unittest.main()
