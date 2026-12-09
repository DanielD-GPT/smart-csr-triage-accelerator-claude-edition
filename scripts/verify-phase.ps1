$ErrorActionPreference = 'Stop'
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    $python = (Resolve-Path -LiteralPath '.venv\Scripts\python.exe').Path
    foreach ($check in @(
        @('-m', 'ruff', 'check'), @('-m', 'ruff', 'format', '--check'),
        @('-m', 'mypy'), @('scripts\export_schemas.py', '--check'), @('scripts\verify_coverage.py')
    )) {
        & $python @check
        if ($LASTEXITCODE) { exit $LASTEXITCODE }
    }
} finally {
    Pop-Location
}
