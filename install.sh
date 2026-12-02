#!/usr/bin/env bash
# Installs Lyrics Popup for the current user.
#   ./install.sh              install
#   ./install.sh --autostart  install and start on login
#   ./install.sh --uninstall  remove
set -euo pipefail

BIN="$HOME/.local/bin/lyrics-popup"
APPS="$HOME/.local/share/applications/lyrics-popup.desktop"
AUTOSTART="$HOME/.config/autostart/lyrics-popup.desktop"
HERE="$(cd "$(dirname "$0")" && pwd)"

if [[ "${1:-}" == "--uninstall" ]]; then
    rm -f "$BIN" "$APPS" "$AUTOSTART"
    echo "Removed Lyrics Popup. (Settings: ~/.config/lyrics-popup.json, cache: ~/.cache/lyrics-popup/)"
    exit 0
fi

if command -v pacman >/dev/null; then
    sudo pacman -S --needed --noconfirm python-pyqt6 playerctl
else
    echo "Not an Arch-based system: make sure PyQt6 and playerctl are installed."
fi

install -Dm755 "$HERE/lyrics_popup.py" "$BIN"
install -Dm644 "$HERE/lyrics-popup.desktop" "$APPS"
sed -i "s|^Exec=.*|Exec=$BIN|" "$APPS"

if [[ "${1:-}" == "--autostart" ]]; then
    install -Dm644 "$APPS" "$AUTOSTART"
    echo "Will start automatically on login."
fi

echo "Installed. Launch 'Lyrics Popup' from your app menu or run: lyrics-popup"
case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) echo "Note: ~/.local/bin isn't on your PATH, so use the app menu or the full path: $BIN" ;;
esac
