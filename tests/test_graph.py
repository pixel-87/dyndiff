"""Unit tests for dyndrv's pure functions, against fixtures (no Nix calls)."""

import os
import sys
import unittest

sys.path.insert(
    0,
    os.path.normpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    ),
)

import dyndrv  # noqa: E402


class FakeNix:
    """Stands in for NixStore: deriver / referrers / drv_info / traces."""

    def __init__(self, derivers, referrers=None, drv_info=None, traces=None):
        self.derivers = derivers
        self.referrers_map = referrers or {}
        self.drv_info_map = drv_info or {}
        self.traces = traces or {}

    def deriver(self, path):
        return self.derivers.get(path)

    def referrers(self, path):
        return self.referrers_map.get(path, [])

    def drv_info(self, drvs):
        return {d: self.drv_info_map[d] for d in drvs if d in self.drv_info_map}

    def build_traces(self, drvs):
        return dict(self.traces)


class SpineTests(unittest.TestCase):
    def test_chain_is_top_down(self):
        # The beer-chain shape: result <- ...drv <- ...drv.drv <- top.
        result = "/nix/store/0000000000000000000000000000000-beer"
        b0 = "/nix/store/1111111111111111111111111111111-beer.drv"
        top = "/nix/store/2222222222222222222222222222222-beer.drv.drv"
        nix = FakeNix(
            {
                result: b0,
                b0: top,
                top: None,  # eval-made top: no deriver
            }
        )
        nodes = dyndrv.spine(nix, result)
        self.assertEqual(
            [n.path for n in nodes],
            [top, b0, result],
        )
        self.assertEqual(nodes[0].deriver, None)
        self.assertEqual(nodes[-1].deriver, b0)

    def test_cycle_raises(self):
        # A deriver loop is corrupt-store territory: loud, not contained.
        a = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-a.drv"
        b = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-b.drv"
        nix = FakeNix({a: b, b: a})
        with self.assertRaises(dyndrv.DyndrvError):
            dyndrv.spine(nix, a)

    def test_unknown_deriver_stops(self):
        nix = FakeNix({})
        nodes = dyndrv.spine(nix, "/nix/store/x-result")
        self.assertEqual(len(nodes), 1)

    def test_non_root_termination_raises(self):
        # MakeNix shape: a drv instantiated inside a build (recursive
        # nix-instantiate) answers unknown-deriver, and is referenced only
        # by build-emitted drv-outs — so it cannot be an eval-made root.
        # Fail loudly rather than label it [eval].
        hello = "/nix/store/cccccccccccccccccccccccccccccccc-hello.o.drv"
        result_drv = "/nix/store/rrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrr-result.drv"
        top = "/nix/store/tttttttttttttttttttttttttttttttt-result.drv.drv"
        nix = FakeNix(
            {hello: None, result_drv: top, top: None},
            referrers={hello: [result_drv]},
        )
        with self.assertRaises(dyndrv.DyndrvError):
            dyndrv.spine(nix, hello)

    def test_root_termination_passes(self):
        # A genuine eval top: no deriver, and nothing references it.
        top = "/nix/store/tttttttttttttttttttttttttttttttt-top.drv"
        nix = FakeNix({top: None}, referrers={top: []})
        nodes = dyndrv.spine(nix, top)
        self.assertEqual([n.path for n in nodes], [top])


class ClassificationTests(unittest.TestCase):
    def test_drv_out(self):
        # A .drv file with a deriver was written by a build as its output.
        node = dyndrv.Node(
            path="/nix/store/x-beer.drv",
            deriver="/nix/store/x-beer.drv.drv",
        )
        self.assertTrue(dyndrv.is_drv_out(node))

    def test_plain_output_is_not_drv_out(self):
        node = dyndrv.Node(
            path="/nix/store/x-beer",
            deriver="/nix/store/x-beer.drv",
        )
        self.assertFalse(dyndrv.is_drv_out(node))

    def test_eval_made_drv_is_not_drv_out(self):
        # The top: a .drv with no deriver was written by evaluation.
        node = dyndrv.Node(path="/nix/store/x-top.drv", deriver=None)
        self.assertFalse(dyndrv.is_drv_out(node))


class RenderTests(unittest.TestCase):
    def test_summary_counts(self):
        result = dyndrv.Node(
            path="/nix/store/x-beer", deriver="/nix/store/x-beer.drv"
        )
        b0 = dyndrv.Node(
            path="/nix/store/x-beer.drv", deriver="/nix/store/x-beer.drv.drv"
        )
        top = dyndrv.Node(path="/nix/store/x-beer.drv.drv", deriver=None)
        out = dyndrv.render([top, b0, result])
        self.assertIn("3 nodes, 1 drv-out,", out)
        self.assertIn("[eval]", out)
        self.assertIn("[drv-out]", out)
        self.assertIn("[out]", out)
        self.assertIn("Nix reports no deriver", out)

    def test_result_without_deriver_is_called_out(self):
        # Nix recorded no deriver for the result: say so, do not
        # dress the result up as an eval-made top.
        node = dyndrv.Node(path="/nix/store/x-hello", deriver=None)
        out = dyndrv.render([node])
        self.assertIn("[no-deriver]", out)
        self.assertIn("no deriver recorded for x-hello", out)
        self.assertNotIn("eval-made top", out)


class GraphTests(unittest.TestCase):
    """Fixtures shaped like the two specimens: MakeNix (wide, recursive
    nix-instantiate) and the beer chain (CA, drv-as-output)."""

    def makenix(self):
        top = "/nix/store/tttttttttttttttttttttttttttttttt-result.drv.drv"
        result_drv = "/nix/store/rrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrr-result.drv"
        gcc = "/nix/store/ggggggggggggggggggggggggggggggggg-gcc-wrapper.drv"
        hello = "/nix/store/cccccccccccccccccccccccccccccccc-hello.o.drv"
        result = "/nix/store/vvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvv-result"
        nix = FakeNix(
            derivers={result: result_drv, result_drv: top, hello: None,
                      top: None, gcc: None},
            drv_info={
                top: {"inputs": [gcc], "outputs": [result_drv]},
                result_drv: {"inputs": [gcc, hello], "outputs": [result]},
                gcc: {"inputs": [], "outputs": []},
                hello: {"inputs": [gcc], "outputs": []},
            },
        )
        return nix, top, result_drv, gcc, hello, result

    def test_makenix_shape(self):
        nix, top, result_drv, gcc, hello, result = self.makenix()
        g = dyndrv.build_graph(nix, result)
        self.assertEqual(
            [n.path for n in g.spine], [top, result_drv, result]
        )
        self.assertEqual(g.paper, {top, gcc})
        self.assertEqual(
            g.kinds, {result_drv: "drv-out", hello: "instantiate"}
        )
        self.assertEqual(dyndrv.discovered(g), {hello: "instantiate"})

    def test_chain_shape(self):
        # CA chain: mid nodes have no input drvs and their ATerm output
        # paths are placeholders, so drv-outs are found via spine
        # derivers, not via derivation-show outputs.
        top = "/nix/store/11111111111111111111111111111111-beer.drv.drv.drv"
        x2 = "/nix/store/22222222222222222222222222222222-beer.drv.drv"
        x1 = "/nix/store/33333333333333333333333333333333-beer.drv"
        result = "/nix/store/44444444444444444444444444444444-beer"
        busybox = "/nix/store/55555555555555555555555555555555-busybox.drv"
        nix = FakeNix(
            derivers={result: x1, x1: x2, x2: top, top: None,
                      busybox: None},
            drv_info={
                top: {"inputs": [busybox], "outputs": []},
                x2: {"inputs": [], "outputs": []},
                x1: {"inputs": [], "outputs": []},
                busybox: {"inputs": [], "outputs": []},
            },
        )
        g = dyndrv.build_graph(nix, result)
        self.assertEqual(g.paper, {top, busybox})
        self.assertEqual(g.kinds, {x2: "drv-out", x1: "drv-out"})
        self.assertEqual(dyndrv.discovered(g), {})

    def test_no_top_raises(self):
        # A result with no deriver: the paper cannot be computed.
        nix = FakeNix({})
        with self.assertRaises(dyndrv.DyndrvError):
            dyndrv.build_graph(nix, "/nix/store/x-result")

    def test_coparented_drv_keeps_its_paper_chain(self):
        # D is input to both G (off-paper, early: spine) and E (paper,
        # fetched later). D is fetched via G, unmarked; marking D during
        # the fetch walk would miss its input C, which is eval-known.
        # Regression for the single-walk variant of build_graph.
        top = "/nix/store/tttttttttttttttttttttttttttttttt-top.drv"
        gen = "/nix/store/ggggggggggggggggggggggggggggggggg-gen.drv"
        result = "/nix/store/vvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvv-result"
        f = "/nix/store/ffffffffffffffffffffffffffffffff-stdenv.drv"
        e = "/nix/store/eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee-gcc-wrapper.drv"
        d = "/nix/store/dddddddddddddddddddddddddddddddd-gcc.drv"
        c = "/nix/store/cccccccccccccccccccccccccccccccc-libc.drv"
        nix = FakeNix(
            derivers={result: gen, gen: top, top: None},
            drv_info={
                top: {"inputs": [f], "outputs": []},
                gen: {"inputs": [d], "outputs": []},
                f: {"inputs": [e], "outputs": []},
                e: {"inputs": [d], "outputs": []},
                d: {"inputs": [c], "outputs": []},
                c: {"inputs": [], "outputs": []},
            },
        )
        g = dyndrv.build_graph(nix, result)
        self.assertEqual(g.paper, {top, f, e, d, c})
        self.assertEqual(g.kinds, {gen: "drv-out"})
        self.assertEqual(dyndrv.discovered(g), {})

    def test_trace_extends_spine(self):
        # The nix#16823 hole, as a 2.36 store records it: the generated
        # drv (A) answers unknown-deriver, but its build-trace entry
        # names the producer (P). The spine must walk through P instead
        # of mislabeling A eval-made, and A becomes a drv-out.
        result = "/nix/store/vvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvv-result"
        a = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-app.drv"
        p = "/nix/store/pppppppppppppppppppppppppppppppppp-app.drv.drv"
        f = "/nix/store/ffffffffffffffffffffffffffffffff-busybox.drv"
        nix = FakeNix(
            derivers={result: a, a: None, p: None, f: None},
            referrers={p: [], f: []},
            drv_info={
                p: {"inputs": [f], "outputs": [a]},
                a: {"inputs": [f], "outputs": [result]},
                f: {"inputs": [], "outputs": []},
            },
            traces={a: p},
        )
        g = dyndrv.build_graph(nix, result)
        self.assertEqual([n.path for n in g.spine], [p, a, result])
        self.assertEqual(g.paper, {p, f})
        self.assertEqual(g.kinds, {a: "drv-out"})
        self.assertEqual(dyndrv.discovered(g), {})

    def test_trace_reclassifies_instantiate_as_drv_out(self):
        # A no-deriver, no-referrer drv the trace table can attribute:
        # it was a build's output, not a bare nix-instantiate.
        result = "/nix/store/vvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvvv-result"
        top = "/nix/store/ttttttttttttttttttttttttttttttttt-top.drv"
        gen = "/nix/store/ggggggggggggggggggggggggggggggggg-gen.drv"
        x = "/nix/store/xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx-x.drv"
        s = "/nix/store/ssssssssssssssssssssssssssssssssss-x.drv.drv"
        nix = FakeNix(
            derivers={result: gen, gen: top, top: None, x: None, s: None},
            referrers={top: []},
            drv_info={
                top: {"inputs": [], "outputs": [gen]},
                gen: {"inputs": [x], "outputs": [result]},
                x: {"inputs": [], "outputs": []},
                s: {"inputs": [], "outputs": []},
            },
            traces={x: s},
        )
        g = dyndrv.build_graph(nix, result)
        self.assertEqual(g.kinds, {gen: "drv-out", x: "drv-out"})

    def test_render_full(self):
        nix, top, result_drv, gcc, hello, result = self.makenix()
        g = dyndrv.build_graph(nix, result)
        out = dyndrv.render_full(g)
        self.assertIn("discovered derivations", out)
        self.assertIn("hello.o.drv  [instantiate]", out)
        self.assertIn("4 drvs: 2 eval-known drvs, 1 drv-out", out)
        self.assertIn("1 instantiated drv", out)


class BlindSpotWarningTests(unittest.TestCase):
    def _resolved_nix(self):
        top = "/nix/store/tttttttttttttttttttttttttttttttt-tree-2.3.2.drv"
        result = "/nix/store/rrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrr-tree-2.3.2"
        bash = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-bash-5.3"
        stdenv = "/nix/store/ssssssssssssssssssssssssssssssss-stdenv-linux"
        nix = FakeNix(
            derivers={result: top, top: None},
            referrers={top: []},
            drv_info={
                top: {
                    "inputs": [],
                    "srcs": [bash, stdenv],
                    "outputs": [result],
                },
            },
        )
        return nix, top, result

    def test_warns_on_resolved_top_in_full_graph(self):
        nix, _, result = self._resolved_nix()
        g = dyndrv.build_graph(nix, result)
        warn = dyndrv.blind_spot_warning(g)
        self.assertIsNotNone(warn)
        assert warn is not None
        self.assertIn("no inputDrvs (2 inputSrcs)", warn)
        self.assertIn("dyndrv trace", warn)

    def test_warns_on_resolved_top_in_spine_mode(self):
        nix, _, result = self._resolved_nix()
        nodes = dyndrv.spine(nix, result)
        warn = dyndrv.spine_blind_spot_warning(nix, nodes)
        self.assertIsNotNone(warn)
        assert warn is not None
        self.assertIn("no inputDrvs (2 inputSrcs)", warn)

    def test_no_warning_for_normal_static_drv_with_inputs(self):
        top = "/nix/store/tttttttttttttttttttttttttttttttt-app.drv"
        dep = "/nix/store/dddddddddddddddddddddddddddddddd-stdenv.drv"
        result = "/nix/store/rrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrr-app"
        nix = FakeNix(
            derivers={result: top, top: None},
            referrers={top: []},
            drv_info={
                top: {
                    "inputs": [dep],
                    "srcs": ["/nix/store/00000000000000000000000000000000-src"],
                    "outputs": [result],
                },
                dep: {"inputs": [], "srcs": [], "outputs": []},
            },
        )
        g = dyndrv.build_graph(nix, result)
        self.assertIsNone(dyndrv.blind_spot_warning(g))
        self.assertIsNone(dyndrv.spine_blind_spot_warning(nix, g.spine))

    def test_no_warning_for_leaf_with_no_srcs(self):
        top = "/nix/store/tttttttttttttttttttttttttttttttt-fetch.drv"
        result = "/nix/store/rrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrr-fetch"
        nix = FakeNix(
            derivers={result: top, top: None},
            referrers={top: []},
            drv_info={top: {"inputs": [], "srcs": [], "outputs": [result]}},
        )
        g = dyndrv.build_graph(nix, result)
        self.assertIsNone(dyndrv.blind_spot_warning(g))
        self.assertIsNone(dyndrv.spine_blind_spot_warning(nix, g.spine))

    def test_no_warning_for_dynamic_chain(self):
        top = "/nix/store/tttttttttttttttttttttttttttttttt-beer.drv.drv"
        mid = "/nix/store/mmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmm-beer.drv"
        result = "/nix/store/rrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrr-beer"
        nix = FakeNix(
            derivers={result: mid, mid: top, top: None},
            referrers={top: []},
            drv_info={
                top: {"inputs": [], "srcs": ["/nix/store/x-busybox"], "outputs": [mid]},
                mid: {"inputs": [], "srcs": ["/nix/store/x-busybox"], "outputs": [result]},
            },
        )
        g = dyndrv.build_graph(nix, result)
        self.assertIsNone(dyndrv.blind_spot_warning(g))
        self.assertIsNone(dyndrv.spine_blind_spot_warning(nix, g.spine))

    def test_json_includes_warning_only_when_present(self):
        nix, _, result = self._resolved_nix()
        g = dyndrv.build_graph(nix, result)
        warn = dyndrv.blind_spot_warning(g)
        self.assertIn("warning", dyndrv.to_json(result, g.spine, warn))
        self.assertIn("warning", dyndrv.graph_to_json(result, g, warn))
        r = dyndrv.Receipt(1, 1, 0, 0, 1, 0)
        self.assertIn("warning", dyndrv.receipt_to_json(result, r, warn))
        self.assertNotIn("warning", dyndrv.to_json(result, g.spine, None))
        self.assertNotIn("warning", dyndrv.graph_to_json(result, g, None))
        self.assertNotIn("warning", dyndrv.receipt_to_json(result, r, None))


if __name__ == "__main__":
    unittest.main()
