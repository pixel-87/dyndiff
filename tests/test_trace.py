"""Unit tests for `dyndiff trace` and `dyndiff diff`."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from typer.testing import CliRunner

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dyndiff  # noqa: E402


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
        r = dyndiff.trace_receipt(FakeLogNix({"/nix/store/a-foo.drv"}), entries)
        self.assertEqual((r.drvs, r.outputs, r.built, r.substituted), (2, 3, 1, 1))

    def test_trace_to_json_with_and_without_result(self):
        entries = [{"drv": "/nix/store/a-foo.drv", "out": "/nix/store/1-foo"}]
        r = dyndiff.TraceReceipt(drvs=1, outputs=1, built=1, substituted=0)

        with_res = dyndiff.trace_to_json(".#foo", "/nix/store/1-foo", entries, r)
        self.assertEqual(with_res["schema_version"], dyndiff.SCHEMA_VERSION)
        self.assertEqual(with_res["result"], "/nix/store/1-foo")

        without_res = dyndiff.trace_to_json(".#foo", None, entries, r)
        self.assertEqual(without_res["schema_version"], dyndiff.SCHEMA_VERSION)
        self.assertNotIn("result", without_res)
        self.assertEqual(without_res["installable"], ".#foo")
        self.assertNotIn("warning", without_res)

        with_warn = dyndiff.trace_to_json(".#foo", None, [], r, "empty")
        self.assertEqual(with_warn["warning"], "empty")

    def test_trace_empty_warning_distinguishes_store_path_and_static_installable(self):
        self.assertIsNone(
            dyndiff.trace_empty_warning(
                ".#foo", [{"drv": "/nix/store/a.drv", "out": "/nix/store/a"}]
            )
        )
        store_warn = dyndiff.trace_empty_warning(
            "/nix/store/an1nc69z933fp9x0160y3mkklvjvfq07-tree-2.3.2", []
        )
        self.assertIsNotNone(store_warn)
        assert store_warn is not None
        self.assertIn("opaquePath", store_warn)

        static_warn = dyndiff.trace_empty_warning(".#dyndiff", [])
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
            out = dyndiff.NixStore().build_installable(".#foo")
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
            with self.assertRaises(dyndiff.DyndiffError):
                dyndiff.NixStore().build_installable(".#broken")

    def test_build_log_honors_nix_remote_with_extra_query_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = os.path.join(tmp, "nix", "var", "log", "nix", "drvs", "ab")
            os.makedirs(log_dir)
            open(os.path.join(log_dir, "cdef-foo.drv.bz2"), "w").close()
            with patch.dict(
                os.environ, {"NIX_REMOTE": f"local?root={tmp}&read-only=1"}
            ):
                self.assertTrue(
                    dyndiff.NixStore().build_log("/nix/store/abcdef-foo.drv")
                )
                self.assertFalse(
                    dyndiff.NixStore().build_log("/nix/store/zzzzzz-bar.drv")
                )


class TraceDiffTests(unittest.TestCase):
    def _sample(self, n=25):
        ca = dyndiff.TraceCounts(drvs=1, outputs=1)
        cb = dyndiff.TraceCounts(drvs=n, outputs=n)
        d = dyndiff.TraceDiff(
            carried=1,
            added=[
                dyndiff.OutputEntry(
                    f"/nix/store/{i:032d}-out{i}",
                    f"/nix/store/{i:032d}-out{i}.drv",
                )
                for i in range(n)
            ],
            removed=[],
        )
        return ca, cb, d

    def test_diff_traces_classifies_carried_added_removed(self):
        a = [
            {"drv": "/nix/store/a-same.drv", "out": "/nix/store/1-same"},
            {"drv": "/nix/store/a-old.drv", "out": "/nix/store/2-old"},
        ]
        b = [
            {"drv": "/nix/store/a-same.drv", "out": "/nix/store/1-same"},
            {"drv": "/nix/store/b-new.drv", "out": "/nix/store/3-new"},
        ]
        d = dyndiff.diff_traces(a, b)
        self.assertEqual(d.carried, 1)
        self.assertEqual(d.early_cutoff, [])
        self.assertEqual(
            d.added,
            [dyndiff.OutputEntry("/nix/store/3-new", "/nix/store/b-new.drv")],
        )
        self.assertEqual(
            d.removed,
            [dyndiff.OutputEntry("/nix/store/2-old", "/nix/store/a-old.drv")],
        )

    def test_diff_traces_separates_early_cutoff_and_keeps_same_output_drvs(self):
        out_o = "/nix/store/11111111111111111111111111111111-ftglyph.o"
        drv_a = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-ftglyph.o.drv"
        drv_b = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-ftglyph.o.drv"
        shared_out = "/nix/store/22222222222222222222222222222222-empty"
        d1 = "/nix/store/cccccccccccccccccccccccccccccccc-empty1.drv"
        d2 = "/nix/store/dddddddddddddddddddddddddddddddd-empty2.drv"

        d = dyndiff.diff_traces(
            [{"drv": drv_a, "output_name": "ftglyph.o", "out": out_o}],
            [
                {"drv": drv_b, "output_name": "ftglyph.o", "out": out_o},
                {"drv": d1, "output_name": "out", "out": shared_out},
                {"drv": d2, "output_name": "dev", "out": shared_out},
            ],
        )
        self.assertEqual(d.carried, 0)
        self.assertEqual(
            d.early_cutoff,
            [dyndiff.EarlyCutoff(out_o, drv_a, drv_b, output_name="ftglyph.o")],
        )
        self.assertEqual(
            d.added,
            [
                dyndiff.OutputEntry(shared_out, d1, output_name="out"),
                dyndiff.OutputEntry(shared_out, d2, output_name="dev"),
            ],
        )

        rendered = dyndiff.render_trace_diff(
            dyndiff.TraceCounts(1, 1), dyndiff.TraceCounts(3, 2), d
        )
        self.assertIn("1 early cutoff", rendered)
        self.assertIn("early cutoff (rebuilt, identical output):", rendered)
        self.assertIn(
            "ftglyph.o  [ftglyph.o.drv (aaaaaaaa… → bbbbbbbb…) → 11111111…]",
            rendered,
        )
        self.assertIn("empty^dev  [dddddddd…-empty2.drv → 22222222…]", rendered)

    def test_render_trace_diff_respects_limit_and_all(self):
        ra, rb, d = self._sample(25)
        capped = dyndiff.render_trace_diff(ra, rb, d)
        self.assertIn("… and 5 more", capped)
        self.assertNotIn("mores", capped)

        custom = dyndiff.render_trace_diff(ra, rb, d, limit=3)
        self.assertIn("… and 22 more", custom)

        uncapped = dyndiff.render_trace_diff(ra, rb, d, limit=None)
        self.assertNotIn("… and", uncapped)
        self.assertIn("out24", uncapped)

    def test_trace_diff_to_json_shape(self):
        ra, rb, d = self._sample(2)
        j = dyndiff.trace_diff_to_json(ra, rb, d)
        self.assertEqual(j["carried"], 1)
        self.assertEqual(len(j["added"]), 2)
        self.assertEqual(j["removed"], [])
        self.assertIn("out", j["added"][0])
        self.assertIn("drv", j["added"][0])

    def test_short_strips_trailing_slash(self):
        self.assertEqual(dyndiff.short("/nix/store/abc-foo/"), "abc-foo")


class WhyTests(unittest.TestCase):
    class FakeWhyNix:
        def __init__(self, details):
            self.details = details

        def drv_details(self, drvs):
            return {d: self.details[d] for d in drvs if d in self.details}

    def _drv(self, builder, srcs=(), drvs=(), env=None, args=(), outputs=None):
        return {
            "builder": builder,
            "system": "x86_64-linux",
            "args": list(args),
            "outputs": outputs if outputs is not None else {"out": {}},
            "inputs": {
                "srcs": [s.removeprefix("/nix/store/") for s in srcs],
                "drvs": {d.removeprefix("/nix/store/"): {} for d in drvs},
            },
            "env": env or {},
        }

    def test_root_cause_vs_cascaded_rebuild(self):
        # mem.o changed because mem.c changed (root); app changed ONLY because
        # mem.o changed (cascaded).
        src_a = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-mem.c"
        src_b = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-mem.c"
        obj_a = "/nix/store/11111111111111111111111111111111-mem.o"
        obj_b = "/nix/store/22222222222222222222222222222222-mem.o"
        obj_da = "/nix/store/11111111111111111111111111111111-mem.o.drv"
        obj_db = "/nix/store/22222222222222222222222222222222-mem.o.drv"
        app_a = "/nix/store/33333333333333333333333333333333-app"
        app_b = "/nix/store/44444444444444444444444444444444-app"
        app_da = "/nix/store/33333333333333333333333333333333-app.drv"
        app_db = "/nix/store/44444444444444444444444444444444-app.drv"
        cc = "/nix/store/cccccccccccccccccccccccccccccccc-gcc/bin/gcc"

        nix = self.FakeWhyNix(
            {
                obj_da: self._drv(cc, srcs=[src_a]),
                obj_db: self._drv(cc, srcs=[src_b]),
                app_da: self._drv(
                    cc,
                    srcs=[obj_a],
                    env={"OBJ": obj_a},
                    args=[f"dep={obj_a}"],
                ),
                app_db: self._drv(
                    cc,
                    srcs=[obj_b],
                    env={"OBJ": obj_b},
                    args=[f"dep={obj_b}"],
                ),
            }
        )
        entries_a = [{"drv": obj_da, "out": obj_a}, {"drv": app_da, "out": app_a}]
        entries_b = [{"drv": obj_db, "out": obj_b}, {"drv": app_db, "out": app_b}]

        report = dyndiff.analyze_why(nix, entries_a, entries_b)
        by_name = {p.name: p for p in report.pairs}
        self.assertTrue(by_name["mem.o"].has_root_cause)
        self.assertFalse(by_name["mem.o"].cascaded_only)
        self.assertTrue(by_name["app"].cascaded_only)
        self.assertFalse(by_name["app"].has_root_cause)
        self.assertEqual(
            report.root_causes,
            [("inputSrc: mem.c (aaaaaaaa… → bbbbbbbb…)", 1)],
        )

        rendered = dyndiff.render_why(report)
        self.assertIn("1 cascaded-only", rendered)
        self.assertIn("inputSrc (cascaded): mem.o", rendered)
        self.assertIn("env (cascaded): OBJ", rendered)
        self.assertIn("args (cascaded): 1 diff", rendered)
        self.assertIn("-v/--verbose", rendered)

    def test_multi_instance_name_pairs_by_builder_shape(self):
        # Two drvs share the same output name (env-wrap vs rustc) with reversed
        # hash sort order between A and B.
        wrap_a = "/nix/store/11111111111111111111111111111111-serde"
        lib_a = "/nix/store/99999999999999999999999999999999-serde"
        wrap_da = "/nix/store/11111111111111111111111111111111-serde.drv"
        lib_da = "/nix/store/99999999999999999999999999999999-serde.drv"

        lib_b = "/nix/store/22222222222222222222222222222222-serde"
        wrap_b = "/nix/store/88888888888888888888888888888888-serde"
        lib_db = "/nix/store/22222222222222222222222222222222-serde.drv"
        wrap_db = "/nix/store/88888888888888888888888888888888-serde.drv"

        nix = self.FakeWhyNix(
            {
                wrap_da: self._drv("/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-env-wrap/bin/env-wrap"),
                wrap_db: self._drv("/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-env-wrap/bin/env-wrap"),
                lib_da: self._drv("/nix/store/cccccccccccccccccccccccccccccccc-rustc-1.98/bin/rustc"),
                lib_db: self._drv("/nix/store/dddddddddddddddddddddddddddddddd-rustc-1.97/bin/rustc"),
            }
        )
        report = dyndiff.analyze_why(
            nix,
            [{"drv": wrap_da, "out": wrap_a}, {"drv": lib_da, "out": lib_a}],
            [{"drv": lib_db, "out": lib_b}, {"drv": wrap_db, "out": wrap_b}],
        )
        pairs = {(p.drv_a, p.drv_b) for p in report.pairs}
        self.assertEqual(pairs, {(wrap_da, wrap_db), (lib_da, lib_db)})

    def test_same_drv_different_output_flags_nondeterminism(self):
        drv = "/nix/store/11111111111111111111111111111111-flaky.drv"
        out_a = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-flaky"
        out_b = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-flaky"
        report = dyndiff.analyze_why(
            self.FakeWhyNix({}),
            [{"drv": drv, "out": out_a}],
            [{"drv": drv, "out": out_b}],
        )
        self.assertEqual(len(report.pairs), 1)
        self.assertTrue(report.pairs[0].same_drv)
        self.assertIn("non-deterministic", dyndiff.render_why(report))

    def test_missing_drv_and_filter_and_json(self):
        da = "/nix/store/11111111111111111111111111111111-foo.drv"
        db = "/nix/store/22222222222222222222222222222222-foo.drv"
        oa = "/nix/store/11111111111111111111111111111111-foo"
        ob = "/nix/store/22222222222222222222222222222222-foo"
        other_a = "/nix/store/33333333333333333333333333333333-unrelated-old"
        other_da = "/nix/store/33333333333333333333333333333333-unrelated-old.drv"
        other_b = "/nix/store/44444444444444444444444444444444-unrelated-new"
        other_db = "/nix/store/44444444444444444444444444444444-unrelated-new.drv"
        report = dyndiff.analyze_why(
            self.FakeWhyNix({}),
            [{"drv": da, "out": oa}, {"drv": other_da, "out": other_a}],
            [{"drv": db, "out": ob}, {"drv": other_db, "out": other_b}],
            target="foo",
        )
        self.assertTrue(report.pairs[0].missing)
        self.assertEqual(report.unpaired_added, {})
        self.assertEqual(report.unpaired_removed, {})
        self.assertIn("missing from store", dyndiff.render_why(report, detailed=True))
        j = dyndiff.why_to_json(report)
        self.assertEqual(len(j["pairs"]), 1)
        self.assertTrue(j["pairs"][0]["missing"])

    def test_version_bumped_inputs_pair_by_pname(self):
        da = "/nix/store/11111111111111111111111111111111-app.drv"
        db = "/nix/store/22222222222222222222222222222222-app.drv"
        oa = "/nix/store/11111111111111111111111111111111-app"
        ob = "/nix/store/22222222222222222222222222222222-app"
        nix = self.FakeWhyNix(
            {
                da: self._drv(
                    "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-rustc-wrapper-1.98.1/bin/rustc",
                    srcs=[
                        "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-rustc-wrapper-1.98.1",
                        "/nix/store/cccccccccccccccccccccccccccccccc-old-only",
                    ],
                ),
                db: self._drv(
                    "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-rustc-wrapper-1.97.1/bin/rustc",
                    srcs=[
                        "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-rustc-wrapper-1.97.1",
                        "/nix/store/dddddddddddddddddddddddddddddddd-new-only",
                    ],
                ),
            }
        )
        report = dyndiff.analyze_why(
            nix, [{"drv": da, "out": oa}], [{"drv": db, "out": ob}]
        )
        causes = {label for label, _ in report.root_causes}
        self.assertIn("inputSrc: rustc-wrapper (1.98.1 → 1.97.1)", causes)
        self.assertIn("builder: rustc-wrapper/bin/rustc (1.98.1 → 1.97.1)", causes)
        self.assertIn("inputSrc: - old-only", causes)
        self.assertIn("inputSrc: + new-only", causes)

    def test_why_includes_early_cutoff_drvs(self):
        out_o = "/nix/store/11111111111111111111111111111111-tvm_ffi_binding.cpp.o"
        drv_a = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-ninja-build.drv"
        drv_b = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-ninja-build.drv"
        cc = "/nix/store/cccccccccccccccccccccccccccccccc-gcc/bin/g++"
        long_prefix = " ".join(["-I/nix/store/00000000000000000000000000000000-inc/include"] * 8)
        nix = self.FakeWhyNix(
            {
                drv_a: self._drv(
                    cc,
                    args=[f"g++ {long_prefix} -DEXT=foo_clean -c binding.cpp"],
                ),
                drv_b: self._drv(
                    cc,
                    args=[f"g++ {long_prefix} -DEXT=foo_dirty -c binding.cpp"],
                ),
            }
        )
        report = dyndiff.analyze_why(
            nix,
            [{"drv": drv_a, "out": out_o}],
            [{"drv": drv_b, "out": out_o}],
            target="tvm_ffi_binding",
        )
        self.assertEqual(len(report.pairs), 1)
        self.assertTrue(report.pairs[0].early_cutoff)
        rendered = dyndiff.render_why(report, detailed=True)
        self.assertIn("1 early cutoff", rendered)
        self.assertIn(
            "tvm_ffi_binding.cpp.o: [early cutoff: rebuilt, identical output]",
            rendered,
        )
        self.assertIn("… -DEXT=foo_clean → -DEXT=foo_dirty …", rendered)
        self.assertTrue(dyndiff.why_to_json(report)["pairs"][0]["early_cutoff"])

        # Same ninja-build output name distinguished by output_name
        generic_out = "/nix/store/22222222222222222222222222222222-ninja-build"
        report2 = dyndiff.analyze_why(
            nix,
            [{"drv": drv_a, "output_name": "relu_cpu.cpp.o", "out": generic_out}],
            [{"drv": drv_b, "output_name": "relu_cpu.cpp.o", "out": generic_out}],
            target="relu_cpu",
        )
        self.assertEqual(report2.pairs[0].name, "ninja-build^relu_cpu.cpp.o")

    def test_why_skips_output_env_vars_and_input_echo_root_causes(self):
        src_a = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-relu_cpu.cpp"
        src_b = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-relu_cpu.cpp"
        out_a = "/nix/store/11111111111111111111111111111111-relu.o"
        out_b = "/nix/store/22222222222222222222222222222222-relu.o"
        da = "/nix/store/11111111111111111111111111111111-relu.o.drv"
        db = "/nix/store/22222222222222222222222222222222-relu.o.drv"
        cc = "/nix/store/cccccccccccccccccccccccccccccccc-gcc/bin/g++"
        nix = self.FakeWhyNix(
            {
                da: self._drv(
                    cc,
                    srcs=[src_a],
                    outputs={"out": {}, "dev": {}},
                    env={
                        "out": out_a,
                        "dev": out_a + "-dev",
                        "NIX_NINJA_INPUTS": src_a,
                        "CFLAGS": "-O2",
                    },
                ),
                db: self._drv(
                    cc,
                    srcs=[src_b],
                    outputs={"out": {}, "dev": {}},
                    env={
                        "out": out_b,
                        "dev": out_b + "-dev",
                        "NIX_NINJA_INPUTS": src_b,
                        "CFLAGS": "-O3",
                    },
                ),
            }
        )
        report = dyndiff.analyze_why(
            nix, [{"drv": da, "out": out_a}], [{"drv": db, "out": out_b}]
        )
        env_keys = [ec.key for ec in report.pairs[0].env]
        self.assertNotIn("out", env_keys)
        self.assertNotIn("dev", env_keys)
        self.assertIn("NIX_NINJA_INPUTS", env_keys)
        self.assertIn("CFLAGS", env_keys)

        causes = {label for label, _ in report.root_causes}
        self.assertIn("inputSrc: relu_cpu.cpp (aaaaaaaa… → bbbbbbbb…)", causes)
        self.assertIn("env CFLAGS", causes)
        self.assertNotIn("env out", causes)
        self.assertNotIn("env dev", causes)
        self.assertNotIn("env NIX_NINJA_INPUTS", causes)

    def test_why_counts_args_root_cause_and_lists_unpaired(self):
        out_a = "/nix/store/11111111111111111111111111111111-app"
        out_b = "/nix/store/22222222222222222222222222222222-app"
        da = "/nix/store/11111111111111111111111111111111-app.drv"
        db = "/nix/store/22222222222222222222222222222222-app.drv"
        extra_out = "/nix/store/33333333333333333333333333333333-new-unit.o"
        extra_drv = "/nix/store/33333333333333333333333333333333-new-unit.o.drv"
        cc = "/nix/store/cccccccccccccccccccccccccccccccc-gcc/bin/gcc"

        nix = self.FakeWhyNix(
            {
                da: self._drv(cc, args=["-O2", "a.o", "b.o"]),
                db: self._drv(cc, args=["-O2", "b.o", "a.o"]),
            }
        )
        report = dyndiff.analyze_why(
            nix,
            [{"drv": da, "out": out_a}],
            [{"drv": db, "out": out_b}, {"drv": extra_drv, "out": extra_out}],
        )
        self.assertEqual(report.root_causes, [("args", 1)])
        rendered = dyndiff.render_why(report, detailed=True, show_causes=True)
        self.assertIn("top root causes (non-cascaded):", rendered)
        self.assertIn("args  (1 drv)", rendered)
        self.assertIn("unpaired added:", rendered)
        self.assertIn("new-unit.o  [33333333…-new-unit.o.drv → 33333333…]", rendered)

    def test_multiline_env_diff_stays_single_line(self):
        a = "runHook preBuild\nnix-ninja _relu_cpu_a.so\nrunHook postBuild\n"
        b = "runHook preBuild\nnix-ninja _relu_cpu_b.so\nrunHook postBuild\n"
        diff = dyndiff.format_value_diff(a, b)
        self.assertNotIn("\n", diff)
        self.assertEqual(diff, "… _relu_cpu_a.so → _relu_cpu_b.so …")
        self.assertEqual(
            dyndiff.compact_value("line1\nline2\n"), "line1\\nline2\\n"
        )


class TraceSchemaTests(unittest.TestCase):
    def _write_json(self, tmpdir, name, obj):
        path = os.path.join(tmpdir, name)
        with open(path, "w") as f:
            json.dump(obj, f)
        return path

    def test_load_trace_entries_validates_schema_and_shape(self):
        entry = {"drv": "/nix/store/a-foo.drv", "out": "/nix/store/1-foo"}
        with tempfile.TemporaryDirectory() as tmp:
            v1 = self._write_json(
                tmp, "v1.json", {"schema_version": 1, "entries": [entry]}
            )
            legacy = self._write_json(tmp, "legacy.json", {"entries": [entry]})
            self.assertEqual(dyndiff.load_trace_entries(v1), [entry])
            self.assertEqual(dyndiff.load_trace_entries(legacy), [entry])

            for name, bad in (
                ("list.json", []),
                ("future.json", {"schema_version": 99, "entries": []}),
                ("bad_entries.json", {"entries": "nope"}),
            ):
                path = self._write_json(tmp, name, bad)
                with self.assertRaises(dyndiff.DyndiffError):
                    dyndiff.load_trace_entries(path)

    def test_cli_exit_code_quiet_and_limit(self):
        runner = CliRunner()
        with tempfile.TemporaryDirectory() as tmp:
            a = self._write_json(
                tmp,
                "a.json",
                {"entries": [{"drv": "/nix/store/a-foo.drv", "out": "/nix/store/1-foo"}]},
            )
            b = self._write_json(
                tmp,
                "b.json",
                {"entries": [{"drv": "/nix/store/b-foo.drv", "out": "/nix/store/2-foo"}]},
            )

            same = runner.invoke(dyndiff.app, ["diff", a, a, "--exit-code", "-q"])
            self.assertEqual(same.exit_code, 0)
            self.assertEqual(same.output, "")

            changed = runner.invoke(dyndiff.app, ["diff", a, b, "--exit-code", "-q"])
            self.assertEqual(changed.exit_code, 1)
            self.assertEqual(changed.output, "")

            missing = runner.invoke(
                dyndiff.app, ["diff", a, os.path.join(tmp, "nope.json"), "--exit-code"]
            )
            self.assertEqual(missing.exit_code, 2)

            neg_limit = runner.invoke(dyndiff.app, ["diff", a, a, "--limit", "-1"])
            self.assertEqual(neg_limit.exit_code, 2)

    def test_cli_color_modes_and_no_color(self):
        runner = CliRunner()
        with tempfile.TemporaryDirectory() as tmp:
            a = self._write_json(
                tmp,
                "a.json",
                {"entries": [{"drv": "/nix/store/a-foo.drv", "out": "/nix/store/1-foo"}]},
            )
            b = self._write_json(
                tmp,
                "b.json",
                {"entries": [{"drv": "/nix/store/b-foo.drv", "out": "/nix/store/2-foo"}]},
            )

            always = runner.invoke(dyndiff.app, ["diff", a, b, "--color=always"])
            self.assertEqual(always.exit_code, 0)
            self.assertIn("\x1b[", always.output)

            never = runner.invoke(dyndiff.app, ["diff", a, b, "--color=never"])
            self.assertEqual(never.exit_code, 0)
            self.assertNotIn("\x1b[", never.output)

            as_json = runner.invoke(
                dyndiff.app, ["diff", a, b, "--json", "--color=always"]
            )
            self.assertEqual(as_json.exit_code, 0)
            self.assertNotIn("\x1b[", as_json.output)
            json.loads(as_json.output)

            with patch.dict(os.environ, {"NO_COLOR": "1", "FORCE_COLOR": "1"}):
                self.assertFalse(dyndiff.use_color(dyndiff.ColorMode.auto))

    def test_trace_output_flag_and_live_installable_resolve(self):
        runner = CliRunner()
        entries = [
            {
                "drv": "/nix/store/a-foo.drv",
                "output_name": "out",
                "out": "/nix/store/1-foo",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            saved = os.path.join(tmp, "before.json")
            with (
                patch.object(dyndiff.NixStore, "build_installable", return_value="/nix/store/1-foo") as mock_build,
                patch.object(dyndiff.NixStore, "trace_closure", return_value=entries),
                patch.object(dyndiff.NixStore, "build_log", return_value=True),
            ):
                res = runner.invoke(dyndiff.app, ["trace", ".#pkg", "-o", saved])
                self.assertEqual(res.exit_code, 0)
                self.assertIn("1 drv → 1 output", res.output)
                self.assertEqual(dyndiff.load_trace_entries(saved), entries)

                # diff saved baseline vs live installable without building
                mock_build.reset_mock()
                res_diff = runner.invoke(dyndiff.app, ["diff", saved, ".#pkg"])
                self.assertEqual(res_diff.exit_code, 0)
                self.assertIn("1 carried over", res_diff.output)
                mock_build.assert_not_called()

                # --build triggers build_installable on live installable only
                res_build = runner.invoke(
                    dyndiff.app, ["diff", saved, ".#pkg", "--build"]
                )
                self.assertEqual(res_build.exit_code, 0)
                mock_build.assert_called_once_with(".#pkg")

            missing_json = os.path.join(tmp, "typo.json")
            with self.assertRaises(dyndiff.DyndiffError):
                dyndiff.resolve_trace_entries(dyndiff.NixStore(), missing_json)

    def test_audit_ranks_heaviest_drvs_shared_inputs_and_detail(self):
        cc = "/nix/store/cccccccccccccccccccccccccccccccc-gcc/bin/g++"
        leaked = "/nix/store/99999999999999999999999999999999-nix-2.36.0-dev"
        s1 = "/nix/store/11111111111111111111111111111111-relu_cpu.cpp"
        s2 = "/nix/store/22222222222222222222222222222222-binding.cpp"
        d1 = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-ninja-build.drv"
        d2 = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-ninja-build.drv"
        o1 = "/nix/store/33333333333333333333333333333333-ninja-build"
        o2 = "/nix/store/44444444444444444444444444444444-ninja-build"
        nix = WhyTests.FakeWhyNix(
            {
                d1: {
                    "builder": cc,
                    "system": "x86_64-linux",
                    "args": [f"g++ -c {s1}"],
                    "inputs": {
                        "srcs": [
                            s1.removeprefix("/nix/store/"),
                            leaked.removeprefix("/nix/store/"),
                        ],
                        "drvs": {},
                    },
                    "env": {
                        "NIX_NINJA_INPUTS": s1,
                        "NIX_CFLAGS_COMPILE": " ".join(f"-I/dir{i}" for i in range(30)),
                    },
                },
                d2: {
                    "builder": cc,
                    "system": "x86_64-linux",
                    "args": [f"g++ -c {s2}"],
                    "inputs": {
                        "srcs": [leaked.removeprefix("/nix/store/")],
                        "drvs": {},
                    },
                    "env": {},
                },
            }
        )
        entries = [
            {"drv": d1, "output_name": "relu_cpu.cpp.o", "out": o1},
            {"drv": d2, "output_name": "binding.cpp.o", "out": o2},
        ]

        overview = dyndiff.analyze_audit(nix, entries)
        self.assertEqual(overview.drvs[0].name, "ninja-build^relu_cpu.cpp.o")
        self.assertEqual(overview.shared_inputs, [("nix-2.36.0-dev", 2)])
        rendered = dyndiff.render_audit(overview)
        self.assertIn("heaviest drvs by inputs:", rendered)
        self.assertIn("nix-2.36.0-dev  (2/2 drvs)", rendered)

        filtered = dyndiff.analyze_audit(nix, entries, target="relu_cpu")
        self.assertEqual(len(filtered.drvs), 1)
        detail = dyndiff.render_audit(filtered, detailed=True)
        self.assertIn("inputSrcs (2):", detail)
        self.assertIn("nix-2.36.0-dev (99999999…)", detail)
        self.assertIn("NIX_NINJA_INPUTS=11111111…-relu_cpu.cpp", detail)
        self.assertNotIn("-I/dir29", detail)
        self.assertIn("hint: pass --all to show full env values", detail)

        full_detail = dyndiff.render_audit(filtered, detailed=True, full_env=True)
        self.assertIn("-I/dir29", full_detail)
        self.assertNotIn("hint: pass --all", full_detail)


if __name__ == "__main__":
    unittest.main()
