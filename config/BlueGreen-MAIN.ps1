param(
 [ValidateSet('build','prepare','activate','pipeline','promote','rollback','recover','status','cancel','shutdown','workers-start','workers-stop')][string]$Action='status',
 [string]$Sha='',
 [string]$RunId=''
)
$ErrorActionPreference='Stop'
$ops='C:\PPLID\worktrees\ops-worker-rotation-20261202'
$expected='0d7b9cb10cc857cc76ff5f1396f62ca7d66c211b'
$actual=git -C $ops rev-parse HEAD
if($LASTEXITCODE -ne 0 -or $actual -ne $expected){throw 'Revisao operacional mudou; revisar antes de executar'}
$env:OPS_MACHINE_CONFIG='C:\PPLID\machine.config.json'
$env:NODE_OPTIONS='--max-old-space-size=4096'
$arguments=@('-NoProfile','-ExecutionPolicy','Bypass','-File',"$ops\deploy\bluegreen.ps1",'-Action',$Action,'-Environment','MAIN','-MachineConfig',$env:OPS_MACHINE_CONFIG)
if($Sha){$arguments+=@('-Sha',$Sha)}
if($RunId){$arguments+=@('-RunId',$RunId)}
& powershell.exe @arguments
exit $LASTEXITCODE
