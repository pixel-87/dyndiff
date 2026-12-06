# dyndrv

Build-trace receipts and incremental diffs for dynamic & content-addressed Nix builds.

Dynamic builds (`nixgg`, `dyn-drvs`, `cargo-dyndrv`, `nix-ninja`) submit fine-grained derivations mid-build and record their realized graph in Nix's build-trace table (`nix store build-trace info`). `dyndrv` reads that table to give you fast receipts of what ran and what carried over across builds.

## Commands

- **`dyndrv trace <installable> [--json] [--no-build]`**  
  Builds the installable (streaming Nix stderr live; or skips building with `--no-build`), reads its build-trace closure, and prints a receipt of `drvs → outputs` (built locally vs substituted). Save `--json` output to diff two builds later.

- **`dyndrv diff <A.json> <B.json> [--json] [--all] [--limit N]`**  
  Compares two saved `dyndrv trace --json` closures by output identity, reporting carried-over outputs (cache hits) vs added and removed outputs.

- **`dyndrv why <A.json> <B.json> [target] [--json] [--all] [--limit N]`**  
  Explains *why* derivations rebuilt (`nix-diff` for dynamic builds): pairs changed outputs across two traces, diffs their `.drv` builders, inputs, env, and args, separates direct root causes from cascaded downstream rebuilds, and lets you pass an optional `target` substring for full env/arg diffs on a specific derivation.

## Example

```bash
dyndrv trace .#my-pkg --json > before.json
# edit a source file
dyndrv trace .#my-pkg --json > after.json
dyndrv diff before.json after.json
dyndrv why before.json after.json
dyndrv why before.json after.json my-crate
```

## Setup

Requires CppNix 2.36+ with `ca-derivations`, `dynamic-derivations`, `flakes`, and `nix-command` enabled.

```bash
# Enter dev shell (python3 + typer, pytest, just)
nix develop

# Run directly or via justfile
python3 dyndrv.py --help
just --list
```
