# CLI Reference

Run `dyndiff --help` or `dyndiff <command> --help` for built-in usage help.

## Commands

### `dyndiff trace`

```bash
dyndiff trace <installable> [-o FILE] [--json] [--no-build] [--color auto|always|never]
```

Builds `<installable>` (streaming Nix stderr live), queries `nix store build-trace info`, and prints a receipt (`drvs → outputs`, built locally vs substituted).

| Option                  | Description                                                                  |
| ----------------------- | ---------------------------------------------------------------------------- |
| `-o`, `--output <FILE>` | Write trace JSON to `FILE` while still printing the human receipt to stdout. |
| `--json`                | Print trace JSON to stdout (includes `schema_version`).                      |
| `--no-build`            | Skip `nix build` and query existing build-trace entries directly.            |
| `--color <mode>`        | Colorize output: `auto` (default), `always`, or `never`.                     |

### `dyndiff diff`

```bash
dyndiff diff <A> <B> [--build] [--json] [--all] [--limit N] [--exit-code] [-q|--quiet] [--color auto|always|never]
```

Compares two traces by output identity, showing carried-over cache hits, CA early cutoffs (rebuilt with an identical output), and added/removed outputs. `<A>` and `<B>` can each be a saved trace JSON file or a live Nix installable (e.g. `before.json .#my-pkg` or `.#pkg-a .#pkg-b`).

| Option           | Description                                                       |
| ---------------- | ----------------------------------------------------------------- |
| `--build`        | Build live installable arguments before querying build-trace.     |
| `--json`         | Machine-readable JSON output.                                     |
| `--all`          | List all added/removed/early-cutoff outputs without truncation.   |
| `--limit <N>`    | Max entries per section to list (default: `20`, must be `>= 0`).  |
| `--exit-code`    | Exit `1` if differences exist, `0` if identical, `2` on error.    |
| `-q`, `--quiet`  | Suppress normal output (useful with `--exit-code` in scripts/CI). |
| `--color <mode>` | Colorize output: `auto` (default), `always`, or `never`.          |

### `dyndiff why`

```bash
dyndiff why <A> <B> [target] [--build] [--json] [--all] [-v|--verbose] [--limit N] [--exit-code] [-q|--quiet] [--color auto|always|never]
```

Explains why derivations rebuilt between two traces (saved JSON files or live Nix installables): pairs changed outputs and version-bumped inputs, includes early-cutoff drvs, rolls up top non-cascaded root causes (`inputSrc`, `inputDrv`, `env`, `args`), lists unpaired added/removed outputs, flags non-deterministic rebuilds (same `.drv`, different CA output), and handles GC'd `.drv`s gracefully.

| Argument / Option | Description                                                                                                         |
| ----------------- | ------------------------------------------------------------------------------------------------------------------- |
| `[target]`        | Optional substring filter on output/drv name; enables full env & arg diffs.                                         |
| `--build`         | Build live installable arguments before querying build-trace.                                                       |
| `--json`          | Machine-readable JSON output.                                                                                       |
| `--all`           | List all paired changed derivations and unpaired outputs without truncation.                                        |
| `-v`, `--verbose` | Expand full env & arg diffs for each listed derivation while keeping `top root causes` (when no `target` is given). |
| `--limit <N>`     | Max changed derivations to list when no `target` is given (default: `10`, must be `>= 0`).                          |
| `--exit-code`     | Exit `1` if differences exist, `0` if identical, `2` on error.                                                      |
| `-q`, `--quiet`   | Suppress normal output (useful with `--exit-code` in scripts/CI).                                                   |
| `--color <mode>`  | Colorize output: `auto` (default), `always`, or `never`.                                                            |

### `dyndiff audit`

```bash
dyndiff audit <trace> [target] [--build] [--json] [--all] [-v|--verbose] [--limit N] [--color auto|always|never]
```

Inspects a single trace's `.drv`s (saved JSON file or live Nix installable) for cache hygiene: ranks derivations by input count, lists inputs shared across multiple derivations (to catch closure leaks before a `nixpkgs` bump busts cache), and prints a readable view of individual dynamic `.drv`s.

| Argument / Option | Description                                                                          |
| ----------------- | ------------------------------------------------------------------------------------ |
| `<trace>`         | Saved trace JSON file or live Nix installable.                                       |
| `[target]`        | Optional substring filter on output/drv name; enables detailed `.drv` view.          |
| `--build`         | Build a live installable before querying build-trace.                                |
| `--json`          | Machine-readable JSON output.                                                        |
| `--all`           | List all drvs, shared inputs, and full `env` values without truncation.              |
| `-v`, `--verbose` | Expand full `.drv` details (`builder`, `inputSrcs`, `inputDrvs`, `args`, `env`).     |
| `--limit <N>`     | Max drvs and shared inputs to list in overview mode (default: `10`, must be `>= 0`). |
| `--color <mode>`  | Colorize output: `auto` (default), `always`, or `never`.                             |

## Exit Codes

| Mode                          | `0`                        | `1`                         | `2`                                       |
| ----------------------------- | -------------------------- | --------------------------- | ----------------------------------------- |
| Default                       | Success                    | Runtime / trace / Nix error | CLI usage error                           |
| `--exit-code` (`diff`, `why`) | Identical (no differences) | Differences found           | Error (runtime, trace, Nix, or CLI usage) |

## Color & Environment Variables

`--color=auto` (the default) follows standard terminal conventions:

- Disabled when `NO_COLOR` is set and non-empty (per [no-color.org](https://no-color.org)).
- Enabled when `FORCE_COLOR` or `CLICOLOR_FORCE` is set and non-zero.
- Disabled when `TERM=dumb` or stdout is not a TTY.
- Always disabled for `--json` output.
- `--color=always` preserves ANSI codes even when piped (e.g. `dyndiff why a.json b.json --color=always | less -R`).

## Saved Trace Schema

`dyndiff trace -o <FILE>` and `dyndiff trace --json` write a versioned JSON object (`"schema_version": 1`):

```json
{
  "schema_version": 1,
  "installable": ".#my-pkg",
  "result": "/nix/store/...",
  "entries": [
    {
      "drv": "/nix/store/....drv",
      "output_name": "out",
      "out": "/nix/store/..."
    }
  ],
  "receipt": {
    "drvs": 1,
    "outputs": 1,
    "built": 1,
    "substituted": 0
  }
}
```

Legacy trace files without `schema_version` are accepted as v1; unsupported future versions fail with a clear error.
