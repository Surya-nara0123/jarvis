"""The operating-system layer: everything that differs between Linux and macOS, behind one small interface.

    import jarvis_platform as PL
    OS = PL.current            # Linux() or MacOS(), picked by sys.platform

Desktop:   session_locked() battery() power_profile() lock() screen(on) suspend() launch(cmd) open(target)
           notify(title, body, urgent)
Media:     media(action) set_volume(percent, relative) volume() input_gain() set_input_gain(percent)
Audio:     open_mic(rate, frame, on_frame) -> source with .alive() and .close()
           player(rate) -> handle with .pid .write(samples) .wait() .stop() .alive();  play_once(samples, rate)
Speech:    piper_pipeline(...) fallback_tts()   (the voice used when the voice service is not running)
Service:   sd_notify(msg) service_hint(name) logs_hint()

Linux keeps exactly the tools it always used (parec/paplay, playerctl, wpctl, loginctl, systemd).
macOS uses sounddevice (PortAudio), osascript, pmset, open, launchd and, where available, PyObjC.
Only the standard library is imported at module level: numpy, sounddevice and PyObjC load lazily, so the
command line works from any Python 3.11+.
"""
import os, plistlib, re, shlex, shutil, socket, subprocess, sys, threading
from pathlib import Path

HOME = Path.home()


def log(*a):
    print(*a, flush=True)


def run(cmd, **kw):
    """Run a command. A missing or failing tool is logged and never fatal."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=kw.pop("timeout", 15), **kw)
    except (OSError, subprocess.TimeoutExpired) as e:
        log("command failed:", cmd[0], e)
        return None
    if r.returncode:
        log("command failed:", " ".join(cmd), r.stderr.strip()[:200])
    return r


def sh(cmd, timeout=10):
    """Run a command for an assistant tool: its output, "done", or why it failed, as text."""
    r = run(cmd, timeout=timeout)
    if r is None:
        return f"{cmd[0]} is not available"
    return (r.stdout.strip() or "done") if r.returncode == 0 else f"failed: {r.stderr.strip()[:300]}"


MEDIA_ACTIONS = ("play", "pause", "play-pause", "next", "previous", "stop")


# ---------------------------------------------------------------- audio helpers shared by both backends

class _QueueFrames:
    """Cuts a stream of int16 samples into fixed frames for the wake word (which wants exactly FRAME samples)."""

    def __init__(self, frame, on_frame):
        import numpy as np
        self.np, self.frame, self.on_frame = np, frame, on_frame
        self.buf = np.zeros(0, np.int16)

    def feed(self, samples):
        np = self.np
        self.buf = samples if not len(self.buf) else np.concatenate([self.buf, samples])
        while len(self.buf) >= self.frame:
            f, self.buf = self.buf[:self.frame].copy(), self.buf[self.frame:]
            self.on_frame(f)


class Resampler:
    """Streaming resampler (float32 in, float32 out) for microphones that refuse 16 kHz.

    A low-pass filter (state kept across blocks) stops aliasing, then linear interpolation with a running
    phase picks the output samples, so block edges leave no clicks. Good enough for speech recognition."""

    def __init__(self, src_rate, dst_rate):
        import numpy as np
        from scipy.signal import butter, sosfilt_zi
        self.np, self.step = np, float(src_rate) / float(dst_rate)
        self.sos = butter(8, 0.45 * dst_rate, "lowpass", fs=src_rate, output="sos") if src_rate > dst_rate else None
        self.zi = sosfilt_zi(self.sos) * 0.0 if self.sos is not None else None
        self.t, self.last = 0.0, 0.0      # next output position (source samples, relative to this block); last input

    def __call__(self, x):
        np = self.np
        x = np.asarray(x, np.float32)
        if not len(x):
            return x
        if self.sos is not None:
            from scipy.signal import sosfilt
            x, self.zi = sosfilt(self.sos, x, zi=self.zi)
        buf = np.concatenate([[self.last], x])          # buf[j] is source sample j - 1
        pos = np.arange(self.t, len(x) - 1 + 1e-9, self.step)
        out = np.interp(pos + 1, np.arange(len(buf)), buf).astype(np.float32)
        self.t = (pos[-1] + self.step if len(pos) else self.t) - len(x)
        self.last = float(x[-1])
        return out


# ---------------------------------------------------------------- the interface

class Platform:
    name = "unknown"
    # How the assistant describes the machine it lives on (the persona and the background workers).
    machine = "computer"
    machine_short = "computer"
    open_help = "Open a URL, file or folder with the default app, or launch an app by name."

    def sd_notify(self, msg):
        """Tell the service manager we are alive. Only systemd has this."""

    def session_locked(self):
        return False

    def battery(self):
        """(percent, discharging), or None on a machine without a battery."""
        return None

    def power_profile(self):
        return None

    def service_hint(self, name="voice"):
        return ""

    def logs_hint(self):
        return ""

    def persona_words(self):
        return {"machine": self.machine, "machine_short": self.machine_short}


# ---------------------------------------------------------------- Linux (the original behaviour, unchanged)

class _PaplayPlayer:
    """paplay reading raw float32 from stdin. write() blocks while paplay takes the audio, like before."""

    def __init__(self, rate):
        self.p = subprocess.Popen(["paplay", "--raw", "--format=float32le", f"--rate={rate}", "--channels=1",
                                   "--client-name=Jarvis"], stdin=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, start_new_session=True)
        self.pid = self.p.pid

    def write(self, samples):
        import numpy as np
        try:
            self.p.stdin.write(np.asarray(samples, np.float32).tobytes())
            self.p.stdin.close()
        except OSError:
            pass

    def wait(self):
        self.p.wait()

    def alive(self):
        return self.p.poll() is None

    def stop(self):
        if self.p.poll() is None:
            self.p.kill()


class _ParecSource:
    """Raw 16 kHz mono from PipeWire/PulseAudio via parec."""

    def __init__(self, rate, frame, on_frame, latency_ms=40):
        self.frame, self.on_frame = frame, on_frame
        self.p = subprocess.Popen(["parec", "--raw", "--format=s16le", f"--rate={rate}", "--channels=1",
                                   f"--latency-msec={latency_ms}", "--client-name=Jarvis"],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        threading.Thread(target=self._read, args=(self.p,), daemon=True).start()

    def _read(self, p):
        import numpy as np
        n = self.frame * 2
        while True:
            b = p.stdout.read(n)
            if not b or len(b) < n:
                return
            self.on_frame(np.frombuffer(b, np.int16))

    def alive(self):
        return self.p.poll() is None

    def close(self):
        self.p.terminate()
        try:
            self.p.wait(2)
        except subprocess.TimeoutExpired:
            self.p.kill()


class Linux(Platform):
    name = "linux"
    machine = "Arch Linux laptop (GNOME on Wayland)"
    machine_short = "Arch Linux laptop (GNOME)"
    open_help = ("Open a URL, file or folder with the default app, or launch an app by its desktop id "
                 "(like firefox or org.gnome.Nautilus).")

    def sd_notify(self, msg):
        """Talk to systemd (readiness and watchdog) without any extra library."""
        addr = os.environ.get("NOTIFY_SOCKET")
        if not addr:
            return
        if addr[0] == "@":
            addr = "\0" + addr[1:]
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as s:
                s.connect(addr)
                s.sendall(msg.encode())
        except OSError:
            pass

    # ---- session and power
    def session_locked(self):
        """True while the screen is locked (GNOME and KDE tell logind)."""
        r = run(["loginctl", "show-user", str(os.getuid()), "-p", "Display", "--value"], timeout=3)
        sid = r.stdout.strip() if r and r.returncode == 0 else ""
        if not sid:
            return False
        r = run(["loginctl", "show-session", sid, "-p", "LockedHint", "--value"], timeout=3)
        return bool(r and r.stdout.strip() == "yes")

    def battery(self):
        for b in Path("/sys/class/power_supply").glob("BAT*"):
            try:
                return int((b / "capacity").read_text()), (b / "status").read_text().strip() == "Discharging"
            except (OSError, ValueError):
                pass

    def power_profile(self):
        if not shutil.which("powerprofilesctl"):
            return None
        r = run(["powerprofilesctl", "get"], timeout=3)
        return r.stdout.strip() if r and r.returncode == 0 else None

    def screen(self, on):
        de, word = os.environ.get("XDG_CURRENT_DESKTOP", "").lower(), "on" if on else "off"
        if "hyprland" in de:   # 0.55+ with a Lua config first, then the older syntax
            act = "enable" if on else "disable"
            r = run(["hyprctl", "dispatch", 'hl.dsp.dpms({ action = "%s" })' % act])
            if not r or r.stdout.strip() != "ok":
                run(["hyprctl", "dispatch", "dpms", word])
        elif "sway" in de:
            run(["swaymsg", f"output * power {word}"])
        elif "niri" in de:
            run(["niri", "msg", "action", f"power-{word}-monitors"])
        elif "kde" in de:
            run(["kscreen-doctor", "--dpms", word])
        elif "gnome" in de:
            run(["busctl", "--user", "set-property", "org.gnome.Mutter.DisplayConfig",
                 "/org/gnome/Mutter/DisplayConfig", "org.gnome.Mutter.DisplayConfig",
                 "PowerSaveMode", "i", "0" if on else "3"])
        elif os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            run(["xset", "dpms", "force", word])
        else:
            log("unknown desktop: set screen_on and screen_off in config.toml")

    def lock(self):
        r = run(["loginctl", "show-user", str(os.getuid()), "-p", "Display", "--value"])
        if r and r.stdout.strip():
            run(["loginctl", "lock-session", r.stdout.strip()])
            return True
        return False

    def suspend(self):
        run(["systemctl", "suspend"], timeout=60)

    def launch(self, cmd):
        # Separate unit, so restarting the assistant never closes your apps.
        run(["systemd-run", "--user", "--collect", "--quiet", "--"] + list(cmd))

    def open_cmd(self, target):
        t = target.strip()
        if re.match(r"^[a-z][a-z0-9+.-]*://", t) or t.startswith(("/", "~")):
            return ["gio", "open", os.path.expanduser(t)]
        return ["gtk-launch", t]

    def open(self, target):
        self.launch(self.open_cmd(target))

    def notify_cmd(self, title, body="", urgent=False):
        return ["notify-send", "-a", "Jarvis"] + (["-u", "critical"] if urgent else []) + [title, body]

    def notify(self, title, body="", urgent=False):
        return sh(self.notify_cmd(title, body, urgent))

    # ---- media and volume
    def media(self, action):
        if action == "status":
            return sh(["playerctl", "metadata", "--format", "{{status}}: {{artist}} - {{title}}"])
        return sh(["playerctl", action])

    def set_volume(self, percent, relative=False):
        p = int(percent)
        val = f"{abs(p)}%{'+' if p >= 0 else '-'}" if relative else f"{max(0, min(100, p)) / 100:.2f}"
        return sh(["wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", val]) + "; now " + self.volume()

    def volume(self):
        return sh(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"])

    def input_gain(self):
        r = run(["pactl", "get-source-volume", "@DEFAULT_SOURCE@"])
        m = re.search(r"(\d+)%", r.stdout if r else "")
        return int(m.group(1)) if m else None

    def set_input_gain(self, percent):
        run(["pactl", "set-source-volume", "@DEFAULT_SOURCE@", f"{int(percent)}%"])

    # ---- audio
    def open_mic(self, rate, frame, on_frame):
        return _ParecSource(rate, frame, on_frame)

    def player(self, rate):
        return _PaplayPlayer(rate)

    def play_once(self, samples, rate=24000):
        """Fire-and-forget playback of a short sound."""
        import numpy as np
        try:
            p = subprocess.Popen(["paplay", "--raw", "--format=float32le", f"--rate={rate}", "--channels=1",
                                  "--client-name=Jarvis"], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
            p.stdin.write(np.asarray(samples, np.float32).tobytes())
            p.stdin.close()
            threading.Thread(target=p.wait, daemon=True).start()
        except OSError:
            pass

    # ---- the stand-alone voice (no voice service)
    def piper_pipeline(self, piper, model, scale, rate):
        if shutil.which("paplay"):
            player = f"paplay --raw --format=s16le --rate={rate} --channels=1"
        elif shutil.which("aplay"):
            player = f"aplay -q -t raw -f S16_LE -r {rate} -c 1"
        else:
            return None
        return (f"{shlex.quote(str(piper))} -m {shlex.quote(str(model))} --length-scale {scale:.2f} "
                f"--output-raw 2>/dev/null | {player}")

    def fallback_tts(self):
        if shutil.which("spd-say"):
            return ["spd-say", "--wait", "-e"], "stdin"
        if shutil.which("espeak-ng"):
            return ["espeak-ng", "--stdin"], "stdin"
        return None, None

    def service_hint(self, name="voice"):
        return f"systemctl --user start jarvis-{name}"

    def logs_hint(self):
        return "journalctl --user -u jarvis-voice -f"


# ---------------------------------------------------------------- macOS

MAC_PLAYERS = ("Spotify", "Music")       # apps we can drive with AppleScript, in order of preference
LAUNCHD_LABEL = "com.jarvis.{}"
# NX_KEYTYPE_* from IOKit's ev_keymap.h: the hardware media keys.
MEDIA_KEYS = {"play": 16, "pause": 16, "play-pause": 16, "stop": 16, "next": 17, "previous": 18}


def osascript(lines, *args):
    """An osascript command. User text goes in as run-handler arguments (argv), never into the script itself,
    so quotes and backslashes in it can't break or inject AppleScript."""
    if isinstance(lines, str):
        lines = [lines]
    if args:
        lines = ["on run argv"] + list(lines) + ["end run"]
    cmd = ["osascript"]
    for line in lines:
        cmd += ["-e", line]
    # osascript would read a leading "-" as an option: a space in front keeps the text and is harmless.
    return cmd + [(" " + str(a)) if str(a).startswith("-") else str(a) for a in args]


def mac_notify_cmd(title, body="", urgent=False):
    line = "display notification (item 2 of argv) with title (item 1 of argv)"
    return osascript(line + (' sound name "Glass"' if urgent else ""), title or "Jarvis", body or "")


def mac_media_lines(app, action):
    """AppleScript for one player app. Music and Spotify share these verbs (Spotify has no "stop")."""
    if app not in MAC_PLAYERS:
        raise ValueError(app)
    if action == "status":
        return [f'tell application "{app}"',
                'if player state is stopped then return "Stopped"',
                "set t to current track",
                "set s to player state as text",
                'return s & ": " & (artist of t) & " - " & (name of t)',
                "end tell"]
    verb = {"play": "play", "pause": "pause", "play-pause": "playpause", "next": "next track",
            "previous": "previous track", "stop": "pause" if app == "Spotify" else "stop"}[action]
    return [f'tell application "{app}" to {verb}']


def mac_player_state_lines(app):
    return [f'tell application "{app}" to return player state as text']


def choose_player(running, states):
    """Which app to control: the one playing, else the first paused one, else the first running one."""
    if not running:
        return None
    for want in ("playing", "paused"):
        for app in running:
            if states.get(app, "").strip().lower() == want:
                return app
    return running[0]


def parse_pmset_batt(text):
    """`pmset -g batt` -> (percent, discharging), or None on a Mac without a battery.

    Now drawing from 'Battery Power'
     -InternalBattery-0 (id=4653155)	82%; discharging; 4:12 remaining present: true"""
    m = re.search(r"(\d{1,3})%;\s*([^;\n]+)", text or "")
    if not m:
        return None
    state = m.group(2).strip().lower()
    on_battery = "'battery power'" in (text or "").lower()
    return min(100, int(m.group(1))), state == "discharging" or (on_battery and state not in ("charging", "charged"))


def parse_ioreg_locked(xml, uid=None):
    """Fallback lock check: `ioreg -n Root -d1 -a` lists console users, with CGSSessionScreenIsLocked while locked."""
    try:
        d = plistlib.loads(xml.encode() if isinstance(xml, str) else xml)
    except Exception:
        return False
    roots = d if isinstance(d, list) else [d]
    uid = os.getuid() if uid is None else uid
    for root in roots:
        for u in (root.get("IOConsoleUsers") or []) if isinstance(root, dict) else []:
            if not isinstance(u, dict):
                continue
            if u.get("kCGSSessionUserIDKey", uid) != uid:
                continue
            if u.get("CGSSessionScreenIsLocked"):
                return True
    return False


def mac_open_cmd(target):
    """open(1): URLs and paths with their default app, apps by name (open -a) or bundle id (open -b)."""
    t = target.strip()
    if re.match(r"^[a-z][a-z0-9+.-]*:", t) or t.startswith(("/", "~", "./")):
        return ["open", os.path.expanduser(t)]
    if re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+){2,}", t) and not t.endswith(".app"):
        return ["open", "-b", t]                                   # com.apple.Safari
    return ["open", "-a", t]


def parse_volume(text):
    t = (text or "").strip()
    return int(t) if t.isdigit() else None


class _SDPlayer:
    """One sentence through sounddevice: a callback stream we can abort at once, which is what stop() needs."""

    def __init__(self, rate):
        self.rate, self.pid = int(rate), None     # no process: nothing for `jarvis shush` to kill from outside
        self.done, self.stopped, self.stream, self.lock = threading.Event(), False, None, threading.Lock()

    def write(self, samples):
        import numpy as np
        import sounddevice as sd
        data = np.ascontiguousarray(np.asarray(samples, np.float32).reshape(-1))
        pos = [0]

        def cb(outdata, frames, _time, _status):
            chunk = data[pos[0]:pos[0] + frames]
            n = len(chunk)
            outdata[:n, 0] = chunk
            outdata[n:] = 0
            pos[0] += n
            if n < frames:
                raise sd.CallbackStop

        with self.lock:
            if self.stopped:
                self.done.set()
                return
            try:
                self.stream = sd.OutputStream(samplerate=self.rate, channels=1, dtype="float32", callback=cb,
                                              finished_callback=self.done.set)
                self.stream.start()
            except Exception as e:
                log("audio output failed:", e)
                self.done.set()

    def wait(self):
        self.done.wait()
        with self.lock:
            s, self.stream = self.stream, None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    def alive(self):
        return not self.done.is_set()

    def stop(self):
        with self.lock:
            self.stopped = True
            s = self.stream
        if s is not None:
            try:
                s.abort()             # drops what is buffered: speech stops mid-word, like killing paplay
            except Exception:
                pass
        self.done.set()


class _SDSource:
    """The microphone through sounddevice (PortAudio/CoreAudio): 16 kHz mono int16, in FRAME-sized pieces.

    CoreAudio normally converts to 16 kHz for us. If the device refuses, we open it at its own rate and
    resample here."""

    def __init__(self, rate, frame, on_frame):
        import numpy as np
        import sounddevice as sd
        self.np, self.sd, self.failed = np, sd, False
        self.frames = _QueueFrames(frame, on_frame)
        self.resample = None
        try:
            self.stream = sd.InputStream(samplerate=rate, channels=1, dtype="int16", blocksize=frame,
                                         latency="low", callback=self._direct)
        except Exception as e:
            native = int(sd.query_devices(kind="input")["default_samplerate"])
            log(f"microphone refused {rate} Hz ({e}); recording at {native} Hz and resampling")
            self.resample = Resampler(native, rate)
            self.stream = sd.InputStream(samplerate=native, channels=1, dtype="float32",
                                         blocksize=int(frame * native / rate), latency="low", callback=self._converted)
        self.stream.start()

    def _direct(self, indata, _frames, _time, _status):
        self.frames.feed(indata[:, 0].copy())

    def _converted(self, indata, _frames, _time, _status):
        np = self.np
        y = self.resample(indata[:, 0])
        self.frames.feed((np.clip(y, -1, 1) * 32767).astype(np.int16))

    def alive(self):
        try:
            return bool(self.stream.active)
        except Exception:
            return False

    def close(self):
        try:
            self.stream.abort()
            self.stream.close()
        except Exception:
            pass


class MacOS(Platform):
    name = "macos"
    machine = "Mac (macOS)"
    machine_short = "Mac (macOS)"
    open_help = ("Open a URL, file or folder with the default app, or launch an app by its name (like Safari, "
                 "Notes or Visual Studio Code) or bundle id (like com.apple.Safari).")

    # ---- session and power
    def session_locked(self):
        """Quartz's session dictionary has CGSSessionScreenIsLocked while the lock screen is up."""
        try:
            import Quartz
            d = Quartz.CGSessionCopyCurrentDictionary()
            if d is not None:
                return bool(d.get("CGSSessionScreenIsLocked", False))
        except Exception:
            pass
        r = run(["ioreg", "-n", "Root", "-d1", "-a"], timeout=3)
        return parse_ioreg_locked(r.stdout) if r and r.returncode == 0 else False

    def battery(self):
        r = run(["pmset", "-g", "batt"], timeout=3)
        return parse_pmset_batt(r.stdout) if r and r.returncode == 0 else None

    def screen(self, on):
        if on:
            run(["caffeinate", "-u", "-t", "2"], timeout=6)     # "user activity": wakes the display
        else:
            run(["pmset", "displaysleepnow"])

    LOCK_SNIPPET = ("import ctypes; ctypes.CDLL('/System/Library/PrivateFrameworks/login.framework/Versions/Current/"
                    "login').SACLockScreenImmediate()")
    CGSESSION = "/System/Library/CoreServices/Menu Extras/User.menu/Contents/Resources/CGSession"

    def lock(self):
        """Lock now. 1) SACLockScreenImmediate from the private login framework (what Ctrl+Cmd+Q does; run in a
        child process so a surprise there can't take the assistant down). 2) CGSession -suspend, on old macOS.
        3) Sleep the display, which locks when "Require password after screen saver begins or display is
        turned off" is set to Immediately (the default on recent macOS)."""
        r = run([sys.executable, "-c", self.LOCK_SNIPPET], timeout=10)
        if r and r.returncode == 0:
            return True
        if os.path.exists(self.CGSESSION):
            r = run([self.CGSESSION, "-suspend"])
            if r and r.returncode == 0:
                return True
        r = run(["pmset", "displaysleepnow"])
        return bool(r and r.returncode == 0)

    def suspend(self):
        run(["pmset", "sleepnow"], timeout=60)

    def launch(self, cmd):
        """Detached, in its own session, so it outlives an assistant restart (the plists set AbandonProcessGroup)."""
        try:
            p = subprocess.Popen(list(cmd), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True, cwd=str(HOME))
            threading.Thread(target=p.wait, daemon=True).start()
        except OSError as e:
            log("could not start", cmd[0], e)

    def open_cmd(self, target):
        return mac_open_cmd(target)

    def open(self, target):
        self.launch(self.open_cmd(target))

    def notify_cmd(self, title, body="", urgent=False):
        return mac_notify_cmd(title, body, urgent)

    def notify(self, title, body="", urgent=False):
        return sh(self.notify_cmd(title, body, urgent))

    # ---- media and volume
    @staticmethod
    def running_players():
        """Music and Spotify, whichever are open (asking AppleScript about a closed app would launch it)."""
        out = []
        for app in MAC_PLAYERS:
            try:
                if subprocess.run(["pgrep", "-x", app], capture_output=True, timeout=3).returncode == 0:
                    out.append(app)
            except (OSError, subprocess.TimeoutExpired):
                pass
        return out

    def media(self, action):
        running = self.running_players()
        states = {}
        if len(running) > 1:
            for app in running:
                r = run(osascript(mac_player_state_lines(app)), timeout=5)
                states[app] = r.stdout.strip() if r and r.returncode == 0 else ""
        app = choose_player(running, states)
        if app:
            return sh(osascript(mac_media_lines(app, action)))
        if action == "status":
            return "Nothing is playing (neither Music nor Spotify is open)."
        if self.media_key(action):
            return "done (sent the media key)"
        return "Nothing to control: open Music or Spotify first."

    @staticmethod
    def media_key(action):
        """Press a hardware media key (system-wide, whichever app owns Now Playing). Needs PyObjC, and
        Accessibility permission for the Python that runs the assistant."""
        key = MEDIA_KEYS.get(action)
        if key is None:
            return False
        try:
            from AppKit import NSEvent
            import Quartz
            for down in (True, False):
                flags = 0xA00 if down else 0xB00
                ev = NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
                    14, (0, 0), flags, 0, 0, None, 8, (key << 16) | ((0xA if down else 0xB) << 8), -1)
                Quartz.CGEventPost(0, ev.CGEvent())
            return True
        except Exception as e:
            log("media key failed:", e)
            return False

    def volume(self):
        r = run(osascript("output volume of (get volume settings)"), timeout=5)
        v = parse_volume(r.stdout) if r and r.returncode == 0 else None
        return f"{v}%" if v is not None else "unknown (muted, or an output without volume control)"

    def set_volume(self, percent, relative=False):
        p = int(percent)
        if relative:
            r = run(osascript("output volume of (get volume settings)"), timeout=5)
            cur = parse_volume(r.stdout) if r and r.returncode == 0 else None
            p = (cur if cur is not None else 50) + p
        p = max(0, min(100, p))
        return sh(osascript(f"set volume output volume {p}")) + "; now " + self.volume()

    def input_gain(self):
        r = run(osascript("input volume of (get volume settings)"), timeout=5)
        return parse_volume(r.stdout) if r and r.returncode == 0 else None

    def set_input_gain(self, percent):
        run(osascript(f"set volume input volume {max(0, min(100, int(percent)))}"), timeout=5)

    # ---- audio
    def open_mic(self, rate, frame, on_frame):
        return _SDSource(rate, frame, on_frame)

    def player(self, rate):
        return _SDPlayer(rate)

    def play_once(self, samples, rate=24000):
        try:
            p = _SDPlayer(rate)
            p.write(samples)
            threading.Thread(target=p.wait, daemon=True).start()
        except Exception as e:                    # sounddevice missing (e.g. the CLI's Python): no chime
            log("chime failed:", e)

    # ---- the stand-alone voice (no voice service)
    def piper_pipeline(self, piper, model, scale, rate):
        """Piper writes a WAV to a private temp folder and afplay (built in) plays it."""
        if not shutil.which("afplay"):
            return None
        return (f'd=$(mktemp -d -t jarvis) || exit 1; {shlex.quote(str(piper))} -m {shlex.quote(str(model))} '
                f'--length-scale {scale:.2f} -f "$d/speech.wav" 2>/dev/null && afplay "$d/speech.wav"; rm -rf "$d"')

    def fallback_tts(self):
        if shutil.which("say"):                   # macOS's own voice; reads stdin when given no text
            return ["say"], "stdin"
        return None, None

    def service_hint(self, name="voice"):
        return f"launchctl kickstart gui/{os.getuid()}/{LAUNCHD_LABEL.format(name)}"

    def logs_hint(self):
        return "tail -f ~/Library/Logs/Jarvis/voice.log"


def get(platform=None):
    return MacOS() if (platform or sys.platform) == "darwin" else Linux()


current = get()
IS_MAC = current.name == "macos"
