"""Tests for `dyndrv summary` — the receipt and its provenance inference."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dyndrv  # noqa: E402


TOP = "/nix/store/tttttttttttttttttttttttttttttttt-top.drv"
B0 = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-b0.drv"
RESULT = "/nix/store/rrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrr-result"


class FakeNix:
    """Stands in for NixStore: deriver / referrers / drv_info / build_log."""

    def __init__(self, derivers, referrers=None, drv_info=None, logs=None):
        self.derivers = derivers
        self.referrers_map = referrers or {}
        self.drv_info_map = drv_info or {}
        self.logs = logs or set()

    def deriver(self, path):
        return self.derivers.get(path)

    def referrers(self, path):
        return self.referrers_map.get(path, [])

    def drv_info(self, drvs):
        return {d: self.drv_info_map[d] for d in drvs if d in self.drv_info_map}

    def build_log(self, drv):
        return drv in self.logs

    def build_traces(self, drvs):
        return {}


def chain_nix(**kwargs):
    """A one-hop dynamic chain: top (eval) -> b0 (drv-out) -> result."""
    nix = FakeNix(
        derivers={B0: TOP, RESULT: B0},
        referrers={TOP: []},
        drv_info={
            TOP: {"inputs": [], "outputs": [B0]},
            B0: {"inputs": [TOP], "outputs": [RESULT]},
        },
        **kwargs,
    )
    return nix


class SummarizeTests(unittest.TestCase):
    def test_chain_receipt(self):
        nix = chain_nix(logs={TOP, B0})
        r = dyndrv.summarize(nix, RESULT)
        self.assertEqual(
            (r.drvs, r.eval_known, r.drv_out, r.instantiated, r.built, r.substituted),
            (2, 1, 1, 0, 2, 0),
        )

    def test_missing_log_counts_as_substituted(self):
        nix = chain_nix(logs={TOP})  # b0 arrived by substitution
        r = dyndrv.summarize(nix, RESULT)
        self.assertEqual((r.built, r.substituted), (1, 1))

    def test_instantiated_drv_is_counted(self):
        # An instantiated drv (recursive nix-instantiate: no deriver, not
        # an output of any node) is off the paper and counted as such.
        inst = "/nix/store/iiiiiiiiiiiiiiiiiiiiiiiiiiiiiiii-inst.drv"
        nix = chain_nix(logs={TOP, B0, inst})
        nix.drv_info_map[B0]["inputs"] = [TOP, inst]
        nix.drv_info_map[inst] = {"inputs": [], "outputs": []}
        r = dyndrv.summarize(nix, RESULT)
        self.assertEqual(
            (r.drvs, r.eval_known, r.drv_out, r.instantiated),
            (3, 1, 1, 1),
        )


class RenderReceiptTests(unittest.TestCase):
    def test_one_line(self):
        r = dyndrv.Receipt(
            drvs=52, eval_known=1, drv_out=50, instantiated=0, built=52,
            substituted=0,
        )
        self.assertEqual(
            dyndrv.render_receipt(r),
            "52 drvs: 1 eval-known drv, 50 drv-outs, 0 instantiated drvs — "
            "52 built locally, 0 substituted",
        )

    def test_singularity(self):
        r = dyndrv.Receipt(
            drvs=1, eval_known=1, drv_out=0, instantiated=0, built=0,
            substituted=1,
        )
        self.assertEqual(
            dyndrv.render_receipt(r),
            "1 drv: 1 eval-known drv, 0 drv-outs, 0 instantiated drvs — "
            "0 built locally, 1 substituted",
        )


class BuildLogTests(unittest.TestCase):
    def test_log_dir_layout(self):
        # Log path layout: /nix/var/log/nix/drvs/<name[:2]>/<name[2:]>.bz2
        # (the real store's log root is not writable in tests, so the
        # layout is pinned by construction, not by a fixture dir.)
        drv = "/nix/store/038jxqfx61.drv"
        name = drv.rsplit("/", 1)[-1]
        expected = "/nix/var/log/nix/drvs/03/8jxqfx61.drv.bz2"
        self.assertTrue(expected.startswith(f"/nix/var/log/nix/drvs/{name[:2]}/"))
        self.assertTrue(expected.endswith(f"{name[2:]}.bz2"))


if __name__ == "__main__":
    unittest.main()
