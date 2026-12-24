# agent-tray

A Linux top-bar indicator for AI coding agents: **Claude Code** and **ChatGPT / Codex**. See every running session, the model it uses, how much context is left, token usage, time spent and your ChatGPT plan limits. Get popups with a soft chime when a task finishes or context runs low, and open, resume or start sessions in the app's own window, with tabs and up to four sessions side by side.

> Unofficial community tool. Not affiliated with or endorsed by Anthropic or OpenAI. All icons (the ✨ AI sparkle, the orange spark and the teal hexagon) are drawn for this project and are not either company's logo.

## Quick start

```bash
git clone https://github.com/lincechacko-FSW/agent-tray.git
cd agent-tray
bash install.sh
```

The icon appears in the top bar. Click it to see your sessions. It starts automatically at every login.

## Supported agents

| Agent | What it reads | Running detection |
|---|---|---|
| **Claude Code** (CLI) | Claude Code **hooks** (installed by `install.sh`), `~/.claude/sessions/` and `~/.claude/projects/` | **Exact** from hooks: busy when you send a message, ⏳ waiting at a permission prompt, idle when Claude finishes. Without hooks it uses Claude's status file, or as a last resort **estimates** busy / idle from CPU (shown as "status estimated"; estimates never trigger popups) |
| **ChatGPT desktop app** (coding threads) | `~/.codex/state_*.sqlite` (read-only) and `~/.codex/sessions/` | **Busy** while a turn is running; **open exactly** while the app's background service keeps the thread's file open (falls back to "used in the last 30 min while the app runs" if that can't be read) |
| **Codex CLI** | Same `~/.codex/` folder | Busy while a turn is running; **open** only while an interactive `codex` process runs the thread (holds its file open, or runs in that folder). The shared `codex app-server` service doesn't count: it also keeps files of closed CLI threads open |

ChatGPT **web / chat** conversations live on OpenAI's servers and are not shown. Only coding threads saved in `~/.codex` are.

## Features

### Each agent has its own colour and logo
| Agent | Colour | Logo | Where you see it |
|---|---|---|---|
| **Claude Code** | 🟠 orange | orange spark | menu section header, 🟠 before each session, orange gauge ring, card stripe, tint and logo |
| **ChatGPT / Codex** | 🟢 teal | teal hexagon | menu section header, 🟢 before each session, teal gauge ring, card stripe, tint, logo and button |

Status is shown separately, by ⚡ busy / 💤 idle / ⏳ waiting in the menu and the status pill on each card.

### Top-bar icon
- **Always there:** a lavender ✨ AI sparkle in a faint orbit ring on a starry navy badge, with the number of running sessions next to it. It turns grey when nothing is running.
- **Space-themed animations** for every agent:

  | Event | Icon | Text next to icon (4 s) |
  |---|---|---|
  | New session opens | 🚀 A rocket launches through streaking stars, then the sparkle spins in | `🚀 poc-28 launched` |
  | A session starts working | 💥 The sparkle flares and a shock ring expands in the agent's colour (🟠 / 🟢) | `⚡ poc-28 working` |
  | Sessions busy | 🛰 A satellite orbits the sparkle in the busy agent's colour: 🟠 orange for Claude, 🟢 teal for ChatGPT, two satellites when both are busy | |
  | Session finishes a task | ✅ A green planet with a ✓ appears in a starburst ("mission complete") | `✓ poc-28 done` |
  | Session closed | 🌒 The sparkle sinks, greys out and fades | `✕ poc-28 closed` |
  | Context warn level used (80% by default) | Amber icon with a big **!** that pulses | `⚠ poc-28 ctx 82%` |
  | Context almost-full level used (95% by default) | Red icon with a big **!** that pulses | `⚠ poc-28 ctx 96%` |

- **Starts at login** automatically.

### Popups with a soft chime
| When | Popup |
|---|---|
| A task that ran 10 s or longer finishes | `✅ poc-28 finished` · `Claude Code · Took 2m 14s · opus-5-5 · 84% context left · ~/POC` |
| Claude stops to wait for you | `⏳ poc-28 needs attention` |
| Context warn level used (80% by default) | `⚠️ poc-28 context 82% full` · `consider /compact soon` |
| Context almost-full level used (95% by default) | `🔴 poc-28 context almost full` · `run /compact or start a new session` |
| ChatGPT 5-hour or weekly plan window passes 80% | `⚠️ ChatGPT 5-hour limit 82% used` · `Plan: plus · resets Tue 16:09` |

- Each popup plays a short bell chime made for this app. Session popups have a **Show session** button that shows that session, as clicking it in the sidebar does (if it has ended, just the window; a popup never restarts a session); the plan-limit popup has **Open Agent Tray**:

  | Popup | Chime |
  |---|---|
  | ✅ Task finished | 3 rising notes (E–B–E): "mission complete" |
  | ⚠️ / 🔴 Context filling up | 2 falling notes (G–D): gentle heads-up |
  | ⚠️ ChatGPT plan limit | 3 low notes (C–C–G): calm nudge |

- GNOME plays the chime at your normal volume, and keeps both popup and chime silent during **Do Not Disturb**. Turn **Popup chime** off in Preferences for silent popups.
- A new popup for the same session replaces the previous one.
- Context warnings fire once per level per session, and reset after `/compact` or `/clear` drops usage 10 points below the warn level (70% by default). Both levels are set in Preferences.
- Sent warnings are remembered in `~/.cache/agent-tray/prefs.json`, so restarting the app never repeats them.
- Sessions with no message in the last hour don't warn (e.g. a forgotten terminal); they warn once you use them again.
- Plan-limit popups fire once per window per reset period, also across restarts.

### Tray menu (click the icon)
```
 ✨  Agent Tray — 3 running · 2 busy
     Today 535k tokens · 14.8M cached
 ───────────────────────────────────────────────────────
 [spark]    CLAUDE CODE  ·  2 running
 ◔  🟠  gyrodriver       💤 idle · 15h 11m          ▸
 ◕  🟠  agent-tray       ⚡ busy · 28m               ▸
 ───────────────────────────────────────────────────────
 [hexagon]  CHATGPT · CODEX  ·  1 running  ·  plan 5h 5% · weekly 1% used
 ◔  🟢  Explain GNSS…    ⚡ busy · 28m               ▸
 ───────────────────────────────────────────────────────
 ↺  Resume a past session                           ▸     🟠 supervisor_main …   🟢 …
 ▦  Open Agent Tray…
 ↻  Refresh
 ⚙  Preferences
 ───────────────────────────────────────────────────────
 ⏻  Quit
```
Hover over a session to open its submenu:
```
 🧠  gpt-6.1-sol
 ▰▰▰▰▰▰▱▱▱▱  64% context left
 ⬆ 83k in  ·  ⬇ 6.4k out  ·  869k cached
 ⏱  running 19m · active 7m
 📍  open in ChatGPT app
 ────────────
 🖥  Show in Agent Tray          (sessions running in the Agent Tray window)
 ▶  Open copy in terminal      (sessions running in another terminal)
 💬  Open the ChatGPT app      (ChatGPT threads only)
 📁  Open folder
 📋  Copy resume command
 ────────────
 ⏹  End session…               (ChatGPT app threads: "Stop it in the ChatGPT app…")
```
- Sessions are grouped by agent under a header with the agent's logo. The ChatGPT header shows your plan usage.
- Each session has a **ring gauge icon** in its agent's colour, with the agent's mark inside. The ring fills with context used.
- **Resume a past session ▸** lists the last 10 ended sessions from both agents (🟠 Claude, 🟢 ChatGPT).
- The ChatGPT app often gives several threads the same name. Open threads with the same name in the same folder are listed **once** (the busy one, otherwise the most recently used), and same-named past threads get their first message and start time, e.g. `Study this project · "exit" · 23 Dec 12:22`. Claude sessions with the same name (often the same auto title) get their start date and time, e.g. `CSP implementation in CAN · 22 Dec 21:39`.

### The Agent Tray window
Open it from the app menu, the dock, or **Open Agent Tray…** in the icon menu.

```
┌ sidebar ─────────────────┬ tabs: ● fix the parser ⓧ  ● write docs ⓧ ── [✎ changes] [details] [▣ ▥ ▦] ┐
│ [Claude Code 3] [Codex 0]│ ┌ ● fix the parser ⓧ ──────────┐┌ ● write docs ⓧ ───────────────────────┐ │
│ + New Claude Code session│ │ claude                       ││ claude                                │ │
│ 🔍 Search sessions       │ │                              ││                                       │ │
│ Running                  │ │                              ││                                       │ │
│ ● fix the parser  here   │ │                              ││                                       │ │
│ ● gyrodriver  other term │ │                              ││                                       │ │
│ Past sessions            │ │                              ││                                       │ │
│ ○ old refactor  3h ago   │ │                              ││                                       │ │
│ ┌ card: model, context ┐ │ │                              ││                                       │ │
│ │ tokens, time, ⏹ end  │ │ │                              ││                                       │ │
│ └──────────────────────┘ │ └──────────────────────────────┘└───────────────────────────────────────┘ │
└──────────────────────────┴───────────────────────────────────────────────────────────────────────────┘
```

- **Spaces:** the two buttons at the top of the sidebar switch between Claude Code and ChatGPT · Codex sessions, each with a live count.
- **Past sessions** lists every past session Claude Code and Codex still keep (up to 200 each), newest first. The list scrolls; the search box above it (**Ctrl+Shift+F**, Esc clears) filters both lists by session name and folder.
- **Sessions run in tmux**, on the app's own tmux server (`tmux -L agent-tray`, never your own tmux). Closing the window or quitting the app leaves them running; after the app restarts, they come back as tabs.
- **Closing a tab or pane (ⓧ)** asks: **End session** stops the agent (the conversation stays resumable), **Keep running** hides the tab and leaves the session running in the background (it stays in the sidebar and the top-bar menu; click it to bring the tab back). A tab whose session already ended just closes. Middle-click (press the mouse wheel) on a tab or pane title does the same as ⓧ.
- **Click a session** in the sidebar to open it in a tab, or to jump to its tab if it's already open. Several sessions can be open at once.
  - An ended session is resumed in a new tab (`claude --resume <id>` / `codex resume <id>`).
  - A session running in another terminal shows its card with **Open copy**, which forks it into a tab once (`--fork-session` / `codex fork`). The original is untouched.
  - ChatGPT app threads have no terminal; clicking one brings up the ChatGPT app.
- **+ New session** asks for a folder and starts `claude` (or `codex`) there in a new tab.
- **Rearranging tabs:** drag a tab by its name to another place in the tab bar (an orange bar shows where it will go), or press **Ctrl+Shift+PgUp** / **Ctrl+Shift+PgDn** to move the current tab left or right. Alt+1…9 and Ctrl+PgUp/PgDn follow the new order. The order is kept when Agent Tray restarts (it's stored on each tmux session, so it ends with them, e.g. after a reboot).
- **Split view:** the three buttons at the top right show one session, two side by side, or four in a 2×2 grid. Clicking a tab puts it into the focused pane (or an empty one). In split views each pane has its own title bar with the session name and a red ⓧ right after it, so you close the pane you mean. Click a pane's name to type in it; the pane with the keyboard has an orange underline. Drag a tab, or a pane's name, onto another pane's title bar to show it there; if it's already on screen, the two panes swap.
- **Changes panel** (the ✎ button at the top right) on the right of the terminals: the files changed in the focused session's git repo, with + / − line counts, branch and ahead/behind. By default it's the repo Claude is working in now (else the start folder's); hover the title for its path. When a session has more than one repo (its start folder, folders added with `/add-dir`, and the folder Claude is in now), a ▾ button next to the title lists them: pick one to pin the panel to it for that session (the ▾ turns blue), or **Automatic** to follow Claude again. Type in **Filter files** to narrow the list by file or folder name (it searches every changed file, not only the first 500 shown; Esc clears it, and switching to another folder or repo clears it too). Click a file for its coloured diff; ← goes back to the same filtered list. It's read-only (no staging or committing). It refreshes when you switch session, when the agent finishes a turn, every few seconds while the agent is busy, on ↻, and when you come back to the window; nothing runs while the panel or the window is closed. If git takes more than 10 s (a huge repo), it stops and waits for ↻. It starts open on screens 1600 px or wider. Like any git command, listing changes runs the repo's own clean filters (Git LFS, for example); repo-configured diff programs (textconv, external diff) and fsmonitor hooks are turned off.
- **Your messages stand out**: the app's terminals show Claude Code's "your message" bar in blue instead of a grey that's almost black (only colours 236/237 of the 256-colour palette change; pick another colour in Preferences).
- **Preferences** (☰ menu at the top right, or **Preferences** in the icon menu): popup chime on or off, the context levels that warn (80%) and say "almost full" (95%), the terminal font, and the colour of your messages in the terminals. Changes apply at once to every open terminal and are saved. Zoom (Ctrl++ / Ctrl+−) multiplies the Preferences font size, and Ctrl+0 goes back to it. **About Agent Tray** in the same menu shows the version.
- **The card** at the bottom of the sidebar shows the focused session: model, context left, tokens, time, cost, and ⏹ **End session**. Hover the folder for the PID and where it runs. The ⓘ button hides it.
- When a session's agent exits, its tab says **This session has ended** with **Resume** (restarts it in the same tab) and **Close tab**.

Keys inside a terminal: **Shift+Enter** for a new line in the prompt, **Ctrl+Shift+C** / **Ctrl+Shift+V** to copy and paste, **Ctrl+Shift+W** to close the tab (same question as ⓧ). Drag to select text, or double-click a word or triple-click a line. Dragging past the top or bottom edge scrolls, and the mouse wheel, the arrow keys and PgUp/PgDn extend the selection, so long output can be copied in one go. The selection stays highlighted until **Ctrl+Shift+C** (or **Ctrl+C** / **Enter**) copies it; **Esc** drops it, and typing anything else drops it and goes to the agent. Middle-click in the terminal pastes text selected in other apps. The mouse wheel scrolls the session's history; while you're scrolled back, the first **Esc** returns to the bottom instead of reaching the agent. In a full-screen or mouse-capturing program, use **Shift+drag** instead (it only covers what's on screen).

Window keys, from anywhere in the window:

| Key | Does |
|---|---|
| **Ctrl+PgDn** / **Ctrl+PgUp** | Next / previous tab (in split view it goes into the focused pane) |
| **Ctrl+Shift+PgUp** / **Ctrl+Shift+PgDn** | Move the current tab left / right |
| **Alt+1** … **Alt+8**, **Alt+9** | Tab 1 to 8, last tab (not on layouts where digits need Shift, such as AZERTY) |
| **Ctrl+Shift+A** | Next session in this window waiting for your permission (⏳), Claude Code and Codex |
| **Ctrl++** / **Ctrl+−** / **Ctrl+0**, or **Ctrl+wheel** | Bigger / smaller / normal text in all terminals (remembered) |
| **Ctrl+Shift+F** | Session search box |

These keys don't reach Claude Code or Codex; every other key, apart from the terminal keys above, does, including Ctrl+B and Esc (unless you've scrolled back or selected text, see above). **Ctrl+−** zooms out; for undo in Claude Code use **Ctrl+Shift+−** (Ctrl+_).

Sessions in the window start through a login shell (`bash -l`), so they get what `~/.profile` sets, not what only `~/.bashrc` sets. Put PATH, proxy or `ANTHROPIC_*` variables the agents need in `~/.profile`. Each session runs in its own systemd scope, like a terminal tab, so the system can't kill them all at once under memory pressure.

Without `tmux` or `gir1.2-vte-2.91`, the window still lists sessions, and opening one starts it in `gnome-terminal` as before.

### Light on resources
- Reads only the lines added to session files since the last check
- Reads the Codex database only when it changes, and opens it read-only
- Watches the Claude sessions folder for changes (inotify), so it updates the moment a session starts or stops
- Redraws only when something changed. Animation timers only run during an event animation or while a session is busy (the orbit), so the app uses no CPU when idle
- No pip dependencies

### Private by design
- Reads only the files Claude Code and ChatGPT / Codex already save in `~/.claude/` and `~/.codex/`
- Never reads `~/.codex/auth.json` or any credentials
- Makes no network requests and uses **no tokens**
- Session data never leaves your machine

## Supported systems

| System | Status |
|---|---|
| Ubuntu 22.04 / 24.04 (GNOME) | ✅ Tested, everything works |
| Ubuntu 25.04+ | ⚠️ Works, but **Open session** needs `gnome-terminal` (`sudo apt install gnome-terminal`), because the default terminal there is Ptyxis |
| Other GNOME distros (Fedora, Arch…) | ⚠️ Install the tray library and the AppIndicator extension yourself; `install.sh` only supports `apt` |
| KDE / XFCE / Cinnamon / MATE | ⚠️ Icon, menu and popups should work; **Open session** needs `gnome-terminal` installed |

### Requirements

- Linux with a desktop that shows AppIndicator / StatusNotifier tray icons. Tested on **Ubuntu 24.04 (GNOME, Wayland)**.
  - GNOME needs the **AppIndicator** extension. Ubuntu has it enabled by default (`ubuntu-appindicators@ubuntu.com`).
  - KDE, XFCE, Cinnamon and MATE support tray icons out of the box.
- Python 3.10+ with PyGObject (GTK 3). Preinstalled on Ubuntu.
- `gir1.2-ayatanaappindicator3-0.1`, `gir1.2-vte-2.91` and `tmux`. `install.sh` installs them.
- `gnome-terminal`, used by **Open copy in terminal** in the icon menu.
- `git`, for the Changes panel (optional; without it the panel says so).
- A desktop notification service for popups (built into GNOME, KDE and most desktops).
- At least one agent:
  - [Claude Code](https://docs.claude.com/en/docs/claude-code), with sessions in `~/.claude/`
  - the ChatGPT desktop app or the Codex CLI (standalone install in `~/.codex/packages/standalone`, or `npm i -g @openai/codex`), with threads in `~/.codex/`

## Install

```bash
git clone https://github.com/lincechacko-FSW/agent-tray.git
cd agent-tray
bash install.sh
```

`install.sh` will:
1. Install what's missing with `apt` (asks for your sudo password): the tray-icon library, `gir1.2-vte-2.91` for the embedded terminals, and `tmux`
2. Stop any running copy, and remove an old `claude-tray` or `agent-tray` install if there is one
3. Add an app-menu entry (**Agent Tray**) with its own icon, and pin it to the dock (skip the pin with `bash install.sh --no-pin`)
4. Start the top-bar icon automatically at login (icon only, no window)
5. Add Claude Code **hooks** to `~/.claude/settings.json` for exact session status (your other settings are kept, and a backup is saved as `settings.json.agent-tray-backup`)
6. Add an `agent-tray` command in `~/.local/bin`
7. Start it now

Opening **Agent Tray** from the app menu or the dock while it's already running brings up its window; it never starts a second copy.

> Hooks apply to Claude sessions **started or resumed after** installing. Restart open sessions (`/exit`, then `claude --resume`) to get exact status there.

> Autostart points at the folder you ran `install.sh` from. If you move the folder, run `bash install.sh` again.

## Usage

| Action | How |
|---|---|
| Start | `agent-tray`, or open **Agent Tray** from the app menu |
| See sessions | Click the icon in the top bar |
| See one session's details | Icon menu, then hover over the session |
| Open the window | App menu or dock; icon menu, then **Open Agent Tray…**; middle-click the icon; or **Show session** / **Open Agent Tray** on a popup |
| Close the window | ✕ at the top-right (sessions keep running; the icon stays in the top bar) |
| Switch between Claude and ChatGPT / Codex | The two space buttons at the top of the sidebar |
| Start a new session | **+ New session** in the sidebar, then pick a folder |
| Find a session | Type in the search box above the sidebar lists (**Ctrl+Shift+F**); Esc clears it |
| Resume an ended session | Click it under **Past sessions** (opens in a tab; type in the search box to find it), or icon menu, then **Resume a past session ▸** (opens a terminal window) |
| Open a running session | Click it in the sidebar. Sessions from another terminal get **Open copy** (a forked copy) |
| See what a session changed | ✎ at the top right of the window opens the **Changes** panel; type in **Filter files** to find one, click a file for its diff. ▾ next to its title switches between the session's repos |
| Show 1, 2 or 4 sessions at once | The split buttons at the top right of the window |
| Bring up the ChatGPT app | ↗ on a ChatGPT card, the **CHATGPT** menu header, or **Open the ChatGPT app** in a thread's submenu |
| Open the project folder | 📁 on a card, or icon menu, then session, then **Open folder** |
| Copy the resume command | 📋 on a card, or icon menu, then session, then **Copy resume command** |
| Close a tab or pane | ⓧ (or middle-click) on the tab or the pane's title bar, then **End session** or **Keep running** |
| End a running session | ⓧ on its tab or pane, then **End session**; ⏹ at the far right of a running card; or icon menu, then session, then **⏹ End session…** (asks first; the conversation stays resumable) |
| Refresh now | ↻ in the window's title bar, or icon menu, then **Refresh** |
| Stop | Icon menu, then **Quit** |

Closing the terminal you started it from doesn't stop the app, and starting it twice won't add a second icon. Resume terminals always open as new windows, whichever way the app was started.

### Ending a session
**⏹ End session…** in a session's submenu, or ⏹ on the session card in the window, stops that agent process after you confirm:
- It sends a normal stop (SIGTERM) so the agent exits cleanly. If it is still running after 5 s (`END_GRACE_S`), it asks before a **Force stop** (SIGKILL).
- Right before stopping, it re-checks that the PID still belongs to the same `claude` / `codex` process, so a recycled PID is never hit.
- Works for Claude Code sessions and Codex CLI sessions (when one `codex` process runs in that folder). Threads inside the **ChatGPT app** share one process, so for those the item opens the app instead.
- The conversation is saved, and the session moves to **Resume a past session**.

**ⓧ on a tab or pane, then End session** closes the session's tmux session instead: the agent gets a hang-up and exits, the same as closing a terminal window. The conversation is saved the same way.

### Command-line options

```bash
agent-tray                # start with the window open (or, if running, open it); detaches from the terminal
agent-tray --background   # start with only the top-bar icon, no window (used at login)
agent-tray --foreground   # stay attached to the terminal and print logs
agent-tray --pin          # pin Agent Tray to the dock (--unpin removes it)
agent-tray --dump         # print the current session data (both agents) as JSON and exit
agent-tray --version      # print the version and exit
agent-tray --install-hooks   # add the Claude Code status hooks to ~/.claude/settings.json
agent-tray --remove-hooks    # remove them again (other settings are kept)
```

Background logs go to `~/.cache/agent-tray/agent-tray.log`.

## Updating

```bash
cd agent-tray
git pull
bash install.sh
```

## Settings

Sound, the context warning levels, the terminal font and the message colour are in **Preferences**. For the rest, edit these constants in `agent_tray.py` (search for the name), then restart the app.

| Setting | Default | What it does |
|---|---|---|
| `NOTIFY_MIN_S` | `10` | Only show a finished-task popup for tasks that ran at least this many seconds |
| `LABEL_FLASH_S` | `4` | Seconds the event text stays next to the icon |
| `WARN_ACTIVE_S` | `3600` | Context warnings only for sessions with a message in the last this-many seconds |
| `LIMIT_WARN` | `0.80` | ChatGPT plan window usage (fraction) that triggers a popup |
| `END_GRACE_S` | `5` | Seconds to wait after **End session** before offering **Force stop** |
| `CLAUDE_STALE_S` | `180` | A hook-"busy" Claude session quiet this long is shown idle (the turn was interrupted with Esc) |
| `CLAUDE_BUSY_CPU` | `0.015` | For Claude sessions without a status file: CPU share above which the session counts as busy |
| `CODEX_ACTIVE_S` | `1800` | A ChatGPT / Codex thread counts as open if used this recently while its app runs |
| `CODEX_STALE_S` | `600` | An unfinished ChatGPT / Codex turn with no activity for this long stops counting as busy |
| `POLL_S` | `3` | Seconds between checks of live sessions |
| `SLOW_S` | `30` | Seconds between rescans for ended Claude sessions and today's totals |
| `IDLE_GAP_S` | `300` | Gaps between messages longer than this don't count as active time |
| `ENDED_SHOWN` | `10` | Past sessions in the icon menu |
| `HISTORY_MAX` | `200` | Past sessions per agent in the window's sidebar (also how many Codex threads are read) |
| `ANIM_MS` | see file | Frame speed of each icon animation in milliseconds (`orbit` = busy satellite, default 200) |

## What the numbers mean

- **Context left:** the size of the last request compared with the model's context window (Claude: 200k, or 1M for `[1m]` models; ChatGPT: the window the app reports, e.g. 258k). It shows how full the conversation is, not your plan quota.
- **Active time:** the time between messages, not counting gaps longer than 5 minutes.
- **Took (popup):** how long the session was busy, from each agent's own timestamps.
- **Today:** tokens from all sessions of both agents since local midnight. Cache reads are shown separately because they are much larger and cheaper.
- **ChatGPT plan:** the 5-hour and weekly usage the ChatGPT app last reported, with reset times.
- **Claude plan limits** (5-hour and weekly) are not stored on your machine, so they can't be shown. Run `/usage` inside Claude Code to see them.

## How it works

**Claude Code** writes:
- `~/.claude/sessions/<pid>.json`: one file per open session, with name, folder, start time, and busy/idle status with a timestamp. The app checks each PID is still alive to spot stale files.
- `~/.claude/projects/<project>/<session-id>.jsonl`: each session's history, with the model and token usage of every response. Subagent histories are in `<session-id>/subagents/`.

**Agent Tray's Claude hooks** (`agent_tray_hook.py`, a small standard-library-only script that takes about 15 ms per event) write `~/.cache/agent-tray/claude/<session-id>.json`:
- `UserPromptSubmit` → busy (and remembers when the turn started)
- `Notification` with `permission_prompt` → ⏳ waiting ("needs attention" popup)
- `Stop` → idle ("finished" popup, exactly once per turn)
- `SessionEnd` → the file is removed

`Stop` doesn't fire when you interrupt a turn with Esc, so a "busy" session whose process stays quiet for 3 minutes is shown idle (without a popup).

**ChatGPT / Codex** writes:
- `~/.codex/state_*.sqlite`: the thread list (title, folder, model, last update). The app opens it read-only.
- `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`: each thread's events. Turn start and finish give busy/idle; token events give usage, context window and plan limits.

A background thread reads both, and passes a snapshot to the GTK main thread only when something changed. The main thread compares each snapshot with the previous one to detect started, finished and closed sessions. It then plays the icon animation, shows the text next to the icon, and sends the popup through `org.freedesktop.Notifications` with its chime attached (`sound-file`). The chimes are generated once with Python's `wave` module into `~/.cache/agent-tray/`.

Icon frames are small SVGs generated once into `~/.cache/agent-tray/`.

## Uninstall

```bash
bash install.sh --uninstall
```

This stops the app and removes the hooks, the dock pin, the menu and autostart entries, and the `agent-tray` command. Settings stay in `~/.cache/agent-tray`; delete that folder too for a clean reset.

> The hooks and menu entry point at the folder you installed from. Uninstall **before** deleting or moving that folder, otherwise every Claude Code event shows a hook error.

## Troubleshooting

- **No icon appears:** on GNOME, check the AppIndicator extension is enabled with `gnome-extensions list --enabled | grep -i appindicator`.
- **`Namespace AyatanaAppIndicator3 not available`:** run `sudo apt install gir1.2-ayatanaappindicator3-0.1`.
- **No popups:** check that **Do Not Disturb** is off, and that the task ran longer than `NOTIFY_MIN_S` seconds.
- **No chime:** check that **Popup chime** is on in Preferences, that system sounds are on (Settings, then Sound, then Alert sound), and that Do Not Disturb is off.
- **A Claude session says "status estimated":** it isn't using the hooks yet (it was started before they were installed, or they were removed). Restart it (`/exit`, then `claude --resume`), or run `agent-tray --install-hooks`. Estimated sessions never trigger popups.
- **A popup you didn't expect:** every popup is logged with its time in `~/.cache/agent-tray/agent-tray.log`.
- **ChatGPT threads don't show:** check that `~/.codex/` exists and has a `state_*.sqlite` file, and run `agent-tray --dump` to see what the app reads.
- **No icon, or after an update:** run `bash install.sh`. Startup errors are in `~/.cache/agent-tray/agent-tray.log`.
- **Open session does nothing:** check that `gnome-terminal` is installed (`which gnome-terminal`), then look in `~/.cache/agent-tray/agent-tray.log` for the error.
- **End session says "No codex process is running in this folder":** that Codex CLI thread isn't running in any terminal any more. Refresh the menu; it should be under **Resume a past session**.
- **Resume says the conversation was not found:** the project folder was moved or deleted, and Claude Code finds sessions by folder.
- **Anything else:** run `agent-tray --foreground` to see errors in the terminal. Quit the running copy first.

## Roadmap

- More agents (Gemini CLI, Aider…)
- Support more terminals (Ptyxis, Konsole, xfce4-terminal, Kitty…) for **Open session**
- `install.sh` support for `dnf` and `pacman`
