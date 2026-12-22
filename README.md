# dyndiff

`nix-diff` for Nix dynamic derivations.

With dynamic & content-addressed builds (`nixgg`, `dyn-drvs`, `cargo-dyndrv`, `nix-ninja`), the real build graph is submitted mid-build and doesn't exist at eval time — so `nix-diff`, `nix-tree`, and `nix why-depends` can't tell you what actually rebuilt or why a cache miss happened.

`dyndiff` reads Nix's build-trace table (`nix store build-trace info`) to give you:
1. **What ran** (`dyndiff trace`) — total derivations, outputs, and built-locally vs substituted counts.
2. **What rebuilt vs hit cache** (`dyndiff diff`) — carried-over outputs vs added/removed outputs across two builds.
3. **Why it rebuilt** (`dyndiff why`) — pairs changed outputs across two traces, diffs their `.drv`s (`builder`, `inputs`, `env`, `args`), rolls up top root causes, and separates direct changes from cascaded downstream rebuilds.

## Quickstart

```bash
# 1. Capture a build trace before your change
dyndiff trace .#my-pkg --json > before.json

# 2. Edit code / toolchain / flags and capture again
dyndiff trace .#my-pkg --json > after.json

# 3. See what rebuilt vs carried over
dyndiff diff before.json after.json

# 4. See why it rebuilt (top root causes + per-drv summary)
dyndiff why before.json after.json

# 5. Drill into one derivation for full env & arg diffs
dyndiff why before.json after.json addr2line
```

## Example output

### `dyndiff diff` (one-line C edit on OpenSSL via `nixgg`)

```text
$ dyndiff diff openssl-before.json openssl-after.json
A: 2233 drvs → 2234 outputs
B: 2233 drvs → 2234 outputs

16 added outputs, 16 removed outputs, 2218 carried over
```

### `dyndiff why` (debugging a 163-crate cache bust in `cargo-dyndrv`)

```text
$ dyndiff why before.json after.json
163 paired changed drvs

top root causes (non-cascaded):
  inputSrc: rustc-wrapper (1.98.1 → 1.97.1)  (161 drvs)
  inputSrc: gcc-wrapper-15.3.0 (z4c6k0mr… → l5qkpzsr…)  (161 drvs)
  env PATH  (160 drvs)
  env RUSTC  (160 drvs)
  builder: rustc-wrapper/bin/rustc (1.98.1 → 1.97.1)  (138 drvs)
```

Filtering to a single crate:

```text
$ dyndiff why before.json after.json addr2line
1 paired changed drv

changed derivations:
  addr2line-0.25.1:
    builder: rustc-wrapper/bin/rustc (1.98.1 → 1.97.1)
    inputSrc: gcc-wrapper-15.3.0 (z4c6k0mr… → l5qkpzsr…)
    inputSrc (cascaded): gimli-0.32.3 (zfrr06ir… → zvl7g3mw…)
    inputSrc: rustc-wrapper (1.98.1 → 1.97.1)
    env PATH: vy0xilif…-rustc-wrapper-1.98.1/bin → gf0kxr00…-rustc-wrapper-1.97.1/bin
    env RUSTC: vy0xilif…-rustc-wrapper-1.98.1/bin/rustc → gf0kxr00…-rustc-wrapper-1.97.1/bin/rustc
    arg: metadata=08a89de26789ab48 → metadata=97d50d8982f3c8a5
    arg: dependency=zfrr06ir…-gimli-0.32.3 → dependency=zvl7g3mw…-gimli-0.32.3
```

## Commands

- **`dyndiff trace <installable>`** — build and capture a build-trace receipt (`-o before.json` to save while printing).
- **`dyndiff diff <A> <B>`** — compare two traces (saved JSONs or live installables) by output identity.
- **`dyndiff why <A> <B> [target]`** — explain why derivations rebuilt, rolling up root causes vs cascaded rebuilds.
- **`dyndiff audit <trace> [target]`** — inspect a single trace's `.drv`s for input counts, shared closure leaks, and readable `.drv` detail.

See [docs/cli.md](docs/cli.md) (or `dyndiff --help`) for the full flag reference, CI exit codes, color behavior, and trace JSON schema.

## Requirements & Setup

Requires **CppNix 2.36+** with `ca-derivations`, `dynamic-derivations`, `flakes`, and `nix-command` enabled.

```bash
# Run via flake
nix run . -- --help

# Or enter dev shell (python3 + typer, pytest, just)
nix develop
just test
```
