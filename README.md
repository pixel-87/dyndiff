# dyndrv

Post-hoc introspection for Nix dynamic-derivation build graphs.

With dynamic derivations, evaluation only writes the top-level `.drv`; the rest of the graph is emitted or instantiated mid-build. `dyndrv` reconstructs what actually ran from the Nix store (derivers, `nix derivation show`, build logs, and `nix store build-trace info`).

## Commands

### Store-walking commands (take `/nix/store/...` result paths)

- **`dyndrv graph <result> [--full] [--json]`**  
  Walks the deriver spine from a build result back to its eval-made top, marking `.drv`s emitted by builds (`[drv-out]`).  
  With `--full`, walks the input closure and classifies every derivation against evaluation's "paper" (`eval-known`, `drv-out`, or `instantiate`).

- **`dyndrv summary <result> [--json]`**  
  Prints a one-line receipt: total derivations, breakdown by stratum (`eval-known`, `drv-out`, `instantiate`), and how many were built locally (have a build log) vs substituted.

- **`dyndrv diff <A> <B> [--json]`**  
  Compares two realized graphs by store-path identity, showing what carried over (cache hits) vs what was added or removed between build `A` and build `B`.

- **`dyndrv verify <A> <B> [--json]`**  
  Checks whether two runs of the same input discovered the same graph (spine order, paper closure, and strata kinds). Exits `0` on `PASS` and `1` on `FAIL` with the mismatches and diff (CI-ready).

> **Note on blind spots:** `graph` and `summary` warn when a result's top `.drv` has no `inputDrvs` and non-empty `inputSrcs` — the signature of resolved CA, `builder-rpc` (`nixgg` / `cargo-dyndrv`), or unlinked CA-produced derivations whose upstream graph is invisible to store walking. For `builder-rpc` builds, use `trace` / `tracediff`.

### Build-trace commands (for `builder-rpc` builds; take installables)

- **`dyndrv trace <installable> [--json]`**  
  Builds the installable, reads its build-trace closure (`nix store build-trace info`), and prints a receipt of `drvs → outputs` (built locally vs substituted). Save `--json` output to compare builds later.

- **`dyndrv tracediff <A.json> <B.json>`**  
  Diffs two saved `dyndrv trace --json` files by output identity, reporting carried-over outputs (cache hits) vs added and removed outputs.

## Usage

Requires CppNix 2.36+ with `ca-derivations`, `dynamic-derivations`, `flakes`, `nix-command`, and `recursive-nix` enabled.

```bash
# Enter dev shell (python3 + typer, pytest, just)
nix develop

# Run directly or via justfile
python3 dyndrv.py --help
just --list

# Run unit tests
just test
```
