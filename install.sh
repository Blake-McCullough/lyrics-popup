#!/usr/bin/env bash
# Installs Lyrics Popup for the current user as a git checkout, so it can
# update itself straight from GitHub.
#   ./install.sh              install (or update an existing install)
#   ./install.sh --autostart  install and start on login
#   ./install.sh --no-autostart  install and stop it starting on login
#   ./install.sh --uninstall  remove
set -euo pipefail

REPO_URL="https://github.com/Blake-McCullough/lyrics-popup.git"
DEST="$HOME/.local/share/lyrics-popup"
BIN="$HOME/.local/bin/lyrics-popup"
APPS="$HOME/.local/share/applications/lyrics-popup.desktop"
AUTOSTART="$HOME/.config/autostart/lyrics-popup.desktop"
HERE="$(cd "$(dirname "$0")" && pwd)"

if [[ "${1:-}" == "--uninstall" ]]; then
    rm -rf "$DEST"
    rm -f "$BIN" "$APPS" "$AUTOSTART"
    echo "Removed Lyrics Popup. (Settings: ~/.config/lyrics-popup.json, cache: ~/.cache/lyrics-popup/)"
    exit 0
fi

if command -v pacman >/dev/null; then
    sudo pacman -S --needed --noconfirm python-pyqt6 playerctl git xorg-xprop
else
    echo "Not an Arch-based system: make sure PyQt6, playerctl and git are installed."
fi

if [[ -d "$DEST/.git" ]]; then
    echo "Updating existing install…"
    git -C "$DEST" pull --ff-only
elif [[ -d "$HERE/.git" ]]; then
    # Copy this clone (no download needed), then point it at GitHub for updates
    git clone --quiet "$HERE" "$DEST"
    url="$(git -C "$HERE" remote get-url origin 2>/dev/null || echo "$REPO_URL")"
    git -C "$DEST" remote set-url origin "$url"
    git -C "$DEST" fetch --quiet origin || true
    git -C "$DEST" branch --quiet --set-upstream-to=origin/main main 2>/dev/null || true
else
    git clone --quiet "$REPO_URL" "$DEST"
fi

chmod +x "$DEST/lyrics_popup.py"
mkdir -p "$(dirname "$BIN")"
ln -sf "$DEST/lyrics_popup.py" "$BIN"
install -Dm644 "$DEST/lyrics-popup.desktop" "$APPS"
sed -i "s|^Exec=.*|Exec=$BIN|" "$APPS"

if [[ "${1:-}" == "--autostart" ]]; then
    install -Dm644 "$APPS" "$AUTOSTART"
    echo "Will start automatically on login."
fi
if [[ "${1:-}" == "--no-autostart" ]]; then
    rm -f "$AUTOSTART"
    echo "Won't start on login any more."
fi

echo "Installed $(git -C "$DEST" log -1 --format='%h (%cs)')."
echo "Launch 'Lyrics Popup' from your app menu or run: lyrics-popup"
case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) echo "Note: ~/.local/bin isn't on your PATH, so use the app menu or the full path: $BIN" ;;
esac
