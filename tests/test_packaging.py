"""The launchd plists, the installers and the approval rules for macOS commands."""
import plistlib, re, subprocess, sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401,E402
import jarvis_approvals as A  # noqa: E402

REPO = isolate.REPO


def fill(v, data="/Users/ann/.local/share/jarvis", home="/Users/ann"):
    """The same substitution install-macos.sh does."""
    if isinstance(v, str):
        return v.replace("@DATA@", data).replace("@HOME@", home)
    if isinstance(v, list):
        return [fill(x, data, home) for x in v]
    if isinstance(v, dict):
        return {k: fill(x, data, home) for k, x in v.items()}
    return v


class Plists(unittest.TestCase):
    def load(self, name):
        with open(REPO / "macos" / f"com.jarvis.{name}.plist", "rb") as f:
            return plistlib.load(f)

    def test_both(self):
        for name, script in (("voice", "jarvis_voice.py"), ("orb", "jarvis_orb.py")):
            d = self.load(name)
            self.assertEqual(d["Label"], f"com.jarvis.{name}")
            self.assertTrue(d["RunAtLoad"])
            self.assertTrue(d["KeepAlive"])
            self.assertTrue(d["AbandonProcessGroup"])
            self.assertEqual(d["LimitLoadToSessionType"], "Aqua")
            self.assertEqual(d["ProgramArguments"], ["@DATA@/voice/bin/python", f"@DATA@/{script}"])
            self.assertEqual(d["StandardOutPath"], f"@HOME@/Library/Logs/Jarvis/{name}.log")
            self.assertEqual(d["StandardErrorPath"], d["StandardOutPath"])
            self.assertIn("/opt/homebrew/bin", d["EnvironmentVariables"]["PATH"])
            f = fill(d)
            self.assertNotIn("@", plistlib.dumps(f).decode().replace("<?xml", ""))
            self.assertEqual(f["ProgramArguments"][1], f"/Users/ann/.local/share/jarvis/{script}")
            plistlib.loads(plistlib.dumps(f))        # still a valid plist after filling in


class Scripts(unittest.TestCase):
    def test_bash_syntax(self):
        for s in ("install.sh", "install-macos.sh", "bin/jarvis"):
            r = subprocess.run(["bash", "-n", str(REPO / s)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_installers_copy_every_module(self):
        lin = (REPO / "install.sh").read_text()
        mac = (REPO / "install-macos.sh").read_text()
        for f in ("jarvis.py", "jarvis_platform.py", "jarvis_voice.py", "jarvis_orb.py", "jarvis_approvals.py",
                  "ui.html", "orb.html"):
            self.assertIn(f, lin)
            self.assertIn(f, mac)
        self.assertIn("jarvis_orb_mac.py", mac)
        self.assertIn("launchctl bootstrap", mac)
        self.assertNotRegex(mac, r"(?m)^\s*(sudo|brew install)\b")   # tells the user; never runs them

    def test_requirements(self):
        req = (REPO / "requirements-macos.txt").read_text()
        for pkg in ("claude-agent-sdk", "faster-whisper", "kokoro-onnx", "onnxruntime", "openwakeword", "numpy",
                    "scipy", "sounddevice", "pywebview", "pyobjc-core", "pyobjc-framework-Cocoa",
                    "pyobjc-framework-Quartz", "pyobjc-framework-WebKit"):
            self.assertRegex(req, rf"(?m)^{re.escape(pkg)}\b")

    def test_every_module_in_repo_compiles(self):
        import py_compile
        for f in REPO.glob("*.py"):
            py_compile.compile(str(f), cfile=str(Path(isolate.os.environ["JARVIS_TEST_HOME"]) / (f.name + "c")),
                               doraise=True)


class MacApprovals(unittest.TestCase):
    def summaries(self, cmd):
        return [r["summary"] for r in A.bash_reasons(cmd)]

    def test_risky(self):
        cases = {
            "brew install ffmpeg": "Install ffmpeg with Homebrew",
            "brew uninstall --cask slack": "Uninstall slack with Homebrew",
            "brew upgrade": "Update installed packages with Homebrew",
            "launchctl bootout gui/501/com.x": "Change background services (launchctl bootout gui/501/com.x)",
            "launchctl load ~/Library/LaunchAgents/x.plist": "Change background services",
            "defaults write com.apple.dock autohide -bool true": "Change the setting com.apple.dock autohide",
            "sudo softwareupdate -i -a": "Run as administrator",
            "trash ~/Desktop/a.txt": "Delete Desktop/a.txt",
            "pmset -a sleep 0": "Change power settings",
            "xattr -d com.apple.quarantine /Applications/X.app": "Change file attributes",
            "diskutil eraseDisk APFS X disk2": "Change disks",
            "osascript -e 'tell app \"Finder\" to empty trash'": "Run: osascript",
            "mas install 497799835": "Install 497799835 with the App Store",
            "csrutil disable": "Change System Integrity Protection",
        }
        for cmd, want in cases.items():
            got = self.summaries(cmd)
            self.assertTrue(got and got[0].startswith(want), f"{cmd!r}: {got}")

    def test_safe(self):
        for cmd in ("brew list", "brew info python@3.12", "launchctl list", "launchctl print gui/501/com.jarvis.voice",
                    "defaults read com.apple.dock", "pmset -g batt", "xattr -l f", "diskutil list", "open -a Safari",
                    "sw_vers", "system_profiler SPHardwareDataType", "mdfind kMDItemKind=Application", "pbpaste",
                    "csrutil status", "softwareupdate -l", "scutil --get ComputerName", "say hello",
                    "afplay /System/Library/Sounds/Glass.aiff"):
            self.assertEqual(self.summaries(cmd), [], cmd)

    def test_mac_temp_folders(self):
        self.assertTrue(A.in_tmp("/private/tmp/x"))
        self.assertEqual(self.summaries("rm /private/tmp/jarvis.wav"), [])
        self.assertEqual(self.summaries("rm /tmp/x"), [])
        self.assertTrue(self.summaries("rm ~/x"))

    def test_linux_rules_unchanged(self):
        self.assertEqual(self.summaries("pacman -S vim"), ["Install vim"])
        self.assertEqual(self.summaries("systemctl --user restart jarvis-voice"), ["Restart the service jarvis-voice"])
        self.assertEqual(self.summaries("systemctl status x"), [])
        self.assertEqual(self.summaries("pip install requests"), ["Install requests with pip"])


if __name__ == "__main__":
    unittest.main()
