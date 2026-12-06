# dyndrv — common commands. The system Nix (CppNix 2.36+ with
# dynamic-derivations, ca-derivations and recursive-nix enabled) needs
# no flags. Build a specimen (examples/, HANDOFF.md) and pass the
# printed /nix/store/... path (or an installable for `trace`).

# Walk the deriver spine of a result in your store.
graph result *args:
    python3 dyndrv.py graph {{result}} {{args}}

# Same, with the full realized closure and strata classification.
graph-full result *args:
    python3 dyndrv.py graph {{result}} --full {{args}}

# One-line receipt: drvs, kinds, built vs substituted.
summary result *args:
    python3 dyndrv.py summary {{result}} {{args}}

# What re-ran between two builds, as a receipt.
diff a b *args:
    python3 dyndrv.py diff {{a}} {{b}} {{args}}

# Did two builds of the same input discover the same graph?
# PASS is exit 0; FAIL lists the mismatches and exits 1 (CI-ready).
verify a b *args:
    python3 dyndrv.py verify {{a}} {{b}} {{args}}

# Receipt for a builder-rpc dynamic build, read from the build-trace table.
trace installable *args:
    python3 dyndrv.py trace {{installable}} {{args}}

# What re-ran between two saved `dyndrv trace --json` closures.
tracediff a b *args:
    python3 dyndrv.py tracediff {{a}} {{b}} {{args}}

# Fixture unit tests.
test:
    pytest -v


# Flake check and package build. These source from the git tree, so
# dyndrv.py must be committed for them to see it.
check:
    nix flake check

build:
    nix build .#dyndrv --no-link --print-out-paths

# Devshell (python with typer, nix, graphviz, just).
shell:
    nix develop
