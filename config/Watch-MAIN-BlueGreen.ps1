$ErrorActionPreference='Stop'
$env:OPS_MACHINE_CONFIG='C:\PPLID\machine.config.json'
$env:NODE_OPTIONS='--max-old-space-size=4096'
$env:PATH='C:\PPLID\tools\python312;'+$env:PATH
$machine=Get-Content $env:OPS_MACHINE_CONFIG -Raw | ConvertFrom-Json
$cfg=Get-Content $machine.envConfigPath -Raw | ConvertFrom-Json
if($cfg.MAIN.deployStrategy -ne 'blueGreen' -or $cfg.MAIN.branch -ne 'main'){throw 'Watcher MAIN exige estrategia blueGreen e branch main'}
$ops='C:\PPLID\ops'
git -C $ops merge-base --is-ancestor 01e673f4367ce90f50679abac4e318162455bc9b HEAD
if($LASTEXITCODE -ne 0){throw 'Revisao operacional sem a compatibilidade de protocolo exigida pelo MAIN'}
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$ops\watch_all.ps1"
exit $LASTEXITCODE
