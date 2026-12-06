"""Tests for `dyndrv verify` — same input, two runs, same graph?"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dyndrv  # noqa: E402


TOP = "/nix/store/tttttttttttttttttttttttttttttttt-top.drv"
GCC = "/nix/store/gggggggggggggggggggggggggggggggg-gcc-wrapper.drv"
OUT_A = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-result.drv"
OUT_B = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-result.drv"
HELLO = "/nix/store/eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee-hello.o.drv"
RESULT_A = "/nix/store/rrrrrrrrrrrrrrrrrrrrrrrrrrrrrrr1-result"
RESULT_B = "/nix/store/rrrrrrrrrrrrrrrrrrrrrrrrrrrrrrr2-result"


def graph(paper, kinds, spine=None):
    if spine is None:
        spine = [dyndrv.Node(path=p, deriver=None) for p in sorted(paper)]
    return dyndrv.Graph(spine=spine, paper=set(paper), kinds=dict(kinds))


def make_receipt(drvs, eval_known, drv_out, inst, built, subst):
    return dyndrv.Receipt(
        drvs=drvs,
        eval_known=eval_known,
        drv_out=drv_out,
        instantiated=inst,
        built=built,
        substituted=subst,
    )


class VerifyGraphsTests(unittest.TestCase):
    def test_identical_runs_pass(self):
        g = graph([TOP, GCC], {OUT_A: "drv-out", HELLO: "instantiate"})
        self.assertEqual(dyndrv.verify_graphs(g, g), [])

    def test_deep_copy_is_identical(self):
        # A second run reassembling the same content: equal by value.
        g1 = graph([TOP, GCC], {OUT_A: "drv-out"})
        g2 = graph([TOP, GCC], {OUT_A: "drv-out"})
        self.assertEqual(dyndrv.verify_graphs(g1, g2), [])

    def test_spine_difference_is_caught(self):
        # Same drv sets, different spine: a chain that ran to a
        # different depth (the dice scenario).
        a = graph([TOP], {OUT_A: "drv-out"}, spine=[
            dyndrv.Node(TOP, None),
            dyndrv.Node(OUT_A, TOP),
            dyndrv.Node(RESULT_A, OUT_A),
        ])
        b = graph([TOP], {OUT_A: "drv-out"}, spine=[
            dyndrv.Node(TOP, None),
            dyndrv.Node(OUT_A, TOP),
        ])
        issues = dyndrv.verify_graphs(a, b)
        self.assertEqual(
            issues, [dyndrv.Issue(kind="spine", length=(3, 2))]
        )

    def test_spine_divergence_names_the_depth(self):
        # Same length, different content: where the two runs split.
        a = graph([TOP], {OUT_A: "drv-out"}, spine=[
            dyndrv.Node(TOP, None),
            dyndrv.Node(OUT_A, TOP),
            dyndrv.Node(RESULT_A, OUT_A),
        ])
        b = graph([TOP], {OUT_B: "drv-out"}, spine=[
            dyndrv.Node(TOP, None),
            dyndrv.Node(OUT_B, TOP),
            dyndrv.Node(RESULT_B, OUT_B),
        ])
        issues = dyndrv.verify_graphs(a, b)
        self.assertEqual(
            issues,
            [
                dyndrv.Issue(
                    kind="spine", depth=1, a_path=OUT_A, b_path=OUT_B
                ),
                dyndrv.Issue(kind="kinds", counts=(1, 1)),
            ],
        )

    def test_paper_difference_is_caught(self):
        # Same spine (pinned), different paper: one run had an input
        # the other never saw.
        spine = [dyndrv.Node(TOP, None)]
        a = graph([TOP, GCC], {}, spine=spine)
        b = graph([TOP, GCC, HELLO], {}, spine=spine)
        issues = dyndrv.verify_graphs(a, b)
        self.assertEqual(issues, [dyndrv.Issue(kind="paper", counts=(0, 1))])

    def test_kinds_difference_is_caught(self):
        # Same drv, different stratum: discovered as a drv-out in one
        # run, instantiated in the other.
        a = graph([TOP], {OUT_A: "drv-out"})
        b = graph([TOP], {OUT_A: "instantiate"})
        issues = dyndrv.verify_graphs(a, b)
        self.assertEqual(issues, [dyndrv.Issue(kind="kinds", counts=(1, 1))])

    def test_all_three_reported(self):
        a = graph([TOP], {OUT_A: "drv-out"}, spine=[dyndrv.Node(TOP, None)])
        b = graph([TOP, GCC], {OUT_A: "instantiate", HELLO: "drv-out"})
        issues = dyndrv.verify_graphs(a, b)
        self.assertEqual(len(issues), 3)


class RenderVerifyTests(unittest.TestCase):
    def test_pass_line(self):
        ra = make_receipt(51, 1, 50, 0, 51, 0)
        d = dyndrv.Diff(carried=51, added={}, removed={})
        out = dyndrv.render_verify([], ra, ra, d)
        self.assertTrue(out.startswith("PASS: both runs discovered the same graph"))
        self.assertIn("51 drvs:", out)

    def test_fail_lists_issues_and_diff(self):
        ra = make_receipt(2, 1, 1, 0, 2, 0)
        rb = make_receipt(3, 1, 2, 0, 3, 0)
        d = dyndrv.Diff(carried=2, added={HELLO: "drv-out"}, removed={})
        issues = [dyndrv.Issue(kind="kinds", counts=(0, 1))]
        out = dyndrv.render_verify(issues, ra, rb, d)
        self.assertTrue(out.startswith("FAIL: the two runs discovered different graphs."))
        self.assertIn("  kinds differ: 1 drv", out)
        self.assertIn("1 added drv, 0 removed drvs, 2 carried over", out)
        self.assertIn("hello.o.drv  [drv-out]", out)


class VerifyJsonTests(unittest.TestCase):
    def test_pass_shape(self):
        ra = make_receipt(2, 1, 1, 0, 2, 0)
        d = dyndrv.Diff(carried=2, added={}, removed={})
        j = dyndrv.verify_to_json([], ra, ra, d)
        self.assertEqual(j["identical"], True)
        self.assertEqual(j["issues"], [])

    def test_fail_shape(self):
        ra = make_receipt(2, 1, 1, 0, 2, 0)
        rb = make_receipt(3, 1, 2, 0, 3, 0)
        d = dyndrv.Diff(carried=2, added={HELLO: "drv-out"}, removed={})
        issues = [dyndrv.Issue(kind="kinds", counts=(0, 1))]
        j = dyndrv.verify_to_json(issues, ra, rb, d)
        self.assertEqual(j["identical"], False)
        self.assertEqual(
            j["issues"], [{"kind": "kinds", "only_a": 0, "only_b": 1}]
        )
        self.assertEqual(j["added"], [{"path": HELLO, "kind": "drv-out"}])


if __name__ == "__main__":
    unittest.main()
