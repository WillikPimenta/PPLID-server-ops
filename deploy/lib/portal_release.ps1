. (Join-Path $PSScriptRoot 'deploy_paths.ps1')

# Caller owns the environment deploy lock and has checked public health.
function Invoke-PplidPortalReleaseNotes {
    param([Parameter(Mandatory = $true)][string]$Environment,
          [Parameter(Mandatory = $true)][string]$ExpectedSha,
          [string]$RunId = '')
    $paths = Get-PplidDeployEnvPaths -Environment $Environment
    $code = 1
    try {
        $meta = Get-Content -LiteralPath (Join-Path $paths.Current 'meta.json') -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($meta.sha -ne $ExpectedSha) { throw 'current nao corresponde a release validada' }
        $python = Join-Path $paths.Current 'backend\.venv\Scripts\python.exe'
        $hook = Join-Path (Split-Path $PSScriptRoot -Parent) 'portal_release.py'
        $arguments = @($hook, '--release', $paths.Current, '--root', $paths.Root,
                       '--environment', $Environment, '--sha-full', [string]$meta.shaFull)
        if ($RunId) { $arguments += @('--run-id', $RunId) }
        & $python @arguments | Out-Host
        $code = $LASTEXITCODE
    } catch {
        # Includes a missing Python/hook. Preserve a visible pending receipt.
        try {
            @{ environment=$Environment; phase='pending'; message='deploy concluído, notas pendentes';
               runId=$RunId; updatedAt=(Get-Date).ToString('o') } |
                ConvertTo-Json | Set-Content -LiteralPath (Join-Path $paths.Root 'portal-release.json') -Encoding UTF8
        } catch { Write-Warning 'Falha ao gravar pendencia das notas; consultar logs do deploy' }
        Write-Warning 'deploy concluído, notas pendentes'
    }
    return ($code -eq 0)
}
