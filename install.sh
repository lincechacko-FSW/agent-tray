#!/usr/bin/env bash
# Installs Agent Tray for this user: app-menu entry with its icon, dock pin, login autostart (top-bar icon only)
# and Claude Code hooks. Options: --no-pin (don't pin to the dock), --uninstall (remove all of it).
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
APP="$DIR/agent_tray.py"
ID=io.github.lincechacko.AgentTray
APPS=~/.local/share/applications
AUTO=~/.config/autostart

MODE="${1:-}"
case "$MODE" in
  ""|--no-pin|--uninstall) ;;
  *) echo "Unknown option: $MODE (use --no-pin or --uninstall)" >&2; exit 2 ;;
esac

# The app itself (agent_tray.py, the agent-tray symlink, or the old claude names), not --hook runs or other files.
RUNNING='^(/usr/bin/)?python3 \S*/(agent|claude)([-_]tray\.py|-tray)( --(back|fore)ground)?$'

stop_running() {
  pkill -f "$RUNNING" 2>/dev/null || true
  for _ in $(seq 30); do                 # let it release its D-Bus name before a new copy starts
    pgrep -f "$RUNNING" >/dev/null || return 0
    sleep 0.1
  done
  pkill -KILL -f "$RUNNING" 2>/dev/null || true
}

remove_entries() {
  # Current and older menu/autostart entries and the launcher symlink.
  rm -f "$APPS/$ID.desktop" "$AUTO/$ID.desktop" "$APPS/agent-tray.desktop" "$AUTO/agent-tray.desktop" \
        ~/.local/bin/agent-tray ~/.local/bin/claude-tray "$AUTO/claude-tray.desktop" "$APPS/claude-tray.desktop"
}

if [[ "$MODE" == "--uninstall" ]]; then
  stop_running
  python3 "$APP" --remove-hooks || true
  python3 "$APP" --unpin || true
  remove_entries
  update-desktop-database "$APPS" 2>/dev/null || true
  echo "Agent Tray removed. Settings and cache are kept in ~/.cache/agent-tray (delete it to reset)."
  if left=$(tmux -L agent-tray list-sessions 2>/dev/null) && [[ -n "$left" ]]; then
    echo "Sessions opened in its window are still running in tmux. To stop them all: tmux -L agent-tray kill-server"
  fi
  exit 0
fi

# Top-bar icon (AppIndicator), embedded terminals (VTE) and the tmux they run in; only what's missing.
if ! python3 -c "import gi; gi.require_version('AyatanaAppIndicator3','0.1')" 2>/dev/null; then
  sudo apt install -y gir1.2-ayatanaappindicator3-0.1
fi
need=()        # optional: without them sessions open in gnome-terminal instead of the window
python3 -c "import gi; gi.require_version('Vte','2.91')" 2>/dev/null || need+=(gir1.2-vte-2.91)
command -v tmux >/dev/null || need+=(tmux)
if (( ${#need[@]} )) && ! sudo apt install -y "${need[@]}"; then
  echo "Could not install ${need[*]}; Agent Tray will open sessions in gnome-terminal instead of its window." >&2
fi

stop_running
remove_entries
rm -rf ~/.cache/claude-tray

chmod +x "$APP"
mkdir -p ~/.local/bin "$AUTO" "$APPS"
ln -sf "$APP" ~/.local/bin/agent-tray

entry() {
  # $1 = extra Exec arguments, $2 = StartupNotify (no window at login, so no busy cursor)
  cat <<EOF
[Desktop Entry]
Type=Application
Name=Agent Tray
Comment=Claude Code and Codex sessions: top-bar icon and a window with tabs and split view
Exec=/usr/bin/python3 "$APP"$1
Icon=$DIR/icons/agent-tray.svg
StartupWMClass=$ID
StartupNotify=$2
Terminal=false
Categories=Development;
Keywords=claude;codex;chatgpt;agent;session;
EOF
}
entry "" true > "$APPS/$ID.desktop"
{ entry " --background" false; echo "X-GNOME-Autostart-enabled=true"; } > "$AUTO/$ID.desktop"
update-desktop-database "$APPS" 2>/dev/null || true

if [[ "$MODE" != "--no-pin" ]]; then
  python3 "$APP" --pin || true
fi

# Claude Code hooks give the tray exact busy / idle / waiting status (backup: settings.json.agent-tray-backup).
python3 "$APP" --install-hooks

# Start it now with its window open, the same way the menu entry does.
gtk-launch "$ID" </dev/null >/dev/null 2>&1 || setsid /usr/bin/python3 "$APP" </dev/null >/dev/null 2>&1 &
echo "Agent Tray is installed: find it in the app menu and the dock. The top-bar icon also starts at login."
