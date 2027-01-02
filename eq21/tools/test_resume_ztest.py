"""Offline checks for resuming the IOPS-limited host's snapshot."""
import io
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest

tool = runpy.run_path(str(Path(__file__).with_name("resume_ztest.py")))


class Resume(unittest.TestCase):
    def test_range_checks_before_writing(self):
        for status, byte_range, n, encoding in [
                (200, "bytes 3-5/6", 3, "identity"),
                (206, "bytes 2-4/6", 3, "identity"),
                (206, "bytes 3-5/7", 3, "identity"),
                (206, "bytes 3-5/6", 4, "identity"),
                (206, "bytes 3-5/6", 3, "gzip")]:
            headers = {"Content-Range": byte_range, "Content-Length": str(n),
                       "Content-Encoding": encoding}
            response = SimpleNamespace(status=status, headers=headers)
            with tempfile.TemporaryFile() as out:
                out.write(b"abc")
                out.flush()
                with self.assertRaises(ValueError):
                    tool["transfer"](out, response, 3, 6)
                out.seek(0)
                self.assertEqual(out.read(), b"abc")

    def test_retry_only_missing_offset(self):
        n = tool["CHUNK"]
        with tempfile.TemporaryFile() as out:
            out.write(b"abc")
            out.flush()
            response = io.BytesIO(b"z" * n + b"d")
            response.status = 206
            response.headers = {"Content-Range": f"bytes 3-{5+n}/{6+n}", "Content-Length": str(n+3)}
            with self.assertRaises(EOFError):
                tool["transfer"](out, response, 3, n+6)
            self.assertEqual(out.tell(), n+3)
            response = io.BytesIO(b"def")
            response.status = 206
            response.headers = {"Content-Range": f"bytes {n+3}-{5+n}/{6+n}", "Content-Length": "3"}
            tool["transfer"](out, response, n+3, n+6)
            out.seek(0)
            self.assertEqual(out.read(), b"abc" + b"z" * n + b"def")


if __name__ == "__main__":
    unittest.main()
