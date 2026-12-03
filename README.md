# Lyrics Popup

A floating, always-on-top lyrics window for Linux, inspired by the
[Cotodama Lyric Speaker](https://cotodama-speaker.com/).

Whatever song is playing, its lyrics appear word by word as kinetic
typography. Big words, small words, mixed fonts, and motion that follows
the pace of the song.

![Preview](docs/preview.png)

## Features

- **Works with any player** that supports MPRIS: Spotify, YouTube or YouTube Music in a browser, Elisa, Strawberry, VLC, Rhythmbox, mpv (with `mpv-mpris`), and more
- **Word-perfect timing when possible.** It checks NetEase Cloud Music first, which has exact timing for every word on a lot of songs (English included). Otherwise it uses synced lyrics from [lrclib.net](https://lrclib.net), which is free and needs no account. It always picks the version whose length matches your song, and lyrics are cached locally
- **Smarter guessing** for songs that only have line timing: words are paced by syllables, so "beautiful" gets three beats and "through" gets one
- **Kinetic layouts.** Long or important words are big and heavy, and filler words are tiny. The biggest word in each line gets the song's colour
- **Motion that matches the line.** Fast lines pop in, slow lines fade up in a serif font, and medium lines slide in
- **Different angles.** A line can be flat, tilted as a whole, set in rows that zig-zag at different angles, or have its biggest word turned sideways up the edge. Calm lines tilt gently and energetic ones go harder
- **Title card** before the first lyric, and breathing dots during instrumental breaks
- **Frameless window.** You can resize it to any shape, from a thin bar to a tall panel, and the layout adapts. Position and size are remembered
- **Media controls** (optional): previous, play/pause and next buttons at the bottom. By default they show when you hover over the window, and right-click → Media controls switches them to always showing or hidden
- **Shows the lyrics source** in the corner (e.g. *NetEase · word timing*, *lrclib · line timing*). Right-click → *Show lyrics source* turns it off
- **Measures your audio delay.** It reads from PipeWire/PulseAudio how long sound takes to reach your speakers or headphones (Bluetooth included) and shifts the lyrics to match. It re-checks every few seconds, so switching outputs just works
- **Black glass** background (right-click → Background): solid black with soft, slowly drifting shades of the song's colour, so nothing shows through from behind
- **Frosted glass** (optional): right-click → Background → *Frosted glass* blurs what's behind the window on KDE Plasma (needs `xorg-xprop`). Pair it with *Glassy* or *Very see-through*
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
| Full screen | `F11` or `F`, double-click, or right-click → Full screen (`Esc` leaves it). Start in it with `--fullscreen` |
| Resize | Drag any edge or corner, or the grip in the bottom-right |
| Bigger / smaller | `Ctrl` + scroll, or `[` / `]` |
| Lyrics late / early for this song | `+` / `-` (0.25 s steps, remembered per song), `0` to reset |
| Lyrics late / early for every song | `Ctrl` + `+` / `-` (handy for Bluetooth headphone delay) |
| Always on top | `T` |
| Re-fetch lyrics | `R` |
| Play-pause / previous / next | Buttons at the bottom middle, or `Space` / `←` / `→` |
| Word-timed lyrics too early / too late | `.` / `,` (0.05 s steps on top of the measured audio delay), or right-click → Timing |
| Word by word / whole line at once | `W`, or right-click → Timing |
| Check for updates / install update | `U`, or right-click → Updates |
| Menu (size presets, background opacity, …) | Right-click |
| Quit | `Esc` or `Q` |

## Options

```
lyrics-popup --player spotify   # only follow one player (see `playerctl -l`)
lyrics-popup --wayland          # run natively on Wayland instead of XWayland
lyrics-popup --update           # pull the latest version and exit
lyrics-popup --check           # what NetEase / lrclib have for the playing song
lyrics-popup --check "A-Trak - Coming Home"   # ...or for any song
lyrics-popup --version          # show the installed version
```

By default it runs through XWayland, because that's where "always on top"
and window moving work reliably on KDE, GNOME and Hyprland.

Settings are saved in `~/.config/lyrics-popup.json`. To use a fixed colour
instead of a different one for each song, set `"accent": "#7dd3fc"` there.
The lyrics cache lives in `~/.cache/lyrics-popup/`.

## Lyrics sources

1. **NetEase Cloud Music**, for word-by-word (YRC) lyrics. This is an unofficial API, so it could stop working at any time. If it does, the app quietly falls back to lrclib. You can turn it off in right-click → Timing → *Use NetEase word timing*, and the same menu shows where the current song's lyrics came from.
2. **[lrclib.net](https://lrclib.net)**, for line-synced lyrics.
3. NetEase's line-synced lyrics, as a last resort.

## Updating

The installer sets the app up as a git checkout in `~/.local/share/lyrics-popup`,
so it can update itself straight from this repo:

- It checks GitHub shortly after starting and then every 6 hours. When there's
  something new, a bar appears at the bottom of the window. Click it, and the app
  updates and restarts itself
- You can also check manually with right-click → **Updates → Check for updates**,
  or press `U`
- From a terminal, run `lyrics-popup --update`, and `lyrics-popup --version` shows what you're on
- Running `./install.sh` again also updates an existing install

Updates use your normal git login, so they work for private repos too.
You can turn the automatic check off in right-click → Updates.

## Uninstall

```bash
./install.sh --uninstall
```
