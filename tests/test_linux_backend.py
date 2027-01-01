"""The Linux backend builds exactly the commands Jarvis always used, and jarvis.py routes through it."""
import json, subprocess, sys, unittest, urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401,E402
import jarvis as J  # noqa: E402
import jarvis_platform as PL  # noqa: E402


def done(stdout="", code=0):
    return subprocess.CompletedProcess([], code, stdout, "")


class Commands(unittest.TestCase):
    L = PL.Linux()

    def test_notify(self):
        self.assertEqual(self.L.notify_cmd("T", "B"), ["notify-send", "-a", "Jarvis", "T", "B"])
        self.assertEqual(self.L.notify_cmd("Reminder", "x", urgent=True),
                         ["notify-send", "-a", "Jarvis", "-u", "critical", "Reminder", "x"])

    def test_open(self):
        self.assertEqual(self.L.open_cmd("https://x.y"), ["gio", "open", "https://x.y"])
        self.assertEqual(self.L.open_cmd("~/a"), ["gio", "open", str(Path.home() / "a")])
        self.assertEqual(self.L.open_cmd("firefox"), ["gtk-launch", "firefox"])

    def test_launch_uses_systemd_run(self):
        with mock.patch.object(PL, "run") as r:
            self.L.launch(["kitty"])
            self.assertEqual(r.call_args[0][0], ["systemd-run", "--user", "--collect", "--quiet", "--", "kitty"])

    def test_media_and_volume(self):
        with mock.patch.object(PL, "run", return_value=done("ok")) as r:
            self.L.media("play-pause")
            self.assertEqual(r.call_args[0][0], ["playerctl", "play-pause"])
            self.L.media("status")
            self.assertEqual(r.call_args[0][0][:2], ["playerctl", "metadata"])
            self.L.set_volume(40)
            self.assertIn(["wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", "0.40"],
                          [c[0][0] for c in r.call_args_list])
            self.L.set_volume(-10, relative=True)
            self.assertIn(["wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", "10%-"],
                          [c[0][0] for c in r.call_args_list])

    def test_input_gain(self):
        out = "Volume: front-left: 39321 /  60% / -13.31 dB,   front-right: 39321 /  60% / -13.31 dB"
        with mock.patch.object(PL, "run", return_value=done(out)) as r:
            self.assertEqual(self.L.input_gain(), 60)
            self.L.set_input_gain(50)
            self.assertEqual(r.call_args[0][0], ["pactl", "set-source-volume", "@DEFAULT_SOURCE@", "50%"])

    def test_piper_pipeline_unchanged(self):
        with mock.patch("shutil.which", side_effect=lambda n: "/usr/bin/paplay" if n == "paplay" else None):
            pipe = self.L.piper_pipeline("/d/voice/bin/piper", "/d/voices/m.onnx", 0.83, 22050)
        self.assertEqual(pipe, "/d/voice/bin/piper -m /d/voices/m.onnx --length-scale 0.83 --output-raw 2>/dev/null "
                               "| paplay --raw --format=s16le --rate=22050 --channels=1")

    def test_persona_words_unchanged(self):
        self.assertEqual(self.L.persona_words(), {"machine": "Arch Linux laptop (GNOME on Wayland)",
                                                  "machine_short": "Arch Linux laptop (GNOME)"})

    def test_hints(self):
        self.assertEqual(self.L.service_hint("voice"), "systemctl --user start jarvis-voice")


class ThisMachine(unittest.TestCase):
    """Read-only checks against the real Linux desktop (skipped elsewhere)."""

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
    def test_backend_is_linux(self):
        self.assertIs(J.OS, PL.current)
        self.assertEqual(J.OS.name, "linux")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
    def test_battery_matches_sysfs(self):
        bats = list(Path("/sys/class/power_supply").glob("BAT*"))
        b = J.Desktop.battery()
        if not bats:
            self.assertIsNone(b)
        else:
            self.assertEqual(b[0], int((bats[0] / "capacity").read_text()))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
    def test_session_locked_is_bool(self):
        self.assertIn(J.session_locked(), (True, False))


class Persona(unittest.TestCase):
    def test_same_text_as_before_on_linux(self):
        try:
            import jarvis_voice as V
        except ImportError:
            self.skipTest("needs numpy (voice environment)")
        words = PL.Linux().persona_words()
        p = V.PERSONA.format(assistant="Bob", name="Surya", wake="Hey Bob", connectors="", memory="", **words)
        self.assertIn("You live on their Arch Linux laptop (GNOME on Wayland) and you can really do things", p)
        w = V.WORKER.format(assistant="Bob", name="Surya", card="job-1", **words)
        self.assertIn("doing a single job for Surya on their Arch Linux laptop (GNOME). You have", w)
        m = V.WORKER.format(assistant="Bob", name="Surya", card="job-1", **PL.MacOS().persona_words())
        self.assertIn("on their Mac (macOS). You have", m)


class VoiceCommand(unittest.TestCase):
    def test_falls_back_through_platform(self):
        cfg = J.load_config()
        with mock.patch.object(J, "OS", PL.MacOS()), mock.patch("shutil.which", return_value="/usr/bin/say"):
            self.assertEqual(J.voice_command(cfg), (["say"], "stdin"))     # no piper in the test data folder
        with mock.patch.object(J, "OS", PL.Linux()), mock.patch("shutil.which",
                                                                side_effect=lambda n: "/x" if n == "espeak-ng" else None):
            self.assertEqual(J.voice_command(cfg), (["espeak-ng", "--stdin"], "stdin"))


class DashboardServer(unittest.TestCase):
    """The dashboard's HTTP server (shared by the GTK and pywebview windows), on a throwaway state folder."""

    def test_state_and_close(self):
        closed = []
        patch = mock.patch.object(J, "claude_usage", return_value=None)      # no network from tests
        patch.start()
        self.addCleanup(patch.stop)
        d = J.Dashboard(J.load_config(), lambda: closed.append(True))
        try:
            def call(path, body=None):
                req = urllib.request.Request(d.url + path, data=json.dumps(body).encode() if body is not None else None,
                                             headers={"Host": f"127.0.0.1:{d.port}"})
                with urllib.request.urlopen(req, timeout=5) as r:
                    return json.loads(r.read())
            s = call("api/state")
            self.assertIn("battery", s)
            self.assertIn("profile", s)
            self.assertEqual(s["approval_mode"], "auto")
            self.assertEqual(call("api/close", {}), {"ok": True})
            import time
            time.sleep(0.2)
            self.assertEqual(closed, [True])
            self.assertEqual(J.read_json(J.STATE / "dashboard.json", {}).get("pid"), __import__("os").getpid())
        finally:
            d.stop()
        self.assertFalse((J.STATE / "dashboard.json").exists())


class MacCliRouting(unittest.TestCase):
    def test_status_hint_uses_platform(self):
        (J.STATE / "voice-status.json").unlink(missing_ok=True)
        with mock.patch.object(J, "OS", PL.MacOS()):
            self.assertIn("launchctl kickstart", J.status_line(J.load_config()))
        with mock.patch.object(J, "OS", PL.Linux()):
            self.assertEqual(J.status_line(J.load_config()), "not running (systemctl --user start jarvis-voice)")

    def test_desktop_delegates(self):
        fake = mock.Mock()
        fake.lock.return_value = True
        cfg = J.load_config()
        with mock.patch.object(J, "OS", fake):
            self.assertTrue(J.Desktop(cfg).lock())
            J.Desktop(cfg).screen(False)
            fake.screen.assert_called_once_with(False)
            J.Desktop(cfg).open("Safari")
            fake.open.assert_called_once_with("Safari")
            cfg["power"]["screen_off"] = ["true"]                 # a custom command still wins
            J.Desktop(cfg).screen(False)
            self.assertEqual(fake.screen.call_count, 1)


if __name__ == "__main__":
    unittest.main()
