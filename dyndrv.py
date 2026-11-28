#!/usr/bin/env python3
"""dyndrv — post-hoc introspection for dynamic-derivation build graphs.

Node marks:
  eval       — the top derivation: no deriver recorded, so presumed
               written by evaluation
  drv-out    — a derivation file written by a build as its output
  out        — a build output
  no-deriver — the walk stopped at the result itself: no deriver recorded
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


class _DrvJSON(TypedDict):
    inputs: _InputsJSON
    outputs: dict[str, dict[str, str]]


class _ShowJSON(TypedDict):
    derivations: dict[str, _DrvJSON]


@dataclass
class Node:
    path: str
    deriver: str | None  # store path of the producing .drv, None when eval-made


class NixStore:
    """Shell out to the system Nix: nix-store for deriver/referrers,
    nix for derivation show. The four public methods are the seam the
    FakeNix test double implements."""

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
        """Batched `nix derivation show`: drv -> {inputs, outputs}."""
        info: dict[str, dict[str, list[str]]] = {}
        for chunk in batched(drvs, 100):
            raw = cast(
                _ShowJSON, json.loads(self._run_nix("derivation", "show", *chunk))
            )
            for key, d in raw["derivations"].items():
                info["/nix/store/" + key] = {
                    "inputs": ["/nix/store/" + k for k in d["inputs"]["drvs"]],
                    "outputs": [
                        "/nix/store/" + o["path"]
                        for o in d["outputs"].values()
                        if o.get("path")
                    ],
                }
        return info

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
        """
        True when a build log for drv exists in the store's log dir.

        Nix records nothing else about provenance: a log is only written
        by a local build, so its presence is the evidence that a path was
        built here rather than substituted. Flight-recorder semantics —
        a path substituted once and later rebuilt counts as built.
        """
        root = "/nix/var/log/nix/drvs"
        name = drv.rsplit("/", 1)[-1]
        for suffix in (".bz2", ".xz", ".gz", ""):
            if os.path.exists(f"{root}/{name[:2]}/{name[2:]}{suffix}"):
                return True
        return False


def spine(nix: NixStore, result: str) -> list[Node]:
    """
    Walk deriver pointers from a result back to the top derivation.

    Returns nodes top-down: [eval-made top, ..., result]. A terminating
    .drv is only presumed eval-made; if other derivations reference it,
    the walk raises rather than mislabel it.
    """
    bottom_up: list[Node] = []
    cur: str | None = result
    seen: set[str] = set()
    while cur is not None:
        if cur in seen:
            raise DyndrvError(f"deriver cycle detected at {cur}")
        seen.add(cur)
        parent = nix.deriver(cur)
        bottom_up.append(Node(path=cur, deriver=parent))
        cur = parent
    top = bottom_up[-1]
    if top.path.endswith(".drv") and top.deriver is None:
        drv_refs = [r for r in nix.referrers(top.path) if r.endswith(".drv")]
        if drv_refs:
            raise DyndrvError(
                f"{short(top.path)} is referenced by {short(drv_refs[0])}: "
                + "not an eval-made top"
            )
    bottom_up.reverse()
    return bottom_up


def is_drv_out(node: Node) -> bool:
    """
    True when this node is a derivation file written by a build as its
    output, not by evaluation. These are the dynamic-derivation seams.
    """
    return node.path.endswith(".drv") and node.deriver is not None


def batched(items: list[str], size: int):
    """Yield successive size-limited chunks of items."""
    for i in range(0, len(items), size):
        yield items[i : i + size]


def input_closure(nix: NixStore, roots: list[str]) -> dict[str, dict[str, list[str]]]:
    """
    Transitive input closure of roots: drv -> {inputs, outputs}.
    """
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


def build_graph(nix: NixStore, result: str) -> Graph:
    """
    The realized graph around a result.

    The paper is everything evaluation knew: the transitive input closure
    of the eval top. Every other drv in the realized closure was
    discovered mid-build — as an output of another node (drv-out) or by
    instantiation inside a build (instantiate).
    """
    spine_nodes = spine(nix, result)
    top = spine_nodes[0].path
    if not top.endswith(".drv"):
        raise DyndrvError(
            f"no eval-made top for {short(top)}; cannot compute the paper"
        )
    spine_drvs = [n.path for n in spine_nodes if n.path.endswith(".drv")]

    closure = input_closure(nix, spine_drvs)

    # The paper is reachability from top through the complete closure.
    # Marking during the fetch walk is wrong: a co-parented drv is
    # fetched via its earliest parent, which may be off-paper, so the
    # paper parent can land in a later batch.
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

    kinds: dict[str, str] = {}
    for drv in closure:
        if drv in paper:
            continue
        kinds[drv] = "drv-out" if drv in produced_by else "instantiate"
    return Graph(spine=spine_nodes, paper=paper, kinds=kinds)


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
    """
    Compare two realized graphs by store-path identity.

    Content addressing makes path identity meaningful: a path present in
    both is the identical artifact, carried over — a cache hit for B. A
    path new in B was built or substituted fresh; a path gone from B was
    invalidated or pruned. Kinds are read from the side the drv belongs
    to, so an added drv reports B's stratum and a removed one A's.
    """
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
    """
    Mismatches between two realized graphs built from the same input.

    Empty means identical: same spine order, same paper, same kinds.
    Static Nix guarantees this by construction — evaluation is pure, so
    the graph is a function of the input. Dynamic derivations lose that
    guarantee: the graph is discovered mid-build and can be data-
    dependent (the dice chain is random by design). This is the check
    that gets it back, a posteriori.
    """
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


def short(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    if len(name) > 64:
        return name[:32] + "…" + name[-24:]
    return name


def spine_lines(nodes: list[Node]) -> list[str]:
    lines: list[str] = []
    for i, node in enumerate(nodes):
        if i == 0:
            mark = "eval" if node.path.endswith(".drv") else "no-deriver"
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
    if nodes[0].path.endswith(".drv"):
        lines.append(
            f"{len(nodes)} nodes, {plural(drv_outs, 'drv-out')}, "
            + "1 eval-made top (Nix reports no deriver for it)"
        )
    else:
        lines.append(
            f"{len(nodes)} nodes, {plural(drv_outs, 'drv-out')}; "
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
    return {"path": n.path, "deriver": n.deriver, "drv_out": is_drv_out(n)}


def to_json(result: str, nodes: list[Node]) -> dict[str, object]:
    return {"result": result, "nodes": [node_json(n) for n in nodes]}


def graph_to_json(result: str, g: Graph) -> dict[str, object]:
    return {
        "result": result,
        "spine": [node_json(n) for n in g.spine],
        "discovered": discovered(g),
        "paper": sorted(g.paper),
    }


def render_receipt(r: Receipt) -> str:
    return (
        f"{plural(r.drvs, 'drv')}: "
        + f"{plural(r.eval_known, 'eval-known drv')}, "
        + f"{plural(r.drv_out, 'drv-out')}, "
        + f"{plural(r.instantiated, 'instantiated drv')} — "
        + f"{r.built} built locally, "
        + f"{r.substituted} substituted"
    )


def receipt_to_json(result: str, r: Receipt) -> dict[str, object]:
    return {"result": result, **vars(r)}


LIST_CAP = 20


def render_diff(a: Receipt, b: Receipt, d: Diff) -> str:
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
        for drv in paths[:LIST_CAP]:
            lines.append(f"  {short(drv)}  [{entries[drv]}]")
        rest = len(paths) - LIST_CAP
        if rest > 0:
            lines.append("  … and " + plural(rest, "more"))
    return "\n".join(lines)


def diff_to_json(a: Receipt, b: Receipt, d: Diff) -> dict[str, object]:
    return {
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
    issues: list[Issue], a: Receipt, b: Receipt, d: Diff
) -> dict[str, object]:
    return {
        "identical": not issues,
        "issues": [issue_to_json(i) for i in issues],
        **diff_to_json(a, b, d),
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
    nix = NixStore()
    try:
        if full:
            g = build_graph(nix, result)
            if as_json:
                typer.echo(json.dumps(graph_to_json(result, g), indent=2))
            else:
                typer.echo(render_full(g))
        else:
            nodes = spine(nix, result)
            if as_json:
                typer.echo(json.dumps(to_json(result, nodes), indent=2))
            else:
                typer.echo(render(nodes))
    except DyndrvError as err:
        typer.secho(f"error: {err}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


@app.command()
def summary(
    result: str = typer.Argument(help="store path of a build result"),
    as_json: bool = typer.Option(False, "--json", help="machine-readable output"),
):
    """One-line receipt: N drvs, M dynamic edges, K built locally, S substituted.

    Built vs substituted is inferred from build-log presence: Nix records
    nothing else, and a log is only written by a local build. A path
    substituted once and later rebuilt counts as built.
    """
    nix = NixStore()
    try:
        r = summarize(nix, result)
        if as_json:
            typer.echo(json.dumps(receipt_to_json(result, r), indent=2))
        else:
            typer.echo(render_receipt(r))
    except DyndrvError as err:
        typer.secho(f"error: {err}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


@app.command()
def diff(
    a: str = typer.Argument(help="store path of result A (the earlier build)"),
    b: str = typer.Argument(help="store path of result B (the later build)"),
    as_json: bool = typer.Option(False, "--json", help="machine-readable output"),
):
    """What re-ran between two builds, as a receipt.

    Graphs are compared by store-path identity: a path present in both
    is the identical artifact, carried over — a cache hit for B. A path
    new in B was built or substituted fresh; a path gone from B was
    invalidated or pruned. The receipt pair gives the scale, the
    carried/added/removed line gives the work.
    """
    nix = NixStore()
    try:
        ga = build_graph(nix, a)
        gb = build_graph(nix, b)
        d = diff_graphs(ga, gb)
        ra = receipt(nix, ga)
        rb = receipt(nix, gb)
        if as_json:
            typer.echo(json.dumps(diff_to_json(ra, rb, d), indent=2))
        else:
            typer.echo(render_diff(ra, rb, d))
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

    Static Nix guarantees this by construction: evaluation is pure, so
    the graph is a function of the input. Dynamic derivations lose the
    guarantee — the graph is discovered mid-build and can be data-
    dependent (the dice chain is random by design). PASS is exit 0;
    FAIL lists the mismatches and exits 1, for CI.

    Both results must live in the same store. The claim that the two
    inputs are the same is yours to make; this checks its consequence.
    """
    nix = NixStore()
    try:
        ga = build_graph(nix, a)
        gb = build_graph(nix, b)
        issues = verify_graphs(ga, gb)
        d = diff_graphs(ga, gb)
        ra = receipt(nix, ga)
        rb = receipt(nix, gb)
        if as_json:
            typer.echo(json.dumps(verify_to_json(issues, ra, rb, d), indent=2))
        else:
            output = render_verify(issues, ra, rb, d)
            if issues:
                typer.secho(output, fg=typer.colors.RED)
            else:
                typer.secho(output, fg=typer.colors.GREEN)
    except DyndrvError as err:
        typer.secho(f"error: {err}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    if not as_json and issues:
        raise typer.Exit(1)


def main():
    app()


if __name__ == "__main__":
    main()
