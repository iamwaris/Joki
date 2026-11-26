#!/bin/bash
# Sets up Harvey's three background jobs on a Mac (the Windows "Harvey Run",
# "Harvey Alerts" and "Harvey Daily Report" tasks). Run once, after Harvey's
# .venv is built:  bash ~/Harvey/addons/mac/install_mac_services.sh
# Undo with:       bash ~/Harvey/addons/mac/install_mac_services.sh --remove
set -e
H="$HOME/Harvey"; A="$H/addons"; LA="$HOME/Library/LaunchAgents"
PY="$H/.venv/bin/python"
PATHS="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
mkdir -p "$LA"

for n in run alerts report; do
  launchctl bootout "gui/$(id -u)/com.harvey.$n" 2>/dev/null || true
  rm -f "$LA/com.harvey.$n.plist"
done
if [ "$1" = "--remove" ]; then echo "Removed Harvey's background jobs."; exit 0; fi

[ -x "$PY" ] || { echo "No $PY yet: build the .venv first (MAC-SETUP.txt step 3)."; exit 1; }
[ -x "$H/.venv/bin/harvey" ] || { echo "harvey command missing in the .venv: run 'uv pip install -e .' in ~/Harvey."; exit 1; }

env_block() {
  cat <<EOF
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$PATHS</string>
    <key>PYTHONIOENCODING</key><string>utf-8</string>
    <key>HARVEY_HOME</key><string>$H</string>
  </dict>
  <key>WorkingDirectory</key><string>$H</string>
EOF
}

# 1. Harvey itself: starts at login, restarts if it stops, keeps the Mac awake while running.
cat > "$LA/com.harvey.run.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.harvey.run</string>
  <key>ProgramArguments</key>
  <array><string>/usr/bin/caffeinate</string><string>-i</string><string>$H/.venv/bin/harvey</string><string>run</string></array>
$(env_block)
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>StandardOutPath</key><string>$A/harvey-run.log</string>
  <key>StandardErrorPath</key><string>$A/harvey-run.log</string>
</dict></plist>
EOF

# 2. Alerts + hourly service check: every 30 minutes.
cat > "$LA/com.harvey.alerts.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.harvey.alerts</string>
  <key>ProgramArguments</key>
  <array><string>$PY</string><string>$A/notify_pending.py</string></array>
$(env_block)
  <key>StartInterval</key><integer>1800</integer>
  <key>StandardOutPath</key><string>$A/notify.out.log</string>
  <key>StandardErrorPath</key><string>$A/notify.out.log</string>
</dict></plist>
EOF

# 3. Daily report: 9 PM (Mac's own time zone).
cat > "$LA/com.harvey.report.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.harvey.report</string>
  <key>ProgramArguments</key>
  <array><string>$PY</string><string>$A/daily_report.py</string></array>
$(env_block)
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>21</integer><key>Minute</key><integer>0</integer></dict>
  <key>StandardOutPath</key><string>$A/report.out.log</string>
  <key>StandardErrorPath</key><string>$A/report.out.log</string>
</dict></plist>
EOF

for n in run alerts report; do
  launchctl bootstrap "gui/$(id -u)" "$LA/com.harvey.$n.plist"
done
echo "Harvey's background jobs are installed:"
launchctl list | grep com.harvey || true
echo "Harvey's log: $A/harvey-run.log   (tail -f it to watch)"
