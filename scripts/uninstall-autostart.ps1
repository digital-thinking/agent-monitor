# Removes the Startup shortcut created by install-autostart.ps1.
$link = Join-Path ([Environment]::GetFolderPath('Startup')) 'Agent Monitor.lnk'
if (Test-Path $link) { Remove-Item $link; Write-Output "Removed $link" } else { Write-Output "No shortcut at $link" }
