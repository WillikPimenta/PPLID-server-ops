param([Parameter(Mandatory = $true)][ValidateSet('MAIN','DEV','HOM')][string]$Environment)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'lib\bluegreen.ps1')
if (Test-PplidBlueGreen -Environment $Environment) {
    Invoke-PplidBlueGreen -Action notes-retry -Environment $Environment
    exit 0
}
. (Join-Path $PSScriptRoot 'lib\deploy_lock.ps1')
. (Join-Path $PSScriptRoot 'lib\portal_release.ps1')
if (-not (Enter-DeployLock -Environment $Environment)) { exit 2 }
try {
    $paths = Get-PplidDeployEnvPaths -Environment $Environment
    $state = Get-DeployState -Environment $Environment
    if ($state.status -ne 'idle') { throw 'Conclua ou recupere o deploy antes de publicar notas' }
    $meta = Get-Content -LiteralPath (Join-Path $paths.Current 'meta.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($state.activeSha -ne $meta.sha) { throw 'Estado ativo diverge de current' }
    # Read-only health check; never start, stop, build or switch anything here.
    $oldRoot = $env:PPLID_APP_ROOT
    try {
        $env:PPLID_APP_ROOT = $paths.Current
        & (Join-Path $paths.Current 'scripts\deploy\health_check.ps1') -Environment $Environment
        if ($LASTEXITCODE -ne 0) { throw 'Health check falhou; notas preservadas' }
    } finally { $env:PPLID_APP_ROOT = $oldRoot }
    $ok = Invoke-PplidPortalReleaseNotes -Environment $Environment -ExpectedSha $meta.sha
    if (-not $ok) { exit 1 }
} finally { Exit-DeployLock -Environment $Environment }
