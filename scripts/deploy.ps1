param(
    [Parameter(Mandatory)][ValidateSet('dev', 'prod')][string]$Profile,
    [Parameter(Mandatory)][string]$ResourceGroup,
    [Parameter(Mandatory)][string]$CommitSha,
    [Parameter(Mandatory)][string]$Overrides,
    [switch]$Apply,
    [string]$WorkflowHost
)

$ErrorActionPreference = 'Stop'
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    if ($CommitSha -notmatch '^[a-f0-9]{40}$') { throw 'Expected a full Git commit SHA.' }
    $paramFile = "infra/main.$Profile.bicepparam"
    $overridesObject = $Overrides | ConvertFrom-Json -AsHashtable
    $allowed = @('prefix','location','tags','secondaryRegion','logReplicaRegion','registryReplicaRegion','reviewerClientId',
        'reviewerGroupId','reviewerTenantId','reviewerSecretUri','intakeApiClientId',
        'workflowPrincipalId','serviceNowOrigin','serviceNowClientId','modelDeployments','actionGroupIds',
        'consoleViewerGroupId','consoleAdminGroupId','decisionRetentionDays','consoleAuditRetentionDays',
        'consoleMetricsRetentionDays','consoleInputCostPer1k','consoleOutputCostPer1k','inference','claudeProviderData')
    if (@($overridesObject.Keys | Where-Object { $_ -notin $allowed }).Count) {
        throw 'Deployment overrides include an unsupported parameter.'
    }
    $inference = $overridesObject.inference
    $anthropicModels = @($overridesObject.modelDeployments | Where-Object { $_.format -eq 'Anthropic' })
    if ($anthropicModels.Count -and (!$overridesObject.claudeProviderData -or
        @($anthropicModels | Where-Object { $_.version -cne '2' }).Count)) {
        throw 'Claude model deployment needs approved Marketplace attestation and Azure-hosted version 2.'
    }
    function Invoke-Azure([string[]]$Arguments) {
        $result = & az @Arguments
        if ($LASTEXITCODE) { throw "Azure command failed (exit $LASTEXITCODE)." }
        return $result
    }
    $out = (New-Item -ItemType Directory -Force -Path 'reports/release').FullName
    $mergedFile = Join-Path $out 'release.json'
    $baseFile = Join-Path $out 'base.json'
    Invoke-Azure @('bicep','build-params','--file',$paramFile,'--outfile',$baseFile) | Out-Host
    function Save-Parameters($Overlays) {
        $document = Get-Content -Raw -LiteralPath $baseFile | ConvertFrom-Json -AsHashtable
        foreach ($key in $Overlays.Keys) { $document.parameters[$key] = @{ value = $Overlays[$key] } }
        $document | ConvertTo-Json -Depth 20 | Set-Content -LiteralPath $mergedFile -Encoding utf8
    }
    # Preview first; never accept arbitrary parameters that can turn off production safeguards.
    Save-Parameters $overridesObject
    Invoke-Azure @('deployment','group','what-if','-g',$ResourceGroup,
        '--template-file','infra/main.bicep','--parameters',"@$mergedFile",'--no-pretty-print') | Out-Host
    if (!$Apply) { return }
    if (!$overridesObject.reviewerClientId -or !$overridesObject.reviewerGroupId `
        -or !$overridesObject.consoleViewerGroupId -or !$overridesObject.consoleAdminGroupId `
        -or !$overridesObject.reviewerSecretUri -or !$overridesObject.serviceNowOrigin `
        -or !$overridesObject.serviceNowClientId) {
        throw 'An application release requires reviewer, ServiceNow, and Key Vault configuration.'
    }
    $foundation = Invoke-Azure @('deployment','group','create','-g',$ResourceGroup,
        '--template-file','infra/main.bicep','--parameters',"@$mergedFile",
        '--query','properties.outputs','-o','json') |
        ConvertFrom-Json -AsHashtable
    $registry = $foundation.AZURE_CONTAINER_REGISTRY_NAME.value
    $server = $foundation.AZURE_CONTAINER_REGISTRY_ENDPOINT.value
    if (!$registry -or !$server) { throw 'Foundation did not expose registry outputs.' }
    $env:SEARCH_ENDPOINT = $foundation.SEARCH_ENDPOINT.value
    $env:FOUNDRY_PROJECT_ENDPOINT = $foundation.FOUNDRY_PROJECT_ENDPOINT.value
    $env:KEY_VAULT_URL = $foundation.KEY_VAULT_URL.value
    $pythonPath = if ($IsWindows) { '.venv\Scripts\python.exe' } else { '.venv/bin/python' }
    $python = (Resolve-Path -LiteralPath $pythonPath).Path
    & $python scripts/create_search_index.py --apply
    if ($LASTEXITCODE) { throw 'Search index initialization failed.' }
    if ($inference.mode -ne 'claude') {
        $env:LLM_MODE = 'foundry'
        if ($inference) {
            $env:TRIAGE_MODEL_DEPLOYMENT = $inference.triageDeployment
            $env:ENABLE_ESCALATION_MODEL = if ($inference.escalationDeployment) { 'true' } else { 'false' }
            $env:ESCALATION_MODEL_DEPLOYMENT = $inference.escalationDeployment
        }
        & $python scripts/create_agent.py --apply
        if ($LASTEXITCODE) { throw 'Foundry preflight or agent publication failed.' }
    }
    Invoke-Azure @('acr','login','--name',$registry) | Out-Host
    $image = "$server/smart-csr:$CommitSha"
    & docker build --tag $image .
    if ($LASTEXITCODE) { throw 'Container build failed.' }
    & docker push $image
    if ($LASTEXITCODE) { throw 'Container push failed.' }
    & docker logout $server
    if ($LASTEXITCODE) { throw 'Container registry logout failed.' }
    $overridesObject.appImage = $image
    Save-Parameters $overridesObject
    Invoke-Azure @('deployment','group','what-if','-g',$ResourceGroup,
        '--template-file','infra/main.bicep','--parameters',"@$mergedFile",'--no-pretty-print') | Out-Host
    $release = Invoke-Azure @('deployment','group','create','-g',$ResourceGroup,
        '--template-file','infra/main.bicep','--parameters',"@$mergedFile",
        '--query','properties.outputs','-o','json') |
        ConvertFrom-Json -AsHashtable
    if ($WorkflowHost) {
        if (!$release.INTAKE_URL.value) { throw 'Workflow release requires an active authenticated intake app.' }
        $zip = Join-Path $out 'workflows.zip'
        Compress-Archive -Path 'workflows/*' -DestinationPath $zip -Force
        Invoke-Azure @('webapp','config','appsettings','set','-g',$ResourceGroup,'--name',$WorkflowHost,
            '--settings',"INTAKE_URL=$($release.INTAKE_URL.value)",'-o','none') | Out-Host
        Invoke-Azure @('webapp','deployment','source','config-zip','-g',$ResourceGroup,
            '--name',$WorkflowHost,'--src',$zip) | Out-Host
    }
    Write-Output "Published $image. Run the authorized live verification suite before enabling intake."
} finally {
    Pop-Location
}
