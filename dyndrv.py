#!/usr/bin/env python3
"""dyndrv — post-hoc introspection for dynamic-derivation build graphs.

Marks: eval (eval-made top), drv-out (.drv written by a build), out
(build output), no-deriver (walk stopped at the result itself).
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from typing import TypedDict, cast

import typer


class DyndrvError(Exception):
    """Not a RuntimeError: typer.Exit subclasses RuntimeError."""


class _InputsJSON(TypedDict):
    drvs: dict[str, object]
    srcs: list[str]


class _DrvJSON(TypedDict):
    inputs: _InputsJSON
    outputs: dict[str, dict[str, str]]


class _ShowJSON(TypedDict):
    derivations: dict[str, _DrvJSON]


@dataclass
class Node:
    path: str
    deriver: str | None  # store path of the producing .drv, None when eval-made
    missing: bool = False  # True when the .drv path is not in the store (substituted/GC'd)


class NixStore:
    """The seam FakeNix implements: nix-store for deriver/referrers,
    nix for derivation show and build-trace."""

    def _run(self, *args: str) -> str:
        cmd: list[str] = ["nix-store"]
        cmd += list(args)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise DyndrvError(f"{' '.join(cmd)} failed:\n{proc.stderr.strip()}")
        return proc.stdout.strip()  # single value; _run_nix keeps JSON whole

    def _run_nix(self, *args: str) -> str:
        cmd: list[str] = ["nix"]
        cmd += list(args)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise DyndrvError(f"{' '.join(cmd)} failed:\n{proc.stderr.strip()}")
        return proc.stdout

    def drv_info(self, drvs: list[str]) -> dict[str, dict[str, list[str]]]:
        """Batched `nix derivation show`: drv -> {inputs, srcs, outputs}."""
        info: dict[str, dict[str, list[str]]] = {}
        for chunk in batched(drvs, 100):
            raw = cast(
                _ShowJSON, json.loads(self._run_nix("derivation", "show", *chunk))
            )
            for key, d in raw["derivations"].items():
                info["/nix/store/" + key] = {
                    "inputs": ["/nix/store/" + k for k in d["inputs"]["drvs"]],
                    "srcs": [
                        "/nix/store/" + s for s in d["inputs"].get("srcs", [])
                    ],
                    "outputs": [
                        "/nix/store/" + o["path"]
                        for o in d["outputs"].values()
                        if o.get("path")
                    ],
                }
        return info

    def _query_trace_chunk(
        self, chunk: list[str], producers: dict[str, str]
    ) -> None:
        try:
            raw = json.loads(
                self._run_nix(
                    "store",
                    "build-trace",
                    "info",
                    "--json",
                    *[f"{d}^*" for d in chunk],
                )
            )
        except DyndrvError as err:
            if "unbuilt derivation" not in str(err):
                raise
            if len(chunk) == 1:
                return
            mid = len(chunk) // 2
            self._query_trace_chunk(chunk[:mid], producers)
            self._query_trace_chunk(chunk[mid:], producers)
            return
        for item in raw:
            key = cast(dict, item.get("key"))
            if key:
                producers["/nix/store/" + item["value"]["outPath"]] = (
                    "/nix/store/" + key["drvPath"]
                )

    def build_traces(self, drvs: list[str]) -> dict[str, str]:
        """outPath -> producing drv, via `nix store build-trace info`
        (takes drv installables, not raw paths). Impure drvs have no
        realisation by design — the query errors instead of answering
        empty, so failing chunks bisect to isolate them without dropping
        valid siblings."""
        producers: dict[str, str] = {}
        for chunk in batched(drvs, 100):
            self._query_trace_chunk(chunk, producers)
        return producers

    def trace_closure(self, installable: str) -> list[dict[str, str]]:
        """drv -> out pairs from the build-trace closure of an
        installable. Resolution needs an evaluated installable — a
        bare store path answers opaquePath."""
        raw = json.loads(
            self._run_nix("store", "build-trace", "info", "--json", installable)
        )
        return [
            {
                "drv": "/nix/store/" + e["key"]["drvPath"],
                "out": "/nix/store/" + e["value"]["outPath"],
            }
            for e in raw
            if "key" in e
        ]

    def build_installable(self, installable: str) -> str:
        """Build an installable, streaming stderr for progress, and return its
        output path."""
        cmd = ["nix", "build", installable, "--no-link", "--print-out-paths"]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, check=False)
        if proc.returncode != 0:
            raise DyndrvError(
                f"{' '.join(cmd)} failed (exit {proc.returncode})"
            )
        lines = proc.stdout.strip().splitlines()
        if not lines:
            raise DyndrvError(f"{' '.join(cmd)}: no output path")
        return lines[-1]

    def deriver(self, path: str) -> str | None:
        out = self._run("--query", "--deriver", path)
        if out == "unknown-deriver":
            return None
        if not out:
            raise DyndrvError(f"nix-store --query --deriver {path}: no output")
        return out

    def referrers(self, path: str) -> list[str]:
        out = self._run("--query", "--referrers", path)
        return [line for line in out.splitlines() if line]

    def build_log(self, drv: str) -> bool:
        """A build log is only written by a local build — the sole
        provenance signal Nix records. Flight-recorder semantics:
        substituted-then-rebuilt counts as built."""
        root = "/nix/var/log/nix/drvs"
        remote = os.environ.get("NIX_REMOTE", "")
        if "root=" in remote:
            root = remote.split("root=", 1)[1].rstrip("/") + "/nix/var/log/nix/drvs"
        name = drv.rsplit("/", 1)[-1]
        for suffix in (".bz2", ".xz", ".gz", ""):
            if os.path.exists(f"{root}/{name[:2]}/{name[2:]}{suffix}"):
                return True
        return False


def spine(
    nix: NixStore, result: str, trace_producers: dict[str, str] | None = None
) -> list[Node]:
    """Walk deriver pointers (then trace-named producers) from a result
    back to the eval-made top, top-down. Raises if a presumed eval-made
    top is referenced by other drvs."""
    trace_producers = trace_producers or {}
    bottom_up: list[Node] = []
    cur: str | None = result
    seen: set[str] = set()
    while cur is not None:
        if cur in seen:
            raise DyndrvError(f"deriver cycle detected at {cur}")
        seen.add(cur)
        try:
            parent = nix.deriver(cur)
        except DyndrvError as err:
            if bottom_up and "is not valid" in str(err):
                bottom_up.append(Node(path=cur, deriver=None, missing=True))
                break
            raise
        if parent is None:
            parent = trace_producers.get(cur)
        bottom_up.append(Node(path=cur, deriver=parent))
        cur = parent
    top = bottom_up[-1]
    if top.path.endswith(".drv") and top.deriver is None and not top.missing:
        drv_refs = [r for r in nix.referrers(top.path) if r.endswith(".drv")]
        if drv_refs and all(
            (nix.deriver(r) or trace_producers.get(r)) is not None
            for r in drv_refs
        ):
            raise DyndrvError(
                f"{short(top.path)} is referenced only by build-emitted "
                + f"{short(drv_refs[0])}: not an eval-made top"
            )
    bottom_up.reverse()
    return bottom_up


def is_drv_out(node: Node) -> bool:
    """A .drv written by a build as its output: the dyn-drv seam."""
    return node.path.endswith(".drv") and node.deriver is not None


def batched(items: list[str], size: int):
    """Yield successive size-limited chunks of items."""
    for i in range(0, len(items), size):
        yield items[i : i + size]


def input_closure(nix: NixStore, roots: list[str]) -> dict[str, dict[str, list[str]]]:
    """Transitive input closure of roots: drv -> {inputs, outputs}."""
    closure: dict[str, dict[str, list[str]]] = {}
    queue: list[str] = list(roots)
    while True:
        batch = [d for d in dict.fromkeys(queue) if d not in closure]
        if not batch:
            break
        info = nix.drv_info(batch)
        closure.update(info)
        queue = [dep for d in batch for dep in info.get(d, {}).get("inputs", [])]
    return closure


@dataclass
class Graph:
    spine: list[Node]
    paper: set[str]
    kinds: dict[str, str]
    top_srcs: int = 0


def build_graph(nix: NixStore, result: str) -> Graph:
    """The realized graph: the paper (what evaluation knew) plus every
    drv discovered mid-build, classified drv-out or instantiate. Trace
    facts can extend the spine through producers the deriver field
    drops; the loop runs until the spine is stable."""
    trace: dict[str, str] = {}
    queried: set[str] = set()
    while True:
        spine_nodes = spine(nix, result, trace)
        top_node = spine_nodes[0]
        top = top_node.path
        if top_node.missing:
            raise DyndrvError(
                f"deriver {short(top)} is not in the store "
                + "(substituted or GC'd); cannot walk its closure"
            )
        if not top.endswith(".drv"):
            raise DyndrvError(
                f"no eval-made top for {short(top)}; cannot compute the paper"
            )
        spine_drvs = [n.path for n in spine_nodes if n.path.endswith(".drv")]

        closure = input_closure(nix, spine_drvs)

        # Reachability from top through the complete closure; marking
        # during the fetch walk would miss co-parented paper chains.
        paper: set[str] = set()
        queue: list[str] = [top]
        while queue:
            drv = queue.pop()
            if drv in paper:
                continue
            paper.add(drv)
            queue += closure.get(drv, {}).get("inputs", [])

        produced_by: dict[str, str] = {}
        for node in spine_nodes:
            if node.deriver:
                produced_by[node.path] = node.deriver
        for drv, info in closure.items():
            for out in info.get("outputs", []):
                if out not in produced_by:
                    produced_by[out] = drv

        # Query traces only where the other oracles are silent; wide IA
        # graphs have no realisations, so a full sweep buys nothing.
        worth_querying = spine_drvs + [d for d in closure if d not in paper]
        fresh = [d for d in worth_querying if d not in queried]
        queried.update(fresh)
        trace.update(nix.build_traces(fresh))
        if spine(nix, result, trace) == spine_nodes:
            break

    produced_by = {**produced_by, **trace}
    kinds: dict[str, str] = {}
    for drv in closure:
        if drv in paper:
            continue
        kinds[drv] = "drv-out" if drv in produced_by else "instantiate"
    top_srcs = len(closure.get(top, {}).get("srcs", []))
    return Graph(spine=spine_nodes, paper=paper, kinds=kinds, top_srcs=top_srcs)


def _format_blind_spot_warning(top: str, srcs: int) -> str:
    return (
        f"{short(top)} has no inputDrvs ({plural(srcs, 'inputSrc')}) "
        "and no deriver — this looks like a resolved CA, builder-rpc, "
        "or unlinked dynamic derivation whose upstream graph is "
        "invisible to store walking. For builder-rpc builds, try "
        "`dyndrv trace <installable>`."
    )


def blind_spot_warning(g: Graph) -> str | None:
    """Detect when a walk saw only a single derivation with no inputDrvs
    and non-empty inputSrcs — the signature of a resolved CA, builder-rpc,
    or unlinked CA-produced derivation whose graph is invisible to store
    walking."""
    if len(g.paper) == 1 and not g.kinds and g.top_srcs > 0:
        return _format_blind_spot_warning(g.spine[0].path, g.top_srcs)
    return None


def spine_blind_spot_warning(nix: NixStore, nodes: list[Node]) -> str | None:
    """Check whether a bare 2-node spine (eval top -> out) hides a
    resolved CA, builder-rpc, or unlinked dynamic derivation."""
    if len(nodes) != 2 or not nodes[0].path.endswith(".drv") or nodes[0].missing:
        return None
    top = nodes[0].path
    info = nix.drv_info([top]).get(top, {})
    if info.get("inputs"):
        return None
    srcs = len(info.get("srcs", []))
    if srcs == 0:
        return None
    return _format_blind_spot_warning(top, srcs)


def discovered(g: Graph) -> dict[str, str]:
    """Non-paper drvs outside the spine, with their kinds."""
    spine_set = {n.path for n in g.spine}
    return {d: k for d, k in g.kinds.items() if d not in spine_set}


@dataclass
class Receipt:
    drvs: int
    eval_known: int
    drv_out: int
    instantiated: int
    built: int
    substituted: int


def receipt(nix: NixStore, g: Graph) -> Receipt:
    """Receipt for a realized graph; shared by summary and diff."""
    drvs = g.paper | set(g.kinds)
    built = sum(1 for d in drvs if nix.build_log(d))
    return Receipt(
        drvs=len(drvs),
        eval_known=len(g.paper),
        drv_out=sum(1 for k in g.kinds.values() if k == "drv-out"),
        instantiated=sum(1 for k in g.kinds.values() if k == "instantiate"),
        built=built,
        substituted=len(drvs) - built,
    )


def summarize(nix: NixStore, result: str) -> Receipt:
    """One-line receipt for the realized graph behind a result."""
    return receipt(nix, build_graph(nix, result))


def kind_of(g: Graph, drv: str) -> str:
    """Stratum of a drv within a graph: eval-known, drv-out or instantiate."""
    if drv in g.paper:
        return "eval-known"
    return g.kinds[drv]


@dataclass
class Diff:
    carried: int
    added: dict[str, str]  # drv -> kind, read from B
    removed: dict[str, str]  # drv -> kind, read from A


def diff_graphs(a: Graph, b: Graph) -> Diff:
    """Compare by store-path identity: carried = cache hit for B,
    added = fresh work, removed = invalidated or pruned."""
    a_drvs = a.paper | set(a.kinds)
    b_drvs = b.paper | set(b.kinds)
    return Diff(
        carried=len(a_drvs & b_drvs),
        added={d: kind_of(b, d) for d in b_drvs - a_drvs},
        removed={d: kind_of(a, d) for d in a_drvs - b_drvs},
    )


@dataclass
class Issue:
    kind: str  # "spine" | "paper" | "kinds"
    length: tuple[int, int] | None = None  # spine: node counts (A, B)
    depth: int | None = None  # spine: first divergence index
    a_path: str | None = None
    b_path: str | None = None
    counts: tuple[int, int] | None = None  # paper/kinds: (only in A, only in B)


def verify_graphs(a: Graph, b: Graph) -> list[Issue]:
    """Structural mismatches between two runs of the same input: spine
    order, paper, kinds. Static Nix gets this by purity; dynamic graphs
    are discovered mid-build and can be data-dependent."""
    issues: list[Issue] = []
    a_spine = [n.path for n in a.spine]
    b_spine = [n.path for n in b.spine]
    if a_spine != b_spine:
        if len(a_spine) != len(b_spine):
            issues.append(
                Issue(kind="spine", length=(len(a_spine), len(b_spine)))
            )
        else:
            first = next(
                i for i, (x, y) in enumerate(zip(a_spine, b_spine)) if x != y
            )
            issues.append(
                Issue(
                    kind="spine",
                    depth=first,
                    a_path=a_spine[first],
                    b_path=b_spine[first],
                )
            )
    if a.paper != b.paper:
        issues.append(
            Issue(
                kind="paper",
                counts=(len(a.paper - b.paper), len(b.paper - a.paper)),
            )
        )
    if a.kinds != b.kinds:
        only_a = len({d for d, k in a.kinds.items() if b.kinds.get(d) != k})
        only_b = len({d for d, k in b.kinds.items() if a.kinds.get(d) != k})
        issues.append(Issue(kind="kinds", counts=(only_a, only_b)))
    return issues


def canonical_path(path: str) -> str:
    """Resolve external symlinks (e.g. ./result) and strip trailing slashes,
    stopping once the path is a Nix store object under /nix/store/."""
    cur = path.rstrip("/") or path
    seen: set[str] = set()
    while not cur.startswith("/nix/store/") and os.path.islink(cur):
        if cur in seen:
            break
        seen.add(cur)
        target = os.readlink(cur)
        if not os.path.isabs(target):
            target = os.path.normpath(os.path.join(os.path.dirname(cur), target))
        cur = target.rstrip("/") or target
    return cur


def short(path: str) -> str:
    name = path.rstrip("/").rsplit("/", 1)[-1]
    if len(name) > 64:
        return name[:32] + "…" + name[-24:]
    return name


def spine_lines(nodes: list[Node]) -> list[str]:
    lines: list[str] = []
    for i, node in enumerate(nodes):
        if i == 0:
            if node.missing:
                mark = "missing-drv"
            elif node.path.endswith(".drv"):
                mark = "eval"
            else:
                mark = "no-deriver"
            pad = ""
        elif is_drv_out(node):
            mark = "drv-out"
            pad = "  " * i + "└─ "
        else:
            mark = "out"
            pad = "  " * i + "└─ "
        lines.append(f"{pad}{short(node.path)}  [{mark}]")
    return lines


def render(nodes: list[Node]) -> str:
    lines = spine_lines(nodes)
    drv_outs = sum(1 for n in nodes[1:] if is_drv_out(n))
    lines.append("")
    if nodes[0].missing:
        lines.append(
            f"{plural(len(nodes), 'node')}, {plural(drv_outs, 'drv-out')}; "
            + f"deriver {short(nodes[0].path)} is not in the store "
            + "(substituted or GC'd)"
        )
    elif nodes[0].path.endswith(".drv"):
        lines.append(
            f"{plural(len(nodes), 'node')}, {plural(drv_outs, 'drv-out')}, "
            + "1 eval-made top (Nix reports no deriver for it)"
        )
    else:
        lines.append(
            f"{plural(len(nodes), 'node')}, {plural(drv_outs, 'drv-out')}; "
            + f"no deriver recorded for {short(nodes[0].path)}"
        )
    return "\n".join(lines)


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def render_full(g: Graph) -> str:
    lines = spine_lines(g.spine)
    disc = discovered(g)
    if disc:
        lines.append("")
        lines.append("discovered derivations (not on evaluation's paper):")
        for drv in sorted(disc):
            lines.append(f"  {short(drv)}  [{disc[drv]}]")
    drv_outs = sum(1 for k in g.kinds.values() if k == "drv-out")
    instantiated = sum(1 for k in g.kinds.values() if k == "instantiate")
    lines.append("")
    lines.append(
        f"{plural(len(g.paper) + len(g.kinds), 'drv')}: "
        + f"{plural(len(g.paper), 'eval-known drv')}, "
        + f"{plural(drv_outs, 'drv-out')}, "
        + plural(instantiated, "instantiated drv")
    )
    return "\n".join(lines)


def node_json(n: Node) -> dict[str, object]:
    out: dict[str, object] = {
        "path": n.path,
        "deriver": n.deriver,
        "drv_out": is_drv_out(n),
    }
    if n.missing:
        out["missing"] = True
    return out


def to_json(
    result: str, nodes: list[Node], warning: str | None = None
) -> dict[str, object]:
    out: dict[str, object] = {
        "result": result,
        "nodes": [node_json(n) for n in nodes],
    }
    if warning:
        out["warning"] = warning
    return out


def graph_to_json(
    result: str, g: Graph, warning: str | None = None
) -> dict[str, object]:
    out: dict[str, object] = {
        "result": result,
        "spine": [node_json(n) for n in g.spine],
        "discovered": discovered(g),
        "paper": sorted(g.paper),
    }
    if warning:
        out["warning"] = warning
    return out


def render_receipt(r: Receipt) -> str:
    return (
        f"{plural(r.drvs, 'drv')}: "
        + f"{plural(r.eval_known, 'eval-known drv')}, "
        + f"{plural(r.drv_out, 'drv-out')}, "
        + f"{plural(r.instantiated, 'instantiated drv')} — "
        + f"{r.built} built locally, "
        + f"{r.substituted} substituted"
    )


def receipt_to_json(
    result: str, r: Receipt, warning: str | None = None
) -> dict[str, object]:
    out: dict[str, object] = {"result": result, **vars(r)}
    if warning:
        out["warning"] = warning
    return out


LIST_CAP = 20


def render_diff(
    a: Receipt, b: Receipt, d: Diff, limit: int | None = LIST_CAP
) -> str:
    lines: list[str] = [
        "A: " + render_receipt(a),
        "B: " + render_receipt(b),
        "",
        f"{plural(len(d.added), 'added drv')}, "
        + f"{plural(len(d.removed), 'removed drv')}, "
        + f"{d.carried} carried over",
    ]
    for title, entries in (("added", d.added), ("removed", d.removed)):
        if not entries:
            continue
        lines.append("")
        lines.append(title + ":")
        paths = sorted(entries)
        shown = paths if limit is None else paths[:limit]
        for drv in shown:
            lines.append(f"  {short(drv)}  [{entries[drv]}]")
        rest = len(paths) - len(shown)
        if rest > 0:
            lines.append(f"  … and {rest} more")
    return "\n".join(lines)


def pair_blind_spot_warnings(ga: Graph, gb: Graph) -> list[str]:
    """Collect blind-spot warnings for a pair of graphs (diff / verify)."""
    wa = blind_spot_warning(ga)
    wb = blind_spot_warning(gb)
    if wa and wb and wa == wb:
        return [wa]
    out: list[str] = []
    if wa:
        out.append(f"A: {wa}")
    if wb:
        out.append(f"B: {wb}")
    return out


def diff_to_json(
    a: Receipt,
    b: Receipt,
    d: Diff,
    warnings: list[str] | None = None,
) -> dict[str, object]:
    out: dict[str, object] = {
        "a": vars(a),
        "b": vars(b),
        "carried": d.carried,
        "added": [
            {"path": path, "kind": kind} for path, kind in sorted(d.added.items())
        ],
        "removed": [
            {"path": path, "kind": kind} for path, kind in sorted(d.removed.items())
        ],
    }
    if warnings:
        out["warnings"] = warnings
    return out


def render_issue(i: Issue) -> str:
    if i.length:
        ca, cb = i.length
        return f"deriver spine differs: {ca} vs {cb} nodes"
    if i.depth is not None:
        return (
            f"deriver spine differs at depth {i.depth}: "
            + f"{short(i.a_path)} vs {short(i.b_path)}"
        )
    only_a, only_b = i.counts
    label = "paper differs" if i.kind == "paper" else "kinds differ"
    return (
        f"{label}: {plural(only_b, 'drv')} only in B, "
        + f"{plural(only_a, 'drv')} only in A"
    )


def render_verify(issues: list[Issue], a: Receipt, b: Receipt, d: Diff) -> str:
    if not issues:
        return (
            "PASS: both runs discovered the same graph — "
            + render_receipt(a)
        )
    lines = ["FAIL: the two runs discovered different graphs."]
    lines += [f"  {render_issue(i)}" for i in issues]
    lines.append("")
    return "\n".join(lines) + render_diff(a, b, d)


def issue_to_json(i: Issue) -> dict[str, object]:
    j: dict[str, object] = {"kind": i.kind}
    if i.length:
        j["length"] = list(i.length)
    if i.depth is not None:
        j["depth"] = i.depth
        j["a"] = i.a_path
        j["b"] = i.b_path
    if i.counts:
        j["only_a"], j["only_b"] = i.counts
    return j


def verify_to_json(
    issues: list[Issue],
    a: Receipt,
    b: Receipt,
    d: Diff,
    warnings: list[str] | None = None,
) -> dict[str, object]:
    return {
        "identical": not issues,
        "issues": [issue_to_json(i) for i in issues],
        **diff_to_json(a, b, d, warnings),
    }


@dataclass
class TraceReceipt:
    drvs: int
    outputs: int
    built: int
    substituted: int


@dataclass
class TraceDiff:
    carried: int
    added: dict[str, str]  # out -> drv, read from B
    removed: dict[str, str]  # out -> drv, read from A


def trace_receipt(nix: NixStore, entries: list[dict[str, str]]) -> TraceReceipt:
    """Receipt for a trace closure: every entry is a build's record of
    drv -> output, discovered mid-build by construction."""
    drvs = {e["drv"] for e in entries}
    outs = {e["out"] for e in entries}
    built = sum(1 for d in drvs if nix.build_log(d))
    return TraceReceipt(
        drvs=len(drvs),
        outputs=len(outs),
        built=built,
        substituted=len(drvs) - built,
    )


def diff_traces(a: list[dict[str, str]], b: list[dict[str, str]]) -> TraceDiff:
    """Compare two trace closures by output identity: carried = the
    identical artifact, a cache hit for B."""
    a_outs = {e["out"]: e["drv"] for e in a}
    b_outs = {e["out"]: e["drv"] for e in b}
    return TraceDiff(
        carried=len(a_outs.keys() & b_outs.keys()),
        added={o: b_outs[o] for o in b_outs.keys() - a_outs.keys()},
        removed={o: a_outs[o] for o in a_outs.keys() - b_outs.keys()},
    )


def render_trace_receipt(r: TraceReceipt) -> str:
    return (
        f"{plural(r.drvs, 'drv')} → {plural(r.outputs, 'output')} — "
        + f"{r.built} built locally, "
        + f"{r.substituted} substituted"
    )


def trace_empty_warning(
    installable: str, entries: list[dict[str, str]]
) -> str | None:
    """Warn when build-trace returns no entries (bare store path or static IA build)."""
    if entries:
        return None
    if installable.startswith("/nix/store/") and "^" not in installable:
        return (
            f"no build-trace entries for {short(installable)} — bare store "
            "paths resolve as opaquePath; pass an installable (e.g. .#pkg) "
            "or use `dyndrv summary <path>`."
        )
    return (
        f"no build-trace entries for {installable} — static/input-addressed "
        "builds do not populate Nix's build-trace table; try "
        "`dyndrv summary <result>` instead."
    )


def trace_to_json(
    installable: str,
    result: str | None,
    entries: list[dict[str, str]],
    r: TraceReceipt,
    warning: str | None = None,
) -> dict[str, object]:
    out: dict[str, object] = {"installable": installable}
    if result is not None:
        out["result"] = result
    out["entries"] = entries
    out["receipt"] = vars(r)
    if warning:
        out["warning"] = warning
    return out


def render_trace_diff(
    a: TraceReceipt, b: TraceReceipt, d: TraceDiff, limit: int | None = LIST_CAP
) -> str:
    lines: list[str] = [
        "A: " + render_trace_receipt(a),
        "B: " + render_trace_receipt(b),
        "",
        f"{plural(len(d.added), 'added output')}, "
        + f"{plural(len(d.removed), 'removed output')}, "
        + f"{d.carried} carried over",
    ]
    for title, entries in (("added", d.added), ("removed", d.removed)):
        if not entries:
            continue
        lines.append("")
        lines.append(title + ":")
        paths = sorted(entries)
        shown = paths if limit is None else paths[:limit]
        for out in shown:
            lines.append(f"  {short(out)}  [{short(entries[out])}]")
        rest = len(paths) - len(shown)
        if rest > 0:
            lines.append(f"  … and {rest} more")
    return "\n".join(lines)


def trace_diff_to_json(
    a: TraceReceipt, b: TraceReceipt, d: TraceDiff
) -> dict[str, object]:
    return {
        "a": vars(a),
        "b": vars(b),
        "carried": d.carried,
        "added": [
            {"out": out, "drv": drv} for out, drv in sorted(d.added.items())
        ],
        "removed": [
            {"out": out, "drv": drv} for out, drv in sorted(d.removed.items())
        ],
    }


app = typer.Typer(add_completion=False)


@app.callback()
def callback():
    """Post-hoc introspection for dynamic-derivation build graphs."""


@app.command()
def graph(
    result: str = typer.Argument(help="store path of a build result"),
    as_json: bool = typer.Option(False, "--json", help="machine-readable output"),
    full: bool = typer.Option(
        False,
        "--full",
        help="walk input closures and classify every drv against evaluation's paper",
    ),
):
    """Walk the deriver spine from a result to the eval-made top."""
    result = canonical_path(result)
    nix = NixStore()
    try:
        if full:
            g = build_graph(nix, result)
            warn = blind_spot_warning(g)
            if as_json:
                typer.echo(json.dumps(graph_to_json(result, g, warn), indent=2))
            else:
                typer.echo(render_full(g))
                if warn:
                    typer.secho(f"warning: {warn}", fg=typer.colors.YELLOW, err=True)
        else:
            nodes = spine(nix, result)
            warn = spine_blind_spot_warning(nix, nodes)
            if as_json:
                typer.echo(json.dumps(to_json(result, nodes, warn), indent=2))
            else:
                typer.echo(render(nodes))
                if warn:
                    typer.secho(f"warning: {warn}", fg=typer.colors.YELLOW, err=True)
    except DyndrvError as err:
        typer.secho(f"error: {err}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


@app.command()
def summary(
    result: str = typer.Argument(help="store path of a build result"),
    as_json: bool = typer.Option(False, "--json", help="machine-readable output"),
):
    """One-line receipt: N drvs, M dynamic edges, K built locally, S substituted."""
    result = canonical_path(result)
    nix = NixStore()
    try:
        g = build_graph(nix, result)
        r = receipt(nix, g)
        warn = blind_spot_warning(g)
        if as_json:
            typer.echo(json.dumps(receipt_to_json(result, r, warn), indent=2))
        else:
            typer.echo(render_receipt(r))
            if warn:
                typer.secho(f"warning: {warn}", fg=typer.colors.YELLOW, err=True)
    except DyndrvError as err:
        typer.secho(f"error: {err}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


@app.command()
def diff(
    a: str = typer.Argument(help="store path of result A (the earlier build)"),
    b: str = typer.Argument(help="store path of result B (the later build)"),
    as_json: bool = typer.Option(False, "--json", help="machine-readable output"),
    show_all: bool = typer.Option(
        False, "--all", help="list all added/removed drvs without truncation"
    ),
    limit: int = typer.Option(
        LIST_CAP, "--limit", help="max added/removed drvs to list"
    ),
):
    """What re-ran between two builds, as a receipt."""
    a = canonical_path(a)
    b = canonical_path(b)
    nix = NixStore()
    try:
        ga = build_graph(nix, a)
        gb = build_graph(nix, b)
        d = diff_graphs(ga, gb)
        ra = receipt(nix, ga)
        rb = receipt(nix, gb)
        warnings = pair_blind_spot_warnings(ga, gb)
        if as_json:
            typer.echo(json.dumps(diff_to_json(ra, rb, d, warnings), indent=2))
        else:
            typer.echo(render_diff(ra, rb, d, limit=None if show_all else limit))
            for w in warnings:
                typer.secho(f"warning: {w}", fg=typer.colors.YELLOW, err=True)
    except DyndrvError as err:
        typer.secho(f"error: {err}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


@app.command()
def verify(
    a: str = typer.Argument(help="store path of result A (first run)"),
    b: str = typer.Argument(help="store path of result B (second run)"),
    as_json: bool = typer.Option(False, "--json", help="machine-readable output"),
):
    """Did two builds of the same input discover the same graph?

    PASS is exit 0; FAIL lists the mismatches and exits 1, for CI."""
    a = canonical_path(a)
    b = canonical_path(b)
    nix = NixStore()
    try:
        ga = build_graph(nix, a)
        gb = build_graph(nix, b)
        issues = verify_graphs(ga, gb)
        d = diff_graphs(ga, gb)
        ra = receipt(nix, ga)
        rb = receipt(nix, gb)
        warnings = pair_blind_spot_warnings(ga, gb)
        if as_json:
            typer.echo(
                json.dumps(
                    verify_to_json(issues, ra, rb, d, warnings), indent=2
                )
            )
        else:
            output = render_verify(issues, ra, rb, d)
            if issues:
                typer.secho(output, fg=typer.colors.RED)
            else:
                typer.secho(output, fg=typer.colors.GREEN)
            for w in warnings:
                typer.secho(f"warning: {w}", fg=typer.colors.YELLOW, err=True)
    except DyndrvError as err:
        typer.secho(f"error: {err}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    if not as_json and issues:
        raise typer.Exit(1)


@app.command()
def trace(
    installable: str = typer.Argument(help="installable of a dynamic build"),
    as_json: bool = typer.Option(False, "--json", help="machine-readable output"),
    no_build: bool = typer.Option(
        False,
        "--no-build",
        help="skip `nix build` and query existing build-trace entries directly",
    ),
):
    """Receipt for a dynamic build's realized graph, read from the
    build-trace table. For builder-rpc builds the store records no
    inputDrvs and no deriver — the trace closure is the graph. Save
    the --json output to diff two builds later."""
    nix = NixStore()
    try:
        result = None if no_build else nix.build_installable(installable)
        entries = nix.trace_closure(installable)
        r = trace_receipt(nix, entries)
        warn = trace_empty_warning(installable, entries)
        if as_json:
            typer.echo(
                json.dumps(
                    trace_to_json(installable, result, entries, r, warn),
                    indent=2,
                )
            )
        else:
            typer.echo(render_trace_receipt(r))
            if warn:
                typer.secho(f"warning: {warn}", fg=typer.colors.YELLOW, err=True)
    except DyndrvError as err:
        typer.secho(f"error: {err}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


@app.command()
def tracediff(
    a: str = typer.Argument(help="--json output of an earlier `dyndrv trace`"),
    b: str = typer.Argument(help="--json output of a later `dyndrv trace`"),
    as_json: bool = typer.Option(False, "--json", help="machine-readable output"),
    show_all: bool = typer.Option(
        False, "--all", help="list all added/removed outputs without truncation"
    ),
    limit: int = typer.Option(
        LIST_CAP, "--limit", help="max added/removed outputs to list"
    ),
):
    """What re-ran between two dynamic builds, from saved trace
    closures: carried = the identical artifact, a cache hit for B."""
    nix = NixStore()
    try:
        with open(a) as fa, open(b) as fb:
            ja = cast(dict, json.load(fa))
            jb = cast(dict, json.load(fb))
        ra = trace_receipt(nix, ja["entries"])
        rb = trace_receipt(nix, jb["entries"])
        d = diff_traces(ja["entries"], jb["entries"])
        if as_json:
            typer.echo(json.dumps(trace_diff_to_json(ra, rb, d), indent=2))
        else:
            typer.echo(
                render_trace_diff(ra, rb, d, limit=None if show_all else limit)
            )
    except (OSError, json.JSONDecodeError, KeyError) as err:
        typer.secho(f"error: not a trace file: {err}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


def main():
    app()


if __name__ == "__main__":
    main()
