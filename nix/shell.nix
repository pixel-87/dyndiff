{
  python3,
  pkgs,
}:
let
  python = python3.withPackages (ps: [
    ps.typer
    ps.pytest
  ]);
in
pkgs.mkShellNoCC {
  packages = with pkgs; [
    ruff
    python
    just
    basedpyright
  ];
}
