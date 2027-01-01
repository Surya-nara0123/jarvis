"""The orb's shared logic (OrbBrain) with a fake window, and the macOS window's geometry helpers. No GTK or AppKit."""
import json, sys, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401,E402
import jarvis as J  # noqa: E402
import jarvis_orb  # noqa: E402
import jarvis_orb_mac as M  # noqa: E402


class FakeHost:
    def __init__(self):
        self.shown, self.ready, self.calls, self.rects = False, True, [], []

    def show(self):                          # like the real windows: a no-op while already shown
        if not self.shown:
            self.shown = True
            self.calls.append("show")

    def hide(self):
        self.shown = False
        self.calls.append("hide")

    def js(self, code):
        self.calls.append(code)

    def set_input(self, rect):
        self.rects.append(rect)


def voice(state="idle", mic=True):
    J.write_json(J.STATE / "voice-status.json", {"state": state, "doing": None, "beat": time.time(), "mic": mic,
                                                 "pid": 1, "level": 0.2, "jobs": 0})


class Brain(unittest.TestCase):
    def setUp(self):
        for f in ("voice-status.json", "approval.json", "dashboard.json", "live.json"):
            (J.STATE / f).unlink(missing_ok=True)
        self.host = FakeHost()
        self.brain = jarvis_orb.OrbBrain(self.host, J.load_config())

    def test_hidden_without_voice_service(self):
        self.brain.tick()
        self.assertEqual(self.host.calls, [])

    def test_shows_and_updates(self):
        voice("listening")
        self.brain.tick()
        self.assertIn("show", self.host.calls)
        upd = [c for c in self.host.calls if c.startswith("window.update(")]
        self.assertEqual(len(upd), 1)
        s = json.loads(upd[0][len("window.update("):-1])
        self.assertEqual(s["state"], "listening")
        self.assertIn("wake", s["events"])
        self.brain.tick()                                # the one-off "wake" event is gone: sent once more
        n = len(self.host.calls)
        self.brain.tick()                                # nothing new: nothing sent
        self.assertEqual(len(self.host.calls), n)

    def test_leaves_with_animation(self):
        voice("idle", mic=True)
        self.brain.tick()
        voice("idle", mic=False)
        self.brain.hide_after = 0
        self.brain.tick()
        self.assertEqual(self.host.calls[-1], "vanish()")
        self.brain.leaving = time.time() - 1
        self.brain.tick()
        self.assertEqual(self.host.calls[-1], "hide")

    def test_approval_prompt_takes_clicks_then_releases(self):
        voice("thinking")
        J.write_json(J.APPROVAL, {"pending": [{"id": "abcdef12", "summary": "Delete x", "detail": "", "who": "Conversation",
                                               "expires": time.time() + 60}]})
        self.brain.tick()
        upd = [c for c in self.host.calls if c.startswith("window.update(")][-1]
        self.assertEqual(json.loads(upd[len("window.update("):-1])["approval"]["id"], "abcdef12")
        self.brain.message({"rect": [300, 200, 160, 90]})
        self.assertEqual(self.host.rects, [(300, 200, 160, 90)])
        self.brain.message({"rect": [300, 200, 160, 90]})     # unchanged: no call
        self.assertEqual(len(self.host.rects), 1)
        J.write_json(J.APPROVAL, {"pending": []})
        self.brain.tick()
        self.assertEqual(self.host.rects[-1], None)

    def test_answer_from_orb(self):
        voice("thinking")
        J.write_json(J.APPROVAL, {"pending": [{"id": "abcdef12", "summary": "x", "expires": time.time() + 60}]})
        self.brain.message({"answer": "allow", "id": "abcdef12"})
        self.assertEqual(J.read_json(J.APPROVAL_ANSWERS / "abcdef12.json", {}).get("answer"), "allow")

    def test_clamp(self):
        c = jarvis_orb.clamp_rect
        self.assertEqual(c([10, 20, 30, 40]), (10, 20, 30, 40))
        self.assertEqual(c([-5, -5, 30, 40]), (0, 0, 30, 40))
        self.assertEqual(c([460, 550, 100, 100]), (460, 550, 10, 10))
        self.assertIsNone(c([470, 0, 10, 10]))
        self.assertIsNone(c(None))
        self.assertIsNone(c([1, 2, 3]))
        self.assertIsNone(c(["a", 2, 3, 4]))


class MacGeometry(unittest.TestCase):
    VIS = (0, 80, 1512, 865)                  # a MacBook: Dock at the bottom (80 pt), menu bar on top

    def test_corners(self):
        W, H = jarvis_orb.W, jarvis_orb.H
        self.assertEqual(M.corner_origin(self.VIS, W, H, "bottom-right"), (1512 - W, 80))
        self.assertEqual(M.corner_origin(self.VIS, W, H, "bottom-left"), (0, 80))
        self.assertEqual(M.corner_origin(self.VIS, W, H, "top-right"), (1512 - W, 80 + 865 - H))
        self.assertEqual(M.corner_origin(self.VIS, W, H, "top-left"), (0, 80 + 865 - H))

    def test_point_in_prompt(self):
        frame = (1042, 80, 470, 560)           # window bottom-left at (1042, 80); top at y = 640
        rect = (300, 200, 160, 90)             # from the window's top left
        # the rect's top-left corner in screen coordinates: x = 1342, y = 640 - 200 = 440
        self.assertTrue(M.point_in_rect((1342, 440), frame, rect))
        self.assertTrue(M.point_in_rect((1342 + 159, 440 - 89), frame, rect))
        self.assertFalse(M.point_in_rect((1342 + 160, 440), frame, rect))
        self.assertFalse(M.point_in_rect((1341, 440), frame, rect))
        self.assertFalse(M.point_in_rect((1342, 441), frame, rect))   # just above the prompt
        self.assertFalse(M.point_in_rect((1342, 440), frame, None))

    def test_constants(self):
        self.assertEqual(M.STATUS_WINDOW_LEVEL, 25)
        self.assertEqual(M.STYLE_NONACTIVATING_PANEL, 128)


if __name__ == "__main__":
    unittest.main()
