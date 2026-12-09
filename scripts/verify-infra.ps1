param([switch]$Policy, [string]$OutDirectory)

$ErrorActionPreference = 'Stop'
function Invoke-Bicep {
    param([string[]]$Arguments)
    $diagnostics = & az bicep @Arguments 2>&1
    if ($LASTEXITCODE) { throw "Bicep $($Arguments[0]) failed:`n$($diagnostics -join "`n")" }
    # Ignore CLI upgrade notices, but fail on compiler and linter warnings.
    if ($diagnostics -match '(?i)\bwarning\s+(BCP\d+|[\w-]+):') {
        throw "Bicep $($Arguments[0]) reported warnings:`n$($diagnostics -join "`n")"
    }
}
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    if (!$OutDirectory) { $OutDirectory = Join-Path (Get-Location) 'reports/infra' }
    $out = (New-Item -ItemType Directory -Force -Path $OutDirectory).FullName
    foreach ($entry in @('main', 'workflow-host', 'azd')) {
        $source = Join-Path 'infra' "$entry.bicep"
        Invoke-Bicep @('build', '--file', $source, '--outfile', (Join-Path $out "$entry.json"))
        Invoke-Bicep @('lint', '--file', $source)
    }
    $template = Join-Path $out 'main.json'
    $total = 0
    if ($Policy) {
        Import-Module PSRule.Rules.Azure -RequiredVersion 1.47.0 -ErrorAction Stop
        $options = New-PSRuleOption
        $options.Execution.RuleSuppressed = 'Ignore'
    }
    foreach ($profile in @('dev', 'prod')) {
        $params = Join-Path $out "$profile.parameters.json"
        $source = Join-Path 'infra' "main.$profile.bicepparam"
        Invoke-Bicep @('build-params', '--file', $source, '--outfile', $params)
        Invoke-Bicep @('lint', '--file', $source)
        if ($Policy) {
            $inputDir = Join-Path $out "$profile-$([Guid]::NewGuid().ToString('N'))"
            Export-AzRuleTemplateData -TemplateFile $template -ParameterFile $params `
                -ResourceGroup @{ Name = "rg-csr-$profile"; Location = 'eastus2' } `
                -OutputPath $inputDir | Out-Null
            $data = Get-ChildItem -LiteralPath $inputDir -File -Filter '*.json'
            if (!$data) { throw "PSRule produced no expanded resources for $profile." }
            $report = Join-Path $out "$profile.psrule.json"
            $findings = @(Invoke-PSRule -Path '.ps-rule' -InputPath @($data.FullName) `
                -Module PSRule.Rules.Azure -Option $options -Outcome Fail,Error)
            ConvertTo-Json -InputObject $findings -Depth 20 | Set-Content -LiteralPath $report
            $total += $findings.Count
            Write-Output "$profile PSRule unsuppressed finding count: $($findings.Count)"
            if ($findings.Count) { $findings | Format-Table RuleName,TargetName,Reason -Wrap }
        }
    }
    if ($total) { throw "PSRule reported $total unsuppressed finding(s)." }
} finally {
    Pop-Location
}
