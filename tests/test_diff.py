"""Tests for `dyndrv diff` — what re-ran between two builds."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dyndrv  # noqa: E402


TOP = "/nix/store/tttttttttttttttttttttttttttttttt-top.drv"
GCC = "/nix/store/gggggggggggggggggggggggggggggggg-gcc-wrapper.drv"
RESULT_A = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-result"
RESULT_B = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-result"
OUT_A = "/nix/store/cccccccccccccccccccccccccccccccc-result.drv"
OUT_B = "/nix/store/dddddddddddddddddddddddddddddddd-result.drv"
HELLO_A = "/nix/store/eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee-hello.o.drv"
HELLO_B = "/nix/store/ffffffffffffffffffffffffffffffff-hello.o.drv"


def graph(paper, kinds):
    return dyndrv.Graph(spine=[], paper=set(paper), kinds=dict(kinds))


class DiffGraphsTests(unittest.TestCase):
    def test_one_source_changed(self):
        # The actual problem: a wide graph where one source changed.
        # Everything but the generator's re-emission carried over.
        a = graph([TOP, GCC], {OUT_A: "drv-out", HELLO_A: "instantiate"})
        b = graph([TOP, GCC], {OUT_B: "drv-out", HELLO_B: "instantiate"})
        d = dyndrv.diff_graphs(a, b)
        self.assertEqual(
            d,
            dyndrv.Diff(
                carried=2,
                added={OUT_B: "drv-out", HELLO_B: "instantiate"},
                removed={OUT_A: "drv-out", HELLO_A: "instantiate"},
            ),
        )

    def test_identical_builds(self):
        g = graph([TOP, GCC], {OUT_A: "drv-out", HELLO_A: "instantiate"})
        d = dyndrv.diff_graphs(g, g)
        self.assertEqual(
            d, dyndrv.Diff(carried=4, added={}, removed={})
        )

    def test_disjoint_builds(self):
        a = graph([TOP], {})
        b = graph([GCC], {})
        d = dyndrv.diff_graphs(a, b)
        self.assertEqual(
            d,
            dyndrv.Diff(carried=0, added={GCC: "eval-known"}, removed={TOP: "eval-known"}),
        )


def make_receipt(drvs, eval_known, drv_out, inst, built, subst):
    return dyndrv.Receipt(
        drvs=drvs,
        eval_known=eval_known,
        drv_out=drv_out,
        instantiated=inst,
        built=built,
        substituted=subst,
    )


class RenderDiffTests(unittest.TestCase):
    def receipt(self, drvs, eval_known, drv_out, inst, built, subst):
        return make_receipt(drvs, eval_known, drv_out, inst, built, subst)

    def test_headline_leads_with_the_work(self):
        ra = self.receipt(898, 894, 1, 3, 5, 893)
        rb = self.receipt(899, 894, 2, 3, 3, 896)
        d = dyndrv.Diff(
            carried=893,
            added={OUT_B: "drv-out", HELLO_B: "instantiate"},
            removed={OUT_A: "drv-out", HELLO_A: "instantiate"},
        )
        out = dyndrv.render_diff(ra, rb, d)
        self.assertIn("2 added drvs, 2 removed drvs, 893 carried over", out)
        self.assertIn("A: 898 drvs:", out)
        self.assertIn("B: 899 drvs:", out)
        self.assertIn("hello.o.drv  [instantiate]", out)
        self.assertIn("result.drv  [drv-out]", out)

    def test_listing_is_capped(self):
        d = dyndrv.Diff(
            carried=0,
            added={
                f"/nix/store/{i:032d}-m{i}.drv": "drv-out" for i in range(25)
            },
            removed={},
        )
        out = dyndrv.render_diff(
            self.receipt(1, 1, 0, 0, 1, 0), self.receipt(26, 1, 25, 0, 26, 0), d
        )
        self.assertIn("25 added drvs, 0 removed drvs, 0 carried over", out)
        self.assertIn("… and 5 more", out)
        self.assertNotIn("mores", out)

    def test_empty_sections_are_omitted(self):
        d = dyndrv.Diff(carried=4, added={}, removed={})
        out = dyndrv.render_diff(
            self.receipt(4, 2, 1, 1, 4, 0), self.receipt(4, 2, 1, 1, 4, 0), d
        )
        self.assertNotIn("added:", out)
        self.assertNotIn("removed:", out)


class DiffJsonTests(unittest.TestCase):
    def test_shape(self):
        ra = make_receipt(2, 1, 1, 0, 2, 0)
        rb = make_receipt(3, 1, 2, 0, 3, 0)
        d = dyndrv.Diff(
            carried=2,
            added={HELLO_B: "drv-out"},
            removed={HELLO_A: "drv-out"},
        )
        j = dyndrv.diff_to_json(ra, rb, d)
        self.assertEqual(j["carried"], 2)
        self.assertEqual(
            j["added"], [{"path": HELLO_B, "kind": "drv-out"}]
        )
        self.assertEqual(
            j["removed"], [{"path": HELLO_A, "kind": "drv-out"}]
        )
        self.assertEqual(j["b"]["drvs"], 3)


class DiffSummaryIntegrationTests(unittest.TestCase):
    """receipt() is shared by summary and diff; both graphs of one store."""

    class FakeNix:
        def __init__(self):
            self.logs = {TOP, OUT_A, OUT_B, HELLO_A, HELLO_B}

        def build_log(self, drv):
            return drv in self.logs

        def deriver(self, path):
            return {
                RESULT_A: OUT_A,
                RESULT_B: OUT_B,
                OUT_A: TOP,
                OUT_B: TOP,
                TOP: None,
                HELLO_A: None,
                HELLO_B: None,
                GCC: None,
            }.get(path)

        def referrers(self, path):
            return {
                HELLO_A: [OUT_A],
                HELLO_B: [OUT_B],
            }.get(path, [])

        def drv_info(self, drvs):
            # Like the real store: only the requested batch comes back.
            info = {
                TOP: {"inputs": [GCC], "outputs": [OUT_A, OUT_B]},
                OUT_A: {"inputs": [HELLO_A], "outputs": [RESULT_A]},
                OUT_B: {"inputs": [HELLO_B], "outputs": [RESULT_B]},
                GCC: {"inputs": [], "outputs": []},
                HELLO_A: {"inputs": [], "outputs": []},
                HELLO_B: {"inputs": [], "outputs": []},
            }
            return {d: info[d] for d in drvs if d in info}

        def build_traces(self, drvs):
            return {}

    def test_diff_of_two_results_from_one_store(self):
        nix = self.FakeNix()
        ga = dyndrv.build_graph(nix, RESULT_A)
        gb = dyndrv.build_graph(nix, RESULT_B)
        d = dyndrv.diff_graphs(ga, gb)
        self.assertEqual(
            d,
            dyndrv.Diff(
                carried=2,  # top and gcc: everything else moved
                added={OUT_B: "drv-out", HELLO_B: "instantiate"},
                removed={OUT_A: "drv-out", HELLO_A: "instantiate"},
            ),
        )
        rb = dyndrv.receipt(nix, gb)
        self.assertEqual(
            (rb.drvs, rb.eval_known, rb.drv_out, rb.instantiated),
            (4, 2, 1, 1),
        )


if __name__ == "__main__":
    unittest.main()
