# Adds a shortcut to the Startup folder so Agent Monitor starts at login. Run once; undo with
# uninstall-autostart.ps1. Extra arguments are passed on, e.g.  .\install-autostart.ps1 --screen --monitor 2
$repo = Split-Path -Parent $PSScriptRoot
$pyw = (Get-Command pyw.exe -ErrorAction SilentlyContinue).Source
if (-not $pyw) { throw "pyw.exe (the Python launcher) was not found on PATH" }
$startup = [Environment]::GetFolderPath('Startup')
$link = Join-Path $startup 'Agent Monitor.lnk'
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($link)
$shortcut.TargetPath = $pyw
$shortcut.Arguments = ("-3.12 `"$repo\agent-monitor.pyw`" " + ($args -join ' ')).Trim()
$shortcut.WorkingDirectory = $repo
$shortcut.Description = 'Agent Monitor: Claude / Codex / Antigravity usage and running agents'
$shortcut.Save()
Write-Output "Created $link"
