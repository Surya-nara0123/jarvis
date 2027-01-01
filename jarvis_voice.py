#!/usr/bin/env python3
"""Jarvis voice: "Hey Jarvis", speech to text, a Claude agent that can do real work, and a natural voice.

Runs as jarvis-voice.service with its own venv (~/.local/share/jarvis/voice).
It listens while your screen is unlocked (see [listen] when in config.toml).

  wake word   any name you pick ("Hey Orion"): VAD + tiny Whisper, or openWakeWord  (local)
  speech      faster-whisper                       (local)
  brain       Claude Agent SDK, Claude Code tools  (your claude login)
  voice       Kokoro, streamed sentence by sentence (local)
"""
import asyncio, collections, datetime as dt, difflib, json, os, queue, re, subprocess, sys, threading, time, traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jarvis as J  # noqa: E402  (shared config, files and helpers)
import jarvis_approvals as A  # noqa: E402  (asks you before risky actions)
import warnings  # noqa: E402
# Jarvis's own tools are allowed outright on purpose, so the SDK's note that they skip can_use_tool is noise.
warnings.filterwarnings("ignore", message="can_use_tool will not be invoked for")
import numpy as np  # noqa: E402

RATE, FRAME = 16000, 1280            # 80 ms frames, what the wake word model wants
SEC = FRAME / RATE
log = J.log


# ---------------------------------------------------------------- small helpers

def tone(freqs, ms=70, rate=24000, vol=0.18):
    """A soft chime: one short note per frequency, with a gentle envelope."""
    out = []
    for f in freqs:
        t = np.arange(int(rate * ms / 1000)) / rate
        env = np.sin(np.pi * t / t[-1]) ** 2
        out.append((np.sin(2 * np.pi * f * t) * env * vol).astype(np.float32))
    return np.concatenate(out)


CHIME_WAKE = tone([660, 990])
CHIME_DONE = tone([880, 660], ms=55, vol=0.12)
CHIME_NOPE = tone([440, 330], ms=80, vol=0.12)


def play_once(samples, rate=24000):
    """Fire-and-forget playback of a short sound."""
    try:
        p = subprocess.Popen(["paplay", "--raw", "--format=float32le", f"--rate={rate}", "--channels=1",
                              "--client-name=Jarvis"], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        p.stdin.write(samples.tobytes())
        p.stdin.close()
        threading.Thread(target=p.wait, daemon=True).start()
    except OSError:
        pass


class Sentences:
    """Turns a stream of text into speakable sentences as soon as each one is complete."""
    END = re.compile(r"(.+?[.!?…:;])(\s+)", re.S)

    def __init__(self):
        self.buf = ""

    def feed(self, text):
        self.buf += text
        out = []
        while True:
            m = self.END.match(self.buf)
            if not m:
                break
            s = m.group(1).strip()
            if len(s) < 12 and not re.search(r"[.!?…]$", s):   # tiny clause: wait for more
                break
            out.append(s)
            self.buf = self.buf[m.end():]
        if "\n" in self.buf:                                    # a line break is a sentence end too
            head, _, self.buf = self.buf.rpartition("\n")
            out += [l.strip() for l in head.splitlines() if l.strip()]
        return out

    def flush(self):
        s, self.buf = self.buf.strip(), ""
        return [s] if s else []


JUNK = {"", "you", "thank you", "thanks", "thank you.", "bye", "thanks for watching", "okay", "hmm", "uh", "um"}
STOP = re.compile(r"^(stop|never ?mind|cancel|that's all|that is all|shut up|quiet|be quiet|shh+)\b", re.I)


def clean_transcript(text):
    text = " ".join(text.split())
    text = re.sub(r"^(hey[, ]+)?jarvis[,.!?]*\s*", "", text, flags=re.I)
    return text.strip()


# ---------------------------------------------------------------- wake word

LEAD = {"hey", "hi", "ok", "okay", "yo", "hello", "hay", "a", "oh"}
_HP = None


def clean_audio(pcm):
    """int16 -> float32 for Whisper, minus mains hum and rumble (this laptop's mic hums around 170 Hz)."""
    global _HP
    from scipy.signal import butter, sosfilt
    if _HP is None:
        _HP = butter(4, 300, "highpass", fs=RATE, output="sos")
    a = sosfilt(_HP, pcm.astype(np.float32) / 32768)
    return (a / max(1e-3, float(np.abs(a).max())) * 0.8).astype(np.float32)


def wake_match(text, word):
    """If text starts with the wake word (optionally after "hey"), return (True, where the command starts)."""
    want = re.sub(r"[^a-z' ]", "", word.lower()).split()
    toks = [(m.group().lower(), m.end()) for m in re.finditer(r"[A-Za-z']+", text)]
    if not want or not toks:
        return False, 0
    target = "".join(want)
    for i in range(min(4, len(toks))):
        if any(t not in LEAD for t, _ in toks[:i]):
            break
        for n in (len(want), len(want) + 1):             # "O Ryan": a short fragment may merge with the next word
            part = toks[i:i + n]
            if len(part) < n or (n > len(want) and (len(part[0][0]) > 2 or part[0][0] in LEAD)):
                continue
            if difflib.SequenceMatcher(None, "".join(t for t, _ in part), target).ratio() >= 0.8:
                return True, part[-1][1]
    return False, 0


class WhisperWake:
    """Any wake word. A cheap voice detector finds speech; a small Whisper model checks it for the name."""

    def __init__(self, cfg, VAD, WhisperModel, shared=None):
        L = cfg["listen"]
        self.word = str(L["wake_word"]).strip() or "bob"
        self.model = shared or WhisperModel(L["wake_model"], device="cpu", compute_type="int8", cpu_threads=2,
                                            download_root=str(J.DATA / "whisper"))
        self.VAD = VAD
        self.reset()

    def reset(self):
        self.vad = self.VAD()
        self.pre = collections.deque(maxlen=5)          # 0.4 s before speech starts
        self.frames, self.speech, self.quiet, self.voiced = [], False, 0.0, 0

    def feed(self, f):
        p = float(np.max(self.vad.predict(f, frame_size=640)))
        if not self.speech:
            self.pre.append(f)
            if p > 0.5:
                self.speech, self.frames, self.quiet, self.voiced = True, list(self.pre), 0.0, 1
            return None
        self.frames.append(f)
        if p > 0.5:
            self.voiced, self.quiet = self.voiced + 1, 0.0
        else:
            self.quiet += SEC
        ended, long = self.quiet >= 0.35, len(self.frames) * SEC >= 2.6
        if not (ended or long):
            return None
        pcm, voiced = np.concatenate(self.frames), self.voiced
        self.speech, self.frames, self.pre = False, [], collections.deque(maxlen=5)
        if voiced < 3:
            return None
        text = self.check(pcm)
        hit, at = wake_match(text, self.word)
        if not hit:
            return None
        log(f"wake word in {text!r}")
        return {"pcm": pcm, "rest": text[at:].strip(" ,.!?"), "ongoing": not ended}

    def check(self, pcm):
        segs, _ = self.model.transcribe(clean_audio(pcm), language="en", beam_size=1,
                                        without_timestamps=True, condition_on_previous_text=False,
                                        vad_filter=False)
        return " ".join(x.text for x in segs).strip()


class OwwWake:
    """The pretrained openWakeWord models: hey_jarvis, hey_mycroft, alexa, hey_rhasspy."""

    def __init__(self, cfg):
        from openwakeword.model import Model
        self.name, self.thr = cfg["listen"]["oww_model"], float(cfg["listen"]["wake_threshold"])
        self.model = Model(wakeword_models=[self.name], inference_framework="onnx")

    def reset(self):
        self.model.reset()

    def feed(self, f):
        if self.model.predict(f).get(self.name, 0) >= self.thr:
            return {"pcm": None, "rest": "", "ongoing": False}
        return None


# ---------------------------------------------------------------- what the orb shows

class Live:
    """What is being said right now, with word timing, for the desktop orb's text bubble."""

    def __init__(self):
        self.lock = threading.Lock()
        self.d = {"id": 0, "heard": "", "segments": [], "done": True, "done_at": 0, "cancelled": False}

    def _write(self):
        J.write_json(J.LIVE, self.d)

    def _new(self, heard=""):
        self.d = {"id": self.d["id"] + 1, "heard": heard, "segments": [], "done": False, "done_at": 0,
                  "cancelled": False}

    def heard(self, text):
        with self.lock:
            self._new(text)
            self._write()

    def segment(self, text, dur):
        with self.lock:
            if self.d["done"]:
                self._new()
            segs = self.d["segments"]
            start = max(time.time(), segs[-1]["start"] + segs[-1]["dur"] if segs else 0)
            segs.append({"text": text, "start": start, "dur": max(0.3, float(dur))})
            del segs[:-40]
            self._write()

    def finish(self, cancelled=False):
        with self.lock:
            if self.d["done"]:
                return
            self.d.update(done=True, done_at=time.time(), cancelled=cancelled)
            self._write()


# ---------------------------------------------------------------- microphone

class Mic:
    """Raw 16 kHz mono from PipeWire via parec. Closed whenever we are not allowed to listen."""

    def __init__(self):
        self.p, self.q = None, queue.Queue(maxsize=250)
        self.frames = self.clipped = 0

    def watch_level(self, f):
        """A mic that clips turns your voice into noise. Turn the input gain down until it stops."""
        self.frames += 1
        self.clipped += int(np.count_nonzero(np.abs(f.astype(np.int32)) >= 32000))
        if self.frames < 100:                      # judge every 8 seconds
            return
        ratio = self.clipped / (self.frames * FRAME)
        self.frames = self.clipped = 0
        if ratio > 0.02:
            r = J.run(["pactl", "get-source-volume", "@DEFAULT_SOURCE@"])
            m = re.search(r"(\d+)%", r.stdout if r else "")
            if m and int(m.group(1)) > 15:
                J.run(["pactl", "set-source-volume", "@DEFAULT_SOURCE@", f"{max(15, int(m.group(1)) - 10)}%"])
                log(f"microphone was clipping ({ratio:.0%} of samples); input gain lowered from {m.group(1)}%")

    @property
    def open_(self):
        return self.p is not None and self.p.poll() is None

    def open(self):
        if self.open_:
            return
        self.close()
        self.p = subprocess.Popen(["parec", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1",
                                   "--latency-msec=40", "--client-name=Jarvis"],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        threading.Thread(target=self._read, args=(self.p,), daemon=True).start()
        log("microphone on")

    def _read(self, p):
        n = FRAME * 2
        while True:
            b = p.stdout.read(n)
            if not b or len(b) < n:
                return
            f = np.frombuffer(b, np.int16)
            try:
                self.q.put_nowait(f)
            except queue.Full:       # we fell behind: drop the oldest audio, never block the reader
                try:
                    self.q.get_nowait()
                except queue.Empty:
                    pass
                self.q.put_nowait(f)

    def read(self, timeout=1.0):
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            if not self.open_:
                raise RuntimeError("microphone stopped")
            return None

    def drain(self):
        while not self.q.empty():
            try:
                self.q.get_nowait()
            except queue.Empty:
                break

    def close(self):
        if self.p:
            self.p.terminate()
            try:
                self.p.wait(2)
            except subprocess.TimeoutExpired:
                self.p.kill()
            log("microphone off")
        self.p = None
        self.drain()


# ---------------------------------------------------------------- voice out

class Speaker:
    """Speaks queued sentences one after another. stop() cuts it off at once."""

    def __init__(self, cfg, on_start=lambda text, dur: None):
        self.cfg, self.v, self.on_start = cfg, cfg["voice"], on_start
        self.q, self.gen, self.pending, self.player = queue.Queue(), 0, 0, None
        self.play_q = queue.Queue(maxsize=3)     # synthesized sentences waiting to play (synth runs ahead)
        self.kokoro = None
        self.lock = threading.Lock()
        self.eleven_key = self._eleven_key() if self.v["engine"] == "elevenlabs" else None
        if self.v["engine"] == "elevenlabs":
            log("ElevenLabs voice" if self.eleven_key else "ElevenLabs key missing, using Kokoro")
        if self.v["engine"] in ("kokoro", "elevenlabs"):     # Kokoro is also ElevenLabs' fallback
            vd = J.DATA / "voices"
            try:
                from kokoro_onnx import Kokoro
                self.kokoro = Kokoro(str(vd / "kokoro-v1.0.onnx"), str(vd / "voices-v1.0.bin"))
            except Exception as e:
                log("Kokoro unavailable, using Piper:", e)
        threading.Thread(target=self._work, daemon=True).start()
        threading.Thread(target=self._play_work, daemon=True).start()

    def busy(self):
        return self.pending > 0

    def say(self, text):
        parts = Sentences().feed(text + "\n") if "\n" not in text.strip() else [text]
        for s in parts or [text]:
            with self.lock:
                self.pending += 1
            self.q.put((self.gen, s))

    def stop(self):
        with self.lock:
            self.gen += 1
            p = self.player
        if p and p.poll() is None:
            p.kill()
        J.shush_local()

    @staticmethod
    def _eleven_key():
        k = os.environ.get("ELEVENLABS_API_KEY", "").strip()
        f = Path.home() / ".config/jarvis/elevenlabs_key"
        if not k and f.exists():
            k = f.read_text().strip()
        return k or None

    def _eleven(self, text):
        """ElevenLabs over HTTPS: raw 24 kHz 16-bit PCM back, as float32 samples."""
        import urllib.request
        voice = self.v.get("elevenlabs_voice", "JBFqnCBsd6RMkjVDRZzb")      # George, British
        try:
            speed = max(0.7, min(1.2, float(self.v.get("speed", 1.0))))
        except (TypeError, ValueError):
            speed = 1.0
        body = json.dumps({"text": text, "model_id": self.v.get("elevenlabs_model", "eleven_flash_v2_5"),
                           "voice_settings": {"stability": 0.5, "similarity_boost": 0.75, "speed": speed}}).encode()
        req = urllib.request.Request(
            f"https://api.elevenlabs.io/v1/text-to-speech/{voice}/stream?output_format=pcm_24000",
            data=body, headers={"xi-api-key": self.eleven_key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            pcm = r.read()
        pcm = pcm[:len(pcm) // 2 * 2]
        return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0, 24000

    def _synth(self, text):
        if self.eleven_key:
            try:
                return self._eleven(text)
            except Exception as e:
                log("ElevenLabs failed, using Kokoro for this line:", str(e)[:200])
        voice = self.v["kokoro_voice"]
        lang = "en-gb" if voice.startswith("b") else "en-us"
        try:
            speed = max(0.5, min(2.0, float(self.v["speed"])))
        except (TypeError, ValueError):
            speed = 1.0
        return self.kokoro.create(text, voice=voice, speed=speed, lang=lang)

    def _done(self):
        with self.lock:
            self.pending = max(0, self.pending - 1)
            if self.pending == 0:
                self.player = None

    @staticmethod
    def _trim(samples, rate, thr=0.01, keep_ms=(40, 90)):
        """Cut Kokoro's silent padding at both ends, keeping a short natural pause."""
        loud = np.flatnonzero(np.abs(samples) > thr)
        if not len(loud):
            return samples
        a = max(0, loud[0] - int(rate * keep_ms[0] / 1000))
        b = min(len(samples), loud[-1] + int(rate * keep_ms[1] / 1000))
        return samples[a:b]

    def _work(self):
        """Stage one: turn queued sentences into audio, running ahead of playback."""
        while True:
            gen, text = self.q.get()
            handed_off = False
            try:
                if gen != self.gen or J.voice_muted():
                    continue
                text = J.speakable(text, limit=1200)
                if not text:
                    continue
                if not self.kokoro and not self.eleven_key:   # Piper path: play in order via the player stage
                    self.play_q.put((gen, text, None, None))
                    handed_off = True
                    continue
                samples, rate = self._synth(text)
                if gen != self.gen:
                    continue
                self.play_q.put((gen, text, self._trim(samples, rate), rate))
                handed_off = True
            except Exception:
                log("speech error:", traceback.format_exc())
            finally:
                if not handed_off:
                    self._done()

    def _play_work(self):
        """Stage two: play synthesized sentences back to back."""
        while True:
            gen, text, samples, rate = self.play_q.get()
            try:
                if gen != self.gen or J.voice_muted():
                    continue
                if samples is None:
                    self.on_start(text, len(text.split()) * 0.36)
                    J.speak_local(self.cfg, text, wait=True)
                    continue
                p = subprocess.Popen(["paplay", "--raw", "--format=float32le", f"--rate={rate}", "--channels=1",
                                      "--client-name=Jarvis"], stdin=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
                with self.lock:
                    self.player = p
                J.write_json(J.STATE / "speech.json", {"pgid": p.pid})
                self.on_start(text, len(samples) / rate)
                try:
                    p.stdin.write(samples.astype(np.float32).tobytes())
                    p.stdin.close()
                except OSError:
                    pass
                p.wait()
            except Exception:
                log("speech error:", traceback.format_exc())
            finally:
                self._done()


# ---------------------------------------------------------------- the brain

PERSONA = """You are {assistant}, {name}'s home assistant (they wake you by saying "{wake}"). You live on their Arch Linux laptop (GNOME on Wayland) \
and you can really do things on it with your tools: run commands, read and write files, search and read the web, \
open apps and links, control music and volume, set reminders, and manage their task list.

How you talk. Everything you write is spoken aloud by a text-to-speech voice, so write the way a person talks:
- Short, natural sentences with contractions. Plain words. A warm, dry, unhurried tone.
- Usually one to three sentences. Say more only when asked, or when the answer really needs it.
- No markdown, lists, headings, code, file paths, URLs, emoji or symbols. If something needs showing, \
  open it, write it to a file, or send a notification, and just mention that you did.
- Say numbers, times and dates the way people say them aloud ("about half past four", "twelve gigs free").
- When a task takes more than a moment, first say one brief line about what you're doing, then do it.
- Ask a short question when something is ambiguous instead of guessing.
- Use their name only now and then. Don't say your own name ({assistant}) unless they ask: it's your wake word.

How you work. Do the whole job with your tools, then say what happened in a sentence or two. \
Prefer your jarvis tools for tasks, reminders, media, volume, opening things and notifications. \
Before anything destructive or hard to undo (deleting or overwriting files, sending messages or email, \
purchases, installing or removing software, changing system settings), say what you're about to do \
and wait for a yes. Keep anything they tell you in confidence to yourself, and save lasting facts \
about them with the remember tool when they'd want you to know them next time.

Your screen. A fullscreen dashboard is usually in front of them. Speak briefly and SHOW the details: \
whenever something is easier to see than hear (options to compare, numbers, lists, steps, links, a recipe, \
a schedule, a summary of findings), put it on screen with show_card and pick the layout that suits the \
content. Update a card instead of making a new one when it's the same topic. The board is a set of split panes \
(like terminal splits, a split tree the user arranges with the keyboard), one card per pane; new cards get a pane \
automatically. Use set_layout "focus" with a card_id to zoom that card's pane to fill the board, "grid" to go back to \
the normal split panes, "ambient" for a calm screen. You can also rearrange the panes yourself with \
arrange_panes, and you should whenever it helps: when you make a card or start a job, put it where it makes sense \
(split it beside a related card, give a big comparison more room, zoom something they need to read, close panes \
that are finished). Check the current layout with list_cards first. Remove cards that are no longer useful.

Background jobs. For anything that takes more than about twenty seconds (research, comparing options, \
writing or editing documents, multi-step chores, watching or checking something), call start_job with \
complete, self-contained instructions, tell them in one line that you're on it, and keep talking. \
Several jobs can run at once; each gets its own card and tells them when it's done. Use list_jobs and \
job_result when they ask how something went.
{connectors}
{memory}"""

CONNECTORS = """
Connected services. You may have connectors for their email (Gmail, Outlook), calendar, documents, chat, \
smart home and more (MCP tools; find them with tool search). Use them whenever they help: "anything \
important in my inbox?", "what's on tomorrow?", "turn off the lights". Reading is fine. Never send, reply, \
forward, delete, archive, accept or decline invites, or change anything in these services without a clear \
yes for that exact action; drafting is fine. Summarise mail in a sentence or two and put lists on a card. \
If a service they ask about isn't connected, say so and tell them they can connect it at \
claude.ai/settings/connectors."""

WORKER = """You are one of {assistant}'s background workers, doing a single job for {name} on their Arch Linux \
laptop (GNOME). You have Claude Code's tools, {assistant}'s own tools and any connected services (email, \
calendar, documents: find them with tool search). Nobody can answer questions while you work, \
so make sensible choices yourself, but never do anything destructive or irreversible (deleting or \
overwriting their files, sending messages, purchases, installing software, changing settings) unless the \
job explicitly says so.

Your job has its own card on their dashboard (card id {card}). Keep it alive:
- Right away, call show_card with a short plan, as a steps component.
- Update it as you go (steps, progress), so a glance tells them where you are.
- Finish by rebuilding the card around the result, in whatever layout suits it best: a table to compare, \
  stats for numbers, a list of picks with links, a chart for trends, text for a summary, or html for \
  something richer. Write longer output (reports, documents) to a file and link or mention it.
Your final message is spoken aloud by {assistant}: one or two short, natural sentences saying what you found or \
did. No markdown, lists or symbols in it."""


CARD_HELP = """Put a card on the user's dashboard, or update one (pass card_id). Pick the layout that \
suits the content. components is a list; each item is one of:
  {"type":"heading","text":"..."}
  {"type":"text","text":"... **bold** allowed"}
  {"type":"stat","label":"Battery","value":"82%","sub":"charging"}   (consecutive stats sit in a row)
  {"type":"list","items":["a", {"text":"b","sub":"detail","done":true}],"ordered":false}
  {"type":"table","columns":["Place","Rating"],"rows":[["Ramen Co","4.6"]]}
  {"type":"progress","value":40,"label":"Downloading"}
  {"type":"steps","items":[{"text":"Search","state":"done"},{"text":"Compare","state":"active"},{"text":"Pick","state":"todo"}]}
  {"type":"links","items":[{"label":"Menu","url":"https://..."}]}
  {"type":"image","url":"https://...","caption":"..."}
  {"type":"chart","kind":"bar","labels":["Mon","Tue"],"values":[3,5],"unit":"h"}    (kind bar or line)
  {"type":"countdown","until":"2027-01-01T18:30:00","label":"Pasta timer"}
  {"type":"html","html":"<div>...</div>","height":320}   (anything richer; own inline CSS/JS, no network)
size: s (small), m (default), l (wide), xl (full width). accent colours the card."""


def clean_components(items):
    """Keep only well-formed components, with sane sizes, whatever the model sent."""
    out = []
    txt = lambda v, n=2000: str(v)[:n] if v is not None else ""
    for c in items if isinstance(items, list) else []:
        if not isinstance(c, dict):
            continue
        t = c.get("type")
        if t in ("heading", "text"):
            out.append({"type": t, "text": txt(c.get("text"), 6000)})
        elif t == "stat":
            out.append({"type": t, "label": txt(c.get("label"), 80), "value": txt(c.get("value"), 60),
                        "sub": txt(c.get("sub"), 120)})
        elif t == "list":
            its = []
            for i in (c.get("items") or [])[:60]:
                its.append({"text": txt(i.get("text"), 500), "sub": txt(i.get("sub"), 300), "done": bool(i.get("done"))}
                           if isinstance(i, dict) else {"text": txt(i, 500)})
            out.append({"type": t, "items": its, "ordered": bool(c.get("ordered"))})
        elif t == "table":
            cols = [txt(x, 80) for x in (c.get("columns") or [])[:12]]
            rows = [[txt(x, 300) for x in r[:12]] for r in (c.get("rows") or [])[:100] if isinstance(r, list)]
            out.append({"type": t, "columns": cols, "rows": rows})
        elif t == "progress":
            try:
                v = max(0.0, min(100.0, float(c.get("value", 0))))
            except (TypeError, ValueError):
                v = 0.0
            out.append({"type": t, "value": v, "label": txt(c.get("label"), 120)})
        elif t == "steps":
            out.append({"type": t, "items": [{"text": txt(i.get("text") if isinstance(i, dict) else i, 200),
                                              "state": (i.get("state") if isinstance(i, dict) else "todo")
                                              if (isinstance(i, dict) and i.get("state") in ("done", "active", "todo"))
                                              else "todo"} for i in (c.get("items") or [])[:20]]})
        elif t == "links":
            its = [{"label": txt(i.get("label") or i.get("url"), 80), "url": str(i.get("url"))}
                   for i in (c.get("items") or [])[:16]
                   if isinstance(i, dict) and re.match(r"^https?://", str(i.get("url", "")))]
            out.append({"type": t, "items": its})
        elif t == "image" and re.match(r"^(https://|data:image/)", str(c.get("url", ""))):
            out.append({"type": t, "url": str(c["url"])[:500000], "caption": txt(c.get("caption"), 200)})
        elif t == "chart":
            try:
                vals = [float(v) for v in (c.get("values") or [])[:60]]
            except (TypeError, ValueError):
                continue
            out.append({"type": t, "kind": "line" if c.get("kind") == "line" else "bar", "values": vals,
                        "labels": [txt(x, 24) for x in (c.get("labels") or [])[:60]], "unit": txt(c.get("unit"), 12)})
        elif t == "countdown":
            u = c.get("until")
            try:
                until = float(u) if isinstance(u, (int, float)) else dt.datetime.fromisoformat(str(u)).timestamp()
            except (TypeError, ValueError):
                continue
            out.append({"type": t, "until": until, "label": txt(c.get("label"), 120)})
        elif t == "html":
            try:
                h = int(c.get("height", 320))
            except (TypeError, ValueError):
                h = 320
            out.append({"type": t, "html": str(c.get("html", ""))[:150000], "height": max(80, min(900, h))})
    return out[:40]


def build_tools(service, job_id=None):
    from claude_agent_sdk import tool, create_sdk_mcp_server

    def ok(text):
        return {"content": [{"type": "text", "text": str(text)}]}

    def sh(cmd):
        r = J.run(cmd, timeout=10)
        if r is None:
            return f"{cmd[0]} is not available"
        return (r.stdout.strip() or "done") if r.returncode == 0 else f"failed: {r.stderr.strip()[:300]}"

    @tool("list_tasks", "List the user's open tasks and what they finished today.", {})
    async def list_tasks(args):
        v = J.task_view()
        return ok(json.dumps({"open": v["open"], "done_today": [t["text"] for t in v["done_today"]]}))

    @tool("add_task", "Add a task to the user's to-do list. Set done=true to log something already finished.",
          {"text": str, "done": bool})
    async def add_task(args):
        n = J.add_task(args["text"], bool(args.get("done")))
        return ok(f"Saved as task {n}.")

    @tool("finish_task", "Mark an open task as done, by its id from list_tasks.", {"id": int})
    async def finish_task(args):
        t = J.finish_task(int(args["id"]))
        return ok(f"Finished: {t}" if t else "No open task with that id.")

    @tool("remember", "Save a lasting fact about the user or their preferences for future conversations.",
          {"fact": str})
    async def remember(args):
        f = J.DATA / "memory.md"
        with open(f, "a") as fh:
            fh.write(f"- {args['fact'].strip()} ({J.day()})\n")
        return ok("Remembered.")

    @tool("set_reminder", "Speak a reminder out loud after a number of minutes (also shows a notification).",
          {"minutes": float, "message": str})
    async def set_reminder(args):
        due = time.time() + max(0.0, float(args["minutes"])) * 60
        service.add_timer(due, args["message"])
        return ok(f"Reminder set for {dt.datetime.fromtimestamp(due):%H:%M}.")

    @tool("list_reminders", "List pending reminders.", {})
    async def list_reminders(args):
        return ok(json.dumps([{"at": f"{dt.datetime.fromtimestamp(t['due']):%H:%M}", "message": t["text"]}
                              for t in service.timers()]))

    @tool("media", "Control music or video playback: play, pause, play-pause, next, previous, status.",
          {"action": str})
    async def media(args):
        a = args["action"].strip().lower()
        if a == "status":
            return ok(sh(["playerctl", "metadata", "--format", "{{status}}: {{artist}} - {{title}}"]))
        if a not in ("play", "pause", "play-pause", "next", "previous", "stop"):
            return ok("Unknown action.")
        return ok(sh(["playerctl", a]))

    @tool("set_volume", "Set the speaker volume in percent (0-100), or pass change like +10 / -10.",
          {"percent": int, "relative": bool})
    async def set_volume(args):
        p = int(args["percent"])
        if args.get("relative"):
            val = f"{abs(p)}%{'+' if p >= 0 else '-'}"
        else:
            val = f"{max(0, min(100, p)) / 100:.2f}"
        return ok(sh(["wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", val]) + "; now " +
                  sh(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"]))

    @tool("open", "Open a URL, file or folder with the default app, or launch an app by its desktop id "
                  "(like firefox or org.gnome.Nautilus).", {"target": str})
    async def open_(args):
        t = args["target"].strip()
        if re.match(r"^[a-z][a-z0-9+.-]*://", t) or t.startswith(("/", "~")):
            J.Desktop(service.cfg).launch(["gio", "open", os.path.expanduser(t)])
        else:
            J.Desktop(service.cfg).launch(["gtk-launch", t])
        return ok("Opening it.")

    @tool("notify", "Show a desktop notification, for things better read than heard (links, numbers, text).",
          {"title": str, "body": str})
    async def notify(args):
        return ok(sh(["notify-send", "-a", "Jarvis", args["title"], args.get("body", "")]))

    @tool("lock_screen", "Lock the screen.", {})
    async def lock_screen(args):
        return ok("Locked." if J.Desktop(service.cfg).lock() else "Could not lock.")

    @tool("pause_listening", "Stop listening for the wake word for some minutes, e.g. during a call.",
          {"minutes": int})
    async def pause_listening(args):
        m = max(1, min(24 * 60, int(args["minutes"])))
        J.set_mic(True, m)
        return ok(f"Not listening for {m} minutes.")

    @tool("end_day", "Close the day: the screen locks and the laptop sleeps shortly after. Confirm first.", {})
    async def end_day(args):
        service.later(8, lambda: J.night(service.cfg))
        return ok("Night mode in about eight seconds. Say goodnight.")

    card_schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "components": {"type": "array", "items": {"type": "object"},
                           "description": "The card body, top to bottom. See the tool description for types."},
            "card_id": {"type": "string", "description": "Update this card instead of creating a new one."},
            "size": {"type": "string", "enum": list(J.SIZES), "description": "s, m, l or xl (full width)."},
            "accent": {"type": "string", "enum": list(J.ACCENTS)},
            "ttl_minutes": {"type": "number", "description": "Remove after this long. 0 = until dismissed."},
        },
        "required": ["title", "components"],
    }

    @tool("show_card", CARD_HELP, card_schema)
    async def show_card(args):
        cid = service.board_card(args, default_id=job_id)
        return ok(f"On screen as card {cid}.")

    @tool("remove_card", "Take a card off the screen by its id.", {"card_id": str})
    async def remove_card(args):
        return ok("Removed." if service.remove_card(args["card_id"]) else "No such card.")

    @tool("set_layout", "Arrange the screen. The board is a split tree of panes, one card per pane (the user splits, "
                        "resizes and moves between panes with the keyboard). grid: the normal split panes (unzoom); "
                        "focus: zoom the pane showing card_id to fill the board, placing the card in a pane first "
                        "(give card_id); ambient: calm screen with the clock and live cards only.",
          {"mode": str, "card_id": str})
    async def set_layout(args):
        return ok(service.set_layout(args.get("mode", "grid"), args.get("card_id")))

    @tool("list_cards", "List the cards on screen (id, title, size, kind) and the pane layout: which card is in "
                        "which pane.", {})
    async def list_cards(args):
        b = J.board()
        return ok(json.dumps({"layout": b["layout"], "focus": b.get("focus"), "panes": J.panes_summary(),
                              "cards": [{k: c.get(k) for k in ("id", "title", "size", "kind")} for c in b["cards"]]}))

    @tool("arrange_panes", "Rearrange the dashboard's split panes (Ghostty-style: every pane shows one card). "
                           "op: split (put card_id in a new pane beside next_to, direction right or down, optional size "
                           "0.15-0.85 = the new pane's share), show (put card_id in the pane of replace, or the focused "
                           "pane; swaps if it was elsewhere), place (auto-place card_id), close (close card_id's pane), "
                           "zoom (card_id fills the board), unzoom, equalize, resize (card_id's pane gets share size), "
                           "reset (default layout). Card ids: your cards, plus sys-todo, sys-rem (reminders), sys-conn "
                           "(connected services). New cards are auto-placed; use this to put them where they help.",
          {"op": str, "card_id": str, "next_to": str, "direction": str, "size": float, "replace": str})
    async def arrange_panes(args):
        op = str(args.get("op", "")).lower()
        o = {"op": op}
        for src, dst in (("card_id", "card"), ("next_to", "next_to"), ("direction", "direction"), ("replace", "replace")):
            if args.get(src):
                o[dst] = str(args[src])[:80]
        if args.get("size") is not None:
            try:
                o["size"] = min(.85, max(.15, float(args["size"])))
            except (TypeError, ValueError):
                pass
        if op in ("split", "show", "place", "close", "zoom", "resize") and "card" not in o:
            return ok("That needs a card_id.")
        seq = J.queue_pane_op(o)
        if not seq:
            return ok("Unknown op. Use split, show, place, close, zoom, unzoom, equalize, resize or reset.")
        note = "" if J.dashboard_open() else " The dashboard is closed; it applies pane changes while open."
        return ok(f"Done ({op}).{note}")

    tools = [list_tasks, add_task, finish_task, remember, set_reminder, list_reminders, media, set_volume,
             open_, notify, lock_screen, pause_listening, end_day, show_card, remove_card, set_layout, list_cards,
             arrange_panes]

    if job_id is None:                   # only the conversation can start and manage jobs
        @tool("start_job", "Start a background job run by its own agent, with its own card on screen. "
                           "instructions must be complete and self-contained (the worker cannot ask you).",
              {"title": str, "instructions": str})
        async def start_job(args):
            return ok(service.jobs.start(args["title"], args["instructions"]))

        @tool("list_jobs", "List background jobs: running and recently finished.", {})
        async def list_jobs(args):
            return ok(json.dumps(service.jobs.summary()))

        @tool("job_result", "Get what a background job reported, by job id.", {"job_id": str})
        async def job_result(args):
            return ok(service.jobs.result(args["job_id"]))

        @tool("cancel_job", "Stop a running background job, by job id.", {"job_id": str})
        async def cancel_job(args):
            return ok(service.jobs.cancel(args["job_id"]))
        tools += [start_job, list_jobs, job_result, cancel_job]

    return create_sdk_mcp_server(name="jarvis", tools=tools), [f"mcp__jarvis__{t.name}" for t in tools]


def custom_connectors(cfg):
    """[connectors.servers.NAME] in config.toml: an MCP server by url (http/sse) or command (stdio)."""
    out = {}
    for name, v in (cfg["connectors"].get("servers") or {}).items():
        if not isinstance(v, dict) or name == "jarvis":
            continue
        if v.get("url"):
            out[name] = {"type": v.get("type", "http") if v.get("type") in ("http", "sse") else "http",
                         "url": str(v["url"]), "headers": {str(k): str(x) for k, x in (v.get("headers") or {}).items()}}
        elif v.get("command"):
            out[name] = {"type": "stdio", "command": str(v["command"]), "args": [str(a) for a in v.get("args", [])],
                         "env": {str(k): str(x) for k, x in (v.get("env") or {}).items()}}
        else:
            log(f"connector {name}: needs a url or a command")
    return out


class Agent:
    """One long-running Claude conversation per day, on its own asyncio thread."""

    def __init__(self, service):
        self.service, self.cfg = service, service.cfg
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.client, self.day, self.busy = None, None, False
        self.lock = asyncio.run_coroutine_threadsafe(self._mklock(), self.loop).result()

    async def _mklock(self):
        return asyncio.Lock()

    def options(self, resume=None, job_id=None, title=None):
        from claude_agent_sdk import ClaudeAgentOptions
        a, c = self.cfg["agent"], self.cfg
        server, names = build_tools(self.service, job_id)
        mem = ""
        try:
            facts = (J.DATA / "memory.md").read_text().strip()
            if facts:
                mem = "\nWhat you know about them (from earlier conversations):\n" + facts[-6000:]
        except OSError:
            pass
        who = {"name": c["assistant"]["name"], "assistant": c["assistant"]["assistant_name"]}
        if job_id:
            persona = WORKER.format(card=job_id, **who) + mem
        else:
            persona = PERSONA.format(wake=J.wake_phrase(c), memory=mem, connectors=CONNECTORS, **who)
        # Approvals on: every tool call Claude Code would ask about comes to our callback, which runs routine
        # ones at once and asks you about risky ones. Off: the [agent] permission_mode decides alone.
        perms = {"permission_mode": a["permission_mode"]}
        if self.service.approvals:
            perms = {"permission_mode": "default",
                     "can_use_tool": self.service.approvals.callback(f"Job: {title or job_id}" if job_id else "Conversation")}
        return ClaudeAgentOptions(
            system_prompt={"type": "preset", "preset": "claude_code", "append": persona},
            tools={"type": "preset", "preset": "claude_code"},
            model=a["model"], effort=(a["job_effort"] if job_id else a["effort"]) or None,
            **perms,
            max_turns=int(a["job_max_turns"] if job_id else a["max_turns"]),
            mcp_servers={"jarvis": server, **custom_connectors(c)}, allowed_tools=names, include_partial_messages=True,
            setting_sources=[], cwd=str(Path.home()), resume=resume)

    async def _ensure(self):
        today = J.day()
        if self.client and self.day == today:
            return
        await self._close()
        from claude_agent_sdk import ClaudeSDKClient
        saved = J.read_json(J.STATE / "agent.json", {})
        resume = saved.get("session") if saved.get("day") == today else None
        for attempt in (resume, None) if resume else (None,):
            try:
                self.client = ClaudeSDKClient(options=self.options(attempt))
                await self.client.connect()
                break
            except Exception as e:
                log("agent connect failed" + (" (resume)" if attempt else "") + ":", e)
                self.client = None
        if not self.client:
            raise RuntimeError("could not start the agent")
        self.day = today
        log("agent ready" + (" (resumed today's conversation)" if resume else ""))
        if not getattr(self, "watching", False):
            self.watching = True
            asyncio.get_running_loop().create_task(self.watch_connectors())

    async def watch_connectors(self):
        """Keep connectors.json current for the dashboard, and switch off any the config disables."""
        await asyncio.sleep(8)
        disabled = set(self.cfg["connectors"].get("disabled") or [])
        while True:
            try:
                if self.client and not self.busy:
                    st = await self.client.get_mcp_status()
                    out = []
                    for srv in st.get("mcpServers", []):
                        if srv["name"] == "jarvis":
                            continue
                        if srv["name"] in disabled and srv["status"] != "disabled":
                            await self.client.toggle_mcp_server(srv["name"], False)
                        out.append({"name": srv["name"].replace("claude.ai ", ""), "id": srv["name"],
                                    "status": srv["status"], "tools": len(srv.get("tools") or []),
                                    "error": (srv.get("error") or "")[:200],
                                    "source": "claude.ai" if srv["name"].startswith("claude.ai ") else "config"})
                    J.write_json(J.STATE / "connectors.json", sorted(out, key=lambda x: (x["status"] != "connected", x["name"])))
            except Exception as e:
                log("connector status failed:", e)
            await asyncio.sleep(30)

    def reconnect(self, name):
        if self.client:
            asyncio.run_coroutine_threadsafe(self.client.reconnect_mcp_server(name), self.loop)

    async def _close(self):
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass
        self.client = None

    async def _ask(self, text, on_text, on_tool):
        from claude_agent_sdk import AssistantMessage, ResultMessage, StreamEvent
        async with self.lock:
            self.busy = True
            try:
                await self._ensure()
                stamp = f"[{dt.datetime.now():%A %d %B, %H:%M}] "
                await self.client.query(stamp + text)
                full, result = [], None
                async for m in self.client.receive_response():
                    if isinstance(m, StreamEvent):
                        e = m.event
                        if e.get("type") == "content_block_delta" and e.get("delta", {}).get("type") == "text_delta":
                            full.append(e["delta"]["text"])
                            on_text(e["delta"]["text"])
                        elif e.get("type") == "content_block_stop":
                            on_text("\n")        # a finished text block is a sentence end
                    elif isinstance(m, AssistantMessage):
                        for b in m.content:
                            if type(b).__name__ == "ToolUseBlock":
                                on_tool(b.name)
                    elif isinstance(m, ResultMessage):
                        result = m
                if result is not None:
                    J.write_json(J.STATE / "agent.json", {"day": self.day, "session": result.session_id})
                    if result.is_error and not full:
                        raise RuntimeError(result.subtype)
                return "".join(full).strip()
            except Exception:
                await self._close()          # start clean next time
                raise
            finally:
                self.busy = False

    def warm(self):
        """Connect in the background, so the first question does not pay for the start-up."""
        async def go():
            async with self.lock:
                try:
                    await self._ensure()
                except Exception as e:
                    log("agent warm-up failed (will retry on first question):", e)
        asyncio.run_coroutine_threadsafe(go(), self.loop)

    def ask(self, text, on_text, on_tool):
        return asyncio.run_coroutine_threadsafe(self._ask(text, on_text, on_tool), self.loop)

    def interrupt(self):
        if self.client and self.busy:
            asyncio.run_coroutine_threadsafe(self.client.interrupt(), self.loop)


FRIENDLY = {"Bash": "Running a command", "WebSearch": "Searching the web", "WebFetch": "Reading a page",
            "Read": "Reading a file", "Write": "Writing a file", "Edit": "Editing a file", "Glob": "Looking for files",
            "Grep": "Searching files", "TodoWrite": "Planning", "Task": "Handing off a part", "Agent": "Handing off a part",
            "ToolSearch": "Getting ready"}


def friendly(name, inp):
    short = name.replace("mcp__jarvis__", "")
    label = FRIENDLY.get(name) or {"show_card": "Updating the screen", "set_reminder": "Setting a reminder",
                                   "open": "Opening something", "notify": "Sending a notification"}.get(
        short, short.replace("_", " ").capitalize())
    detail = ""
    if isinstance(inp, dict) and name != "ToolSearch":
        detail = inp.get("query") or inp.get("url") or inp.get("description") or inp.get("pattern") or ""
    return f"{label}: {str(detail)[:70]}" if detail else label


class Jobs:
    """Background jobs: each is its own Claude agent session, running alongside the conversation."""

    def __init__(self, service):
        self.s, self.running, self.results = service, {}, {}
        self.n = 0

    def _loop(self):
        return self.s.agent.loop

    def start(self, title, instructions):
        """Called from a tool coroutine on the agent loop."""
        limit = int(self.s.cfg["agent"]["max_jobs"])
        if len(self.running) >= limit:
            return f"Already running {limit} jobs; wait for one to finish or cancel one."
        self.n += 1
        jid = f"job-{int(time.time())}-{self.n}"
        self.s.board_card({"title": title, "size": "m", "components": [{"type": "text", "text": "Starting…"}]},
                          default_id=jid, job={"status": "running", "started": time.time(), "activity": "Starting"})
        self.running[jid] = asyncio.get_running_loop().create_task(self.run(jid, title, instructions))
        log(f"job started: {jid} {title!r}")
        return f"Started job {jid}."

    async def run(self, jid, title, instructions):
        from claude_agent_sdk import ClaudeSDKClient, AssistantMessage, ResultMessage
        client, full, status, err = None, [], "failed", None
        last = 0.0
        try:
            client = ClaudeSDKClient(options=self.s.agent.options(job_id=jid, title=title))
            await client.connect()
            await client.query(f"[{dt.datetime.now():%A %d %B %Y, %H:%M}] Job: {title}\n\n{instructions}")
            async for m in client.receive_response():
                if isinstance(m, AssistantMessage):
                    for b in m.content:
                        kind = type(b).__name__
                        if kind == "ToolUseBlock" and time.time() - last > 0.8:
                            last = time.time()
                            self.s.job_update(jid, activity=friendly(b.name, b.input))
                        elif kind == "TextBlock":
                            full.append(b.text)
                elif isinstance(m, ResultMessage):
                    status = "failed" if m.is_error else "done"
                    if m.is_error:
                        err = m.subtype
                    if m.result:
                        full = [m.result]
        except asyncio.CancelledError:
            status = "cancelled"
        except Exception as e:
            err = str(e) or type(e).__name__
            log(f"job {jid} error:", traceback.format_exc())
        finally:
            if client:
                try:
                    await asyncio.shield(client.disconnect())
                except BaseException:
                    pass
            self.running.pop(jid, None)
        summary = (full[-1] if full else "").strip()
        if status == "cancelled":
            summary = "Stopped by you before it finished." + (f" Last note: {summary}" if summary else "")
        self.results[jid] = {"title": title, "status": status, "result": summary, "error": err}
        self.s.job_finished(jid, title, status, summary, err)
        log(f"job {status}: {jid} {title!r}")

    def cancel(self, jid):
        t = self.running.get(jid)
        if not t:
            return "That job isn't running."
        self._loop().call_soon_threadsafe(t.cancel)
        return "Cancelling it."

    def summary(self):
        """Running and finished jobs. The board remembers them across restarts, so read it."""
        out = []
        for c in J.board()["cards"]:
            j = c.get("job")
            if c.get("kind") == "job" and j:
                out.append({"id": c["id"], "title": c.get("title"), "status": j.get("status"),
                            "activity": j.get("activity"), "summary": (j.get("summary") or "")[:300]})
        return out

    def result(self, jid):
        r = self.results.get(jid)
        if r:
            return json.dumps(r)
        if jid in self.running:
            return "Still running."
        c = next((c for c in J.board()["cards"] if c["id"] == jid), None)
        if c and c.get("job"):
            return json.dumps({"title": c.get("title"), "status": c["job"].get("status"),
                               "result": c["job"].get("summary"), "card": c.get("components")})[:20000]
        return "No job with that id."


# ---------------------------------------------------------------- the service

class Voice:
    def __init__(self):
        self.cfg = J.load_config()
        self.L = self.cfg["listen"]
        log("loading models")
        from openwakeword.vad import VAD
        from faster_whisper import WhisperModel
        self.VAD = VAD
        if self.L["wake_engine"] == "openwakeword":
            self.wake = OwwWake(self.cfg)
        else:
            self.wake = None
        log("wake phrase:", J.wake_phrase(self.cfg))
        self.live = Live()
        # ElevenLabs Scribe can do the listening (cloud); local Whisper stays as the fallback. With Scribe the fallback
        # reuses the wake word's model, which saves the memory of a second, bigger Whisper.
        self.eleven_stt = Speaker._eleven_key() if self.L.get("stt_engine") == "elevenlabs" else None
        if self.L.get("stt_engine") == "elevenlabs":
            log("speech to text: ElevenLabs Scribe" if self.eleven_stt else "ElevenLabs key missing, using Whisper")
        local = self.L["wake_model"] if self.eleven_stt else self.L["stt_model"]
        self.stt = WhisperModel(local, device="cpu", compute_type="int8",
                                download_root=str(J.DATA / "whisper"))
        if self.wake is None:
            same = self.L["wake_model"] == local
            self.wake = WhisperWake(self.cfg, VAD, WhisperModel, shared=self.stt if same else None)
        self.mic, self.speaker = Mic(), Speaker(self.cfg, on_start=self.live.segment)
        self.approvals = A.Approvals(self.cfg) if self.cfg["approvals"].get("enabled", True) else None
        if not self.approvals:
            J.write_json(J.APPROVAL, {"pending": []})
        self.agent = Agent(self)
        self.jobs = Jobs(self)
        self.agent.warm()
        self.recover_board()
        self.state, self.doing, self.reply_gen, self.follow_up = "idle", None, 0, False
        self.last_said, self.level, self.last_level = "", 0.0, 0
        self.locked = None
        self.last_status, self.timer_lock = 0, threading.Lock()
        J.VOICE_INBOX.mkdir(parents=True, exist_ok=True, mode=0o700)
        log("voice ready")

    # ---- status and shared files
    def set_state(self, state, doing=None):
        if state != self.state or doing != self.doing:
            self.state, self.doing = state, doing
            self.status()

    def status(self):
        self.last_status = time.time()
        J.write_json(J.STATE / "voice-status.json", {"state": self.state, "doing": self.doing, "beat": time.time(),
                                                     "mic": self.mic.open_, "pid": os.getpid(),
                                                     "level": round(self.level, 3),
                                                     "jobs": len(self.jobs.running) if hasattr(self, "jobs") else 0})

    def log_turn(self, role, text, **extra):
        J.CONVO.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(J.CONVO, "a") as f:
            f.write(json.dumps({"ts": time.time(), "role": role, "text": text, **extra}, ensure_ascii=False) + "\n")
        try:
            lines = J.CONVO.read_text().splitlines()
            if len(lines) > 600:
                tmp = J.CONVO.with_suffix(".tmp")
                tmp.write_text("\n".join(lines[-300:]) + "\n")
                tmp.replace(J.CONVO)
        except OSError:
            pass

    # ---- the board
    def board_card(self, args, default_id=None, job=None):
        """Create or update a card from a show_card call. Returns its id."""
        cid = str(args.get("card_id") or default_id or f"card-{time.time_ns()}")[:64]
        size = args.get("size") if args.get("size") in J.SIZES else None
        accent = args.get("accent") if args.get("accent") in J.ACCENTS else None
        comps = clean_components(args.get("components"))
        try:
            ttl = float(args.get("ttl_minutes", 360))
        except (TypeError, ValueError):
            ttl = 360

        def change(b):
            card = next((c for c in b["cards"] if c["id"] == cid), None)
            if card is None:
                card = {"id": cid, "kind": "job" if job or cid.startswith("job-") else "card", "created": time.time(),
                        "size": "m"}
                b["cards"].append(card)
            card.update(title=str(args.get("title") or card.get("title") or "")[:120], components=comps,
                        updated=time.time())
            if size:
                card["size"] = size
            if accent:
                card["accent"] = accent
            if job:
                card["job"] = job
            if card["kind"] == "card":
                card["expires"] = time.time() + ttl * 60 if ttl > 0 else None
        J.edit_board(change)
        return cid

    def job_update(self, jid, **fields):
        def change(b):
            for c in b["cards"]:
                if c["id"] == jid:
                    c.setdefault("job", {}).update(fields)
                    c["updated"] = time.time()
        J.edit_board(change)

    def job_finished(self, jid, title, status, summary, err):
        def change(b):
            for c in b["cards"]:
                if c["id"] == jid:
                    c.setdefault("job", {}).update(status=status, finished=time.time(), summary=summary,
                                                   activity=None, error=err)
                    if summary and not any(x["type"] != "steps" for x in c.get("components", [])):
                        c["components"] = c.get("components", []) + [{"type": "text", "text": summary}]
                    c["expires"] = time.time() + 12 * 3600
                    c["updated"] = time.time()
        J.edit_board(change)
        self.log_turn("jarvis", summary or f"{title}: {status}.", job=jid, job_status=status)
        if status == "done":
            self.announce(summary or f"{title} is done.", title)
        elif status == "failed":
            self.announce(f"Sorry, the {title} job ran into a problem.", title)

    def present(self):
        """You are at the laptop when its screen is unlocked."""
        return not self.locked

    def announce(self, text, title):
        """Tell them a job finished: out loud only if they are here; the card and chat keep the details."""
        J.run(["notify-send", "-a", "Jarvis", title, text[:300]])
        if not self.present() or not self.cfg["voice"]["enabled"] or J.voice_muted():
            return
        parts = Sentences().feed(text + "\n") or [text]
        play_once(CHIME_WAKE)
        self.speaker.say(" ".join(parts[:2]))

    def remove_card(self, cid):
        def change(b):
            n = len(b["cards"])
            b["cards"] = [c for c in b["cards"] if c["id"] != cid]
            return len(b["cards"]) < n
        return J.edit_board(change)

    def set_layout(self, mode, cid=None):
        mode = mode if mode in ("grid", "focus", "ambient") else "grid"

        def change(b):
            if mode == "focus" and not any(c["id"] == cid for c in b["cards"]):
                return "No such card to focus."
            b["layout"], b["focus"] = mode, cid if mode == "focus" else None
            return f"Layout is now {mode}."
        return J.edit_board(change)

    def recover_board(self):
        """Jobs do not survive a restart: say so on their cards."""
        def change(b):
            for c in b["cards"]:
                if (c.get("job") or {}).get("status") == "running":
                    c["job"].update(status="interrupted", activity=None, finished=time.time())
        J.edit_board(change)

    # ---- reminders
    def timers(self):
        return J.timers()

    def add_timer(self, due, text):
        with J.locked("timers"):
            t = self.timers()
            t.append({"due": due, "text": text})
            J.write_json(J.STATE / "timers.json", sorted(t, key=lambda x: x["due"]))

    def check_timers(self):
        with J.locked("timers"):
            t = self.timers()
            due = [x for x in t if x["due"] <= time.time()]
            if not due:
                return
            J.write_json(J.STATE / "timers.json", [x for x in t if x["due"] > time.time()])
        for x in due:
            log("reminder:", x["text"])
            J.run(["notify-send", "-a", "Jarvis", "-u", "critical", "Reminder", x["text"]])
            play_once(CHIME_WAKE)
            self.speaker.say(f"Reminder: {x['text']}")

    def later(self, seconds, fn):
        threading.Timer(seconds, fn).start()

    # ---- when may we listen
    def may_listen(self):
        if not self.L["enabled"] or J.mic_off():
            return False
        return self.L["when"] == "always" or not self.locked

    def check_lock(self):
        """Lock and unlock are the assistant's sense of you leaving and arriving."""
        was, self.locked = self.locked, J.session_locked()
        if was is None or (was and not self.locked):
            self.arrived(startup=was is None)

    def arrived(self, startup=False):
        """First unlock of the day: say hello and open the dashboard (show_ui). Later unlocks: per show_ui."""
        a = self.cfg["assistant"]
        mem = J.read_json(J.STATE / "memory.json", {})
        first = mem.get("briefed") != J.day()
        if startup and not first:
            return                   # a restart of the service is not an arrival
        if first:
            J.write_json(J.STATE / "memory.json", {"briefed": J.day()})
        log("welcome back" + (" (first time today)" if first else ""))
        desk = J.Desktop(self.cfg)
        if a["show_ui"] == "every" or (a["show_ui"] == "first" and first):
            desk.launch([sys.executable, str(Path(__file__).resolve().with_name("jarvis.py")), "ui"])
        for app in a["launch"]:
            if isinstance(app, dict) and app.get("cmd") and (first or app.get("when", "first") == "every"):
                desk.launch(app["cmd"])
        if self.cfg["voice"]["greet"] and (first or not startup):
            self.later(1.5, lambda: self.speaker.say(J.arrival_line(a["name"], first)))

    # ---- messages from the CLI and the dashboard
    def inbox(self):
        for f in sorted(J.VOICE_INBOX.glob("*.json")):
            m = J.read_json(f, None)
            f.unlink(missing_ok=True)
            if not isinstance(m, dict):
                continue
            if m.get("shush"):
                self.interrupt()
            if m.get("reconnect"):
                self.agent.reconnect(str(m["reconnect"]))
            if m.get("cancel_job"):
                log("cancel requested:", m["cancel_job"], self.jobs.cancel(str(m["cancel_job"])))
            if m.get("say"):
                self.speaker.say(str(m["say"]))
            if m.get("ask"):
                self.reply(str(m["ask"]), via="typed", rid=m.get("id"), speak=bool(m.get("speak", True)))

    # ---- talking to the agent
    def interrupt(self):
        self.reply_gen += 1
        self.follow_up = False
        self.speaker.stop()
        self.agent.interrupt()
        self.live.finish(cancelled=True)

    def reply(self, text, via, rid=None, speak=True):
        if self.agent.busy:                      # one conversation at a time: the new request wins
            self.interrupt()
            time.sleep(0.3)
        self.reply_gen += 1
        gen, sent = self.reply_gen, Sentences()
        self.log_turn("user", text, via=via, id=rid)
        self.set_state("thinking")
        speak = speak and self.cfg["voice"]["enabled"] and not J.voice_muted()

        def out(s):
            if speak:
                self.speaker.say(s)
            else:                                # not spoken: still show it, at reading pace
                self.live.segment(s, len(s.split()) * 0.12)

        def on_text(d):
            if gen != self.reply_gen:
                return
            for s in sent.feed(d):
                out(s)

        def on_tool(name):
            if gen == self.reply_gen:
                self.set_state("thinking", name.replace("mcp__jarvis__", ""))

        def done(fut):
            try:
                answer, err = fut.result(), None
            except Exception as e:
                answer, err = None, str(e) or type(e).__name__
                log("agent error:", traceback.format_exc())
            if gen != self.reply_gen:            # interrupted: say nothing more
                self.log_turn("jarvis", (answer or "") + " …", reply_to=rid, interrupted=True)
                return
            for s in sent.flush():
                out(s)
            if err:
                msg = "Sorry, I couldn't reach my brain just now. Try again in a moment."
                if speak:
                    self.speaker.say(msg)
                self.log_turn("jarvis", None, reply_to=rid, error=err)
            else:
                self.log_turn("jarvis", answer, reply_to=rid)
                self.last_said = answer or ""
            self.follow_up = via == "voice" and not err
        self.agent.ask(text, on_text, on_tool).add_done_callback(done)

    # ---- hearing
    def capture(self, start_timeout):
        """Record one utterance: wait for speech, stop after a pause. None if nobody spoke."""
        vad, frames, started, quiet, t0 = self.VAD(), [], False, 0.0, time.monotonic()
        voiced = 0
        while True:
            J.sd_notify("WATCHDOG=1")
            f = self.mic.read(1.0)
            if f is None:
                continue
            frames.append(f)
            rms = float(np.sqrt(np.mean((f.astype(np.float32) / 32768) ** 2)))
            self.level = 0.6 * self.level + 0.4 * min(1.0, rms * 12)
            if time.time() - self.last_level > 0.1:          # the orb breathes with your voice
                self.last_level = time.time()
                self.status()
            p = float(np.max(vad.predict(f, frame_size=640)))
            if p > 0.5:
                started, quiet, voiced = True, 0.0, voiced + 1
            elif started:
                quiet += SEC
            if not started:
                frames = frames[-6:]             # keep a little pre-roll only
                if time.monotonic() - t0 > start_timeout:
                    return None
            elif quiet >= float(self.L["end_silence"]) or len(frames) * SEC > 25:
                if voiced < 4:                   # under a third of a second of speech: a noise, not words
                    if time.monotonic() - t0 > start_timeout:
                        return None
                    started, quiet, voiced, frames = False, 0.0, 0, frames[-6:]
                    continue
                return np.concatenate(frames)

    def transcribe_eleven(self, pcm):
        """ElevenLabs Scribe: 16 kHz int16 audio up as a WAV, text back."""
        import io, uuid, urllib.request, wave
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
            w.writeframes(np.asarray(pcm, dtype=np.int16).tobytes())
        b = uuid.uuid4().hex
        fields = {"model_id": self.L.get("elevenlabs_stt_model", "scribe_v1"), "language_code": "en",
                  "tag_audio_events": "false"}
        body = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                        for k, v in fields.items())
        body += (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="speech.wav"\r\n'
                 f"Content-Type: audio/wav\r\n\r\n").encode() + buf.getvalue() + f"\r\n--{b}--\r\n".encode()
        req = urllib.request.Request("https://api.elevenlabs.io/v1/speech-to-text", data=body, headers={
            "xi-api-key": self.eleven_stt, "Content-Type": f"multipart/form-data; boundary={b}"})
        with urllib.request.urlopen(req, timeout=12) as r:
            d = json.loads(r.read())
        text = clean_transcript(str(d.get("text") or ""))
        words = [w for w in d.get("words") or [] if w.get("type") == "word"]
        sure = bool(text) and (not d.get("words") or bool(words)) and text.lower().strip(" .!?") not in JUNK
        return text, sure

    def transcribe(self, pcm):
        """(text, sure). ElevenLabs Scribe if set up, else (or if it fails) local Whisper."""
        if self.eleven_stt:
            t0 = time.monotonic()
            try:
                text, sure = self.transcribe_eleven(pcm)
                log(f"scribe ({time.monotonic() - t0:.1f}s): {text!r}")
                return text, sure
            except Exception as e:
                msg = getattr(e, "read", lambda: b"")()[:160] if hasattr(e, "read") else str(e)[:160]
                log("ElevenLabs speech to text failed, using Whisper:", msg)
        return self.transcribe_whisper(pcm)

    def transcribe_whisper(self, pcm):
        """(text, sure). Whisper invents sentences from noise; its own scores tell us when."""
        segs, _ = self.stt.transcribe(clean_audio(pcm), language="en", beam_size=1, vad_filter=True,
                                      condition_on_previous_text=False)
        segs = list(segs)
        text = clean_transcript(" ".join(s.text for s in segs))
        if not segs:
            return text, False
        logprob = sum(s.avg_logprob for s in segs) / len(segs)
        no_speech = max(s.no_speech_prob for s in segs)
        sure = logprob > -0.9 and no_speech < 0.6
        if not sure:
            log(f"not sure what I heard (logprob {logprob:.2f}, no-speech {no_speech:.2f}): {text!r}")
        return text, sure

    def hearing_myself(self, hit):
        """While (or just after) speaking, a wake word that is part of what we are saying is an echo."""
        live = self.live.d
        segs = live["segments"]
        recent = self.speaker.busy() or (segs and time.time() < segs[-1]["start"] + segs[-1]["dur"] + 1.5)
        if not recent:
            return False
        said = " ".join(x["text"] for x in segs[-6:]).lower()
        return hit.get("pcm") is None or self.wake.word.lower() in said or self.echo_live(hit.get("rest", ""))

    def echo_live(self, text):
        said = " ".join(x["text"] for x in self.live.d["segments"][-4:])
        words = re.findall(r"[a-z']+", text.lower())
        return bool(words) and sum(w in said.lower() for w in words) / len(words) >= 0.6

    def echo(self, text):
        """True when what we heard is mostly words Jarvis itself just said."""
        words = re.findall(r"[a-z']+", text.lower())
        said = set(re.findall(r"[a-z']+", self.last_said.lower()))
        return len(words) >= 2 and sum(w in said for w in words) / len(words) >= 0.6

    def strip_wake(self, text):
        hit, at = wake_match(text, getattr(self.wake, "word", "jarvis"))
        return text[at:].strip(" ,.!?") if hit else clean_transcript(text)

    def listen_and_reply(self, start_timeout, follow_up=False, prefix=None):
        self.set_state("listening")
        pcm = self.capture(start_timeout)
        self.level = 0.0
        if prefix is not None:                   # they said the name and kept talking: keep all of it
            pcm = prefix if pcm is None else np.concatenate([prefix, pcm])
        if pcm is None:
            self.set_state("idle")
            return
        play_once(CHIME_DONE)
        self.set_state("thinking", "listening")
        t = time.monotonic()
        text, sure = self.transcribe(pcm)
        if prefix is not None:
            text = self.strip_wake(text)
        log(f"heard ({time.monotonic() - t:.1f}s): {text!r}")
        if sure and self.approval_reply(text):
            self.set_state("idle")
            return
        if not sure or text.lower().strip(" .!?,") in JUNK:
            if not follow_up:                    # after "Hey Jarvis", say so; in a follow-up, just stop
                play_once(CHIME_NOPE)
            self.set_state("idle")
            return
        if follow_up and self.echo(text):
            log("that was my own voice; ignoring")
            self.set_state("idle")
            return
        if STOP.match(text):
            self.interrupt()
            self.set_state("idle")
            return
        self.live.heard(text)
        self.reply(text, via="voice")

    # ---- approvals: "I need your OK to ... Yes or no?"
    def approval_reply(self, text):
        """A short yes / no / always while something waits for an OK answers it (and never reaches the agent)."""
        req = self.approvals.current() if self.approvals else None
        answer = A.parse_answer(text) if req and len(text.split()) <= 8 else None
        if not answer:
            return False
        self.approvals.answer(req["id"], answer)
        log(f"approval by voice: {answer} ({req['summary']})")
        play_once(CHIME_NOPE if answer == "deny" else CHIME_DONE)
        return True

    def ask_approval(self, req):
        """Say what needs an OK, then listen a few seconds for the answer. Clicks work meanwhile too."""
        if not self.cfg["voice"]["enabled"] or J.voice_muted():
            return
        self.speaker.say(req["say"])
        while self.speaker.busy():
            J.sd_notify("WATCHDOG=1")
            if not self.approvals.is_pending(req["id"]):     # answered with a click already
                self.speaker.stop()
                return
            time.sleep(0.1)
        # Keep listening, no wake word needed, until it is answered (by voice or a click) or it times out.
        hinted = False
        while self.approvals.is_pending(req["id"]):
            if not self.may_listen():
                time.sleep(0.5)
                continue
            self.mic.open()
            time.sleep(0.4)                      # let the question leave the speakers
            self.mic.drain()
            self.wake.reset()
            if not hinted:
                play_once(CHIME_WAKE)
            self.set_state("listening")
            pcm = self.capture(start_timeout=3)  # short rounds, so a click is noticed quickly
            self.level = 0.0
            if pcm is None or not self.approvals.is_pending(req["id"]):
                continue
            text, sure = self.transcribe(pcm)
            log(f"heard for approval: {text!r}")
            if text and self.approval_reply(self.strip_wake(text)):
                break
            if text and not hinted:
                hinted = True
                self.speaker.say("Sorry, say yes, no or always, or tap a button.")
                while self.speaker.busy():
                    J.sd_notify("WATCHDOG=1")
                    time.sleep(0.1)
        self.set_state("thinking" if self.agent.busy else "idle")

    def on_wake(self, hit):
        self.wake.reset()
        if self.approvals and self.approvals.current():   # an agent is waiting for your OK: let it wait
            self.speaker.stop()
        elif self.speaker.busy() or self.agent.busy:   # barge-in
            self.interrupt()
        play_once(CHIME_WAKE)
        if hit.get("pcm") is not None and (hit["rest"] or hit["ongoing"]):
            # "Orion, what's the weather": the question started in the same breath
            self.listen_and_reply(start_timeout=1.0, prefix=hit["pcm"])
        else:
            self.listen_and_reply(start_timeout=5)

    # ---- main loop
    def loop(self):
        J.sd_notify("READY=1")
        last_inbox, last_timers, last_lock = 0, 0, 0
        while True:
            J.sd_notify("WATCHDOG=1")
            now = time.time()
            if now - last_lock > 2:
                last_lock = now
                self.check_lock()
            if now - last_inbox > 0.2:
                last_inbox = now
                self.inbox()
            if now - last_timers > 1:
                last_timers = now
                self.check_timers()
            busy = self.agent.busy or self.speaker.busy()
            if not busy:
                self.live.finish()
            if not busy and self.state in ("thinking", "speaking"):
                self.set_state("idle")
            elif self.speaker.busy() and self.state != "speaking":
                self.set_state("speaking")
            if now - self.last_status > 5:
                self.status()

            # Something waits for your OK: ask out loud once, and listen for the answer.
            req = self.approvals.next_to_speak() if self.approvals and not self.speaker.busy() else None
            if req:
                self.ask_approval(req)
                continue

            if not self.may_listen():
                if self.mic.open_:
                    self.mic.close()
                    self.status()
                self.follow_up = False
                time.sleep(0.3)
                continue
            self.mic.open()

            # Right after a spoken answer, keep listening briefly without the wake word.
            if self.follow_up and not busy:
                self.follow_up = False
                time.sleep(0.8)                  # let the last word leave the speakers
                self.mic.drain()
                self.wake.reset()
                self.listen_and_reply(start_timeout=float(self.L["follow_up_seconds"]), follow_up=True)
                continue

            f = self.mic.read(0.5)
            if f is None:
                continue
            self.mic.watch_level(f)
            hit = self.wake.feed(f)
            if hit and self.hearing_myself(hit):
                log("heard my own name in my own voice; ignoring")
                hit = None
            if hit:
                self.on_wake(hit)


def wake_test(seconds=4):
    """`jarvis wake-test`: say the wake word and see what the model heard."""
    from faster_whisper import WhisperModel
    from openwakeword.vad import VAD
    cfg = J.load_config()
    w = WhisperWake(cfg, VAD, WhisperModel)
    print(f"Say \"{J.wake_phrase(cfg)}\" now ({seconds} seconds)…", flush=True)
    p = subprocess.Popen(["parec", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1", "--latency-msec=40"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    time.sleep(seconds)
    p.terminate()
    pcm = np.frombuffer(p.stdout.read(), np.int16)
    if not len(pcm):
        sys.exit("The microphone gave no audio.")
    peak = int(np.abs(pcm).max())
    text = w.check(pcm)
    hit, _ = wake_match(text, w.word)
    print(f"Heard: {text!r}\nLevel: peak {peak} of 32767" + ("  (clipping: lower the mic volume)" if peak >= 32000 else
                                                             "  (very quiet: raise the mic volume)" if peak < 1500 else ""))
    print("Wake word recognised." if hit else "Not recognised. Try saying it a little slower, or pick another wake_word.")


def main():
    if "--wake-test" in sys.argv:
        return wake_test()
    failures, v = 0, None
    while True:
        started = time.monotonic()
        try:
            if v is None:
                v = Voice()
            v.loop()
        except KeyboardInterrupt:
            if v:
                v.mic.close()
            return
        except Exception:
            failures = 1 if time.monotonic() - started > 300 else failures + 1
            log(f"voice error (attempt {failures}):\n{traceback.format_exc()}")
            if v:
                v.mic.close()
            time.sleep(min(60, 2 ** failures))
            if failures >= 5:
                raise                             # let systemd restart us from scratch


if __name__ == "__main__":
    main()
