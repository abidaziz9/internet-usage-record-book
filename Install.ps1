$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$python = (Get-Command python.exe -ErrorAction Stop).Source

Write-Host 'Installing Python requirements...'
& $python -m pip install -r (Join-Path $root 'requirements.txt')

Write-Host 'Creating the elevated background task...'
& (Join-Path $root 'setup_elevated_tracker.ps1')

$shell = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath('Desktop')
$shortcut = $shell.CreateShortcut((Join-Path $desktop 'Internet Usage.lnk'))
$shortcut.TargetPath = (Join-Path $root 'Start Internet Usage.bat')
$shortcut.WorkingDirectory = $root
$shortcut.Description = 'Open Internet Usage Record Book'
$shortcut.Save()

Write-Host 'Installation complete.' -ForegroundColor Green
