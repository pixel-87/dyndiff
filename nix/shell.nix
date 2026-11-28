{
  python3,
  graphviz,
  just,
  mkShellNoCC,
}:
let
  python = python3.withPackages (ps: [ ps.typer ]);
in
mkShellNoCC {
  packages = [
    python
    graphviz
    just
  ];
}
