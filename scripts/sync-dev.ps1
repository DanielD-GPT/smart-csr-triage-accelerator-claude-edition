$ErrorActionPreference = 'Stop'
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    $venv = (Resolve-Path -LiteralPath '.venv').Path
    $python = (Resolve-Path -LiteralPath '.venv\Scripts\python.exe').Path
    & $python -c "import sys, pathlib; p=pathlib.Path('.venv').resolve(); assert sys.version_info[:2] == (3,12) and pathlib.Path(sys.prefix).resolve() == p and pathlib.Path(sys.executable).absolute().is_relative_to(p); print(sys.executable)"
    if ($LASTEXITCODE) { throw 'Refusing dependency operations outside the project Python 3.12 venv.' }
    $env:VIRTUAL_ENV = $venv
    & $python -m uv --system-certs pip compile --python $python pyproject.toml --group dev --universal --python-version 3.12 --generate-hashes --no-header -o requirements-dev.lock --quiet
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    & $python -m uv --system-certs pip compile --python $python pyproject.toml --universal --python-version 3.12 --generate-hashes --no-header -o requirements.lock --quiet
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    & $python -m uv --system-certs pip install --python $python --require-hashes -r requirements-dev.lock
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    & $python -m uv --system-certs pip install --python $python --no-deps --no-build-isolation -e .
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
