param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("MAIN", "DEV", "HOM")]
    [string]$Environment,
    [Parameter(Mandatory = $true)]
    [string]$TargetSha,
    [Parameter(Mandatory = $true)]
    [string]$TargetShaFull,
    [Parameter(Mandatory = $true)]
    [string]$RunId
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot 'lib\portal_manifest.ps1')
. (Join-Path $PSScriptRoot 'lib\bluegreen.ps1')
if (Test-PplidBlueGreen -Environment $Environment) {
    $runtimePath = Join-Path (Get-PplidBaseDir) "deploy\$Environment\bluegreen\state.json"
    if (Test-Path -LiteralPath $runtimePath) {
        $runtime = Get-Content -LiteralPath $runtimePath -Raw -Encoding UTF8 | ConvertFrom-Json
        foreach ($property in $runtime.slots.PSObject.Properties) {
            if ($property.Value.sha -eq $TargetSha) { throw 'Rebuild de release registrada em slot recusado; use redeploy sem rebuild.' }
        }
    }
}
. (Join-Path $PSScriptRoot "lib\deploy_paths.ps1")
. (Join-Path $PSScriptRoot "lib\deploy_state.ps1")
. (Join-Path $PSScriptRoot "lib\env_spec.ps1")
. (Join-Path $PSScriptRoot "lib\run_log.ps1")
. (Join-Path $PSScriptRoot "lib\deploy_logging.ps1")
. (Join-Path $PSScriptRoot "lib\git_invoke.ps1")
. (Join-Path $PSScriptRoot "lib\backend_deploy.ps1")
. (Join-Path $PSScriptRoot "lib\deps_cache.ps1")
. (Join-Path $PSScriptRoot "lib\python_invoke.ps1")
. (Join-Path $PSScriptRoot "lib\release_cleanup.ps1")
. (Join-Path $PSScriptRoot "lib\shared_env.ps1")
. (Join-Path $PSScriptRoot "lib\junction.ps1")

$spec = Get-PplidEnvSpec -Environment $Environment
$paths = Get-PplidDeployEnvPaths -Environment $Environment
$releaseDir = Get-PplidReleaseDir -Environment $Environment -Sha $TargetSha
$metaFile = Join-Path $releaseDir "meta.json"
$logName = "build.log"
$script:CrossEnvArtifactsCopied = $false
$script:FrontendDistReady = $false

function LogInfo([string]$msg) { Write-DeployLogInfo -Environment $Environment -RunId $RunId -Message $msg -LogName $logName }
function LogOk([string]$msg) { Write-DeployLogOk -Environment $Environment -RunId $RunId -Message $msg -LogName $logName }
function LogWarn([string]$msg) { Write-DeployLogWarn -Environment $Environment -RunId $RunId -Message $msg -LogName $logName }
function LogErr([string]$msg) { Write-DeployLogError -Environment $Environment -RunId $RunId -Message $msg -LogName $logName }
function Log([string]$msg) { LogInfo $msg }

function Get-NpmOutputTail {
    param([string]$OutputFile, [int]$Tail = 20)
    if (-not (Test-Path $OutputFile)) { return @() }
    try {
        return @(Get-Content -Path $OutputFile -Tail $Tail -ErrorAction Stop)
    } catch {
        return @()
    }
}

function Strip-Ansi {
    param([string]$Text)
    if (-not $Text) { return $Text }
    return ($Text -replace '\x1b\[[0-9;]*m', '')
}

function Get-NpmErrorDetail {
    param([string[]]$Lines, [int]$Tail = 30)
    if (-not $Lines -or $Lines.Count -eq 0) { return @() }

    $clean = @($Lines | ForEach-Object { Strip-Ansi $_ } | Where-Object { $_ -and $_.Trim() })
    if ($clean.Count -eq 0) { return @() }

    $interesting = @($clean | Where-Object {
        $_ -match '(?i)error|failed|\[vite\]|\.vue|\.ts|unexpected|cannot find|rollup failed'
    })
    if ($interesting.Count -gt 0) {
        $start = [Math]::Max(0, $interesting.Count - $Tail)
        return @($interesting[$start..($interesting.Count - 1)])
    }

    $start = [Math]::Max(0, $clean.Count - $Tail)
    return @($clean[$start..($clean.Count - 1)])
}

function Invoke-NpmCommand {
    param(
        [Parameter(Mandatory = $true)][string[]]$NpmArgs,
        [Parameter(Mandatory = $true)][string]$FailureMessage
    )
    $outputFile = Join-Path $env:TEMP ("pplid-npm-{0}-{1}.log" -f $RunId, ([guid]::NewGuid().ToString("N").Substring(0, 8)))
    try {
        Remove-Item Env:npm_config_devdir -ErrorAction SilentlyContinue
        # Evita OOM do Vite em hosts com pip/npm concorrentes (falha tipica em "transforming...").
        if (-not $env:NODE_OPTIONS -or $env:NODE_OPTIONS -notmatch 'max-old-space-size') {
            $env:NODE_OPTIONS = (($env:NODE_OPTIONS, "--max-old-space-size=8192") | Where-Object { $_ }) -join " "
        }
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = "SilentlyContinue"
        try {
            & npm.cmd @NpmArgs 2>&1 | Tee-Object -FilePath $outputFile
            $npmCode = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($npmCode -ne 0) {
            $allLines = @()
            if (Test-Path $outputFile) {
                $allLines = @(Get-Content -Path $outputFile -ErrorAction SilentlyContinue)
            }
            $detailLines = Get-NpmErrorDetail -Lines $allLines -Tail 25
            foreach ($line in $detailLines) {
                if ($line) { LogErr (Strip-Ansi $line) }
            }
            $detail = ($detailLines | Where-Object { $_ }) -join "`n"
            $joined = ($allLines | ForEach-Object { Strip-Ansi $_ }) -join "`n"
            if ($joined -match '(?i)transforming\.\.\.' -and $joined -notmatch '(?i)built in|✓ built|error during build') {
                $oomHint = "Build interrompido durante transforming (possivel OOM/kill do node). NODE_OPTIONS=$($env:NODE_OPTIONS)"
                LogErr $oomHint
                $detail = if ($detail) { "$detail`n$oomHint" } else { $oomHint }
            }
            if ($detail) {
                throw ("{0}`n{1}" -f $FailureMessage, $detail)
            }
            throw $FailureMessage
        }
    } finally {
        if (Test-Path $outputFile) {
            Remove-Item $outputFile -Force -ErrorAction SilentlyContinue
        }
    }
}

function Fail-BuildStep {
    param([string]$StepId, [string]$Message)
    $clean = Strip-Ansi $Message
    $truncated = $clean
    if ($truncated.Length -gt 2048) {
        $truncated = $truncated.Substring($truncated.Length - 2048)
    }
    Complete-DeployStep -Environment $Environment -RunId $RunId -StepId $StepId -Status "error" -ErrorMessage $truncated
    throw $clean
}

function Remove-ReleaseWorktree {
    param([string]$Dir)

    if (-not $Dir) { return }

    $releasesRoot = $paths.Releases
    $shaLeaf = Split-Path $Dir -Leaf
    $toRemove = @()
    if (Test-Path $Dir) {
        $toRemove += $Dir
    }

    foreach ($orphan in @(Get-ChildItem -Path $releasesRoot -Directory -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -like "_wt_${shaLeaf}*" -or $_.Name -eq $shaLeaf
    })) {
        if ($toRemove -notcontains $orphan.FullName) {
            $toRemove += $orphan.FullName
        }
    }

    Push-Location $paths.Mirror
    try {
        $listLines = @(Invoke-PplidGit -Args @("worktree", "list", "--porcelain") -FailMessage "git worktree list falhou.")
        foreach ($line in $listLines) {
            if ($line -notmatch '^worktree\s+(.+)$') { continue }
            $currentPath = $Matches[1].Trim()
            $normPath = ($currentPath -replace '\\', '/').TrimEnd('/')
            $normReleases = ($releasesRoot -replace '\\', '/').TrimEnd('/')
            if ($normPath -notlike "$normReleases/*" -and $normPath -ne $normReleases) { continue }
            $leaf = Split-Path $currentPath -Leaf
            if ($leaf -eq $shaLeaf -or $leaf -like "_wt_${shaLeaf}*") {
                if ($toRemove -notcontains $currentPath) {
                    $toRemove += $currentPath
                }
            }
        }
    } catch {
        LogWarn "worktree list: $($_.Exception.Message)"
    } finally {
        Pop-Location
    }

    foreach ($releasePath in @($toRemove | Select-Object -Unique)) {
        LogInfo "Limpando release/worktree: $releasePath"
        try {
            Remove-PplidReleaseDir -Environment $Environment -ReleaseDir $releasePath -AllowBuildTarget
        } catch {
            LogWarn "Remove-PplidReleaseDir: $($_.Exception.Message)"
        }
    }
}

LogInfo "Build iniciado para $TargetSha ($TargetShaFull)"

$state = Get-DeployState -Environment $Environment
$fromSha = [string]$state.activeSha
if (-not $fromSha) {
    $fromSha = [string]$state.lastGoodSha
}

# Diff precisa do objeto no mirror. Em trigger console/manual o fetch do watcher
# pode nao ter rodado ainda — tenta origin antes do diff (o step git_fetch refaz depois).
# Best-effort: falha aqui nao deve derrubar o build (git_fetch e a barreira real).
Push-Location $paths.Mirror
try {
    try {
        Invoke-PplidGit -Args @("fetch", "origin") -FailMessage "git fetch falhou." | Out-Null
    } catch {
        LogWarn "Pre-fetch mirror (aviso): $($_.Exception.Message)"
    }
} finally {
    Pop-Location
}

$backendChanged = $true
$backendPaths = @()
try {
    $backendChanged = Test-PplidBackendChanged -MirrorDir $paths.Mirror -FromSha $fromSha -ToSha $TargetShaFull
    if ($backendChanged) {
        $backendPaths = Get-PplidBackendDiffPaths -MirrorDir $paths.Mirror -FromSha $fromSha -ToSha $TargetShaFull
        LogInfo ("Backend alterado ($($backendPaths.Count) arquivos): " + ($backendPaths -join ", "))
    } else {
        LogInfo "Backend inalterado vs ativo ($fromSha -> $TargetSha)."
    }
} catch {
    LogWarn "Diff backend indisponivel ($($_.Exception.Message)); assumindo backendChanged=true."
    $backendChanged = $true
    $backendPaths = @()
}

if (Test-Path $metaFile) {
    $meta = Get-Content $metaFile -Raw -Encoding UTF8 | ConvertFrom-Json
    $metaSha = [string]$meta.sha
    if ($meta.built -eq $true -and $metaSha -eq $TargetSha) {
        $fingerprint = Get-PplidDepsFingerprintFromDir -ReleaseDir $releaseDir
        $storedFp = [string]$meta.depsFingerprint
        if (-not $storedFp -and $fingerprint) {
            $storedFp = $fingerprint
            @{
                sha              = $meta.sha
                shaFull          = $meta.shaFull
                built            = $meta.built
                builtAt          = $meta.builtAt
                branch           = $meta.branch
                backendChanged   = $meta.backendChanged
                backendPaths     = @($meta.backendPaths)
                depsFingerprint  = $fingerprint
            } | ConvertTo-Json -Depth 4 | Set-Content -Path $metaFile -Encoding UTF8
        }
        $skipBuild = ($storedFp -and $fingerprint -eq $storedFp)
        if ($skipBuild) {
            Test-PplidPortalManifest -ReleaseDir $releaseDir -ShaFull $TargetShaFull
            if ($backendChanged) {
                LogInfo "Release $TargetSha ja construida; promote-only (backend mudou vs ativo, artifact OK)."
            } else {
                LogOk "Release $TargetSha ja construida, skip build."
            }
            Start-DeployStep -Environment $Environment -RunId $RunId -StepId "git_fetch"
            Complete-DeployStep -Environment $Environment -RunId $RunId -StepId "git_fetch" -Status "skipped"
            Start-DeployStep -Environment $Environment -RunId $RunId -StepId "deps_backend"
            Complete-DeployStep -Environment $Environment -RunId $RunId -StepId "deps_backend" -Status "skipped"
            Start-DeployStep -Environment $Environment -RunId $RunId -StepId "build_backend"
            Complete-DeployStep -Environment $Environment -RunId $RunId -StepId "build_backend" -Status "skipped"
            Start-DeployStep -Environment $Environment -RunId $RunId -StepId "build_frontend"
            Complete-DeployStep -Environment $Environment -RunId $RunId -StepId "build_frontend" -Status "skipped"
            return
        }
        LogWarn "Release $TargetSha built, mas fingerprint de deps mudou - rebuild."
    }
}

$resumeIncomplete = $env:PPLID_RESUME_INCOMPLETE_RELEASE -eq '1'
if ($resumeIncomplete) {
    LogInfo "Retomando release incompleta validada pelo orquestrador; todas as etapas serao revalidadas."
}
if ((Test-Path $releaseDir) -and -not $resumeIncomplete) {
    LogInfo "Limpando release incompleta $TargetSha..."
    Remove-ReleaseWorktree -Dir $releaseDir
}

Start-DeployStep -Environment $Environment -RunId $RunId -StepId "git_fetch"
try {
    LogInfo "Iniciando git fetch..."
    Push-Location $paths.Mirror
    try {
        Invoke-PplidGit -Args @("fetch", "origin") -FailMessage "git fetch falhou." -OnLine {
            param($line)
            LogInfo ("git fetch origin: " + $line)
        }
        if (-not $resumeIncomplete) {
            Invoke-PplidGit -Args @("worktree", "add", $releaseDir, $TargetShaFull) -FailMessage "git worktree add falhou." -OnLine {
                param($line)
                LogInfo ("git worktree add: " + $line)
            }
        }
    } finally {
        Pop-Location
    }
    LogOk "git fetch/pull concluido"
    Complete-DeployStep -Environment $Environment -RunId $RunId -StepId "git_fetch" -Status "success"
} catch {
    Fail-BuildStep -StepId "git_fetch" -Message $_.Exception.Message
}

LogInfo "Worktree criado em $releaseDir"

$promoteSource = [string]$env:PPLID_PROMOTE_SOURCE
if ($promoteSource -and $promoteSource -ne $Environment) {
  if (Copy-PplidCrossEnvArtifacts -SourceEnvironment $promoteSource -TargetSha $TargetSha -TargetReleaseDir $releaseDir) {
    $script:CrossEnvArtifactsCopied = $true
    LogOk "Artefatos copiados de $promoteSource (venv/dist)."
  }
}

$backendDir = Join-Path $releaseDir "backend"
$frontendDir = Join-Path $releaseDir "frontend"
$venvPython = Join-Path $backendDir ".venv\Scripts\python.exe"
$depsFingerprint = Get-PplidDepsFingerprintFromDir -ReleaseDir $releaseDir
$script:FrontendDistReady = (-not $resumeIncomplete) -and (Test-Path (Join-Path $frontendDir "dist"))

function Test-PplidVenvHealthy {
    param([Parameter(Mandatory = $true)][string]$VenvPython)
    if (-not (Test-Path $VenvPython)) { return $false }
    try {
        & $VenvPython -m pip --version *> $null
        return $LASTEXITCODE -eq 0
    } catch {
        return $false
    }
}

function Reset-PplidBackendVenv {
    param([Parameter(Mandatory = $true)][string]$BackendDir)
    $venvPath = Join-Path $BackendDir ".venv"
    if (Test-Path $venvPath) {
        LogWarn "Removendo venv corrompido/incompleto..."
        Remove-Item -LiteralPath $venvPath -Recurse -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 500
        if (Test-Path $venvPath) {
            # Retry deletion (locks comuns no Windows apos clone falho).
            cmd /c "rmdir /s /q `"$venvPath`"" | Out-Null
            Start-Sleep -Milliseconds 500
        }
        if (Test-Path $venvPath) {
            throw "Falha ao criar venv: nao foi possivel remover .venv residual em $venvPath"
        }
    }

    $pythonCmd = $null
    foreach ($candidate in @("python", "py")) {
        try {
            $cmd = Get-Command $candidate -ErrorAction Stop
            if ($candidate -eq "py") {
                & $cmd.Source -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" *> $null
                if ($LASTEXITCODE -eq 0) { $pythonCmd = @($cmd.Source, "-3"); break }
            } else {
                & $cmd.Source -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" *> $null
                if ($LASTEXITCODE -eq 0) { $pythonCmd = @($cmd.Source); break }
            }
        } catch {
            continue
        }
    }
    if (-not $pythonCmd) {
        throw "Falha ao criar venv: Python 3.10+ nao encontrado no PATH."
    }

    LogInfo "Criando venv com $($pythonCmd -join ' ')..."
    $venvArgs = @()
    if ($pythonCmd.Count -gt 1) {
        $venvArgs += $pythonCmd[1..($pythonCmd.Count - 1)]
    }
    $venvArgs += @("-m", "venv", $venvPath)
    $venvOut = & $pythonCmd[0] @venvArgs 2>&1
    $venvCode = $LASTEXITCODE
    $venvTail = @($venvOut | ForEach-Object { "$_" } | Where-Object { $_ } | Select-Object -Last 12)
    if ($venvCode -ne 0 -or -not (Test-Path (Join-Path $venvPath "Scripts\python.exe"))) {
        $detail = if ($venvTail.Count -gt 0) { ($venvTail -join "`n") } else { "sem saida do python -m venv" }
        throw "Falha ao criar venv (exit $venvCode).`n$detail"
    }
}

function Resolve-PipInstallResult {
    param([Parameter(Mandatory = $true)]$Raw)
    if ($Raw -is [hashtable]) { return $Raw }
    $fromArray = @($Raw | Where-Object { $_ -is [hashtable] } | Select-Object -Last 1)
    if ($fromArray.Count -gt 0) { return [hashtable]$fromArray[0] }
    throw "pip install retornou resultado invalido ($($Raw.GetType().FullName))."
}

function Throw-PipInstallFailure {
    param(
        [Parameter(Mandatory = $true)]$PipResult,
        [string]$FallbackMessage = "pip install falhou."
    )

    $PipResult = Resolve-PipInstallResult -Raw $PipResult

    if ($PipResult.errorDetail) {
        Save-DeployErrorDetail -Environment $Environment -RunId $RunId -ErrorDetail $PipResult.errorDetail -FailedStep "deps_backend"
    }
    $msg = $FallbackMessage
    if ($PipResult.exitCode -eq 124) {
        $timeoutHint = 900
        if ($PipResult.errorDetail -and $PipResult.errorDetail.message -match '(\d+)\s*s') {
            $timeoutHint = [int]$Matches[1]
        }
        $msg = "pip install excedeu o tempo limite (${timeoutHint}s)."
    } elseif ($PipResult.errorDetail -and $PipResult.errorDetail.message) {
        $msg = [string]$PipResult.errorDetail.message
    }
    $tail = @($PipResult.outputTail | Where-Object { $_ })
    if ($tail.Count -gt 0) {
        throw ("{0}`n{1}" -f $msg, ($tail -join "`n"))
    }
    throw $msg
}

Start-DeployStep -Environment $Environment -RunId $RunId -StepId "deps_backend"
try {
    Initialize-PplidPipCache | Out-Null
    $depsSkipped = $false

    if (-not (Test-Path $venvPython)) {
        $venvSource = Find-PplidVenvSourceForFingerprint -Environment $Environment -Fingerprint $depsFingerprint
        if ($venvSource) {
            LogInfo "Clonando venv de release anterior (deps inalteradas)..."
            if (Copy-PplidVenv -SourceVenv $venvSource -TargetVenv (Join-Path $backendDir ".venv")) {
                LogOk "venv_clone concluido."
            }
        }
        if (-not (Test-Path $venvPython)) {
            Reset-PplidBackendVenv -BackendDir $backendDir
        }
    }

    if ((Test-Path $venvPython) -and -not (Test-PplidVenvHealthy -VenvPython $venvPython)) {
        Reset-PplidBackendVenv -BackendDir $backendDir
    }

    if ((Test-Path $venvPython) -and ($script:CrossEnvArtifactsCopied -or (Find-PplidVenvSourceForFingerprint -Environment $Environment -Fingerprint $depsFingerprint))) {
        $srcFp = Find-PplidVenvSourceForFingerprint -Environment $Environment -Fingerprint $depsFingerprint
        if ($script:CrossEnvArtifactsCopied -or $srcFp) {
            LogOk "deps_skip: dependencias inalteradas, venv reutilizado."
            $depsSkipped = $true
        }
    }

    if (-not $depsSkipped) {
        LogInfo "pip_requirements: instalando dependencias do backend..."
        $pipResult = Resolve-PipInstallResult -Raw (
            Invoke-PplidPipInstall -VenvPython $venvPython -Args @("-r", (Join-Path $backendDir "requirements.txt")) `
                -TimeoutSec 3600 -Environment $Environment -RunId $RunId -LogName $logName
        )
        if ($pipResult.exitCode -ne 0) { Throw-PipInstallFailure -PipResult $pipResult }

        $automacoesDir = Join-Path $releaseDir "automacoes"
        if (Test-Path (Join-Path $automacoesDir "pyproject.toml")) {
            LogInfo "pip_automacoes: instalando automacoes (pip install -e)..."
            $pipResult = Resolve-PipInstallResult -Raw (
                Invoke-PplidPipInstall -VenvPython $venvPython -Args @("-e", $automacoesDir) `
                    -TimeoutSec 900 -Environment $Environment -RunId $RunId -LogName $logName
            )
            if ($pipResult.exitCode -ne 0) { Throw-PipInstallFailure -PipResult $pipResult -FallbackMessage "pip install -e automacoes falhou." }
        } else {
            LogWarn "automacoes/ ausente na release; central de automacao nao funcionara."
        }
    }

    # Venv clonado mantem path absoluto do editable; sempre relink para esta release.
    if (Test-Path $venvPython) {
        $autoToml = Join-Path $releaseDir "automacoes\pyproject.toml"
        if (-not (Test-Path $autoToml)) {
            LogWarn "automacoes/ ausente na release; relink ignorado."
        } else {
            LogInfo "pip_automacoes: relink automacoes para release atual..."
            $relinkResult = Resolve-PipInstallResult -Raw (
                Install-PplidAutomacoesEditable -ReleaseDir $releaseDir -VenvPython $venvPython `
                    -TimeoutSec 900 -Environment $Environment -RunId $RunId -LogName $logName
            )
            if ($relinkResult.exitCode -eq -1) {
                LogWarn "automacoes/ ausente na release; relink ignorado."
            } elseif ($relinkResult.exitCode -eq 124) {
                throw "pip install -e automacoes (relink) excedeu o tempo limite (900s)."
            } elseif ($relinkResult.exitCode -ne 0) {
                Throw-PipInstallFailure -PipResult $relinkResult -FallbackMessage "pip install -e automacoes (relink) falhou."
            } else {
                LogOk "pip_automacoes: relink concluido."
            }
        }
    }

    LogOk "Dependencias do backend instaladas"
    Complete-DeployStep -Environment $Environment -RunId $RunId -StepId "deps_backend" -Status "success"
} catch {
    Fail-BuildStep -StepId "deps_backend" -Message $_.Exception.Message
}

Start-DeployStep -Environment $Environment -RunId $RunId -StepId "build_backend"
try {
    LogInfo "Executando manage.py check..."
    try {
        $checkLines = Invoke-PplidPython -Python $venvPython -Args @("manage.py", "check") `
            -WorkingDirectory $backendDir -FailMessage "manage.py check falhou."
        foreach ($line in @($checkLines)) {
            if ($line) { LogInfo "manage.py check: $line" }
        }
    } catch {
        LogErr $_.Exception.Message
        throw
    }

    $deployScript = Join-Path $spec.RepoDir "scripts\deploy"
    $env:PPLID_APP_ROOT = $releaseDir
    LogInfo "Instalando env/media persistentes (shared) para build..."
    Install-PplidSharedRuntime -Environment $Environment -AppRoot $releaseDir -RepoDir $spec.RepoDir
    LogOk "Build backend concluido"
    Complete-DeployStep -Environment $Environment -RunId $RunId -StepId "build_backend" -Status "success"
} catch {
    Fail-BuildStep -StepId "build_backend" -Message $_.Exception.Message
}

Start-DeployStep -Environment $Environment -RunId $RunId -StepId "build_frontend"
try {
    $dist = Join-Path $frontendDir "dist"
    if ($script:FrontendDistReady -and (Test-Path $dist)) {
        LogOk "frontend_skip: dist reutilizado (deps inalteradas)."
    } else {
        LogInfo "Executando build do frontend (npm)..."
        $previousAppVersion = $env:VITE_APP_VERSION
        $env:VITE_APP_VERSION = $TargetSha
        Push-Location $frontendDir
        try {
            if (Test-Path "package-lock.json") {
                Invoke-NpmCommand -NpmArgs @("ci") -FailureMessage "npm install falhou."
            } else {
                Invoke-NpmCommand -NpmArgs @("install") -FailureMessage "npm install falhou."
            }
            Invoke-NpmCommand -NpmArgs @("run", "build:deploy") -FailureMessage "npm run build:deploy falhou."
        } finally {
            Pop-Location
            $env:VITE_APP_VERSION = $previousAppVersion
        }
    }

    if (-not (Test-Path $dist)) {
        throw "dist/ nao encontrado apos build."
    }
    Test-PplidPortalManifest -ReleaseDir $releaseDir -ShaFull $TargetShaFull
    LogOk "Build do frontend concluido"
    Complete-DeployStep -Environment $Environment -RunId $RunId -StepId "build_frontend" -Status "success"
} catch {
    Fail-BuildStep -StepId "build_frontend" -Message $_.Exception.Message
}

@{
    sha              = $TargetSha
    shaFull          = $TargetShaFull
    built            = $true
    builtAt          = (Get-Date).ToString("o")
    branch           = $spec.Branch
    backendChanged   = [bool]$backendChanged
    backendPaths     = @($backendPaths)
    depsFingerprint  = (Get-PplidDepsFingerprintFromDir -ReleaseDir $releaseDir)
} | ConvertTo-Json -Depth 4 | Set-Content -Path $metaFile -Encoding UTF8

LogOk "Build concluido."
