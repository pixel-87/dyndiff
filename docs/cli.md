# CLI Reference

Run `dyndiff --help` or `dyndiff <command> --help` for built-in usage help.

## Commands

### `dyndiff trace`

```bash
dyndiff trace <installable> [--json] [--no-build] [--color auto|always|never]
```

Builds `<installable>` (streaming Nix stderr live), queries `nix store build-trace info`, and prints a receipt (`drvs → outputs`, built locally vs substituted).

| Option | Description |
| --- | --- |
| `--json` | Emit a saved trace JSON document (includes `schema_version`). |
| `--no-build` | Skip `nix build` and query existing build-trace entries directly. |
| `--color <mode>` | Colorize output: `auto` (default), `always`, or `never`. |

### `dyndiff diff`

```bash
dyndiff diff <A.json> <B.json> [--json] [--all] [--limit N] [--exit-code] [-q|--quiet] [--color auto|always|never]
```

Compares two saved `dyndiff trace --json` files by output identity, showing carried-over cache hits and added/removed outputs.

| Option | Description |
| --- | --- |
| `--json` | Machine-readable JSON output. |
| `--all` | List all added/removed outputs without truncation. |
| `--limit <N>` | Max added/removed outputs to list (default: `20`, must be `>= 0`). |
| `--exit-code` | Exit `1` if differences exist, `0` if identical, `2` on error. |
| `-q`, `--quiet` | Suppress normal output (useful with `--exit-code` in scripts/CI). |
| `--color <mode>` | Colorize output: `auto` (default), `always`, or `never`. |

### `dyndiff why`

```bash
dyndiff why <A.json> <B.json> [target] [--json] [--all] [-v|--verbose] [--limit N] [--exit-code] [-q|--quiet] [--color auto|always|never]
```

Explains why derivations rebuilt between two saved traces: pairs changed outputs and version-bumped inputs, rolls up top non-cascaded root causes, flags non-deterministic rebuilds (same `.drv`, different CA output), and handles GC'd `.drv`s gracefully.

| Argument / Option | Description |
| --- | --- |
| `[target]` | Optional substring filter on output/drv name; enables full env & arg diffs. |
| `--json` | Machine-readable JSON output. |
| `--all` | List all paired changed derivations without truncation. |
| `-v`, `--verbose` | Expand full env & arg diffs for each listed derivation (even without `target`). |
| `--limit <N>` | Max changed derivations to list when no `target` is given (default: `10`, must be `>= 0`). |
| `--exit-code` | Exit `1` if differences exist, `0` if identical, `2` on error. |
| `-q`, `--quiet` | Suppress normal output (useful with `--exit-code` in scripts/CI). |
| `--color <mode>` | Colorize output: `auto` (default), `always`, or `never`. |

## Exit Codes

| Mode | `0` | `1` | `2` |
| --- | --- | --- | --- |
| Default | Success | Runtime / trace / Nix error | CLI usage error |
| `--exit-code` (`diff`, `why`) | Identical (no differences) | Differences found | Error (runtime, trace, Nix, or CLI usage) |

## Color & Environment Variables

`--color=auto` (the default) follows standard terminal conventions:

- Disabled when `NO_COLOR` is set and non-empty (per [no-color.org](https://no-color.org)).
- Enabled when `FORCE_COLOR` or `CLICOLOR_FORCE` is set and non-zero.
- Disabled when `TERM=dumb` or stdout is not a TTY.
- Always disabled for `--json` output.
- `--color=always` preserves ANSI codes even when piped (e.g. `dyndiff why a.json b.json --color=always | less -R`).

## Saved Trace Schema

`dyndiff trace --json` writes a versioned JSON object (`"schema_version": 1`):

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
