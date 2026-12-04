#!/usr/bin/env python3
"""
Lyrics Popup - a floating, always-on-top window that shows the song that's
playing with kinetic, Cotodama-style lyrics: each line pops in word by word,
big and small words, mixed fonts, motion that follows the pace of the song.

Works with any MPRIS player: Spotify, YouTube Music in a browser, Elisa,
Strawberry, VLC, mpv (with mpv-mpris), Rhythmbox, etc.
Lyrics come from NetEase Cloud Music (word-by-word timing, when it has the song)
and https://lrclib.net (free, no account needed).

Needs:  sudo pacman -S --needed python-pyqt6 playerctl

Controls:
  drag anywhere     move the window
  edges / corners   drag to resize (grip in the bottom-right corner)
  Ctrl + scroll     bigger / smaller   (also [ and ] keys, or right-click > Size)
  right-click       menu (offset, opacity, always on top, quit)
  + / -             lyrics late / early for this song (remembered), 0 resets
  Ctrl + / -        same, for every song (e.g. Bluetooth headphone delay)
  T                 toggle always on top
  F11 / F           full screen (double-click works too; Esc leaves it)
  R                 re-fetch lyrics
  Space / ← / →     play-pause / previous / next
  . / ,             word-timed lyrics too early / too late (0.05s steps, all songs)
  (right-click)     Start when I log in: on/off   (or: lyrics-popup --autostart on|off)
  D                 show timing numbers (for troubleshooting)
  W                 word by word / whole line at once
  U                 check for updates / install the waiting update
  Esc / Q           quit
"""
import argparse
import concurrent.futures
import difflib
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_right
from pathlib import Path

# Run through XWayland by default: there, "always on top" and window moving
# work reliably on KDE, GNOME and Hyprland. Use --wayland to opt out.
if "--wayland" not in sys.argv:
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb;wayland")

from PyQt6.QtCore import QObject, QPointF, QRect, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (QAction, QColor, QCursor, QFont, QFontDatabase, QFontMetricsF,
                         QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient)
from PyQt6.QtGui import QSessionManager
from PyQt6.QtWidgets import QApplication, QMenu, QWidget

APP = "lyrics-popup"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / APP
CONFIG_FILE = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / f"{APP}.json"
USER_AGENT = "lyrics-popup/1.0 (personal desktop lyrics viewer)"
POLL_SECONDS = 0.5         # how often we ask the player what's going on
ANIM_LEAD = 0.08          # start animations a touch early so words are readable as they're sung
UPDATE_CHECK_HOURS = 6     # how often to look for updates on GitHub
REPO_DIR = Path(__file__).resolve().parent

DEFAULT_CONFIG = {
    "x": None, "y": None, "w": 640, "h": 400,
    "on_top": True, "bg_alpha": 215, "offset": 0.0,
    "fullscreen": False,
    "bg_style": "plain",   # "plain" (see-through levels) or "black_glass"
    "blur": False,         # frosted glass: blur whatever is behind the window (KDE)
    "auto_update_check": True,
    "netease": True,       # try NetEase word-by-word lyrics first
    "show_source": True,   # small "NetEase · word timing" label in the corner
    "auto_latency": True,  # measure how long sound takes to reach you (PipeWire/PulseAudio)
    "word_adjust": 0.1,    # extra delay for word-by-word lyrics, on top of the measured delay
    "controls": "hover",   # media buttons: "hover", "always" or "off"
    "accent": "auto",   # or a colour like "#7dd3fc"
}


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        saved = json.loads(CONFIG_FILE.read_text())
    except (OSError, ValueError):
        saved = {}
    # older versions had one fixed "word_delay" (0.2 by default) instead of
    # measured delay + adjustment: carry any fine-tuning over
    if "word_delay" in saved and "word_adjust" not in saved:
        saved["word_adjust"] = round(saved.pop("word_delay") - 0.1, 2)
    saved.pop("word_delay", None)
    cfg.update(saved)
    return cfg


def save_config(cfg):
    try:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(cfg, indent=2))
    except OSError:
        pass


# --------------------------------------------------------------------------
# Player (MPRIS via playerctl)
# --------------------------------------------------------------------------
SEP = "␞"  # unlikely to appear in song metadata
FIELDS = ["playerName", "status", "artist", "title", "album", "mpris:length", "position"]
FORMAT = SEP.join("{{%s}}" % f for f in FIELDS)


def _seconds(us):
    try:
        return int(float(us)) / 1_000_000
    except (TypeError, ValueError):
        return 0.0


def read_player(player=None):
    """Return the state of the playing (or first) MPRIS player, or None."""
    cmd = ["playerctl"]
    cmd += ["--player", player] if player else ["--all-players"]
    cmd += ["metadata", "--format", FORMAT]
    try:
        t0 = time.monotonic()
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=2).stdout
        stamp = (t0 + time.monotonic()) / 2   # when the position was (roughly) read
    except FileNotFoundError:
        return {"error": "playerctl is not installed.\nsudo pacman -S playerctl"}
    except subprocess.TimeoutExpired:
        return None

    rows = []
    for line in out.splitlines():
        parts = line.split(SEP)
        if len(parts) == len(FIELDS):
            rows.append(dict(zip(FIELDS, parts)))
    rows = [r for r in rows if r["title"].strip()]
    if not rows:
        return None

    r = next((r for r in rows if r["status"] == "Playing"), rows[0])
    artist, title = r["artist"].strip(), r["title"].strip()
    # Browsers sometimes give "Artist - Title" with no artist field
    if not artist and " - " in title:
        artist, title = (s.strip() for s in title.split(" - ", 1))
    return {
        "player": r["playerName"],
        "status": r["status"],
        "artist": artist,
        "title": title,
        "album": r["album"].strip(),
        "length": _seconds(r["mpris:length"]),
        "position": _seconds(r["position"]),
        "stamp": stamp,
    }


# --------------------------------------------------------------------------
# Lyrics (lrclib.net)
# --------------------------------------------------------------------------
def _http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def _clean_title(title):
    t = re.sub(r"\s*[\(\[][^)\]]*(feat|ft\.|remaster|live|version|edit|mix|official|lyric|audio|video)[^)\]]*[\)\]]",
               "", title, flags=re.I)
    t = re.sub(r"\s+-\s+.*(remaster|version|edit|mix|live).*$", "", t, flags=re.I)
    return t.strip() or title


def _pick(results, length=0):
    """Prefer synced lyrics from the version whose length matches the song."""
    if not results:
        return None
    synced = [r for r in results if r.get("syncedLyrics")]
    pool = synced or results
    if length:
        return min(pool, key=lambda r: abs((r.get("duration") or 0) - length))
    return pool[0]


def track_key(artist, title):
    return hashlib.sha1(f"{artist}|{title}".lower().encode()).hexdigest()


def fetch_lyrics(artist, title, album, length, use_cache=True, use_netease=True):
    """Find lyrics, best timing first:
      1. NetEase Cloud Music word-by-word lyrics (exact time for every word)
      2. lrclib.net synced lyrics (time for every line)
      3. NetEase line-synced lyrics
    NetEase versions are often a few seconds longer or shorter than yours, so a
    NetEase match is only used if its lines start at the same moments as lrclib's
    (it gets shifted if it's consistently early or late).
    Returns {"yrc", "synced", "plain", "instrumental", "source", "shift"} or None.
    """
    suffix = "" if use_netease else "-lrclib"
    cache_file = CACHE_DIR / f"{track_key(artist, title)}-v6{suffix}.json"
    if use_cache and cache_file.exists():
        try:
            return json.loads(cache_file.read_text())
        except ValueError:
            pass

    result, data, lrclib_error = None, None, None
    # Ask both sources at the same time; NetEase only gets a few seconds
    ne_job = _POOL.submit(_netease_safe, artist, title, length) if use_netease else None
    lr_job = _POOL.submit(_fetch_lrclib, artist, title, album, length)
    try:
        data = lr_job.result()
    except Exception as e:
        lrclib_error = e
    ref = parse_lrc(data["syncedLyrics"]) if data and data.get("syncedLyrics") else None

    ne = None
    if ne_job:
        try:
            cands = ne_job.result(timeout=NE_MAX_WAIT)
        except concurrent.futures.TimeoutError:
            cands = []
        ne = ne_choose(cands, ref)
        if ne and ne.get("yrc"):
            result = {"yrc": ne["yrc"], "synced": None, "plain": None, "instrumental": False,
                      "shift": ne["shift"], "source": "NetEase (word timing)"}
    if not result and data and (data.get("syncedLyrics") or data.get("instrumental")):
        result = {"synced": data.get("syncedLyrics"), "plain": data.get("plainLyrics"),
                  "instrumental": bool(data.get("instrumental")), "source": "lrclib"}
    if not result and ne and ne.get("lrc"):
        result = {"synced": ne["lrc"], "plain": None, "instrumental": False,
                  "shift": ne["shift"], "source": "NetEase"}
    if not result and data and data.get("plainLyrics"):
        result = {"synced": None, "plain": data["plainLyrics"], "instrumental": False,
                  "source": "lrclib (no timing)"}
    if not result:
        if lrclib_error:
            raise lrclib_error
        return None

    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(result))
    except OSError:
        pass
    return result


def _first_artist(artist):
    return re.split(r"\s*(?:,|;|&|/| x | feat\.?| ft\.?| featuring | and )\s*", artist, flags=re.I)[0]


def _same_song(r, artist, title, length):
    """Is this lrclib entry the same recording? (artist uploads vary a lot:
    'A-Trak', 'A‐Trak & Ferreck Dawn', 'A-Trak; Ferreck Dawn', ...)"""
    want_t, have_t = _norm(title), _norm(r.get("trackName") or "")
    if not have_t or not (want_t == have_t or (min(len(want_t), len(have_t)) >= 3
                                               and (want_t in have_t or have_t in want_t))):
        return False
    want_a = _norm(_first_artist(artist)).replace(" ", "")
    have_a = _norm(r.get("artistName") or "").replace(" ", "")
    if want_a and want_a not in have_a and have_a not in want_a:
        return False
    dur = r.get("duration") or 0
    return not (length and dur and abs(dur - length) > 3)


def _fetch_lrclib(artist, title, album, length):
    """Best lrclib entry, strongly preferring one with synced (timed) lyrics.

    The exact match often turns out to be an upload without timing while other
    uploads of the same song have it, so keep searching until a synced one is found.
    """
    api = "https://lrclib.net/api"
    q = urllib.parse.urlencode
    exact = None
    if artist:
        params = {"artist_name": artist, "track_name": title}
        if album:
            params["album_name"] = album
        if length:
            params["duration"] = round(length)
        exact = _http_json(f"{api}/get?{q(params)}")
        if exact and exact.get("syncedLyrics"):
            return exact

    clean = _clean_title(title)
    searches = []
    if artist:
        searches.append({"artist_name": artist, "track_name": title})
        first = _first_artist(artist)
        searches.append({"q": f"{first} {clean}"})
    searches.append({"track_name": clean})
    candidates = [exact] if exact else []
    for params in searches:
        found = [r for r in (_http_json(f"{api}/search?{q(params)}") or [])
                 if _same_song(r, artist, title, length)]
        synced = [r for r in found if r.get("syncedLyrics")]
        if synced:
            return _pick(synced, length)
        candidates += found
    return _pick(candidates, length) if candidates else None


# ---- NetEase Cloud Music (unofficial API; may stop working at any time) ----
NE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0 Safari/537.36",
    "Referer": "https://music.163.com/",
}
NE_INSTRUMENTAL = ("纯音乐", "此歌曲为没有填词的纯音乐")
NE_TIMEOUT = 3.5          # seconds per NetEase request
NE_MAX_WAIT = 7.0         # never hold up the lyrics longer than this for NetEase
NE_PAUSE = 30 * 60        # if NetEase can't be reached, stop asking for 30 minutes
NE_HIDDEN_PAUSE = 12 * 3600  # if NetEase hides its search results from us, check again in 12 hours
NE_SEARCH_URLS = ("https://music.163.com/api/search/get/web",
                  "https://music.163.com/api/cloudsearch/pc")
_ne_paused_until = 0.0
_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4)


def _netease_safe(artist, title, length):
    try:
        return fetch_netease(artist, title, length)
    except Exception:
        return []  # unofficial API: if it breaks, lrclib is used instead


def _ne_request(url, form=None):
    global _ne_paused_until
    if time.monotonic() < _ne_paused_until:
        raise OSError("NetEase paused after a failed connection")
    body = urllib.parse.urlencode(form).encode() if form else None
    req = urllib.request.Request(url, data=body, headers=NE_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=NE_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError:
        raise                                   # server answered: it's reachable
    except OSError:                             # timeout / blocked / no route
        _ne_paused_until = time.monotonic() + NE_PAUSE
        raise


def _norm(text):
    text = _clean_title(text).lower()
    text = re.sub(r"[^\w\s]", "", text)
    return " ".join(text.split())


def _ne_read_songs(res):
    """Return (songs, problem). Outside China NetEase often sends the search
    results scrambled (a string instead of a list): we treat that as 'hidden'."""
    if not isinstance(res, dict):
        return None, "unexpected reply"
    result = res.get("result")
    if res.get("abroad") or isinstance(result, str):
        return None, "hidden"
    if not isinstance(result, dict):
        return None, f"no results (code {res.get('code')})"
    return result.get("songs") or [], ""


def _ne_search(query):
    """Try each search address. Returns (songs, [(url, problem), ...])."""
    global _ne_paused_until
    report = []
    for url in NE_SEARCH_URLS:
        try:
            res = _ne_request(url, {"s": query, "type": 1, "limit": 15, "offset": 0})
        except (OSError, ValueError) as e:
            report.append((url, f"failed: {getattr(e, 'reason', e)}"))
            continue
        songs, problem = _ne_read_songs(res)
        report.append((url, problem or f"{len(songs)} result(s)"))
        if songs:
            return songs, report
    if report and all(p == "hidden" for _, p in report):
        _ne_paused_until = time.monotonic() + NE_HIDDEN_PAUSE   # don't waste time on every song
    return [], report


def _ne_songs(query):
    return _ne_search(query)[0]


NE_LENGTH_SLACK = 15     # NetEase copies are often a few seconds longer/shorter
NE_MAX_CANDIDATES = 2
NE_MIN_SHIFT = 0.75      # smaller differences are lrclib's hand-timing, not a different intro
# Words that mean "a different recording". Skipped unless your song has them too.
NE_VARIANTS = ("instrumental", "karaoke", "acoustic", "live", "remix", "cover", "piano",
               "orchestra", "philharmonic", "symphon", "sped up", "slowed", "nightcore",
               "8d", "demo", "a cappella", "acapella", "unplugged", "extended", "radio edit")


def _ne_candidates(songs, artist, title, length):
    """Songs with the same title and artist, closest length first: [(song, length diff)]."""
    want_t, want_a = _norm(title), _norm(artist)
    want_raw = f"{title} {artist}".lower()
    out, seen = [], set()
    for song in songs:
        name = _norm(song.get("name", ""))
        artist_list = song.get("artists") or song.get("ar") or []
        artists = [_norm(a.get("name", "")) for a in artist_list]
        raw = (song.get("name", "") + " " + " ".join(a.get("name", "") for a in artist_list)
               + " " + " ".join(song.get("alia") or song.get("alias") or [])).lower()
        dur = (song.get("duration") or song.get("dt") or 0) / 1000
        title_ok = name == want_t or (min(len(name), len(want_t)) >= 3 and (want_t in name or name in want_t))
        artist_ok = not want_a or any(a and (a in want_a or want_a in a) for a in artists)
        if not (title_ok and artist_ok):
            continue
        if any(re.search(r"\b" + re.escape(v), raw) and v not in want_raw for v in NE_VARIANTS):
            continue
        diff = abs(dur - length) if (length and dur) else 0
        if diff > NE_LENGTH_SLACK:
            continue
        key = (name, round(dur))
        if key in seen:
            continue                     # same title & length = same upload again
        seen.add(key)
        out.append((song, diff, 0 if name == want_t else 1))
    out.sort(key=lambda c: (c[1] + c[2] * 2))
    return [(s_, d) for s_, d, _ in out]


def _ne_lyrics(sid):
    """{"yrc": str|None, "lrc": str|None}, "instrumental", or None."""
    line_lrc = None
    for url in (f"https://music.163.com/api/song/lyric/v1?id={sid}&cp=false&lv=-1&kv=-1&tv=-1&rv=-1&yv=-1&ytv=-1&yrv=-1",
                f"https://music.163.com/api/song/lyric?id={sid}&os=pc&lv=-1&kv=-1&tv=-1&yv=-1"):
        try:
            res = _ne_request(url)
        except (OSError, ValueError):
            continue
        if not isinstance(res, dict):
            continue
        yrc = (res["yrc"].get("lyric") or "").strip() if isinstance(res.get("yrc"), dict) else ""
        lrc = (res["lrc"].get("lyric") or "").strip() if isinstance(res.get("lrc"), dict) else ""
        if any(mark in lrc for mark in NE_INSTRUMENTAL):
            return "instrumental"
        if yrc and any(text for _, text, _ in parse_yrc(yrc)):
            return {"yrc": yrc, "lrc": lrc or None}
        if lrc and any(text for _, text, _ in parse_lrc(lrc)):
            line_lrc = line_lrc or lrc
    return {"yrc": None, "lrc": line_lrc} if line_lrc else None


def fetch_netease(artist, title, length):
    """Search NetEase and download lyrics for the best few matches.
    Returns [{"song", "diff", "yrc", "lrc"}, ...] (not yet checked against lrclib)."""
    songs = _ne_songs(f"{_clean_title(title)} {artist}".strip())
    found = []
    for song, diff in _ne_candidates(songs, artist, title, length)[:NE_MAX_CANDIDATES]:
        lyr = _ne_lyrics(song["id"])
        if lyr == "instrumental":
            return []
        if lyr:
            found.append(dict(lyr, song=song, diff=diff))
            if lyr.get("yrc") and diff <= 3:
                break                     # good enough, don't fetch more
    return found


def _line_key(text):
    return re.sub(r"[^\w]", "", text.lower())


def _similarity(a, b):
    """0..1: how alike two line keys are (spelling, 'oh'/'ohh', split lines...)."""
    if a == b:
        return 1.0
    if min(len(a), len(b)) >= 8 and (a.startswith(b) or b.startswith(a)):
        return 0.95                     # one site split the line in two
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def align_offset(lines, ref, diag=None):
    """Compare when the same lines start in two lyric versions.
    Returns (shift to add to `lines`, matched line count); shift is None if they don't agree.
    `diag` (a dict) gets filled with numbers for --check."""
    ref = [(t, _line_key(x)) for t, x, *_ in ref if _line_key(x)]
    mine = [(t, _line_key(x)) for t, x, *_ in lines if _line_key(x)]
    diffs, sims, j = [], [], 0
    for t, k in mine:
        # Before the first match search everything; after it, look a good way ahead
        window = range(j, len(ref)) if not diffs else range(j, min(j + 25, len(ref)))
        best, best_jj = 0.0, None
        for jj in window:
            sim = _similarity(ref[jj][1], k)
            if sim >= 0.85:             # good match: take the nearest one
                best, best_jj = sim, jj
                break
            if sim > best:
                best, best_jj = sim, jj
        sims.append(best)
        if best_jj is not None and best >= 0.75:
            diffs.append(ref[best_jj][0] - t)
            j = best_jj + 1
    if diag is not None:
        diag.update(mine=len(mine), ref=len(ref), matched=len(diffs),
                    first_mine=mine[0][0] if mine else None, first_ref=ref[0][0] if ref else None,
                    avg_sim=(sum(sims) / len(sims)) if sims else 0.0)
    if len(diffs) < max(3, 0.3 * len(mine)):
        return None, len(diffs)
    diffs.sort()
    med = diffs[len(diffs) // 2]
    spread = sorted(abs(d - med) for d in diffs)[len(diffs) // 2]
    if diag is not None:
        diag.update(shift=med, spread=spread)
    if spread > 0.4:
        return None, len(diffs)          # lines don't move together: a different edit
    return med, len(diffs)


def ne_choose(cands, ref, explain=None):
    """Pick a NetEase result whose timing fits your song. `ref` = lrclib synced lines.
    Returns {"yrc", "lrc", "shift", "song", "note"} or None."""
    say = explain or (lambda *_: None)
    fallback = None
    for c in cands:
        lines = parse_yrc(c["yrc"]) if c.get("yrc") else parse_lrc(c["lrc"])
        kind = "word" if c.get("yrc") else "line"
        if ref:
            diag = {}
            shift, n = align_offset(lines, ref, diag)
            c["diag"] = diag
            if shift is not None:
                if abs(shift) < NE_MIN_SHIFT:
                    # NetEase's word timing is the precise one: don't copy lrclib's small error
                    note = f"{n} lines line up with lrclib (within {abs(shift):.1f}s, no shift needed)"
                    shift = 0.0
                else:
                    note = f"{n} lines line up with lrclib after shifting {shift:+.1f}s (different intro)"
                pick = dict(c, shift=round(shift, 3), note=note)
            elif c["diff"] <= 3:
                note = f"length matches (only {n} lines could be compared)"
                pick = dict(c, shift=0.0, note=note)
            else:
                say(c, kind, False, f"lines don't line up with lrclib ({n} compared): a different edit")
                continue
        elif c["diff"] <= 3:
            note = "length matches"
            pick = dict(c, shift=0.0, note=note)
        else:
            say(c, kind, False, "length differs and lrclib has no timing to compare against")
            continue
        say(c, kind, True, note)
        if pick.get("yrc"):
            return pick
        fallback = fallback or pick
    return fallback


def _fmt_time(sec):
    sec = int(round(sec or 0))
    return f"{sec // 60}:{sec % 60:02d}"


def check_song(artist, title, length=0):
    """Print what each lyrics source has for a song (for `lyrics-popup --check`)."""
    global _ne_paused_until
    _ne_paused_until = 0.0        # always really try NetEase here
    print(f"Song:     {artist} - {title}" + (f"  ({_fmt_time(length)})" if length else ""))
    sec, desc = detect_audio_latency()
    print(f"Output:   {desc}: " + (f"sound reaches you ~{sec:.2f}s after the player says"
                                    if sec is not None else "delay unknown"))
    print()

    # --- NetEase
    ne_word, ne_line = False, False
    t0 = time.monotonic()
    query = f"{_clean_title(title)} {artist}".strip()
    songs, report = _ne_search(query)
    answered = [p for _, p in report if not p.startswith("failed")]
    if not answered:
        print(f"NetEase:  NOT reachable ✗  ({report[-1][1] if report else 'no reply'})")
        print("          It's probably blocked or very slow from your connection, so the app")
        print("          skips it. You can untick right-click > Timing > Use NetEase word timing.")
        songs = None
    else:
        print(f"NetEase:  reachable ✓  ({time.monotonic() - t0:.1f}s)")
        for url, problem in report:
            name = url.rsplit("/api/", 1)[1]
            print(f"          search /{name}: " + ("results hidden ✗" if problem == "hidden" else problem))
        if not songs and all(p == "hidden" for p in answered):
            print("          NetEase hides its search results from your location (it does this")
            print("          outside China), so word-by-word timing from NetEase isn't available")
            print("          to you. The app notices this and skips NetEase for 12 hours at a time.")
            print("          You can untick right-click > Timing > Use NetEase word timing.")
            songs = None
    # lrclib first: NetEase results are checked against its timing
    lr_synced, data, lr_error = False, None, None
    try:
        data = _fetch_lrclib(artist, title, "", length)
    except OSError as e:
        lr_error = getattr(e, "reason", e)
    ref = parse_lrc(data["syncedLyrics"]) if data and data.get("syncedLyrics") else None

    if songs is not None:
        cands = _ne_candidates(songs, artist, title, length)
        print(f"          {len(songs)} result(s), {len(cands)} with the right title, artist and about the right length")
        if not cands:
            for cand in songs[:5]:
                names = ", ".join(a.get("name", "") for a in (cand.get("artists") or cand.get("ar") or []))
                dur = (cand.get("duration") or cand.get("dt") or 0) / 1000
                print(f"            - {cand.get('name')} by {names} ({_fmt_time(dur)})")
        got = []
        for song, diff in cands[:NE_MAX_CANDIDATES + 1]:
            lyr = _ne_lyrics(song["id"])
            names = ", ".join(a.get("name", "") for a in (song.get("artists") or song.get("ar") or []))
            dur = (song.get("duration") or song.get("dt") or 0) / 1000
            print(f"          - {song.get('name')} by {names} ({_fmt_time(dur)}, {diff:.0f}s off)  "
                  f"https://music.163.com/#/song?id={song['id']}")
            if lyr == "instrumental":
                print("              marked instrumental")
            elif not lyr:
                print("              no lyrics (or the lyrics request was blocked)")
            else:
                print("              timing: " + ("word-by-word ✓" if lyr.get("yrc") else "lines only"))
                got.append(dict(lyr, song=song, diff=diff))

        def explain(c, kind, ok, note):
            print(f"              {'✓ use' if ok else '✗ skip'} {c['song'].get('name')} "
                  f"({_fmt_time((c['song'].get('duration') or c['song'].get('dt') or 0) / 1000)}, "
                  f"{kind} timing): {note}")
            d = c.get("diag")
            if d:
                extra = ""
                if "spread" in d:
                    extra = f", lines {d['shift']:+.1f}s apart give or take {d['spread']:.1f}s"
                print(f"                (NetEase {d['mine']} lines from {_fmt_time(d['first_mine'] or 0)}, "
                      f"lrclib {d['ref']} lines from {_fmt_time(d['first_ref'] or 0)}, "
                      f"{d['matched']} matched, text similarity {d['avg_sim']:.0%}{extra})")
        if got:
            print("          checking timing against lrclib:")
        chosen = ne_choose(got, ref, explain)
        ne_word = bool(chosen and chosen.get("yrc"))
        ne_line = bool(chosen and chosen.get("lrc"))
        if ne_word:
            cfg = load_config()
            audio = (sec or 0.0) if cfg.get("auto_latency", True) else 0.0
            fine = cfg.get("word_adjust", 0.0)
            shift = chosen.get("shift") or 0.0
            total = audio + fine + shift
            print(f"          words will show {total:.2f}s after the player's position "
                  f"(audio delay {audio:.2f}s + fine-tune {fine:+.2f}s + version shift {shift:+.2f}s)")
    print()

    # --- lrclib
    if lr_error:
        print(f"lrclib:   NOT reachable ✗  ({lr_error})")
    elif not data:
        print("lrclib:   nothing found")
    else:
        lr_synced = bool(data.get("syncedLyrics"))
        kind = "synced (line timing) ✓" if lr_synced else (
            "instrumental" if data.get("instrumental") else "plain text only (no timing)")
        print(f"lrclib:   {kind}")
        print(f"          {data.get('trackName')} by {data.get('artistName')} "
              f"({_fmt_time(data.get('duration'))})  https://lrclib.net/api/get/{data.get('id')}")
    print()

    if ne_word:
        use = "NetEase word-by-word timing (best)"
    elif lr_synced:
        use = "lrclib line timing (words are estimated)"
    elif ne_line:
        use = "NetEase line timing (words are estimated)"
    else:
        use = "no timed lyrics: plain text or 'No lyrics found'"
    print(f"=> The app will use: {use}")


TIMESTAMP = re.compile(r"\[(\d+):(\d+(?:[.:]\d+)?)\]")
WORD_STAMP = re.compile(r"<(\d+):(\d+(?:[.:]\d+)?)>")


# Credit lines NetEase puts at the top ("作词 : ...", "Composer: ...")
CREDIT = re.compile(r"^\s*(作词|作曲|编曲|制作人|制作|混音|母带|录音|和声|吉他|贝斯|鼓|弦乐|监制|出品|发行|OP|SP|"
                    r"lyricist|lyrics by|written by|composer|composed by|producer|produced by|"
                    r"arranger|arranged by|mixed by|mastered by|recorded by)\s*[:：]", re.I)
YRC_LINE = re.compile(r"^\[(\d+),(\d+)\](.*)$")
YRC_WORD = re.compile(r"\((\d+),(\d+),-?\d+\)")


def _is_cjk(ch):
    return ord(ch) > 0x2E80


def parse_yrc(text):
    """NetEase word-by-word lyrics -> [(line start, text, [word start, ...]), ...]

    Format: [lineStart,lineDur](wordStart,wordDur,0)Word (wordStart,wordDur,0)word ...
    (all in milliseconds). Pieces of one word (syllables) are joined back together.
    """
    entries = []  # (start, end, text, times)
    for raw in text.splitlines():
        m = YRC_LINE.match(raw.strip())
        if not m:
            continue  # JSON credit lines etc.
        start, dur = int(m.group(1)) / 1000, int(m.group(2)) / 1000
        parts = YRC_WORD.split(m.group(3))   # [before, start, dur, text, start, dur, text, ...]
        words, times, cur, cur_t = [], [], "", 0.0
        sung_until = 0.0               # when the last word actually finishes
        for k in range(1, len(parts) - 2, 3):
            t0, d, piece = int(parts[k]) / 1000, int(parts[k + 1]) / 1000, parts[k + 2]
            if t0 < start - 1.0 and t0 <= dur + 1.0:
                t0 += start            # some lyrics give word times relative to their line
            if piece.strip():
                sung_until = max(sung_until, t0 + d)
            n = max(1, len(piece))
            for i, ch in enumerate(piece):
                if ch.isspace():
                    if cur:
                        words.append(cur)
                        times.append(cur_t)
                        cur = ""
                    continue
                if not cur:
                    cur_t = t0 + d * i / n
                cur += ch
            if cur and any(_is_cjk(c) for c in cur):   # CJK: each piece is its own word
                words.append(cur)
                times.append(cur_t)
                cur = ""
        if cur:
            words.append(cur)
            times.append(cur_t)
        line = " ".join(words)
        if not words or CREDIT.match(line):
            continue
        # the line's own duration can run on well past the singing; trust the words
        end = sung_until if start < sung_until <= start + dur + 1.0 else start + dur
        entries.append((start, end, line, times))

    entries.sort(key=lambda e: e[0])
    out = []
    for k, (start, end, line, times) in enumerate(entries):
        out.append((start, line, times))
        nxt = entries[k + 1][0] if k + 1 < len(entries) else end + 10
        if nxt - (end + HOLD_SECONDS) > NO_FLICKER:
            out.append((end + HOLD_SECONDS, "", None))   # singing stopped: clear the line
    return out


def _secs(m, s):
    return int(m) * 60 + float(s.replace(":", "."))


def parse_lrc(text):
    """'[01:23.45] line' -> sorted [(83.45, 'line', word_times|None), ...]

    Also understands enhanced LRC ('[00:12.00] <00:12.00> Can't <00:12.40> stop')
    where every word has its own time.
    """
    lines = []
    for raw in text.splitlines():
        stamps = TIMESTAMP.findall(raw)
        if not stamps:
            continue
        body = TIMESTAMP.sub("", raw)
        word_times = None
        if WORD_STAMP.search(body):
            parts = WORD_STAMP.split(body)   # [text, m, s, text, m, s, text, ...]
            word_times, words = [], parts[0].split()
            word_times += [None] * len(words)
            for k in range(1, len(parts), 3):
                t = _secs(parts[k], parts[k + 1])
                chunk = parts[k + 2].split()
                for j, _ in enumerate(chunk):
                    word_times.append(t + j * 0.08)
                words += chunk
            lyric = " ".join(words)
        else:
            lyric = body.strip()
        if CREDIT.match(lyric):
            lyric = ""
        for m, s in stamps:
            lines.append((_secs(m, s), lyric, word_times))
    lines.sort(key=lambda x: x[0])
    return lines


# --------------------------------------------------------------------------
# Audio output delay
# --------------------------------------------------------------------------
BT_EXTRA = 0.15        # Bluetooth headsets buffer audio that the system can't always see
LATENCY_CHECK_SECONDS = 5


def _pactl(*args):
    return subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=3).stdout


def _parse_sinks_text(text):
    """Parse `pactl list sinks` (text output) into dicts like the JSON output."""
    sinks, cur, in_props = [], None, False
    for raw in text.splitlines():
        line = raw.strip()
        if raw.startswith("Sink #"):
            cur = {"name": "", "description": "", "state": "", "latency": {}, "properties": {}}
            sinks.append(cur)
            in_props = False
            continue
        if cur is None or not line:
            continue
        if line.startswith("Properties:"):
            in_props = True
            continue
        if in_props and " = " in line:
            k, v = line.split(" = ", 1)
            cur["properties"][k.strip()] = v.strip().strip('"')
            continue
        if raw.startswith("\t") and not raw.startswith("\t\t"):
            in_props = False
        if line.startswith("Name:"):
            cur["name"] = line.split(":", 1)[1].strip()
        elif line.startswith("Description:"):
            cur["description"] = line.split(":", 1)[1].strip()
        elif line.startswith("State:"):
            cur["state"] = line.split(":", 1)[1].strip()
        elif line.startswith("Latency:"):
            m = re.match(r"Latency:\s*(\d+)\s*usec(?:,\s*configured\s*(\d+)\s*usec)?", line)
            if m:
                cur["latency"] = {"actual": int(m.group(1)), "configured": int(m.group(2) or 0)}
    return sinks


def _list_sinks():
    try:
        out = _pactl("-f", "json", "list", "sinks")
        sinks = json.loads(out)
        if isinstance(sinks, list):
            return sinks
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    try:
        return _parse_sinks_text(_pactl("list", "sinks"))
    except (OSError, subprocess.TimeoutExpired):
        return []


def pick_output(sinks, default_name):
    """The device you're hearing: the default output, else one that's playing."""
    for sk in sinks:
        if sk.get("name") == default_name:
            return sk
    running = [sk for sk in sinks if str(sk.get("state", "")).upper() == "RUNNING"]
    return (running or sinks or [None])[0]


def output_delay(sink):
    """Seconds between the player and your ears for this output, and a description."""
    if not sink:
        return None, "no audio output found"
    props = sink.get("properties") or {}
    lat = sink.get("latency") or {}
    actual, configured = (lat.get("actual") or 0) / 1e6, (lat.get("configured") or 0) / 1e6
    # "configured" is often just a requested buffer size, so only lean on it a little
    reported = actual if actual > 0 else min(configured, 0.1)
    name = sink.get("name", "")
    desc = sink.get("description") or props.get("device.description") or name
    bluetooth = name.startswith("bluez") or props.get("device.api") == "bluez5" or props.get("device.bus") == "bluetooth"
    delay = reported
    if bluetooth:
        delay = max(delay, 0.0) + (BT_EXTRA if reported < 0.1 else 0.0)
        desc = f"{desc} (Bluetooth)"
    return round(clamp(delay, 0.0, 0.8), 3), desc


def detect_audio_latency():
    """(seconds, description) for the current output; (None, reason) if unknown."""
    try:
        default = _pactl("get-default-sink").strip()
    except FileNotFoundError:
        return None, "pactl not found (install libpulse)"
    except (OSError, subprocess.TimeoutExpired):
        default = ""
    return output_delay(pick_output(_list_sinks(), default))


# --------------------------------------------------------------------------
# Start on login (autostart entry)
# --------------------------------------------------------------------------
AUTOSTART_FILE = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "autostart" / f"{APP}.desktop"


def autostart_enabled():
    try:
        text = AUTOSTART_FILE.read_text()
    except OSError:
        return False
    return not re.search(r"^\s*(Hidden\s*=\s*true|X-GNOME-Autostart-enabled\s*=\s*false)", text, re.M | re.I)


def set_autostart(on):
    """Create or remove ~/.config/autostart/lyrics-popup.desktop."""
    if not on:
        try:
            AUTOSTART_FILE.unlink()
        except FileNotFoundError:
            pass
        return
    launcher = shutil.which("lyrics-popup") or f"{sys.executable} {Path(__file__).resolve()}"
    AUTOSTART_FILE.parent.mkdir(parents=True, exist_ok=True)
    AUTOSTART_FILE.write_text(
        "[Desktop Entry]\nType=Application\nName=Lyrics Popup\n"
        "Comment=Floating kinetic lyrics for whatever is playing\n"
        f"Exec={launcher}\nIcon=audio-x-generic\nTerminal=false\nX-GNOME-Autostart-enabled=true\n")


# --------------------------------------------------------------------------
# Self-update (the app lives in a git clone of its repo; updating = git pull)
# --------------------------------------------------------------------------
def _git(*args, timeout=30):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="true", SSH_ASKPASS="true")
    return subprocess.run(["git", "-C", str(REPO_DIR), *args], capture_output=True,
                          text=True, timeout=timeout, env=env)


def is_git_install():
    return (REPO_DIR / ".git").exists()


def current_version():
    try:
        r = _git("log", "-1", "--format=%h (%cs)", timeout=5)
        return r.stdout.strip() if r.returncode == 0 else "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def check_for_update():
    """Return (number of new commits, error message)."""
    if not is_git_install():
        return 0, "Not installed from git. Reinstall with install.sh to get updates."
    try:
        r = _git("fetch", "--quiet")
        if r.returncode:
            return 0, "Couldn't reach GitHub: " + (r.stderr.strip().splitlines() or ["unknown error"])[-1]
        r = _git("rev-list", "--count", "HEAD..@{u}")
        if r.returncode:
            return 0, "This copy isn't tracking a GitHub branch."
        return int(r.stdout.strip() or 0), ""
    except FileNotFoundError:
        return 0, "git is not installed."
    except subprocess.TimeoutExpired:
        return 0, "Timed out talking to GitHub."


def apply_update():
    """git pull. Return (ok, message)."""
    try:
        r = _git("pull", "--ff-only", "--quiet", timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    if r.returncode:
        err = (r.stderr.strip().splitlines() or ["unknown error"])[-1]
        return False, f"Update failed: {err}"
    return True, "Updated to " + current_version()


def restart_app():
    script = str(Path(__file__).resolve())
    os.execv(sys.executable, [sys.executable, script, *sys.argv[1:]])


SOURCE_LABELS = {
    "NetEase (word timing)": "NetEase · word timing",
    "NetEase": "NetEase · line timing",
    "lrclib": "lrclib · line timing",
    "lrclib (no timing)": "lrclib · no timing",
}


# --------------------------------------------------------------------------
# Kinetic typography
# --------------------------------------------------------------------------
STOP_WORDS = set("""
a an the and or but nor so yet to of in on at for with by from up into onto off
is am are was were be been being it its it's i i'm i'll i've i'd me my mine we us
our you you're your yours he him his she her they them their this that these those
do did does don't can't won't not no oh ooh yeah yea na la da uh ah hey just like
as if than then there here when what who all got get let let's
""".split())

PALETTE = ["#ff5d73", "#7dd3fc", "#fbbf24", "#a78bfa", "#34d399", "#fb923c", "#f472b6", "#60a5fa"]

FONT_CHOICES = {
    "sans": ["Inter", "Noto Sans", "Fira Sans", "Cantarell", "DejaVu Sans"],
    "serif": ["Noto Serif Display", "Noto Serif", "Crimson Text", "DejaVu Serif"],
    "display": ["Anton", "Bebas Neue", "Oswald", "Archivo Black", "Noto Sans"],
}

GAP_SECONDS = 7.0       # a line stays up at most this long after its last word
HOLD_SECONDS = 1.0      # when the singing stops, hide the line this long after the last word
NO_FLICKER = 0.6        # ...unless the next line is about to start anyway
EXIT_SECONDS = 0.3      # fade-out time before the next line


def clamp(v, lo=0.0, hi=1.0):
    return max(lo, min(hi, v))


def ease_out(t):
    return 1 - (1 - t) ** 3


def ease_back(t):
    c = 1.9
    return 1 + (c + 1) * (t - 1) ** 3 + c * (t - 1) ** 2


def pick_family(kind):
    available = set(QFontDatabase.families())
    for fam in FONT_CHOICES[kind]:
        if fam in available:
            return fam
    return QApplication.font().family()


def split_words(text):
    words = text.split()
    # CJK/Thai etc. with no spaces: chop into small chunks so it still animates
    if len(words) == 1 and len(text) > 6 and any(ord(c) > 0x2E80 for c in text):
        words = [text[i:i + 3] for i in range(0, len(text), 3)]
    return words


def syllables(word):
    """Rough syllable count, used to guess how long each word takes to sing."""
    if any(_is_cjk(c) for c in word):
        return sum(1 for c in word if _is_cjk(c)) or 1
    w = re.sub(r"[^a-z]", "", word.lower())
    if not w:
        return 1
    n = len(re.findall(r"[aeiouy]+", w))
    if n > 1 and w.endswith("e") and not w.endswith(("le", "ee", "ye", "ie")):
        n -= 1                      # silent e: "time", "love"
    if n > 1 and w.endswith("ed") and not w.endswith(("ted", "ded")):
        n -= 1                      # "walked", "played"
    if n > 1 and w.endswith("es") and not w.endswith(("ses", "zes", "ches", "shes", "ges", "ces", "xes")):
        n -= 1                      # "times", "eyes"
    return max(1, n)


def word_weight(word, i, n, rnd):
    core = re.sub(r"[^\w']", "", word).lower()
    w = 1.0
    if core in STOP_WORDS or len(core) <= 2:
        w = 0.6
    elif len(core) >= 7:
        w = 1.55
    elif len(core) >= 5:
        w = 1.2
    if i == n - 1 and w >= 1.0:
        w *= 1.2                      # land on the last word
    if (word.isupper() and len(core) > 1) or word.endswith("!"):
        w *= 1.4                      # SHOUTED words
    return w * rnd.uniform(0.88, 1.15)


class Line:
    """One lyric line, pre-planned: words, sizes, reveal times, motion style."""

    def __init__(self, text, start, next_start, seed, intro=False, word_times=None, whole=False,
                 end_marked=False):
        self.text = text
        self.start = start
        self.intro = intro
        rnd = random.Random(seed)
        self.seed = seed
        words = split_words(text)
        n = len(words)
        self.words = [(w, word_weight(w, i, n, rnd)) for i, w in enumerate(words)]

        dur = max(0.4, next_start - start)
        if word_times and len(word_times) == n and not all(
                t is None or start - 1.0 <= t <= next_start + 2.0 for t in word_times):
            word_times = None          # times that don't fit this line: estimate instead
        self.exact = bool(word_times and len(word_times) == n)
        if self.exact:
            # Every word has its own timestamp
            self.reveals = [start if t is None else t for t in word_times]
        elif whole or intro:
            # Whole line at once (a quick ripple so it still animates)
            self.reveals = [start + i * 0.05 for i in range(n)]
        else:
            # Only the line start is known, so estimate: a line is normally sung
            # across most of the gap to the next line. If that gap is long (a break
            # follows), assume a relaxed singing pace instead.
            span = max(0.25, min(dur * 0.85, n * 0.6 + 0.3))
            lens = [syllables(w) + 0.5 for w in words]   # by syllables, plus a little gap
            total = sum(lens)
            acc, self.reveals = 0, []
            for ln in lens:
                self.reveals.append(start + span * acc / total)
                acc += ln
        last = self.reveals[-1] if self.reveals else start
        if self.exact or intro or whole or end_marked:
            # the lyrics say when the singing ends (word timing, or an empty line after it)
            self.end = min(next_start, last + GAP_SECONDS)
        else:
            # guess when the last word finishes, then hide shortly after
            sung = max(0.6, syllables(words[-1]) * 0.35) if words else 0.6   # err on the long side
            end = last + sung + HOLD_SECONDS
            self.end = next_start if next_start - end < NO_FLICKER else min(next_start, end)
        self.exit_start = max(last + 0.25, self.end - EXIT_SECONDS)

        # Fast lines get punchy motion, slow lines get calm motion
        wps = n / max(0.6, min(dur, 8))
        if intro:
            self.mode = "fade"
        elif wps >= 2.4:
            self.mode = "pop"
        elif wps <= 1.3:
            self.mode = "fade"
        else:
            self.mode = rnd.choice(["slide", "pop", "fade"])
        styles = {"pop": ["block", "block", "center"],
                  "slide": ["cascade", "block", "center"],
                  "fade": ["center", "cascade"]}[self.mode]
        self.style = styles[seed % len(styles)]
        self.family_kind = {"pop": "display", "slide": "sans", "fade": "serif"}[self.mode]
        if intro:
            self.family_kind, self.style = "sans", "center"
        self.flip = rnd.random() < 0.5
        self.tilts = [rnd.uniform(-14, 14) for _ in words]
        heavy = max(range(n), key=lambda i: self.words[i][1]) if n else -1
        self.hero = heavy if n >= 3 and self.words[heavy][1] > 1.15 else -1
        # Angles: flat, whole line tilted, rows zig-zagging, or the big word
        # turned sideways up the edge. Calm lines get gentler angles.
        big = 1.0 if self.mode == "pop" else 0.75 if self.mode == "slide" else 0.5
        if intro:
            self.angle_style, self.angle = "tilt", rnd.choice([-1, 1]) * rnd.uniform(3, 6)
        else:
            options = [("flat", 4), ("tilt", 3), ("zigzag", 2 if n >= 2 else 0),
                       ("sideways", 3 if n >= 3 and self.hero >= 0 else 0)]
            names, weights = zip(*[o for o in options if o[1] > 0])
            self.angle_style = rnd.choices(names, weights)[0]
            self.angle = rnd.choice([-1, 1]) * rnd.uniform(5, 14) * big
        self.row_angles = [rnd.choice([-1, 1]) * rnd.uniform(4, 11) * big for _ in range(6)]
        if rnd.random() < 0.7:  # zig-zag: alternate directions row to row
            sign = 1 if self.row_angles[0] > 0 else -1
            self.row_angles = [abs(a) * sign * (-1) ** k for k, a in enumerate(self.row_angles)]
        # Sometimes give individual words a slight angle (and a little bob up or
        # down) so lines don't always read perfectly flat left to right
        self.word_tilts = [0.0] * n
        self.word_bob = [0.0] * n
        if not intro and n >= 2 and rnd.random() < 0.55:
            for i in range(n):
                if rnd.random() < 0.7:
                    self.word_tilts[i] = rnd.choice([-1, 1]) * rnd.uniform(2.5, 8.0)
                    self.word_bob[i] = rnd.uniform(-0.07, 0.07)
        self._layout_key = None
        self.placed = []

    def _measure(self, fonts):
        family = fonts.family(self.family_kind)
        m = []  # per word: font, width, ascent, descent (at base size)
        for text, wt in self.words:
            weight = (QFont.Weight.Black if wt >= 1.15 else
                      QFont.Weight.Bold if wt >= 0.9 else QFont.Weight.Light)
            if self.family_kind == "display":
                weight = QFont.Weight.Normal if wt < 0.9 else QFont.Weight.Black
            f = fonts.get(family, int(100 * wt), weight)
            fm = QFontMetricsF(f)
            m.append((f, fm.horizontalAdvance(text), fm.ascent(), fm.descent()))
        return m

    def layout(self, W, H, fonts):
        """Place words inside a W x H box (centres + rotation). Cached per size."""
        if self._layout_key == (W, H):
            return self.placed
        self._layout_key = (W, H)
        if not self.words:
            self.placed = []
            return []
        m = self._measure(fonts)
        all_idx = list(range(len(self.words)))
        style = self.angle_style

        if style == "sideways":
            # hero word runs up (or down) one side, the rest fills the remaining space
            h = self.hero
            f, w, asc, desc = m[h]
            sv = min(H * 0.96 / w, W * 0.32 / (asc + desc))
            strip = (asc + desc) * sv
            gap = strip * 0.12
            rest = [i for i in all_idx if i != h]
            RW = max(10, W - strip - gap)
            placed = self._place_rows(rest, m, RW, H)
            on_left = self.flip
            if on_left:
                for d in placed:
                    d["cx"] += strip + gap
            sx = strip / 2 if on_left else W - strip / 2
            placed.append(self._item(h, m, sv, sx, H / 2, -90 if on_left else 90, row=-1))
        elif style == "tilt":
            a = math.radians(abs(self.angle))
            c, s_ = math.cos(a), math.sin(a)
            k = min(W / (W * c + H * s_), H / (W * s_ + H * c))
            iw, ih = W * k, H * k
            placed = self._place_rows(all_idx, m, iw, ih)
            for d in placed:
                d["cx"] += (W - iw) / 2
                d["cy"] += (H - ih) / 2
            self._rotate(placed, W / 2, H / 2, self.angle)
        elif style == "zigzag":
            k = 0.86  # leave room for the rotated rows
            placed = self._place_rows(all_idx, m, W * k, H * k)
            rows = {}
            for d in placed:
                d["cx"] += W * (1 - k) / 2
                d["cy"] += H * (1 - k) / 2
                rows.setdefault(d["row"], []).append(d)
            for r, items in rows.items():
                left = min(d["cx"] - d["w"] * d["s"] / 2 for d in items)
                right = max(d["cx"] + d["w"] * d["s"] / 2 for d in items)
                cy = sum(d["cy"] for d in items) / len(items)
                self._rotate(items, (left + right) / 2, cy, self.row_angles[r % len(self.row_angles)])
        else:
            placed = self._place_rows(all_idx, m, W, H)

        for d in placed:
            i = d["i"]
            if d["row"] != -1 and self.word_tilts[i]:       # not the sideways word
                d["rot"] += self.word_tilts[i]
                d["cy"] += self.word_bob[i] * (d["asc"] + d["desc"]) * d["s"]
        self.placed = placed
        return placed

    def _item(self, i, m, s, cx, cy, rot, row):
        f, w, asc, desc = m[i]
        return {"i": i, "font": f, "text": self.words[i][0], "s": s,
                "w": w, "asc": asc, "desc": desc, "cx": cx, "cy": cy, "rot": rot, "row": row}

    @staticmethod
    def _rotate(items, ox, oy, deg):
        a = math.radians(deg)
        c, s = math.cos(a), math.sin(a)
        for d in items:
            x, y = d["cx"] - ox, d["cy"] - oy
            d["cx"], d["cy"] = ox + x * c - y * s, oy + x * s + y * c
            d["rot"] += deg

    def _place_rows(self, idxs, m, W, H):
        """Flat row layout of the given words inside a W x H box."""
        n = len(idxs)
        if not n:
            return []
        rows_n = int(clamp(round(math.sqrt(n) * 1.15 * (H / W) * 1.7), 1, min(n, 5)))
        lens = [m[i][1] for i in idxs]
        target = sum(lens) / rows_n
        rows, acc = [[]], 0.0
        for k, i in enumerate(idxs):
            if rows[-1] and len(rows) < rows_n and acc + lens[k] / 2 > target * len(rows):
                rows.append([])
            rows[-1].append(i)
            acc += lens[k]

        space = 26
        row_w = [sum(m[i][1] for i in r) + space * (len(r) - 1) for r in rows]
        row_asc = [max(m[i][2] for i in r) for r in rows]
        row_h = [max(m[i][2] for i in r) + max(m[i][3] for i in r) for r in rows]
        gap = 0.06

        if self.style == "block":
            # Every row stretched to the full width (poster look)
            scales = [min(W / rw, H * 0.5 / rh) for rw, rh in zip(row_w, row_h)]
        else:
            s = min(W / max(row_w), H * 0.55 / max(row_h))
            scales = [s] * len(rows)
        total = sum(rh * s * (1 + gap) for rh, s in zip(row_h, scales))
        if total > H:
            k = H / total
            scales = [s * k for s in scales]
            total = H

        placed = []
        y = (H - total) / 2
        R = len(rows)
        for r, (ids, s) in enumerate(zip(rows, scales)):
            width = row_w[r] * s
            if self.style in ("center", "block"):
                x = (W - width) / 2
            else:  # cascade: staircase across the box
                frac = r / (R - 1) if R > 1 else 0.5
                x = (W - width) * (1 - frac if self.flip else frac)
            baseline = y + row_asc[r] * s
            for i in ids:
                f, w, asc, desc = m[i]
                placed.append(self._item(i, m, s, x + w * s / 2, baseline - (asc - desc) * s / 2, 0.0, r))
                x += (w + space) * s
            y += row_h[r] * s * (1 + gap)
        return placed


class FontCache:
    def __init__(self):
        self._fam = {}
        self._fonts = {}

    def family(self, kind):
        if kind not in self._fam:
            self._fam[kind] = pick_family(kind)
        return self._fam[kind]

    def get(self, family, px, weight):
        key = (family, px, weight)
        if key not in self._fonts:
            f = QFont(family)
            f.setPixelSize(max(4, px))
            f.setWeight(weight)
            f.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
            self._fonts[key] = f
        return self._fonts[key]


# --------------------------------------------------------------------------
# Window
# --------------------------------------------------------------------------
class Bridge(QObject):
    player_state = pyqtSignal(object)
    lyrics_ready = pyqtSignal(str, object, str)   # key, result, error
    update_checked = pyqtSignal(int, str, bool)    # new commits, error, manual?
    update_applied = pyqtSignal(bool, str)         # ok, message


class LyricsWindow(QWidget):
    def __init__(self, cfg, player=None, poll=True):
        super().__init__()
        self.cfg = cfg
        self.player = player
        self.state = None
        self.track = None
        self.lines = []          # [Line] (only lines with text)
        self._parsed = None
        self.word_timed = False
        self.audio_latency = 0.0     # seconds until the sound actually reaches you
        self.audio_output = "measuring…"
        self.lyrics_source = ""
        self.card = None
        self.card_t0 = 0.0
        self.starts = []
        self.intro = None
        self.message = "Waiting for music…"
        self.accent = QColor(PALETTE[1])
        self.fonts = FontCache()
        self.fixed_pos = None    # for screenshots/tests

        self.setWindowTitle("Lyrics")
        self._apply_flags()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMinimumSize(280, 160)
        self._fullscreen = False
        self._normal_geom = None
        self._last_mouse = time.monotonic()
        self._cursor_hidden = False
        self.resize(cfg["w"], cfg["h"])
        if cfg["x"] is not None:
            self.move(cfg["x"], cfg["y"])

        self._build_plain_view()

        self.bridge = Bridge()
        self.bridge.player_state.connect(self.on_player_state)
        self.bridge.lyrics_ready.connect(self.on_lyrics)
        self.bridge.update_checked.connect(self.on_update_checked)
        self.bridge.update_applied.connect(self.on_update_applied)
        if poll:
            threading.Thread(target=self._poll_loop, daemon=True).start()
            threading.Thread(target=self._latency_loop, daemon=True).start()

        self.tick = QTimer(self, interval=16, timeout=self.update)
        self.tick.start()

        self.setMouseTracking(True)
        self._drag = None        # manual resize fallback: (edges, start global pos, start geometry)
        self._hover_grip = False
        self._ctrl_alpha = 0.0       # media buttons fade
        self.ctrl_buttons = {}       # name -> (centre QPointF, radius)

        # updates
        self.updates_waiting = 0
        self.toast = None            # (text, until monotonic time)
        self.banner_rect = None      # clickable "update available" bar
        self.updating = False
        self.update_timer = QTimer(self, interval=UPDATE_CHECK_HOURS * 3600 * 1000,
                                   timeout=lambda: self.start_update_check(manual=False))
        if poll and cfg.get("auto_update_check", True) and is_git_install():
            QTimer.singleShot(8000, lambda: self.start_update_check(manual=False))
            self.update_timer.start()

    # ---------- plain (unsynced) lyrics ----------
    # No timing available: show the lyrics as a big, readable column that
    # scrolls along with the song's progress. Scroll wheel moves it by hand.
    def _build_plain_view(self):
        self.plain_text = []          # lyric lines ("" = paragraph break)
        self._plain_rows = []         # wrapped rows: (text, y)
        self._plain_key = None
        self._plain_scroll = 0.0
        self._plain_manual_until = 0.0

    def _plain_layout(self, W):
        px = int(clamp(W / 24, 15, 30))
        key = (W, px, len(self.plain_text))
        if key == self._plain_key:
            return px
        self._plain_key = key
        font = self.fonts.get(self.fonts.family("sans"), px, QFont.Weight.DemiBold)
        fm = QFontMetricsF(font)
        rows, y, lh = [], 0.0, px * 1.45
        for line in self.plain_text:
            if not line.strip():
                y += lh * 0.6
                continue
            cur = ""
            for word in line.split():
                test = f"{cur} {word}".strip()
                if cur and fm.horizontalAdvance(test) > W:
                    rows.append((cur, y))
                    y += lh
                    cur = word
                else:
                    cur = test
            if cur:
                rows.append((cur, y))
                y += lh
        self._plain_rows = rows
        self._plain_height = y
        return px

    def _draw_plain(self, p, box):
        px = self._plain_layout(int(box.width()))
        font = self.fonts.get(self.fonts.family("sans"), px, QFont.Weight.DemiBold)
        total = self._plain_height
        focus_y = box.height() * 0.42
        st = self.state
        if time.monotonic() > self._plain_manual_until and st and st["length"]:
            # follow the song: skip a short intro/outro, scroll through the rest
            pos = self.current_position()
            prog = clamp((pos - st["length"] * 0.06) / (st["length"] * 0.86))
            target = prog * total - focus_y
            self._plain_scroll += (target - self._plain_scroll) * 0.06
        self._plain_scroll = clamp(self._plain_scroll, -focus_y, max(-focus_y, total - focus_y))
        p.save()
        p.setClipRect(box)
        p.setFont(font)
        fm = QFontMetricsF(font)
        for text, y in self._plain_rows:
            sy = box.y() + y - self._plain_scroll
            if sy < box.y() - px * 2 or sy > box.bottom() + px:
                continue
            dist = abs((y - self._plain_scroll) - focus_y) / max(1.0, box.height() * 0.55)
            p.setOpacity(clamp(1 - dist * 0.8, 0.12, 1))
            x = box.x() + (box.width() - fm.horizontalAdvance(text)) / 2
            base = QPointF(x, sy + fm.ascent())
            p.setPen(QColor(0, 0, 0, 150))
            p.drawText(base + QPointF(0, 1.5), text)
            p.setPen(QColor(255, 255, 255))
            p.drawText(base, text)
        p.restore()

    # ---------- content ----------
    def show_message(self, text):
        self.lines, self.starts, self.message = [], [], text
        self.plain_text = []
        self.intro = None        # never leave the previous song's title card up
        self.card = None

    def show_card(self, note):
        """Big animated title + artist for the current song, with a small note
        underneath ("Looking for lyrics…", "No lyrics found", ...)."""
        st = self.state
        keep = self.card if (self.card and st and self.card.text == st["title"]) else None
        self.show_message(note)
        if not st or not st["title"]:
            return
        if keep:
            self.card = keep             # same song: don't restart the animation
            return
        card = Line(st["title"], 0.0, 1e6, seed=int(self.track[:6], 16) if self.track else 1, intro=True)
        card.end = card.exit_start = float("inf")
        self.card, self.card_t0 = card, time.monotonic()

    def show_plain(self, text):
        self.show_message("")
        self.plain_text = text.splitlines()
        self._plain_key = None
        self._plain_scroll = 0.0
        self._plain_manual_until = 0.0

    def show_synced(self, parsed):
        self.show_message("")
        self._parsed = parsed
        # Exact word timing: don't show words early, and allow for the moment it
        # takes the sound to come out of your speakers (adjustable in Timing).
        self.word_timed = any(wt for _, _, wt in parsed)
        if self.word_timed:
            extra = self.cfg.get("word_adjust", 0.1) + ANIM_LEAD   # cancel the early start, then adjust
            parsed = [(t + extra, text, [w + extra if w is not None else None for w in wt] if wt else wt)
                      for t, text, wt in parsed]
        lines = []
        for k, (t, text, word_times) in enumerate(parsed):
            if not text.strip():
                continue  # blank lines only mark where the previous line ends
            nxt = parsed[k + 1][0] if k + 1 < len(parsed) else t + 6
            marked = k + 1 < len(parsed) and not parsed[k + 1][1].strip()   # empty line = singing stopped
            lines.append(Line(text, t, nxt, seed=int(self.track[:6], 16) + k * 7919,
                              word_times=word_times, whole=self.cfg.get("whole_lines", False),
                              end_marked=marked))
        self.lines = lines
        self.starts = [ln.start for ln in lines]
        first = self.starts[0] if lines else 0
        st = self.state or {}
        self.intro = None
        if first > 2.5 and st.get("title"):
            self.intro = Line(st["title"], 0.0, first, seed=1, intro=True)

    def set_track_colors(self):
        idx = int(self.track[:6], 16) % len(PALETTE) if self.track else 1
        self.accent = QColor(self.cfg["accent"] if self.cfg["accent"] != "auto" else PALETTE[idx])

    # ---------- player / lyrics plumbing ----------
    def _poll_loop(self):
        while True:
            self.bridge.player_state.emit(read_player(self.player))
            time.sleep(POLL_SECONDS)

    def _latency_loop(self):
        while True:
            if self.cfg.get("auto_latency", True):
                sec, desc = detect_audio_latency()
                self.audio_latency = sec or 0.0
                self.audio_output = desc
            else:
                self.audio_latency, self.audio_output = 0.0, "not measured (turned off)"
            time.sleep(LATENCY_CHECK_SECONDS)

    def on_player_state(self, st):
        if st and "error" in st:
            self.show_message(st["error"])
            return
        prev = self.state
        if (st and prev and "error" not in prev and st["status"] == "Playing"
                and prev["status"] == "Playing" and st["title"] == prev["title"]):
            predicted = prev["position"] + (st["stamp"] - prev["stamp"])
            drift = st["position"] - predicted
            stale = abs(st["position"] - prev.get("reported", -1)) < 1e-3
            if stale or abs(drift) < 0.2:
                # Keep our own smooth clock. Small differences are just polling noise,
                # and some players (e.g. Spotify) report a position that doesn't move.
                # A real seek is a big jump and still gets picked up.
                st = dict(st, position=prev["position"], stamp=prev["stamp"],
                          reported=st["position"])
            else:
                st = dict(st, reported=st["position"])
        elif st:
            st = dict(st, reported=st["position"])
        self.state = st
        if not st:
            if self.track is not None:
                self.track = None
                self.show_message("Waiting for music…")
            return
        key = track_key(st["artist"], st["title"])
        if key != self.track:
            self.track = key
            self.set_track_colors()
            self.show_card("Looking for lyrics…")
            self.load_lyrics()

    def load_lyrics(self, use_cache=True):
        st = self.state
        if not st:
            return
        key = self.track

        def work():
            try:
                res, err = fetch_lyrics(st["artist"], st["title"], st["album"], st["length"], use_cache,
                                        use_netease=self.cfg.get("netease", True)), ""
            except Exception as e:  # network down, etc.
                res, err = None, str(e)
            self.bridge.lyrics_ready.emit(key, res, err)

        threading.Thread(target=work, daemon=True).start()

    def on_lyrics(self, key, res, err):
        if key != self.track:
            return
        self.lyrics_source = (res or {}).get("source", "")
        parsed = None
        if res and res.get("yrc"):
            parsed = parse_yrc(res["yrc"])
        if res and not parsed and res.get("synced"):
            parsed = parse_lrc(res["synced"])
        shift = (res or {}).get("shift") or 0.0
        if parsed and shift:
            parsed = [(t + shift, text, [w + shift if w is not None else None for w in wt] if wt else wt)
                      for t, text, wt in parsed]
        if parsed and not any(text for _, text, _ in parsed):
            parsed = None
        if err:
            self.show_card("Couldn't reach the lyrics sites · press R to retry")
        elif not res:
            self.show_card("No lyrics found")
        elif res.get("instrumental"):
            self.show_card("♪ Instrumental")
        elif parsed:
            self.show_synced(parsed)
        elif res.get("plain"):
            self.show_plain(res["plain"])
        else:
            self.show_card("No lyrics found")

    def current_position(self):
        if self.fixed_pos is not None:
            return self.fixed_pos
        st = self.state
        if not st:
            return 0.0
        pos = st["position"]
        if st["status"] == "Playing":
            pos += time.monotonic() - st["stamp"]
        return pos - self.audio_latency + ANIM_LEAD + self.total_offset()

    def song_offset(self):
        return self.cfg.setdefault("song_offsets", {}).get(self.track or "", 0.0)

    def total_offset(self):
        return self.cfg["offset"] + self.song_offset()

    # ---------- drawing ----------
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        u = self.ui()
        self._autohide_cursor()

        # background: dark with a soft glow of the song's colour
        path = QPainterPath()
        if self._fullscreen:
            path.addRect(QRectF(self.rect()))
        else:
            path.addRoundedRect(r, 18, 18)
        a = self.cfg["bg_alpha"]
        if self.cfg.get("bg_style") == "black_glass":
            self._paint_black_glass(p, path, r)
        else:
            p.fillPath(path, QColor(12, 12, 16, a))
            glow = QRadialGradient(QPointF(r.width() * 0.8, r.height() * 1.1), max(r.width(), r.height()) * 0.9)
            c = QColor(self.accent)
            c.setAlpha(int(a * 0.28))
            glow.setColorAt(0, c)
            c2 = QColor(c)
            c2.setAlpha(0)
            glow.setColorAt(1, c2)
            p.fillPath(path, glow)
        if not self._fullscreen:
            p.setPen(QColor(255, 255, 255, 26))
            p.drawPath(path)
        p.setClipPath(path)

        pos = self.current_position()
        line = self._line_at(pos)
        self._draw_header(p, faded=(line is not None and line.intro) or self.card is not None)
        if not self._fullscreen:
            self._draw_grip(p)
        self._draw_controls(p)
        self._draw_update_bar(p)
        if getattr(self, "_debug", False):
            self._draw_debug(p, pos)

        reserve = 40 * u if self.cfg.get("controls") == "always" and self.state else 0
        mx, top, bottom = 30 * u, 50 * u, 42 * u
        box = QRectF(mx, top, max(10, self.width() - 2 * mx), max(10, self.height() - top - bottom - reserve))
        if self.plain_text:
            self._draw_plain(p, box)
            return
        if self.card is not None:
            card_box = box.adjusted(0, 0, 0, -70 * u)
            self._draw_line(p, self.card, time.monotonic() - self.card_t0, card_box)
            self._draw_card_info(p, card_box)
            return
        if line is not None:
            if line.intro and self.state:
                # title card before the first lyric: leave room for the artist
                # underneath, above the play/pause buttons
                title_box = box.adjusted(0, 0, 0, -70 * self.ui())
                self._draw_line(p, line, pos, title_box)
                self._draw_intro_artist(p, line, pos, title_box)
            else:
                self._draw_line(p, line, pos, box)
        elif self.lines:
            pass                      # between lines: show nothing until the next one
        elif self.message:
            f = self.fonts.get(self.fonts.family("sans"), 20, QFont.Weight.Medium)
            p.setFont(f)
            p.setPen(QColor(255, 255, 255, 170))
            p.drawText(box, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self.message)

    def _line_at(self, pos):
        if self.intro and pos < self.intro.end:
            return self.intro
        k = bisect_right(self.starts, pos) - 1
        if k < 0:
            return None
        ln = self.lines[k]
        return ln if pos < ln.end else None

    # ---------- media controls ----------
    def _mouse_inside(self):
        return self.underMouse() or self.rect().contains(self.mapFromGlobal(QCursor.pos()))

    def _draw_controls(self, p):
        mode = self.cfg.get("controls", "hover")
        hovering = self._mouse_inside() and not (self._fullscreen and self._cursor_hidden)
        show = self.state is not None and (mode == "always" or (mode == "hover" and hovering))
        self._ctrl_alpha += ((1.0 if show else 0.0) - self._ctrl_alpha) * 0.18
        if self._ctrl_alpha < 0.03:
            self.ctrl_buttons = {}
            return
        a = self._ctrl_alpha
        u = self.ui()
        cx, cy = self.width() / 2, self.height() - 28 * u
        self.ctrl_buttons = {
            "previous": (QPointF(cx - 44 * u, cy), 14 * u),
            "play-pause": (QPointF(cx, cy), 18 * u),
            "next": (QPointF(cx + 44 * u, cy), 14 * u),
        }
        p.save()
        p.setOpacity(a)
        # soft pill behind the buttons
        pill = QPainterPath()
        pill.addRoundedRect(QRectF(cx - 74 * u, cy - 22 * u, 148 * u, 44 * u), 22 * u, 22 * u)
        p.fillPath(pill, QColor(0, 0, 0, 110))
        mouse = QPointF(self.mapFromGlobal(QCursor.pos()))
        playing = self.state and self.state["status"] == "Playing"
        for name, (c, r) in self.ctrl_buttons.items():
            hover = (mouse - c).manhattanLength() < r * 1.4
            p.setPen(Qt.PenStyle.NoPen)
            if name == "play-pause":
                p.setBrush(QColor(255, 255, 255, 235 if hover else 210))
                p.drawEllipse(c, r, r)
                ink = QColor(12, 12, 16)
            else:
                if hover:
                    p.setBrush(QColor(255, 255, 255, 40))
                    p.drawEllipse(c, r, r)
                ink = QColor(255, 255, 255, 240 if hover else 190)
            p.setBrush(ink)
            p.save()
            p.translate(c)
            p.scale(u, u)
            self._draw_icon(p, name, QPointF(0, 0), playing)
            p.restore()
        p.restore()

    @staticmethod
    def _draw_icon(p, name, c, playing):
        x, y = c.x(), c.y()
        path = QPainterPath()
        if name == "play-pause" and playing:            # pause bars
            path.addRoundedRect(QRectF(x - 6, y - 7, 4.2, 14), 1.2, 1.2)
            path.addRoundedRect(QRectF(x + 1.8, y - 7, 4.2, 14), 1.2, 1.2)
        elif name == "play-pause":                      # play triangle
            path.moveTo(x - 4.5, y - 8)
            path.lineTo(x + 8, y)
            path.lineTo(x - 4.5, y + 8)
            path.closeSubpath()
        else:                                           # skip: bar + triangle
            d = 1 if name == "next" else -1
            path.moveTo(x - 5 * d, y - 6.5)
            path.lineTo(x + 4 * d, y)
            path.lineTo(x - 5 * d, y + 6.5)
            path.closeSubpath()
            bx = x + 4 * d if d > 0 else x + 4 * d - 2.4
            path.addRect(QRectF(bx, y - 6.5, 2.4, 13))
        p.drawPath(path)

    def media(self, cmd):
        """Send previous / play-pause / next to the player we're following."""
        st = self.state
        args = ["playerctl"]
        if st:
            args += ["--player", st["player"]]
        elif self.player:
            args += ["--player", self.player]
        args.append(cmd)
        try:
            subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            self.show_toast("playerctl is not installed")
            return
        if cmd == "play-pause" and st:
            # flip the icon (and freeze/unfreeze the lyrics) right away
            now = time.monotonic()
            pos = st["position"] + (now - st["stamp"] if st["status"] == "Playing" else 0)
            new = "Paused" if st["status"] == "Playing" else "Playing"
            self.state = dict(st, status=new, position=pos, stamp=now, reported=-1)

    def toggle_show_source(self):
        self.cfg["show_source"] = not self.cfg.get("show_source", True)
        save_config(self.cfg)

    def toggle_autostart(self):
        on = not autostart_enabled()
        try:
            set_autostart(on)
        except OSError as e:
            self.show_toast(f"Couldn't change start-up setting: {e}", 6)
            return
        self.show_toast("Will start when you log in" if on else "Won't start when you log in", 2)

    def set_controls(self, mode):
        self.cfg["controls"] = mode
        save_config(self.cfg)

    def _draw_update_bar(self, p):
        """Bottom pill: 'update available' (clickable) or a short status toast."""
        self.banner_rect = None
        now = time.monotonic()
        if self.toast and now > self.toast[1]:
            self.toast = None
        if self.toast:
            text, clickable = self.toast[0], False
        elif self.updates_waiting and not self.updating:
            n = self.updates_waiting
            text, clickable = f"⬆  Update available ({n} new change{'s' if n != 1 else ''}). Click to update", True
        else:
            return
        p.save()
        f = self.fonts.get(self.fonts.family("sans"), 12, QFont.Weight.DemiBold)
        p.setFont(f)
        fm = QFontMetricsF(f)
        text = fm.elidedText(text, Qt.TextElideMode.ElideRight, self.width() - 80)
        w, h = fm.horizontalAdvance(text) + 28, 26
        lift = 52 * self.ui() if self._ctrl_alpha > 0.05 else 0   # sit above the media buttons
        r = QRectF((self.width() - w) / 2, self.height() - h - 10 - lift, w, h)
        bg = QColor(self.accent) if clickable else QColor(255, 255, 255, 40)
        if clickable:
            bg.setAlpha(230)
        path = QPainterPath()
        path.addRoundedRect(r, h / 2, h / 2)
        p.fillPath(path, bg)
        p.setPen(QColor(10, 10, 14) if clickable else QColor(255, 255, 255, 220))
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, text)
        p.restore()
        if clickable:
            self.banner_rect = r

    def show_toast(self, text, seconds=4):
        self.toast = (text, time.monotonic() + seconds)

    # ---------- updates ----------
    def start_update_check(self, manual=True):
        if self.updating:
            return
        if manual:
            self.show_toast("Checking for updates…", 30)

        def work():
            n, err = check_for_update()
            self.bridge.update_checked.emit(n, err, manual)
        threading.Thread(target=work, daemon=True).start()

    def on_update_checked(self, n, err, manual):
        self.updates_waiting = n
        if manual:
            if err:
                self.show_toast(err, 7)
            elif n == 0:
                self.show_toast(f"You're up to date: {current_version()}")
            else:
                self.toast = None

    def start_update(self):
        if self.updating:
            return
        self.updating = True
        self.show_toast("Updating…", 120)

        def work():
            ok, msg = apply_update()
            self.bridge.update_applied.emit(ok, msg)
        threading.Thread(target=work, daemon=True).start()

    def on_update_applied(self, ok, msg):
        self.updating = False
        if not ok:
            self.show_toast(msg, 8)
            return
        self.updates_waiting = 0
        self.show_toast(msg + ". Restarting…", 5)
        QTimer.singleShot(1200, self.restart)

    def restart(self):
        g = self.geometry()
        self.cfg.update(x=g.x(), y=g.y(), w=g.width(), h=g.height())
        save_config(self.cfg)
        restart_app()

    def toggle_auto_update(self):
        self.cfg["auto_update_check"] = not self.cfg.get("auto_update_check", True)
        if self.cfg["auto_update_check"]:
            self.update_timer.start()
            self.start_update_check(manual=False)
        else:
            self.update_timer.stop()

    def _draw_debug(self, p, pos):
        """Timing numbers (never lyrics) for troubleshooting. Toggle with D."""
        st = self.state or {}
        k = bisect_right(self.starts, pos) - 1 if self.lines else -1
        cur = self.lines[k] if 0 <= k < len(self.lines) else None
        nxt = self.lines[k + 1].start if 0 <= k + 1 < len(self.lines) else None
        rows = [
            f"player {st.get('status', '-')}  reported {st.get('reported', st.get('position', 0)):.2f}s  "
            f"clock {pos:.2f}s",
            f"audio delay {self.audio_latency:.2f}s ({self.audio_output})  offsets {self.total_offset():+.2f}s  "
            f"word fine-tune {self.cfg.get('word_adjust', 0.1):+.2f}s",
            f"source {self.lyrics_source or '-'}  word-timed {self.word_timed}  lines {len(self.lines)}  "
            f"first {self.starts[0]:.2f}s" if self.lines else "no timed lines",
        ]
        if cur:
            rows.append(f"line #{k}: start {cur.start:.2f}  words {cur.reveals[0]:.2f}..{cur.reveals[-1]:.2f}  "
                        f"end {cur.end:.2f}  exact {cur.exact}  next {nxt if nxt is None else round(nxt, 2)}  "
                        f"{'SHOWING' if pos < cur.end else 'hidden (between lines)'}")
        p.save()
        f = self.fonts.get(self.fonts.family("sans"), 12, QFont.Weight.Normal)
        p.setFont(f)
        h = 18 * len(rows) + 12
        p.fillRect(QRectF(10, 44, self.width() - 20, h), QColor(0, 0, 0, 190))
        p.setPen(QColor(120, 255, 160))
        for i, row in enumerate(rows):
            p.drawText(QPointF(18, 62 + 18 * i), row)
        p.restore()

    def _paint_black_glass(self, p, path, r):
        """Solid black, with soft light shades of the song's colour, like tinted glass."""
        W, H = r.width(), r.height()
        p.fillPath(path, QColor(0, 0, 0))

        def blob(cx, cy, radius, color, alpha):
            g = QRadialGradient(QPointF(cx, cy), radius)
            c = QColor(color)
            c.setAlpha(alpha)
            g.setColorAt(0, c)
            c2 = QColor(c)
            c2.setAlpha(0)
            g.setColorAt(1, c2)
            p.fillPath(path, g)

        size = max(W, H)
        # slow drift so the light feels alive
        t = time.monotonic() * 0.05
        blob(W * (0.82 + 0.06 * math.sin(t)), H * (1.0 + 0.05 * math.cos(t)), size * 0.85, self.accent, 95)
        blob(W * (0.12 + 0.05 * math.cos(t * 1.3)), H * (0.05 + 0.04 * math.sin(t)), size * 0.6,
             self.accent.lighter(160), 55)
        # glassy sheen across the top
        sheen = QLinearGradient(QPointF(0, 0), QPointF(0, H * 0.45))
        sheen.setColorAt(0, QColor(255, 255, 255, 22))
        sheen.setColorAt(1, QColor(255, 255, 255, 0))
        p.fillPath(path, sheen)

    def _draw_grip(self, p):
        """Little diagonal lines in the bottom-right corner = resize handle."""
        p.save()
        pen = QPen(QColor(255, 255, 255, 150 if self._hover_grip else 55))
        pen.setWidthF(1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        W, H = self.width(), self.height()
        for d in (6, 11, 16):
            p.drawLine(QPointF(W - 6, H - 6 - d), QPointF(W - 6 - d, H - 6))
        p.restore()

    def _draw_header(self, p, faded):
        st = self.state
        if not st:
            return
        sans = self.fonts.family("sans")
        u = self.ui()
        y, x0 = 30 * u, 22 * u
        p.setOpacity(0.25 if faded else 0.85)
        p.setFont(self.fonts.get(sans, round(13 * u), QFont.Weight.Bold))
        p.setPen(QColor(255, 255, 255))
        fm = QFontMetricsF(p.font())
        title = fm.elidedText(st["title"], Qt.TextElideMode.ElideRight, self.width() * 0.6)
        p.drawText(QPointF(x0, y), title)
        x = x0 + fm.horizontalAdvance(title) + 10 * u
        p.setFont(self.fonts.get(sans, round(13 * u), QFont.Weight.Normal))
        p.setPen(self.accent)
        fm2 = QFontMetricsF(p.font())
        artist = fm2.elidedText(st["artist"], Qt.TextElideMode.ElideRight, max(0, self.width() - x - 20))
        p.drawText(QPointF(x, y), artist)
        if self.plain_text:
            x2 = x + fm2.horizontalAdvance(artist) + 10 * u
            p.setFont(self.fonts.get(sans, round(11 * u), QFont.Weight.Normal))
            p.setPen(QColor(255, 255, 255, 120))
            p.drawText(QPointF(x2, y), "· no timing, scrolling with the song")
        # bottom-left: where the lyrics came from (+ any timing adjustment)
        bits = []
        if self.cfg.get("show_source", True) and self.lyrics_source and not self.card:
            bits.append(SOURCE_LABELS.get(self.lyrics_source, self.lyrics_source))
        if abs(self.total_offset()) > 1e-6:
            bits.append(f"timing {self.total_offset():+.2f}s")
        if bits:
            p.setOpacity(0.85)
            f = self.fonts.get(sans, round(11 * u), QFont.Weight.Normal)
            p.setFont(f)
            p.setPen(QColor(255, 255, 255, 115))
            room = self.width() / 2 - 104 * u if self._ctrl_alpha > 0.05 else self.width() - 60
            p.drawText(QPointF(x0, self.height() - 14 * u),
                       QFontMetricsF(f).elidedText("  ·  ".join(bits), Qt.TextElideMode.ElideRight, max(40, room)))
        p.setOpacity(1)

    def _draw_line(self, p, line, pos, box):
        placed = line.layout(int(box.width()), int(box.height()), self.fonts)
        exit_p = clamp((pos - line.exit_start) / max(0.05, line.end - line.exit_start))
        now = time.monotonic()
        for w in placed:
            i = w["i"]
            t = pos - line.reveals[i]
            if t < 0:
                continue
            opacity, scale, dx, dy, rot = 1.0, 1.0, 0.0, 0.0, 0.0
            size = 100 * w["s"]
            if line.mode == "fade":
                e = ease_out(clamp(t / 0.7))
                opacity, dy = e, (1 - e) * size * 0.35
            elif line.mode == "pop":
                e = clamp(t / 0.32)
                opacity = clamp(e * 3)
                scale = 0.35 + 0.65 * ease_back(e)
                rot = (1 - ease_out(e)) * line.tilts[i]
            else:  # slide
                e = ease_out(clamp(t / 0.45))
                opacity = e
                dx = (1 - e) * size * 0.8 * (-1 if line.flip else 1)

            if exit_p > 0:
                opacity *= 1 - exit_p
                if line.mode == "fade":
                    dy -= exit_p * size * 0.25
                elif line.mode == "pop":
                    scale *= 1 + 0.12 * exit_p
                else:
                    dx -= exit_p * size * 0.6 * (-1 if line.flip else 1)

            hero = i == line.hero
            if hero and t > 0.3:
                scale *= 1 + 0.025 * math.sin(now * 3.0)

            p.save()
            p.setOpacity(opacity)
            p.translate(box.x() + w["cx"] + dx, box.y() + w["cy"] + dy)
            if rot or w["rot"]:
                p.rotate(w["rot"] + rot)
            p.scale(w["s"] * scale, w["s"] * scale)
            p.setFont(w["font"])
            p.setPen(self.accent if hero else QColor(255, 255, 255))
            p.drawText(QPointF(-w["w"] / 2, (w["asc"] - w["desc"]) / 2), w["text"])
            p.restore()

    def _draw_card_info(self, p, box):
        e = ease_out(clamp((time.monotonic() - self.card_t0 - 0.4) / 0.8))
        sans = self.fonts.family("sans")
        u = self.ui()
        p.save()
        p.setOpacity(e)
        p.setFont(self.fonts.get(sans, round(16 * u), QFont.Weight.Normal))
        p.setPen(self.accent)
        p.drawText(QRectF(box.x(), box.bottom() + 4 * u, box.width(), 24 * u),
                   Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, self.state["artist"] if self.state else "")
        if self.message:
            p.setFont(self.fonts.get(sans, round(12 * u), QFont.Weight.Normal))
            p.setPen(QColor(255, 255, 255, 130))
            p.drawText(QRectF(box.x(), box.bottom() + 28 * u, box.width(), 20 * u),
                       Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, self.message)
        p.restore()

    def _draw_intro_artist(self, p, line, pos, box):
        e = ease_out(clamp((pos - 0.6) / 0.8)) * (1 - clamp((pos - line.exit_start) / EXIT_SECONDS))
        u = self.ui()
        p.setOpacity(e)
        p.setFont(self.fonts.get(self.fonts.family("sans"), round(16 * u), QFont.Weight.Normal))
        p.setPen(self.accent)
        p.drawText(QRectF(box.x(), box.bottom() + 4 * u, box.width(), 30 * u),
                   Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, self.state["artist"])
        p.setOpacity(1)

    # ---------- interaction ----------
    def _apply_flags(self):
        flags = Qt.WindowType.FramelessWindowHint
        if not getattr(self, "_fullscreen", False):
            flags |= Qt.WindowType.Tool          # no taskbar entry for the little popup
        if self.cfg["on_top"] or getattr(self, "_fullscreen", False):
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)

    # ---------- full screen ----------
    def ui(self):
        """Size multiplier for small UI bits (title, buttons...): bigger on big screens."""
        if not self._fullscreen:
            return 1.0
        return clamp(min(self.width(), self.height()) / 420, 1.0, 3.0)

    def set_fullscreen(self, on):
        if on == self._fullscreen and self.isVisible():
            return
        if on and not self._fullscreen:
            self._normal_geom = self.geometry()
        self._fullscreen = on
        self.cfg["fullscreen"] = on
        save_config(self.cfg)
        self._apply_flags()
        if on:
            # A borderless window covering the screen rather than "real" full screen:
            # KDE turns off see-through effects for real full-screen windows, which
            # made the background black.
            screen = self.screen() or QApplication.primaryScreen()
            self.setGeometry(screen.geometry())
            self.show()
            self.raise_()
        else:
            if self._normal_geom is not None:
                self.setGeometry(self._normal_geom)
            self.show()
            self._show_cursor()
        self._last_mouse = time.monotonic()
        self.schedule_blur()

    def toggle_fullscreen(self):
        self.set_fullscreen(not self._fullscreen)

    def _show_cursor(self):
        if self._cursor_hidden:
            self._cursor_hidden = False
            self.unsetCursor()

    def _autohide_cursor(self):
        """In full screen, hide the mouse pointer after 3s without movement."""
        if self._fullscreen and not self._cursor_hidden and time.monotonic() - self._last_mouse > 3:
            self._cursor_hidden = True
            self.setCursor(Qt.CursorShape.BlankCursor)

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            for c, r in self.ctrl_buttons.values():
                if (e.position() - c).manhattanLength() < r * 1.4:
                    return                       # double-tapping a button isn't a toggle
            self.toggle_fullscreen()

    def toggle_on_top(self):
        self.cfg["on_top"] = not self.cfg["on_top"]
        self._apply_flags()
        self.show()
        self.schedule_blur()

    def nudge(self, delta):
        """Shift timing for this song (remembered next time it plays)."""
        offs = self.cfg.setdefault("song_offsets", {})
        if not self.track:
            return
        if delta is None:
            offs.pop(self.track, None)
        else:
            offs[self.track] = round(offs.get(self.track, 0.0) + delta, 2)
            if abs(offs[self.track]) < 1e-6:
                offs.pop(self.track)
        save_config(self.cfg)
        self.show_toast(f"This song: {self.song_offset():+.2f}s", 1.5)

    def toggle_netease(self):
        self.cfg["netease"] = not self.cfg.get("netease", True)
        save_config(self.cfg)
        self.refetch()

    def nudge_word_delay(self, delta):
        """Fine-tune exact (word-by-word) timing for every song."""
        self.cfg["word_adjust"] = round(clamp(self.cfg.get("word_adjust", 0.1) + delta, -1.0, 1.5), 2)
        save_config(self.cfg)
        self.reload_lines()
        note = "" if self.word_timed else " (applies to word-timed songs)"
        self.show_toast(f"Word timing: {self.cfg['word_adjust']:+.2f}s on top of audio delay{note}", 2)

    def toggle_auto_latency(self):
        self.cfg["auto_latency"] = not self.cfg.get("auto_latency", True)
        save_config(self.cfg)
        if not self.cfg["auto_latency"]:
            self.audio_latency, self.audio_output = 0.0, "not measured (turned off)"
        self.show_toast("Measuring audio delay" if self.cfg["auto_latency"] else "Audio delay: off", 1.5)

    def toggle_whole_lines(self):
        self.cfg["whole_lines"] = not self.cfg.get("whole_lines", False)
        save_config(self.cfg)
        self.reload_lines()
        self.show_toast("Whole lines at once" if self.cfg["whole_lines"] else "Word by word", 1.5)

    def reload_lines(self):
        """Rebuild the current song's lines (after a timing setting changes)."""
        if self.lines and self._parsed:
            self.show_synced(self._parsed)

    def nudge_all(self, delta):
        """Shift timing for every song (e.g. Bluetooth headphone delay)."""
        self.cfg["offset"] = 0.0 if delta is None else round(self.cfg["offset"] + delta, 2)
        save_config(self.cfg)
        self.show_toast(f"All songs: {self.cfg['offset']:+.2f}s", 1.5)

    def set_alpha(self, a):
        self.cfg["bg_alpha"] = a
        self.cfg["bg_style"] = "plain"
        save_config(self.cfg)

    def set_black_glass(self):
        self.cfg["bg_style"] = "black_glass"
        save_config(self.cfg)

    # ---------- frosted glass (KDE blur behind the window) ----------
    def toggle_blur(self):
        self.cfg["blur"] = not self.cfg.get("blur", False)
        save_config(self.cfg)
        if self.cfg["blur"] and not shutil.which("xprop"):
            self.show_toast("Frosted glass needs xprop: sudo pacman -S xorg-xprop", 8)
        elif self.cfg["blur"] and self.cfg["bg_alpha"] >= 245:
            self.show_toast("Frosted glass on: pick a see-through background to see it", 4)
        self.schedule_blur()

    def schedule_blur(self):
        if not hasattr(self, "_blur_timer"):
            self._blur_timer = QTimer(self, singleShot=True, interval=250, timeout=self.apply_blur)
        self._blur_timer.start()

    def _blur_rects(self):
        """The window shape as rectangles: rounded corners are built from thin rows."""
        W, H = self.width(), self.height()
        if self._fullscreen:
            return [(0, 0, W, H)]
        r = 18
        rects = []
        for y in range(r):
            inset = r - int(math.sqrt(max(0, r * r - (r - y - 0.5) ** 2)))
            rects.append((inset, y, W - 2 * inset, 1))
            rects.append((inset, H - 1 - y, W - 2 * inset, 1))
        rects.append((0, r, W, H - 2 * r))
        return rects

    def apply_blur(self):
        """Ask KWin to blur what's behind the window (works on KDE, X11 and XWayland)."""
        if QApplication.platformName() != "xcb" or not shutil.which("xprop"):
            return
        wid = str(int(self.winId()))
        if self.cfg.get("blur", False):
            values = ",".join(str(v) for rect in self._blur_rects() for v in rect)
            cmd = ["xprop", "-id", wid, "-f", "_KDE_NET_WM_BLUR_BEHIND_REGION", "32c",
                   "-set", "_KDE_NET_WM_BLUR_BEHIND_REGION", values]
        else:
            cmd = ["xprop", "-id", wid, "-remove", "_KDE_NET_WM_BLUR_BEHIND_REGION"]
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.schedule_blur()

    def showEvent(self, e):
        super().showEvent(e)
        self.schedule_blur()

    # ---------- moving & resizing ----------
    EDGE = 8      # px from the border that counts as an edge
    GRIP = 22     # bottom-right corner handle size

    def _edges_at(self, pt):
        if self._fullscreen:
            return None
        x, y, W, H = pt.x(), pt.y(), self.width(), self.height()
        if x >= W - self.GRIP and y >= H - self.GRIP:
            return Qt.Edge.RightEdge | Qt.Edge.BottomEdge
        edges = None
        def add(edge):
            nonlocal edges
            edges = edge if edges is None else edges | edge
        if x < self.EDGE:
            add(Qt.Edge.LeftEdge)
        elif x > W - self.EDGE:
            add(Qt.Edge.RightEdge)
        if y < self.EDGE:
            add(Qt.Edge.TopEdge)
        elif y > H - self.EDGE:
            add(Qt.Edge.BottomEdge)
        return edges

    @staticmethod
    def _cursor_for(edges):
        if edges is None:
            return Qt.CursorShape.ArrowCursor
        L, R = bool(edges & Qt.Edge.LeftEdge), bool(edges & Qt.Edge.RightEdge)
        T, B = bool(edges & Qt.Edge.TopEdge), bool(edges & Qt.Edge.BottomEdge)
        if (T and L) or (B and R):
            return Qt.CursorShape.SizeFDiagCursor
        if (T and R) or (B and L):
            return Qt.CursorShape.SizeBDiagCursor
        if L or R:
            return Qt.CursorShape.SizeHorCursor
        return Qt.CursorShape.SizeVerCursor

    def mousePressEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton:
            return
        for name, (c, r) in self.ctrl_buttons.items():
            if (e.position() - c).manhattanLength() < r * 1.4:
                self.media(name)
                return
        if self.banner_rect and self.banner_rect.contains(e.position()):
            self.start_update()
            return
        if self._fullscreen:
            return
        edges = self._edges_at(e.position().toPoint())
        handle = self.windowHandle()
        if edges is not None:
            if not (handle and handle.startSystemResize(edges)):
                self._drag = (edges, e.globalPosition().toPoint(), self.geometry())
        elif handle:
            handle.startSystemMove()

    def mouseMoveEvent(self, e):
        if self._drag:  # manual resize (only if the compositor refused a system resize)
            edges, start, g0 = self._drag
            d = e.globalPosition().toPoint() - start
            g = QRect(g0)
            mw, mh = self.minimumWidth(), self.minimumHeight()
            if edges & Qt.Edge.LeftEdge:
                g.setLeft(min(g0.left() + d.x(), g0.right() - mw))
            if edges & Qt.Edge.RightEdge:
                g.setRight(max(g0.right() + d.x(), g0.left() + mw))
            if edges & Qt.Edge.TopEdge:
                g.setTop(min(g0.top() + d.y(), g0.bottom() - mh))
            if edges & Qt.Edge.BottomEdge:
                g.setBottom(max(g0.bottom() + d.y(), g0.top() + mh))
            self.setGeometry(g)
            return
        pt = e.position().toPoint()
        self._last_mouse = time.monotonic()
        if self._fullscreen:
            self._show_cursor()
            return
        self.setCursor(self._cursor_for(self._edges_at(pt)))
        self._hover_grip = pt.x() >= self.width() - self.GRIP and pt.y() >= self.height() - self.GRIP

    def mouseReleaseEvent(self, e):
        self._drag = None

    def leaveEvent(self, e):
        self._hover_grip = False
        self.unsetCursor()

    def wheelEvent(self, e):
        """Ctrl + scroll = grow/shrink the window. Plain scroll = scroll unsynced lyrics."""
        if e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.scale_window(1.1 if e.angleDelta().y() > 0 else 1 / 1.1)
        elif self.plain_text:
            self._plain_scroll -= e.angleDelta().y() * 0.6
            self._plain_manual_until = time.monotonic() + 6   # resume following after 6s

    def scale_window(self, f):
        if self._fullscreen:
            return
        g = self.geometry()
        w = max(self.minimumWidth(), int(g.width() * f))
        h = max(self.minimumHeight(), int(g.height() * f))
        c = g.center()
        self.setGeometry(c.x() - w // 2, c.y() - h // 2, w, h)

    def contextMenuEvent(self, e):
        m = QMenu(self)
        full = QAction("Full screen   F11", m, checkable=True, checked=self._fullscreen)
        full.triggered.connect(self.toggle_fullscreen)
        m.addAction(full)
        on_top = QAction("Always on top", m, checkable=True, checked=self.cfg["on_top"])
        on_top.triggered.connect(self.toggle_on_top)
        m.addAction(on_top)
        m.addSeparator()
        boot = QAction("Start when I log in", m, checkable=True, checked=autostart_enabled())
        boot.triggered.connect(self.toggle_autostart)
        m.addAction(boot)
        src = QAction("Show lyrics source", m, checkable=True, checked=self.cfg.get("show_source", True))
        src.triggered.connect(self.toggle_show_source)
        m.addAction(src)
        ctl = m.addMenu("Media controls")
        for label, mode in (("Show on hover", "hover"), ("Always show", "always"), ("Hide", "off")):
            act = QAction(label, ctl, checkable=True, checked=self.cfg.get("controls", "hover") == mode)
            act.triggered.connect(lambda _, mode=mode: self.set_controls(mode))
            ctl.addAction(act)
        sync = m.addMenu("Timing")
        sync.addAction("Lyrics are late (this song)   +", lambda: self.nudge(0.25))
        sync.addAction("Lyrics are early (this song)  −", lambda: self.nudge(-0.25))
        sync.addAction("Reset this song   0", lambda: self.nudge(None))
        ne = QAction("Use NetEase word timing", sync, checkable=True, checked=self.cfg.get("netease", True))
        ne.triggered.connect(self.toggle_netease)
        sync.addAction(ne)
        if self.lyrics_source:
            src = sync.addAction(f"Lyrics from: {self.lyrics_source}")
            src.setEnabled(False)
        sync.addSeparator()
        lat = QAction("Measure audio delay automatically", sync, checkable=True,
                      checked=self.cfg.get("auto_latency", True))
        lat.triggered.connect(self.toggle_auto_latency)
        sync.addAction(lat)
        info = sync.addAction(f"    {self.audio_output}: {self.audio_latency:.2f}s")
        info.setEnabled(False)
        adj = sync.addAction(f"Word timing fine-tune: {self.cfg.get('word_adjust', 0.1):+.2f}s")
        adj.setEnabled(False)
        sync.addAction("    Words come in too early  →  delay more (+0.05s)", lambda: self.nudge_word_delay(0.05))
        sync.addAction("    Words come in too late  →  delay less (−0.05s)", lambda: self.nudge_word_delay(-0.05))
        sync.addSeparator()
        whole = QAction("Show whole line at once", sync, checkable=True,
                        checked=self.cfg.get("whole_lines", False))
        whole.triggered.connect(self.toggle_whole_lines)
        sync.addAction(whole)
        sync.addSeparator()
        sync.addAction("Lyrics are late (all songs)   Ctrl +", lambda: self.nudge_all(0.25))
        sync.addAction("Lyrics are early (all songs)  Ctrl −", lambda: self.nudge_all(-0.25))
        sync.addAction("Reset all songs", lambda: self.nudge_all(None))
        m.addAction("Re-fetch lyrics", self.refetch)
        size = m.addMenu("Size")
        size.addAction("Bigger   (Ctrl+scroll up)", lambda: self.scale_window(1.15))
        size.addAction("Smaller  (Ctrl+scroll down)", lambda: self.scale_window(1 / 1.15))
        size.addSeparator()
        for name, (w, h) in (("Small bar", (520, 200)), ("Medium", (640, 400)),
                             ("Large", (960, 600)), ("Tall", (380, 620))):
            size.addAction(name, lambda w=w, h=h: self.resize(w, h))
        sub = m.addMenu("Background")
        plain = self.cfg.get("bg_style", "plain") != "black_glass"
        for name, a in (("Solid", 250), ("Normal", 215), ("Glassy", 150), ("Very see-through", 90)):
            act = QAction(name, sub, checkable=True, checked=plain and self.cfg["bg_alpha"] == a)
            act.triggered.connect(lambda _, a=a: self.set_alpha(a))
            sub.addAction(act)
        bg = QAction("Black glass (solid black, soft colour)", sub, checkable=True, checked=not plain)
        bg.triggered.connect(self.set_black_glass)
        sub.addAction(bg)
        sub.addSeparator()
        blur = QAction("Frosted glass (blur what's behind)", sub, checkable=True,
                       checked=self.cfg.get("blur", False))
        blur.triggered.connect(self.toggle_blur)
        sub.addAction(blur)
        m.addSeparator()
        upd = m.addMenu("Updates")
        if self.updates_waiting:
            upd.addAction(f"Update now ({self.updates_waiting} new)", self.start_update)
        upd.addAction("Check for updates", self.start_update_check)
        auto = QAction("Check automatically", upd, checkable=True,
                       checked=self.cfg.get("auto_update_check", True))
        auto.triggered.connect(self.toggle_auto_update)
        upd.addAction(auto)
        upd.addSeparator()
        ver = upd.addAction(f"Version {current_version()}")
        ver.setEnabled(False)
        m.addSeparator()
        m.addAction("Quit", self.close)
        m.exec(e.globalPos())

    def refetch(self):
        self.show_card("Looking for lyrics…")
        self.load_lyrics(use_cache=False)

    def keyPressEvent(self, e):
        k = e.key()
        if k == Qt.Key.Key_Escape and self._fullscreen:
            self.set_fullscreen(False)          # Esc leaves full screen first
        elif k in (Qt.Key.Key_Escape, Qt.Key.Key_Q):
            self.close()
        elif k in (Qt.Key.Key_F11, Qt.Key.Key_F):
            self.toggle_fullscreen()
        elif k in (Qt.Key.Key_Plus, Qt.Key.Key_Equal, Qt.Key.Key_Minus, Qt.Key.Key_Underscore):
            ctrl = bool(e.modifiers() & Qt.KeyboardModifier.ControlModifier)
            delta = 0.25 if k in (Qt.Key.Key_Plus, Qt.Key.Key_Equal) else -0.25
            (self.nudge_all if ctrl else self.nudge)(delta)
        elif k == Qt.Key.Key_0:
            self.nudge(None)
        elif k == Qt.Key.Key_T:
            self.toggle_on_top()
        elif k == Qt.Key.Key_R:
            self.refetch()
        elif k == Qt.Key.Key_Space:
            self.media("play-pause")
        elif k == Qt.Key.Key_Left:
            self.media("previous")
        elif k == Qt.Key.Key_Right:
            self.media("next")
        elif k == Qt.Key.Key_Period:
            self.nudge_word_delay(0.05)
        elif k == Qt.Key.Key_Comma:
            self.nudge_word_delay(-0.05)
        elif k == Qt.Key.Key_D:
            self._debug = not getattr(self, "_debug", False)
        elif k == Qt.Key.Key_W:
            self.toggle_whole_lines()
        elif k == Qt.Key.Key_U:
            if self.updates_waiting:
                self.start_update()
            else:
                self.start_update_check()
        elif k == Qt.Key.Key_BracketRight:
            self.scale_window(1.1)
        elif k == Qt.Key.Key_BracketLeft:
            self.scale_window(1 / 1.1)

    def closeEvent(self, e):
        g = self._normal_geom if (self._fullscreen and self._normal_geom is not None) else self.geometry()
        self.cfg.update(x=g.x(), y=g.y(), w=g.width(), h=g.height())
        save_config(self.cfg)
        e.accept()
        QApplication.quit()


def main():
    ap = argparse.ArgumentParser(description="Floating kinetic-lyrics window for MPRIS players.")
    ap.add_argument("--player", help="only follow this player (see `playerctl -l`), e.g. spotify")
    ap.add_argument("--wayland", action="store_true", help="run natively on Wayland instead of XWayland")
    ap.add_argument("--fullscreen", action="store_true", help="start in full screen (e.g. for a lyric speaker box)")
    ap.add_argument("--windowed", action="store_true", help="start as a window even if full screen was used last time")
    ap.add_argument("--autostart", choices=["on", "off"], help="turn starting when you log in on or off, then exit")
    ap.add_argument("--update", action="store_true", help="pull the latest version from GitHub and exit")
    ap.add_argument("--version", action="store_true", help="print the installed version and exit")
    ap.add_argument("--check", nargs="?", const="", metavar='"ARTIST - TITLE"',
                    help="show what NetEase and lrclib have for the playing song (or the one given) and exit")
    args = ap.parse_args()

    if args.autostart:
        set_autostart(args.autostart == "on")
        print("Lyrics Popup will start when you log in." if args.autostart == "on"
              else "Lyrics Popup won't start when you log in any more.")
        return
    if args.check is not None:
        if args.check:
            if " - " not in args.check:
                sys.exit('Give it as "Artist - Title", e.g. --check "A-Trak - Coming Home"')
            artist, title = (x.strip() for x in args.check.split(" - ", 1))
            length = 0
        else:
            st = read_player(args.player)
            if not st or "error" in st:
                sys.exit((st or {}).get("error") or 'Nothing is playing. Play a song, or use --check "Artist - Title"')
            artist, title, length = st["artist"], st["title"], st["length"]
        check_song(artist, title, length)
        return
    if args.version:
        print("lyrics-popup", current_version())
        return
    if args.update:
        n, err = check_for_update()
        if err:
            sys.exit(err)
        if n == 0:
            print("Already up to date:", current_version())
            return
        ok, msg = apply_update()
        print(msg)
        sys.exit(0 if ok else 1)

    app = QApplication(sys.argv)
    app.setApplicationName(APP)
    app.setDesktopFileName(APP)

    # Don't let KDE/GNOME "restore previous session" reopen the window at login;
    # starting at login is only what the "Start when I log in" setting says.
    def no_restore(manager):
        manager.setRestartHint(QSessionManager.RestartHint.RestartNever)
    app.saveStateRequest.connect(no_restore)
    app.commitDataRequest.connect(no_restore)
    cfg = load_config()
    w = LyricsWindow(cfg, args.player)
    if args.fullscreen or (cfg.get("fullscreen") and not args.windowed):
        w.set_fullscreen(True)
    else:
        w._fullscreen = True          # so set_fullscreen(False) runs and shows it as a window
        w.set_fullscreen(False)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
