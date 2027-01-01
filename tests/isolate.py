"""Imported first by every test: the repo on sys.path, and Jarvis's config/data/state in a throwaway folder,
so tests never touch the real ~/.config/jarvis or ~/.local/state/jarvis."""
import atexit, os, shutil, sys, tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if not os.environ.get("JARVIS_TEST_HOME"):
    tmp = tempfile.mkdtemp(prefix="jarvis-test-")
    atexit.register(shutil.rmtree, tmp, True)
    os.environ["JARVIS_TEST_HOME"] = tmp
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        os.environ[var] = os.path.join(tmp, var.lower())
os.environ.pop("NOTIFY_SOCKET", None)      # never ping a real systemd watchdog from a test
if "jarvis" in sys.modules:
    assert str(sys.modules["jarvis"].STATE).startswith(os.environ["JARVIS_TEST_HOME"]), "jarvis imported too early"


class modules:
    """Temporarily replace just these entries in sys.modules (None = "not installed")."""

    def __init__(self, **mods):
        self.mods, self.saved = mods, {}

    def __enter__(self):
        for k, v in self.mods.items():
            self.saved[k] = sys.modules.get(k, self)
            sys.modules[k] = v
        return self

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            if v is self:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
