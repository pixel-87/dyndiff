{
  python3,
  graphviz,
  just,
  mkShellNoCC,
}:
let
  python = python3.withPackages (ps: [
    ps.typer
    ps.pytest
  ]);
in
mkShellNoCC {
  packages = [
    python
    graphviz
    just
  ];
}
