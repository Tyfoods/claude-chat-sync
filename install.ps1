# Installs the account switcher (a Start menu shortcut) and the sidebar skill. Safe to run again.
# Add -Background to also install the scheduled task that copies chats every 60 seconds. Only signing out and in inside
# Claude needs it; the switcher does its own copying. Leave it out on a managed work computer.
param([switch]$Background)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$pyw = (Get-Command pythonw).Source
$skill = Join-Path $HOME '.claude\skills\claude-sync-sidebar'
New-Item -ItemType Directory -Force $skill | Out-Null
Copy-Item (Join-Path $here 'skills\claude-sync-sidebar\SKILL.md') (Join-Path $skill 'SKILL.md') -Force
$state = Join-Path $env:USERPROFILE '.claude-chat-index'
New-Item -ItemType Directory -Force $state | Out-Null
$link = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path ([Environment]::GetFolderPath('Programs')) 'Switch Claude Account.lnk'))
$link.TargetPath = $pyw
$link.Arguments = "-I `"$here\switch_claude_account.py`""
$link.WorkingDirectory = $here
$link.Save()
"Installed Switch Claude Account in the Start menu."
"Sidebar skill installed: run /claude-sync-sidebar in Desktop after switching accounts."
if (-not $Background) { return }
$action = New-ScheduledTaskAction -Execute $pyw -Argument "-I -B `"$here\sync_claude_chats.py`" --apply" -WorkingDirectory $here
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName claude-chat-sync -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
"Installed the background copy. Check: Get-ScheduledTaskInfo claude-chat-sync"
