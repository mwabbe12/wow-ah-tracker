# Registers (or removes) a Windows scheduled task that runs ah_ingest.py
# every 15 minutes and at logon, for the current user only (no admin rights,
# no stored password; it runs only while you are logged on).
#
#   powershell -ExecutionPolicy Bypass -File install_task.ps1            # install / update
#   powershell -ExecutionPolicy Bypass -File install_task.ps1 -Uninstall # remove
param([switch]$Uninstall, [int]$Minutes = 15)

$TaskName = "WoW Forever AH ingest"
if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Output "Removed scheduled task '$TaskName'."
    return
}

$Project = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = (Get-Command python -ErrorAction Stop).Source
$PythonW = Join-Path (Split-Path -Parent $Python) "pythonw.exe"   # no console window
if (-not (Test-Path $PythonW)) { $PythonW = $Python }

$Action = New-ScheduledTaskAction -Execute $PythonW `
    -Argument "`"$Project\ah_ingest.py`" --quiet" -WorkingDirectory $Project
$Every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $Minutes)
$AtLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger @($Every, $AtLogon) `
    -Settings $Settings -Principal $Principal `
    -Description "Copies WoW Forever auction SavedVariables into wow_ah.sqlite (read-only on the game folder)." `
    -Force | Out-Null
Write-Output "Scheduled task '$TaskName' runs $PythonW $Project\ah_ingest.py every $Minutes min and at logon."
Write-Output "Log: $Project\logs\ingest.log"
