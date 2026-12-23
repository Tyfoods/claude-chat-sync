#!/bin/zsh
# Installs the account switcher (an app in ~/Applications) and the sidebar skill. Safe to run again.
# Add --background to also install the launch agent that copies chats every 60 seconds. Only signing out and in inside
# Claude needs it; the switcher does its own copying.
set -e
here=${0:A:h}
python=$(command -v python3)
state="$HOME/Library/Application Support/Claude Chat Index"
mkdir -p "$state" "$HOME/Applications"
skill="$HOME/.claude/skills/claude-sync-sidebar"
mkdir -p "$skill"
cp "$here/skills/claude-sync-sidebar/SKILL.md" "$skill/SKILL.md"
[ -f "$state/state.json" ] || print '{"logins": [], "seen": {}}' > "$state/state.json"
"$python" -I -c 'import tkinter' || { print "This Python has no window support (tkinter). Install Python from python.org, then run this again."; exit 1 }
app="$HOME/Applications/Switch Claude Account.app"
rm -rf "$app"
osacompile -o "$app" <<APPLESCRIPT
do shell script quoted form of "$python" & " -I " & quoted form of "$here/switch_claude_account.py" & " > /dev/null 2> " & quoted form of "$state/switch-errors.log" & " &"
APPLESCRIPT
print "Installed Switch Claude Account in ~/Applications."
print "Sidebar skill installed: run /claude-sync-sidebar in Desktop after switching accounts."
[ "$1" = "--background" ] || exit 0
plist="$HOME/Library/LaunchAgents/local.claude-chat-sync.plist"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>local.claude-chat-sync</string>
  <key>ProgramArguments</key><array><string>$python</string><string>-I</string><string>$here/sync_claude_chats.py</string><string>--apply</string></array>
  <key>StartInterval</key><integer>60</integer>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Standard</string>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>StandardErrorPath</key><string>$state/sync-errors.log</string>
</dict></plist>
PLIST
launchctl bootout "gui/$UID/local.claude-chat-sync" 2>/dev/null || true
# A copy in progress takes a moment to stop, and macOS refuses the new one until it has.
for _ in {1..60}; do launchctl print "gui/$UID/local.claude-chat-sync" > /dev/null 2>&1 || break; sleep 0.5; done
launchctl bootstrap "gui/$UID" "$plist"
print "Installed the background copy. Check: launchctl list | grep claude-chat-sync"
