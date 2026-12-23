#!/usr/bin/env python3
"""dyndiff — nix-diff for Nix dynamic derivations."""

from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Annotated, Any, Callable, TextIO, TypeVar, cast
from urllib.parse import parse_qs, urlsplit

import typer

SCHEMA_VERSION = 1
_T = TypeVar("_T")
_VERSION_SPLIT_RE = re.compile(r"-(?=[0-9])")


class ColorMode(str, Enum):
    auto = "auto"
    always = "always"
    never = "never"


def use_color(mode: ColorMode, stream: TextIO | None = None) -> bool:
    """Resolve --color following no-color.org, FORCE_COLOR/CLICOLOR_FORCE, and TTY."""
    if mode is ColorMode.always:
        return True
    if mode is ColorMode.never:
        return False
    if os.environ.get("NO_COLOR"):
        return False
    force = os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE")
    if force and force != "0":
        return True
    if os.environ.get("TERM") == "dumb":
        return False
    target = sys.stdout if stream is None else stream
    return bool(getattr(target, "isatty", lambda: False)())


class _Painter:
    def __init__(self, enabled: bool = False) -> None:
        self.enabled = enabled

    def __call__(
        self,
        text: str,
        *,
        fg: str | None = None,
        bold: bool = False,
        dim: bool = False,
    ) -> str:
        if not self.enabled:
            return text
        return typer.style(text, fg=fg, bold=bold, dim=dim)


class DyndiffError(Exception):
    """Not a RuntimeError: typer.Exit subclasses RuntimeError."""


class NixStore:
    """Thin wrapper around the Nix CLI and local build-log directory."""

    def _run_nix(self, *args: str) -> str:
        cmd: list[str] = ["nix", *args]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise DyndiffError(f"{' '.join(cmd)} failed:\n{proc.stderr.strip()}")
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
                "output_name": e["key"]["outputName"],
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
            raise DyndiffError(f"{' '.join(cmd)} failed (exit {proc.returncode})")
        lines = proc.stdout.strip().splitlines()
        if not lines:
            raise DyndiffError(f"{' '.join(cmd)}: no output path")
        return lines[-1]

    def _store_root(self) -> str:
        remote = os.environ.get("NIX_REMOTE", "")
        if remote:
            roots = parse_qs(urlsplit(remote).query).get("root")
            if roots:
                return roots[0].rstrip("/")
        return ""

    def path_exists(self, store_path: str) -> bool:
        return os.path.exists(self._store_root() + store_path)

    def _query_drv_chunk(
        self, chunk: list[str], out: dict[str, dict[str, Any]]
    ) -> None:
        try:
            raw = cast(
                dict[str, Any],
                json.loads(self._run_nix("derivation", "show", *chunk)),
            )
        except DyndiffError as err:
            if "is not valid" not in str(err):
                raise
            if len(chunk) == 1:
                return
            mid = len(chunk) // 2
            self._query_drv_chunk(chunk[:mid], out)
            self._query_drv_chunk(chunk[mid:], out)
            return
        for key, drv in raw.get("derivations", {}).items():
            out["/nix/store/" + key] = drv

    def drv_details(self, drvs: list[str]) -> dict[str, dict[str, Any]]:
        """Batched `nix derivation show` for existing drvs in the store.
        Missing/GC'd drvs are omitted rather than failing the whole query."""
        existing = [d for d in dict.fromkeys(drvs) if self.path_exists(d)]
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(existing), 100):
            self._query_drv_chunk(existing[i : i + 100], out)
        return out

    def build_log(self, drv: str) -> bool:
        """A build log is only written by a local build — the sole provenance
        signal Nix records. Flight-recorder semantics: substituted-then-rebuilt
        counts as built."""
        root = self._store_root() + "/nix/var/log/nix/drvs"
        name = drv.rsplit("/", 1)[-1]
        for suffix in (".bz2", ".xz", ".gz", ""):
            if os.path.exists(f"{root}/{name[:2]}/{name[2:]}{suffix}"):
                return True
        return False


@dataclass
class TraceCounts:
    drvs: int
    outputs: int


@dataclass
class TraceReceipt:
    drvs: int
    outputs: int
    built: int
    substituted: int


@dataclass(frozen=True)
class OutputEntry:
    out: str
    drv: str
    output_name: str = ""


@dataclass(frozen=True)
class EarlyCutoff:
    out: str
    drv_a: str
    drv_b: str
    output_name: str = ""


@dataclass
class TraceDiff:
    carried: int
    added: list[OutputEntry]
    removed: list[OutputEntry]
    early_cutoff: list[EarlyCutoff] = field(default_factory=list)


def trace_counts(entries: list[dict[str, str]]) -> TraceCounts:
    """Pure counts for a saved trace closure (portable across machines)."""
    return TraceCounts(
        drvs=len({e["drv"] for e in entries}),
        outputs=len({e["out"] for e in entries}),
    )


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


def _group_drvs_by_out(
    entries: list[dict[str, str]],
) -> dict[str, set[tuple[str, str]]]:
    by_out: dict[str, set[tuple[str, str]]] = {}
    for e in entries:
        by_out.setdefault(e["out"], set()).add(
            (e["drv"], e.get("output_name", ""))
        )
    return by_out


def _display_output_name(out: str, output_name: str) -> str:
    name = store_name(out)
    if output_name and output_name != "out" and output_name not in name:
        return f"{name}^{output_name}"
    return name


def _format_diff_meta(out: str, drv_ref: str) -> str:
    h, _ = store_parts(out)
    return f"{drv_ref} → {h}…" if h else drv_ref


def diff_traces(a: list[dict[str, str]], b: list[dict[str, str]]) -> TraceDiff:
    """Compare two trace closures by output identity:
    - carried: identical output and no new drv ran for it (cache hit)
    - early_cutoff: identical CA output produced by a new drv (rebuilt, cutoff)
    - added / removed: OutputEntry items present on only one side."""
    a_outs = _group_drvs_by_out(a)
    b_outs = _group_drvs_by_out(b)

    carried = 0
    early_cutoff: list[EarlyCutoff] = []
    for out in sorted(a_outs.keys() & b_outs.keys()):
        sa = {drv for drv, _ in a_outs[out]}
        sb_map: dict[str, str] = {}
        for drv, oname in sorted(b_outs[out]):
            sb_map.setdefault(drv, oname)
        sb = set(sb_map)
        new_drvs = sorted(sb - sa)
        if not new_drvs:
            carried += 1
            continue
        old_drvs = sorted(sa - sb) or sorted(sa)
        for idx, drv_b in enumerate(new_drvs):
            drv_a = old_drvs[min(idx, len(old_drvs) - 1)]
            early_cutoff.append(
                EarlyCutoff(out, drv_a, drv_b, output_name=sb_map[drv_b])
            )

    added = [
        OutputEntry(out, drv, output_name=oname)
        for out in sorted(b_outs.keys() - a_outs.keys())
        for drv, oname in sorted(b_outs[out])
    ]
    removed = [
        OutputEntry(out, drv, output_name=oname)
        for out in sorted(a_outs.keys() - b_outs.keys())
        for drv, oname in sorted(a_outs[out])
    ]
    return TraceDiff(
        carried=carried,
        added=added,
        removed=removed,
        early_cutoff=early_cutoff,
    )


def short(path: str) -> str:
    name = path.rstrip("/").rsplit("/", 1)[-1]
    if len(name) > 64:
        return name[:32] + "…" + name[-24:]
    return name


def store_parts(path: str) -> tuple[str, str]:
    """Split `/nix/store/<32-char>-<name>[/subpath]` into (hash8, name[/subpath])."""
    p = path.rstrip("/")
    if p.startswith("/nix/store/"):
        rest = p[len("/nix/store/") :]
        if len(rest) > 33 and rest[32] == "-":
            return rest[:8], rest[33:]
    return "", short(p)


def store_name(path: str) -> str:
    _, name = store_parts(path)
    return name


def split_drv_name(name: str) -> tuple[str, str, str]:
    """Split a store name into (pname, version, tail) following Nix's
    `parseDrvName` rule (first `-` followed by a digit), preserving `.drv`
    or `/subpath` tails."""
    tail = ""
    if "/" in name:
        base, rest = name.split("/", 1)
        tail = "/" + rest
    elif name.endswith(".drv"):
        base, tail = name[:-4], ".drv"
    else:
        base = name
    m = _VERSION_SPLIT_RE.search(base)
    if m and m.start() > 0:
        return base[: m.start()], base[m.start() + 1 :], tail
    return base, "", tail


def _version_pair_key(path: str) -> tuple[str, str] | None:
    pname, ver, tail = split_drv_name(store_name(path))
    return (pname, tail) if ver else None


def format_path_change(a: str, b: str) -> str:
    ha, na = store_parts(a)
    hb, nb = store_parts(b)
    if na == nb and ha and hb:
        return f"{na} ({ha}… → {hb}…)"
    pa, va, ta = split_drv_name(na)
    pb, vb, tb = split_drv_name(nb)
    if pa == pb and ta == tb and va and vb and va != vb:
        return f"{pa}{ta} ({va} → {vb})"
    return f"{na} → {nb}"


def compact_store_paths(s: str) -> str:
    """Shorten /nix/store/<32-char>- prefixes without truncating."""
    out: list[str] = []
    i = 0
    prefix = "/nix/store/"
    while True:
        idx = s.find(prefix, i)
        if idx == -1:
            out.append(s[i:])
            break
        out.append(s[i:idx])
        rest = s[idx + len(prefix) :]
        if len(rest) > 33 and rest[32] == "-":
            out.append(rest[:8] + "…-")
            i = idx + len(prefix) + 33
        else:
            out.append(prefix)
            i = idx + len(prefix)
    return "".join(out)


def _truncate(s: str, max_len: int) -> str:
    return s[: max_len - 1] + "…" if len(s) > max_len else s


def compact_value(s: str, max_len: int | None = 120) -> str:
    """Shorten /nix/store/<32-char>- prefixes, flatten newlines, and optionally
    cap length for single-line display."""
    flat = compact_store_paths(s).replace("\n", "\\n")
    return _truncate(flat, max_len) if max_len is not None else flat


def _diff_char_window(
    a: str, b: str, context: int = 20, max_len: int = 120
) -> str:
    a = a.replace("\n", "\\n")
    b = b.replace("\n", "\\n")
    prefix = len(os.path.commonprefix([a, b]))
    suffix = 0
    max_suffix = min(len(a), len(b)) - prefix
    while suffix < max_suffix and a[len(a) - 1 - suffix] == b[len(b) - 1 - suffix]:
        suffix += 1

    def _slice(s: str) -> str:
        start = max(0, prefix - context)
        end = min(len(s), len(s) - suffix + context)
        chunk = ("…" if start > 0 else "") + s[start:end] + ("…" if end < len(s) else "")
        return _truncate(chunk, max_len)

    return f"{_slice(a)} → {_slice(b)}"


def format_value_diff(a: str, b: str, max_len: int = 120, max_hunks: int = 4) -> str:
    """Format a changed env/arg value, isolating differing tokens when long or
    multiline."""
    ca = compact_store_paths(a)
    cb = compact_store_paths(b)
    if "\n" not in ca and "\n" not in cb and len(ca) <= max_len and len(cb) <= max_len:
        return f"{ca} → {cb}"

    if any(ch.isspace() for ch in ca) or any(ch.isspace() for ch in cb):
        toks_a, toks_b, joiner = ca.split(), cb.split(), " "
    elif ":" in ca or ":" in cb:
        toks_a, toks_b, joiner = ca.split(":"), cb.split(":"), ":"
    else:
        return _diff_char_window(ca, cb, max_len=max_len)

    if len(toks_a) <= 1 and len(toks_b) <= 1:
        return _diff_char_window(ca, cb, max_len=max_len)

    opcodes = difflib.SequenceMatcher(None, toks_a, toks_b).get_opcodes()
    hunks: list[str] = []
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue
        if tag == "replace":
            sa = joiner.join(toks_a[i1:i2])
            sb = joiner.join(toks_b[j1:j2])
            if len(sa) > max_len or len(sb) > max_len:
                hunks.append(_diff_char_window(sa, sb, max_len=max_len))
            else:
                hunks.append(f"{sa} → {sb}")
        elif tag == "delete":
            hunks.append(f"-{_truncate(joiner.join(toks_a[i1:i2]), max_len)}")
        elif tag == "insert":
            hunks.append(f"+{_truncate(joiner.join(toks_b[j1:j2]), max_len)}")

    if not hunks:
        return _diff_char_window(ca, cb, max_len=max_len)

    shown = hunks[:max_hunks]
    body = ", ".join(shown)
    if len(hunks) > max_hunks:
        body += f", … (+{len(hunks) - max_hunks} more)"
    lead = "… " if opcodes[0][0] == "equal" else ""
    trail = " …" if opcodes[-1][0] == "equal" else ""
    return f"{lead}{body}{trail}"


@dataclass
class InputChange:
    kind: str  # "inputSrc" | "inputDrv"
    change: str  # "changed" | "added" | "removed"
    label: str
    a: str | None = None
    b: str | None = None
    cascaded: bool = False


@dataclass
class EnvChange:
    key: str
    a: str | None
    b: str | None
    cascaded: bool = False


@dataclass
class ArgChange:
    change: str  # "changed" | "added" | "removed"
    a: str | None
    b: str | None
    cascaded: bool = False


@dataclass
class DrvWhy:
    name: str
    outputs: list[str]
    drv_a: str
    drv_b: str
    same_drv: bool = False
    missing: bool = False
    early_cutoff: bool = False
    builder: tuple[str, str] | None = None
    system: tuple[str, str] | None = None
    inputs: list[InputChange] = field(default_factory=list)
    env: list[EnvChange] = field(default_factory=list)
    args: list[ArgChange] = field(default_factory=list)

    @property
    def has_root_cause(self) -> bool:
        if self.same_drv or self.missing:
            return False
        return bool(
            self.builder
            or self.system
            or any(not ic.cascaded for ic in self.inputs)
            or any(not ec.cascaded for ec in self.env)
            or any(not ac.cascaded for ac in self.args)
        )

    @property
    def cascaded_only(self) -> bool:
        return (
            not self.same_drv
            and not self.missing
            and not self.builder
            and not self.system
            and (bool(self.inputs) or bool(self.env) or bool(self.args))
            and all(ic.cascaded for ic in self.inputs)
            and all(ec.cascaded for ec in self.env)
            and all(ac.cascaded for ac in self.args)
        )


@dataclass
class WhyReport:
    pairs: list[DrvWhy]
    unpaired_added: dict[str, str]
    unpaired_removed: dict[str, str]
    root_causes: list[tuple[str, int]]


def _pair_by_key(
    la: list[_T],
    lb: list[_T],
    key_fn: Callable[[_T], object | None],
) -> tuple[list[tuple[_T, _T]], list[_T], list[_T]]:
    b_buckets: dict[object, list[int]] = {}
    for idx, item in enumerate(lb):
        key = key_fn(item)
        if key is not None:
            b_buckets.setdefault(key, []).append(idx)
    paired: list[tuple[_T, _T]] = []
    used_a: set[int] = set()
    used_b: set[int] = set()
    for ia, item_a in enumerate(la):
        key = key_fn(item_a)
        if key is None:
            continue
        bucket = b_buckets.get(key)
        if bucket:
            ib = bucket.pop(0)
            used_a.add(ia)
            used_b.add(ib)
            paired.append((item_a, lb[ib]))
    rem_a = [item for i, item in enumerate(la) if i not in used_a]
    rem_b = [item for i, item in enumerate(lb) if i not in used_b]
    return paired, rem_a, rem_b


def _pair_store_sets(
    kind: str,
    only_a: set[str],
    only_b: set[str],
    trace_changed: set[str],
) -> list[InputChange]:
    rem_a = sorted(only_a, key=lambda p: (store_name(p), p))
    rem_b = sorted(only_b, key=lambda p: (store_name(p), p))

    matched, rem_a, rem_b = _pair_by_key(rem_a, rem_b, store_name)
    v_matched, rem_a, rem_b = _pair_by_key(rem_a, rem_b, _version_pair_key)
    matched.extend(v_matched)

    changes: list[InputChange] = [
        InputChange(
            kind=kind,
            change="changed",
            label=format_path_change(pa, pb),
            a=pa,
            b=pb,
            cascaded=(pa in trace_changed or pb in trace_changed),
        )
        for pa, pb in matched
    ]
    changes.extend(
        InputChange(
            kind=kind,
            change="removed",
            label=f"- {store_name(pa)}",
            a=pa,
            cascaded=(pa in trace_changed),
        )
        for pa in rem_a
    )
    changes.extend(
        InputChange(
            kind=kind,
            change="added",
            label=f"+ {store_name(pb)}",
            b=pb,
            cascaded=(pb in trace_changed),
        )
        for pb in rem_b
    )
    changes.sort(key=lambda ic: (store_name(ic.a or ic.b or ""), ic.change))
    return changes


def _build_input_subst(
    inputs: list[InputChange],
    rem_outs_by_drv: dict[str, list[str]],
    add_outs_by_drv: dict[str, list[str]],
    *,
    cascaded_only: bool = False,
) -> Callable[[str], str] | None:
    """Return a single-pass replacer mapping paired input store paths from A -> B."""
    mapping: dict[str, str] = {}
    for ic in inputs:
        if not (ic.a and ic.b) or (cascaded_only and not ic.cascaded):
            continue
        mapping[ic.a] = ic.b
        if ic.kind == "inputDrv":
            outs_a = rem_outs_by_drv.get(ic.a, [])
            outs_b = add_outs_by_drv.get(ic.b, [])
            matched, _, _ = _pair_by_key(outs_a, outs_b, store_name)
            for oa, ob in matched:
                mapping[oa] = ob
    if not mapping:
        return None
    pattern = re.compile(
        "|".join(re.escape(k) for k in sorted(mapping, key=len, reverse=True))
    )
    return lambda s: pattern.sub(lambda m: mapping[m.group(0)], s)


def _matches_subst(
    va: str | None, vb: str | None, subst: Callable[[str], str] | None
) -> bool:
    return subst is not None and va is not None and vb is not None and subst(va) == vb


def _diff_args(
    args_a: list[str],
    args_b: list[str],
    subst: Callable[[str], str] | None = None,
) -> list[ArgChange]:
    diffs: list[ArgChange] = []
    sm = difflib.SequenceMatcher(None, args_a, args_b)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if tag == "replace" and (i2 - i1) == (j2 - j1):
            for a_item, b_item in zip(args_a[i1:i2], args_b[j1:j2]):
                diffs.append(
                    ArgChange(
                        "changed",
                        a_item,
                        b_item,
                        cascaded=_matches_subst(a_item, b_item, subst),
                    )
                )
        elif tag == "replace":
            a_joined = " ".join(args_a[i1:i2])
            b_joined = " ".join(args_b[j1:j2])
            diffs.append(
                ArgChange(
                    "changed",
                    a_joined,
                    b_joined,
                    cascaded=_matches_subst(a_joined, b_joined, subst),
                )
            )
        elif tag == "delete":
            for a_item in args_a[i1:i2]:
                diffs.append(ArgChange("removed", a_item, None))
        elif tag == "insert":
            for b_item in args_b[j1:j2]:
                diffs.append(ArgChange("added", None, b_item))
    return diffs


def _drv_shape_key(
    drv: str, details: dict[str, dict[str, Any]]
) -> tuple[str, tuple[str, ...]]:
    """Structural signature to pair multi-instance drvs of the same name
    (e.g. a crate's build-script env-wrap vs its rustc lib build)."""
    d = details.get(drv)
    if not d:
        return ("", ())
    builder = d.get("builder", "")
    exe = builder.rsplit("/", 1)[-1] if isinstance(builder, str) else ""
    stable_args = tuple(
        a
        for a in cast(list[str], d.get("args", []))
        if "/nix/store/" not in a and not a.startswith("metadata=")
    )
    return (exe, stable_args)


def analyze_why(
    nix: NixStore,
    a_entries: list[dict[str, str]],
    b_entries: list[dict[str, str]],
    target: str | None = None,
) -> WhyReport:
    """Pair changed outputs across two traces by name, inspect their .drvs,
    and separate direct root-cause changes from cascaded rebuilds."""
    d = diff_traces(a_entries, b_entries)
    trace_changed = {
        path
        for e in (*d.added, *d.removed)
        for path in (e.out, e.drv)
    } | {drv for ec in d.early_cutoff for drv in (ec.drv_a, ec.drv_b)}

    rem_by_name: dict[str, list[tuple[str, str]]] = {}
    add_by_name: dict[str, list[tuple[str, str]]] = {}
    for e in d.removed:
        rem_by_name.setdefault(
            _display_output_name(e.out, e.output_name), []
        ).append((e.out, e.drv))
    for e in d.added:
        add_by_name.setdefault(
            _display_output_name(e.out, e.output_name), []
        ).append((e.out, e.drv))

    needle = target.lower() if target else None

    def _matches(name: str, drv: str) -> bool:
        return (
            needle is None
            or needle in name.lower()
            or needle in store_name(drv).lower()
        )

    common_names = [
        n
        for n in sorted(rem_by_name.keys() & add_by_name.keys())
        if any(_matches(n, drv) for _, drv in rem_by_name[n])
        or any(_matches(n, drv) for _, drv in add_by_name[n])
    ]
    common_set = set(common_names)

    early_cutoffs = [
        (_display_output_name(ec.out, ec.output_name), ec.out, ec.drv_a, ec.drv_b)
        for ec in d.early_cutoff
        if _matches(_display_output_name(ec.out, ec.output_name), ec.drv_a)
        or _matches(_display_output_name(ec.out, ec.output_name), ec.drv_b)
    ]

    to_fetch: list[str] = []
    for name in common_names:
        for _, drv in rem_by_name[name]:
            to_fetch.append(drv)
        for _, drv in add_by_name[name]:
            to_fetch.append(drv)
    for _, _, drv_a, drv_b in early_cutoffs:
        to_fetch.append(drv_a)
        to_fetch.append(drv_b)
    details = nix.drv_details(to_fetch)

    raw_pairs: list[tuple[str, str, str, str]] = []  # (name, out_b, drv_a, drv_b)
    unpaired_added: dict[str, str] = {}
    unpaired_removed: dict[str, str] = {}

    for name in sorted(rem_by_name.keys() | add_by_name.keys()):
        if name not in rem_by_name:
            for out_b, drv_b in add_by_name[name]:
                if _matches(name, drv_b):
                    unpaired_added[out_b] = drv_b
            continue
        if name not in add_by_name:
            for out_a, drv_a in rem_by_name[name]:
                if _matches(name, drv_a):
                    unpaired_removed[out_a] = drv_a
            continue
        if name not in common_set:
            continue

        la = list(rem_by_name[name])
        lb = list(add_by_name[name])

        # 1. Exact same .drv first (non-deterministic CA rebuilds).
        matched, la, lb = _pair_by_key(la, lb, lambda item: item[1])
        # 2. Same builder executable + non-store-path args (multi-instance names).
        if len(la) > 1 or len(lb) > 1:
            m2, la, lb = _pair_by_key(
                la, lb, lambda item: _drv_shape_key(item[1], details)
            )
            matched.extend(m2)
            # 3. Same builder executable (e.g. rustc vs env-wrap).
            m3, la, lb = _pair_by_key(
                la, lb, lambda item: _drv_shape_key(item[1], details)[0]
            )
            matched.extend(m3)

        for (_, drv_a), (out_b, drv_b) in matched:
            raw_pairs.append((name, out_b, drv_a, drv_b))

        n_pair = min(len(la), len(lb))
        for (_, drv_a), (out_b, drv_b) in zip(la[:n_pair], lb[:n_pair]):
            raw_pairs.append((name, out_b, drv_a, drv_b))
        for out_a, drv_a in la[n_pair:]:
            unpaired_removed[out_a] = drv_a
        for out_b, drv_b in lb[n_pair:]:
            unpaired_added[out_b] = drv_b

    # Deduplicate multi-output drvs (same drv_a, drv_b). If any output changed,
    # the drv is not early-cutoff overall.
    grouped: dict[tuple[str, str], tuple[str, list[str], bool]] = {}
    for name, out_b, drv_a, drv_b in raw_pairs:
        key = (drv_a, drv_b)
        if key not in grouped:
            grouped[key] = (name, [out_b], False)
        else:
            grouped[key][1].append(out_b)
    for name, out, drv_a, drv_b in early_cutoffs:
        key = (drv_a, drv_b)
        if key not in grouped:
            grouped[key] = (name, [out], True)
        else:
            grouped[key][1].append(out)

    rem_outs_by_drv: dict[str, list[str]] = {}
    add_outs_by_drv: dict[str, list[str]] = {}
    for e in d.removed:
        rem_outs_by_drv.setdefault(e.drv, []).append(e.out)
    for e in d.added:
        add_outs_by_drv.setdefault(e.drv, []).append(e.out)

    pairs: list[DrvWhy] = []
    cause_counts: Counter[str] = Counter()

    for (drv_a, drv_b), (name, outs, is_cutoff) in sorted(
        grouped.items(), key=lambda kv: (kv[1][0], kv[0])
    ):
        if drv_a == drv_b:
            pairs.append(
                DrvWhy(
                    name=name,
                    outputs=outs,
                    drv_a=drv_a,
                    drv_b=drv_b,
                    same_drv=True,
                )
            )
            cause_counts["non-deterministic (same .drv, different output)"] += 1
            continue

        sa = details.get(drv_a)
        sb = details.get(drv_b)
        if sa is None or sb is None:
            pairs.append(
                DrvWhy(
                    name=name,
                    outputs=outs,
                    drv_a=drv_a,
                    drv_b=drv_b,
                    missing=True,
                    early_cutoff=is_cutoff,
                )
            )
            continue

        item = DrvWhy(
            name=name,
            outputs=outs,
            drv_a=drv_a,
            drv_b=drv_b,
            early_cutoff=is_cutoff,
        )
        ba, bb = sa.get("builder"), sb.get("builder")
        if ba != bb and isinstance(ba, str) and isinstance(bb, str):
            item.builder = (ba, bb)
            cause_counts[f"builder: {format_path_change(ba, bb)}"] += 1

        sys_a, sys_b = sa.get("system"), sb.get("system")
        if sys_a != sys_b and isinstance(sys_a, str) and isinstance(sys_b, str):
            item.system = (sys_a, sys_b)
            cause_counts[f"system: {sys_a} → {sys_b}"] += 1

        in_a = sa.get("inputs", {})
        in_b = sb.get("inputs", {})
        srcs_a = {"/nix/store/" + s for s in in_a.get("srcs", [])}
        srcs_b = {"/nix/store/" + s for s in in_b.get("srcs", [])}
        drvs_a = {"/nix/store/" + k for k in in_a.get("drvs", {})}
        drvs_b = {"/nix/store/" + k for k in in_b.get("drvs", {})}

        item.inputs.extend(
            _pair_store_sets(
                "inputSrc", srcs_a - srcs_b, srcs_b - srcs_a, trace_changed
            )
        )
        item.inputs.extend(
            _pair_store_sets(
                "inputDrv", drvs_a - drvs_b, drvs_b - drvs_a, trace_changed
            )
        )
        for ic in item.inputs:
            if not ic.cascaded:
                cause_counts[f"{ic.kind}: {ic.label}"] += 1

        cascaded_subst = _build_input_subst(
            item.inputs, rem_outs_by_drv, add_outs_by_drv, cascaded_only=True
        )
        all_input_subst = _build_input_subst(
            item.inputs, rem_outs_by_drv, add_outs_by_drv
        )

        # Output-path env vars (out, dev, ...) are derived from other changes
        # on input-addressed drvs, never root causes themselves.
        common_output_keys = set(sa.get("outputs", {})) & set(
            sb.get("outputs", {})
        )
        env_a = cast(dict[str, str], sa.get("env", {}))
        env_b = cast(dict[str, str], sb.get("env", {}))
        for key in sorted(env_a.keys() | env_b.keys()):
            if key in common_output_keys:
                continue
            va, vb = env_a.get(key), env_b.get(key)
            if va != vb:
                cascaded = _matches_subst(va, vb, cascaded_subst)
                item.env.append(EnvChange(key, va, vb, cascaded=cascaded))
                if not cascaded and not _matches_subst(va, vb, all_input_subst):
                    cause_counts[f"env {key}"] += 1

        args_a = cast(list[str], sa.get("args", []))
        args_b = cast(list[str], sb.get("args", []))
        if args_a != args_b:
            item.args = _diff_args(args_a, args_b, subst=cascaded_subst)
            if any(
                not ac.cascaded
                and not (
                    ac.change == "changed"
                    and _matches_subst(ac.a, ac.b, all_input_subst)
                )
                for ac in item.args
            ):
                cause_counts["args"] += 1

        pairs.append(item)

    root_causes = sorted(cause_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return WhyReport(
        pairs=pairs,
        unpaired_added=unpaired_added,
        unpaired_removed=unpaired_removed,
        root_causes=root_causes,
    )


def _format_key_preview(keys: list[str], cap: int = 8) -> str:
    extra = len(keys) - cap
    suffix = f" (+{extra} more)" if extra > 0 else ""
    return ", ".join(keys[:cap]) + suffix


def _append_output_section(
    lines: list[str],
    title: str,
    rows: list[tuple[str, str]],
    fg: str,
    paint: _Painter,
    limit: int | None = None,
    note: str = "",
) -> None:
    if not rows:
        return
    lines.append("")
    heading = paint(title, fg=fg, bold=True)
    if note:
        heading += " " + paint(f"({note})", dim=True)
    lines.append(heading + paint(":", fg=fg, bold=True))
    shown = rows if limit is None else rows[:limit]
    for label, meta in shown:
        lines.append(
            "  " + paint(label, fg=fg) + "  " + paint(f"[{meta}]", dim=True)
        )
    rest = len(rows) - len(shown)
    if rest > 0:
        lines.append(paint(f"  … and {rest} more", dim=True))


def render_why(
    report: WhyReport,
    detailed: bool = False,
    limit: int | None = 10,
    color: bool = False,
    show_causes: bool | None = None,
) -> str:
    paint = _Painter(color)
    n_pairs = len(report.pairs)
    n_missing = sum(1 for p in report.pairs if p.missing)
    n_cascaded = sum(1 for p in report.pairs if p.cascaded_only)
    n_cutoff = sum(1 for p in report.pairs if p.early_cutoff)

    headline = paint(plural(n_pairs, "paired changed drv"), bold=True)
    extras: list[str] = []
    if report.unpaired_added:
        extras.append(f"{len(report.unpaired_added)} unpaired added")
    if report.unpaired_removed:
        extras.append(f"{len(report.unpaired_removed)} unpaired removed")
    if n_cutoff:
        extras.append(f"{n_cutoff} early cutoff")
    if n_missing:
        extras.append(f"{n_missing} missing from store (GC'd)")
    if n_cascaded:
        extras.append(f"{n_cascaded} cascaded-only")
    if extras:
        headline += " " + paint("(" + ", ".join(extras) + ")", dim=True)

    lines: list[str] = [headline]
    if n_pairs == 0 and not report.unpaired_added and not report.unpaired_removed:
        return "\n".join(lines)

    include_causes = not detailed if show_causes is None else show_causes
    if report.root_causes and include_causes:
        lines.append("")
        lines.append(paint("top root causes (non-cascaded):", bold=True))
        for label, count in report.root_causes[:10]:
            lines.append(
                f"  {label}  " + paint(f"({plural(count, 'drv')})", dim=True)
            )
        rest_causes = len(report.root_causes) - 10
        if rest_causes > 0:
            lines.append(paint(f"  … and {rest_causes} more", dim=True))

    shown = report.pairs if limit is None else report.pairs[:limit]
    if shown:
        lines.append("")
        lines.append(paint("changed derivations:", bold=True))
    for p in shown:
        header = paint(
            f"{p.name}:", bold=not p.cascaded_only, dim=p.cascaded_only
        )
        if p.early_cutoff:
            header += " " + paint(
                "[early cutoff: rebuilt, identical output]", fg=typer.colors.YELLOW
            )
        lines.append("  " + header)
        if p.same_drv:
            lines.append(
                "    "
                + paint(
                    f"non-deterministic: same drv {short(p.drv_a)} produced different output",
                    fg=typer.colors.YELLOW,
                    bold=True,
                )
            )
            continue
        if p.missing:
            lines.append(paint("    derivation missing from store (GC'd)", dim=True))
            continue
        if p.builder:
            lines.append(
                "    "
                + paint("builder:", fg=typer.colors.CYAN)
                + f" {format_path_change(p.builder[0], p.builder[1])}"
            )
        if p.system:
            lines.append(
                "    "
                + paint("system:", fg=typer.colors.CYAN)
                + f" {p.system[0]} → {p.system[1]}"
            )
        for ic in p.inputs:
            tag = " (cascaded)" if ic.cascaded else ""
            raw = f"{ic.kind}{tag}: {ic.label}"
            if ic.cascaded:
                lines.append("    " + paint(raw, dim=True))
            else:
                fg = {
                    "added": typer.colors.GREEN,
                    "removed": typer.colors.RED,
                    "changed": typer.colors.YELLOW,
                }.get(ic.change)
                lines.append("    " + paint(raw, fg=fg))
        if p.env:
            if detailed:
                for ec in p.env:
                    if ec.a is None:
                        lines.append(
                            "    "
                            + paint(
                                f"env +{ec.key}={compact_value(ec.b or '')}",
                                fg=typer.colors.GREEN,
                            )
                        )
                    elif ec.b is None:
                        lines.append(
                            "    "
                            + paint(
                                f"env -{ec.key}={compact_value(ec.a)}",
                                fg=typer.colors.RED,
                            )
                        )
                    elif ec.cascaded:
                        lines.append(
                            "    "
                            + paint(
                                f"env {ec.key} (cascaded): {format_value_diff(ec.a, ec.b)}",
                                dim=True,
                            )
                        )
                    else:
                        lines.append(
                            "    "
                            + paint(f"env {ec.key}:", fg=typer.colors.CYAN)
                            + f" {format_value_diff(ec.a, ec.b)}"
                        )
            else:
                direct_env = [ec.key for ec in p.env if not ec.cascaded]
                casc_env = [ec.key for ec in p.env if ec.cascaded]
                if direct_env:
                    lines.append(
                        "    "
                        + paint("env:", fg=typer.colors.CYAN)
                        + f" {_format_key_preview(direct_env)}"
                    )
                if casc_env:
                    lines.append(
                        "    "
                        + paint(
                            f"env (cascaded): {_format_key_preview(casc_env)}",
                            dim=True,
                        )
                    )
        if p.args:
            if detailed:
                for ac in p.args:
                    if ac.change == "changed" and ac.cascaded:
                        lines.append(
                            "    "
                            + paint(
                                f"arg (cascaded): {format_value_diff(ac.a or '', ac.b or '')}",
                                dim=True,
                            )
                        )
                    elif ac.change == "changed":
                        lines.append(
                            "    "
                            + paint("arg:", fg=typer.colors.CYAN)
                            + f" {format_value_diff(ac.a or '', ac.b or '')}"
                        )
                    elif ac.change == "removed":
                        lines.append(
                            "    "
                            + paint(
                                f"arg -: {compact_value(ac.a or '')}",
                                fg=typer.colors.RED,
                            )
                        )
                    else:
                        lines.append(
                            "    "
                            + paint(
                                f"arg +: {compact_value(ac.b or '')}",
                                fg=typer.colors.GREEN,
                            )
                        )
            else:
                n_direct = sum(1 for ac in p.args if not ac.cascaded)
                n_casc = len(p.args) - n_direct
                if n_direct == 0:
                    lines.append(
                        "    "
                        + paint(
                            f"args (cascaded): {plural(n_casc, 'diff')}",
                            dim=True,
                        )
                    )
                else:
                    note = f" ({n_casc} cascaded)" if n_casc else ""
                    lines.append(
                        "    "
                        + paint("args:", fg=typer.colors.CYAN)
                        + f" {plural(n_direct, 'diff')}{note}"
                    )

    rest = len(report.pairs) - len(shown)
    if rest > 0:
        lines.append(
            paint(f"  … and {rest} more (pass a name filter or --all)", dim=True)
        )
    for title, mapping, fg in (
        ("unpaired added", report.unpaired_added, typer.colors.GREEN),
        ("unpaired removed", report.unpaired_removed, typer.colors.RED),
    ):
        _append_output_section(
            lines,
            title,
            sorted(
                (store_name(out), _format_diff_meta(out, compact_store_paths(drv)))
                for out, drv in mapping.items()
            ),
            fg,
            paint,
            limit=limit,
        )
    if not detailed and any(p.env or p.args for p in shown):
        lines.append("")
        lines.append(
            paint(
                "hint: pass a name filter or -v/--verbose for full env/arg diffs",
                dim=True,
            )
        )
    return "\n".join(lines)


def why_to_json(report: WhyReport) -> dict[str, object]:
    return {
        "root_causes": [
            {"cause": label, "count": count}
            for label, count in report.root_causes
        ],
        "pairs": [
            {
                "name": p.name,
                "outputs": p.outputs,
                "drv_a": p.drv_a,
                "drv_b": p.drv_b,
                "same_drv": p.same_drv,
                "missing": p.missing,
                "early_cutoff": p.early_cutoff,
                "cascaded_only": p.cascaded_only,
                "builder": list(p.builder) if p.builder else None,
                "system": list(p.system) if p.system else None,
                "inputs": [vars(ic) for ic in p.inputs],
                "env": [vars(ec) for ec in p.env],
                "args": [vars(ac) for ac in p.args],
            }
            for p in report.pairs
        ],
        "unpaired_added": [
            {"out": out, "drv": drv}
            for out, drv in sorted(report.unpaired_added.items())
        ],
        "unpaired_removed": [
            {"out": out, "drv": drv}
            for out, drv in sorted(report.unpaired_removed.items())
        ],
    }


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


def render_trace_receipt(r: TraceReceipt, color: bool = False) -> str:
    paint = _Painter(color)
    return (
        paint(f"{plural(r.drvs, 'drv')} → {plural(r.outputs, 'output')}", bold=True)
        + " — "
        + paint(
            f"{r.built} built locally",
            fg=typer.colors.YELLOW if r.built else None,
            dim=not r.built,
        )
        + ", "
        + paint(
            f"{r.substituted} substituted",
            fg=typer.colors.GREEN if r.substituted else None,
            dim=not r.substituted,
        )
    )


def trace_to_json(
    installable: str,
    result: str | None,
    entries: list[dict[str, str]],
    r: TraceReceipt,
    warning: str | None = None,
) -> dict[str, object]:
    out: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "installable": installable,
    }
    if result is not None:
        out["result"] = result
    out["entries"] = entries
    out["receipt"] = vars(r)
    if warning:
        out["warning"] = warning
    return out


def load_trace_entries(path: str) -> list[dict[str, str]]:
    """Load and validate entries from a saved `dyndiff trace --json` file."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as err:
        raise DyndiffError(f"not a trace file ({path}): {err}") from err

    if not isinstance(data, dict):
        raise DyndiffError(f"not a trace file ({path}): expected JSON object")

    if "schema_version" in data:
        ver = data["schema_version"]
        if isinstance(ver, bool) or not isinstance(ver, int):
            raise DyndiffError(
                f"not a trace file ({path}): invalid schema_version {ver!r}"
            )
        if ver < 1 or ver > SCHEMA_VERSION:
            raise DyndiffError(
                f"unsupported trace schema_version {ver} in {path} "
                f"(supported: 1..{SCHEMA_VERSION})"
            )

    entries = data.get("entries")
    if not isinstance(entries, list):
        raise DyndiffError(f"not a trace file ({path}): missing 'entries' list")

    for idx, entry in enumerate(entries):
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("drv"), str)
            or not isinstance(entry.get("out"), str)
            or (
                "output_name" in entry
                and not isinstance(entry["output_name"], str)
            )
        ):
            raise DyndiffError(
                f"not a trace file ({path}): entries[{idx}] must have string 'drv', 'out', and optional 'output_name'"
            )
    return cast(list[dict[str, str]], entries)


def resolve_trace_entries(
    nix: NixStore, spec: str, *, build: bool = False
) -> tuple[list[dict[str, str]], str | None]:
    """Load trace entries from a saved JSON file, or query a live Nix installable."""
    if os.path.isfile(spec):
        return load_trace_entries(spec), None
    if spec.endswith(".json"):
        raise DyndiffError(f"trace file not found: {spec}")
    if build:
        nix.build_installable(spec)
    entries = nix.trace_closure(spec)
    return entries, trace_empty_warning(spec, entries)


LIST_CAP = 20


def render_trace_counts(c: TraceCounts) -> str:
    return f"{plural(c.drvs, 'drv')} → {plural(c.outputs, 'output')}"


def render_trace_diff(
    a: TraceCounts,
    b: TraceCounts,
    d: TraceDiff,
    limit: int | None = LIST_CAP,
    color: bool = False,
) -> str:
    paint = _Painter(color)
    summary = [
        paint(
            plural(len(d.added), "added output"),
            fg=typer.colors.GREEN if d.added else None,
        ),
        paint(
            plural(len(d.removed), "removed output"),
            fg=typer.colors.RED if d.removed else None,
        ),
    ]
    if d.early_cutoff:
        summary.append(
            paint(
                plural(len(d.early_cutoff), "early cutoff"),
                fg=typer.colors.YELLOW,
            )
        )
    summary.append(paint(f"{d.carried} carried over", dim=True))

    lines: list[str] = [
        paint("A:", bold=True) + " " + render_trace_counts(a),
        paint("B:", bold=True) + " " + render_trace_counts(b),
        "",
        ", ".join(summary),
    ]
    sections: list[tuple[str, str, list[tuple[str, str]], str]] = [
        (
            "added",
            "",
            sorted(
                (
                    _display_output_name(e.out, e.output_name),
                    _format_diff_meta(e.out, compact_store_paths(e.drv)),
                )
                for e in d.added
            ),
            typer.colors.GREEN,
        ),
        (
            "removed",
            "",
            sorted(
                (
                    _display_output_name(e.out, e.output_name),
                    _format_diff_meta(e.out, compact_store_paths(e.drv)),
                )
                for e in d.removed
            ),
            typer.colors.RED,
        ),
        (
            "early cutoff",
            "rebuilt, identical output",
            sorted(
                (
                    _display_output_name(ec.out, ec.output_name),
                    _format_diff_meta(
                        ec.out, format_path_change(ec.drv_a, ec.drv_b)
                    ),
                )
                for ec in d.early_cutoff
            ),
            typer.colors.YELLOW,
        ),
    ]
    for title, note, rows, fg in sections:
        _append_output_section(
            lines, title, rows, fg, paint, limit=limit, note=note
        )
    return "\n".join(lines)


def trace_diff_to_json(
    a: TraceCounts, b: TraceCounts, d: TraceDiff
) -> dict[str, object]:
    return {
        "a": vars(a),
        "b": vars(b),
        "carried": d.carried,
        "early_cutoff": [vars(ec) for ec in d.early_cutoff],
        "added": [vars(e) for e in d.added],
        "removed": [vars(e) for e in d.removed],
    }


@dataclass
class DrvAudit:
    name: str
    drv: str
    outputs: list[str]
    missing: bool = False
    builder: str = ""
    system: str = ""
    input_srcs: list[str] = field(default_factory=list)
    input_drvs: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    args: list[str] = field(default_factory=list)


@dataclass
class AuditReport:
    drvs: list[DrvAudit]
    shared_inputs: list[tuple[str, int]]


def analyze_audit(
    nix: NixStore,
    entries: list[dict[str, str]],
    target: str | None = None,
) -> AuditReport:
    """Inspect a single trace's .drvs for input counts, shared inputs
    (cache-busting blast radius), and readable single-drv detail."""
    needle = target.lower() if target else None
    by_drv: dict[str, tuple[str, list[str]]] = {}
    for e in entries:
        drv = e["drv"]
        out = e["out"]
        label = _display_output_name(out, e.get("output_name", ""))
        if drv not in by_drv:
            by_drv[drv] = (label, [out])
        elif out not in by_drv[drv][1]:
            by_drv[drv][1].append(out)

    selected = {
        drv: info
        for drv, info in by_drv.items()
        if needle is None
        or needle in info[0].lower()
        or needle in store_name(drv).lower()
    }
    details = nix.drv_details(list(selected))

    drvs: list[DrvAudit] = []
    shared_counts: Counter[str] = Counter()
    for drv, (name, outs) in selected.items():
        spec = details.get(drv)
        if spec is None:
            drvs.append(DrvAudit(name=name, drv=drv, outputs=outs, missing=True))
            continue
        inputs = spec.get("inputs", {})
        srcs = sorted(
            ("/nix/store/" + s for s in inputs.get("srcs", [])),
            key=lambda p: (store_name(p), p),
        )
        idrv = sorted(
            ("/nix/store/" + k for k in inputs.get("drvs", {})),
            key=lambda p: (store_name(p), p),
        )
        for in_name in {store_name(p) for p in (*srcs, *idrv)}:
            shared_counts[in_name] += 1
        drvs.append(
            DrvAudit(
                name=name,
                drv=drv,
                outputs=outs,
                builder=spec.get("builder", ""),
                system=spec.get("system", ""),
                input_srcs=srcs,
                input_drvs=idrv,
                env=dict(cast(dict[str, str], spec.get("env", {}))),
                args=list(cast(list[str], spec.get("args", []))),
            )
        )

    drvs.sort(
        key=lambda d: (
            d.missing,
            -(len(d.input_srcs) + len(d.input_drvs)),
            d.name,
            d.drv,
        )
    )
    n_present = sum(1 for d in drvs if not d.missing)
    shared_inputs = (
        sorted(
            ((k, c) for k, c in shared_counts.items() if c >= 2),
            key=lambda kv: (-kv[1], kv[0]),
        )
        if n_present >= 2
        else []
    )
    return AuditReport(drvs=drvs, shared_inputs=shared_inputs)


def _format_store_item(path: str) -> str:
    h, name = store_parts(path)
    return f"{name} ({h}…)" if h else name


def render_audit(
    report: AuditReport,
    detailed: bool = False,
    limit: int | None = 10,
    color: bool = False,
    full_env: bool = False,
) -> str:
    paint = _Painter(color)
    n_total = len(report.drvs)
    present = [d for d in report.drvs if not d.missing]
    n_missing = n_total - len(present)

    headline = paint(plural(n_total, "drv"), bold=True)
    extras: list[str] = []
    if present:
        src_counts = [len(d.input_srcs) for d in present]
        if len(present) == 1:
            extras.append(f"{plural(src_counts[0], 'inputSrc')}")
        else:
            avg = sum(src_counts) / len(src_counts)
            extras.append(f"avg {avg:.1f} inputSrcs, max {max(src_counts)}")
    if n_missing:
        extras.append(f"{n_missing} missing from store (GC'd)")
    if extras:
        headline += " " + paint("(" + ", ".join(extras) + ")", dim=True)

    lines: list[str] = [headline]
    if not report.drvs:
        return "\n".join(lines)

    shown = report.drvs if limit is None else report.drvs[:limit]
    if detailed:
        env_cap = None if full_env else 120
        truncated_env = False
        for d in shown:
            lines.append("")
            lines.append(paint(f"{d.name}:", bold=True))
            lines.append(
                "  " + paint("drv:", fg=typer.colors.CYAN) + f" {compact_store_paths(d.drv)}"
            )
            if d.missing:
                lines.append(paint("  derivation missing from store (GC'd)", dim=True))
                continue
            if d.builder:
                lines.append(
                    "  "
                    + paint("builder:", fg=typer.colors.CYAN)
                    + f" {compact_store_paths(d.builder)}"
                )
            if d.system:
                lines.append(
                    "  " + paint("system:", fg=typer.colors.CYAN) + f" {d.system}"
                )
            for title, paths in (
                ("inputSrcs", d.input_srcs),
                ("inputDrvs", d.input_drvs),
            ):
                if not paths:
                    continue
                lines.append(
                    "  " + paint(f"{title} ({len(paths)}):", fg=typer.colors.CYAN)
                )
                for p in paths:
                    lines.append(f"    {_format_store_item(p)}")
            if d.args:
                lines.append(
                    "  " + paint(f"args ({len(d.args)}):", fg=typer.colors.CYAN)
                )
                for a in d.args:
                    lines.append(f"    {compact_store_paths(a)}")
            if d.env:
                lines.append(
                    "  " + paint(f"env ({len(d.env)}):", fg=typer.colors.CYAN)
                )
                for k in sorted(d.env):
                    flat = compact_value(d.env[k], max_len=None)
                    if env_cap is not None and len(flat) > env_cap:
                        truncated_env = True
                        flat = _truncate(flat, env_cap)
                    lines.append(f"    {k}={flat}")
        rest = len(report.drvs) - len(shown)
        if rest > 0:
            lines.append("")
            lines.append(paint(f"… and {rest} more (pass --all)", dim=True))
        if truncated_env:
            lines.append("")
            lines.append(
                paint("hint: pass --all to show full env values", dim=True)
            )
        return "\n".join(lines)

    lines.append("")
    lines.append(paint("heaviest drvs by inputs:", bold=True))
    for d in shown:
        if d.missing:
            lines.append(
                f"  {d.name}  " + paint("(missing from store)", dim=True)
            )
            continue
        exe = d.builder.rsplit("/", 1)[-1] if d.builder else ""
        exe_tag = f"  ({exe})" if exe else ""
        counts = f"{plural(len(d.input_srcs), 'inputSrc')}, {plural(len(d.input_drvs), 'inputDrv')}"
        lines.append(
            f"  {paint(d.name, bold=True)}  {counts}" + paint(exe_tag, dim=True)
        )
    rest_drvs = len(report.drvs) - len(shown)
    if rest_drvs > 0:
        lines.append(
            paint(f"  … and {rest_drvs} more (pass a name filter or --all)", dim=True)
        )

    if report.shared_inputs:
        lines.append("")
        lines.append(
            paint("most shared inputs (cache-busting blast radius):", bold=True)
        )
        shown_shared = (
            report.shared_inputs if limit is None else report.shared_inputs[:limit]
        )
        for name, count in shown_shared:
            ratio = paint(f"({count}/{len(present)} drvs)", dim=True)
            lines.append(f"  {name}  {ratio}")
        rest_shared = len(report.shared_inputs) - len(shown_shared)
        if rest_shared > 0:
            lines.append(
                paint(f"  … and {rest_shared} more (pass --all)", dim=True)
            )

    lines.append("")
    lines.append(
        paint(
            "hint: pass a name filter or -v/--verbose to inspect individual .drvs",
            dim=True,
        )
    )
    return "\n".join(lines)


def audit_to_json(report: AuditReport) -> dict[str, object]:
    return {
        "drvs": [vars(d) for d in report.drvs],
        "shared_inputs": [
            {"name": name, "count": count}
            for name, count in report.shared_inputs
        ],
    }


app = typer.Typer(add_completion=False)

JsonOpt = Annotated[bool, typer.Option("--json", help="machine-readable output")]
ShowAllOpt = Annotated[
    bool, typer.Option("--all", help="list all entries without truncation")
]
VerboseOpt = Annotated[
    bool,
    typer.Option(
        "-v", "--verbose", help="expand detailed derivation fields"
    ),
]
ExitCodeOpt = Annotated[
    bool,
    typer.Option(
        "--exit-code",
        help="exit 1 if differences exist, 0 if identical, 2 on error",
    ),
]
QuietOpt = Annotated[
    bool, typer.Option("-q", "--quiet", help="suppress normal output")
]
ColorOpt = Annotated[
    ColorMode,
    typer.Option("--color", help="when to colorize output (auto, always, never)"),
]
BuildOpt = Annotated[
    bool,
    typer.Option(
        "--build",
        help="build live installable arguments before querying build-trace",
    ),
]
TraceArgA = Annotated[
    str, typer.Argument(help="earlier trace JSON file or Nix installable")
]
TraceArgB = Annotated[
    str, typer.Argument(help="later trace JSON file or Nix installable")
]


@contextmanager
def _cli_errors(
    error_code: int = 1, color_mode: ColorMode = ColorMode.auto
) -> Generator[None]:
    try:
        yield
    except DyndiffError as err:
        styled = use_color(color_mode, sys.stderr)
        typer.secho(
            f"error: {err}",
            fg=typer.colors.RED if styled else None,
            err=True,
            color=styled,
        )
        raise typer.Exit(error_code)


def _warn(msg: str | None, color_mode: ColorMode) -> None:
    if not msg:
        return
    styled = use_color(color_mode, sys.stderr)
    typer.secho(
        f"warning: {msg}",
        fg=typer.colors.YELLOW if styled else None,
        err=True,
        color=styled,
    )


def _resolve_pair(
    nix: NixStore,
    a: str,
    b: str,
    *,
    build: bool,
    quiet: bool,
    as_json: bool,
    color_mode: ColorMode,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    entries_a, warn_a = resolve_trace_entries(nix, a, build=build)
    entries_b, warn_b = resolve_trace_entries(nix, b, build=build)
    if not quiet and not as_json:
        _warn(warn_a, color_mode)
        _warn(warn_b, color_mode)
    return entries_a, entries_b


def _emit_diff(
    render: Callable[[], str],
    *,
    has_diff: bool,
    quiet: bool,
    exit_code: bool,
    styled: bool,
) -> None:
    if not quiet:
        typer.echo(render(), color=styled)
    if exit_code and has_diff:
        raise typer.Exit(1)


@app.callback()
def callback():
    """Build-trace receipts and incremental diffs for dynamic Nix builds."""


@app.command()
def trace(
    installable: Annotated[
        str, typer.Argument(help="installable of a dynamic/CA build")
    ],
    as_json: JsonOpt = False,
    output: Annotated[
        str | None,
        typer.Option(
            "-o",
            "--output",
            help="write trace JSON to FILE while still printing the receipt",
        ),
    ] = None,
    no_build: Annotated[
        bool,
        typer.Option(
            "--no-build",
            help="skip `nix build` and query existing build-trace entries directly",
        ),
    ] = False,
    color: ColorOpt = ColorMode.auto,
):
    """Receipt for a dynamic build's realized graph, read from Nix's
    build-trace table. Save with `-o <file>` or `--json` to diff later."""
    nix = NixStore()
    with _cli_errors(color_mode=color):
        result = None if no_build else nix.build_installable(installable)
        entries = nix.trace_closure(installable)
        r = trace_receipt(nix, entries)
        warn = trace_empty_warning(installable, entries)
        payload = (
            json.dumps(
                trace_to_json(installable, result, entries, r, warn), indent=2
            )
            if (as_json or output is not None)
            else None
        )
        if output is not None and payload is not None:
            try:
                with open(output, "w") as f:
                    f.write(payload + "\n")
            except OSError as err:
                raise DyndiffError(
                    f"cannot write trace file ({output}): {err}"
                ) from err
        if as_json and payload is not None:
            typer.echo(payload, color=False)
        else:
            styled = use_color(color)
            typer.echo(render_trace_receipt(r, color=styled), color=styled)
            _warn(warn, color)


@app.command()
def diff(
    a: TraceArgA,
    b: TraceArgB,
    as_json: JsonOpt = False,
    show_all: ShowAllOpt = False,
    limit: Annotated[
        int,
        typer.Option("--limit", min=0, help="max added/removed outputs to list"),
    ] = LIST_CAP,
    build: BuildOpt = False,
    exit_code: ExitCodeOpt = False,
    quiet: QuietOpt = False,
    color: ColorOpt = ColorMode.auto,
):
    """What re-ran between two dynamic builds (saved trace JSONs or live
    installables): carried = identical artifact (cache hit for B)."""
    nix = NixStore()
    with _cli_errors(error_code=2 if exit_code else 1, color_mode=color):
        entries_a, entries_b = _resolve_pair(
            nix,
            a,
            b,
            build=build,
            quiet=quiet,
            as_json=as_json,
            color_mode=color,
        )
        ca = trace_counts(entries_a)
        cb = trace_counts(entries_b)
        d = diff_traces(entries_a, entries_b)
        styled = False if as_json else use_color(color)
        _emit_diff(
            lambda: (
                json.dumps(trace_diff_to_json(ca, cb, d), indent=2)
                if as_json
                else render_trace_diff(
                    ca, cb, d, limit=None if show_all else limit, color=styled
                )
            ),
            has_diff=bool(d.added or d.removed or d.early_cutoff),
            quiet=quiet,
            exit_code=exit_code,
            styled=styled,
        )


@app.command()
def why(
    a: TraceArgA,
    b: TraceArgB,
    target: Annotated[
        str | None,
        typer.Argument(
            help="optional substring filter on output/drv name for detailed diffs"
        ),
    ] = None,
    as_json: JsonOpt = False,
    show_all: ShowAllOpt = False,
    verbose: VerboseOpt = False,
    limit: Annotated[
        int,
        typer.Option(
            "--limit",
            min=0,
            help="max changed derivations to list when no filter is given",
        ),
    ] = 10,
    build: BuildOpt = False,
    exit_code: ExitCodeOpt = False,
    quiet: QuietOpt = False,
    color: ColorOpt = ColorMode.auto,
):
    """Explain why derivations rebuilt between two traces (saved JSONs or live
    installables) by pairing changed outputs and diffing their .drvs (`nix-diff`
    for dynamic builds)."""
    nix = NixStore()
    with _cli_errors(error_code=2 if exit_code else 1, color_mode=color):
        entries_a, entries_b = _resolve_pair(
            nix,
            a,
            b,
            build=build,
            quiet=quiet,
            as_json=as_json,
            color_mode=color,
        )
        report = analyze_why(nix, entries_a, entries_b, target=target)
        has_diff = bool(
            report.pairs or report.unpaired_added or report.unpaired_removed
        )
        styled = False if as_json else use_color(color)
        _emit_diff(
            lambda: (
                json.dumps(why_to_json(report), indent=2)
                if as_json
                else render_why(
                    report,
                    detailed=verbose or target is not None,
                    limit=None if (show_all or target is not None) else limit,
                    color=styled,
                    show_causes=target is None,
                )
            ),
            has_diff=has_diff,
            quiet=quiet,
            exit_code=exit_code,
            styled=styled,
        )


@app.command()
def audit(
    spec: Annotated[
        str, typer.Argument(help="saved trace JSON file or Nix installable")
    ],
    target: Annotated[
        str | None,
        typer.Argument(
            help="optional substring filter on output/drv name for detailed view"
        ),
    ] = None,
    as_json: JsonOpt = False,
    show_all: ShowAllOpt = False,
    verbose: VerboseOpt = False,
    limit: Annotated[
        int,
        typer.Option(
            "--limit", min=0, help="max drvs and shared inputs to list"
        ),
    ] = 10,
    build: BuildOpt = False,
    color: ColorOpt = ColorMode.auto,
):
    """Inspect a single trace's .drvs for cache hygiene: per-drv input counts,
    inputs shared across drvs (closure leaks), and readable single-drv detail."""
    nix = NixStore()
    with _cli_errors(color_mode=color):
        entries, warn = resolve_trace_entries(nix, spec, build=build)
        if not as_json:
            _warn(warn, color)
        report = analyze_audit(nix, entries, target=target)
        styled = False if as_json else use_color(color)
        if as_json:
            typer.echo(json.dumps(audit_to_json(report), indent=2), color=False)
        else:
            typer.echo(
                render_audit(
                    report,
                    detailed=verbose or target is not None,
                    limit=None if (show_all or target is not None) else limit,
                    color=styled,
                    full_env=show_all,
                ),
                color=styled,
            )


def main():
    app()


if __name__ == "__main__":
    main()
