$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$venvPython = if ($IsWindows) { '.venv\Scripts\python.exe' } else { '.venv/bin/python' }
$python = Join-Path $root $venvPython
& $python (Join-Path $PSScriptRoot 'validate_deployment.py') @args
exit $LASTEXITCODE
