function Test-PplidPortalManifest {
    param([string]$ReleaseDir, [string]$ShaFull)
    # Historical releases without the portal command remain deployable.
    if (-not (Test-Path (Join-Path $ReleaseDir 'backend\apps\portal_notifications\management\commands\publish_portal_release.py'))) { return }
    $dist = Join-Path $ReleaseDir 'frontend\dist'
    $manifest = Get-Content -LiteralPath (Join-Path $dist 'portal-updates.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $frontend = Get-Content -LiteralPath (Join-Path $dist 'version.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $version = [string]$manifest.version
    if ($manifest.schema_version -ne 1 -or $version -notmatch '^[0-9a-f]{7,40}$' -or
        $ShaFull -notmatch '^[0-9a-f]{40}$' -or -not $ShaFull.StartsWith($version) -or
        $frontend.version -cne $version) { throw 'Manifesto de notas ausente ou divergente do frontend/commit' }
}
