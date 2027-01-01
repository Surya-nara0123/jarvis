# Jarvis

**A voice-first home assistant for your Linux desktop (and now macOS), powered by Claude.**

Say "Hey Bob" (or any wake word you like) and talk. Jarvis hears you, thinks with Claude (using Claude Code's real tools: shell, files, web search, and your connected services), answers out loud in a natural voice, and shows the details on a fullscreen dashboard. A small animated orb in the corner of the screen shows what it's doing. Long tasks run as background jobs with their own cards. Risky actions wait for your OK, which you can give with a click or by voice.

It runs on your laptop. Wake word detection, speech recognition and (by default) text to speech all happen locally. Only the conversation itself goes to Claude, plus the spoken text if you choose the ElevenLabs voice.

> Built and tested on Arch Linux with GNOME on Wayland. Other distributions and desktops should work with small changes. See [Other distros](#other-distributions-and-desktops).
>
> **macOS:** the `mac` branch adds macOS 13+ support (Apple Silicon and Intel). It is not yet tested on a real Mac. See [macOS](#macos).

---

## Contents

- [macOS](#macos)
- [What it can do](#what-it-can-do)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Install](#install)
- [First run](#first-run)
- [Talking to it](#talking-to-it)
- [The dashboard](#the-dashboard)
- [The orb](#the-orb)
- [Background jobs](#background-jobs)
- [Approvals and permission modes](#approvals-and-permission-modes)
- [Voices (text to speech)](#voices-text-to-speech)
- [Connectors (Gmail, Calendar, and more)](#connectors-gmail-calendar-and-more)
- [Command line](#command-line)
- [Configuration reference](#configuration-reference)
- [Files and folders](#files-and-folders)
- [Performance and power](#performance-and-power)
- [Privacy and security](#privacy-and-security)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [Other distributions and desktops](#other-distributions-and-desktops)
- [FAQ](#faq)
- [License](#license)

---

## macOS

> **Status: ported, not yet tested on a real Mac.** This branch (`mac`) runs the same code on macOS 13 or later (Apple Silicon and Intel) through a small platform layer, `jarvis_platform.py`. The macOS parts were written against Apple's documented APIs. On Linux, the pure-Python parts were checked with unit tests (`tests/`), and the Linux path still works as before. Anything that needs a real Mac is marked **untested** below.

### Install on a Mac

```bash
# Homebrew from https://brew.sh first, then:
brew install python@3.12 portaudio
git clone -b mac https://github.com/Surya-nara0123/jarvis ~/.local/share/jarvis
cd ~/.local/share/jarvis
./install-macos.sh
```

If you haven't used Claude Code on the Mac yet, install it and sign in once: `curl -fsSL https://claude.ai/install.sh | bash && claude`.

What `install-macos.sh` does:
1. Checks for Homebrew and Python 3.12 or newer. It never runs `brew` or `sudo` itself; if something is missing, it prints the command for you to run. PortAudio from Homebrew is optional, because the `sounddevice` wheel bundles its own copy.
2. Creates **one** virtual environment, `~/.local/share/jarvis/voice`, and installs `requirements-macos.txt` into it. On macOS this environment runs everything: the voice service, the orb, the dashboard and the `jarvis` command. macOS's own `/usr/bin/python3` is too old. `piper-tts` is installed only if pip has a build for your Mac. Without it, the fallback voice is macOS's own `say`.
3. Downloads the same Kokoro and Piper voices as `install.sh`. Whisper models download themselves on first start.
4. Writes `~/.config/jarvis/config.toml` if you don't have one, and installs `jarvis` to `~/.local/bin`. Add that folder to your `PATH` in `~/.zshrc` if it isn't there already.
5. Fills the real paths into `macos/com.jarvis.voice.plist` and `macos/com.jarvis.orb.plist`, installs them to `~/Library/LaunchAgents`, and starts them with `launchctl bootstrap gui/$(id -u)`. They start at login (`RunAtLoad`), restart if they stop (`KeepAlive`), and log to `~/Library/Logs/Jarvis/`.

**Paths are the same as on Linux**: code and models in `~/.local/share/jarvis`, settings in `~/.config/jarvis`, live state in `~/.local/state/jarvis`. The `XDG_*_HOME` variables still override them. The only macOS-specific locations are `~/Library/LaunchAgents/com.jarvis.*.plist` and `~/Library/Logs/Jarvis/`.

### Permissions

macOS asks before an app can use the microphone or control other apps. You can review every permission in **System Settings → Privacy & Security**.

| Permission | Needed for | Granted to |
|---|---|---|
| **Microphone** | hearing you (required) | the Python that runs the voice service (shows as "Python" or "python3.12") |
| **Automation** (Music, Spotify, System Events) | media controls | the same Python. macOS asks the first time the assistant controls each app. |
| **Accessibility** | only the media-key fallback, used when neither Music nor Spotify is open | the same Python |
| **Notifications** | desktop notifications | "Script Editor", because `osascript` notifications show under that name. Allow them in System Settings → Notifications → Script Editor. |

**Microphone access and LaunchAgents (please read).** macOS gives microphone access to the *responsible* app. For the LaunchAgent, that is the Python program itself. For anything you run in Terminal, it is Terminal. So a `jarvis wake-test` from Terminal checks your microphone, but the permission it grants goes to Terminal, not to the service. To grant it to the service:
1. After installing, watch for a prompt asking to let "Python" use the microphone, and allow it.
2. If no prompt appears and `~/Library/Logs/Jarvis/voice.log` shows only silence, open **System Settings → Privacy & Security → Microphone** and switch on **Python**. If Python isn't listed, reset the permission and restart the service so macOS asks again:
   ```bash
   tccutil reset Microphone
   launchctl kickstart -k gui/$(id -u)/com.jarvis.voice
   ```
3. Homebrew Python updates can change the binary, which makes macOS ask again. After `brew upgrade python@3.12`, re-run `./install-macos.sh` so the environment points at the new Python.

### Running it

```bash
jarvis status                                          # is the voice service up?
jarvis ui                                              # the dashboard
tail -f ~/Library/Logs/Jarvis/voice.log               # what the voice service is doing
launchctl kickstart -k gui/$(id -u)/com.jarvis.voice   # restart the voice service (com.jarvis.orb for the orb)
launchctl print gui/$(id -u)/com.jarvis.voice          # launchd's view of it
```

To update: `cd ~/.local/share/jarvis && git pull && ./install-macos.sh` (it reloads both agents).

To uninstall:

```bash
launchctl bootout gui/$(id -u)/com.jarvis.voice; launchctl bootout gui/$(id -u)/com.jarvis.orb
rm ~/Library/LaunchAgents/com.jarvis.{voice,orb}.plist ~/.local/bin/jarvis
rm -rf ~/.local/share/jarvis ~/.local/state/jarvis ~/Library/Logs/Jarvis   # code, models, state, logs
rm -rf ~/.config/jarvis                                                    # your settings (optional)
```

### What's different on macOS

| | Linux | macOS |
|---|---|---|
| Microphone | `parec` (PipeWire/PulseAudio), 16 kHz | `sounddevice` (PortAudio/CoreAudio), 16 kHz mono int16 stream. If the device refuses 16 kHz, it records at the device's rate and resamples with a streaming low-pass filter. |
| Speaker and chimes | `paplay`, one process per sentence | `sounddevice` output streams, one per sentence, in the same two-stage pipeline. `stop()` aborts the stream, so speech still stops mid-word. |
| Music | `playerctl` (any MPRIS player) | AppleScript for **Music** and **Spotify**: play, pause, play-pause, next, previous, status. It controls whichever one is playing. If neither is open, it presses the system media key, which needs Accessibility. |
| Volume | `wpctl` | `osascript`: `set volume output volume N`, read with `output volume of (get volume settings)` |
| Open things | `gio open`, `gtk-launch` | `open` for URLs and files, `open -a Name` for apps, `open -b com.bundle.id` for bundle ids |
| Notifications | `notify-send` | `osascript` `display notification` (the text is passed as arguments, never pasted into the script) |
| Lock | `loginctl lock-session` | `SACLockScreenImmediate` from the private login framework (what Ctrl+Cmd+Q does). It falls back to `CGSession -suspend` on old macOS, then to `pmset displaysleepnow`. |
| Screen off / on | per-desktop DPMS | `pmset displaysleepnow` / `caffeinate -u` |
| Sleep | `systemctl suspend` | `pmset sleepnow` |
| Battery | `/sys/class/power_supply` | `pmset -g batt` |
| Power profile on the dashboard | `powerprofilesctl` | none (hidden) |
| Is the screen locked? | logind `LockedHint` | Quartz `CGSessionCopyCurrentDictionary()["CGSSessionScreenIsLocked"]`, with `ioreg` as a fallback. If both fail, it assumes unlocked and keeps listening. |
| Dashboard window | GTK 4 + WebKitGTK 6 | pywebview (Cocoa + WKWebView). Same page, same local server, fullscreen. Esc and the close button work the same way. Focus is tracked from Cocoa's key-window notifications. |
| Orb window | GTK 3 override-redirect window through XWayland, with an input shape | A borderless, non-activating `NSPanel` with a `WKWebView` (PyObjC): transparent, status-bar level, on every Space, never key, ignores the mouse. |
| Services | systemd user units with a watchdog | launchd LaunchAgents with `KeepAlive`. `sd_notify` does nothing there. |
| Fallback voice (no voice service) | Piper → `paplay`, then `spd-say` / `espeak-ng` | Piper → WAV → `afplay`, then macOS `say` |
| `sudo` from the assistant | blocked by `NoNewPrivileges=yes` | It has no terminal for a password, so it fails. Approvals still ask before any attempt. |

Approvals know the common macOS commands. `brew install/uninstall/upgrade`, `launchctl` (anything but list/print), `defaults write/delete`, `diskutil` (anything but list/info), `pmset`/`xattr`/`softwareupdate`/`networksetup`/`scutil` when they change something, `trash`, `mas` and `osascript` all need your OK in Auto mode. Read-only ones like `brew list`, `defaults read`, `pmset -g`, `sw_vers`, `mdfind` and `open` run at once. macOS temp folders (`/private/tmp`, `$TMPDIR`) count as scratch space, like `/tmp`.

### Known limitations and trade-offs

- **Orb prompt clicks.** macOS windows can't have partial input shapes. While an approval prompt shows, the orb checks the pointer every 30 ms and takes the mouse only while the pointer is over the prompt's rectangle. Everywhere else, clicks still go through. With no prompt, the window ignores the mouse completely and the check is off. A click right at the prompt's edge might land on the window underneath. Because the panel never becomes the key window, hover highlights on the buttons may not show.
- **Notifications** come from "Script Editor", not "Jarvis", and need that app's notification permission.
- **Lock** uses a private Apple function. If a macOS update removes it, the fallback sleeps the display, which locks only if **Require password after screen saver begins or display is turned off** is set to **Immediately** (System Settings → Lock Screen). That is the default on recent macOS.
- **Media control** covers Music and Spotify directly. Other players (browsers, VLC, Podcasts) only work through the media-key fallback.
- **The dashboard** opens in its own fullscreen Space, and while it's open the Dock shows a Python icon. A second `jarvis ui` brings the open dashboard forward instead of opening another.
- **`jarvis shush` from another terminal** reaches the voice service through its inbox, as on Linux. Speech on macOS plays inside the voice service, so no speech process exists for another program to kill.

### Untested on real hardware yet

Verified on Linux: the platform layer's parsers and command builders (`pmset`, `ioreg`, `osascript`, `open`), player selection, lock fallbacks, the audio plumbing with a simulated `sounddevice` (playback, instant stop, microphone framing, 48 kHz → 16 kHz resampling), the orb's shared logic and window geometry, the approval rules, the plists (`plistlib`), and the shell scripts (`bash -n`). On Linux itself, the CLI output is unchanged, `parec`/`paplay` work, and the GTK orb's self-check passes.

**Untested**, and expected to need small fixes on a first real run:
- `install-macos.sh` end to end: the Homebrew paths, pip builds of `faster-whisper`/`ctranslate2`, `onnxruntime` and `piper-tts`, especially on **Intel** Macs, and `launchctl bootstrap`.
- Microphone permission prompts for the LaunchAgent's Python, and real audio through `sounddevice` (latency, device rates, Bluetooth headsets switching rate).
- The orb panel: transparency (`drawsBackground`), placement above the Dock, staying above fullscreen apps, and first-click delivery to the prompt buttons in a non-key panel.
- The pywebview dashboard: fullscreen behaviour, key-window focus tracking, and bringing it forward on a second launch.
- `SACLockScreenImmediate` locking, the media-key fallback, and Automation prompts for Music and Spotify.
- `Quartz.CGSessionCopyCurrentDictionary` under launchd, which decides whether it listens.

---

## What it can do

**Conversation**
- Hands-free: a wake word, then a question. It keeps listening for a few seconds after answering, so follow-ups don't need the wake word.
- Barge-in: say the wake word while it's talking to cut it off. "Stop", "never mind" or "that's all" end a reply.
- It speaks the way a person does, in short sentences with numbers and times said aloud, and it shows anything easier to read than hear on screen.
- One continuous conversation, shared between your voice, the dashboard's Ask box and `jarvis ask`.

**Real work on your computer** (Claude Code's tools)
- Runs shell commands, reads and edits files, searches and reads the web.
- Opens apps, files and links. Controls music (MPRIS) and volume. Sends desktop notifications. Locks the screen.
- To-do list, reminders spoken aloud at the right time, and an "end day" routine that gives a summary, locks and sleeps.
- Remembers lasting facts about you between conversations.

**Connected services**
- Anything you connect at claude.ai, such as Gmail, Google Calendar, Drive, Microsoft 365, Notion or Slack, plus your own MCP servers. Reading is free. Sending or changing anything needs your OK.

**Screen**
- A fullscreen dashboard with cards the assistant creates and updates: tables, charts, stats, lists, steps, links, images, countdowns and custom HTML. The board is a set of **Ghostty-style split panes**, one card per pane, that you split, resize and move between with the keyboard. The assistant rearranges them too. There's also a **Calm** screen.
- A desktop orb: a solid quarter circle resting in the screen corner that swells into an animated orb, like a liquid droplet, when you wake it, then melts back when it's done.

**Background jobs**
- Research, comparisons, writing documents, multi-step chores. Each job runs as its own agent with its own live card, and several can run at once.

**Safety**
- Approval prompts for risky actions, shown on the dashboard and above the orb and asked aloud. Answer by click or voice ("yes", "no", "always").
- Four permission modes: **Manual**, **Accept edits**, **Auto** and **Permissionless**. Switch them live.

---

## How it works

```
 microphone ──► parec (16 kHz) ──► wake word ──► speech to text ──► Claude agent ──► text to speech ──► paplay
                                 (Whisper or     (faster-whisper)   (Claude Agent    (Kokoro / ElevenLabs /
                                  openWakeWord)                      SDK + tools)      Piper), pipelined
                                                                        │
                                           ┌────────────────────────────┼─────────────────────────────┐
                                           ▼                            ▼                             ▼
                                   Jarvis tools (MCP)         Claude Code tools               claude.ai connectors
                                   cards, jobs, tasks,        Bash, Read/Write/Edit,          Gmail, Calendar, Drive…
                                   reminders, media, volume   WebSearch, WebFetch…            + your MCP servers
                                           │
                     state files in ~/.local/state/jarvis (voice.json, board.json, approval.json, …)
                                           │
                        ┌──────────────────┴──────────────────┐
                        ▼                                     ▼
              Dashboard (GTK 4 + WebKitGTK 6)        Orb (GTK 3 + WebKit2GTK 4.1)
              jarvis.py ui  ·  ui.html                jarvis_orb.py  ·  orb.html
```

| File | What it is |
|---|---|
| `jarvis_platform.py` | Everything that differs between Linux and macOS (microphone, speaker, media, volume, lock, screen, battery, notifications, service watchdog), behind one small interface. |
| `jarvis.py` | Shared config, state files and helpers. The `jarvis` command line. The dashboard window and its small local web server (token-protected, localhost only). |
| `jarvis_voice.py` | The voice service: microphone, wake word, speech recognition, the Claude agent and its tools, background jobs, and the pipelined speaker. Runs as `jarvis-voice.service`. |
| `jarvis_approvals.py` | Decides which tool calls need your OK in each permission mode, queues prompts, and stores "always allow" rules. |
| `jarvis_orb.py`, `orb.html` | The corner orb: a transparent, click-through, always-on-top window with the liquid wake animation and a speech bubble. Runs as `jarvis-orb.service`. Its logic (`OrbBrain`) is shared with the macOS window. |
| `jarvis_orb_mac.py` | The orb's macOS window (PyObjC `NSPanel` + `WKWebView`). |
| `ui.html` | The dashboard's single-page front end. |
| `install.sh` | The installer. |
| `systemd/` | User services for the voice and the orb. |
| `install-macos.sh`, `macos/`, `requirements-macos.txt` | The macOS installer, LaunchAgent templates and Python packages. |
| `tests/` | Unit tests (`python3 -m unittest discover -s tests`). They simulate the macOS parts, so they run on Linux too. |
| `config.example.toml` | A fully commented config, copied to `~/.config/jarvis/config.toml` on install. |

Design notes:
- **Processes talk through small JSON files** in `~/.local/state/jarvis`, written atomically. Each piece can crash or restart on its own without taking the others down.
- **The speaker is a two-stage pipeline.** While one sentence plays, the next one is already being synthesized, and silent padding is trimmed, so there are no long gaps between sentences. Replies stream sentence by sentence as Claude writes them.
- **The orb never takes focus** and lets every click through, except on an approval prompt's buttons while one is showing.
- **Idle means nearly idle.** The orb and the dashboard stop animating when nothing is happening, and the dashboard sleeps when it isn't the window in front.

---

## Requirements

- **Linux with systemd user services, and PipeWire or PulseAudio** (`parec` and `paplay`).
- **A desktop with a compositor** (GNOME, KDE, …). The orb uses XWayland on Wayland.
- **Python 3.12 or newer.** The voice service gets its own virtual environment.
- **System packages (Arch):** `python python-gobject python-cairo gtk3 gtk4 webkit2gtk-4.1 webkitgtk-6.0 pipewire-pulse libpulse`
- **A Claude account**, signed in with Claude Code (`claude`). The agent uses your Claude login through the Claude Agent SDK. No API key is needed.
- **Around 2 GB of disk** for models and the environment, and **3 to 4 GB of RAM** while running, mostly the Whisper models. A recent 4-core CPU or better is recommended.
- Optional: an **ElevenLabs API key** for a cloud voice.

**On macOS** (see [macOS](#macos)):
- **macOS 13 (Ventura) or later**, on Apple Silicon or Intel.
- **Homebrew** and **Python 3.12 or newer** (`brew install python@3.12`). PortAudio (`brew install portaudio`) is optional, because `sounddevice` bundles it.
- **Python packages** from `requirements-macos.txt`: the same voice stack plus `sounddevice`, `pywebview` and PyObjC (`pyobjc-core`, `pyobjc-framework-Cocoa`, `-Quartz`, `-WebKit`). `install-macos.sh` installs them.
- **Permissions:** Microphone (required), Automation for Music and Spotify, Accessibility for the media-key fallback, and notifications for Script Editor.
- The same Claude login, disk space and memory as on Linux.

---

## Install

```bash
sudo pacman -S --needed python python-gobject python-cairo gtk3 gtk4 webkit2gtk-4.1 webkitgtk-6.0 pipewire-pulse libpulse
git clone https://github.com/Surya-nara0123/jarvis ~/.local/share/jarvis
cd ~/.local/share/jarvis
./install.sh
```

The installer:
1. Checks the system packages. It never runs `sudo` itself; it tells you what's missing.
2. Creates the voice environment in `~/.local/share/jarvis/voice` and installs `requirements.txt`.
3. Downloads the Kokoro voice and the Piper fallback voice. Whisper models download themselves on first start.
4. Writes `~/.config/jarvis/config.toml` if you don't have one yet.
5. Installs the `jarvis` command to `~/.local/bin`, then installs and starts the two user services.

If you haven't used Claude Code on this machine, install it and sign in once:

```bash
curl -fsSL https://claude.ai/install.sh | bash
claude        # sign in, then exit
```

### Updating

```bash
cd ~/.local/share/jarvis && git pull && ./install.sh
systemctl --user restart jarvis-voice jarvis-orb
```

### Uninstalling

```bash
systemctl --user disable --now jarvis-voice jarvis-orb
rm ~/.config/systemd/user/jarvis-{voice,orb}.service ~/.local/bin/jarvis
rm -rf ~/.local/share/jarvis ~/.local/state/jarvis     # code, models, state
rm -rf ~/.config/jarvis                                # your settings (optional)
```

---

## First run

1. Open `~/.config/jarvis/config.toml` and set at least:
   - `[assistant] name`: what it calls you.
   - `[assistant] assistant_name` and `[listen] wake_word`: what you call it. Pick a word you won't say by accident.
2. Restart: `systemctl --user restart jarvis-voice jarvis-orb`
3. Test the wake word: `jarvis wake-test`. Say it a few times and see what it heard.
4. Say "Hey Bob, what's the time?"
5. Open the dashboard with `jarvis ui`, or from the app grid. Esc closes it.

---

## Talking to it

| You say | What happens |
|---|---|
| "Hey Bob" … pause … "what's on my calendar tomorrow?" | A chime, then it listens. You can also say it all in one breath. |
| "Hey Bob" while it's talking | It stops and listens (barge-in). |
| "Stop" / "never mind" / "that's all" | Ends the current reply. |
| "Find three good ramen places nearby and compare them" | Starts a background job, says it's on it, and puts a card on screen. |
| "Remind me in twenty minutes to take the pasta off" | A spoken reminder and a notification at the right time. |
| "Add buy milk to my list" / "what's on my list?" | Manages your to-dos. |
| "Play some music" / "volume to forty" | Media and volume control. |
| "Put the comparison front and centre" | Changes the dashboard layout. |
| "Don't listen for an hour" | Pauses the wake word. |
| "That's it for today" | The end-of-day summary, then lock and sleep, after confirming first. |
| "Switch to manual mode" | Changes the approval mode, after asking you to confirm. |

After it answers, it keeps listening for `follow_up_seconds` (six by default), so you can reply without the wake word.

---

## The dashboard

`jarvis ui` opens a fullscreen window. It can also open by itself on your first unlock of the day; see `show_ui`.

- **Left:** the clock, a greeting, your to-dos, timers and quick links.
- **Centre:** the board, as **split panes** like terminal splits in Ghostty or tmux. Each pane shows one card. Pick what a pane shows from its menu. **Panes** and **Calm** (clock and live cards only) are the two screens.
- **Right:** the assistant's status (the animated eye), the conversation, an Ask box, quick actions (stop talking, quiet for thirty minutes, voice on or off, lock, end day) and the **Approvals** mode switch.
- **Claude usage:** a live panel with your plan's five-hour session and weekly usage, with reset countdowns. It's read with your Claude Code login, the same numbers as `/usage`, and refreshes once a minute in the background.
- **Approval prompts** appear at the top with **Allow**, **Always allow** and **Deny** buttons.

Keys: `/` talk · `N` new to-do · `M` voice on/off · `F` calm layout · `Esc` close (unzooms first).

**Split panes**

| Keys | Action |
|---|---|
| `Ctrl+D` | Split the focused pane to the right |
| `Ctrl+Shift+D` | Split the focused pane down |
| `Alt+←/→/↑/↓` | Move to the pane in that direction (GNOME keeps `Ctrl+Alt+arrows` for workspaces) |
| `Ctrl+[` / `Ctrl+]` | Previous / next pane |
| `Alt+Shift+arrows` | Resize the focused pane |
| `Ctrl+W` | Close the focused pane |
| `Ctrl+Shift+Enter` | Zoom the focused pane to fill the board, and back |
| `Ctrl+Shift+E` or `Ctrl+=` | Make all splits equal |

You can also drag the borders between panes. New cards get a pane automatically: an empty one, or the biggest pane split along its longer side. A removed card's pane closes. The layout is saved in `~/.local/state/jarvis/panes.json`.

**The assistant arranges panes too.** It has an `arrange_panes` tool with split (next to a card, right or down, with a size), show, place, close, zoom, unzoom, resize, equalize and reset. It uses this when it makes a card or starts a job, for example to put a comparison beside related results or zoom something you need to read. Its commands go through `~/.local/state/jarvis/pane-ops.json`, and the page applies them with its own geometry.

Card components the assistant can use: `heading`, `text` (with **bold**), `stat`, `list`, `table`, `progress`, `steps`, `links`, `image`, `chart` (bar or line), `countdown`, and `html` (sandboxed, no network). Sizes run from `s` to `xl`, with accent colours.

The dashboard is served by a local web server on `127.0.0.1` with a random port and a secret token in the URL. Nothing is exposed to your network. For testing in a normal browser: `jarvis ui --serve` prints the URL.

---

## The orb

A small, see-through window in the bottom-right corner. It never takes focus, and clicks pass straight through it.

- **Resting:** a solid quarter circle tucked into the corner.
- **Wake:** the quarter circle swells into a liquid pool, stretches out a droplet, the neck pinches off, and the droplet wobbles into place as the orb.
- **Listening:** it glows and swells with your voice level. **Thinking:** it swirls faster. **Speaking:** it pulses with the voice, and the words appear in a bubble above it in step with the speech.
- **Done:** the orb melts back into the corner as a quarter circle.
- **Background jobs** show as small dots circling the orb. Ripples mark job done (green), job failed (red) and reminders (amber).
- **Approval prompts** appear above the orb with clickable buttons. Only the prompt takes clicks.
- It hides while the dashboard is the window in front. If the dashboard is open behind other windows, the orb still shows.

Settings live in `[orb]`: `enabled`, `corner`, `margin` and `idle_opacity`.

---

## Background jobs

For anything that takes more than about twenty seconds, the assistant calls `start_job` with complete, self-contained instructions. The job:
- runs as a separate Claude agent with its own turn budget (`job_max_turns`) and effort (`job_effort`, high by default);
- gets its own card, which shows live activity and the result when it's done;
- tells you out loud when it finishes.

Up to `max_jobs` run at once. Ask "how's the research going?" and the assistant checks with `list_jobs` and `job_result`. "Cancel that job" stops it.

---

## Approvals and permission modes

Before a tool call runs, Jarvis decides whether it needs your OK. If it does, it:
1. shows a prompt on the dashboard and above the orb, with a plain-English summary ("Delete the folder Downloads/old", "Send an email to Sam with the subject 'Friday'") and the exact detail (the command, the file diff, the request);
2. asks aloud ("I need your OK to delete the old downloads folder. Yes or no?");
3. **keeps listening, with no wake word needed,** until you answer or it times out.

**Answers:** click **Allow**, **Always allow** or **Deny**, or say "yes", "accept", "go ahead", "sure", "always", "no", "reject" or "not now". No answer within `timeout_seconds` (two minutes by default) counts as no. Several requests queue up and are asked one at a time. Background jobs' requests are labelled with the job's name.

**"Always allow"** stores a rule in `~/.config/jarvis/approvals.json`, matching the same program for shell commands, the same folder for file edits, or the same tool for connected services. Delete an entry to be asked again.

### The four modes

| Mode | Asks before | Good for |
|---|---|---|
| **Manual** | Anything that changes things: every shell command, file edits, and any action in a connected service that isn't read-only. | Maximum control. |
| **Accept edits** | Same as Manual, except file edits go ahead. | Letting it write code or documents. |
| **Auto** (default) | Only risky things: deleting or overwriting files, `sudo`, installing or removing packages, services, `git push`, piping downloads into a shell, writing outside `/tmp`, sending email, and changing things in connected services. | Everyday use. |
| **Permissionless** | Nothing. Everything runs at once. | Trusted, supervised sessions only. |

In every mode except Permissionless, reading is always free: files, searches, web pages, `ls`, `du`, `journalctl` and similar.

**Switching modes:**
- the **Approvals** switch on the dashboard (Permissionless asks you to confirm);
- `jarvis mode manual | accept_edits | auto | bypass`;
- by voice ("switch to auto mode"). The assistant can't loosen its own permissions without your OK, because a mode change is itself an action that needs approval.

The change applies immediately, with no restart. The starting mode is `[approvals] mode` in the config. Set `[approvals] enabled = false` to skip all of this and let `[agent] permission_mode` decide on its own.

---

## Voices (text to speech)

| Engine | Where it runs | Notes |
|---|---|---|
| `kokoro` (default) | Locally | Natural, fast, free. British voices: `bm_george bm_lewis bm_daniel bm_fable bf_emma bf_isabella bf_alice bf_lily`. American voices: `am_michael am_adam am_onyx af_heart af_bella af_nicole af_sarah`… |
| `elevenlabs` | Cloud | Very natural. Put your API key in `~/.config/jarvis/elevenlabs_key` (chmod 600), or set `ELEVENLABS_API_KEY`. `elevenlabs_model = "eleven_flash_v2_5"` is the fastest; `eleven_multilingual_v2` is richer but slower. `elevenlabs_voice` takes any voice ID. If the request fails or you run out of credits, that line falls back to Kokoro automatically. |
| `piper` | Locally | Lightest. Also the fallback if Kokoro can't load. |

`speed` runs from 0.5 to 2.0 (ElevenLabs allows 0.7 to 1.2). Replies are synthesized sentence by sentence, one sentence ahead of playback.

```toml
[voice]
engine = "elevenlabs"
elevenlabs_voice = "JBFqnCBsd6RMkjVDRZzb"   # George
elevenlabs_model = "eleven_flash_v2_5"
speed = 1.2
```

---

## Connectors (Gmail, Calendar, and more)

Connectors you add at **claude.ai → Settings → Connectors** (Gmail, Google Calendar, Google Drive, Microsoft 365, Notion, Slack, …) are picked up automatically through your Claude login. See them with `jarvis connectors` or on the dashboard.

You can add your own MCP servers, too:

```toml
[connectors.servers.homeassistant]
url = "http://homeassistant.local:8123/api/mcp"
headers = { Authorization = "Bearer YOUR_LONG_LIVED_TOKEN" }

[connectors.servers.something-local]
command = "npx"
args = ["-y", "some-mcp-server"]
```

To keep a connector away from the assistant: `disabled = ["claude.ai Some Connector"]`.

---

## Command line

```
jarvis ui                open the fullscreen dashboard (Esc closes it)
jarvis ask "question"    ask the assistant (the same conversation you talk to)
jarvis say "text"        speak out loud      jarvis shush      stop talking
jarvis mute / unmute     silence the voice everywhere
jarvis mic off|on        stop or resume listening for the wake word
jarvis pause [minutes]   stop listening for a while (default 30)
jarvis wake-test         say the wake word and see whether it is recognised
jarvis connectors        Gmail, Calendar, Outlook and other connected services
jarvis add "text"        add a to-do         jarvis finish 3   complete to-do 3
jarvis did "text"        log something done  jarvis list       show to-dos
jarvis done              close the day: summary, then lock and sleep
jarvis status            what the assistant is doing
jarvis mode [name]       approval mode: manual, accept_edits, auto or bypass
jarvis screen off|on     check that screen control works on your desktop
jarvis orb               the desktop orb (run by systemd, or launchd on macOS)
```

Services (macOS: see [Running it](#running-it)):

```bash
systemctl --user status jarvis-voice jarvis-orb
systemctl --user restart jarvis-voice jarvis-orb
journalctl --user -u jarvis-voice -f
```

---

## Configuration reference

Everything lives in `~/.config/jarvis/config.toml`. `config.example.toml` has every option, with comments. After changing it, run `systemctl --user restart jarvis-voice jarvis-orb`.

### `[assistant]`
| Key | Default | Meaning |
|---|---|---|
| `name` | `"there"` | What it calls you. |
| `assistant_name` | `"Bob"` | What you call it. It's used in its persona and never said aloud unless you ask. |
| `show_ui` | `"first"` | Open the dashboard automatically on the `first` unlock of the day, on `every` unlock, or `never`. |
| `ask_command` | `["claude", "-p"]` | Used by the dashboard's Ask box when the voice service is off. |
| `briefing_command` | unset | An optional AI briefing of your day on the dashboard. |
| `links` | | Buttons on the dashboard: `{ name, url }`. |
| `launch` | | Apps to start on arrival: `{ cmd = [...], when = "first" \| "every" }`. |

### `[voice]`
| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Speak at all. `jarvis mute` toggles this without editing the file. |
| `engine` | `"kokoro"` | `kokoro`, `elevenlabs` or `piper`. |
| `kokoro_voice` | `"bm_george"` | The Kokoro voice. |
| `elevenlabs_voice`, `elevenlabs_model` | George, flash v2.5 | For the ElevenLabs engine. |
| `speed` | `1.0` | 0.5 to 2.0. |
| `greet` | `true` | Say hello when you unlock. |
| `answers` | `true` | Read dashboard Ask answers aloud. |
| `model` | | A different Piper `.onnx` voice. |
| `command` | | Any other speech tool: it gets the text on stdin and must play it. |

### `[listen]`
| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Listen for the wake word. `jarvis mic off` toggles this without editing the file. |
| `when` | `"unlocked"` | `unlocked`, or `always` (even on the lock screen). |
| `wake_word` | `"bob"` | Any word works with the Whisper wake engine. |
| `wake_engine` | `"whisper"` | `whisper` (any word) or `openwakeword` (pretrained: hey_jarvis, hey_mycroft, alexa). |
| `wake_model` | `"base.en"` | `tiny.en` is lighter but misses accents. |
| `oww_model`, `wake_threshold` | | For openWakeWord. |
| `stt_model` | `"small.en"` | `base.en` is about 1.5 seconds faster but worse with accents and names. |
| `stt_engine` | `"whisper"` | `whisper` (local, free) or `elevenlabs` (Scribe, cloud: better with accents, uses ElevenLabs credits at about 330 per minute, and needs the key's speech_to_text permission). It falls back to Whisper if a request fails. |
| `elevenlabs_stt_model` | `"scribe_v1"` | The Scribe model. |
| `follow_up_seconds` | `6` | How long it keeps listening after a reply. |
| `end_silence` | `0.8` | Seconds of quiet that mean you've finished talking. |

### `[agent]`
| Key | Default | Meaning |
|---|---|---|
| `model` | `"claude-opus-5-5"` | The Claude model. |
| `effort` | `"medium"` | `low` answers a bit faster; `high` thinks harder. |
| `permission_mode` | `"auto"` | Used only when `[approvals] enabled = false`. |
| `max_turns` | `40` | The tool-use budget per request. |
| `max_jobs` | `3` | Background jobs that can run at once. |
| `job_effort` | `"high"` | The effort level for background jobs. |
| `job_max_turns` | `120` | The turn budget for background jobs. |

### `[approvals]`
| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Approval prompts on or off. |
| `mode` | `"auto"` | The starting mode: `manual`, `accept_edits`, `auto` or `bypass`. |
| `timeout_seconds` | `120` | No answer counts as no. |

### `[power]`
| Key | Default | Meaning |
|---|---|---|
| `night_mode` | `"suspend"` | What "end day" does after locking: `suspend`, or `screen` (screen off only). |
| `grace_seconds` | `10` | The cancel window for `jarvis done`. |
| `screen_off`, `screen_on` | | Custom commands, only if the defaults don't work on your desktop. |

### `[orb]`
| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Show the orb. |
| `corner` | `"bottom-right"` | Currently designed for bottom-right. |
| `margin` | `28` | The gap between the orb and the screen edge, in pixels. The resting quarter circle always sits flush in the corner. |
| `idle_opacity` | `0.18` | Legacy setting for the old translucent idle orb. |

### `[connectors]`
See [Connectors](#connectors-gmail-calendar-and-more).

---

## Files and folders

| Path | Contents |
|---|---|
| `~/.local/share/jarvis/` | The code, the `voice/` environment, and the `voices/` and `whisper/` models. |
| `~/.config/jarvis/config.toml` | Your settings. |
| `~/.config/jarvis/approvals.json` | "Always allow" rules. |
| `~/.config/jarvis/elevenlabs_key` | Your ElevenLabs key (optional, chmod 600). |
| `~/.local/state/jarvis/` | Live state: `voice.json` (what it's doing), `board.json` (cards), `conversation`, `approval.json` and `approval-answers/`, `approval-mode.json`, `dashboard.json`, reminders and timers. |
| `~/.local/share/jarvis/tasks.json` | Your to-dos. |
| `~/.config/systemd/user/jarvis-*.service` | The services. |
| `~/.local/bin/jarvis` | The command. |
| `~/Library/LaunchAgents/com.jarvis.{voice,orb}.plist` | macOS: the services. |
| `~/Library/Logs/Jarvis/` | macOS: the services' logs. |

Everything in `~/.local/state/jarvis` can be deleted safely while the services are stopped.

---

## Performance and power

Typical numbers on a 12-thread Alder Lake laptop:

| Part | CPU when idle | Memory |
|---|---|---|
| Voice service (wake word + Whisper + Kokoro) | a few percent of one core | about 3 GB (mostly models) |
| Orb | under 1% | about 300 MB |
| Dashboard, in front and idle | low (the clock ticks once a second) | about 600 MB |
| Dashboard, in the background | near zero (animations paused, slow polling) | |

What keeps it light:
- The orb and the dashboard eye animate **only while listening, thinking or speaking**. Any endless CSS animation makes WebKit redraw the whole window sixty times a second.
- The dashboard **sleeps while it isn't the window in front**: animations pause, the clock ticks every fifteen seconds, and polling slows to every six seconds.
- The resting orb is a static shape. Its breathing is a few opacity steps a second, not an animation.
- The wake word runs a cheap voice-activity detector first and only wakes Whisper when someone speaks.

For less memory, set `stt_model = "base.en"`, `wake_model = "tiny.en"`, or use `wake_engine = "openwakeword"`. For faster replies, set `effort = "low"`.

---

## Privacy and security

- **Local by default:** the microphone audio, the wake word, speech recognition and the Kokoro or Piper voices never leave your machine.
- **Sent to Claude (Anthropic):** your transcribed requests, the conversation, and tool results the agent reads, under your Claude account's terms.
- **Sent to ElevenLabs:** only if you choose that engine, and only the text it speaks.
- **The dashboard server** listens on `127.0.0.1` only, with a random token. The orb and dashboard windows are local GTK windows.
- **Approvals** guard risky actions by default. The assistant can't switch to a looser mode without your OK.
- **Services run with** `NoNewPrivileges=yes`, so `sudo` can't work from inside the assistant. System-level changes are printed for you to run yourself.
- **Keep secrets out of the repo:** keys live in `~/.config/jarvis`, and `.gitignore` excludes models, environments, backups and personal data.

---

## Troubleshooting

| Problem | Try |
|---|---|
| It never wakes up | `jarvis wake-test`. Check the mic in GNOME Settings → Sound. Try a more distinctive wake word, or `wake_model = "small.en"`. |
| It wakes by itself | Pick a rarer wake word. With openWakeWord, raise `wake_threshold`. |
| Long pauses before it answers | Set `effort = "low"` or `stt_model = "base.en"`, and check `journalctl --user -u jarvis-voice`, which logs how long transcription took. |
| No sound | `paplay /usr/share/sounds/freedesktop/stereo/bell.oga`, and check `jarvis status` and `jarvis unmute`. |
| ElevenLabs is silent, then the local voice speaks | The key is wrong or you're out of credits. The log says "ElevenLabs failed". |
| The orb doesn't appear | `systemctl --user status jarvis-orb`. It needs a compositor and XWayland on Wayland. It hides while the dashboard is in front. |
| The orb is a square | Update: the orb clips itself with `clip-path` because WebKit drops rounded clipping on animated layers. |
| The dashboard uses a lot of CPU | Update. See [Performance](#performance-and-power). Check for a card with heavy custom HTML. |
| "Not logged in" or agent errors | Run `claude` once and sign in. |
| An approval prompt timed out | Raise `[approvals] timeout_seconds`, or switch modes. |
| A connector is missing | Connect it at claude.ai → Settings → Connectors, then `jarvis connectors`. |
| **macOS:** it never hears you | Check System Settings → Privacy & Security → Microphone for **Python**. See [Permissions](#permissions). The log is `~/Library/Logs/Jarvis/voice.log`. |
| **macOS:** no sound | Check the output device in System Settings → Sound. Look in `voice.log` for "audio output failed". If PortAudio can't load, run `brew install portaudio`. |
| **macOS:** the voice service keeps restarting | `launchctl print gui/$(id -u)/com.jarvis.voice` shows the last exit reason, and `voice.log` has the traceback. Re-run `./install-macos.sh` after a Python upgrade. |
| **macOS:** music controls do nothing | Allow Automation for Python (System Settings → Privacy & Security → Automation). With neither Music nor Spotify open, the media key also needs Accessibility. |
| **macOS:** no notifications | Allow notifications for **Script Editor** in System Settings → Notifications. |
| **macOS:** lock doesn't lock | Set **Require password** to **Immediately** in System Settings → Lock Screen, so the display-sleep fallback locks. |
| **macOS:** the orb doesn't appear | `tail ~/Library/Logs/Jarvis/orb.log`. It hides while the dashboard is in front, as on Linux. |

Logs: `journalctl --user -u jarvis-voice -u jarvis-orb -f` (macOS: `tail -f ~/Library/Logs/Jarvis/*.log`)

---

## Development

- The code is plain Python and HTML with no build step. Edit a file and restart the matching service:
  - `jarvis_voice.py` and `jarvis_approvals.py`: `systemctl --user restart jarvis-voice`
  - `jarvis_orb.py` and `orb.html`: `systemctl --user restart jarvis-orb`
  - `jarvis.py` and `ui.html`: close and reopen the dashboard
- Syntax checks: `python -m py_compile *.py`, and `node --check` on the extracted `<script>` of `ui.html` and `orb.html`.
- Tests: `~/.local/share/jarvis/voice/bin/python -m unittest discover -s tests`. The system Python runs them too, but skips the ones that need numpy. They use a throwaway config and state folder, so they never touch your real `~/.config/jarvis` or `~/.local/state/jarvis`.
- OS-specific code belongs in `jarvis_platform.py`, as a method on both `Linux` and `MacOS`. Keep the macOS imports (numpy, sounddevice, PyObjC) inside functions, so the module imports anywhere.
- Test the dashboard in a browser with `jarvis ui --serve`.
- Render the orb offscreen to check an animation frame by frame: a `Gtk.OffscreenWindow` plus `WebKit2.WebView.get_snapshot`. This works for canvas drawing but not for CSS-animated layers.
- WebKit quirks worth knowing:
  - SVG filters (`filter: url(#…)`) don't render in the orb's WebKit2GTK 4.1 window. The liquid animation is drawn as metaballs on a `<canvas>` instead.
  - `border-radius` with `overflow: hidden` stops clipping composited, animated children. Use `clip-path`.
  - `document.hasFocus()` and focus events are unreliable in WebKitGTK 6. The GTK window tells the page when it gains or loses focus.
- The assistant's persona and house rules live in `PERSONA` in `jarvis_voice.py`.

### Adding a tool

Tools are defined with `@tool(name, description, schema)` in `jarvis_voice.py` and served to the agent as an in-process MCP server named `jarvis`. Add the function, then add its name to the allowed tools list next to the others.

---

## Other distributions and desktops

- **Debian/Ubuntu:** `python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-gtk-4.0 gir1.2-webkit2-4.1 gir1.2-webkit-6.0 pulseaudio-utils`. Then comment out the `pacman` check in `install.sh`.
- **Fedora:** `python3-gobject python3-cairo gtk3 gtk4 webkit2gtk4.1 webkitgtk6.0 pulseaudio-utils`.
- **KDE Plasma:** works. Screen-off and lock commands may need `screen_off` and `screen_on` in `[power]`.
- **X11 sessions:** work, and the orb is a native X11 window.

---

## FAQ

**Does it need an API key?** No. It uses your Claude login via the Claude Agent SDK. ElevenLabs is the only optional key.

**Can I change the wake word?** Yes, to any word, with `[listen] wake_word`. Pick something distinctive.

**Can it run when I'm not at the laptop?** It listens only while the screen is unlocked, unless `when = "always"`. Background jobs keep running either way.

**Can it use sudo?** No, by design (`NoNewPrivileges=yes`). It tells you the command to run.

**Why does it ask before editing files in Auto mode?** Overwriting or editing files outside `/tmp` counts as risky in Auto. Use **Accept edits** if you want edits to go ahead.

---

## License

MIT. See [LICENSE](LICENSE).
