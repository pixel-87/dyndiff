#!/usr/bin/env python3
"""dyndrv — build-trace receipts and incremental diffs for dynamic Nix builds."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import typer


class DyndrvError(Exception):
    """Not a RuntimeError: typer.Exit subclasses RuntimeError."""


class NixStore:
    """Thin wrapper around the Nix CLI and local build-log directory."""

    def _run_nix(self, *args: str) -> str:
        cmd: list[str] = ["nix", *args]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise DyndrvError(f"{' '.join(cmd)} failed:\n{proc.stderr.strip()}")
        return proc.stdout

    def trace_closure(self, installable: str) -> list[dict[str, str]]:
        """drv -> out pairs from the build-trace closure of an installable.
        Resolution needs an evaluated installable — a bare store path answers
        opaquePath."""
        raw = cast(
            list[dict[str, Any]],
            json.loads(
                self._run_nix("store", "build-trace", "info", "--json", installable)
            ),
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
            raise DyndrvError(f"{' '.join(cmd)} failed (exit {proc.returncode})")
        lines = proc.stdout.strip().splitlines()
        if not lines:
            raise DyndrvError(f"{' '.join(cmd)}: no output path")
        return lines[-1]

    def build_log(self, drv: str) -> bool:
        """A build log is only written by a local build — the sole provenance
        signal Nix records. Flight-recorder semantics: substituted-then-rebuilt
        counts as built."""
        root = "/nix/var/log/nix/drvs"
        remote = os.environ.get("NIX_REMOTE", "")
        if remote:
            roots = parse_qs(urlsplit(remote).query).get("root")
            if roots:
                root = roots[0].rstrip("/") + "/nix/var/log/nix/drvs"
        name = drv.rsplit("/", 1)[-1]
        for suffix in (".bz2", ".xz", ".gz", ""):
            if os.path.exists(f"{root}/{name[:2]}/{name[2:]}{suffix}"):
                return True
        return False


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
    drv -> output."""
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
    """Compare two trace closures by output identity: carried = the identical
    artifact, a cache hit for B."""
    a_outs = {e["out"]: e["drv"] for e in a}
    b_outs = {e["out"]: e["drv"] for e in b}
    return TraceDiff(
        carried=len(a_outs.keys() & b_outs.keys()),
        added={o: b_outs[o] for o in b_outs.keys() - a_outs.keys()},
        removed={o: a_outs[o] for o in a_outs.keys() - b_outs.keys()},
    )


def short(path: str) -> str:
    name = path.rstrip("/").rsplit("/", 1)[-1]
    if len(name) > 64:
        return name[:32] + "…" + name[-24:]
    return name


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def trace_empty_warning(
    installable: str, entries: list[dict[str, str]]
) -> str | None:
    """Warn when build-trace returns no entries (bare store path or static IA build)."""
    if entries:
        return None
    if installable.startswith("/nix/store/") and "^" not in installable:
        return (
            f"no build-trace entries for {short(installable)} — bare store "
            "paths resolve as opaquePath; pass an installable (e.g. .#pkg)."
        )
    return (
        f"no build-trace entries for {installable} — static/input-addressed "
        "builds do not populate Nix's build-trace table."
    )


def render_trace_receipt(r: TraceReceipt) -> str:
    return (
        f"{plural(r.drvs, 'drv')} → {plural(r.outputs, 'output')} — "
        + f"{r.built} built locally, "
        + f"{r.substituted} substituted"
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


LIST_CAP = 20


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
    """Build-trace receipts and incremental diffs for dynamic Nix builds."""


@app.command()
def trace(
    installable: str = typer.Argument(help="installable of a dynamic/CA build"),
    as_json: bool = typer.Option(False, "--json", help="machine-readable output"),
    no_build: bool = typer.Option(
        False,
        "--no-build",
        help="skip `nix build` and query existing build-trace entries directly",
    ),
):
    """Receipt for a dynamic build's realized graph, read from Nix's
    build-trace table. Save `--json` output to diff two builds later."""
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
def diff(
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
    """What re-ran between two dynamic builds, from saved trace closures:
    carried = identical artifact (cache hit for B)."""
    nix = NixStore()
    try:
        with open(a) as fa, open(b) as fb:
            ja = cast(dict[str, Any], json.load(fa))
            jb = cast(dict[str, Any], json.load(fb))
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
