#!/usr/bin/env bash
# Jarvis installer for macOS 13 or later (Apple Silicon or Intel).
#
#   git clone -b mac https://github.com/Surya-nara0123/jarvis ~/.local/share/jarvis
#   cd ~/.local/share/jarvis && ./install-macos.sh
#
# Safe to run again: it only adds what is missing. It never runs sudo or brew itself; it tells you what to
# install if something is missing. The code lives in ~/.local/share/jarvis (the same place as on Linux),
# settings in ~/.config/jarvis, state in ~/.local/state/jarvis, logs in ~/Library/Logs/Jarvis.
# UNTESTED ON REAL HARDWARE YET: see "macOS" in README.md.
set -euo pipefail

DATA="${XDG_DATA_HOME:-$HOME/.local/share}/jarvis"
CONF="${XDG_CONFIG_HOME:-$HOME/.config}/jarvis"
AGENTS="$HOME/Library/LaunchAgents"
LOGS="$HOME/Library/Logs/Jarvis"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOMAIN="gui/$(id -u)"

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }

[[ "$(uname -s)" == Darwin ]] || { warn "This is the macOS installer. On Linux, run ./install.sh"; exit 1; }
major="$(sw_vers -productVersion | cut -d. -f1)"
if (( major < 13 )); then
  warn "macOS $(sw_vers -productVersion) is older than 13 (Ventura); Jarvis may not work here."
fi

# ---------------------------------------------------------------- 1. Homebrew, Python 3.12+, PortAudio
if ! command -v brew >/dev/null 2>&1; then
  for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do
    [[ -x "$b" ]] && eval "$("$b" shellenv)" && break
  done
fi
if ! command -v brew >/dev/null 2>&1; then
  warn "Homebrew is not installed. Install it from https://brew.sh :"
  echo '   /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
  echo "   then:  brew install python@3.12 portaudio   and run ./install-macos.sh again."
  exit 1
fi
BREW="$(brew --prefix)"

PY=""
for cand in "$BREW/bin/python3.13" "$BREW/bin/python3.12" "$BREW/opt/python@3.13/bin/python3.13" \
            "$BREW/opt/python@3.12/bin/python3.12" python3.13 python3.12 python3; do
  if command -v "$cand" >/dev/null 2>&1 &&
     "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
    PY="$(command -v "$cand")"; break
  fi
done
if [[ -z "$PY" ]]; then
  warn "Python 3.12 or newer is missing (macOS's own python3 is too old)."
  echo "   Install it with:  brew install python@3.12 portaudio"
  echo "   then run ./install-macos.sh again."
  exit 1
fi
say "Using $PY ($("$PY" -V))"

if ! ls "$BREW"/lib/libportaudio* >/dev/null 2>&1; then
  # The sounddevice wheel ships its own PortAudio, so this is only a fallback.
  warn "Homebrew's portaudio is not installed (optional: the sounddevice package bundles one)."
  echo "   If the microphone or speakers fail later:  brew install portaudio"
fi

# ---------------------------------------------------------------- 2. code in place
FILES=(jarvis.py jarvis_platform.py jarvis_voice.py jarvis_orb.py jarvis_orb_mac.py jarvis_approvals.py
       ui.html orb.html requirements-macos.txt)
if [[ "$SRC" != "$DATA" ]]; then
  say "Copying the code to $DATA"
  mkdir -p "$DATA"
  for f in "${FILES[@]}"; do cp "$SRC/$f" "$DATA/"; done
fi

# ---------------------------------------------------------------- 3. one Python environment for everything
if [[ ! -x "$DATA/voice/bin/python" ]]; then
  say "Creating the Python environment (a few minutes the first time)"
  "$PY" -m venv "$DATA/voice"
fi
"$DATA/voice/bin/pip" install --quiet --upgrade pip
say "Installing Python packages"
"$DATA/voice/bin/pip" install --quiet -r "$SRC/requirements-macos.txt"
if ! "$DATA/voice/bin/pip" install --quiet "piper-tts>=1.2" 2>/dev/null; then
  warn "piper-tts has no build for this Mac; skipping it (Kokoro is the voice, macOS 'say' the fallback)."
fi

# ---------------------------------------------------------------- 4. voices (Whisper models download themselves on first start)
mkdir -p "$DATA/voices" "$DATA/whisper"
fetch() {  # url file
  [[ -s "$2" ]] && return 0
  say "Downloading $(basename "$2")"
  curl -fL --retry 3 -o "$2.part" "$1" && mv "$2.part" "$2"
}
fetch https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx "$DATA/voices/kokoro-v1.0.onnx"
fetch https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin  "$DATA/voices/voices-v1.0.bin"
fetch https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_GB/alan/medium/en_GB-alan-medium.onnx      "$DATA/voices/en_GB-alan-medium.onnx"
fetch https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_GB/alan/medium/en_GB-alan-medium.onnx.json "$DATA/voices/en_GB-alan-medium.onnx.json"

# ---------------------------------------------------------------- 5. config and the jarvis command
mkdir -p "$CONF" "$HOME/.local/bin" "$AGENTS" "$LOGS"
if [[ ! -f "$CONF/config.toml" ]]; then
  say "Writing $CONF/config.toml (edit it to taste)"
  cp "$SRC/config.example.toml" "$CONF/config.toml"
fi
install -m 755 "$SRC/bin/jarvis" "$HOME/.local/bin/jarvis"
case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *) warn "~/.local/bin is not on your PATH. Add this to ~/.zshrc:  export PATH=\"\$HOME/.local/bin:\$PATH\"" ;;
esac

# ---------------------------------------------------------------- 6. LaunchAgents (launchd's user services)
for name in voice orb; do
  label="com.jarvis.$name"
  dest="$AGENTS/$label.plist"
  # Fill in the paths with plistlib, so any character in them stays valid XML.
  "$DATA/voice/bin/python" - "$SRC/macos/$label.plist" "$dest" "$DATA" "$HOME" <<'PY'
import plistlib, sys
src, dest, data, home = sys.argv[1:5]
def fill(v):
    if isinstance(v, str):
        return v.replace("@DATA@", data).replace("@HOME@", home)
    if isinstance(v, list):
        return [fill(x) for x in v]
    if isinstance(v, dict):
        return {k: fill(x) for k, x in v.items()}
    return v
with open(src, "rb") as f:
    d = fill(plistlib.load(f))
with open(dest, "wb") as f:
    plistlib.dump(d, f)
PY
  plutil -lint "$dest" >/dev/null
  if launchctl print "$DOMAIN/$label" >/dev/null 2>&1; then
    launchctl bootout "$DOMAIN/$label" 2>/dev/null || true    # reload it with the new files
    sleep 2                                                   # bootout finishes in the background
  fi
  say "Starting $label"
  launchctl enable "$DOMAIN/$label"
  launchctl bootstrap "$DOMAIN" "$dest" || { sleep 3; launchctl bootstrap "$DOMAIN" "$dest"; }
done

# ---------------------------------------------------------------- 7. the brain needs a Claude login
if ! ls "$HOME/.claude" >/dev/null 2>&1; then
  warn "No Claude login found. Install Claude Code and run 'claude' once to sign in:"
  echo "   curl -fsSL https://claude.ai/install.sh | bash && claude"
fi

say "Done. Say \"Hey Bob\" (or your wake word), or run: jarvis ui"
cat <<'EOF'
   Permissions macOS will ask for (System Settings > Privacy & Security):
     Microphone     for the Python running the voice service. If no prompt appears, see "macOS" in README.md.
     Automation     to control Music and Spotify (asked the first time you use media controls).
     Accessibility  only for the media-key fallback (when neither Music nor Spotify is open).
     Notifications  osascript notifications appear under "Script Editor"; allow them there.
   Logs:    tail -f ~/Library/Logs/Jarvis/voice.log ~/Library/Logs/Jarvis/orb.log
   Restart: launchctl kickstart -k gui/$(id -u)/com.jarvis.voice
   Status:  jarvis status
EOF
