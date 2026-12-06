"""Regression tests for real-store edge cases."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dyndrv  # noqa: E402


class PathNormalizationTests(unittest.TestCase):
    def test_short_strips_trailing_slash(self):
        self.assertEqual(
            dyndrv.short("/nix/store/x9l8m94a2g6zkszab11na5l7c18xv0j1-node_modules/"),
            "x9l8m94a2g6zkszab11na5l7c18xv0j1-node_modules",
        )

    def test_canonical_path_strips_trailing_slash_on_nonexistent(self):
        self.assertEqual(
            dyndrv.canonical_path("/nix/store/x-foo/"),
            "/nix/store/x-foo",
        )

    def test_canonical_path_resolves_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "target")
            os.mkdir(target)
            link = os.path.join(tmp, "result")
            os.symlink(target, link)
            self.assertEqual(dyndrv.canonical_path(link), target)
            self.assertEqual(dyndrv.canonical_path(link + "/"), target)

    def test_canonical_path_preserves_store_object_paths(self):
        # Paths already under /nix/store/ are store objects themselves (even
        # when their content is a symlink, e.g. wrapper drvs) — strip trailing
        # slashes and stop resolving once inside /nix/store/.
        self.assertEqual(
            dyndrv.canonical_path("/nix/store/k6qny-wrapper/"),
            "/nix/store/k6qny-wrapper",
        )
        with tempfile.TemporaryDirectory() as tmp:
            link = os.path.join(tmp, "result")
            os.symlink("/nix/store/k6qny-wrapper", link)
            self.assertEqual(
                dyndrv.canonical_path(link), "/nix/store/k6qny-wrapper"
            )


class ReferrerGuardTests(unittest.TestCase):
    class FakeNix:
        def __init__(self, derivers, referrers=None):
            self.derivers = derivers
            self.referrers_map = referrers or {}

        def deriver(self, path):
            return self.derivers.get(path)

        def referrers(self, path):
            return self.referrers_map.get(path, [])

    def test_eval_made_package_referenced_by_eval_drv_is_allowed(self):
        # Real store shape: bash.drv is referenced by gnugrep.drv (eval-made),
        # so bash.drv is still a valid eval-made top.
        bash = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-bash"
        bash_drv = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-bash.drv"
        grep_drv = "/nix/store/gggggggggggggggggggggggggggggggg-gnugrep.drv"
        nix = self.FakeNix(
            derivers={bash: bash_drv, bash_drv: None, grep_drv: None},
            referrers={bash_drv: [grep_drv]},
        )
        nodes = dyndrv.spine(nix, bash)
        self.assertEqual([n.path for n in nodes], [bash_drv, bash])

    def test_eval_made_package_referenced_by_both_eval_and_drv_out_is_allowed(self):
        gcc = "/nix/store/gggggggggggggggggggggggggggggggg-gcc"
        gcc_drv = "/nix/store/gggggggggggggggggggggggggggggggg-gcc.drv"
        top_drv = "/nix/store/tttttttttttttttttttttttttttttttt-top.drv"
        out_drv = "/nix/store/oooooooooooooooooooooooooooooooo-out.drv"
        nix = self.FakeNix(
            derivers={gcc: gcc_drv, gcc_drv: None, top_drv: None, out_drv: top_drv},
            referrers={gcc_drv: [out_drv, top_drv]},
        )
        nodes = dyndrv.spine(nix, gcc)
        self.assertEqual([n.path for n in nodes], [gcc_drv, gcc])


class MissingDeriverTests(unittest.TestCase):
    class FakeNix:
        def __init__(self, derivers, invalid=None):
            self.derivers = derivers
            self.invalid = set(invalid or ())

        def deriver(self, path):
            if path in self.invalid:
                raise dyndrv.DyndrvError(f"path '{path}' is not valid")
            return self.derivers.get(path)

        def referrers(self, path):
            raise AssertionError("referrers should not be called on missing drv")

        def drv_info(self, drvs):
            raise AssertionError("drv_info should not be called on missing drv")

    def test_missing_parent_drv_marks_node_and_renders_cleanly(self):
        out_path = "/nix/store/cccccccccccccccccccccccccccccccc-coreutils"
        drv_path = "/nix/store/dddddddddddddddddddddddddddddddd-coreutils.drv"
        nix = self.FakeNix(derivers={out_path: drv_path}, invalid={drv_path})

        nodes = dyndrv.spine(nix, out_path)
        self.assertEqual([n.path for n in nodes], [drv_path, out_path])
        self.assertTrue(nodes[0].missing)
        self.assertIsNone(dyndrv.spine_blind_spot_warning(nix, nodes))

        rendered = dyndrv.render(nodes)
        self.assertIn("[missing-drv]", rendered)
        self.assertIn("not in the store", rendered)
        self.assertTrue(dyndrv.node_json(nodes[0])["missing"])

    def test_missing_parent_drv_raises_clear_error_in_build_graph(self):
        out_path = "/nix/store/cccccccccccccccccccccccccccccccc-coreutils"
        drv_path = "/nix/store/dddddddddddddddddddddddddddddddd-coreutils.drv"
        nix = self.FakeNix(derivers={out_path: drv_path}, invalid={drv_path})
        with self.assertRaises(dyndrv.DyndrvError) as ctx:
            dyndrv.build_graph(nix, out_path)
        self.assertIn("not in the store", str(ctx.exception))

    def test_missing_root_input_still_raises(self):
        nope = "/nix/store/00000000000000000000000000000000-nope"
        nix = self.FakeNix(derivers={}, invalid={nope})
        with self.assertRaises(dyndrv.DyndrvError):
            dyndrv.spine(nix, nope)


class PairBlindSpotWarningTests(unittest.TestCase):
    def _blind_graph(self, name):
        drv = f"/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-{name}.drv"
        out = f"/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-{name}"
        return dyndrv.Graph(
            spine=[dyndrv.Node(drv, None), dyndrv.Node(out, drv)],
            paper={drv},
            kinds={},
            top_srcs=3,
        )

    def _normal_graph(self):
        drv = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-app.drv"
        dep = "/nix/store/dddddddddddddddddddddddddddddddd-dep.drv"
        out = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-app"
        return dyndrv.Graph(
            spine=[dyndrv.Node(drv, None), dyndrv.Node(out, drv)],
            paper={drv, dep},
            kinds={},
            top_srcs=1,
        )

    def test_distinct_blind_spots_are_prefixed_with_side(self):
        warnings = dyndrv.pair_blind_spot_warnings(
            self._blind_graph("a"), self._blind_graph("b")
        )
        self.assertEqual(len(warnings), 2)
        self.assertTrue(warnings[0].startswith("A: "))
        self.assertTrue(warnings[1].startswith("B: "))

    def test_identical_blind_spots_deduplicate(self):
        g = self._blind_graph("same")
        warnings = dyndrv.pair_blind_spot_warnings(g, g)
        self.assertEqual(len(warnings), 1)

    def test_normal_graphs_produce_no_warnings(self):
        g = self._normal_graph()
        self.assertEqual(dyndrv.pair_blind_spot_warnings(g, g), [])
        r = dyndrv.Receipt(2, 2, 0, 0, 2, 0)
        d = dyndrv.Diff(2, {}, {})
        self.assertNotIn("warnings", dyndrv.diff_to_json(r, r, d, []))
        self.assertNotIn("warnings", dyndrv.verify_to_json([], r, r, d, []))

    def test_json_includes_warnings_when_present(self):
        r = dyndrv.Receipt(1, 1, 0, 0, 1, 0)
        d = dyndrv.Diff(1, {}, {})
        self.assertEqual(
            dyndrv.diff_to_json(r, r, d, ["w"])["warnings"], ["w"]
        )
        self.assertEqual(
            dyndrv.verify_to_json([], r, r, d, ["w"])["warnings"], ["w"]
        )


if __name__ == "__main__":
    unittest.main()
