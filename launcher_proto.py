#!/usr/bin/env python3
# Libre's TCG Online Launcher
# Copyright (C) 2026 LibreSoldier
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version. It is distributed WITHOUT ANY WARRANTY; see the LICENSE file or
# <https://www.gnu.org/licenses/> for details.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Libre's TCG Online Launcher (shown as "PTCGO Launcher" once the game is found).

Server picker for the PTCGO 2.95.0.5815 client. "Connect" rewrites the three
connection lines of cake.cfg (the original is backed up once as
cake.cfg.launcher-backup) and starts the game. Network traffic: only the status
probe (TCP to hostname:39389 + HTTP to <versionURL>config.json/health/motd.json).

Settings… locates the game's cake.cfg (auto-detect or browse) and shows a
read-only access check. Runs on Linux (Wine), Windows and macOS with the
standard library only (macOS: use the python.org Python for a working Tk).
"""

import hashlib
import ipaddress
import json
import os
import queue
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

APP_VERSION = "2.0-beta"
BASE_NAME = "Libre's TCG Online Launcher"  # shown until the game is found
GAME_NAME = "PTCGO Launcher"                # shown once the user's own PTCGO copy is found
APP_NAME = BASE_NAME                        # current display name (dialog titles read it at call time)
CONFIG_NAME = "ptcgo-launcher"              # config folder name (same on every OS)
OLD_CONFIG_NAMES = ("Libre TCG Online Launcher", "PTCGO Launcher")  # earlier Windows/macOS names; migrated once
IS_WINDOWS = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
IS_LINUX = not (IS_WINDOWS or IS_MAC)


def app_dir():
    """Per-user config folder, following each OS's convention."""
    if IS_WINDOWS:
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming"))
    elif IS_MAC:
        base = Path.home() / "Library/Application Support"
    else:
        return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / CONFIG_NAME
    new = base / CONFIG_NAME
    for old in (base / name for name in OLD_CONFIG_NAMES):
        if old.is_dir() and not new.exists():
            try:
                old.rename(new)
            except OSError:
                return old
    return new


CONFIG_DIR = app_dir()
GAME_ICON_FILE = CONFIG_DIR / "game_icon.png"  # extracted from the user's own game, never distributed
SERVERS_FILE = CONFIG_DIR / "servers.json"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
EXPORT_DIR = CONFIG_DIR / "exports"
GEO_FILE = CONFIG_DIR / "geo.json"     # server IP -> country code cache
FLAGS_DIR = CONFIG_DIR / "flags"       # flag images, downloaded on first use

# Client layout (2.95.0.5815)
EXPECTED_VERSION = "2.95.0.5815"
GAME_EXE = "Pokemon Trading Card Game Online.exe"
DATA_DIR = "Pokemon Trading Card Game Online_Data"
MAC_APP = "Pokemon Trading Card Game Online.app"
INSTALL_DIR = "PokemonTradingCardGameOnline"  # inside "%APPDATA%\\Pokémon Trading Card Game Online"
BACKUP_SUFFIX = ".launcher-backup"

# Placeholder used only when no real cake.cfg is available. The client's own
# keys (AppSecrets, version) are never embedded: they always come from the
# user's cake.cfg, which is edited in place.
CAKE_TEMPLATE = (
    "hostname=127.0.0.1\n"
    "versionURL=http://127.0.0.1:8000/\n"
    "assetURL=http://127.0.0.1:8000/\n"
)

CFG_KEYS = ("hostname", "versionURL", "assetURL")
GAME_TCP_PORT = 39389
PROBE_TIMEOUT = 2.0
STATUS_REFRESH_MS = 10000  # status and ping of every saved server are re-tested this often
UNNAMED = "Unnamed Server"

# Server country: looked up once per IP and cached in GEO_FILE (refreshed after GEO_MAX_AGE).
GEO_LOOKUP_URL = "https://api.country.is/{ip}"   # -> {"ip": ..., "country": "BR"}
FLAG_URL = "https://flagcdn.com/20x15/{cc}.png"  # 20x15 PNG per ISO country code
GEO_MAX_AGE = 30 * 86400
# Internet check, used only when no remote server answers: TCP connect (no data sent)
INTERNET_PROBES = (("1.1.1.1", 443), ("8.8.8.8", 443))
GEO_RETRY = 60  # seconds before retrying a failed lookup (e.g. while offline)
LOCAL_CC = "LAN"  # private/loopback addresses: no lookup

# Ping (TCP connect time, ms) -> number of signal bars and their color
PING_BARS = ((80, 4, "#2e9e44"), (150, 3, "#7cb342"), (250, 2, "#ef6c00"), (float("inf"), 1, "#c62828"))

STATUS_STYLE = {  # status -> (color, short label, long label)
    "online": ("#2e9e44", "online", "online"),
    "starting": ("#ef6c00", "starting", "starting (server still loading content)"),
    "partial": ("#e0a800", "partial", "partial (game port 39389 closed)"),
    "not_ptcgo": ("#8e24aa", "not PTCGO", "answers, but is not a PTCGO server"),
    "offline": ("#c62828", "offline", "offline"),
    "no_internet": ("#9e9e9e", "no internet", "unknown - you are offline"),
    "testing": ("#5c6bc0", "testing…", "testing…"),
    None: ("#9e9e9e", "-", "not tested"),
}


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #
def relative_time(ts):
    if not ts:
        return "never"
    delta = max(0, int(time.time() - ts))
    for unit, secs in (("day", 86400), ("h", 3600), ("min", 60)):
        if delta >= secs:
            n = delta // secs
            return f"{n} {unit}{'s' if unit == 'day' and n > 1 else ''} ago"
    return "just now"


def normalize_url(url):
    url = url.strip()
    if url and not url.endswith("/"):
        url += "/"
    return url


def http_port(server):
    """Port of the server's versionURL (each server's own HTTP port; the game port is always 39389)."""
    try:
        url = urllib.parse.urlsplit(server.get("versionURL", ""))
        return str(url.port or {"http": 80, "https": 443}.get(url.scheme, "-"))
    except ValueError:
        return "-"


def default_url(host):
    return f"http://{host}:8000/" if host else ""


def parse_cfg_text(text):
    """Reads hostname/versionURL/assetURL from pasted text or a whole cake.cfg.

    Accepts LF, CRLF or bare CR line endings; every other key is ignored."""
    found = {}
    canonical = {k.lower(): k for k in CFG_KEYS}
    for line in re.split(r"\r\n|\r|\n", text):
        key, sep, value = line.partition("=")
        key = canonical.get(key.strip().lower())
        if sep and key and key not in found:
            found[key] = value.strip()
    return found


def build_cake_preview(server, cake_path=None):
    """cake.cfg content with only the three connection keys replaced."""
    try:
        original = Path(cake_path).read_bytes().decode("utf-8", "surrogateescape")
        source = str(cake_path)
    except (OSError, TypeError):
        original, source = CAKE_TEMPLATE, "built-in template (game not configured - see Settings)"
    lines = original.splitlines(keepends=True)
    pending = dict.fromkeys(CFG_KEYS, True)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0]
        if key in pending and pending[key]:
            ending = line[len(line.rstrip("\r\n")):]
            lines[i] = f"{key}={server[key]}{ending}"
            pending[key] = False
    missing = [f"{k}={server[k]}\n" for k in CFG_KEYS if pending[k]]
    return "".join(missing + lines), source


def _fetch_json(url):
    """GET url -> parsed JSON. HTTPError means "reachable"; ValueError means "not JSON"."""
    with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT) as resp:
        return json.loads(resp.read(65536).decode("utf-8", "replace"))


def _name_from_motd(motd):
    """'Welcome to CompletePTCGO!' -> 'CompletePTCGO'."""
    msg = motd.get("message") if isinstance(motd, dict) else None
    if isinstance(msg, dict):
        msg = msg.get("en_US") or msg.get("en") or next(iter(msg.values()), "")
    if not isinstance(msg, str):
        return ""
    msg = re.sub(r"^\s*welcome to\s+(the\s+)?", "", msg.strip(), flags=re.I).strip(" !.")
    return msg[:40]


def _connect_ms(ip, port):
    """TCP connect time to ip:port in ms, or None when it does not answer."""
    start = time.perf_counter()
    try:
        with socket.create_connection((ip, port), timeout=PROBE_TIMEOUT):
            return round((time.perf_counter() - start) * 1000)
    except OSError:
        return None


def resolve(host):
    """hostname -> IP string (first address), or None."""
    try:
        return socket.getaddrinfo(host, GAME_TCP_PORT, type=socket.SOCK_STREAM)[0][4][0]
    except (OSError, IndexError, UnicodeError):
        return None


def ping_bars(ping):
    """Ping in ms (None = no answer) -> (bars 0-4, color)."""
    if ping is None:
        return 0, "#9e9e9e"
    return next((bars, color) for limit, bars, color in PING_BARS if ping <= limit)


def inspect(server):
    """Probes a server -> (status, name, net). See STATUS_STYLE for the statuses.

    net = {"ip": resolved address or None, "ping": TCP connect time in ms or None}.
    The ping is measured on the game port; if that is closed, on the HTTP port.

    A PTCGO server is recognised by <versionURL>config.json containing
    "serviceID": "pokemon_tcgo" (the original client config format that
    Spirit/CompletePTCGO reproduce); then /health (CompletePTCGO only) says
    whether it finished loading and motd.json gives a display name."""
    http_ok = is_ptcgo = False
    ready, name = None, ""
    ip = resolve(server["hostname"])
    ping = _connect_ms(ip, GAME_TCP_PORT) if ip else None
    tcp_ok = ping is not None
    base = server["versionURL"]
    if ip and not tcp_ok:
        url = urllib.parse.urlsplit(base)
        if url.hostname == server["hostname"]:
            try:
                ping = _connect_ms(ip, url.port or (443 if url.scheme == "https" else 80))
            except ValueError:  # invalid port in the URL
                pass
    net = {"ip": ip, "ping": ping}
    try:
        config = _fetch_json(base + "config.json")
        http_ok = True
        is_ptcgo = isinstance(config, dict) and config.get("serviceID") == "pokemon_tcgo"
    except urllib.error.HTTPError:
        http_ok = True
    except ValueError:
        http_ok = True  # answered, but not with JSON
    except OSError:
        pass
    if is_ptcgo:
        try:
            ready = bool(_fetch_json(base + "health").get("ready"))
        except urllib.error.HTTPError as e:
            ready = False if e.code == 503 else None  # 503 = still loading; 404 = plain Spirit
        except (OSError, ValueError, AttributeError):
            pass
        try:
            name = _name_from_motd(_fetch_json(base + "motd.json"))
        except (OSError, ValueError):
            pass
    if not http_ok and not tcp_ok:
        return "offline", "", {"ip": ip, "ping": None}
    if not is_ptcgo:
        return ("not_ptcgo" if http_ok else "partial"), "", net
    if ready is False:
        return "starting", name, net
    return ("online" if tcp_ok else "partial"), name, net


def probe(server):
    return inspect(server)[0]


def is_local(ip):
    """True for loopback/private addresses (reachable without internet)."""
    try:
        return ip is not None and not ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def has_internet(check_remote=True):
    """False when this computer has no route to the internet or (check_remote) cannot reach it."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(INTERNET_PROBES[0])  # UDP connect only picks a route; nothing is sent
    except OSError:
        return False
    if not check_remote:
        return True
    return any(_connect_ms(ip, port) is not None for ip, port in INTERNET_PROBES)


# --------------------------------------------------------------------------- #
# Server country (IP geolocation + flag image), cached in the config folder
# --------------------------------------------------------------------------- #
class GeoCache:
    """IP -> ISO country code. Thread-safe; lookups go to GEO_LOOKUP_URL once per IP."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.failed = {}  # IP -> time of the last failed lookup (retried after GEO_RETRY)
        try:
            self.data = dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            self.data = {}

    def country(self, ip):
        """Country code (e.g. "BR"), LOCAL_CC for private addresses, or None if unknown."""
        if not ip:
            return None
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return None
        if not addr.is_global:
            return LOCAL_CC
        with self.lock:
            entry = self.data.get(ip)
            if entry and time.time() - entry.get("ts", 0) < GEO_MAX_AGE:
                return entry.get("cc")
            if time.time() - self.failed.get(ip, 0) < GEO_RETRY:
                return entry.get("cc") if entry else None
        cc = None
        try:
            reply = _fetch_json(GEO_LOOKUP_URL.format(ip=ip))
            cc = reply.get("country") if isinstance(reply, dict) else None
        except (OSError, ValueError):
            pass
        with self.lock:
            if not (isinstance(cc, str) and re.fullmatch(r"[A-Z]{2}", cc)):
                self.failed[ip] = time.time()
                return entry.get("cc") if entry else None
            self.data[ip] = {"cc": cc, "ts": time.time()}
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
                tmp.replace(self.path)
            except OSError:
                pass
        return cc


def flag_file(cc):
    """Local PNG of the country's flag, downloaded once; None if unavailable."""
    if not cc or cc == LOCAL_CC:
        return None
    path = FLAGS_DIR / f"{cc.lower()}.png"
    if path.is_file():
        return path
    try:
        with urllib.request.urlopen(FLAG_URL.format(cc=cc.lower()), timeout=PROBE_TIMEOUT * 2) as resp:
            data = resp.read(65536)
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            return None
        FLAGS_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        return path
    except OSError:
        return None


# --------------------------------------------------------------------------- #
# Finding the game (read-only)
# --------------------------------------------------------------------------- #
def find_cake_cfg(path):
    """Resolves whatever the user picked (cake.cfg, the _Data folder, the game
    folder, the .exe or the macOS .app) to the cake.cfg file, or None."""
    if not path:
        return None
    p = Path(path).expanduser()
    if p.is_file():
        if p.name.lower() == "cake.cfg":
            return p
        return find_cake_cfg(p.parent) if p.suffix.lower() == ".exe" else None
    if not p.is_dir():
        return None
    for base in (p, p / INSTALL_DIR):
        for cand in [base / "cake.cfg", base / DATA_DIR / "cake.cfg"] + sorted(base.glob("*_Data/cake.cfg")):
            if cand.is_file():
                return cand
    if p.suffix.lower() == ".app":  # macOS bundle: Contents/Resources/Data/cake.cfg expected (unverified)
        for root, dirs, files in os.walk(p):
            if "cake.cfg" in files:
                return Path(root) / "cake.cfg"
            if len(Path(root).relative_to(p).parts) >= 4:
                dirs.clear()
    return None


def _wine_prefixes(home):
    prefixes = [home / ".wine"]
    for parent in (home / "Games", home / ".local/share/wineprefixes", home / ".local/share/lutris/prefixes"):
        if parent.is_dir():
            prefixes += sorted(d for d in parent.iterdir() if d.is_dir())
    return [p for p in prefixes if (p / "drive_c").is_dir()]


def autodetect(home=None, environ=None):
    """Known install locations that contain a cake.cfg (unique, in order)."""
    home = Path(home) if home else Path.home()
    environ = os.environ if environ is None else environ
    folders = []
    if IS_WINDOWS:
        appdata = Path(environ.get("APPDATA", home / "AppData/Roaming"))
        folders += sorted(appdata.glob("Pok*mon Trading Card Game Online"))
        for var in ("ProgramFiles", "ProgramFiles(x86)"):
            if environ.get(var):
                folders += sorted(Path(environ[var]).glob("Pok*mon Trading Card Game Online*"))
    elif IS_MAC:
        folders += [Path("/Applications") / MAC_APP, home / "Applications" / MAC_APP]
    else:
        for prefix in _wine_prefixes(home):
            drive = prefix / "drive_c"
            folders += sorted(drive.glob("users/*/AppData/Roaming/Pok*mon Trading Card Game Online"))
            folders += sorted(drive.glob("Program Files*/Pok*mon Trading Card Game Online*"))
    found = []
    for folder in folders:
        cake = find_cake_cfg(folder)
        if cake and cake.resolve() not in [f.resolve() for f in found]:
            found.append(cake)
    return found


def wine_candidates(home=None):
    """System wine plus Lutris wine runners."""
    home = Path(home) if home else Path.home()
    found = []
    system = shutil.which("wine")
    if system:
        found.append(system)
    found += [str(p) for p in sorted((home / ".local/share/lutris/runners/wine").glob("*/bin/wine"))]
    return found


def inspect_game(cake_path, servers=()):
    """Read-only report on a cake.cfg: a list of (level, label, detail) rows
    (level is 'ok', 'warn' or 'err') plus the values that were read."""
    rows, info = [], {"cake": None, "version": None, "conn": {}, "match": None,
                      "exe": None, "prefix": None, "head": ""}
    cake = find_cake_cfg(cake_path)
    if not cake:
        rows.append(("err", "cake.cfg", f"not found at {cake_path}" if cake_path else "no game location set"))
        return rows, info
    info["cake"] = cake
    try:
        text = cake.read_bytes().decode("utf-8", "replace")
    except OSError as e:
        rows.append(("err", "cake.cfg", f"found but not readable ({e.strerror})"))
        return rows, info
    rows.append(("ok", "cake.cfg", f"read OK ({len(text)} bytes): {cake}"))
    writable = os.access(cake, os.W_OK) and os.access(cake.parent, os.W_OK)
    rows.append(("ok" if writable else "err", "Writable",
                 "yes (checked permissions only, nothing written)" if writable
                 else "no - the launcher won't be able to switch servers"))
    m = re.search(r"version=([0-9.]+)", text)
    info["version"] = m.group(1) if m else None
    if info["version"] == EXPECTED_VERSION:
        rows.append(("ok", "Client version", info["version"]))
    else:
        rows.append(("warn", "Client version",
                     f"{info['version'] or 'unknown'} (servers expect {EXPECTED_VERSION})"))
    info["conn"] = parse_cfg_text(text)
    info["head"] = "\n".join(f"{k}={info['conn'].get(k, '(missing)')}" for k in CFG_KEYS)
    match = next((s["name"] for s in servers
                  if all(s.get(k) == info["conn"].get(k) for k in CFG_KEYS)), None)
    info["match"] = match
    host = info["conn"].get("hostname")
    if not host:
        rows.append(("warn", "Current server", "no hostname= line"))
    else:
        rows.append(("ok", "Current server", f"{match} ({host})" if match else f"{host} (not a saved server)"))
    app = next((p for p in cake.parents if p.suffix.lower() == ".app"), None)
    exe = app if app else cake.parent.parent / GAME_EXE
    if exe.exists():
        info["exe"] = exe
        rows.append(("ok", "Game executable", str(exe)))
    else:
        rows.append(("warn", "Game executable", f"not found next to {DATA_DIR}"))
    drive_c = next((p for p in cake.parents if p.name == "drive_c"), None)
    if drive_c:
        info["prefix"] = drive_c.parent
        rows.append(("ok", "Wine prefix", str(drive_c.parent)))
    return rows, info


# --------------------------------------------------------------------------- #
# Game icon (read from the user's own copy at runtime)
# --------------------------------------------------------------------------- #
def _png_from_rgba(width, height, rgba_rows):
    """Minimal PNG encoder for 8-bit RGBA rows (top to bottom)."""
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + row for row in rgba_rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _exe_icon_png(path):
    """Largest icon in a Windows .exe as PNG bytes (32-bit DIB or embedded PNG)."""
    d = Path(path).read_bytes()
    pe = struct.unpack_from("<I", d, 0x3C)[0]
    nsec, = struct.unpack_from("<H", d, pe + 6)
    optsz, = struct.unpack_from("<H", d, pe + 20)
    opt = pe + 24
    ddir = opt + (96 if struct.unpack_from("<H", d, opt)[0] == 0x10B else 112)
    res_rva, = struct.unpack_from("<I", d, ddir + 16)
    sections = [struct.unpack_from("<IIII", d, opt + optsz + i * 40 + 8) for i in range(nsec)]

    def off(rva):
        for vsize, va, rsize, raw in sections:
            if va <= rva < va + max(vsize, rsize):
                return rva - va + raw
        raise ValueError("bad RVA")

    base = off(res_rva)

    def entries(o):
        count = sum(struct.unpack_from("<HH", d, o + 12))
        return [struct.unpack_from("<II", d, o + 16 + i * 8) for i in range(count)]

    def leaf(ptr):
        while ptr & 0x80000000:
            ptr = entries(base + (ptr & 0x7FFFFFFF))[0][1]
        rva, size = struct.unpack_from("<II", d, base + ptr)
        return d[off(rva):off(rva) + size]

    icons, groups = {}, []
    for rtype, ptr in entries(base):
        if rtype in (3, 14):  # RT_ICON, RT_GROUP_ICON
            for name, p2 in entries(base + (ptr & 0x7FFFFFFF)):
                if rtype == 3:
                    icons[name] = leaf(p2)
                else:
                    groups.append(leaf(p2))
    best = None
    for grp in groups:
        for i in range(struct.unpack_from("<H", grp, 4)[0]):
            w, h, _, _, _, bpp, _, icon_id = struct.unpack_from("<BBBBHHIH", grp, 6 + i * 14)
            key = ((w or 256) * (h or 256), bpp)
            if icon_id in icons and (best is None or key > best[0]):
                best = (key, icons[icon_id])
    if not best:
        raise ValueError("no icon")
    img = best[1]
    if img[:8] == b"\x89PNG\r\n\x1a\n":
        return img
    hsize, w, h2, _, bpp = struct.unpack_from("<IiiHH", img, 0)
    if bpp != 32:
        raise ValueError(f"{bpp}-bit icon not supported")
    h, stride = h2 // 2, w * 4
    rows = []
    for y in range(h - 1, -1, -1):  # DIB rows are bottom-up, BGRA
        bgra = img[hsize + y * stride: hsize + (y + 1) * stride]
        row = bytearray(bgra)
        row[0::4], row[2::4] = bgra[2::4], bgra[0::4]
        rows.append(bytes(row))
    return _png_from_rgba(w, h, rows)


def _icns_png(app):
    """Largest PNG inside the .app's .icns (macOS, unverified)."""
    res = Path(app) / "Contents/Resources"
    best = b""
    for icns in sorted(res.glob("*.icns")):
        d = icns.read_bytes()
        pos = 8
        while pos + 8 <= len(d):
            size, = struct.unpack_from(">I", d, pos + 4)
            if size < 8:
                break
            data = d[pos + 8:pos + size]
            if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) > len(best):
                best = data
            pos += size
    if not best:
        raise ValueError("no PNG icon in .icns")
    return best


def extract_game_icon(exe, dest=GAME_ICON_FILE):
    """Writes the game's icon to dest (cached by source path and mtime). Returns dest or None."""
    try:
        exe = Path(exe)
        stamp = f"{exe}|{exe.stat().st_mtime_ns}"
        marker = dest.with_suffix(".source")
        if dest.is_file() and marker.is_file() and marker.read_text(encoding="utf-8") == stamp:
            return dest
        png = _icns_png(exe) if exe.suffix.lower() == ".app" else _exe_icon_png(exe)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(png)
        marker.write_text(stamp, encoding="utf-8")
        return dest
    except (OSError, ValueError, struct.error, IndexError):
        return None


def resource_path(name):
    """Files shipped next to the script (or inside a PyInstaller bundle)."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / name


DESKTOP_FILE = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "applications/ptcgo-launcher.desktop"
DESKTOP_MARKER = "X-Libre-TCG-Launcher=true"


def update_desktop_entry(name, icon):
    """Linux: keeps the launcher's own menu entry in sync (only if it carries our marker)."""
    if not IS_LINUX or not DESKTOP_FILE.is_file():
        return
    try:
        text = DESKTOP_FILE.read_text(encoding="utf-8")
        if DESKTOP_MARKER not in text:
            return
        new = re.sub(r"(?m)^Name=.*$", f"Name={name}", text)
        new = re.sub(r"(?m)^Icon=.*$", f"Icon={icon}", new)
        if new != text:
            DESKTOP_FILE.write_text(new, encoding="utf-8")
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Switching servers and starting the game
# --------------------------------------------------------------------------- #
def backup_path(cake):
    return cake.with_name(cake.name + BACKUP_SUFFIX)


def write_cake_cfg(cake, server):
    """Backs up cake.cfg once, rewrites only the connection lines atomically and
    reads the file back to confirm. Returns the backup path."""
    cake = Path(cake)
    backup = backup_path(cake)
    if not backup.exists():
        shutil.copy2(cake, backup)
    text, _ = build_cake_preview(server, cake)
    tmp = cake.with_name(cake.name + ".tmp")
    tmp.write_bytes(text.encode("utf-8", "surrogateescape"))
    os.replace(tmp, cake)
    written = parse_cfg_text(cake.read_bytes().decode("utf-8", "replace"))
    if any(written.get(k) != server[k] for k in CFG_KEYS):
        raise OSError("cake.cfg was written but reads back differently")
    return backup


def restore_cake_cfg(cake):
    cake = Path(cake)
    shutil.copy2(backup_path(cake), cake)


def parse_env(text):
    env = {}
    for line in text.splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#"):
            env[key.strip()] = value.strip()
    return env


def launch_game(info, settings):
    """Starts the client. Returns (short description, process); the process is None
    when it can't be tracked (macOS 'open')."""
    exe = info.get("exe")
    if not exe:
        raise OSError("game executable not found - check Settings")
    exe = Path(exe)
    if IS_MAC:
        subprocess.Popen(["open", str(exe)])
        return f"open {exe.name}", None
    if IS_WINDOWS:
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        proc = subprocess.Popen([str(exe)], cwd=str(exe.parent), creationflags=flags)
        return exe.name, proc
    wine = settings["wine_binary"] or shutil.which("wine")
    if not wine:
        raise OSError("Wine not found - set the Wine executable in Settings")
    env = dict(os.environ)
    prefix = settings["wine_prefix"] or (str(info["prefix"]) if info.get("prefix") else "")
    if prefix:
        env["WINEPREFIX"] = prefix
    env.update(parse_env(settings["wine_env"]))
    _wine_dll_overrides(env, exe.parent)
    # Own session/process group, so stop_game() can end the game and its Wine children together.
    proc = subprocess.Popen([wine, str(exe)], cwd=str(exe.parent), env=env, start_new_session=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return f"{Path(wine).name} {exe.name}", proc


def game_running(proc):
    return proc is not None and proc.poll() is None


def stop_game(proc, timeout=5):
    """Ends a game started by launch_game: politely first, then forcefully."""
    if not game_running(proc):
        return
    try:
        if IS_WINDOWS:
            proc.terminate()
        else:
            os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout)
    except subprocess.TimeoutExpired:
        if IS_WINDOWS:
            proc.kill()
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait(2)
    except ProcessLookupError:
        pass


# --------------------------------------------------------------------------- #
# Client mods (BepInEx 5 + plugins required by the server)
# --------------------------------------------------------------------------- #
# A server that requires mods publishes <versionURL>client-mods.json:
#   {"bepinex": "5.4.23.6", "mods": [{"guid", "name", "version", "file", "url", "sha256"}]}
# Nothing is downloaded without the user's consent. Downloads are checked against
# the SHA-256 (BepInEx: pinned below; mods: from the server's list) before use.
BEPINEX_VERSION = "5.4.23.6"
BEPINEX_URL = ("https://github.com/BepInEx/BepInEx/releases/download/"
               "v5.4.23.6/BepInEx_win_x86_5.4.23.6.zip")
BEPINEX_SHA256 = "a4024dafaca5d3784097e34b3c2921415030c0b461e52f30053ed8914be9622d"
BEPINEX_ROOT_FILES = ("winhttp.dll", "doorstop_config.ini", ".doorstop_version", "changelog.txt")
BEPINEX_DIR = "BepInEx"
BEPINEX_RECORD = "launcher-installed.json"   # in BepInEx/: files the launcher put in the game folder
MODS_RECORD = ".launcher-mods.json"          # in BepInEx/plugins/: mods the launcher manages
DISABLED_DIR = "plugins.disabled"            # in BepInEx/: launcher mods not used by the current server
MODS_FILE = "client-mods.json"
MODS_CACHE_DIR = CONFIG_DIR / "mods"         # downloads, kept so switching servers needs no re-download
MOD_PREFS_FILE = CONFIG_DIR / "mods.json"    # client mods the player added + optional mods per server
# Optional client mods ("+ Add Mods"). Same format as client-mods.json, plus "description".
# A GitHub-hosted index for now; LIBRETCG_MODS_CATALOG overrides it (e.g. a website later).
MODS_CATALOG_URL = os.environ.get(
    "LIBRETCG_MODS_CATALOG",
    "https://raw.githubusercontent.com/LibreSoldier/libre-tcg-mods/main/catalog.json")
MOD_META = "mod.json"                         # metadata stored next to each cached mod file
DOWNLOAD_LIMIT = 64 * 1024 * 1024
DOWNLOAD_TIMEOUT = 30
# Without this the game drops BepInEx's manager object and plugins never draw anything.
BEPINEX_CFG_LINE = "HideManagerGameObject = true"

_GUID_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_FILE_RE = re.compile(r"^[A-Za-z0-9_.\- ]+\.dll$")


def mods_game_dir(info):
    """Folder that gets BepInEx (next to the .exe), or None (macOS .app: not supported yet)."""
    exe = info.get("exe")
    if not exe or Path(exe).suffix.lower() != ".exe":
        return None
    return Path(exe).parent


def bepinex_state(game_dir):
    """'installed', 'missing' or 'partial'."""
    game_dir = Path(game_dir)
    needed = [game_dir / "winhttp.dll", game_dir / "doorstop_config.ini",
              game_dir / BEPINEX_DIR / "core" / "BepInEx.Preloader.dll"]
    present = sum(p.is_file() for p in needed)
    return "installed" if present == len(needed) else ("missing" if present == 0 else "partial")


def validate_mods_list(data):
    """Checks a server's client-mods.json. Returns it, or raises ValueError."""
    if not isinstance(data, dict) or not isinstance(data.get("mods"), list):
        raise ValueError('expected an object with a "mods" list')
    for mod in data["mods"]:
        if not isinstance(mod, dict):
            raise ValueError("mod entry is not an object")
        for key in ("guid", "name", "version", "file", "url", "sha256"):
            if not isinstance(mod.get(key), str) or not mod[key].strip():
                raise ValueError(f'mod entry without "{key}"')
        if not _GUID_RE.match(mod["guid"]):
            raise ValueError(f"invalid mod id {mod['guid']!r}")
        if not _FILE_RE.match(mod["file"]):
            raise ValueError(f"invalid file name {mod['file']!r} for {mod['guid']}")
        if not _SHA256_RE.match(mod["sha256"]):
            raise ValueError(f"invalid SHA-256 for {mod['guid']}")
        if urllib.parse.urlsplit(mod["url"]).scheme not in ("http", "https"):
            raise ValueError(f"invalid download URL for {mod['guid']}")
        if not isinstance(mod.get("optional", False), bool):
            raise ValueError(f'"optional" must be true or false for {mod["guid"]}')
        if not isinstance(mod.get("description", ""), str):
            raise ValueError(f'"description" must be text for {mod["guid"]}')
    if len({m["guid"] for m in data["mods"]}) != len(data["mods"]):
        raise ValueError("the same mod is listed twice")
    return data


def _parse_mods_json(raw):
    """A mod list from a response body, or None when the body isn't one. Many servers
    answer every unknown path with 200 and '{}' or an HTML page: that means "no mods",
    not an error. Only a body with a "mods" key is a list, and then it must be valid."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or "mods" not in data:
        return None
    return validate_mods_list(data)


def _fetch_mods_json(url):
    """GET a client-mods.json-style list. None when there is none (404 or not a mod
    list); OSError (network) / ValueError (a broken mod list) otherwise."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"LibreTCGLauncher/{APP_VERSION}"})
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT * 2) as resp:
            raw = resp.read(1024 * 1024)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise OSError(f"{url}: HTTP {e.code}") from e
    return _parse_mods_json(raw)


def fetch_catalog(url=None):
    """Optional client mods offered by "+ Add Mods" (empty list if the catalog is missing)."""
    data = _fetch_mods_json(url or MODS_CATALOG_URL)
    return data["mods"] if data else []


def fetch_client_mods(server):
    """The server's mod list, or None when it requires none (no client-mods.json).
    Raises OSError (network) or ValueError (bad list)."""
    return _fetch_mods_json(normalize_url(server["versionURL"]) + MODS_FILE)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download_verified(url, sha256, dest):
    """Downloads url to dest, keeping it only if its SHA-256 matches. Reuses a
    matching file already at dest. Returns dest."""
    dest = Path(dest)
    if dest.is_file() and sha256_file(dest) == sha256.lower():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    h, size = hashlib.sha256(), 0
    req = urllib.request.Request(url, headers={"User-Agent": f"LibreTCGLauncher/{APP_VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as resp, open(tmp, "wb") as out:
            for chunk in iter(lambda: resp.read(1 << 16), b""):
                size += len(chunk)
                if size > DOWNLOAD_LIMIT:
                    raise OSError(f"{url}: file is larger than {DOWNLOAD_LIMIT // (1024 * 1024)} MB")
                h.update(chunk)
                out.write(chunk)
        if h.hexdigest() != sha256.lower():
            raise OSError(f"{url}: downloaded file does not match its SHA-256 - not installed")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def _ensure_bepinex_cfg(game_dir):
    cfg = Path(game_dir) / BEPINEX_DIR / "config" / "BepInEx.cfg"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    text = cfg.read_text(encoding="utf-8") if cfg.is_file() else ""
    if re.search(r"^HideManagerGameObject\s*=", text, flags=re.M):
        text = re.sub(r"^HideManagerGameObject\s*=.*$", BEPINEX_CFG_LINE, text, flags=re.M)
    elif "[Chainloader]" in text:
        text = text.replace("[Chainloader]", "[Chainloader]\n\n" + BEPINEX_CFG_LINE, 1)
    else:
        text = (text + "\n" if text else "") + "[Chainloader]\n\n" + BEPINEX_CFG_LINE + "\n"
    cfg.write_text(text, encoding="utf-8")


def install_bepinex(game_dir):
    """Downloads the official BepInEx (pinned SHA-256) and unpacks it next to the game .exe."""
    game_dir = Path(game_dir)
    archive = download_verified(BEPINEX_URL, BEPINEX_SHA256,
                                MODS_CACHE_DIR / "bepinex" / Path(urllib.parse.urlsplit(BEPINEX_URL).path).name)
    written = []
    with zipfile.ZipFile(archive) as zf:
        for item in zf.infolist():
            name = item.filename.replace("\\", "/")
            parts = Path(name).parts
            if item.is_dir() or ".." in parts or name.startswith("/"):
                continue
            if not (name in BEPINEX_ROOT_FILES or name.startswith(BEPINEX_DIR + "/core/")):
                continue
            target = game_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(item) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            written.append(name)
    _ensure_bepinex_cfg(game_dir)
    record = game_dir / BEPINEX_DIR / BEPINEX_RECORD
    record.write_text(json.dumps({"version": BEPINEX_VERSION, "files": sorted(written)}, indent=2),
                      encoding="utf-8")
    return written


def remove_bepinex(game_dir):
    """Removes BepInEx from the game folder. Plugins the launcher didn't install are
    kept (in BepInEx/plugins). Returns the list of kept plugin entries."""
    game_dir = Path(game_dir)
    bep = game_dir / BEPINEX_DIR
    managed = set(read_mods_record(game_dir))
    plugins = bep / "plugins"
    kept = sorted(p.name for p in plugins.iterdir()
                  if p.name != MODS_RECORD and p.name not in managed) if plugins.is_dir() else []
    for name in BEPINEX_ROOT_FILES:
        (game_dir / name).unlink(missing_ok=True)
    if not bep.is_dir():
        return kept
    for child in bep.iterdir():
        if child.name == "plugins" and kept:
            for entry in child.iterdir():
                if entry.name not in kept:
                    shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
        elif child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    if not kept:
        bep.rmdir()
    return kept


def read_mods_record(game_dir):
    """{guid: {"version", "file", "sha256", "name"}} of the mods the launcher installed."""
    try:
        data = json.loads((Path(game_dir) / BEPINEX_DIR / "plugins" / MODS_RECORD).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_mods_record(game_dir, record):
    path = Path(game_dir) / BEPINEX_DIR / "plugins" / MODS_RECORD
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")


def read_plugin_info(path):
    """(guid, name, version) declared by a BepInEx plugin DLL's [BepInPlugin(guid, name, version)]
    attribute, or None. Reads the attribute's serialized arguments (prolog 01 00, then three
    length-prefixed UTF-8 strings) without loading the assembly."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    for match in re.finditer(rb"\x01\x00(?=[\x01-\x7f])", data):
        pos, values = match.end(), []
        for _ in range(3):
            size = data[pos] if pos < len(data) else 0
            if not 0 < size < 0x80:
                break
            values.append(data[pos + 1:pos + 1 + size])
            pos += 1 + size
        if len(values) != 3:
            continue
        try:
            guid, name, version = (v.decode("utf-8") for v in values)
        except UnicodeDecodeError:
            continue
        if _GUID_RE.match(guid) and re.fullmatch(r"\d+(\.\d+){1,3}", version):
            return guid, name, version
    return None


def mod_cache_path(mod):
    return MODS_CACHE_DIR / mod["guid"] / mod["sha256"].lower()[:16] / mod["file"]


_META_KEYS = ("guid", "name", "version", "file", "url", "sha256", "description")


def is_cached(mod):
    path = mod_cache_path(mod)
    return path.is_file() and sha256_file(path) == mod["sha256"].lower()


def cache_mod(mod, source_file=None):
    """Puts a verified copy of the mod in the launcher's cache (downloading it, or copying
    source_file for "Install from file…") and records its metadata. Returns the file path."""
    path = mod_cache_path(mod)
    if source_file is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_file, path)
        if sha256_file(path) != mod["sha256"].lower():
            path.unlink()
            raise OSError(f"{source_file}: file changed while it was copied")
    else:
        download_verified(mod["url"], mod["sha256"], path)
    meta = {k: mod[k] for k in _META_KEYS if k in mod}
    meta["sha256"] = meta["sha256"].lower()
    (path.parent / MOD_META).write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return path


def mod_inventory():
    """{guid: [metadata of each cached version]} - every mod the launcher has downloaded."""
    found = {}
    for meta_file in sorted(MODS_CACHE_DIR.glob(f"*/*/{MOD_META}")):
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(meta, dict) and meta.get("guid") == meta_file.parent.parent.name \
                and (meta_file.parent / meta.get("file", "")).is_file():
            found.setdefault(meta["guid"], []).append(meta)
    return found


def forget_mod(guid, game_dir=None):
    """Deletes a launcher mod everywhere: cache and (if given) the game folder."""
    if not _GUID_RE.match(guid):
        raise ValueError(f"invalid mod id {guid!r}")
    shutil.rmtree(MODS_CACHE_DIR / guid, ignore_errors=True)
    if game_dir:
        game_dir = Path(game_dir)
        for base in (game_dir / BEPINEX_DIR / "plugins", game_dir / BEPINEX_DIR / DISABLED_DIR):
            shutil.rmtree(base / guid, ignore_errors=True)
        record = read_mods_record(game_dir)
        if record.pop(guid, None) is not None:
            _write_mods_record(game_dir, record)


def _version_key(version):
    return tuple(int(n) for n in re.findall(r"\d+", str(version)))


def mod_status(mod, inventory):
    """(status, installed version) of a mod the server lists, from what is cached:
    'Installed' (this exact file), 'Outdated' (another version) or 'Not Installed'."""
    versions = inventory.get(mod["guid"], [])
    if any(v.get("sha256") == mod["sha256"].lower() for v in versions):
        return "Installed", mod["version"]
    if versions:
        newest = max(versions, key=lambda v: _version_key(v.get("version", "")))
        return "Outdated", newest.get("version", "?")
    return "Not Installed", ""


def server_key(server):
    return normalize_url(server.get("versionURL", ""))


class ModPrefs:
    """The player's mod choices: client mods they added (used on every server) and,
    per server, the optional server dependencies they turned on or were already offered."""

    def __init__(self, path=None):
        self.path = Path(path or MOD_PREFS_FILE)
        self.client = {}    # guid -> mod entry
        self.optional = {}  # server key -> [guid] turned on
        self.offered = {}   # server key -> [guid] already shown on Connect
        self.client_off = []  # client mods the player disabled (kept, but not put in the game)
        self.known = {}     # server key -> [{guid, version, sha256, optional}] last read from it
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.client = dict(data.get("client_mods", {}))
            self.optional = {k: list(v) for k, v in data.get("optional", {}).items()}
            self.offered = {k: list(v) for k, v in data.get("offered", {}).items()}
            self.client_off = list(data.get("client_off", []))
            self.known = {k: list(v) for k, v in data.get("known_lists", {}).items()}
        except (OSError, ValueError, AttributeError):
            pass

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"client_mods": self.client, "optional": self.optional,
                                   "offered": self.offered, "client_off": self.client_off,
                                   "known_lists": self.known}, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def optional_on(self, key, guid):
        return guid in self.optional.get(key, [])

    def set_optional(self, key, guid, on):
        guids = [g for g in self.optional.get(key, []) if g != guid]
        if on:
            guids.append(guid)
        self.optional[key] = guids

    def mark_offered(self, key, guids):
        self.offered[key] = sorted(set(self.offered.get(key, [])) | set(guids))

    def client_on(self, guid):
        return guid in self.client and guid not in self.client_off

    def set_client_on(self, guid, on):
        self.client_off = sorted(g for g in self.client_off if g != guid)
        if not on:
            self.client_off.append(guid)

    def remember_list(self, key, mods_list):
        """Keeps what a server asked for, so Show All can tell which servers use a mod
        even while they are offline. None (no list) is remembered as an empty list."""
        self.known[key] = [{"guid": m["guid"], "version": m["version"], "sha256": m["sha256"].lower(),
                            "optional": bool(m.get("optional"))} for m in (mods_list or {}).get("mods", [])]


def remember_server_list(server, mods_list):
    prefs = ModPrefs()
    key = server_key(server)
    before = prefs.known.get(key)
    prefs.remember_list(key, mods_list)
    if prefs.known[key] != before:
        prefs.save()


def mod_origins(guid, servers, prefs, inventory):
    """For Show All: (origin, right version) of a mod across the saved servers.
    origin = the one server that requires it, "Multiple", "<name> (optional)" when only
    optional, or "-" when no server lists it. right = "Yes" if the launcher has the exact
    version every listing server asks for, "No" otherwise, "-" when no server lists it."""
    required, optional, hashes = [], [], set()
    for server in servers:
        for entry in prefs.known.get(server_key(server), []):
            if entry["guid"] == guid:
                (optional if entry.get("optional") else required).append(server["name"])
                hashes.add(entry["sha256"])
    names = required or optional
    if not names:
        return "-", "-"
    origin = names[0] if len(set(names)) == 1 else "Multiple"
    if not required:
        origin += " (optional)"
    have = {v.get("sha256", "").lower() for v in inventory.get(guid, [])}
    return origin, "Yes" if hashes <= have else "No"


def desired_mods(mods_list, key, prefs):
    """Mods the game should have on this server: its required mods, the optional ones the
    player turned on, and the player's client mods (the server's entry wins on a clash)."""
    listed = (mods_list or {}).get("mods", [])
    wanted = [m for m in listed if not m.get("optional") or prefs.optional_on(key, m["guid"])]
    taken = {m["guid"] for m in listed}
    wanted += [m for g, m in sorted(prefs.client.items()) if g not in taken and prefs.client_on(g)]
    return wanted


def new_optional_offers(mods_list, key, prefs):
    """Optional server dependencies not yet offered to the player for this server."""
    return [m for m in (mods_list or {}).get("mods", [])
            if m.get("optional") and m["guid"] not in prefs.offered.get(key, [])
            and not prefs.optional_on(key, m["guid"])]


def plan_mod_sync(wanted, game_dir):
    """What Connect has to do so the game has exactly the wanted mods (see desired_mods).

    Returns {"bepinex": bool (install needed), "install": [(mod, old_version or None)],
    "disable": [guid], "download": [mod] (not cached yet: needs the user's consent)}."""
    game_dir = Path(game_dir)
    record = read_mods_record(game_dir)
    wanted = list(wanted or [])
    plan = {"bepinex": bool(wanted) and bepinex_state(game_dir) != "installed",
            "install": [], "disable": [], "download": []}
    for mod in wanted:
        have = record.get(mod["guid"])
        active = game_dir / BEPINEX_DIR / "plugins" / mod["guid"] / mod["file"]
        if have and have.get("sha256", "").lower() == mod["sha256"].lower() and active.is_file():
            continue
        plan["install"].append((mod, have.get("version") if have else None))
        if not is_cached(mod):
            plan["download"].append(mod)
    wanted_ids = {m["guid"] for m in wanted}
    plan["disable"] = sorted(g for g in record
                             if g not in wanted_ids
                             and (game_dir / BEPINEX_DIR / "plugins" / g).exists())
    return plan


def plan_needs_consent(plan):
    return plan["bepinex"] or bool(plan["download"])


def plan_is_empty(plan):
    return not (plan["bepinex"] or plan["install"] or plan["disable"])


def apply_mod_sync(plan, game_dir):
    """Carries out plan_mod_sync's plan (downloads included). Mods that belong to
    other servers are moved to BepInEx/plugins.disabled, never deleted."""
    game_dir = Path(game_dir)
    if plan["bepinex"]:
        install_bepinex(game_dir)
    plugins = game_dir / BEPINEX_DIR / "plugins"
    disabled = game_dir / BEPINEX_DIR / DISABLED_DIR
    record = read_mods_record(game_dir)
    for mod, _old in plan["install"]:
        cached = cache_mod(mod) if not is_cached(mod) else mod_cache_path(mod)
        target = plugins / mod["guid"]
        if target.exists():
            shutil.rmtree(target)
        shutil.rmtree(disabled / mod["guid"], ignore_errors=True)
        target.mkdir(parents=True)
        shutil.copy2(cached, target / mod["file"])
        record[mod["guid"]] = {"name": mod["name"], "version": mod["version"],
                               "file": mod["file"], "sha256": mod["sha256"].lower()}
    for guid in plan["disable"]:
        disabled.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(disabled / guid, ignore_errors=True)
        os.replace(plugins / guid, disabled / guid)
        record.pop(guid, None)
    _write_mods_record(game_dir, record)


def _wine_dll_overrides(env, game_dir):
    """Adds winhttp=n,b (loads BepInEx's doorstop) to WINEDLLOVERRIDES when BepInEx is installed."""
    if not game_dir or bepinex_state(game_dir) != "installed":
        return
    current = env.get("WINEDLLOVERRIDES", "")
    if not re.search(r"(^|[;,])\s*winhttp\s*=", current):
        env["WINEDLLOVERRIDES"] = f"{current};winhttp=n,b" if current else "winhttp=n,b"


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #
class Store:
    def __init__(self, path):
        self.path = path
        self.fallback_enabled = False
        self.servers = []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.fallback_enabled = bool(data.get("fallback_enabled", False))
            self.servers = list(data.get("servers", []))
        except (OSError, ValueError):
            pass

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"fallback_enabled": self.fallback_enabled,
                                   "servers": self.servers}, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def find(self, name):
        return next((s for s in self.servers if s["name"] == name), None)


class Settings:
    DEFAULTS = {"game_path": "", "wine_binary": "", "wine_prefix": "", "wine_env": "WINEDEBUG=-all",
                "launch_game": True, "close_after_launch": False, "show_country": True}

    def __init__(self, path):
        self.path = path
        self.exists = path.is_file()
        self.data = dict(self.DEFAULTS)
        try:
            self.data.update(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass

    def __getitem__(self, key):
        return self.data.get(key, self.DEFAULTS.get(key, ""))

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        self.exists = True


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
class LauncherApp:
    def __init__(self, root):
        self.root = root
        self.store = Store(SERVERS_FILE)
        self.settings = Settings(SETTINGS_FILE)
        self.status = {}          # server name -> status
        self.net = {}             # server name -> {"ip", "ping", "cc"}
        self.probing = set()      # server names whose background test has not finished
        self.internet = True      # False = this computer is offline (see has_internet)
        self.probing_internet = False
        self.geo = GeoCache(GEO_FILE)
        self.flags = {}           # country code -> PhotoImage (None = unavailable)
        self.row_icons = {}       # (status, cc, bars, color) -> composite PhotoImage
        self.events = queue.Queue()
        self.windows = {}         # one window per kind (Settings, Paste Info, Add Mods, ...)
        self.game_proc = None     # game started by this launcher; closed together with it
        self.editing = False
        self.auto_urls = ("", "")  # last auto-filled (versionURL, assetURL)

        self._icon_path = self._icon_img = None
        self.current_name = None  # saved server shown in the form (None = new server)
        root.title(APP_NAME)
        root.minsize(640, 0)
        self._build()
        self._refresh_server_lists()
        self._select(self.store.servers[0]["name"] if self.store.servers else None)
        self.root.after(100, self._drain_events)
        root.protocol("WM_DELETE_WINDOW", self.quit)
        self.root.after(2000, self._reap_game)
        if not IS_WINDOWS:  # logout / kill: still take the game down with the launcher
            for sig in (signal.SIGTERM, signal.SIGHUP):
                signal.signal(sig, lambda *_: self.root.after(0, self.quit, False))
        self.root.after(STATUS_REFRESH_MS, self._tick)
        self._first_run_detect()
        self._refresh_game_line()
        self.test_all()

    def single_window(self, key, create):
        """Opens the window that create() builds (it returns the Toplevel) only if that kind
        isn't open yet; otherwise brings the open one to the front. Returns the window."""
        win = self.windows.get(key)
        if win is not None and win.winfo_exists():
            win.deiconify()
            win.lift()
            win.focus_force()
            return win
        win = self.windows[key] = create()
        return win

    def _first_run_detect(self):
        if self.settings.exists:
            return
        found = autodetect()
        if len(found) == 1:
            self.settings.data["game_path"] = str(found[0])
            self.settings.save()
            self._status("Game found automatically - see Settings… for details.")
        elif found:
            self._status(f"{len(found)} PTCGO installs found - pick one in Settings…")
        else:
            self._status("PTCGO not found automatically - set its location in Settings…")

    def _cake_path(self):
        return find_cake_cfg(self.settings["game_path"])

    def _apply_branding(self, info):
        """Libre's logo/name until the game is found; then the game's own icon and 'PTCGO Launcher'."""
        global APP_NAME
        icon = extract_game_icon(info["exe"]) if info.get("exe") else None
        APP_NAME = GAME_NAME if icon else BASE_NAME
        icon = icon or resource_path("logo.png")
        self.root.title(APP_NAME)
        if icon != self._icon_path and icon.is_file():
            try:
                self._icon_img = tk.PhotoImage(file=str(icon))
                self.root.iconphoto(True, self._icon_img)
                self._icon_path = icon
            except tk.TclError:
                pass
        update_desktop_entry(APP_NAME, icon)

    def _refresh_game_line(self):
        rows, info = inspect_game(self.settings["game_path"], self.store.servers)
        self._apply_branding(info)
        if not info["cake"]:
            self.game_lbl.configure(text="Game: ✗ not configured - open Settings…", foreground="#c62828")
            return
        ok = info["version"] == EXPECTED_VERSION
        current = info["match"] or info["conn"].get("hostname") or "?"
        self.game_lbl.configure(
            text=f"Game: {'✓' if ok else '⚠'} {info['version'] or 'unknown version'} · currently → {current}",
            foreground="#2e7d32" if ok else "#b26a00")

    # ---------- layout ----------
    def _build(self):
        pad = {"padx": 8, "pady": 4}
        outer = ttk.Frame(self.root, padding=10)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)

        head = ttk.Frame(outer)
        head.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(head, text="Close the game before connecting - it reads cake.cfg only at startup.",
                  foreground="#666").pack(side="left")
        ttk.Button(head, text="Settings…", command=self.open_settings).pack(side="right")
        self.inet_lbl = ttk.Label(head, text="", foreground="#c62828")
        self.inet_lbl.pack(side="right", padx=(0, 10))

        # Tabs: Servers (the launcher opens here) and Mods
        self.tabs = ttk.Notebook(outer)
        self.tabs.grid(row=1, column=0, sticky="nsew")
        main = ttk.Frame(self.tabs, padding=(6, 8, 6, 2))
        main.columnconfigure(0, weight=1)
        self.tabs.add(main, text="Servers")
        self.mods_tab = ModsTab(self, self.tabs)
        self.tabs.add(self.mods_tab.frame, text="Mods")
        self.tabs.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        # Saved servers
        top = ttk.LabelFrame(main, text="Saved Servers", padding=8)
        top.grid(row=1, column=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        self.combo = ttk.Combobox(top, state="readonly")
        self.combo.grid(row=0, column=0, sticky="ew")
        self.combo.bind("<<ComboboxSelected>>", lambda e: self._select(self.combo.get()))
        ttk.Button(top, text="+ Add Server", command=self.add_server).grid(row=0, column=1, padx=(6, 0))
        self.dot = tk.Label(top, text="●", font=("TkDefaultFont", 14))
        self.dot.grid(row=0, column=2, padx=(8, 2))
        self.status_lbl = ttk.Label(top, width=24)
        self.status_lbl.grid(row=0, column=3, sticky="w")
        self.net_lbl = ttk.Label(top, compound="left", width=16)  # flag + signal bars + ping
        self.net_lbl.grid(row=0, column=4, sticky="w")
        self.last_lbl = ttk.Label(top, text="Last Played: -")
        self.last_lbl.grid(row=1, column=0, columnspan=5, sticky="w", pady=(4, 0))
        self.game_lbl = ttk.Label(top, text="Game: -")
        self.game_lbl.grid(row=2, column=0, columnspan=5, sticky="w", pady=(2, 0))

        # Connection fields
        conn = ttk.LabelFrame(main, text="Connection", padding=8)
        conn.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        conn.columnconfigure(1, weight=1)
        self.vars = {k: tk.StringVar() for k in ("name",) + CFG_KEYS}
        labels = {"name": "Name (optional)", "hostname": "hostname",
                  "versionURL": "versionURL", "assetURL": "assetURL"}
        self.entries = {}
        for i, key in enumerate(("name",) + CFG_KEYS):
            ttk.Label(conn, text=labels[key]).grid(row=i, column=0, sticky="w", **pad)
            entry = ttk.Entry(conn, textvariable=self.vars[key])
            entry.grid(row=i, column=1, sticky="ew", **pad)
            self.entries[key] = entry
        self.vars["hostname"].trace_add("write", self._on_hostname_change)

        # Buttons
        bar = ttk.Frame(main)
        bar.grid(row=3, column=0, sticky="ew", pady=8)
        self.btn_connect = ttk.Button(bar, text="Connect", command=self.connect)
        self.btn_connect.pack(side="left")
        self.btn_save = ttk.Button(bar, text="Save", command=self.save)
        self.btn_save.pack(side="left", padx=(6, 0))
        self.btn_edit = ttk.Button(bar, text="Edit", command=self.toggle_edit)
        self.btn_edit.pack(side="left", padx=(6, 0))
        self.btn_delete = ttk.Button(bar, text="Delete", command=self.delete)
        self.btn_delete.pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Test status", command=self.test_all).pack(side="left", padx=(6, 0))

        # Sharing a server: as text (clipboard) or as a .cfg file
        share = ttk.Frame(main)
        share.grid(row=4, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(share, text="Share:").pack(side="left")
        ttk.Button(share, text="Paste Info…", command=self.paste_server).pack(side="left", padx=(6, 0))
        ttk.Button(share, text="Copy Info", command=self.copy_server).pack(side="left", padx=(6, 0))
        ttk.Separator(share, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Button(share, text="Import File…", command=self.import_file).pack(side="left")
        ttk.Button(share, text="Export File…", command=self.export).pack(side="left", padx=(6, 0))

        # Fallback
        fb = ttk.LabelFrame(main, text="Fallback", padding=8)
        fb.grid(row=5, column=0, sticky="nsew")
        main.rowconfigure(5, weight=1)
        fb.columnconfigure(0, weight=1)
        self.fb_var = tk.BooleanVar(value=self.store.fallback_enabled)
        ttk.Checkbutton(fb, text="If the selected server is offline, use the next online server below",
                        variable=self.fb_var, command=self._on_fallback_toggle
                        ).grid(row=0, column=0, columnspan=2, sticky="w")
        self.dots = {st: self._dot_image(style[0]) for st, style in STATUS_STYLE.items()}
        cols = ("include", "name", "host", "port", "status", "ping", "last")
        self.tree = ttk.Treeview(fb, columns=cols, show="tree headings", height=5, selectmode="browse")
        self.tree.column("#0", width=74, minwidth=74, stretch=False, anchor="w")
        for col, title, width in (("include", "FB", 40), ("name", "Name", 150), ("host", "hostname", 120),
                                  ("port", "Port", 55), ("status", "Status", 80), ("ping", "Ping", 60), ("last", "Last Played", 100)):
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, anchor="w", stretch=col in ("name", "host"))
        self.tree.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        # Click = select the server (same as Saved Servers); double-click = connect to it.
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        side = ttk.Frame(fb)
        side.grid(row=1, column=1, sticky="n", padx=(6, 0), pady=(6, 0))
        ttk.Button(side, text="▲", width=3, command=lambda: self._move(-1)).pack()
        ttk.Button(side, text="▼", width=3, command=lambda: self._move(1)).pack(pady=(4, 0))
        ttk.Button(side, text="Use FB", command=self._toggle_include).pack(pady=(4, 0))
        ttk.Label(fb, text="Order = fallback priority. FB = included in fallback. Click to select, double-click to connect.",
                  foreground="#666").grid(row=2, column=0, sticky="w", pady=(4, 0))

        # width=1: long messages (e.g. file paths) are clipped instead of widening the window
        self.statusbar = ttk.Label(outer, text="", foreground="#444", width=1)
        self.statusbar.grid(row=2, column=0, sticky="ew", pady=(6, 0))

    def _on_tab_changed(self, _event=None):
        if self.tabs.select() == str(self.mods_tab.frame):
            self.mods_tab.on_show()

    def _dot_image(self, color, size=14):
        """Filled circle image; unlike tag colors it stays visible on selected rows."""
        img = tk.PhotoImage(width=size, height=size)
        r = (size - 2) / 2
        for y in range(size):
            for x in range(size):
                if (x - r - 0.5) ** 2 + (y - r - 0.5) ** 2 <= r * r:
                    img.put(color, (x, y))
        return img

    def _flag_image(self, cc):
        """PhotoImage of a cached flag (main thread only), or None.

        Missing flags are not remembered, so a flag downloaded later (e.g. once the
        connection is back) shows up on the next refresh."""
        if cc not in self.flags:
            path = FLAGS_DIR / f"{cc.lower()}.png" if cc and cc != LOCAL_CC else None
            if not (path and path.is_file()):
                return None
            try:
                self.flags[cc] = tk.PhotoImage(file=str(path))
            except tk.TclError:
                return None
        return self.flags[cc]

    def _net_image(self, cc, ping, status=None):
        """[status dot] [flag] [signal bars] as one image (a Treeview row has a single image slot)."""
        bars, color = ping_bars(ping)
        flag = self._flag_image(cc)
        key = (status, cc, flag is not None, bars, color)
        if key in self.row_icons:
            return self.row_icons[key]
        dot_w = 18 if status is not False else 0
        flag_w, bars_w, h = 24, 17, 15
        img = tk.PhotoImage(width=dot_w + flag_w + bars_w, height=h)
        if dot_w:
            img.tk.call(img, "copy", self.dots[status], "-to", 0, 1)
        if flag:
            img.tk.call(img, "copy", flag, "-from", 0, 0, min(flag.width(), 20), min(flag.height(), h),
                        "-to", dot_w, 0)
        elif cc == LOCAL_CC:  # simple "local network" mark: a small grey monitor
            img.put("#757575", to=(dot_w + 3, 2, dot_w + 17, 11))
            img.put("#e0e0e0", to=(dot_w + 4, 3, dot_w + 16, 10))
            img.put("#757575", to=(dot_w + 8, 11, dot_w + 12, 13))
            img.put("#757575", to=(dot_w + 6, 13, dot_w + 14, 14))
        x0 = dot_w + flag_w
        for i in range(4):  # 4 bars of increasing height, 3 px wide with 1 px gaps
            top = h - 4 - i * 3 - 1
            img.put(color if i < bars else "#d0d0d0", to=(x0 + i * 4, top, x0 + i * 4 + 3, h))
        self.row_icons[key] = img
        return img

    # ---------- state helpers ----------
    def _current_saved(self):
        return self.store.find(self.current_name) if self.current_name else None

    def _refresh_server_lists(self):
        self.combo["values"] = [s["name"] for s in self.store.servers]
        self.tree.delete(*self.tree.get_children())
        for s in self.store.servers:
            st = self._shown_status(s["name"])
            net = self.net.get(s["name"], {})
            ping = net.get("ping") if st not in ("testing", None) else None
            self.tree.insert("", "end", iid=s["name"], image=self._net_image(net.get("cc"), ping, st), values=(
                "✓" if s.get("fallback", True) else "✗", s["name"], s["hostname"], http_port(s),
                STATUS_STYLE[st][1], f"{ping} ms" if ping is not None else "-",
                relative_time(s.get("last_played"))))
        self._sync_tree_selection()
        self._refresh_header()
        self.mods_tab.refresh_servers()
        if hasattr(self, "game_lbl"):
            self._refresh_game_line()

    def _refresh_header(self):
        saved = self._current_saved()
        st = self._shown_status(saved["name"]) if saved else None
        color, _, label = STATUS_STYLE[st]
        self.dot.configure(fg=color)
        self.status_lbl.configure(text=label if saved else "")
        net = self.net.get(saved["name"], {}) if saved else {}
        if saved and st not in ("testing", None):
            ping, cc = net.get("ping"), net.get("cc")
            where = "local" if cc == LOCAL_CC else cc or ""
            text = " · ".join(t for t in (where, f"{ping} ms" if ping is not None else "no ping") if t)
            self.net_lbl.configure(image=self._net_image(cc, ping, status=False), text=" " + text)
        else:
            self.net_lbl.configure(image="", text="")
        self.last_lbl.configure(text=f"Last Played: {relative_time(saved.get('last_played'))}"
                                if saved else "Last Played: -")

    def _set_fields_editable(self, editable):
        for entry in self.entries.values():
            entry.configure(state="normal" if editable else "readonly")

    def _sync_tree_selection(self):
        """Mirrors the current server in the Fallback list (and clears it for a new server)."""
        if self.current_name and self.tree.exists(self.current_name):
            if self.tree.selection() != (self.current_name,):
                self.tree.selection_set(self.current_name)
            self.tree.see(self.current_name)
        elif self.tree.selection():
            self.tree.selection_set(())

    def _on_tree_select(self, _event=None):
        sel = self.tree.selection()
        if sel and sel[0] != self.current_name:
            self._select(sel[0])

    def _on_tree_double_click(self, event):
        row = self.tree.identify_row(event.y)
        if not row:
            return
        if row != self.current_name:
            self._select(row)
        self.connect()

    def add_server(self):
        self._select(None)
        self.entries["hostname"].focus_set()
        self._status("New server: fill in hostname (Name is optional) and Save, or Connect directly.")

    def _select(self, name):
        """Shows a saved server (name) or an empty form for a new one (None)."""
        saved = self.store.find(name) if name else None
        self.current_name = saved["name"] if saved else None
        self.combo.set(self.current_name or "")
        self._sync_tree_selection()
        self.editing = False
        self.btn_edit.configure(text="Edit")
        for key in ("name",) + CFG_KEYS:
            self.vars[key].set(saved[key] if saved else "")
        self.auto_urls = ("", "")
        self._set_fields_editable(saved is None)
        state = "normal" if saved else "disabled"
        self.btn_edit.configure(state=state)
        self.btn_delete.configure(state=state)
        self.btn_save.configure(state="disabled" if saved else "normal")
        self._refresh_header()

    def _on_hostname_change(self, *_):
        if self._current_saved() and not self.editing:
            return
        host = self.vars["hostname"].get().strip()
        host = re.sub(r"^\w+://", "", host).split("/")[0]
        new = default_url(host)
        old_v, old_a = self.auto_urls
        # Only overwrite URL fields that are empty or still hold the previous suggestion
        if self.vars["versionURL"].get() in ("", old_v):
            self.vars["versionURL"].set(new)
        if self.vars["assetURL"].get() in ("", old_a):
            self.vars["assetURL"].set(new)
        self.auto_urls = (new, new)

    def _status(self, text):
        self.statusbar.configure(text=text)

    def _copy(self, text, what):
        if not text:
            self._status(f"{what} is empty.")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self._status(f"{what} copied to clipboard.")

    def _shown_status(self, name):
        """Status to display: remote servers are 'no internet' (not 'offline') while offline."""
        st = self.status.get(name)
        if st == "offline" and not self.internet and not is_local(self.net.get(name, {}).get("ip")):
            return "no_internet"
        return st

    def _set_internet(self, ok):
        self.internet = ok
        self.inet_lbl.configure(text="" if ok else "⚠ No internet connection")

    def _tick(self):
        self._test(list(self.store.servers), quiet=True)  # keeps status and ping current
        self.root.after(STATUS_REFRESH_MS, self._tick)

    def _reap_game(self):
        """Collects the game process once it exits, so it doesn't linger as <defunct>."""
        if self.game_proc is not None and not game_running(self.game_proc):
            self.game_proc = None
        self.root.after(2000, self._reap_game)

    # ---------- validation ----------
    def _fields_server(self):
        """Validated server dict from the form, or None (after showing the error)."""
        host = re.sub(r"^\w+://", "", self.vars["hostname"].get().strip()).split("/")[0]
        server = {"name": self.vars["name"].get().strip(), "hostname": host,
                  "versionURL": normalize_url(self.vars["versionURL"].get()),
                  "assetURL": normalize_url(self.vars["assetURL"].get())}
        missing = [k for k in CFG_KEYS if not server[k]]
        if missing:
            messagebox.showerror(APP_NAME, "Fill in: " + ", ".join(missing))
            return None
        if any(c.isspace() for c in host) or ":" in host:
            messagebox.showerror(APP_NAME, "hostname must be a bare IP or domain (no port, no spaces).")
            return None
        for key in ("versionURL", "assetURL"):
            if not re.match(r"^https?://[^\s/]+", server[key]):
                messagebox.showerror(APP_NAME, f"{key} must start with http:// or https://")
                return None
        for key in CFG_KEYS:
            self.vars[key].set(server[key])
        return server

    # ---------- actions ----------
    def save(self):
        server = self._fields_server()
        if not server:
            return None
        if not server["name"]:
            self._detect_name_then_save(server)
            return None
        original = self._current_saved() if self.editing else None
        existing = self.store.find(server["name"])
        if existing and existing is not original:
            if not messagebox.askyesno(APP_NAME, f"Replace the saved server '{server['name']}'?"):
                return None
            self.store.servers.remove(existing)
        if original:
            server["last_played"] = original.get("last_played")
            server["fallback"] = original.get("fallback", True)
            idx = self.store.servers.index(original)
            self.store.servers[idx] = server
            if original["name"] != server["name"]:
                self.status[server["name"]] = self.status.pop(original["name"], None)
                self.net[server["name"]] = self.net.pop(original["name"], {})
        else:
            server["last_played"] = existing.get("last_played") if existing else None
            server["fallback"] = True
            self.store.servers.append(server)
        self.store.save()
        self._refresh_server_lists()
        self._select(server["name"])
        self._status(f"Saved '{server['name']}'.")
        self._test([server])
        return server

    def _detect_name_then_save(self, server):
        """Blank name: ask the server for its name (MOTD), then save."""
        self.btn_save.configure(state="disabled")
        self._status(f"Detecting the name of {server['hostname']}…")
        threading.Thread(target=lambda: self.events.put(("autoname", inspect(server))),
                         daemon=True).start()

    def _finish_autoname(self, result):
        status, name, _net = result
        base = name if status in ("online", "starting", "partial") and name else UNNAMED
        taken = {s["name"] for s in self.store.servers}
        current = self._current_saved() if self.editing else None
        if current:
            taken.discard(current["name"])
        name, n = base, 2
        while name in taken:
            name, n = f"{base} ({n})", n + 1
        self.btn_save.configure(state="normal")
        self.vars["name"].set(name)
        self.save()

    def toggle_edit(self):
        saved = self._current_saved()
        if not saved:
            return
        if not self.editing:
            self.editing = True
            self._set_fields_editable(True)
            self.btn_edit.configure(text="Cancel")
            self.btn_save.configure(state="normal")
            self.btn_delete.configure(state="disabled")
        else:
            self._select(saved["name"])

    def delete(self):
        saved = self._current_saved()
        if saved and messagebox.askyesno(APP_NAME, f"Delete '{saved['name']}'?"):
            self.store.servers.remove(saved)
            self.status.pop(saved["name"], None)
            self.net.pop(saved["name"], None)
            self.store.save()
            self._refresh_server_lists()
            self._select(None)
            self._status(f"Deleted '{saved['name']}'.")

    def quit(self, ask=True):
        """Closing the launcher also closes the game it started, so no client is left
        running on a server/mod setup the launcher no longer shows."""
        if game_running(self.game_proc):
            if ask and not messagebox.askyesno(
                    APP_NAME, "The game is still running.\n\nClosing the launcher also closes the game. "
                    "Close both?", icon="warning"):
                return
            self._status("Closing the game…")
            self.root.update_idletasks()
            stop_game(self.game_proc)
        self.root.destroy()

    def connect(self):
        if game_running(self.game_proc):
            # Mods and cake.cfg can't change under a running game.
            if not messagebox.askyesno(APP_NAME, "The game is already running.\n\nClose it and connect again?",
                                       icon="warning"):
                return
            self._status("Closing the game…")
            self.root.update_idletasks()
            stop_game(self.game_proc)
        saved = self._current_saved()
        if saved and not self.editing:
            target = saved
        else:
            target = self.save() if self.vars["name"].get().strip() else self._fields_server()
            if not target:
                return
        self.btn_connect.configure(state="disabled")
        self._status(f"Checking {target['hostname']}…")
        fallback = self.fb_var.get()
        candidates = [s for s in self.store.servers
                      if s.get("fallback", True) and s.get("name") != target.get("name")]

        def work():
            results = {}
            st = probe(target)
            results[target.get("name") or None] = st
            chosen = target if st == "online" else None
            if chosen is None and fallback:
                for s in candidates:
                    s_st = probe(s)
                    results[s["name"]] = s_st
                    if s_st == "online":
                        chosen = s
                        break
            self.events.put(("connect_done", target, st, chosen, results))

        threading.Thread(target=work, daemon=True).start()

    def _finish_connect(self, target, target_status, chosen, results):
        self.btn_connect.configure(state="normal")
        for name, st in results.items():
            if name:
                self.status[name] = st
        if chosen is None:
            msg = f"'{target.get('name') or target['hostname']}' looks {target_status}."
            if not self.internet:
                msg = "You are offline (no internet connection).\n" + msg
            msg += ("\nNo online server found in the fallback list." if self.fb_var.get()
                    else "\n(Fallback is off.)")
            if not messagebox.askyesno(APP_NAME, msg + "\n\nConnect anyway?"):
                self._refresh_server_lists()
                self._status("Connection cancelled.")
                return
            chosen = target
        self._check_mods(chosen, fell_back=chosen is not target)

    # Mods: before launching, the game gets exactly the mods the server lists
    # (client-mods.json). Downloads always ask first; switching back to mods that
    # were already downloaded and checked doesn't.
    def _check_mods(self, server, fell_back):
        _, info = inspect_game(self.settings["game_path"], self.store.servers)
        game_dir = mods_game_dir(info)
        if game_dir is None:  # game not found (reported later) or macOS app: no mod support
            return self._apply_and_launch(server, fell_back)
        self.btn_connect.configure(state="disabled")
        self._status("Checking the mods this server requires…")

        def work():
            try:
                self.events.put(("mods_checked", server, fell_back, game_dir, fetch_client_mods(server), None))
            except (OSError, ValueError) as e:
                self.events.put(("mods_checked", server, fell_back, game_dir, None, e))

        threading.Thread(target=work, daemon=True).start()

    def _finish_mods_check(self, server, fell_back, game_dir, mods, error):
        self.btn_connect.configure(state="normal")
        label = server.get("name") or server["hostname"]
        if error is not None:
            if not messagebox.askyesno(APP_NAME, f"Could not read the mods required by '{label}':\n{error}"
                                       "\n\nStart anyway, with the mods as they are?"):
                self._status("Connection cancelled.")
                return
            return self._apply_and_launch(server, fell_back)
        remember_server_list(server, mods)
        prefs, key = ModPrefs(), server_key(server)
        offers = new_optional_offers(mods, key, prefs)
        plan = plan_mod_sync(desired_mods(mods, key, prefs), game_dir)
        if plan_needs_consent(plan) or offers:
            dialog = ModsDialog(self, label, plan, offers)
            if not dialog.ask():
                self._refresh_server_lists()
                self._status("Connection cancelled - the server's mods were not installed.")
                return
            prefs.mark_offered(key, [m["guid"] for m in offers])
            for guid in dialog.chosen_optional:
                prefs.set_optional(key, guid, True)
            prefs.save()
            plan = plan_mod_sync(desired_mods(mods, key, prefs), game_dir)
        if plan_is_empty(plan):
            return self._apply_and_launch(server, fell_back)
        self.btn_connect.configure(state="disabled")
        self._status("Installing mods…" if plan["install"] or plan["bepinex"] else "Updating mods…")

        def work():
            try:
                apply_mod_sync(plan, game_dir)
                self.events.put(("mods_ready", server, fell_back, None))
            except (OSError, ValueError, zipfile.BadZipFile) as e:
                self.events.put(("mods_ready", server, fell_back, e))

        threading.Thread(target=work, daemon=True).start()

    def _finish_mods_sync(self, server, fell_back, error):
        self.btn_connect.configure(state="normal")
        if error is not None:
            messagebox.showerror(APP_NAME, f"Could not install the mods:\n{error}\n\nThe game was not started.")
            self._status("Mod installation failed.")
            return
        self._apply_and_launch(server, fell_back)

    def _apply_and_launch(self, server, fell_back):
        label = server.get("name") or server["hostname"]
        rows, info = inspect_game(self.settings["game_path"], self.store.servers)
        if not info["cake"]:
            messagebox.showerror(APP_NAME, "The game's cake.cfg was not found.\n"
                                 "Set the game location in Settings… first.")
            self._refresh_server_lists()
            return
        try:
            backup = write_cake_cfg(info["cake"], server)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Could not write cake.cfg:\n{e}")
            self._refresh_server_lists()
            return
        saved = self.store.find(server["name"]) if server.get("name") else None
        if saved:
            saved["last_played"] = time.time()
            self.store.save()
        self._refresh_server_lists()
        note = " (fallback - the selected server was offline)" if fell_back else ""
        if not self.settings["launch_game"]:
            self._status(f"cake.cfg now points to '{label}'{note}. Backup: {backup.name}")
            return
        try:
            how, self.game_proc = launch_game(info, self.settings)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"cake.cfg points to '{label}', but the game could not be "
                                 f"started:\n{e}")
            return
        self._status(f"Connected to '{label}'{note} - starting the game ({how}).")
        if self.settings["close_after_launch"]:
            # The player asked for this: the game keeps running on its own.
            self.root.after(1500, self.root.destroy)

    def _server_text(self):
        """(cake.cfg lines, label) for the selected server or the form, or None."""
        saved = self._current_saved()
        use_saved = saved and not self.editing
        values = saved if use_saved else {k: self.vars[k].get().strip() for k in CFG_KEYS}
        if not values.get("hostname"):
            self._status("Nothing to copy/export - fill in or select a server.")
            return None
        text = "\n".join(f"{k}={values[k]}" for k in CFG_KEYS) + "\n"
        label = (saved["name"] if use_saved else self.vars["name"].get().strip()) or values["hostname"]
        return text, label

    def copy_server(self):
        result = self._server_text()
        if result:
            self._copy(result[0], "Server (cake.cfg lines)")

    def export(self):
        result = self._server_text()
        if not result:
            return
        text, label = result
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        path = filedialog.asksaveasfilename(
            parent=self.root, title="Export server", initialdir=str(EXPORT_DIR),
            initialfile=re.sub(r"[^\w .()-]", "_", label) + ".cfg", defaultextension=".cfg",
            filetypes=[("Server file (cake.cfg lines)", "*.cfg"), ("All files", "*")])
        if not path:
            return
        Path(path).write_text(text, encoding="utf-8")
        messagebox.showinfo(APP_NAME, f"Server exported at {path}")
        self._status(f"Server exported at {path}")

    def _fill_from_text(self, text, name="", source="Pasted text", parent=None):
        """Loads hostname/versionURL/assetURL lines into a new-server form. Returns success."""
        found = parse_cfg_text(text)
        if "hostname" not in found:
            messagebox.showerror(APP_NAME, f"{source} has no 'hostname=' line.", parent=parent or self.root)
            return False
        self._select(None)
        self.vars["hostname"].set(found["hostname"])  # triggers URL suggestions
        for key in ("versionURL", "assetURL"):
            if found.get(key):
                self.vars[key].set(found[key])
        self.vars["name"].set(name)
        self._status(f"{source} loaded - Save it (blank Name = detect from server) or Connect directly.")
        self.entries["name"].focus_set()
        return True

    def paste_server(self):
        self.single_window("paste", self._build_paste_window)

    def _build_paste_window(self):
        win = tk.Toplevel(self.root)
        win.title("Paste server info")
        win.transient(self.root)
        frame = ttk.Frame(win, padding=10)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Paste the hostname / versionURL / assetURL lines:").pack(anchor="w")
        box = tk.Text(frame, width=70, height=8, font="TkFixedFont")
        box.pack(fill="both", expand=True, pady=4)
        try:
            box.insert("1.0", self.root.clipboard_get())
        except tk.TclError:
            pass
        box.focus_set()

        def apply():
            if self._fill_from_text(box.get("1.0", "end"), parent=win):
                win.destroy()

        btns = ttk.Frame(frame)
        btns.pack(fill="x")
        ttk.Button(btns, text="OK", command=apply).pack(side="right")
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right", padx=6)
        return win

    def import_file(self):
        path = filedialog.askopenfilename(
            parent=self.root, title="Import server",
            initialdir=str(EXPORT_DIR) if EXPORT_DIR.is_dir() else str(Path.home()),
            filetypes=[("Server file / cake.cfg", "*.cfg"), ("All files", "*")])
        if not path:
            return
        stem = Path(path).stem
        self._fill_from_text(Path(path).read_bytes().decode("utf-8", "replace"),
                             name="" if stem.lower() == "cake" else stem, source=Path(path).name)

    # ---------- settings ----------
    def open_settings(self):
        self.single_window("settings", lambda: SettingsDialog(self).win)

    # ---------- fallback list ----------
    def _on_fallback_toggle(self):
        self.store.fallback_enabled = self.fb_var.get()
        self.store.save()

    def _move(self, step):
        sel = self.tree.selection()
        if not sel:
            return
        server = self.store.find(sel[0])
        i = self.store.servers.index(server)
        j = i + step
        if 0 <= j < len(self.store.servers):
            self.store.servers[i], self.store.servers[j] = self.store.servers[j], server
            self.store.save()
            self._refresh_server_lists()

    def _toggle_include(self):
        sel = self.tree.selection()
        if sel:
            server = self.store.find(sel[0])
            server["fallback"] = not server.get("fallback", True)
            self.store.save()
            self._refresh_server_lists()

    # ---------- status probing ----------
    def test_all(self):
        self._test(list(self.store.servers))

    def _test(self, servers, quiet=False):
        """Probes servers in the background. quiet = keep showing the old result meanwhile."""
        if quiet:  # periodic refresh: skip servers still being tested (offline ones can take seconds)
            servers = [s for s in servers if s["name"] not in self.probing]
        else:
            for s in servers:
                self.status[s["name"]] = "testing"
        self.probing.update(s["name"] for s in servers)
        self._refresh_server_lists()
        show_country = self.settings["show_country"]

        def work(s):
            st, _name, net = inspect(s)
            if show_country:
                net["cc"] = self.geo.country(net["ip"])
                flag_file(net["cc"])  # download before the UI needs it
            self.events.put(("status", s["name"], st, net))

        for s in servers:
            threading.Thread(target=work, args=(s,), daemon=True).start()
        if not self.probing_internet:
            # Remote servers that answered already prove the connection: then only the route is checked.
            remote_up = any(st not in ("offline", "testing", None) and not is_local(self.net.get(n, {}).get("ip"))
                            for n, st in self.status.items())
            self.probing_internet = True
            threading.Thread(target=lambda: self.events.put(("internet", has_internet(not remote_up))),
                             daemon=True).start()

    def _drain_events(self):
        changed = False
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "status":
                    _, name, st, net = event
                    self.probing.discard(name)
                    if self.store.find(name):
                        self.status[name] = st
                        self.net[name] = net
                        changed = True
                elif event[0] == "internet":
                    self.probing_internet = False
                    changed = changed or event[1] != self.internet
                    self._set_internet(event[1])
                elif event[0] == "autoname":
                    self._finish_autoname(event[1])
                elif event[0] == "connect_done":
                    self._finish_connect(*event[1:])
                elif event[0] == "mods_checked":
                    self._finish_mods_check(*event[1:])
                elif event[0] == "mods_ready":
                    self._finish_mods_sync(*event[1:])
                elif event[0] == "mods_tab":
                    self.mods_tab.on_event(*event[1:])
                elif event[0] == "mods_all":
                    self.mods_tab.on_all_event(*event[1:])
        except queue.Empty:
            pass
        if changed:
            self._refresh_server_lists()
        self.root.after(100, self._drain_events)


MOD_TYPE_HELP = ("Required: the server refuses players without it.   Optional: the server supports it, "
                 "but doesn't need it.   Client: added by you, used on every server (Disable to "
                 "keep it without using it).   "
                 "Changes reach the game on Connect.")


def _confirm_download(parent, mods):
    """Consent before downloading mods outside Connect (Mods tab / Add Mods)."""
    lines = "\n".join(f"• {m['name']} {m['version']}\n   {m['url']}" for m in mods)
    return messagebox.askyesno(
        APP_NAME, f"Download these mods?\n\n{lines}\n\nMods are programs: they run on your computer "
        "with your permissions. Only install mods you trust. Each file is checked against its SHA-256.",
        parent=parent)


class ModsTab:
    """Mods tab: one server's mods with their status, or every mod the launcher has."""

    COLUMNS = (("type", "Type", 90), ("origin", "Origin (Server)", 140), ("wanted", "Server wants", 105),
               ("installed", "Installed", 85), ("status", "Status", 105), ("source", "Source", 150))
    SERVER_VIEW = ("type", "wanted", "installed", "status", "source")  # no "origin" per server

    def __init__(self, app, parent):
        self.app = app
        self.mode = None         # None, ("server", name) or ("all",)
        self.token = 0           # drops results of an older server read
        self.rows = {}           # tree iid -> row dict
        f = self.frame = ttk.Frame(parent, padding=(6, 8, 6, 2))
        f.columnconfigure(0, weight=1)
        f.rowconfigure(1, weight=1)

        top = ttk.Frame(f)
        top.grid(row=0, column=0, sticky="ew")
        ttk.Label(top, text="Server").pack(side="left")
        self.combo = ttk.Combobox(top, state="readonly", width=30)
        self.combo.pack(side="left", padx=(6, 0))
        self.combo.bind("<<ComboboxSelected>>", lambda e: self.show_server(self.combo.get()))
        ttk.Button(top, text="Show All Mods", command=self.show_all).pack(side="left", padx=(6, 0))
        ttk.Button(top, text="Refresh", command=self.refresh).pack(side="left", padx=(6, 0))
        ttk.Button(top, text="+ Add Mods", command=self.add_mods).pack(side="right")

        box = ttk.Frame(f)
        box.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(box, columns=[c[0] for c in self.COLUMNS], show="tree headings",
                                 height=9, selectmode="browse")
        self.tree.heading("#0", text="Mod")
        self.tree.column("#0", width=190, stretch=True)
        for col, title, width in self.COLUMNS:
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, anchor="w", stretch=col == "source")
        for status, color in (("Installed", "#2e7d32"), ("Outdated", "#b26a00"), ("Not Installed", "#c62828"),
                              ("Active", "#2e7d32"), ("Off", "#777777")):
            self.tree.tag_configure(status, foreground=color)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._update_buttons())
        self._set_view("server")

        self.detail = ttk.Label(f, text="", foreground="#444", wraplength=760, justify="left")
        self.detail.grid(row=2, column=0, sticky="ew", pady=(4, 0))
        bar = ttk.Frame(f)
        bar.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        self.btn_install = ttk.Button(bar, text="Install", command=self.install_selected)
        self.btn_install.pack(side="left")
        self.btn_remove = ttk.Button(bar, text="Remove", command=self.remove_selected)
        self.btn_remove.pack(side="left", padx=(6, 0))
        self.btn_toggle = ttk.Button(bar, text="Disable", command=self.toggle_selected)
        self.btn_toggle.pack(side="left", padx=(6, 0))
        self.info = ttk.Label(bar, text="", foreground="#666")
        self.info.pack(side="left", padx=(12, 0))
        ttk.Label(f, text=MOD_TYPE_HELP, foreground="#888", wraplength=760, justify="left"
                  ).grid(row=4, column=0, sticky="w", pady=(6, 0))
        self._update_buttons()

    def _set_view(self, view):
        """The per-server list keeps its columns; Show All adds "Origin (Server)" and
        replaces "Server wants" with whether every server gets its exact version."""
        if view == "all":
            self.tree.configure(displaycolumns=[c[0] for c in self.COLUMNS])
            self.tree.heading("wanted", text="Right version?")
        else:
            self.tree.configure(displaycolumns=self.SERVER_VIEW)
            self.tree.heading("wanted", text="Server wants")

    # -- data ------------------------------------------------------------- #
    def _game_dir(self):
        _, info = inspect_game(self.app.settings["game_path"], self.app.store.servers)
        return mods_game_dir(info)

    def refresh_servers(self):
        names = [s["name"] for s in self.app.store.servers]
        self.combo["values"] = names
        if self.mode and self.mode[0] == "server" and self.mode[1] not in names:
            self.mode = None
            self.combo.set("")
            self._fill([], "Select a server, or Show All Mods.")

    def on_show(self):
        if self.mode is None:
            current = self.app._current_saved()
            if current:
                self.combo.set(current["name"])
                return self.show_server(current["name"])
            self._fill([], "Select a server, or Show All Mods.")

    def refresh(self):
        if self.mode and self.mode[0] == "server":
            self.show_server(self.mode[1])
        elif self.mode:
            self.show_all()

    def show_server(self, name):
        server = self.app.store.find(name)
        if not server:
            return
        self.mode = ("server", name)
        self._set_view("server")
        self.combo.set(name)
        self.token += 1
        token = self.token
        self._fill([], f"Reading {normalize_url(server['versionURL'])}{MODS_FILE}…")

        def work():
            try:
                self.app.events.put(("mods_tab", token, server, fetch_client_mods(server), None))
            except (OSError, ValueError) as e:
                self.app.events.put(("mods_tab", token, server, None, e))

        threading.Thread(target=work, daemon=True).start()

    def on_event(self, token, server, mods, error):
        if error is None:
            remember_server_list(server, mods)
        if token != self.token or self.mode != ("server", server["name"]):
            return
        if error is not None:
            if isinstance(error, ValueError):
                text = f"This server's mod list is invalid: {error}"
            else:
                url = urllib.parse.urlsplit(server["versionURL"])
                text = (f"Could not reach {url.netloc or server['hostname']} - the server is offline or not "
                        f"answering, so its mods can't be listed. Start it and press Refresh.")
            return self._fill([], text, error=True)
        self.server, self.server_mods = server, mods
        self._fill(*self._server_rows(server, mods))

    def _server_rows(self, server, mods):
        prefs, inv, key = ModPrefs(), mod_inventory(), server_key(server)
        rows = []
        listed = (mods or {}).get("mods", [])
        for mod in listed:
            optional = bool(mod.get("optional"))
            status, have = mod_status(mod, inv)
            tag = status
            if optional and not prefs.optional_on(key, mod["guid"]):
                status, tag = "Not Installed", "Off"  # optional and not chosen: not a problem
            rows.append({"mod": mod, "kind": "optional" if optional else "required",
                         "type": "Optional" if optional else "Required",
                         "wanted": mod["version"], "installed": have, "status": status, "tag": tag})
        taken = {m["guid"] for m in listed}
        for guid, mod in sorted(prefs.client.items()):
            if guid in taken:
                continue
            status, have = mod_status(mod, inv)
            row = {"mod": mod, "kind": "client", "type": "Client", "wanted": "-",
                   "installed": have, "status": status}
            if not prefs.client_on(guid):
                row.update(status="Disabled", tag="Off")
            rows.append(row)
        req = sum(r["kind"] == "required" for r in rows)
        opt = sum(r["kind"] == "optional" for r in rows)
        if mods is None:
            note = "This server requires no mods."
        else:
            missing = sum(r["kind"] == "required" and r["status"] != "Installed" for r in rows)
            note = f"{req} required, {opt} optional" + (f" - {missing} required not installed yet"
                                                         if missing else " - all required mods installed")
        return rows, note

    def show_all(self, fetch=True):
        self.mode = ("all",)
        self._set_view("all")
        self.combo.set("")
        self.token += 1
        servers = list(self.app.store.servers)
        prefs, inv = ModPrefs(), mod_inventory()
        game_dir = self._game_dir()
        record = read_mods_record(game_dir) if game_dir else {}
        rows = []
        for guid, versions in sorted(inv.items()):
            newest = max(versions, key=lambda v: _version_key(v.get("version", "")))
            active = record.get(guid)
            client = guid in prefs.client
            origin, right = mod_origins(guid, servers, prefs, inv)
            row = {"mod": newest, "kind": "client" if client else "server",
                   "type": "Client" if client else "Server", "origin": origin, "wanted": right,
                   "installed": ", ".join(sorted((v.get("version", "?") for v in versions), key=_version_key)),
                   "status": f"Active ({active.get('version')})" if active else "Installed",
                   "tag": "Active" if active else "Installed"}
            if client and not prefs.client_on(guid):
                row.update(status="Disabled", tag="Off")
            rows.append(row)
        plugins = game_dir / BEPINEX_DIR / "plugins" if game_dir else None
        if plugins and plugins.is_dir():
            for entry in sorted(plugins.iterdir()):
                if entry.name == MODS_RECORD or entry.name in record:
                    continue
                rows.append({"mod": {"guid": entry.name, "name": entry.name, "url": ""}, "kind": "manual",
                             "type": "Manual", "origin": "-", "wanted": "-", "installed": "-",
                             "status": "Active", "source": "added by hand"})
        note = f"{len(inv)} mod(s) downloaded by the launcher" + (
            "" if game_dir else " - set the game location to see what the game uses")
        self._fill(rows, note + (" - checking servers…" if fetch and servers else ""))
        if fetch and servers:
            token = self.token

            def work():  # ask every saved server for its list at once; offline ones keep the last known
                results = {}

                def one(server):
                    try:
                        results[server["name"]] = (server, fetch_client_mods(server))
                    except (OSError, ValueError):
                        pass
                threads = [threading.Thread(target=one, args=(sv,), daemon=True) for sv in servers]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.app.events.put(("mods_all", token, list(results.values())))

            threading.Thread(target=work, daemon=True).start()

    def on_all_event(self, token, results):
        for server, mods in results:
            remember_server_list(server, mods)
        if token == self.token and self.mode == ("all",):
            sel = self.tree.selection()
            self.show_all(fetch=False)
            if sel and self.tree.exists(sel[0]):
                self.tree.selection_set(sel[0])

    def _fill(self, rows, note, error=False):
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        for i, row in enumerate(rows):
            mod = row["mod"]
            source = row.get("source") or (urllib.parse.urlsplit(mod.get("url", "")).netloc or
                                           ("local file" if mod.get("url") == "file" else "-"))
            iid = f"r{i}"
            self.rows[iid] = row
            self.tree.insert("", "end", iid=iid, text=mod.get("name", mod["guid"]),
                             values=(row["type"], row.get("origin", "-"), row["wanted"], row["installed"] or "-",
                                     row["status"], source),
                             tags=(row.get("tag", row["status"]),))
        self.info.configure(text="" if error else note)
        self.detail.configure(text=note if error else "", foreground="#c62828" if error else "#444")
        self._update_buttons()

    def _selected(self):
        sel = self.tree.selection()
        return self.rows.get(sel[0]) if sel else None

    def _update_buttons(self):
        row = self._selected()
        can_install = bool(row and self.mode and self.mode[0] == "server" and row["kind"] != "manual"
                           and row["status"] != "Installed")
        can_remove = bool(row and row["kind"] in ("optional", "required", "client", "server")
                          and (row["kind"] not in ("optional", "required") or row["status"] != "Not Installed"))
        self.btn_install.configure(state="normal" if can_install else "disabled",
                                   text="Update" if row and row["status"] == "Outdated" else "Install")
        self.btn_remove.configure(state="normal" if can_remove else "disabled",
                                  text="Turn off" if row and row["kind"] == "optional" else "Remove")
        client = bool(row and row["kind"] == "client")
        self.btn_toggle.configure(state="normal" if client else "disabled",
                                  text="Enable" if client and row["status"] == "Disabled" else "Disable")
        if row:
            mod = row["mod"]
            text = mod.get("description", "")
            if mod.get("url") and mod["url"] != "file":
                text = (text + "\n" if text else "") + mod["url"]
            self.detail.configure(text=text, foreground="#444")

    # -- actions ---------------------------------------------------------- #
    def install_selected(self):
        row = self._selected()
        if not row:
            return
        mod = row["mod"]
        if not is_cached(mod) and not _confirm_download(self.app.root, [mod]):
            return
        key = server_key(self.server)

        def work():
            cache_mod(mod) if not is_cached(mod) else None

        def done(error):
            if error:
                messagebox.showerror(APP_NAME, f"Could not download {mod['name']}:\n{error}")
                return
            if row["kind"] == "optional":
                prefs = ModPrefs()
                prefs.set_optional(key, mod["guid"], True)
                prefs.mark_offered(key, [mod["guid"]])
                prefs.save()
            self.app._status(f"{mod['name']} {mod['version']} ready - it is put in the game on Connect.")
            self.refresh()

        self._run(work, done, f"Downloading {mod['name']}…")

    def remove_selected(self):
        row = self._selected()
        if not row:
            return
        mod = row["mod"]
        if row["kind"] == "optional":
            prefs = ModPrefs()
            prefs.set_optional(server_key(self.server), mod["guid"], False)
            prefs.save()
            self.app._status(f"{mod['name']} turned off for this server (applied on Connect).")
            return self.refresh()
        what = ("It is also removed from the game folder." if self._game_dir() else "")
        if row["kind"] == "server":
            what += "\nServers that require it will ask to download it again."
        if row["kind"] == "required":
            what += ("\n\nThis server REQUIRES it: you can't log in without it. "
                     "Connect will ask to download it again.")
        if not messagebox.askyesno(APP_NAME, f"Remove {mod.get('name', mod['guid'])} from the launcher?\n{what}",
                                   icon="warning" if row["kind"] == "required" else "question"):
            return
        prefs = ModPrefs()
        prefs.client.pop(mod["guid"], None)
        prefs.set_client_on(mod["guid"], True)  # forget a "disabled" mark too
        prefs.save()
        try:
            forget_mod(mod["guid"], self._game_dir())
        except (OSError, ValueError) as e:
            messagebox.showerror(APP_NAME, f"Could not remove it:\n{e}")
        self.app._status(f"{mod.get('name', mod['guid'])} removed.")
        self.refresh()

    def toggle_selected(self):
        """Client mods: Disable keeps the mod (no re-download) but leaves it out of the game
        on every server from the next Connect; Enable puts it back."""
        row = self._selected()
        if not row or row["kind"] != "client":
            return
        mod = row["mod"]
        prefs = ModPrefs()
        on = not prefs.client_on(mod["guid"])
        prefs.set_client_on(mod["guid"], on)
        prefs.save()
        self.app._status(f"{mod.get('name', mod['guid'])} {'enabled' if on else 'disabled'} on every server "
                         "(applied on Connect).")
        sel = self.tree.selection()
        self.refresh()
        if sel and self.tree.exists(sel[0]):
            self.tree.selection_set(sel[0])

    def add_mods(self):
        self.app.single_window("add_mods", lambda: AddModsWindow(self).win)

    def _run(self, fn, done, busy):
        """fn() in a thread; done(error) afterwards on the Tk thread."""
        result = {}
        self.app._status(busy)
        self.btn_install.configure(state="disabled")

        def work():
            try:
                fn()
            except (OSError, ValueError) as e:
                result["error"] = e

        thread = threading.Thread(target=work, daemon=True)
        thread.start()

        def poll():
            if thread.is_alive():
                return self.frame.after(100, poll)
            done(result.get("error"))
            self._update_buttons()

        self.frame.after(100, poll)


class AddModsWindow:
    """+ Add Mods: optional client mods from the catalog, or a local .dll."""

    def __init__(self, tab):
        self.tab, self.app = tab, tab.app
        self.mods = []
        win = self.win = tk.Toplevel(self.app.root)
        win.title(f"Add Mods - {APP_NAME}")
        win.transient(self.app.root)
        win.minsize(640, 360)
        f = ttk.Frame(win, padding=10)
        f.pack(fill="both", expand=True)
        f.columnconfigure(0, weight=1)
        f.rowconfigure(1, weight=1)
        ttk.Label(f, text="Optional client mods: visual and quality-of-life mods that work on any server. "
                  "They are used on every server you connect to.", wraplength=620, justify="left"
                  ).grid(row=0, column=0, sticky="w")
        cols = (("version", "Version", 70), ("status", "Status", 100), ("source", "Source", 150))
        self.tree = ttk.Treeview(f, columns=[c[0] for c in cols], show="tree headings", height=10,
                                 selectmode="browse")
        self.tree.heading("#0", text="Mod")
        self.tree.column("#0", width=200, stretch=True)
        for col, title, width in cols:
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, anchor="w", stretch=col == "source")
        self.tree.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._show_detail())
        self.detail = ttk.Label(f, text="", foreground="#444", wraplength=620, justify="left")
        self.detail.grid(row=2, column=0, sticky="ew", pady=(4, 0))
        bar = ttk.Frame(f)
        bar.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        self.btn_add = ttk.Button(bar, text="Install", command=self.install_selected, state="disabled")
        self.btn_add.pack(side="left")
        ttk.Button(bar, text="Install from file…", command=self.install_file).pack(side="left", padx=(6, 0))
        self.info = ttk.Label(bar, text="Loading the catalog…", foreground="#666")
        self.info.pack(side="left", padx=(12, 0))
        ttk.Button(bar, text="Close", command=win.destroy).pack(side="right")
        self._load()

    def _load(self):
        result = {}

        def work():
            try:
                result["mods"] = fetch_catalog()
            except (OSError, ValueError) as e:
                result["error"] = e

        thread = threading.Thread(target=work, daemon=True)
        thread.start()

        def poll():
            if thread.is_alive():
                return self.win.after(100, poll)
            if not self.win.winfo_exists():
                return
            if "error" in result:
                self.info.configure(text=f"Could not read the catalog: {result['error']}")
                return
            self.mods = [m for m in result["mods"] if not m.get("optional")]
            self._fill()

        self.win.after(100, poll)

    def _fill(self):
        prefs, inv = ModPrefs(), mod_inventory()
        self.tree.delete(*self.tree.get_children())
        for i, mod in enumerate(self.mods):
            status, _ = mod_status(mod, inv)
            if mod["guid"] in prefs.client and status == "Installed":
                status = "Added"
            elif mod["guid"] not in prefs.client:
                status = "Update" if status == "Outdated" else ""
            self.tree.insert("", "end", iid=str(i), text=mod["name"],
                             values=(mod["version"], status, urllib.parse.urlsplit(mod["url"]).netloc))
        self.info.configure(text=f"{len(self.mods)} mod(s) in the catalog" if self.mods
                            else "The catalog has no mods yet.")

    def _selected(self):
        sel = self.tree.selection()
        return self.mods[int(sel[0])] if sel else None

    def _show_detail(self):
        mod = self._selected()
        added = bool(mod) and mod["guid"] in ModPrefs().client and is_cached(mod)
        self.btn_add.configure(state="normal" if mod and not added else "disabled")
        self.detail.configure(text=(mod.get("description") or "") + (f"\n{mod['url']}" if mod else ""))

    def _add(self, mod, source_file=None):
        prefs = ModPrefs()
        prefs.client[mod["guid"]] = {k: mod[k] for k in _META_KEYS if k in mod}
        prefs.set_client_on(mod["guid"], True)
        prefs.save()
        self.app._status(f"{mod['name']} added - it is put in the game on Connect.")
        self.tab.refresh()

    def install_selected(self):
        mod = self._selected()
        if not mod or (not is_cached(mod) and not _confirm_download(self.win, [mod])):
            return
        self.btn_add.configure(state="disabled")
        self.info.configure(text=f"Downloading {mod['name']}…")
        result = {}

        def work():
            try:
                cache_mod(mod)
            except (OSError, ValueError) as e:
                result["error"] = e

        thread = threading.Thread(target=work, daemon=True)
        thread.start()

        def poll():
            if thread.is_alive():
                return self.win.after(100, poll)
            if "error" in result:
                messagebox.showerror(APP_NAME, f"Could not download {mod['name']}:\n{result['error']}",
                                     parent=self.win)
            else:
                self._add(mod)
            if self.win.winfo_exists():
                self._fill()

        self.win.after(100, poll)

    def install_file(self):
        path = filedialog.askopenfilename(parent=self.win, title="BepInEx plugin (.dll)",
                                          filetypes=[("BepInEx plugin", "*.dll")])
        if not path:
            return
        path = Path(path)
        stem = re.sub(r"[^A-Za-z0-9_.\-]", "-", path.stem).strip("-.") or "plugin"
        info = read_plugin_info(path)
        if info:
            guid, name, version = info
            what = f"{name} {version} ({guid})"
        else:
            guid, name, version = f"local.{stem}", path.stem, "local"
            what = f"{path.name}\n\nNo BepInEx plugin ID was found in this file, so the launcher can't tell " \
                   f"which mod it is; it is added as '{guid}'."
        mod = {"guid": guid, "name": name, "version": version, "file": f"{stem}.dll",
               "url": "file", "sha256": sha256_file(path), "description": f"Installed from {path}"}
        if not messagebox.askyesno(APP_NAME, f"Install as a client mod?\n\n{what}\n\nIt runs on your computer "
                                   "with your permissions on every server. Only install files you trust.",
                                   parent=self.win):
            return
        try:
            cache_mod(mod, source_file=path)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Could not add {path.name}:\n{e}", parent=self.win)
            return
        self._add(mod)


class ModsDialog:
    """Asks before anything is downloaded: what, which version and from where."""

    def __init__(self, app, server_label, plan, offers=()):
        self.app, self.label, self.plan, self.offers = app, server_label, plan, list(offers)
        self.ok = False
        self.chosen_optional = []
        self.offer_vars = {}

    @staticmethod
    def _host(url):
        return urllib.parse.urlsplit(url).netloc or url

    def lines(self):
        rows = []
        if self.plan["bepinex"]:
            rows.append((f"BepInEx {BEPINEX_VERSION} (mod loader)", BEPINEX_URL))
        downloads = {m["guid"] for m in self.plan["download"]}
        for mod, old in self.plan["install"]:
            if mod["guid"] not in downloads:
                continue
            what = f"{mod['name']} {mod['version']}" + (f" (update from {old})" if old else "")
            rows.append((what, mod["url"]))
        return rows

    def ask(self):
        win = self.win = tk.Toplevel(self.app.root)
        win.title("Mods required")
        win.transient(self.app.root)
        frame = ttk.Frame(win, padding=12)
        frame.pack(fill="both", expand=True)
        lines = self.lines()
        if lines:
            ttk.Label(frame, text=f"'{self.label}' requires these client mods:",
                      font=("TkDefaultFont", 10, "bold")).pack(anchor="w")
            box = tk.Text(frame, width=90, height=min(10, 2 * len(lines) + 1), wrap="none",
                          relief="flat", background=win.cget("background"))
            box.tag_configure("url", foreground="#555", font="TkFixedFont")
            for what, url in lines:
                box.insert("end", f"• {what} - from {self._host(url)}\n")
                box.insert("end", f"    {url}\n", "url")
            box.configure(state="disabled")
            box.pack(fill="x", pady=(6, 6))
        if self.offers:
            ttk.Label(frame, text=f"Optional - '{self.label}' supports these mods, but doesn't require them:",
                      font=("TkDefaultFont", 10, "bold")).pack(anchor="w", pady=(4, 2))
            for mod in self.offers:
                var = self.offer_vars[mod["guid"]] = tk.BooleanVar(value=False)
                text = f"{mod['name']} {mod['version']} - from {self._host(mod['url'])}"
                if mod.get("description"):
                    text += f"\n    {mod['description']}"
                ttk.Checkbutton(frame, text=text, variable=var).pack(anchor="w")
            ttk.Label(frame, foreground="#666", text="You can change this later in the Mods tab."
                      ).pack(anchor="w", pady=(2, 6))
        ttk.Label(frame, foreground="#b26a00", wraplength=600, justify="left",
                  text="Mods are programs: they run on your computer with your permissions. "
                       "Only install mods required by servers you trust. Each file is checked "
                       "against its SHA-256 before it is used.").pack(anchor="w")
        btns = ttk.Frame(frame)
        btns.pack(fill="x", pady=(10, 0))
        go = ("Install and play" if self.app.settings["launch_game"] else "Install") if lines else "Continue"
        ttk.Button(btns, text=go, command=self._accept).pack(side="right")
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right", padx=6)
        win.bind("<Escape>", lambda e: win.destroy())
        win.grab_set()
        win.wait_window()
        return self.ok

    def _accept(self):
        self.ok = True
        self.chosen_optional = [g for g, var in self.offer_vars.items() if var.get()]
        self.win.destroy()


class SettingsDialog:
    """Game location (+ Wine options on Linux) with a read-only access check."""

    LEVEL = {"ok": ("✓", "#2e7d32"), "warn": ("⚠", "#b26a00"), "err": ("✗", "#c62828")}

    def __init__(self, app):
        self.app = app
        st = app.settings
        win = self.win = tk.Toplevel(app.root)
        win.title("Settings")
        win.transient(app.root)
        win.minsize(620, 0)
        pad = {"padx": 6, "pady": 4}
        frame = ttk.Frame(win, padding=10)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)

        loc = ttk.LabelFrame(frame, text="Game location", padding=8)
        loc.grid(row=0, column=0, sticky="ew")
        loc.columnconfigure(0, weight=1)
        self.path_var = tk.StringVar(value=st["game_path"])
        entry = ttk.Entry(loc, textvariable=self.path_var)
        entry.grid(row=0, column=0, columnspan=4, sticky="ew", **pad)
        entry.bind("<Return>", lambda e: self.check())
        hint = ("Pick the PTCGO .app" if IS_MAC else
                "Pick the game folder, its _Data folder, the .exe or cake.cfg")
        ttk.Label(loc, text=hint, foreground="#666").grid(row=1, column=0, sticky="w", **pad)
        ttk.Button(loc, text="Browse Folder…", command=self.browse_folder).grid(row=1, column=1, **pad)
        ttk.Button(loc, text="Browse File…", command=self.browse_file).grid(row=1, column=2, **pad)
        ttk.Button(loc, text="Auto-detect", command=self.auto_detect).grid(row=1, column=3, **pad)

        chk = ttk.LabelFrame(frame, text="Check (read-only)", padding=8)
        chk.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        frame.rowconfigure(1, weight=1)
        chk.columnconfigure(0, weight=1)
        self.report = tk.Text(chk, width=88, height=12, wrap="word", relief="flat",
                              background=win.cget("background"))
        self.report.grid(row=0, column=0, sticky="nsew")
        for level, (_, color) in self.LEVEL.items():
            self.report.tag_configure(level, foreground=color)
        self.report.tag_configure("mono", font="TkFixedFont")
        ttk.Button(chk, text="Check again", command=self.check).grid(row=1, column=0, sticky="e", pady=(4, 0))

        self.wine_vars = {}
        if IS_LINUX:
            wine = ttk.LabelFrame(frame, text="Wine (Linux)", padding=8)
            wine.grid(row=2, column=0, sticky="ew", pady=(8, 0))
            wine.columnconfigure(1, weight=1)
            self.wine_vars["binary"] = tk.StringVar(value=st["wine_binary"])
            self.wine_vars["prefix"] = tk.StringVar(value=st["wine_prefix"])
            ttk.Label(wine, text="Wine executable").grid(row=0, column=0, sticky="w", **pad)
            ttk.Combobox(wine, textvariable=self.wine_vars["binary"], values=wine_candidates()
                         ).grid(row=0, column=1, sticky="ew", **pad)
            ttk.Button(wine, text="Browse…", command=self.browse_wine).grid(row=0, column=2, **pad)
            ttk.Label(wine, text="Wine prefix").grid(row=1, column=0, sticky="w", **pad)
            ttk.Entry(wine, textvariable=self.wine_vars["prefix"]).grid(row=1, column=1, sticky="ew", **pad)
            ttk.Label(wine, text="(auto from location)", foreground="#666").grid(row=1, column=2, **pad)
            ttk.Label(wine, text="Environment\n(KEY=value per line)").grid(row=2, column=0, sticky="nw", **pad)
            self.env_box = tk.Text(wine, height=3, font="TkFixedFont")
            self.env_box.insert("1.0", st["wine_env"])
            self.env_box.grid(row=2, column=1, columnspan=2, sticky="ew", **pad)

        mods = ttk.LabelFrame(frame, text="Mods (BepInEx)", padding=8)
        mods.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        mods.columnconfigure(0, weight=1)
        self.mods_lbl = ttk.Label(mods, text="-", wraplength=440, justify="left")
        self.mods_lbl.grid(row=0, column=0, rowspan=2, sticky="w")
        self.btn_bep_install = ttk.Button(mods, text="Install BepInEx", command=self.install_bepinex)
        self.btn_bep_install.grid(row=0, column=1, sticky="e", padx=(6, 0))
        self.btn_bep_remove = ttk.Button(mods, text="Remove BepInEx and mods", command=self.remove_bepinex)
        self.btn_bep_remove.grid(row=0, column=2, sticky="e", padx=(6, 0))
        ttk.Label(mods, foreground="#666", text="Servers that require mods are checked on Connect; "
                  "you are asked before anything is downloaded.").grid(row=2, column=0, columnspan=3,
                                                                      sticky="w", pady=(4, 0))

        opts = ttk.LabelFrame(frame, text="On Connect", padding=8)
        opts.grid(row=4, column=0, sticky="ew", pady=(8, 0))
        self.launch_var = tk.BooleanVar(value=bool(st["launch_game"]))
        self.close_var = tk.BooleanVar(value=bool(st["close_after_launch"]))
        ttk.Checkbutton(opts, text="Open the game on Connect", variable=self.launch_var
                        ).pack(anchor="w")
        ttk.Checkbutton(opts, text="Close the launcher after starting the game", variable=self.close_var
                        ).pack(anchor="w")

        net = ttk.LabelFrame(frame, text="Server List", padding=8)
        net.grid(row=5, column=0, sticky="ew", pady=(8, 0))
        self.country_var = tk.BooleanVar(value=bool(st["show_country"]))
        ttk.Checkbutton(net, text="Show each server's country flag (looks up the server IP at api.country.is)",
                        variable=self.country_var).pack(anchor="w")

        btns = ttk.Frame(frame)
        btns.grid(row=6, column=0, sticky="ew", pady=(8, 0))
        self.btn_restore = ttk.Button(btns, text="Restore original cake.cfg", command=self.restore)
        self.btn_restore.pack(side="left")
        ttk.Label(btns, text=f"{BASE_NAME} v{APP_VERSION}", foreground="#888").pack(side="left", padx=12)
        ttk.Button(btns, text="Save", command=self.save).pack(side="right")
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right", padx=6)
        self.check()

    def _set_path(self, path):
        self.path_var.set(str(path))
        self.check()

    def browse_folder(self):
        path = filedialog.askdirectory(parent=self.win, title="PTCGO folder",
                                       initialdir=self.path_var.get() or str(Path.home()))
        if path:
            self._set_path(path)

    def browse_file(self):
        path = filedialog.askopenfilename(parent=self.win, title="cake.cfg or the game .exe",
                                          filetypes=[("cake.cfg / game exe", "*.cfg *.exe"), ("All files", "*")])
        if path:
            self._set_path(path)

    def browse_wine(self):
        path = filedialog.askopenfilename(parent=self.win, title="Wine executable")
        if path:
            self.wine_vars["binary"].set(path)

    def auto_detect(self):
        found = autodetect()
        if not found:
            messagebox.showinfo(APP_NAME, "No PTCGO install found in the usual places.\n"
                                "Use Browse to point to it.", parent=self.win)
        elif len(found) == 1:
            self._set_path(found[0])
        else:
            self._choose(found)

    def _choose(self, found):
        self.app.single_window("choose_install", lambda: self._build_choose(found))

    def _build_choose(self, found):
        pick = tk.Toplevel(self.win)
        pick.title("Several installs found")
        pick.transient(self.win)
        lb = tk.Listbox(pick, width=100, height=min(8, len(found)))
        for f in found:
            lb.insert("end", str(f))
        lb.selection_set(0)
        lb.pack(fill="both", expand=True, padx=10, pady=10)

        def use():
            if lb.curselection():
                self._set_path(found[lb.curselection()[0]])
            pick.destroy()

        lb.bind("<Double-1>", lambda e: use())
        ttk.Button(pick, text="Use selected", command=use).pack(anchor="e", padx=10, pady=(0, 10))
        return pick

    def check(self):
        rows, info = inspect_game(self.path_var.get().strip(), self.app.store.servers)
        self.info = info
        box = self.report
        box.configure(state="normal")
        box.delete("1.0", "end")
        for level, label, detail in rows:
            mark, _ = self.LEVEL[level]
            box.insert("end", f"{mark} {label}: ", level)
            box.insert("end", f"{detail}\n")
        if info["head"]:
            box.insert("end", "\nFirst lines read from cake.cfg:\n")
            box.insert("end", info["head"] + "\n", "mono")
        box.configure(state="disabled")
        has_backup = bool(info["cake"]) and backup_path(info["cake"]).exists()
        self.btn_restore.configure(state="normal" if has_backup else "disabled")
        if has_backup:
            box.configure(state="normal")
            box.insert("end", f"\nBackup of the original: {backup_path(info['cake']).name}\n")
            box.configure(state="disabled")
        self._refresh_mods()
        if IS_LINUX and info["prefix"] and not self.wine_vars["prefix"].get():
            self.wine_vars["prefix"].set(str(info["prefix"]))
        if IS_LINUX and not self.wine_vars["binary"].get() and wine_candidates():
            self.wine_vars["binary"].set(wine_candidates()[0])

    def _refresh_mods(self, busy=None):
        game_dir = mods_game_dir(self.info)
        if busy:
            text, state = busy, None
        elif game_dir is None:
            text = ("Not available for the macOS app yet." if self.info.get("exe")
                    else "Set the game location first.")
            state = None
        else:
            state = bepinex_state(game_dir)
            text = {"installed": "BepInEx: installed", "missing": "BepInEx: not installed",
                    "partial": "BepInEx: incomplete (reinstall it)"}[state]
            record = read_mods_record(game_dir)
            if record:
                text += "\nMods installed by the launcher: " + ", ".join(
                    f"{m.get('name', g)} {m.get('version', '')}".strip() for g, m in sorted(record.items()))
            disabled = game_dir / BEPINEX_DIR / DISABLED_DIR
            if disabled.is_dir() and any(disabled.iterdir()):
                text += "\nKept for other servers (disabled): " + ", ".join(sorted(p.name for p in disabled.iterdir()))
        self.mods_lbl.configure(text=text)
        self.btn_bep_install.configure(state="normal" if state in ("missing", "partial") else "disabled")
        self.btn_bep_remove.configure(state="normal" if state in ("installed", "partial") else "disabled")

    def _run_bg(self, busy_text, fn, done):
        """Runs fn() in a thread; done(result, error) is called on the Tk thread."""
        result = {}
        self._refresh_mods(busy=busy_text)
        self.btn_bep_install.configure(state="disabled")
        self.btn_bep_remove.configure(state="disabled")

        def work():
            try:
                result["value"] = fn()
            except (OSError, ValueError, zipfile.BadZipFile) as e:
                result["error"] = e

        thread = threading.Thread(target=work, daemon=True)
        thread.start()

        def poll():
            if thread.is_alive():
                self.win.after(100, poll)
                return
            if self.win.winfo_exists():
                self._refresh_mods()
            done(result.get("value"), result.get("error"))

        self.win.after(100, poll)

    def install_bepinex(self):
        game_dir = mods_game_dir(self.info)
        if not game_dir or not messagebox.askyesno(
                APP_NAME, f"Download BepInEx {BEPINEX_VERSION} (mod loader) from its official release and "
                f"install it in the game folder?\n\n{BEPINEX_URL}\n\n{game_dir}", parent=self.win):
            return

        def done(_value, error):
            if error:
                messagebox.showerror(APP_NAME, f"BepInEx was not installed:\n{error}", parent=self.win)
            else:
                self.app._status(f"BepInEx {BEPINEX_VERSION} installed.")

        self._run_bg("Installing BepInEx…", lambda: install_bepinex(game_dir), done)

    def remove_bepinex(self):
        game_dir = mods_game_dir(self.info)
        if not game_dir or not messagebox.askyesno(
                APP_NAME, "Remove BepInEx and the mods installed by the launcher from the game folder?\n"
                "Plugins you added yourself are kept.\n\n" + str(game_dir), parent=self.win):
            return

        def done(kept, error):
            if error:
                messagebox.showerror(APP_NAME, f"Could not remove BepInEx:\n{error}", parent=self.win)
                return
            note = f" Kept your own plugins: {', '.join(kept)}." if kept else ""
            self.app._status("BepInEx removed." + note)

        self._run_bg("Removing BepInEx…", lambda: remove_bepinex(game_dir), done)

    def restore(self):
        cake = self.info["cake"]
        if not cake or not messagebox.askyesno(
                APP_NAME, f"Put back the cake.cfg saved before the launcher's first change?\n\n{cake}",
                parent=self.win):
            return
        try:
            restore_cake_cfg(cake)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Restore failed:\n{e}", parent=self.win)
            return
        self.check()
        self.app._refresh_game_line()
        self.app._status("Original cake.cfg restored.")

    def save(self):
        self.check()
        path = self.path_var.get().strip()
        if path and not self.info["cake"]:
            if not messagebox.askyesno(APP_NAME, "No cake.cfg found at that location. Save anyway?",
                                       parent=self.win):
                return
        data = self.app.settings.data
        data["game_path"] = str(self.info["cake"] or path)
        data["launch_game"] = self.launch_var.get()
        data["close_after_launch"] = self.close_var.get()
        country_changed = data.get("show_country", True) != self.country_var.get()
        data["show_country"] = self.country_var.get()
        if IS_LINUX:
            data["wine_binary"] = self.wine_vars["binary"].get().strip()
            data["wine_prefix"] = self.wine_vars["prefix"].get().strip()
            data["wine_env"] = self.env_box.get("1.0", "end").strip()
        self.app.settings.save()
        self.app._refresh_game_line()
        if country_changed:
            for net in self.app.net.values():
                net.pop("cc", None)
            self.app._test(list(self.app.store.servers), quiet=True)
        self.app._status("Settings saved.")
        self.win.destroy()


def main():
    root = tk.Tk(className="ptcgo-launcher")  # WM_CLASS "Ptcgo-launcher" (matches the .desktop entry)
    LauncherApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
