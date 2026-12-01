$ErrorActionPreference = 'Stop'
$action = New-ScheduledTaskAction -Execute 'C:\PPLID\deploy\MAIN\current\backend\.venv\Scripts\python.exe' -Argument 'C:\PPLID\ops\cache_maintenance.py' -WorkingDirectory 'C:\PPLID'
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 3) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Hidden
$principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive
Register-ScheduledTask -TaskName 'PPLID-Main-Cache-Maintenance' -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Select-Object TaskName,State
