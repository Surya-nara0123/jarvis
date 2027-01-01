"""The macOS backend's pure-Python parts, simulated on any OS: parsers, osascript commands, choices and fallbacks.
Nothing here runs osascript, pmset or a real audio device."""
import plistlib, subprocess, sys, types, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401,E402
import jarvis_platform as PL  # noqa: E402


def done(stdout="", code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


BATT_DISCHARGING = """Now drawing from 'Battery Power'
 -InternalBattery-0 (id=4653155)\t82%; discharging; 4:12 remaining present: true
"""
BATT_CHARGING = """Now drawing from 'AC Power'
 -InternalBattery-0 (id=4653155)\t57%; charging; 1:02 remaining present: true
"""
BATT_CHARGED = """Now drawing from 'AC Power'
 -InternalBattery-0 (id=4653155)\t100%; charged; 0:00 remaining present: true
"""
BATT_NOT_CHARGING = """Now drawing from 'AC Power'
 -InternalBattery-0 (id=4653155)\t80%; AC attached; not charging present: true
"""
BATT_FINISHING = """Now drawing from 'AC Power'
 -InternalBattery-0 (id=4653155)\t99%; finishing charge; 0:05 remaining present: true
"""
BATT_DESKTOP = "Now drawing from 'AC Power'\n"
BATT_NO_ESTIMATE = """Now drawing from 'Battery Power'
 -InternalBattery-0 (id=4653155)\t64%; discharging; (no estimate) present: true
"""


class Pmset(unittest.TestCase):
    def test_samples(self):
        self.assertEqual(PL.parse_pmset_batt(BATT_DISCHARGING), (82, True))
        self.assertEqual(PL.parse_pmset_batt(BATT_CHARGING), (57, False))
        self.assertEqual(PL.parse_pmset_batt(BATT_CHARGED), (100, False))
        self.assertEqual(PL.parse_pmset_batt(BATT_NOT_CHARGING), (80, False))
        self.assertEqual(PL.parse_pmset_batt(BATT_FINISHING), (99, False))
        self.assertEqual(PL.parse_pmset_batt(BATT_NO_ESTIMATE), (64, True))
        self.assertIsNone(PL.parse_pmset_batt(BATT_DESKTOP))
        self.assertIsNone(PL.parse_pmset_batt(""))
        self.assertIsNone(PL.parse_pmset_batt(None))

    def test_battery_method(self):
        with mock.patch.object(PL, "run", return_value=done(BATT_DISCHARGING)) as r:
            self.assertEqual(PL.MacOS().battery(), (82, True))
            self.assertEqual(r.call_args[0][0], ["pmset", "-g", "batt"])
        with mock.patch.object(PL, "run", return_value=None):
            self.assertIsNone(PL.MacOS().battery())


class Osascript(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(PL.osascript("output volume of (get volume settings)"),
                         ["osascript", "-e", "output volume of (get volume settings)"])

    def test_text_goes_in_as_argv(self):
        evil = 'He said "hi" \\ & do shell script "rm -rf ~"'
        cmd = PL.mac_notify_cmd("Reminder", evil)
        self.assertEqual(cmd[:2], ["osascript", "-e"])
        self.assertEqual(cmd[2], "on run argv")
        self.assertIn("display notification (item 2 of argv) with title (item 1 of argv)", cmd)
        self.assertEqual(cmd[-3:], ["end run", "Reminder", evil])      # untouched, outside the script
        self.assertTrue(all(evil not in part for part in cmd[:-1]))

    def test_leading_dash_is_not_an_option(self):
        cmd = PL.mac_notify_cmd("-5 degrees", "-e bad")
        self.assertEqual(cmd[-2:], [" -5 degrees", " -e bad"])

    def test_urgent_has_a_sound(self):
        self.assertTrue(any('sound name "Glass"' in p for p in PL.mac_notify_cmd("a", "b", urgent=True)))
        self.assertFalse(any("sound name" in p for p in PL.mac_notify_cmd("a", "b")))

    def test_empty_title(self):
        self.assertEqual(PL.mac_notify_cmd("", "")[-2:], ["Jarvis", ""])


class Media(unittest.TestCase):
    def test_lines(self):
        self.assertEqual(PL.mac_media_lines("Music", "play-pause"), ['tell application "Music" to playpause'])
        self.assertEqual(PL.mac_media_lines("Spotify", "next"), ['tell application "Spotify" to next track'])
        self.assertEqual(PL.mac_media_lines("Music", "previous"), ['tell application "Music" to previous track'])
        self.assertEqual(PL.mac_media_lines("Music", "stop"), ['tell application "Music" to stop'])
        self.assertEqual(PL.mac_media_lines("Spotify", "stop"), ['tell application "Spotify" to pause'])
        for a in PL.MEDIA_ACTIONS:
            for app in PL.MAC_PLAYERS:
                self.assertTrue(PL.mac_media_lines(app, a)[0].startswith(f'tell application "{app}"'))
        status = PL.mac_media_lines("Spotify", "status")
        self.assertEqual(status[0], 'tell application "Spotify"')
        self.assertEqual(status[-1], "end tell")
        self.assertRaises(ValueError, PL.mac_media_lines, "Finder", "play")

    def test_choose(self):
        self.assertIsNone(PL.choose_player([], {}))
        self.assertEqual(PL.choose_player(["Music"], {}), "Music")
        self.assertEqual(PL.choose_player(["Spotify", "Music"], {"Spotify": "paused", "Music": "playing"}), "Music")
        self.assertEqual(PL.choose_player(["Spotify", "Music"], {"Spotify": "stopped", "Music": "paused"}), "Music")
        self.assertEqual(PL.choose_player(["Spotify", "Music"], {"Spotify": "stopped", "Music": "stopped"}), "Spotify")

    def test_media_controls_the_playing_app(self):
        m = PL.MacOS()
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if "player state as text" in " ".join(cmd):
                return done("playing" if '"Music"' in " ".join(cmd) else "paused")
            return done("")
        with mock.patch.object(PL.MacOS, "running_players", staticmethod(lambda: ["Spotify", "Music"])), \
                mock.patch.object(PL, "run", side_effect=fake_run):
            self.assertEqual(m.media("next"), "done")
        self.assertEqual(calls[-1], ["osascript", "-e", 'tell application "Music" to next track'])

    def test_nothing_open_falls_back_to_media_key(self):
        m = PL.MacOS()
        with mock.patch.object(PL.MacOS, "running_players", staticmethod(lambda: [])), \
                mock.patch.object(PL.MacOS, "media_key", staticmethod(lambda a: True)) as k:
            self.assertIn("media key", m.media("play-pause"))
        with mock.patch.object(PL.MacOS, "running_players", staticmethod(lambda: [])), \
                mock.patch.object(PL.MacOS, "media_key", staticmethod(lambda a: False)):
            self.assertIn("open Music or Spotify", m.media("play"))
            self.assertIn("Nothing is playing", m.media("status"))
        del k

    def test_media_key_without_pyobjc_is_false(self):
        with isolate.modules(AppKit=None):
            self.assertFalse(PL.MacOS.media_key("play"))
        self.assertFalse(PL.MacOS.media_key("status"))


class Volume(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(PL.parse_volume("42\n"), 42)
        self.assertIsNone(PL.parse_volume("missing value"))
        self.assertIsNone(PL.parse_volume(""))

    def test_set_absolute_and_relative(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return done("50") if "get volume settings" in cmd[-1] else done("")
        with mock.patch.object(PL, "run", side_effect=fake_run):
            out = PL.MacOS().set_volume(70)
            self.assertIn(["osascript", "-e", "set volume output volume 70"], calls)
            self.assertTrue(out.startswith("done; now 50%"))
            calls.clear()
            PL.MacOS().set_volume(-20, relative=True)
            self.assertIn(["osascript", "-e", "set volume output volume 30"], calls)
            calls.clear()
            PL.MacOS().set_volume(80, relative=True)             # clamped
            self.assertIn(["osascript", "-e", "set volume output volume 100"], calls)
            calls.clear()
            PL.MacOS().set_volume(150)
            self.assertIn(["osascript", "-e", "set volume output volume 100"], calls)

    def test_input_gain(self):
        with mock.patch.object(PL, "run", return_value=done("75")) as r:
            self.assertEqual(PL.MacOS().input_gain(), 75)
            PL.MacOS().set_input_gain(65)
            self.assertEqual(r.call_args[0][0], ["osascript", "-e", "set volume input volume 65"])


class Desktop(unittest.TestCase):
    def test_open(self):
        self.assertEqual(PL.mac_open_cmd("https://example.com"), ["open", "https://example.com"])
        self.assertEqual(PL.mac_open_cmd("mailto:a@b.c"), ["open", "mailto:a@b.c"])
        self.assertEqual(PL.mac_open_cmd("/Applications"), ["open", "/Applications"])
        self.assertEqual(PL.mac_open_cmd("~/Downloads")[1], str(Path.home() / "Downloads"))
        self.assertEqual(PL.mac_open_cmd("Safari"), ["open", "-a", "Safari"])
        self.assertEqual(PL.mac_open_cmd("Visual Studio Code"), ["open", "-a", "Visual Studio Code"])
        self.assertEqual(PL.mac_open_cmd("Safari.app"), ["open", "-a", "Safari.app"])
        self.assertEqual(PL.mac_open_cmd("com.apple.Safari"), ["open", "-b", "com.apple.Safari"])

    def test_lock_fallbacks(self):
        m = PL.MacOS()
        seen = []

        def fake_run(cmd, **kw):
            seen.append(cmd[0] if cmd[0] != sys.executable else "python")
            return done("", 1) if cmd[0] == sys.executable else done("")
        with mock.patch.object(PL, "run", side_effect=fake_run), mock.patch("os.path.exists", return_value=False):
            self.assertTrue(m.lock())
        self.assertEqual(seen, ["python", "pmset"])
        with mock.patch.object(PL, "run", return_value=done("")) as r:
            self.assertTrue(m.lock())
            self.assertIn("SACLockScreenImmediate", r.call_args[0][0][-1])

    def test_screen_and_sleep(self):
        with mock.patch.object(PL, "run", return_value=done("")) as r:
            PL.MacOS().screen(False)
            self.assertEqual(r.call_args[0][0], ["pmset", "displaysleepnow"])
            PL.MacOS().screen(True)
            self.assertEqual(r.call_args[0][0][:2], ["caffeinate", "-u"])
            PL.MacOS().suspend()
            self.assertEqual(r.call_args[0][0], ["pmset", "sleepnow"])

    def test_notify_runs_osascript(self):
        with mock.patch.object(PL, "run", return_value=done("")) as r:
            self.assertEqual(PL.MacOS().notify("T", "B"), "done")
            self.assertEqual(r.call_args[0][0][0], "osascript")

    def test_launch_detaches(self):
        with mock.patch("subprocess.Popen") as p:
            PL.MacOS().launch(["open", "-a", "Notes"])
            self.assertTrue(p.call_args.kwargs["start_new_session"])

    def test_no_power_profile_and_no_watchdog(self):
        m = PL.MacOS()
        self.assertIsNone(m.power_profile())
        with mock.patch("socket.socket") as s:
            m.sd_notify("WATCHDOG=1")
            s.assert_not_called()

    def test_hints(self):
        m = PL.MacOS()
        self.assertIn("launchctl kickstart gui/", m.service_hint("voice"))
        self.assertTrue(m.service_hint("orb").endswith("/com.jarvis.orb"))
        self.assertIn("Library/Logs/Jarvis", m.logs_hint())
        self.assertEqual(m.persona_words()["machine"], "Mac (macOS)")


class LockState(unittest.TestCase):
    def ioreg(self, locked, uid=501):
        user = {"kCGSSessionUserIDKey": uid, "kCGSSessionOnConsoleKey": True, "kCGSessionLoginDoneKey": True}
        if locked:
            user["CGSSessionScreenIsLocked"] = True
        return plistlib.dumps({"IOConsoleUsers": [user], "IORegistryEntryName": "Root"}).decode()

    def test_parse(self):
        self.assertTrue(PL.parse_ioreg_locked(self.ioreg(True), uid=501))
        self.assertFalse(PL.parse_ioreg_locked(self.ioreg(False), uid=501))
        self.assertFalse(PL.parse_ioreg_locked(self.ioreg(True, uid=502), uid=501))   # someone else's session
        self.assertFalse(PL.parse_ioreg_locked("not a plist"))
        self.assertFalse(PL.parse_ioreg_locked(plistlib.dumps({"x": 1}).decode()))

    def test_quartz_first(self):
        quartz = types.SimpleNamespace(CGSessionCopyCurrentDictionary=lambda: {"CGSSessionScreenIsLocked": True})
        with isolate.modules(Quartz=quartz):
            self.assertTrue(PL.MacOS().session_locked())
        quartz = types.SimpleNamespace(CGSessionCopyCurrentDictionary=lambda: {"kCGSSessionOnConsoleKey": True})
        with isolate.modules(Quartz=quartz):
            self.assertFalse(PL.MacOS().session_locked())

    def test_fallback_without_quartz(self):
        import os
        with isolate.modules(Quartz=None), \
                mock.patch.object(PL, "run", return_value=done(self.ioreg(True, os.getuid()))):
            self.assertTrue(PL.MacOS().session_locked())
        with isolate.modules(Quartz=None), mock.patch.object(PL, "run", return_value=None):
            self.assertFalse(PL.MacOS().session_locked())      # unknown: keep listening


class Speech(unittest.TestCase):
    def test_piper_pipeline(self):
        with mock.patch("shutil.which", return_value="/usr/bin/afplay"):
            pipe = PL.MacOS().piper_pipeline("/x/piper", "/v/alan medium.onnx", 0.83, 22050)
        self.assertIn("afplay", pipe)
        self.assertIn("'/v/alan medium.onnx'", pipe)      # quoted
        self.assertIn("--length-scale 0.83", pipe)
        self.assertIn('rm -rf "$d"', pipe)
        with mock.patch("shutil.which", return_value=None):
            self.assertIsNone(PL.MacOS().piper_pipeline("/x/piper", "/v/m.onnx", 1, 22050))

    def test_fallback_say(self):
        with mock.patch("shutil.which", return_value="/usr/bin/say"):
            self.assertEqual(PL.MacOS().fallback_tts(), (["say"], "stdin"))
        with mock.patch("shutil.which", return_value=None):
            self.assertEqual(PL.MacOS().fallback_tts(), (None, None))


class Selection(unittest.TestCase):
    def test_get(self):
        self.assertIsInstance(PL.get("darwin"), PL.MacOS)
        self.assertIsInstance(PL.get("linux"), PL.Linux)
        self.assertEqual(PL.IS_MAC, sys.platform == "darwin")


if __name__ == "__main__":
    unittest.main()
