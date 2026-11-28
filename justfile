# dyndrv — common commands.
# System daemon is CppNix 2.35.6 with dynamic-derivations,
# ca-derivations and recursive-nix enabled — no flags needed.
# The one daemon-unbuildable specimen is the beer chain (≥2 outputOf
# hops, see HANDOFF.md).

# Walk the deriver spine of a result in your store.
# e.g. just graph /nix/store/<hash>-thing
graph result *args:
    python3 dyndrv.py graph {{result}} {{args}}

# Same, with the full realized closure and strata classification.
graph-full result:
    python3 dyndrv.py graph {{result}} --full

# One-line receipt: drvs, kinds, built vs substituted.
summary result:
    python3 dyndrv.py summary {{result}}

# What re-ran between two builds, as a receipt.
diff a b:
    python3 dyndrv.py diff {{a}} {{b}}

# The canonical MakeNix incrementality demo (one line of hello.c
# changed; both results built into the real store):
diff-makenix:
    python3 dyndrv.py diff \
        /nix/store/v4hkwn8y4m083gsap6523c0m5r985ygr-result \
        /nix/store/flqzpyhf6by2rjizr3px3nmbgqvpj0vv-result

# Did two builds of the same input discover the same graph?
# PASS is exit 0; FAIL lists the mismatches and exits 1 (CI-ready).
verify a b:
    python3 dyndrv.py verify {{a}} {{b}}

# Fixture unit tests.
test:
    python3 -m unittest discover -s tests -v


# Flake check and package build. These source from the git tree, so
# dyndrv.py must be committed for them to see it.
check:
    nix flake check

build:
    nix build .#dyndrv --no-link --print-out-paths

# Devshell (python with typer, nix, graphviz, just).
shell:
    nix develop
