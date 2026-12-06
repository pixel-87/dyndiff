# dyndiff — common commands. Requires CppNix 2.36+ with
# ca-derivations and dynamic-derivations enabled.

# Capture a build-trace receipt (pass --json to save for diffing, --no-build to skip building).
trace installable *args:
    python3 dyndiff.py trace {{installable}} {{args}}

# Compare two saved `dyndiff trace --json` closures.
diff a b *args:
    python3 dyndiff.py diff {{a}} {{b}} {{args}}

# Explain why derivations rebuilt between two saved `dyndiff trace --json` closures.
why a b *args:
    python3 dyndiff.py why {{a}} {{b}} {{args}}

# Run unit tests.
test:
    pytest -v

# Build the flake package (runs pytest via pytestCheckHook).
build:
    nix build .#dyndiff --no-link --print-out-paths

# Enter dev shell (python3 + typer, pytest, just).
shell:
    nix develop
