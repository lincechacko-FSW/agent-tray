#!/usr/bin/env bash
# install.sh / --uninstall under a throwaway HOME, with pkill, gtk-launch, sudo and the dock settings stubbed.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/home" "$T/bin"
for c in pkill pgrep gtk-launch sudo update-desktop-database; do
  printf '#!/bin/sh\necho "%s $*" >> "%s/calls"\n' "$c" "$T" > "$T/bin/$c"
  chmod +x "$T/bin/$c"
done
echo 'exit 1' >> "$T/bin/pgrep"        # "nothing running": the stop loop must not wait on the real tray
run() { HOME="$T/home" PATH="$T/bin:$PATH" GSETTINGS_BACKEND=memory XDG_CACHE_HOME="$T/home/.cache" bash "$REPO/install.sh" "$@"; }
fail() { echo "FAIL: $*"; exit 1; }
ID=io.github.lincechacko.AgentTray
A="$T/home/.local/share/applications/$ID.desktop"
S="$T/home/.config/autostart/$ID.desktop"

# Leftovers of an older install get cleaned up.
mkdir -p "$T/home/.local/share/applications" "$T/home/.config/autostart"
touch "$T/home/.local/share/applications/agent-tray.desktop" "$T/home/.config/autostart/claude-tray.desktop"

run --bogus >/dev/null 2>&1 && fail "unknown option must not install"
[[ -f "$A" ]] && fail "unknown option installed anyway"

run >/dev/null
[[ ! -e "$T/home/.local/share/applications/agent-tray.desktop" && ! -e "$T/home/.config/autostart/claude-tray.desktop" ]] \
  || fail "old entries not removed"
[[ -f "$A" && -f "$S" ]] || fail "desktop files not written"
desktop-file-validate "$A" || fail "menu entry invalid"
desktop-file-validate "$S" || fail "autostart entry invalid"
grep -q "Exec=.*--background" "$S" || fail "autostart must start tray-only"
grep -q -- "--background" "$A" && fail "menu entry must open the window"
grep -q "^Icon=$REPO/icons/agent-tray.svg" "$A" && [[ -f "$REPO/icons/agent-tray.svg" ]] || fail "icon missing"
grep -q "StartupWMClass=$ID" "$A" || fail "StartupWMClass missing"
[[ -L "$T/home/.local/bin/agent-tray" ]] || fail "launcher symlink missing"
grep -q "agent_tray_hook.py --hook" "$T/home/.claude/settings.json" || fail "hooks not installed"
grep -q "^gtk-launch $ID" "$T/calls" || fail "not started via the desktop entry"
grep -q "^pkill" "$T/calls" || fail "running copy not stopped"
grep -q "StartupNotify=false" "$S" || fail "autostart must not show a busy cursor"

run --no-pin >/dev/null                 # second install: still one hook per event
n=$(grep -o "agent_tray_hook.py --hook" "$T/home/.claude/settings.json" | wc -l)
[[ "$n" == 5 ]] || fail "expected 5 hook entries after reinstall, got $n"

run --uninstall >/dev/null
[[ ! -e "$A" && ! -e "$S" && ! -e "$T/home/.local/bin/agent-tray" ]] || fail "uninstall left files"
grep -q "agent_tray_hook.py --hook" "$T/home/.claude/settings.json" && fail "uninstall left hooks"
# The stop pattern: every way the app runs, and nothing else (pkill/pgrep are stubbed above, so check it here).
PAT="$(sed -n "s/^RUNNING='\\(.*\\)'$/\\1/p" "$REPO/install.sh")"
[[ -n "$PAT" ]] || fail "RUNNING pattern not found in install.sh"
for c in "/usr/bin/python3 /r/agent_tray.py --background" "/usr/bin/python3 /r/agent_tray.py" \
         "python3 /h/.local/bin/agent-tray" "python3 /h/.local/bin/agent-tray --foreground" "python3 /r/claude_tray.py"; do
  echo "$c" | grep -qE "$PAT" || fail "stop pattern misses: $c"
done
for c in "/usr/bin/python3 /r/agent_tray.py --hook" "/usr/bin/python3 -I -S /r/agent_tray_hook.py --hook" "/usr/bin/python3 /r/agent_tray.py --dump" \
         "python3 /r/claude-tray/tests/test_agent_tray.py"; do
  echo "$c" | grep -qE "$PAT" && fail "stop pattern wrongly matches: $c"
done
echo "install.sh test passed"
