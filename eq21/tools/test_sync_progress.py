"""Local unit tests for the read-only sync monitor and ETA handling."""
from pathlib import Path
import runpy
import tempfile
import unittest

module = runpy.run_path(str(Path(__file__).with_name("sync_progress.py")))
estimate = module["estimate"]
summarize = module["summarize"]
record = module["record"]


class Progress(unittest.TestCase):
    def setUp(self):
        self.status = dict(at=1000, coins=1_000_000, archive=50_000_000, available_mib=500,
                           checksum_ok=False, extracted=False, checkpoint_ok=False,
                           core_accepted=False, job_marker=False, checking_digest=False,
                           services={"eq21-ztest": ["failed", "failed", 75],
                                     "eq21-ztest-recover": ["active", "running", 0],
                                     "eq21-fetch-ztest": ["active", "running", 0],
                                     "eq21-activate-btc": ["active", "running", 0],
                                     "bitcoind": ["active", "running", 0],
                                     "eq21-hardware": ["activating", "start-pre", 0]})

    def test_estimates_only_forward_progress(self):
        for values in [[1], [1, 1], [2, 1], [1, None], [None, 1], [1, 10]]:
            samples = [dict(at=i*150, coins=v) for i, v in enumerate(values)]
            self.assertIsNone(estimate(samples, "coins", 10))
        values = [dict(at=0, coins=1), dict(at=150, coins=4)]
        self.assertEqual(estimate(values, "coins", 10)["units_per_second"], 0.02)
        for age in (30, 7200):
            values[-1]["at"] = age
            self.assertIsNone(estimate(values, "coins", 10))

    def test_stopped_progress_suppresses_eta(self):
        self.status.update(at=3600)
        samples = [dict(at=0, coins=0, archive=0)] + [
            dict(self.status, at=t) for t in (900, 1800, 2700)]
        result = summarize(self.status, samples)
        self.assertEqual(result["bitcoin"]["unchanged_seconds"], 2700)
        self.assertNotIn("load_estimate", result["bitcoin"])
        self.assertNotIn("download_estimate", result["testnet_archive"])
        # A sleeping Mac leaves a gap, which alone cannot prove a stall.
        self.assertEqual(summarize(self.status, samples[:2])["bitcoin"]["unchanged_seconds"], 0)

    def test_guard_is_conditional(self):
        self.assertTrue(summarize(self.status, [])["fallback_memory_guard"])
        self.status["services"]["eq21-ztest-recover"][0] = "failed"
        self.assertIn("eq21-ztest", summarize(self.status, [])["failed"])

    def test_stages_never_mark_the_pool_ready(self):
        self.status["archive"] = module["ARCHIVE"]
        for key, phase in [(None, "checking archive digest"), ("checksum_ok", "extracting"),
                           ("extracted", "checking checkpoint"), ("checkpoint_ok", "checkpoint verified")]:
            if key:
                self.status[key] = True
            summary = summarize(self.status, [])
            self.assertEqual(summary["testnet_archive"]["phase"], phase)
            self.assertFalse(summary["job_marker"])
            self.assertNotIn("download_estimate", summary["testnet_archive"])

    def test_digest_and_extraction_are_separate(self):
        self.status.update(archive=module["ARCHIVE"], sha_read=3000)
        report = summarize(self.status, [dict(at=600, sha_read=1000, coins=500)])
        self.assertEqual(report["testnet_archive"]["checksum_read_estimate"]["units_per_second"], 5)
        self.status.update(checksum_ok=True, sha_read=None, zstd_read=15)
        report = summarize(self.status, [dict(at=600, sha_read=1000, coins=500)])
        self.assertIsNone(report["testnet_archive"]["extraction_read_estimate"])
        self.assertNotIn("checksum_read_estimate", report["testnet_archive"])

    def test_history_is_local_and_host_specific(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "samples"
            record(path, self.status, "host")
            self.status.update(at=1600, coins=2_000_000, archive=150_000_000)
            result = record(path, self.status, "host")
            self.assertEqual(result["bitcoin"]["load_estimate"]["sample_seconds"], 600)
            self.assertNotIn("services", path.read_text())
            with self.assertRaises(ValueError):
                record(path, self.status, "other")


if __name__ == "__main__":
    unittest.main()
