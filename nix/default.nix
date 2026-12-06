{
  lib,
  python3Packages,
}:
python3Packages.buildPythonApplication {
  pname = "dyndiff";
  version = "0.0.1";

  src = lib.cleanSource ../.;

  format = "pyproject";
  build-system = [ python3Packages.flit-core ];
  dependencies = [ python3Packages.typer ];
  nativeCheckInputs = [ python3Packages.pytestCheckHook ];

  pythonImportsCheck = [ "dyndiff" ];

  meta = {
    description = "nix-diff for Nix dynamic derivations";
    homepage = "https://github.com/pixel/dyndiff";
    license = lib.licenses.mit;
    mainProgram = "dyndiff";
  };
}
