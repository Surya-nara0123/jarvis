#!/usr/bin/env bash
# Jarvis installer for Arch Linux (GNOME on Wayland; other desktops mostly work too).
#
#   git clone https://github.com/Surya-nara0123/jarvis ~/.local/share/jarvis
#   cd ~/.local/share/jarvis && ./install.sh
#
# Safe to run again: it only adds what is missing. It never uses sudo itself; it tells you
# which packages to install if any are missing.
set -euo pipefail

DATA="${XDG_DATA_HOME:-$HOME/.local/share}/jarvis"
CONF="${XDG_CONFIG_HOME:-$HOME/.config}/jarvis"
UNITS="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }

[[ "$(uname -s)" == Darwin ]] && { warn "This is the Linux installer. On macOS, run ./install-macos.sh"; exit 1; }

# ---------------------------------------------------------------- 1. system packages
need=()
for p in python python-gobject python-cairo webkitgtk-6.0 webkit2gtk-4.1 gtk4 gtk3 pipewire-pulse libpulse; do
  pacman -Qq "$p" >/dev/null 2>&1 || need+=("$p")
done
if ((${#need[@]})); then
  warn "Missing system packages: ${need[*]}"
  echo "   Install them with:  sudo pacman -S --needed ${need[*]}"
  echo "   then run ./install.sh again."
  exit 1
fi
command -v parec >/dev/null || { warn "parec (from libpulse) not found"; exit 1; }
command -v paplay >/dev/null || { warn "paplay (from libpulse) not found"; exit 1; }

# ---------------------------------------------------------------- 2. code in place
if [[ "$SRC" != "$DATA" ]]; then
  say "Copying the code to $DATA"
  mkdir -p "$DATA"
  cp -r "$SRC"/{jarvis.py,jarvis_platform.py,jarvis_voice.py,jarvis_orb.py,jarvis_approvals.py,ui.html,orb.html,requirements.txt} "$DATA"/
fi

# ---------------------------------------------------------------- 3. the voice service's Python
if [[ ! -x "$DATA/voice/bin/python" ]]; then
  say "Creating the voice environment (a few minutes the first time)"
  python -m venv "$DATA/voice"
fi
"$DATA/voice/bin/pip" install --quiet --upgrade pip
"$DATA/voice/bin/pip" install --quiet -r "$DATA/requirements.txt"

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

# ---------------------------------------------------------------- 5. config, command, services
mkdir -p "$CONF" "$HOME/.local/bin" "$UNITS"
if [[ ! -f "$CONF/config.toml" ]]; then
  say "Writing $CONF/config.toml (edit it to taste)"
  cp "$SRC/config.example.toml" "$CONF/config.toml"
fi
install -m 755 "$SRC/bin/jarvis" "$HOME/.local/bin/jarvis"
install -m 644 "$SRC/systemd/jarvis-voice.service" "$SRC/systemd/jarvis-orb.service" "$UNITS/"
systemctl --user daemon-reload
systemctl --user enable --now jarvis-voice.service jarvis-orb.service

# ---------------------------------------------------------------- 6. the brain needs a Claude login
if ! ls "$HOME/.claude" >/dev/null 2>&1; then
  warn "No Claude login found. Install Claude Code and run 'claude' once to sign in:"
  echo "   curl -fsSL https://claude.ai/install.sh | bash && claude"
fi

say "Done. Say \"Hey Bob\" (or your wake word), or run: jarvis ui"
echo "   Logs:   journalctl --user -u jarvis-voice -f"
echo "   Status: jarvis status"
