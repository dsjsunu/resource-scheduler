"""Unit tests for the parts that decide behaviour, not for the OS sampling."""
import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import scheduler  # noqa: E402


class ExpandTests(unittest.TestCase):
    def test_substitutes_known_placeholders(self):
        self.assertEqual(scheduler.expand("{out}/a.txt", {"out": "x"}), "x/a.txt")

    def test_unknown_placeholder_is_an_error(self):
        # 空的替换比报错更危险：命令会指向错误路径却看起来正常
        with self.assertRaises(SystemExit):
            scheduler.expand("{missing}", {"out": "x"})

    def test_expands_lists(self):
        self.assertEqual(scheduler.expand(["a", "{b}"], {"b": "c"}), ["a", "c"])


class VerifyTests(unittest.TestCase):
    def test_missing_output_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, detail = scheduler.verify_output({"output": pathlib.Path(tmp) / "nope", "verify": "exists"})
            self.assertFalse(ok)
            self.assertIn("missing", detail)

    def test_truncated_pdf_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "x.pdf"
            path.write_bytes(b"%PDF-1.4\nno trailer")
            ok, _ = scheduler.verify_output({"output": path, "verify": "pdf"})
            self.assertFalse(ok)

    def test_complete_pdf_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "x.pdf"
            path.write_bytes(b"%PDF-1.4\nbody\n%%EOF\n")
            ok, _ = scheduler.verify_output({"output": path, "verify": "pdf"})
            self.assertTrue(ok)


class EstimateTests(unittest.TestCase):
    def test_default_estimate_without_history(self):
        spec = {"mem_mb": 1500, "duration_s": 90, "shape": "s"}
        estimate = scheduler.estimate_for("t", spec, {"out": "."})
        self.assertEqual(estimate["source"], "default")
        self.assertEqual(estimate["peak_mem_mb"], 1500)

    def test_profile_estimate_wins_after_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = scheduler.PROFILE_PATH
            scheduler.PROFILE_PATH = pathlib.Path(tmp) / "profiles.json"
            try:
                spec = {"mem_mb": 1500, "shape": "s"}
                job = {"id": "j1", "type": "t", "shape": "s"}
                scheduler.record_profile(job, {"peak_mem_mb": 800, "duration_s": 40, "pages": 10})
                estimate = scheduler.estimate_for("t", spec, {"out": "."})
                self.assertEqual(estimate["source"], "profile")
                # 记忆值加 15% 余量，且明显低于默认的 1500
                self.assertEqual(estimate["peak_mem_mb"], int(800 * 1.15))
            finally:
                scheduler.PROFILE_PATH = original


class AdmissionMathTests(unittest.TestCase):
    def test_need_includes_floor_and_margin(self):
        stage = {"mem_mb": 1000}
        job = {"expect": {"peak_mem_mb": 1000}}
        self.assertEqual(scheduler.need_mb(job, stage), int(1000 * 1.15) + scheduler.MEM_FLOOR_MB)

    def test_stage_without_expect_uses_stage_memory(self):
        job = {"expect": {}}
        stage = {"mem_mb": 700}
        self.assertEqual(scheduler.need_mb(job, stage), int(700 * 1.15) + scheduler.MEM_FLOOR_MB)


class LockingTests(unittest.TestCase):
    def test_state_save_keeps_concurrently_added_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = scheduler.STATE_PATH
            scheduler.STATE_PATH = pathlib.Path(tmp) / "state.json"
            try:
                scheduler.write_json(scheduler.STATE_PATH, {"jobs": [{"id": "a"}], "worker_pid": 0})
                state = {"jobs": [{"id": "a"}], "worker_pid": 0}
                scheduler.write_json(scheduler.STATE_PATH, {"jobs": [{"id": "a"}, {"id": "b"}]})
                scheduler.save_state(state)
                ids = [job["id"] for job in json.loads(scheduler.STATE_PATH.read_text())["jobs"]]
                self.assertEqual(ids, ["a", "b"])
            finally:
                scheduler.STATE_PATH = original


if __name__ == "__main__":
    unittest.main()
