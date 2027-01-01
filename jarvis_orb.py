#!/usr/bin/env python3
"""The desktop orb: a small, see-through orb in the corner of the screen while the dashboard is closed.

It is faint while Jarvis waits, lights up when it hears its name, breathes with your voice, swirls while it
thinks, pulses while it speaks (with the words appearing in a bubble above it), and circles one dot per
background job. It never takes focus and every click goes through it to whatever is underneath, except while
an action waits for your OK: then the prompt above the orb (Allow / Always / Deny) takes clicks, and only it.

GNOME on Wayland does not let an ordinary window float above others, choose its position or ignore the mouse,
so the orb runs through XWayland, where an override-redirect window with an empty input shape can.
Runs as jarvis-orb.service with the system Python (GTK 3 and WebKit2GTK 4.1).
"""
import json, os, sys, time
from pathlib import Path

os.environ["GDK_BACKEND"] = "x11"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import jarvis as J  # noqa: E402

import gi  # noqa: E402
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gdk, GLib, Gtk, WebKit2  # noqa: E402
import cairo  # noqa: E402

W, H = 470, 560                       # room for the bubble above the orb; all of it lets clicks through
log = J.log


class Orb:
    def __init__(self, check=False):
        self.cfg = J.load_config()
        self.o = self.cfg["orb"]
        self.check = check
        self.win = Gtk.Window(type=Gtk.WindowType.POPUP)   # override-redirect: no focus, no taskbar, no WM moves
        self.win.set_title("Jarvis orb")
        self.win.set_app_paintable(True)
        visual = self.win.get_screen().get_rgba_visual()
        if visual is None:
            log("no transparent visual (is a compositor running?)")
        else:
            self.win.set_visual(visual)
        self.win.set_default_size(W, H)
        self.win.set_accept_focus(False)
        self.win.set_keep_above(True)
        self.win.connect("draw", self.clear)
        # GTK resets the input shape when the window maps, so set it again once it is on screen.
        self.win.connect("map-event", lambda *a: GLib.idle_add(self.clickthrough) and False)
        self.input_rect = None    # the approval prompt's rectangle while one shows: the only clickable part
        ucm = WebKit2.UserContentManager()
        ucm.connect("script-message-received::orb", self.message)
        ucm.register_script_message_handler("orb")
        self.view = WebKit2.WebView.new_with_user_content_manager(ucm)
        self.view.set_background_color(Gdk.RGBA(0, 0, 0, 0))
        self.view.get_settings().set_enable_developer_extras(False)
        self.view.connect("context-menu", lambda *a: True)
        self.view.load_uri(Path(__file__).resolve().with_name("orb.html").as_uri())
        self.view.connect("load-changed", self.loaded)
        self.win.add(self.view)
        self.shown, self.ready, self.last_sent, self.hide_after = False, False, None, 0
        self.leaving = 0          # while the melt-away animation plays before the window hides
        self.seen_conv = time.time()
        self.seen_live = None
        GLib.timeout_add(100, self.tick)

    @staticmethod
    def clear(widget, cr):
        cr.set_source_rgba(0, 0, 0, 0)
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.paint()
        return False

    def loaded(self, view, event):
        if event == WebKit2.LoadEvent.FINISHED:
            self.ready = True

    def place(self):
        d = Gdk.Display.get_default()
        mon = d.get_primary_monitor() or d.get_monitor(0)
        a, m = mon.get_workarea(), 0     # flush with the corner; orb.html keeps the margin, so the wake blob can grow out of the corner
        corner = str(self.o["corner"])
        x = a.x + m if "left" in corner else a.x + a.width - W - m
        y = a.y + m if "top" in corner else a.y + a.height - H - m
        self.win.move(x, y)

    def clickthrough(self):
        """An empty input region: the mouse never lands on the orb. While an approval prompt shows, only the
        prompt's rectangle takes clicks."""
        r = self.input_rect
        region = lambda: cairo.Region(cairo.RectangleInt(*r)) if r else cairo.Region()
        self.win.input_shape_combine_region(region())
        gw = self.win.get_window()
        if gw:
            gw.input_shape_combine_region(region(), 0, 0)
            for child in gw.get_children():          # WebKit may own a native child window
                child.input_shape_combine_region(region(), 0, 0)
        return False

    def message(self, ucm, result):
        """From orb.html: the prompt's rectangle ({"rect": [x, y, w, h]} or null), or a click on an answer."""
        try:
            v = result.get_js_value() if hasattr(result, "get_js_value") else result
            m = json.loads(v.to_string())
            if "rect" in m:
                r = m["rect"]
                rect = None
                if isinstance(r, list) and len(r) == 4:
                    x, y, w, h = (int(n) for n in r)
                    x, y = max(0, x), max(0, y)
                    w, h = min(W - x, w), min(H - y, h)
                    rect = (x, y, w, h) if w > 0 and h > 0 else None
                if rect != self.input_rect:
                    self.input_rect = rect
                    self.clickthrough()
            elif m.get("answer"):
                ok = J.answer_approval(m.get("id", ""), m["answer"])
                log(f"approval from the orb: {m['answer']}" + ("" if ok else " (no longer waiting)"))
        except Exception as e:
            log("orb message error:", e)

    def show(self):
        if not self.shown:
            self.win.show_all()
            self.place()
            self.clickthrough()
            self.shown = True
            if self.check:
                GLib.timeout_add(1500, lambda: self.report() or False)

    def hide(self):
        if self.shown:
            self.win.hide()
            self.shown = False

    def events(self):
        """One-off flashes: a background job finishing or failing. Only reads the log when it changes."""
        try:
            m = J.CONVO.stat().st_mtime
        except OSError:
            return []
        if m == getattr(self, "conv_mtime", None):
            return []
        self.conv_mtime = m
        out = []
        for e in J.conversation(12):
            if e.get("ts", 0) > self.seen_conv and e.get("job"):
                out.append({"done": "done", "failed": "failed", "interrupted": "failed"}.get(e.get("job_status"), "done"))
        conv = J.conversation(1)
        if conv:
            self.seen_conv = max(self.seen_conv, conv[-1].get("ts", 0))
        return out

    def state(self):
        vs = J.voice_service()
        approvals = J.pending_approvals() if vs else []
        # A focused dashboard shows approvals itself (unless it is an older one that started before they existed).
        dash_asks = J.read_json(J.STATE / "dashboard.json", {}).get("approvals")
        if not vs or not self.o["enabled"] or (J.dashboard_focused() and (dash_asks or not approvals)):
            return None
        approval = {k: approvals[0].get(k) for k in ("id", "summary", "detail", "who", "expires")} if approvals else None
        if approval:
            approval["more"] = len(approvals) - 1
        live = J.read_json(J.LIVE, {}) or {}
        ev = self.events()
        if vs.get("state") == "listening" and self.last_state != "listening":
            ev.append("wake")
        self.last_state = vs.get("state")
        return {"state": vs.get("state"), "level": vs.get("level", 0), "jobs": vs.get("jobs", 0),
                "mic": bool(vs.get("mic")), "mic_off": J.mic_off(), "muted": J.voice_muted(),
                "speaking": vs.get("state") == "speaking", "live": live, "events": ev,
                "idle_opacity": float(self.o["idle_opacity"]), "margin": int(self.o["margin"]),
                "approval": approval}

    last_state = None

    def tick(self):
        try:
            s = self.state()
            now = time.time()
            if self.input_rect and not (s and s["approval"]):    # prompt gone: every click goes through again
                self.input_rect = None
                self.clickthrough()
            if s is None:
                self.leave(now)
            else:
                live = s["live"]
                talking = live and (not live.get("done") or now - live.get("done_at", 0) < 12)
                # Shown whenever Jarvis can hear you, is busy, or has something to say.
                wanted = s["mic"] or s["state"] in ("listening", "thinking", "speaking") or talking or s["jobs"] \
                    or s["approval"]
                if wanted:
                    self.hide_after = now + 1.5
                if wanted or now < self.hide_after:
                    if self.leaving:
                        self.leaving = 0
                        self.js("appear()")
                    first = not self.shown
                    self.show()
                    if first and self.ready:
                        self.js("appear()")
                    payload = json.dumps(s, ensure_ascii=False)
                    if self.ready and (payload != self.last_sent or s["events"]):
                        self.last_sent = payload
                        self.js(f"window.update({payload})")
                else:
                    self.leave(now)
        except Exception as e:
            log("orb tick error:", e)
        J.sd_notify("WATCHDOG=1")
        return True

    def leave(self, now):
        """Tuck the quarter circle away into the corner, then hide the window."""
        if not self.shown:
            return
        if not self.ready:
            self.hide()
        elif not self.leaving:
            self.leaving = now + 0.45
            self.js("vanish()")
        elif now >= self.leaving:
            self.leaving = 0
            self.hide()

    def js(self, code):
        if hasattr(self.view, "evaluate_javascript"):
            self.view.evaluate_javascript(code, -1, None, None, None, None, None)
        else:
            self.view.run_javascript(code, None, None, None)

    def report(self):
        """--check: prove the window is where it should be and cannot be clicked."""
        import ctypes
        gw = self.win.get_window()
        xid = gw.get_xid() if hasattr(gw, "get_xid") else None
        x, y = self.win.get_position()
        print(f"orb window xid={xid} at {x},{y} size {W}x{H} override_redirect={gw.get_window_type()}", flush=True)
        try:
            xlib, xext = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXext.so.6")
            xlib.XOpenDisplay.restype = ctypes.c_void_p
            dpy = xlib.XOpenDisplay(None)
            count, order = ctypes.c_int(), ctypes.c_int()
            xext.XShapeGetRectangles.restype = ctypes.c_void_p
            xext.XShapeGetRectangles(ctypes.c_void_p(dpy), ctypes.c_ulong(xid), 2, ctypes.byref(count), ctypes.byref(order))
            print(f"input shape rectangles: {count.value} (0 = every click passes through)", flush=True)
        except OSError as e:
            print("could not query the input shape:", e, flush=True)


def main():
    check = "--check" in sys.argv
    Orb(check)
    J.sd_notify("READY=1")
    if check:
        GLib.timeout_add(int(float(os.environ.get("ORB_CHECK_SECONDS", "4")) * 1000), Gtk.main_quit)
    Gtk.main()


if __name__ == "__main__":
    main()
