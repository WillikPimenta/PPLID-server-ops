param(
 [ValidateSet('build','prepare','activate','pipeline','promote','rollback','recover','status','cancel','shutdown','workers-start','workers-stop')][string]$Action='status',
 [string]$Sha='',
 [string]$RunId=''
)
$ErrorActionPreference='Stop'
$ops='C:\PPLID\ops'
git -C $ops merge-base --is-ancestor 01e673f4367ce90f50679abac4e318162455bc9b HEAD
if($LASTEXITCODE -ne 0){throw 'Revisao operacional sem a compatibilidade de protocolo exigida pelo MAIN'}
$env:OPS_MACHINE_CONFIG='C:\PPLID\machine.config.json'
$env:NODE_OPTIONS='--max-old-space-size=4096'
$arguments=@('-NoProfile','-ExecutionPolicy','Bypass','-File',"$ops\deploy\bluegreen.ps1",'-Action',$Action,'-Environment','MAIN','-MachineConfig',$env:OPS_MACHINE_CONFIG)
if($Sha){$arguments+=@('-Sha',$Sha)}
if($RunId){$arguments+=@('-RunId',$RunId)}
& powershell.exe @arguments
exit $LASTEXITCODE
