#!/usr/bin/env python3
"""The desktop orb on macOS: orb.html in a borderless, transparent, always-on-top panel, via PyObjC.

The window is an NSPanel that never becomes key or main (it never takes focus or keyboard), floats at the
status-bar level on every Space (also over fullscreen apps), has no shadow, and ignores the mouse, so every
click goes through to whatever is underneath. OrbBrain (jarvis_orb.py) decides what it shows, exactly as on Linux.

Approval prompts. Linux cuts a clickable hole in the window's input shape. macOS has no partial input shapes, so
while a prompt is showing we watch the pointer (every 30 ms) and let the window take the mouse only while the
pointer is over the prompt's rectangle; everywhere else clicks still fall through. With no prompt the window
ignores the mouse completely and the pointer watch is off.

Runs as the com.jarvis.orb LaunchAgent with the voice environment's Python (pyobjc-framework-Cocoa and -WebKit).
UNTESTED ON REAL HARDWARE: written against the AppKit/WebKit APIs, checked on Linux only as far as the pure parts go.
"""
import json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jarvis as J  # noqa: E402
from jarvis_orb import OrbBrain, W, H  # noqa: E402

log = J.log

# AppKit constants (numeric, so the pure helpers below import without PyObjC)
STYLE_BORDERLESS, STYLE_NONACTIVATING_PANEL = 0, 1 << 7
BACKING_BUFFERED = 2
STATUS_WINDOW_LEVEL = 25                           # NSStatusWindowLevel
JOIN_ALL_SPACES, STATIONARY, IGNORES_CYCLE, FULLSCREEN_AUX = 1 << 0, 1 << 4, 1 << 6, 1 << 8
ACTIVATION_ACCESSORY = 1                           # no Dock icon, no menu bar


def corner_origin(visible, w, h, corner):
    """Bottom-left origin (Cocoa coordinates: y grows upwards) of a w x h window flush in a corner of
    visible = (x, y, width, height), the screen minus the menu bar and the Dock."""
    vx, vy, vw, vh = visible
    x = vx if "left" in corner else vx + vw - w
    y = vy + vh - h if "top" in corner else vy
    return x, y


def point_in_rect(mouse, frame, rect):
    """Is the pointer (screen coordinates) inside rect = (x, y, w, h) measured from the window's top left?"""
    if not rect:
        return False
    mx, my = mouse
    fx, fy, _fw, fh = frame
    lx, ly = mx - fx, (fy + fh) - my               # flip to top-left window coordinates, like the page's
    x, y, w, h = rect
    return x <= lx < x + w and y <= ly < y + h


def _classes():
    """PyObjC classes, defined only when the orb really starts on a Mac."""
    import objc
    import WebKit  # noqa: F401  (loads the WebKit protocols)
    from AppKit import NSPanel
    from Foundation import NSObject

    protocols = []
    for name in ("WKScriptMessageHandler", "WKNavigationDelegate"):
        try:
            protocols.append(objc.protocolNamed(name))
        except Exception:                          # older PyObjC: the methods still work informally
            pass

    class OrbPanel(NSPanel):
        def canBecomeKeyWindow(self):
            return False

        def canBecomeMainWindow(self):
            return False

    class Target(NSObject, protocols=protocols):
        """Timers and WebKit delegates call into Python through this."""

        def tick_(self, _timer):
            self.on_tick()

        def track_(self, _timer):
            self.on_track()

        def webView_didFinishNavigation_(self, _view, _nav):
            self.on_loaded()

        def userContentController_didReceiveScriptMessage_(self, _ucc, message):
            self.on_message(message.body())

    return OrbPanel, Target


class MacOrb:
    """The window. Same host interface as the GTK Orb: shown, ready, show(), hide(), js(), set_input()."""

    def __init__(self):
        from AppKit import NSColor, NSMakeRect, NSRunLoop, NSRunLoopCommonModes, NSTimer
        from Foundation import NSURL
        from WebKit import WKWebView, WKWebViewConfiguration
        OrbPanel, Target = _classes()
        self.cfg = J.load_config()
        self.shown, self.ready, self.rect, self.tracking, self.takes_mouse = False, False, None, None, False

        self.panel = OrbPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, W, H), STYLE_BORDERLESS | STYLE_NONACTIVATING_PANEL, BACKING_BUFFERED, False)
        p = self.panel
        p.setOpaque_(False)
        p.setBackgroundColor_(NSColor.clearColor())
        p.setHasShadow_(False)
        p.setLevel_(STATUS_WINDOW_LEVEL)
        p.setIgnoresMouseEvents_(True)
        p.setCollectionBehavior_(JOIN_ALL_SPACES | STATIONARY | IGNORES_CYCLE | FULLSCREEN_AUX)
        p.setHidesOnDeactivate_(False)             # panels hide when their app deactivates; ours is never active
        p.setFloatingPanel_(True)
        p.setBecomesKeyOnlyIfNeeded_(True)
        p.setReleasedWhenClosed_(False)
        p.setTitle_("Jarvis orb")

        self.target = Target.alloc().init()
        self.target.on_tick = lambda: self.brain.tick()
        self.target.on_track = self.track
        self.target.on_loaded = self.loaded
        self.target.on_message = self.message

        config = WKWebViewConfiguration.alloc().init()
        config.userContentController().addScriptMessageHandler_name_(self.target, "orb")
        self.view = WKWebView.alloc().initWithFrame_configuration_(NSMakeRect(0, 0, W, H), config)
        try:
            self.view.setValue_forKey_(False, "drawsBackground")      # transparent page background
        except Exception as e:
            log("could not make the web view transparent:", e)
        try:
            self.view.setUnderPageBackgroundColor_(NSColor.clearColor())  # macOS 12+
        except Exception:
            pass
        self.view.setNavigationDelegate_(self.target)
        self.view.setAllowsBackForwardNavigationGestures_(False)
        p.setContentView_(self.view)
        page = Path(__file__).resolve().with_name("orb.html")
        self.view.loadFileURL_allowingReadAccessToURL_(NSURL.fileURLWithPath_(str(page)),
                                                       NSURL.fileURLWithPath_(str(page.parent)))

        self.brain = OrbBrain(self, self.cfg)
        self._NSTimer, self._loop, self._modes = NSTimer, NSRunLoop.currentRunLoop(), NSRunLoopCommonModes
        self.timer = self._every(0.1, "tick:")

    def _every(self, seconds, selector):
        t = self._NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(seconds, self.target, selector,
                                                                                None, True)
        self._loop.addTimer_forMode_(t, self._modes)   # keeps ticking during menus and drags elsewhere
        return t

    # ---- host interface
    def loaded(self):
        self.ready = True

    def message(self, body):
        try:
            self.brain.message(json.loads(str(body)))
        except Exception as e:
            log("orb message error:", e)

    def place(self):
        from AppKit import NSScreen
        screens = NSScreen.screens()
        scr = screens[0] if screens and len(screens) else NSScreen.mainScreen()   # [0] has the menu bar
        v = scr.visibleFrame()
        x, y = corner_origin((v.origin.x, v.origin.y, v.size.width, v.size.height), W, H, str(self.cfg["orb"]["corner"]))
        self.panel.setFrameOrigin_((x, y))

    def show(self):
        if not self.shown:
            self.place()
            self.panel.orderFrontRegardless()     # on top without activating the app or taking focus
            self.shown = True

    def hide(self):
        if self.shown:
            self.panel.orderOut_(None)
            self.shown = False

    def js(self, code):
        self.view.evaluateJavaScript_completionHandler_(code, None)

    def set_input(self, rect):
        """No rect: the whole window ignores the mouse. A rect: watch the pointer and take clicks only over it."""
        self.rect = rect
        if rect and self.tracking is None:
            self.tracking = self._every(0.03, "track:")
        elif not rect and self.tracking is not None:
            self.tracking.invalidate()
            self.tracking = None
        self.track()

    def track(self):
        from AppKit import NSEvent
        inside = False
        if self.rect and self.shown:
            m, f = NSEvent.mouseLocation(), self.panel.frame()
            inside = point_in_rect((m.x, m.y), (f.origin.x, f.origin.y, f.size.width, f.size.height), self.rect)
        if inside != self.takes_mouse:
            self.takes_mouse = inside
            self.panel.setIgnoresMouseEvents_(not inside)


def main():
    from AppKit import NSApplication
    from PyObjCTools import AppHelper
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(ACTIVATION_ACCESSORY)
    orb = MacOrb()  # noqa: F841  (kept alive by the run loop's timers, and by this frame)
    J.sd_notify("READY=1")                         # a no-op under launchd
    log("orb ready")
    AppHelper.runEventLoop(installInterrupt=True)


if __name__ == "__main__":
    main()
