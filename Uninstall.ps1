$ErrorActionPreference = 'SilentlyContinue'
Stop-ScheduledTask -TaskName 'Internet Usage Record Book'
Unregister-ScheduledTask -TaskName 'Internet Usage Record Book' -Confirm:$false
Remove-Item -LiteralPath (Join-Path ([Environment]::GetFolderPath('Desktop')) 'Internet Usage.lnk') -Force
Write-Host 'Background task and desktop shortcut removed. Your local data folder was preserved.'
