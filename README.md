# dyndiff

`nix-diff` for Nix dynamic derivations.

With dynamic & content-addressed builds (`nixgg`, `dyn-drvs`, `cargo-dyndrv`, `nix-ninja`), the build graph is submitted mid-build and doesn't exist at eval time — so `nix-diff`, `nix-tree`, and `nix why-depends` can't tell what actually rebuilt or why a cache miss happened.

`dyndiff` reads Nix's build-trace table (`nix store build-trace info`) to show what ran (`trace`), what rebuilt vs hit cache (`diff`), why it rebuilt (`why`), and what's leaking into per-derivation closures (`audit`).

## Requirements

**CppNix 2.36+** with `ca-derivations`, `dynamic-derivations`, `flakes`, and `nix-command` enabled.

## Getting Started

```bash
# Capture a baseline trace
nix run github:pixel-87/dyndiff -- trace .#my-pkg -o before.json

# Edit code / toolchain / flags, rebuild, and diff against the baseline
nix run github:pixel-87/dyndiff -- diff before.json .#my-pkg --build

# See why derivations rebuilt
nix run github:pixel-87/dyndiff -- why before.json .#my-pkg

# Inspect a single trace for closure leaks / heavy .drvs
nix run github:pixel-87/dyndiff -- audit before.json
```

See [docs/cli.md](docs/cli.md) or run `dyndiff --help` for full command usage, flags, CI exit codes, and the trace JSON schema.

## Example

```text
$ dyndiff why before.json after.json
163 paired changed drvs

top root causes (non-cascaded):
  inputSrc: rustc-wrapper (1.97.1 → 1.98.1)  (161 drvs)
  inputSrc: gcc-wrapper-15.3.0 (z4c6k0mr… → l5qkpzsr…)  (161 drvs)
  env PATH  (160 drvs)
  env RUSTC  (160 drvs)
  builder: rustc-wrapper/bin/rustc (1.97.1 → 1.98.1)  (138 drvs)
```

## Development

```bash
nix develop
just test
```
