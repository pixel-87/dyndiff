{
  lib,
  python3Packages,
}:
python3Packages.buildPythonApplication {
  pname = "dyndrv";
  version = "0.0.1";

  src = lib.cleanSource ../.;

  format = "pyproject";
  build-system = [ python3Packages.flit-core ];
  dependencies = [ python3Packages.typer ];
  nativeCheckInputs = [ python3Packages.pytestCheckHook ];

  pythonImportsCheck = [ "dyndrv" ];

  meta = {
    description = "Post-hoc introspection for dynamic-derivation build graphs";
    homepage = "https://github.com/pixel/dyndrv";
    license = lib.licenses.mit;
    mainProgram = "dyndrv";
  };
}
