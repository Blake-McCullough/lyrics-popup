# Lyrics Popup

A floating, always-on-top lyrics window for Linux, inspired by the
[Cotodama Lyric Speaker](https://cotodama-speaker.com/).

Whatever song is playing, its lyrics appear word by word as kinetic
typography. Big words, small words, mixed fonts, and motion that follows
the pace of the song.

![Preview](docs/preview.png)

## Features

- **Works with any player** that supports MPRIS: Spotify, YouTube or YouTube Music in a browser, Elisa, Strawberry, VLC, Rhythmbox, mpv (with `mpv-mpris`), and more
- **Synced lyrics** from [lrclib.net](https://lrclib.net). It's free and needs no account, and lyrics are cached locally
- **Kinetic layouts.** Long or important words are big and heavy, and filler words are tiny. The biggest word in each line gets the song's colour
- **Motion that matches the line.** Fast lines pop in, slow lines fade up in a serif font, and medium lines slide in
- **Title card** before the first lyric, and breathing dots during instrumental breaks
- **Frameless window.** You can resize it to any shape, from a thin bar to a tall panel, and the layout adapts. Position and size are remembered
- **Falls back** to scrollable plain lyrics when no synced version exists

![Bar layout](docs/bar.png)

## Install (CachyOS / Arch)

```bash
git clone https://github.com/Blake-McCullough/lyrics-popup.git
cd lyrics-popup
./install.sh              # add --autostart to launch it on login
```

This installs `python-pyqt6` and `playerctl` with pacman, then copies the
app to `~/.local/bin/lyrics-popup` and adds it to your app menu.

Or just run it directly:

```bash
sudo pacman -S --needed python-pyqt6 playerctl
python lyrics_popup.py
```

On other distros, install PyQt6 and playerctl with your package manager.

## Controls

| Action | How |
| --- | --- |
| Move | Drag anywhere |
| Resize | Drag any edge or corner, or the grip in the bottom-right |
| Bigger / smaller | `Ctrl` + scroll, or `[` / `]` |
| Lyrics are late / early | `+` / `-` (shifts by 0.25 s), `0` to reset |
| Always on top | `T` |
| Re-fetch lyrics | `R` |
| Menu (size presets, background opacity, …) | Right-click |
| Quit | `Esc` or `Q` |

## Options

```
lyrics-popup --player spotify   # only follow one player (see `playerctl -l`)
lyrics-popup --wayland          # run natively on Wayland instead of XWayland
```

By default it runs through XWayland, because that's where "always on top"
and window moving work reliably on KDE, GNOME and Hyprland.

Settings are saved in `~/.config/lyrics-popup.json`. To use a fixed colour
instead of a different one for each song, set `"accent": "#7dd3fc"` there.
The lyrics cache lives in `~/.cache/lyrics-popup/`.

## Uninstall

```bash
./install.sh --uninstall
```
