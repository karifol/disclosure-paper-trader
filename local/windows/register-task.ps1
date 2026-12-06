# Registers the "dpt-tick" task for the current user: every 5 minutes while logged on,
# plus once at logon. Missed runs start as soon as possible; overlapping runs are skipped.
# Run once from PowerShell:  powershell -ExecutionPolicy Bypass -File local\windows\register-task.ps1
$Script = (Resolve-Path "$PSScriptRoot\run-tick.ps1").Path
$Action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Script`""
$Every5 = New-ScheduledTaskTrigger -Once -At (Get-Date).Date `
    -RepetitionInterval (New-TimeSpan -Minutes 5)
$AtLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 50)
Register-ScheduledTask -TaskName "dpt-tick" -Action $Action -Trigger @($Every5, $AtLogon) `
    -Settings $Settings -Description "disclosure-paper-trader: dpt tick" -Force
Write-Host "Registered. Remove with: Unregister-ScheduledTask -TaskName dpt-tick"
