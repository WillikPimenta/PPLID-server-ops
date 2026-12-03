$ErrorActionPreference='Stop'
$env:OPS_MACHINE_CONFIG='C:\PPLID\machine.config.json'
$env:NODE_OPTIONS='--max-old-space-size=4096'
$env:PATH='C:\PPLID\tools\python312;'+$env:PATH
$machine=Get-Content $env:OPS_MACHINE_CONFIG -Raw | ConvertFrom-Json
$cfg=Get-Content $machine.envConfigPath -Raw | ConvertFrom-Json
if($cfg.MAIN.deployStrategy -ne 'blueGreen' -or $cfg.MAIN.branch -ne 'main'){throw 'Watcher MAIN exige estrategia blueGreen e branch main'}
$ops='C:\PPLID\worktrees\ops-worker-rotation-20261202'
$head=git -C $ops rev-parse HEAD
if($LASTEXITCODE -ne 0 -or $head -ne '0d7b9cb10cc857cc76ff5f1396f62ca7d66c211b'){throw 'Revisao operacional nao conferida'}
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$ops\watch_all.ps1"
exit $LASTEXITCODE
