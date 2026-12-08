# Register the scheduled task that sends this PC's AI usage to GitHub.
# It runs every day at 05:30 and at log-on, and writes %LOCALAPPDATA%\tan7vir-usage\export.log.
# Run once:  powershell -ExecutionPolicy Bypass -File usage\windows\install-task.ps1
$ErrorActionPreference = 'Stop'

$Repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$Export = Join-Path $Repo 'usage\export.py'
$Folder = Join-Path $env:LOCALAPPDATA 'tan7vir-usage'
$Log = Join-Path $Folder 'export.log'
New-Item -ItemType Directory -Force -Path $Folder | Out-Null

# cmd.exe writes the log; python writes to stderr.
$Command = "py -3 `"$Export`" --machine phoenix-pc >> `"$Log`" 2>&1"
$Action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c $Command" -WorkingDirectory $Repo
$Triggers = @((New-ScheduledTaskTrigger -Daily -At '05:30'), (New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME))
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName 'tan7vir-usage' -Action $Action -Trigger $Triggers -Settings $Settings -Force | Out-Null
Write-Host "Registered task tan7vir-usage: every day at 05:30 and at log-on. Log: $Log"
