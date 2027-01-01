#!/usr/bin/env python3
"""Jarvis: a home assistant you talk to ("Hey Bob"), with a fullscreen dashboard and a desktop orb.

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
"""
import datetime as dt, fcntl, json, os, re, shlex, shutil, signal, socket, subprocess, sys, threading, time, tomllib, traceback
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jarvis_platform as PL  # noqa: E402  (everything that differs between Linux and macOS)

OS = PL.current
HOME = Path.home()
CONF = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "jarvis"
DATA = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share")) / "jarvis"
STATE = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / "jarvis"
VOICE_INBOX = STATE / "voice-inbox"
CONVO = STATE / "conversation.jsonl"
BOARD = STATE / "ui.json"
LIVE = STATE / "live.json"            # what Jarvis is saying right now, for the desktop orb
APPROVAL = STATE / "approval.json"    # actions waiting for your OK (see jarvis_approvals.py)
APPROVAL_ANSWERS = STATE / "approval-answers"
APPROVAL_RULES = CONF / "approvals.json"   # "Always allow" rules


def wake_phrase(cfg):
    """How to call it, for people: "Hey Orion"."""
    if cfg["listen"].get("wake_engine") == "openwakeword":
        return cfg["listen"]["oww_model"].replace("_", " ").title()
    return "Hey " + str(cfg["listen"]["wake_word"]).strip().title()


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def dashboard_open():
    return pid_alive(read_json(STATE / "dashboard.json", {}).get("pid"))


def dashboard_focused():
    """The dashboard is open and is the window in focus (older dashboards without the flag count as focused)."""
    d = read_json(STATE / "dashboard.json", {})
    return pid_alive(d.get("pid")) and d.get("active", True)
# Tools like claude live in ~/.local/bin, which systemd's PATH often lacks.
if str(HOME / ".local/bin") not in os.environ.get("PATH", "").split(":"):
    os.environ["PATH"] = os.environ.get("PATH", "/usr/bin") + ":" + str(HOME / ".local/bin")

DEFAULTS = {
    "power": {"night_mode": "suspend", "grace_seconds": 10, "screen_off": [], "screen_on": []},
    "assistant": {"name": "there", "assistant_name": "Bob", "say": [], "briefing_command": [], "ask_command": [],
                  "show_ui": "first", "launch": [], "links": []},
    "voice": {"enabled": True, "engine": "kokoro", "kokoro_voice": "bm_george", "model": "", "speed": 1.0,
              "greet": True, "answers": True, "command": []},
    "listen": {"enabled": True, "when": "unlocked", "wake_word": "bob", "wake_engine": "whisper",
               "stt_engine": "whisper", "elevenlabs_stt_model": "scribe_v1",
               "wake_model": "base.en", "oww_model": "hey_jarvis", "wake_threshold": 0.5, "stt_model": "small.en",
               "follow_up_seconds": 6, "end_silence": 0.8},
    "connectors": {"disabled": [], "servers": {}},
    "orb": {"enabled": True, "corner": "bottom-right", "margin": 28, "idle_opacity": 0.18},
    "approvals": {"enabled": True, "timeout_seconds": 120, "mode": "auto"},
    "agent": {"model": "claude-opus-5-5", "effort": "medium", "permission_mode": "auto", "max_turns": 40,
              "max_jobs": 3, "job_effort": "high", "job_max_turns": 120},
}


def load_config():
    cfg = {k: dict(v) for k, v in DEFAULTS.items()}
    f = CONF / "config.toml"
    if f.exists():
        try:
            loaded = tomllib.loads(f.read_text())
        except (tomllib.TOMLDecodeError, OSError) as e:
            # A typo in the config must never take the assistant down.
            log(f"config.toml is broken ({e}); using defaults")
            loaded = {}
        for section, values in loaded.items():
            if isinstance(values, dict):
                cfg.setdefault(section, {}).update(values)
    return cfg


log = PL.log
run = PL.run        # a missing or failing tool is logged and never fatal


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w") as f:
        f.write(json.dumps(obj, indent=1, ensure_ascii=False))
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


@contextmanager
def locked(name):
    """Serialise read-modify-write between the CLI, the watcher and the dashboard."""
    DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(DATA / f".{name}.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def sd_notify(msg):
    """Readiness and watchdog pings for systemd (a no-op under launchd on macOS)."""
    OS.sd_notify(msg)


# ---------------------------------------------------------------- tasks

def day(now=None):
    """A day runs 04:00 to 04:00, so late-night work counts as the same day."""
    return ((now or dt.datetime.now()) - dt.timedelta(hours=4)).date().isoformat()


def db():
    d = read_json(DATA / "tasks.json", None)
    if not isinstance(d, dict) or not isinstance(d.get("tasks"), list):
        if (DATA / "tasks.json").exists():
            # Keep the damaged file rather than silently losing it.
            (DATA / "tasks.json").replace(DATA / f"tasks.broken-{int(time.time())}.json")
        d = {"next": 1, "tasks": []}
    d.setdefault("next", max([t["id"] for t in d["tasks"]] + [0]) + 1)
    return d


def add_task(text, finished=False):
    text = " ".join(text.split())[:500]
    with locked("tasks"):
        d = db()
        d["tasks"].append({"id": d["next"], "text": text, "added": day(), "done": day() if finished else None})
        d["next"] += 1
        write_json(DATA / "tasks.json", d)
        return d["next"] - 1


def change_task(n, how):
    """how: "finish", "reopen" or "delete". Returns the task text, or None."""
    with locked("tasks"):
        d = db()
        for t in d["tasks"]:
            if t["id"] != n:
                continue
            if how == "finish" and not t["done"]:
                t["done"] = day()
            elif how == "reopen" and t["done"]:
                t["done"] = None
            elif how == "delete":
                d["tasks"].remove(t)
            else:
                return None
            write_json(DATA / "tasks.json", d)
            return t["text"]


def finish_task(n):
    return change_task(n, "finish")


def task_view():
    """Structured view of the task list, for the dashboard."""
    tasks, today = db()["tasks"], day()
    earlier = sorted({t["done"] for t in tasks if t["done"] and t["done"] < today})
    last = earlier[-1] if earlier else None
    pick = lambda t: {"id": t["id"], "text": t["text"], "added": t["added"]}
    return {"today": today, "done_today": [pick(t) for t in tasks if t["done"] == today],
            "open": [pick(t) for t in tasks if not t["done"]],
            "last_day": last, "done_last": [pick(t) for t in tasks if last and t["done"] == last]}


def summary():
    v = task_view()
    return {"today": v["today"], "done_today": [t["text"] for t in v["done_today"]],
            "open": [f'{t["id"]}. {t["text"]}' for t in v["open"]],
            "last_day": v["last_day"], "done_last": [t["text"] for t in v["done_last"]]}


def items(n):
    return f"{n} item" + ("" if n == 1 else "s")


def closing_text(s):
    out = [f"Done today: {items(len(s['done_today']))}"] + [f"  - {t}" for t in s["done_today"]]
    out += [f"Carried over: {items(len(s['open']))}"] + [f"  - {t}" for t in s["open"]]
    return "\n".join(out)


def greeting():
    hour = dt.datetime.now().hour
    return "Good morning" if 4 <= hour < 12 else "Good afternoon" if 12 <= hour < 17 else "Good evening"


# ---------------------------------------------------------------- voice

def voice_command(cfg):
    """(command, how the text goes in: "stdin" or "arg"), or (None, None) if nothing can talk."""
    v = cfg["voice"]
    if v["command"]:
        return list(v["command"]), "stdin"
    if cfg["assistant"]["say"]:                  # older setting, text as the last argument
        return list(cfg["assistant"]["say"]), "arg"
    model = Path(v["model"]).expanduser() if v["model"] else DATA / "voices/en_GB-alan-medium.onnx"
    piper = DATA / "voice/bin/piper"
    if piper.exists() and model.exists():
        rate = int(read_json(Path(f"{model}.json"), {}).get("audio", {}).get("sample_rate", 22050))
        try:
            scale = 1 / max(0.5, min(2.0, float(v["speed"])))
        except (TypeError, ValueError):
            scale = 1.0
        pipe = OS.piper_pipeline(piper, model, scale, rate)   # Linux: raw into paplay; macOS: a WAV into afplay
        if pipe:
            return ["sh", "-c", pipe], "stdin"
    return OS.fallback_tts()                                   # spd-say / espeak-ng, or macOS's say


def speakable(text, limit=700):
    """Strip what reads badly aloud, and keep long answers to their first few sentences."""
    text = re.sub(r"https?://\S+", "a link", text)
    text = re.sub(r"[*_`#>|]+", "", text)
    text = re.sub(r"^\s*(?:[-•]|\d+[.)])\s+", "", text, flags=re.M)
    # A line break is a pause: give each line an ending so list items don't run together.
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    text = " ".join(l if l[-1] in ".!?:;," else l + "." for l in lines)
    if len(text) > limit:
        cut = max(text.rfind(". ", 0, limit), text.rfind("? ", 0, limit), text.rfind("! ", 0, limit))
        text = text[:cut + 1] if cut > 100 else text[:limit]
    return text


def voice_muted():
    return bool(read_json(STATE / "voice.json", {}).get("muted"))


def set_muted(muted):
    write_json(STATE / "voice.json", {"muted": bool(muted)})
    if muted:
        shush()


def speaking():
    vs = voice_service()
    if vs and vs.get("state") == "speaking":
        return True
    pg = read_json(STATE / "speech.json", {}).get("pgid")
    if not pg:
        return False
    try:
        os.killpg(pg, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def shush():
    if voice_service():
        to_voice_service({"shush": True})
    shush_local()


def shush_local():
    pg = read_json(STATE / "speech.json", {}).get("pgid")
    if pg:
        try:
            os.killpg(pg, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    (STATE / "speech.json").unlink(missing_ok=True)


def voice_service():
    """The voice service's status, or None if it is not running."""
    st = read_json(STATE / "voice-status.json", None)
    return st if isinstance(st, dict) and time.time() - st.get("beat", 0) < 15 else None


# Approval modes, like Claude Code's. Switch live from the dashboard or `jarvis mode NAME`; no restart needed.
APPROVAL_MODE = STATE / "approval-mode.json"
APPROVAL_MODES = {
    "manual": "Ask before anything that changes things: commands, file edits, actions in connected services",
    "accept_edits": "File edits go ahead; ask before commands and actions in connected services",
    "auto": "Ask only before risky things: deleting, sudo, installing, sending email...",
    "bypass": "Never ask. Everything runs at once",
}


def approval_mode(cfg=None):
    m = read_json(APPROVAL_MODE, {}).get("mode")
    if m not in APPROVAL_MODES:
        m = str(((cfg or load_config()).get("approvals") or {}).get("mode", "auto")).replace("-", "_")
    return m if m in APPROVAL_MODES else "auto"


def set_approval_mode(mode):
    mode = str(mode).strip().lower().replace("-", "_").replace(" ", "_")
    mode = {"permissionless": "bypass", "none": "bypass", "off": "bypass", "ask": "manual", "default": "manual",
            "edits": "accept_edits", "acceptedits": "accept_edits", "automatic": "auto"}.get(mode, mode)
    if mode not in APPROVAL_MODES:
        return None
    write_json(APPROVAL_MODE, {"mode": mode, "ts": time.time()})
    return mode


# Claude plan usage (the same numbers as Claude Code's /usage), read with your Claude Code login.
# Fetched in the background at most once a minute, so the dashboard never waits on the network.
_usage = {"at": 0.0, "data": None, "busy": False}


def _fetch_usage():
    import urllib.request
    try:
        o = read_json(HOME / ".claude/.credentials.json", {}).get("claudeAiOauth") or {}
        if not o.get("accessToken"):
            return
        req = urllib.request.Request("https://api.anthropic.com/api/oauth/usage", headers={
            "Authorization": "Bearer " + o["accessToken"], "anthropic-beta": "oauth-2025-04-20", "User-Agent": "claude-code"})
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read())

        def pick(w):
            if not isinstance(w, dict) or w.get("utilization") is None:
                return None
            return {"pct": float(w.get("utilization_precise") or w["utilization"]), "resets": w.get("resets_at")}
        _usage["data"] = {"plan": o.get("subscriptionType"), "session": pick(d.get("five_hour")),
                          "week": pick(d.get("seven_day")), "week_opus": pick(d.get("seven_day_opus")),
                          "week_sonnet": pick(d.get("seven_day_sonnet")), "ts": time.time()}
    except Exception as e:
        log("claude usage:", e)
        if _usage["data"]:
            _usage["data"]["stale"] = True
    finally:
        _usage["busy"] = False


def claude_usage():
    if time.time() - _usage["at"] > 60 and not _usage["busy"]:
        _usage["at"], _usage["busy"] = time.time(), True
        threading.Thread(target=_fetch_usage, daemon=True).start()
    return _usage["data"]


def pending_approvals():
    """Actions waiting for your OK, oldest first. Empty if the voice service is not running."""
    if not voice_service():
        return []
    d = read_json(APPROVAL, {})
    now = time.time()
    return [r for r in (d.get("pending") if isinstance(d, dict) else None) or []
            if isinstance(r, dict) and r.get("expires", 0) > now][:10]


def answer_approval(rid, answer):
    """Answer a waiting request from the dashboard or the orb: allow, deny or always."""
    rid = str(rid)
    if answer not in ("allow", "deny", "always") or not re.fullmatch(r"[0-9a-f]{6,32}", rid):
        return False
    if not any(r.get("id") == rid for r in pending_approvals()):
        return False
    write_json(APPROVAL_ANSWERS / f"{rid}.json", {"answer": answer, "ts": time.time()})
    return True


def to_voice_service(msg):
    write_json(VOICE_INBOX / f"{time.time_ns()}-{os.getpid()}.json", msg)


def speak(cfg, text, wait=False):
    """Say text out loud. New speech cuts off old speech, from any process. Never raises."""
    if not cfg["voice"]["enabled"] or voice_muted():
        return False
    if voice_service():              # it owns the nicer voice and knows when you are talking
        to_voice_service({"say": str(text)})
        return True
    return speak_local(cfg, text, wait)


def speak_local(cfg, text, wait=False):
    """Speak with Piper (or another local engine) in this process."""
    text = speakable(str(text))
    cmd, how = voice_command(cfg)
    if not text or not cmd:
        if not cmd:
            log("no voice available: run install.sh, or set [voice] command in config.toml")
        return False
    shush_local()
    try:
        p = subprocess.Popen(cmd + ([text] if how == "arg" else []), text=True, start_new_session=True,
                             stdin=subprocess.PIPE if how == "stdin" else subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        log("voice failed:", e)
        return False
    write_json(STATE / "speech.json", {"pgid": p.pid})
    if how == "stdin":
        try:
            p.stdin.write(text + "\n")
            p.stdin.close()
        except OSError:
            pass

    def reap():                      # no zombies, and clear the marker when done
        p.wait()
        if read_json(STATE / "speech.json", {}).get("pgid") == p.pid:
            (STATE / "speech.json").unlink(missing_ok=True)
    if wait:
        try:
            reap()
        except KeyboardInterrupt:
            shush()
    else:
        threading.Thread(target=reap, daemon=True).start()
    return True


def mic_off():
    m = read_json(STATE / "mic.json", {})
    if m.get("off") and m.get("until") and time.time() > m["until"]:
        return False                              # a timed pause has run out
    return bool(m.get("off"))


def set_mic(off, minutes=None):
    write_json(STATE / "mic.json", {"off": bool(off), "until": time.time() + minutes * 60 if off and minutes else None})


def session_locked():
    """True while the screen is locked (logind on Linux, the Quartz session on macOS)."""
    return OS.session_locked()


def voice_state(cfg):
    vs = voice_service()
    return {"available": bool(cfg["voice"]["enabled"] and (vs or voice_command(cfg)[0])),
            "muted": voice_muted(), "speaking": speaking(), "mic_off": mic_off(),
            "mic_until": read_json(STATE / "mic.json", {}).get("until") if mic_off() else None,
            "service": vs and {k: vs.get(k) for k in ("state", "mic", "doing")}}


def conversation(n=14):
    try:
        lines = CONVO.read_text().splitlines()[-n:]
    except OSError:
        return []
    out = []
    for l in lines:
        try:
            out.append(json.loads(l))
        except ValueError:
            pass
    return out


def ask_agent(text, speak_reply, timeout=300):
    """Ask the voice service's agent and wait for its answer. None if the service is not running."""
    if not voice_service():
        return None
    rid = f"{time.time_ns()}-{os.getpid()}"
    to_voice_service({"ask": text, "id": rid, "speak": bool(speak_reply)})
    end = time.time() + timeout
    while time.time() < end:
        for e in reversed(conversation(40)):
            if e.get("reply_to") == rid:
                return e
        time.sleep(0.3)
    return {"text": None, "error": "Jarvis took too long to answer."}


# ---------------------------------------------------------------- desktop and power

class Desktop:
    def __init__(self, cfg):
        self.cfg, self.p = cfg, cfg["power"]

    """Screen, lock, sleep and launching apps. The platform layer (jarvis_platform.py) does the OS part."""

    def screen(self, on):
        custom = self.p["screen_on" if on else "screen_off"]
        if custom:
            return run(custom)
        OS.screen(on)

    def lock(self):
        return OS.lock()

    def suspend(self):
        OS.suspend()

    def launch(self, cmd):
        # Detached (a systemd unit on Linux, its own session on macOS), so restarting the assistant never closes your apps.
        OS.launch(cmd)

    def open(self, target):
        OS.open(target)

    @staticmethod
    def battery():
        """(percent, discharging), or None on a machine without a battery."""
        return OS.battery()


def night(cfg):
    """End of the day: lock, then sleep (or only turn the screen off, with night_mode = "screen")."""
    d = Desktop(cfg)
    d.lock()
    time.sleep(1.5)
    if cfg["power"]["night_mode"] == "suspend":
        d.suspend()
    else:
        d.screen(False)


# ---------------------------------------------------------------- the board (what Claude puts on screen)

SIZES = ("s", "m", "l", "xl")
ACCENTS = ("blue", "green", "amber", "red", "violet", "neutral")


def empty_board():
    return {"layout": "grid", "focus": None, "cards": []}


def board():
    b = read_json(BOARD, None)
    if not isinstance(b, dict) or not isinstance(b.get("cards"), list):
        return empty_board()
    now = time.time()
    b["cards"] = [c for c in b["cards"] if isinstance(c, dict) and (c.get("pinned") or not c.get("expires")
                                                                    or c["expires"] > now)]
    return b


def edit_board(fn):
    """Read-modify-write the board under a lock shared by the voice service and the dashboard."""
    with locked("ui"):
        b = board()
        out = fn(b)
        ids = {c["id"] for c in b["cards"]}
        if b.get("focus") not in ids:
            b["focus"] = None
            if b.get("layout") == "focus":
                b["layout"] = "grid"
        live = [c for c in b["cards"] if c.get("pinned") or (c.get("job") or {}).get("status") == "running"]
        rest = [c for c in b["cards"] if c not in live]
        keep = {id(c) for c in live + rest[-max(0, 24 - len(live)):]}   # never more than 24 cards
        b["cards"] = [c for c in b["cards"] if id(c) in keep]
        write_json(BOARD, b)
        return out


PANES = STATE / "panes.json"         # the dashboard's split-pane tree (Ghostty/tmux style), saved by the page


PANE_OPS = STATE / "pane-ops.json"   # pane commands from the assistant; the page applies the ones it hasn't seen
PANE_OP_NAMES = ("split", "show", "place", "close", "zoom", "unzoom", "equalize", "resize", "reset")


def queue_pane_op(op):
    """Queue one pane command for the dashboard page (which owns the layout and its geometry)."""
    if op.get("op") not in PANE_OP_NAMES:
        return None
    with locked("paneops"):
        q = read_json(PANE_OPS, {"seq": 0, "ops": []})
        seq = int(q.get("seq", 0)) + 1
        ops = [o for o in q.get("ops", []) if isinstance(o, dict)][-19:] + [{**op, "seq": seq, "ts": time.time()}]
        write_json(PANE_OPS, {"seq": seq, "ops": ops})
    return seq


def panes_summary():
    """The pane layout in words, for the assistant: which card is where."""
    p = read_json(PANES, None)
    if not p or not isinstance(p.get("tree"), dict):
        return "No panes yet (the dashboard lays them out when it opens)."
    titles = {c["id"]: c.get("title", c["id"]) for c in board()["cards"]}
    titles.update({"sys-todo": "To-do", "sys-rem": "Reminders", "sys-conn": "Connected services", "sys-welcome": "Welcome"})

    def walk(n):
        if "dir" in n:
            side = " | " if n["dir"] == "row" else " / "
            return f"[{walk(n['a'])}{side}{walk(n['b'])} @{round(n.get('ratio', .5) * 100)}%]"
        c = n.get("card")
        return (f"{titles.get(c, c)} ({c})" if c else "empty") + (" *focused" if n.get("id") == p.get("focused") else "")
    return walk(p["tree"]) + (" (zoomed)" if p.get("zoom") else "") + \
        "   [a | b] = side by side, [a / b] = stacked, @N% = share of the first."


def clean_panes(p):
    """Validate the split tree the page sends: leaves {id, card} and splits {id, dir, ratio, a, b}, at most 16 panes."""
    if not isinstance(p, dict) or len(json.dumps(p)) > 20000:
        return None
    leaves = []

    def node(n, depth):
        if not isinstance(n, dict) or depth > 12:
            raise ValueError
        nid = str(n.get("id", ""))[:40] or "n"
        if "dir" in n:
            if n["dir"] not in ("row", "col"):
                raise ValueError
            r = n.get("ratio", .5)
            r = min(.85, max(.15, float(r))) if isinstance(r, (int, float)) else .5
            return {"id": nid, "dir": n["dir"], "ratio": round(r, 4), "a": node(n.get("a"), depth + 1),
                    "b": node(n.get("b"), depth + 1)}
        leaves.append(nid)
        if len(leaves) > 16:
            raise ValueError
        card = n.get("card")
        return {"id": nid, "card": str(card)[:80] if card else None}
    try:
        tree = node(p.get("tree"), 0)
    except (ValueError, TypeError):
        return None
    seen = p.get("seen")
    return {"tree": tree, "focused": str(p.get("focused") or "")[:40] or None, "zoom": bool(p.get("zoom")),
            "seen": float(seen) if isinstance(seen, (int, float)) else 0}


def timers():
    t = read_json(STATE / "timers.json", [])
    return t if isinstance(t, list) else []


# ---------------------------------------------------------------- dashboard

def arrival_line(name, first):
    if not first:
        return f"Welcome back, {name}."
    open_tasks = task_view()["open"]
    line = f"{greeting()}, {name}."
    if open_tasks:
        n = len(open_tasks)
        line += f" You have {n} task{'' if n == 1 else 's'} open. First up: {open_tasks[0]['text']}."
    else:
        line += " Your list is clear."
    return line


def assistant_prompt(cfg, question):
    v, a = task_view(), cfg["assistant"]
    tasks = "\n".join(f"- {t['text']}" for t in v["open"]) or "- none"
    done = "\n".join(f"- {t['text']}" for t in v["done_today"]) or "- none"
    return (f"You are Jarvis, the desktop assistant of {a['name']}. Answer briefly, in plain text without markdown.\n"
            f"Now: {dt.datetime.now():%A %d %B %Y, %H:%M}.\nOpen tasks:\n{tasks}\nDone today:\n{done}\n\n"
            + ("Your answer will be read aloud, so keep it to a few short spoken sentences.\n\n"
               if cfg["voice"]["answers"] and voice_state(cfg)["available"] and not voice_muted() else "")
            + f"{question}")


def run_ai(cmd, text, timeout):
    """Either substitute {prompt} in the command, or pass the text on stdin."""
    if any("{prompt}" in c for c in cmd):
        r = run([c.replace("{prompt}", text) for c in cmd], timeout=timeout, cwd=HOME)
    else:
        r = run(cmd, input=text, timeout=timeout, cwd=HOME)
    if r is None:
        return None, "The assistant command did not start or took too long."
    if r.returncode:
        return None, (r.stderr.strip() or "The assistant command failed.")[:500]
    return r.stdout.strip(), None


class Dashboard:
    """A small local web server behind the fullscreen window. It lives only while the window does."""

    def __init__(self, cfg, on_close=lambda: None):
        import secrets, threading
        from http.server import ThreadingHTTPServer
        self.cfg, self.on_close, self.threading = cfg, on_close, threading
        self.token = secrets.token_urlsafe(18)
        self.profile_cache = (0, None)
        self.brief_lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/{self.token}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        # The desktop orb hides meanwhile. "approvals": this dashboard shows approval prompts itself.
        write_json(STATE / "dashboard.json", {"pid": os.getpid(), "approvals": True})

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        if read_json(STATE / "dashboard.json", {}).get("pid") == os.getpid():
            (STATE / "dashboard.json").unlink(missing_ok=True)

    def profile(self):
        t, v = self.profile_cache
        if time.time() - t > 20:
            v = OS.power_profile()            # power-profiles-daemon on Linux; macOS has none (None)
            self.profile_cache = (time.time(), v)
        return v

    def state(self):
        a = self.cfg["assistant"]
        b = Desktop.battery()
        return {"name": a["name"], "greeting": greeting(), **task_view(),
                "links": [l for l in a["links"] if isinstance(l, dict) and l.get("url")],
                "battery": {"percent": b[0], "discharging": b[1]} if b else None,
                "profile": self.profile(), "ask": bool(a["ask_command"]),
                "briefing": bool(a["briefing_command"]), "night_mode": self.cfg["power"]["night_mode"],
                "host": socket.gethostname(), "voice": voice_state(self.cfg), "conversation": conversation(),
                "board": board(), "panes": read_json(PANES, None), "pane_ops": read_json(PANE_OPS, {"seq": 0, "ops": []}), "timers": timers()[:8],
                "assistant": a["assistant_name"],
                "wake": wake_phrase(self.cfg), "connectors": read_json(STATE / "connectors.json", []),
                "approvals": pending_approvals(), "approval_mode": approval_mode(self.cfg),
                "approval_modes": APPROVAL_MODES, "claude_usage": claude_usage()}

    def briefing(self, fresh=False):
        a = self.cfg["assistant"]
        if not a["briefing_command"]:
            return {"text": None}
        s = summary()
        key = json.dumps([s["done_today"], s["open"], day(), greeting()], ensure_ascii=False)
        with self.brief_lock:        # one AI call at a time, and never the same one twice
            cache = read_json(STATE / "briefing.json", {})
            if not fresh and cache.get("key") == key:
                return {"text": cache["text"]}
            text, err = run_ai(a["briefing_command"], json.dumps(s, ensure_ascii=False), 120)
            if err:
                return {"text": None, "error": err}
            write_json(STATE / "briefing.json", {"key": key, "text": text})
            return {"text": text}

    def act(self, action, body):
        text = str(body.get("text", "")).strip()
        if action in ("add", "did"):
            if not text:
                return {"error": "Nothing to add."}
            return {"id": add_task(text, action == "did")}
        if action in ("finish", "reopen", "delete"):
            return {"ok": change_task(int(body.get("id", 0)), action) is not None}
        if action == "night":
            speak(self.cfg, f"That's the day, {self.cfg['assistant']['name']}. Good night.", wait=True)
            self.threading.Timer(1.5, night, args=(self.cfg,)).start()   # answer first, then lock and sleep
            return {"ok": True}
        if action == "pause":
            set_mic(True, max(1, min(24 * 60, int(body.get("minutes", 30)))))
            return {"ok": True}
        if action == "wake":
            set_mic(False)
            return {"ok": True}
        if action == "lock":
            return {"ok": Desktop(self.cfg).lock()}
        if action == "ask":
            if text and voice_service():
                e = ask_agent(text[:4000], self.cfg["voice"]["answers"])
                return {"text": e.get("text")} if e.get("text") is not None else {"error": e.get("error", "No answer.")}
            cmd = self.cfg["assistant"]["ask_command"]
            if not cmd:
                return {"error": "Set ask_command in ~/.config/jarvis/config.toml to enable this."}
            if not text:
                return {"error": "Ask something first."}
            out, err = run_ai(cmd, assistant_prompt(self.cfg, text[:4000]), 180)
            if out is None:
                return {"error": err}
            if self.cfg["voice"]["answers"]:
                speak(self.cfg, out)
            return {"text": out}
        if action == "say":
            return {"ok": speak(self.cfg, text)}
        if action == "shush":
            shush()
            return {"ok": True}
        if action == "card":
            cid, op = str(body.get("id", "")), body.get("op")
            if op == "cancel":
                if voice_service():
                    to_voice_service({"cancel_job": cid})
                    return {"ok": True}
                op = "dismiss"

            def change(b):
                for c in b["cards"]:
                    if c["id"] == cid:
                        if op == "dismiss":
                            b["cards"].remove(c)
                        elif op == "pin":
                            c["pinned"] = not c.get("pinned")
                        elif op == "focus":
                            b["layout"], b["focus"] = "focus", cid
                        return True
                if op == "unfocus":
                    b["layout"], b["focus"] = "grid", None
                    return True
                return False
            return {"ok": edit_board(change)}
        if action == "layout":
            mode = body.get("mode") if body.get("mode") in ("grid", "focus", "ambient") else "grid"
            edit_board(lambda b: b.update(layout=mode, focus=b.get("focus") if mode == "focus" else None))
            return {"ok": True}
        if action == "panes":
            p = clean_panes(body)
            if p is None:
                return {"error": "Bad pane layout."}
            write_json(PANES, p)
            return {"ok": True}
        if action == "cancel_timer":
            due = body.get("due")
            with locked("timers"):
                write_json(STATE / "timers.json", [t for t in timers() if t.get("due") != due])
            return {"ok": True}
        if action == "reconnect":
            if not voice_service():
                return {"error": "The voice service is not running."}
            to_voice_service({"reconnect": str(body.get("name", ""))})
            return {"ok": True}
        if action == "mic":
            set_mic(bool(body.get("off")))
            return {"ok": True}
        if action == "mute":
            set_muted(bool(body.get("muted")))
            return {"ok": True}
        if action == "mode":
            m = set_approval_mode(body.get("mode", ""))
            return {"ok": True, "mode": m} if m else {"error": "Unknown mode."}
        if action == "approval":
            ok = answer_approval(body.get("id", ""), body.get("answer"))
            return {"ok": True} if ok else {"error": "That request is no longer waiting."}
        if action == "close":
            self.threading.Timer(0.05, self.on_close).start()
            return {"ok": True}
        return {"error": f"Unknown action {action}"}

    def handler(self):
        from http.server import BaseHTTPRequestHandler
        dash, page = self, Path(__file__).resolve().with_name("ui.html")

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def allowed(self):
                # The token stops other local pages; the Host check stops DNS rebinding.
                host_ok = self.headers.get("Host") == f"127.0.0.1:{dash.port}"
                origin = self.headers.get("Origin")
                origin_ok = origin in (None, f"http://127.0.0.1:{dash.port}")
                return host_ok and origin_ok and self.path.startswith(f"/{dash.token}/")

            def send(self, code, body, ctype="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                # Cards may show https images; HTML cards run in sandboxed srcdoc frames with no network.
                self.send_header("Content-Security-Policy",
                                 "default-src 'self'; img-src 'self' https: data:; style-src 'self' 'unsafe-inline'; "
                                 "script-src 'self' 'unsafe-inline'; frame-src 'self' about:; connect-src 'self'; "
                                 "font-src 'self' data:")
                self.end_headers()
                self.wfile.write(data)

            def route(self):
                return self.path[len(dash.token) + 2:].split("?")[0]

            def do_GET(self):
                if not self.allowed():
                    return self.send(403, {"error": "forbidden"})
                r = self.route()
                try:
                    if r == "":
                        return self.send(200, page.read_bytes(), "text/html; charset=utf-8")
                    if r == "api/state":
                        return self.send(200, dash.state())
                    if r == "api/briefing":
                        return self.send(200, dash.briefing("fresh" in self.path))
                except Exception as e:
                    log("dashboard error:", traceback.format_exc())
                    return self.send(500, {"error": str(e)})
                self.send(404, {"error": "not found"})

            def do_POST(self):
                if not self.allowed() or not self.route().startswith("api/"):
                    return self.send(403, {"error": "forbidden"})
                try:
                    n = min(int(self.headers.get("Content-Length") or 0), 64 * 1024)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    self.send(200, dash.act(self.route()[4:], body if isinstance(body, dict) else {}))
                except Exception as e:
                    log("dashboard error:", traceback.format_exc())
                    self.send(500, {"error": str(e)})
        return H


def ui(cfg, serve_only=False):
    if serve_only:                   # for testing in a normal browser
        import threading
        done = threading.Event()
        d = Dashboard(cfg, done.set)
        print(d.url, flush=True)
        try:
            done.wait()
        except KeyboardInterrupt:
            pass
        d.stop()
        return
    if PL.IS_MAC:
        return ui_mac(cfg)
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gdk", "4.0")
        gi.require_version("WebKit", "6.0")
    except (ImportError, ValueError):
        # The watcher's venv has no GTK; the system Python does.
        system = "/usr/bin/python3"
        if sys.executable != system and Path(system).exists():
            os.execv(system, [system, str(Path(__file__).resolve()), "ui"])
        sys.exit("The dashboard needs GTK 4 and WebKitGTK 6: sudo pacman -S python-gobject webkitgtk-6.0")
    from gi.repository import Gdk, Gio, GLib, Gtk, WebKit

    app = Gtk.Application(application_id="dev.jarvis.Dashboard")
    box = {}

    def open_outside(uri):
        try:
            Gio.AppInfo.launch_default_for_uri(uri, None)
        except GLib.Error as e:
            log("could not open", uri, e)

    def on_policy(view, decision, kind):
        if kind in (WebKit.PolicyDecisionType.NAVIGATION_ACTION, WebKit.PolicyDecisionType.NEW_WINDOW_ACTION):
            uri = decision.get_navigation_action().get_request().get_uri()
            if uri.startswith(("about:", "data:")):     # HTML cards render in srcdoc frames
                return False
            if not uri.startswith(box["dash"].url):
                decision.ignore()
                open_outside(uri)
                return True
        return False

    def activate(app):
        if "win" in box:             # second launch: bring the existing window forward
            box["view"].evaluate_javascript("window.refresh && refresh()", -1, None, None, None, None, None)
            box["win"].fullscreen()
            box["win"].present()
            return
        box["dash"] = Dashboard(cfg, lambda: GLib.idle_add(app.quit))
        win = Gtk.ApplicationWindow(application=app, title="Jarvis")
        view = WebKit.WebView()
        bg = Gdk.RGBA()
        bg.parse("#07090c")
        view.set_background_color(bg)
        view.connect("decide-policy", on_policy)
        view.load_uri(box["dash"].url)
        view.connect("load-changed", lambda v, ev: ev == WebKit.LoadEvent.FINISHED and v.evaluate_javascript(
            f"window.setAsleep && setAsleep({'false' if win.is_active() else 'true'})", -1, None, None, None, None, None))
        win.set_child(view)

        def focus_changed(w, _pspec):    # the orb shows while the dashboard is open but not in focus
            d = read_json(STATE / "dashboard.json", {})
            if d.get("pid") == os.getpid():
                d["active"] = bool(w.is_active())
                write_json(STATE / "dashboard.json", d)
            # Tell the page too, so it stops animating and polls slowly while in the background (saves CPU).
            view.evaluate_javascript(f"window.setAsleep && setAsleep({'false' if w.is_active() else 'true'})",
                                            -1, None, None, None, None, None)
        win.connect("notify::is-active", focus_changed)
        win.fullscreen()
        win.present()
        view.grab_focus()
        box.update(win=win, view=view)

    app.connect("activate", activate)
    app.connect("shutdown", lambda *_: box.get("dash") and box["dash"].stop())
    app.run([sys.argv[0]])


DASH_RAISE = STATE / "dashboard-raise.json"   # macOS: a second `jarvis ui` asks the open dashboard to come forward


def ui_mac(cfg):
    """The dashboard on macOS: the same page and server in a pywebview (Cocoa + WKWebView) window, fullscreen.

    Esc and the close button behave as on Linux: the page asks the server to close, and the window goes.
    Focus comes from Cocoa's key-window notifications (pywebview has no focus event), and is passed to the
    page with setAsleep() and to the orb through dashboard.json, exactly like the GTK version."""
    d = read_json(STATE / "dashboard.json", {})
    if d.get("pid") not in (None, os.getpid()) and pid_alive(d.get("pid")):
        write_json(DASH_RAISE, {"ts": time.time()})          # one dashboard: bring the open one forward
        return
    try:
        import webview
    except ImportError:
        sys.exit("The dashboard needs pywebview: run ./install-macos.sh (it installs requirements-macos.txt)")

    box = {}
    dash = Dashboard(cfg, lambda: box.get("win") and box["win"].destroy())
    win = webview.create_window("Jarvis", dash.url, fullscreen=True, background_color="#07090C",
                                text_select=True, confirm_close=False)
    box["win"] = win

    def js(code):
        # evaluate_js waits for the main thread, so never call it from there (the Cocoa callbacks run on it).
        threading.Thread(target=lambda: _safe_js(win, code), daemon=True).start()

    def set_active(active):
        d = read_json(STATE / "dashboard.json", {})
        if d.get("pid") == os.getpid() and d.get("active", True) != active:
            d["active"] = active
            write_json(STATE / "dashboard.json", d)
        js(f"window.setAsleep && setAsleep({'false' if active else 'true'})")

    def watch_focus():
        """NSWindow key notifications: the only windows in this process are ours."""
        try:
            from Foundation import NSNotificationCenter, NSOperationQueue
            nc, q = NSNotificationCenter.defaultCenter(), NSOperationQueue.mainQueue()
            box["observers"] = [
                nc.addObserverForName_object_queue_usingBlock_("NSWindowDidBecomeKeyNotification", None, q,
                                                               lambda n: set_active(True)),
                nc.addObserverForName_object_queue_usingBlock_("NSWindowDidResignKeyNotification", None, q,
                                                               lambda n: set_active(False)),
            ]
        except Exception as e:                # no PyObjC Foundation: fall back to pywebview's own events
            log("dashboard focus tracking (Cocoa) unavailable:", e)

    def watch_raise():
        seen = read_json(DASH_RAISE, {}).get("ts", 0)
        while "closed" not in box:
            time.sleep(0.5)
            ts = read_json(DASH_RAISE, {}).get("ts", 0)
            if ts != seen:
                seen = ts
                try:
                    win.restore()
                    win.show()
                    from PyObjCTools import AppHelper
                    from AppKit import NSApplication
                    AppHelper.callAfter(lambda: NSApplication.sharedApplication().activateIgnoringOtherApps_(True))
                except Exception as e:
                    log("could not bring the dashboard forward:", e)
                js("window.refresh && refresh()")

    ev = win.events
    ev.loaded += lambda *a: js("window.setAsleep && setAsleep(false)")
    ev.minimized += lambda *a: set_active(False)
    ev.restored += lambda *a: set_active(True)
    ev.closed += lambda *a: box.update(closed=True)

    def started():
        try:
            from PyObjCTools import AppHelper
            AppHelper.callAfter(watch_focus)          # Cocoa observers belong on the main thread
        except ImportError:
            log("PyObjC missing: the dashboard can't follow focus (the orb may show while it is in front)")
        watch_raise()
    try:
        webview.start(started)            # blocks until the window closes; `started` runs on a helper thread
    finally:
        box["closed"] = True
        dash.stop()


def _safe_js(win, code):
    try:
        win.evaluate_js(code)
    except Exception as e:
        log("dashboard script failed:", e)


# ---------------------------------------------------------------- commands

def close_day(cfg):
    print(closing_text(summary()))
    g = cfg["power"]["grace_seconds"]
    what = "Locking and sleeping" if cfg["power"]["night_mode"] == "suspend" else "Locking"
    print(f"\nThat's the day. {what} in {g} s. Ctrl+C to cancel.")
    try:
        time.sleep(g)
    except KeyboardInterrupt:
        sys.exit("\nCancelled.")
    night(cfg)


def status_line(cfg):
    vs = voice_service()
    if not vs:
        return f"not running ({OS.service_hint('voice')})"
    out = f"{vs.get('state')}, " + ("not listening" if mic_off() else "listening" if vs.get("mic") else "mic closed (screen locked)")
    if vs.get("jobs"):
        out += f", {vs['jobs']} background job(s)"
    return out + ("." if mic_off() else f'. Say "{wake_phrase(cfg)}".')


def main():
    args = sys.argv[1:]
    cmd, rest, cfg = (args[0] if args else "help"), args[1:], load_config()
    text = " ".join(rest).strip()
    if cmd == "ui":
        ui(cfg, serve_only=text == "--serve")
    elif cmd in ("add", "did") and text:
        print(f"{'Logged' if cmd == 'did' else 'Added'} {add_task(text, cmd == 'did')}. {text}")
    elif cmd == "finish" and text.isdigit():
        t = finish_task(int(text))
        print(f"Finished: {t}" if t else "No open task with that number.")
    elif cmd == "list":
        print(closing_text(summary()).replace("Carried over", "Open"))
    elif cmd == "done":
        close_day(cfg)
    elif cmd == "pause":
        m = int(text) if text.isdigit() else 30
        set_mic(True, m)
        print(f"Not listening for {m} minute{'s' if m != 1 else ''}. `jarvis mic on` to resume sooner.")
    elif cmd == "say" and text:
        if not speak(cfg, text, wait=True):
            sys.exit("Not spoken: the voice is muted, disabled or not installed.")
    elif cmd == "ask" and text:
        e = ask_agent(text, speak_reply=False)
        if e is None:
            sys.exit("The voice service is not running: " + OS.service_hint("voice"))
        print(e.get("text") or e.get("error"))
    elif cmd == "mic" and text in ("on", "off"):
        set_mic(text == "off")
        print("Not listening." if text == "off" else f"Listening for \"{wake_phrase(cfg)}\".")
    elif cmd == "connectors":
        c = read_json(STATE / "connectors.json", None)
        if not c:
            sys.exit("No connector status yet (the voice service reports it a few seconds after it starts).")
        for x in c:
            print(f"{x['status']:11} {x['name']}" + (f"  ({x['tools']} tools)" if x.get("tools") else "")
                  + (f"  {x['error']}" if x.get("error") else ""))
        print("\nAdd Gmail, Google Calendar, Microsoft 365 (Outlook) and more at https://claude.ai/settings/connectors")
    elif cmd == "wake-test":
        voice = DATA / "voice/bin/python"
        os.execv(str(voice), [str(voice), str(Path(__file__).resolve().with_name("jarvis_voice.py")), "--wake-test"])
    elif cmd == "orb":
        # Linux: the system Python has GTK 3. macOS: the voice environment has PyObjC.
        py = str(DATA / "voice/bin/python") if PL.IS_MAC else "/usr/bin/python3"
        if PL.IS_MAC and not Path(py).exists():
            py = sys.executable
        os.execv(py, [py, str(Path(__file__).resolve().with_name("jarvis_orb.py"))])
    elif cmd == "shush":
        shush()
    elif cmd in ("mute", "unmute"):
        set_muted(cmd == "mute")
        print("Voice muted." if cmd == "mute" else "Voice on.")
    elif cmd == "screen" and text in ("on", "off"):
        Desktop(cfg).screen(text == "on")
    elif cmd == "status":
        print(status_line(cfg))
    elif cmd == "mode":
        if text:
            m = set_approval_mode(text)
            print(f"Approval mode: {m}. {APPROVAL_MODES[m]}." if m else "Modes: " + ", ".join(APPROVAL_MODES))
        else:
            m = approval_mode(cfg)
            print(f"Approval mode: {m}. {APPROVAL_MODES[m]}.\nSwitch with: jarvis mode manual | accept_edits | auto | bypass")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
