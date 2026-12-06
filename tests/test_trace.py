"""Unit tests for `dyndrv trace` and `dyndrv diff`."""

import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dyndrv  # noqa: E402


class FakeLogNix:
    def __init__(self, logs=None):
        self.logs = set(logs or ())

    def build_log(self, drv):
        return drv in self.logs


class TraceTests(unittest.TestCase):
    def test_trace_receipt_counts(self):
        entries = [
            {"drv": "/nix/store/a-foo.drv", "out": "/nix/store/1-foo"},
            {"drv": "/nix/store/a-foo.drv", "out": "/nix/store/2-foo-dev"},
            {"drv": "/nix/store/b-bar.drv", "out": "/nix/store/3-bar"},
        ]
        r = dyndrv.trace_receipt(FakeLogNix({"/nix/store/a-foo.drv"}), entries)
        self.assertEqual((r.drvs, r.outputs, r.built, r.substituted), (2, 3, 1, 1))

    def test_trace_to_json_with_and_without_result(self):
        entries = [{"drv": "/nix/store/a-foo.drv", "out": "/nix/store/1-foo"}]
        r = dyndrv.TraceReceipt(drvs=1, outputs=1, built=1, substituted=0)

        with_res = dyndrv.trace_to_json(".#foo", "/nix/store/1-foo", entries, r)
        self.assertEqual(with_res["result"], "/nix/store/1-foo")

        without_res = dyndrv.trace_to_json(".#foo", None, entries, r)
        self.assertNotIn("result", without_res)
        self.assertEqual(without_res["installable"], ".#foo")
        self.assertNotIn("warning", without_res)

        with_warn = dyndrv.trace_to_json(".#foo", None, [], r, "empty")
        self.assertEqual(with_warn["warning"], "empty")

    def test_trace_empty_warning_distinguishes_store_path_and_static_installable(self):
        self.assertIsNone(
            dyndrv.trace_empty_warning(
                ".#foo", [{"drv": "/nix/store/a.drv", "out": "/nix/store/a"}]
            )
        )
        store_warn = dyndrv.trace_empty_warning(
            "/nix/store/an1nc69z933fp9x0160y3mkklvjvfq07-tree-2.3.2", []
        )
        self.assertIsNotNone(store_warn)
        assert store_warn is not None
        self.assertIn("opaquePath", store_warn)

        static_warn = dyndrv.trace_empty_warning(".#dyndrv", [])
        self.assertIsNotNone(static_warn)
        assert static_warn is not None
        self.assertIn("input-addressed", static_warn)

    def test_build_installable_streams_stderr(self):
        fake = subprocess.CompletedProcess(
            args=["nix", "build"],
            returncode=0,
            stdout="/nix/store/1-foo\n",
            stderr=None,
        )
        with patch("subprocess.run", return_value=fake) as mock_run:
            out = dyndrv.NixStore().build_installable(".#foo")
        self.assertEqual(out, "/nix/store/1-foo")
        kwargs = mock_run.call_args.kwargs
        self.assertEqual(kwargs.get("stdout"), subprocess.PIPE)
        self.assertNotIn("capture_output", kwargs)
        self.assertIsNone(kwargs.get("stderr"))

    def test_build_installable_raises_on_failure(self):
        fake = subprocess.CompletedProcess(
            args=["nix", "build"], returncode=1, stdout="", stderr=None
        )
        with patch("subprocess.run", return_value=fake):
            with self.assertRaises(dyndrv.DyndrvError):
                dyndrv.NixStore().build_installable(".#broken")

    def test_build_log_honors_nix_remote_with_extra_query_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = os.path.join(tmp, "nix", "var", "log", "nix", "drvs", "ab")
            os.makedirs(log_dir)
            open(os.path.join(log_dir, "cdef-foo.drv.bz2"), "w").close()
            with patch.dict(
                os.environ, {"NIX_REMOTE": f"local?root={tmp}&read-only=1"}
            ):
                self.assertTrue(
                    dyndrv.NixStore().build_log("/nix/store/abcdef-foo.drv")
                )
                self.assertFalse(
                    dyndrv.NixStore().build_log("/nix/store/zzzzzz-bar.drv")
                )


class TraceDiffTests(unittest.TestCase):
    def _sample(self, n=25):
        ra = dyndrv.TraceReceipt(drvs=1, outputs=1, built=1, substituted=0)
        rb = dyndrv.TraceReceipt(drvs=n, outputs=n, built=n, substituted=0)
        d = dyndrv.TraceDiff(
            carried=1,
            added={
                f"/nix/store/{i:032d}-out{i}": f"/nix/store/{i:032d}-out{i}.drv"
                for i in range(n)
            },
            removed={},
        )
        return ra, rb, d

    def test_diff_traces_classifies_carried_added_removed(self):
        a = [
            {"drv": "/nix/store/a-same.drv", "out": "/nix/store/1-same"},
            {"drv": "/nix/store/a-old.drv", "out": "/nix/store/2-old"},
        ]
        b = [
            {"drv": "/nix/store/a-same.drv", "out": "/nix/store/1-same"},
            {"drv": "/nix/store/b-new.drv", "out": "/nix/store/3-new"},
        ]
        d = dyndrv.diff_traces(a, b)
        self.assertEqual(d.carried, 1)
        self.assertEqual(d.added, {"/nix/store/3-new": "/nix/store/b-new.drv"})
        self.assertEqual(d.removed, {"/nix/store/2-old": "/nix/store/a-old.drv"})

    def test_render_trace_diff_respects_limit_and_all(self):
        ra, rb, d = self._sample(25)
        capped = dyndrv.render_trace_diff(ra, rb, d)
        self.assertIn("… and 5 more", capped)
        self.assertNotIn("mores", capped)

        custom = dyndrv.render_trace_diff(ra, rb, d, limit=3)
        self.assertIn("… and 22 more", custom)

        uncapped = dyndrv.render_trace_diff(ra, rb, d, limit=None)
        self.assertNotIn("… and", uncapped)
        self.assertIn("out24", uncapped)

    def test_trace_diff_to_json_shape(self):
        ra, rb, d = self._sample(2)
        j = dyndrv.trace_diff_to_json(ra, rb, d)
        self.assertEqual(j["carried"], 1)
        self.assertEqual(len(j["added"]), 2)
        self.assertEqual(j["removed"], [])
        self.assertIn("out", j["added"][0])
        self.assertIn("drv", j["added"][0])

    def test_short_strips_trailing_slash(self):
        self.assertEqual(dyndrv.short("/nix/store/abc-foo/"), "abc-foo")


if __name__ == "__main__":
    unittest.main()
