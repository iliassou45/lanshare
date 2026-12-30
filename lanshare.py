#!/usr/bin/env python3
"""
LanShare - fast file sharing between your own devices on the same Wi-Fi.

Run this on every laptop:   python3 lanshare.py
A browser tab opens. Devices find each other automatically (UDP broadcast),
then files go straight from one laptop to the other over HTTP on your LAN.
No internet, no accounts, no dependencies beyond Python 3.8+.

Before files arrive, LanShare asks you to Accept or Decline them. Text and links can be sent too.
Received files land in ~/Downloads/LanShare (change with --dir).
"""
import argparse
import hashlib
import hmac
import http.client
import json
import mimetypes
import os
import platform
import shutil
import ssl
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP = "lanshare/1"
VERSION = "1.8.0"            # bump with tools/release.py, which also writes update.json
UPDATE_REPO = "iliassou45/lanshare"
UPDATE_BRANCH = "main"
# Below 49152 on purpose: Windows (Hyper-V/WSL/Docker) reserves random port blocks above it.
HTTP_PORT = 41817
DISCOVERY_PORT = int(os.environ.get("LANSHARE_DISCOVERY_PORT") or 41818)   # env: for tests
CHUNK = 1024 * 1024          # 1 MiB
ANNOUNCE_EVERY = 2.0         # seconds
PEER_TIMEOUT = 8.0           # seconds without a hello -> peer gone

# Where LanShare keeps its own files. A packaged LanShare.exe can live anywhere (even a
# read-only folder), so it uses %LOCALAPPDATA%\LanShare; the plain script keeps them next to itself.
FROZEN = getattr(sys, "frozen", False)
RES_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))   # bundled icon
if FROZEN:
    DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "LanShare")
else:
    DATA_DIR = os.path.dirname(os.path.abspath(__file__))
os.makedirs(DATA_DIR, exist_ok=True)
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")


def _app_browsers():
    """Chromium browsers that can show a page as its own app window (no tabs, no address bar)."""
    if os.name != "nt":
        return []
    roots = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    rel = [r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"]
    return [os.path.join(root, r) for r in rel for root in roots
            if root and os.path.isfile(os.path.join(root, r))]


def open_ui(url):
    """Show LanShare in its own window (Edge/Chrome app mode); fall back to a normal browser tab."""
    # Windows groups app windows on the taskbar by a name Edge makes from the URL's host and path
    # (not the port), so a bare http://127.0.0.1:PORT/ would share a taskbar button with any other
    # local app window, such as vt studio. The /lanshare path gives LanShare its own button.
    app_url = url.rstrip("/") + "/lanshare"
    for exe in _app_browsers():
        try:
            # Own profile: a separate taskbar entry, no Edge sign-in/first-run screens, and the
            # page keeps polling (so incoming-file prompts show) even when the window is behind others.
            subprocess.Popen([exe, f"--app={app_url}","--window-size=980,820",
                              "--user-data-dir=" + os.path.join(
                                  os.environ.get("LOCALAPPDATA") or DATA_DIR, "LanShare", "app-window"),
                              "--no-first-run", "--no-default-browser-check",
                              "--disable-background-timer-throttling",
                              "--disable-renderer-backgrounding",
                              "--disable-backgrounding-occluded-windows",
                              "--disable-features=CalculateNativeWinOcclusion"],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True)
            return
        except OSError:
            continue
    webbrowser.open(url)


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_json(path, data):
    """Write through a temporary file, so a crash can't leave half a file behind."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


SETTINGS_LOCK = threading.Lock()


def save_settings(**kw):
    with SETTINGS_LOCK:
        s = load_settings()
        s.update(kw)
        try:
            write_json(SETTINGS_FILE, s)
        except OSError:
            pass


STATE = {
    "id": uuid.uuid4().hex[:12],
    "name": platform.node() or "laptop",
    "port": HTTP_PORT,
    "dir": os.path.join(os.path.expanduser("~"), "Downloads", "LanShare"),
    "receiving": True,
}
PEERS = {}       # id -> {name, ip, port, last}
MANUAL = set()   # (ip, port) added by hand when broadcast is blocked
HISTORY = []     # newest first, sent and received: see add_history()
INCOMING = {}    # transfer id -> {name, from, got, total, start}
LOCK = threading.Lock()

# ---- asking before files come in
# A sender first POSTs /offer (file list); we hold that request until the user taps Accept or
# Decline here (or OFFER_WAIT runs out). Accepting lets that sender's IP upload for a while.
# Older senders skip /offer and PUT /upload directly: then the upload itself waits for an answer.
OFFER_WAIT = 90          # seconds to wait for the user
APPROVE_SECS = 300       # after Accept, uploads from that IP go through for this long (renewed per file)
OFFERS = {}              # offer id -> {id, ip, from, files, created, event, decision}
APPROVED = {}            # ip -> time until which uploads are allowed
BATCH_DIRS = {}          # (ip, batch, top folder) -> folder created for that transfer


# ---- trusted devices: once you tick "Always accept", that device's files come in without asking.
# A laptop is known by its id (kept in settings.json); senders that send no id (phones, older
# laptops) are known by name + IP. Ids are announced to the whole Wi-Fi, so a sender also proves itself
# with a secret it made up for this receiver (X-LanShare-Key header; we keep only its hash). A device
# trusted before 1.5.2 has no hash yet: it gets one the first time it sends a key.
# Traffic is not encrypted, so this stops impostors, not somebody who can read the Wi-Fi.
def trust_key(ip, sender, sid):
    return "id:" + sid if sid else f"name:{sender}@{ip}"


def trusted_devices():
    t = load_settings().get("trusted")
    return t if isinstance(t, dict) else {}


def set_trusted(key, info):
    t = trusted_devices()
    if info is None:
        t.pop(key, None)
    else:
        t[key] = info
    save_settings(trusted=t)


def is_trusted(key, secret):
    t = trusted_devices().get(key)
    if not isinstance(t, dict):
        return False
    if not t.get("secret"):
        if secret:
            set_trusted(key, {**t, "secret": secret_hash(secret)})
        return True
    return bool(secret) and hmac.compare_digest(t["secret"], secret_hash(secret))


def secret_hash(secret):
    return hashlib.sha256(secret.encode("utf-8", "replace")).hexdigest() if secret else ""


SEND_KEY_LOCK = threading.Lock()


def send_key(peer_id):
    """The secret this laptop shows to that one device, made the first time we send to it."""
    with SEND_KEY_LOCK:
        keys = load_settings().get("send_keys")
        keys = keys if isinstance(keys, dict) else {}
        if peer_id not in keys:
            keys[peer_id] = uuid.uuid4().hex + uuid.uuid4().hex
            save_settings(send_keys=keys)
        return keys[peer_id]


LAST_UI = [0.0]          # last time the browser page polled /api/state

# ---- text and links (1.6.0): POST /text?from=&id= with {"text": "..."} and the same X-LanShare-Key as files.
# Text is shown, never run or opened by itself. From a trusted device it also goes straight to the clipboard.
# Older receivers don't know /text: a phone answers 404, a laptop 403 "forbidden".
TEXT_MAX = 100_000       # characters
TEXTS = []               # received texts the page hasn't shown yet: {id, from, peer, text, time, copied}
MESSAGES_MAX = 1000      # newest messages the Messages page shows


def text_title(text):
    """First line, shortened: how a text shows up in History."""
    line = next((l.strip() for l in text.splitlines() if l.strip()), "")
    return (line[:80] + "…") if len(line) > 80 else (line or "(empty text)")


def is_link(text):
    t = text.strip()
    return t.lower().startswith(("http://", "https://")) and not any(c.isspace() for c in t)


def set_clipboard(text):
    """Put text on the Windows clipboard. False if that is not possible (other systems, clipboard busy)."""
    data = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-16-le") + b"\0\0"
    return _clipboard_put([(13, data)])                       # CF_UNICODETEXT


def set_clipboard_files(paths):
    """Put files on the Windows clipboard, as Explorer's Copy does: Ctrl+V pastes them in a folder,
    a chat or a document. False if that is not possible."""
    if not paths:
        return False
    names = "".join(os.path.normpath(p) + "\0" for p in paths) + "\0"
    dropfiles = struct.pack("<IiiII", 20, 0, 0, 0, 1)          # DROPFILES: names follow, wide characters
    return _clipboard_put([(15, dropfiles + names.encode("utf-16-le")),   # CF_HDROP
                           ("Preferred DropEffect", struct.pack("<I", 1))])   # a copy, not a move


def _clipboard_put(items):
    """items: (format number or registered format name, bytes). Windows only."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes as w
    user, kernel = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    user.OpenClipboard.argtypes, user.SetClipboardData.argtypes = [w.HWND], [w.UINT, w.HANDLE]
    user.SetClipboardData.restype = w.HANDLE
    user.RegisterClipboardFormatW.argtypes, user.RegisterClipboardFormatW.restype = [w.LPCWSTR], w.UINT
    kernel.GlobalAlloc.argtypes, kernel.GlobalAlloc.restype = [w.UINT, ctypes.c_size_t], w.HGLOBAL
    kernel.GlobalLock.argtypes, kernel.GlobalLock.restype = [w.HGLOBAL], ctypes.c_void_p
    kernel.GlobalUnlock.argtypes, kernel.GlobalFree.argtypes = [w.HGLOBAL], [w.HGLOBAL]
    for _ in range(10):                        # another program may have it open for a moment
        if user.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return False
    try:
        user.EmptyClipboard()
        for fmt, data in items:
            if isinstance(fmt, str):
                fmt = user.RegisterClipboardFormatW(fmt)
            mem = kernel.GlobalAlloc(0x0042, len(data))       # GMEM_MOVEABLE | GMEM_ZEROINIT
            ptr = kernel.GlobalLock(mem) if mem else None
            if not ptr:
                return False
            ctypes.memmove(ptr, data, len(data))
            kernel.GlobalUnlock(mem)
            if not user.SetClipboardData(fmt, mem):           # Windows owns mem from here
                kernel.GlobalFree(mem)
                return False
        return True
    finally:
        user.CloseClipboard()


def to_recycle_bin(path):
    """Delete a file or folder into the Recycle Bin, so it can still be restored. Other systems: delete it."""
    if os.name != "nt":
        if os.path.isdir(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
        return
    import ctypes
    from ctypes import wintypes as w

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _pack_ = 1 if ctypes.sizeof(ctypes.c_void_p) == 4 else 8   # shellapi.h packs it to 1 on 32-bit Windows
        _fields_ = [("hwnd", w.HWND), ("wFunc", w.UINT), ("pFrom", w.LPCWSTR), ("pTo", w.LPCWSTR),
                    ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", w.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", w.LPCWSTR)]
    shell = ctypes.WinDLL("shell32")
    shell.SHFileOperationW.argtypes = [ctypes.POINTER(SHFILEOPSTRUCTW)]
    # FO_DELETE; FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    op = SHFILEOPSTRUCTW(None, 3, os.path.abspath(path) + "\0", None, 0x40 | 0x10 | 0x4 | 0x400, False, None, None)
    err = shell.SHFileOperationW(ctypes.byref(op))
    if err or op.fAnyOperationsAborted:
        raise OSError(f"Windows could not delete it (code {err})")

# ---- transfers that can continue after the connection drops
# The sender gives every file a random id ("tid"). If the connection breaks, the receiver keeps the
# .part file; the sender asks GET /partial?tid=.. how much arrived and uploads the rest with offset=..
# Only the sender knows the tid, so knowing it is what allows continuing without asking the user again.
PARTIALS = {}            # tid -> {part, final, total, time, active, conn}
DONE_TIDS = {}           # tid -> time: finished, in case the final "ok" got lost on the way back
PARTIALS_FILE = os.path.join(DATA_DIR, "partials.json")
PARTIAL_KEEP = 2 * 86400  # seconds an unfinished file is kept before it is deleted
OUTGOING = {}            # tid -> bytes sent so far, for files sent by path (see STAGED)
CANCELLED = {}           # tid -> time the user pressed Cancel
BROKEN = {}              # tid -> time sending it was interrupted
STAGED = {}              # pid -> {path, rel, size, top_path, taken}: files from right-click > Send to


def clean_tid(raw):
    return raw if raw and 16 <= len(raw) <= 64 and raw.isalnum() else None


def save_partials():
    with LOCK:
        data = {t: {k: p[k] for k in ("part", "final", "total", "time", "topdir")} for t, p in PARTIALS.items()}
    try:
        write_json(PARTIALS_FILE, data)
    except OSError:
        pass


def load_partials():
    try:
        with open(PARTIALS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        for tid, p in data.items():
            if clean_tid(tid) and str(p["part"]).endswith(".part") and os.path.isfile(p["part"]):
                PARTIALS[tid] = {**p, "active": False, "conn": None}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass


def prune_partials():
    """Forget old unfinished files and delete what arrived of them."""
    old = time.time() - PARTIAL_KEEP
    with LOCK:
        gone = [PARTIALS.pop(t) for t in [t for t, p in PARTIALS.items() if p["time"] < old and not p["active"]]]
        for d in (DONE_TIDS, CANCELLED, BROKEN):
            for t in [t for t, when in d.items() if when < old]:
                d.pop(t)
    for p in gone:
        remove_quietly(p["part"])
    if gone:
        save_partials()


def remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass


def stop_partial(tid):
    """If that file is still being received on a dead connection, end it. Returns its record, or None."""
    with LOCK:
        p = PARTIALS.get(tid)
        conn = p["conn"] if p and p["active"] else None
    if conn:
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        for _ in range(50):
            if not p["active"]:
                break
            time.sleep(0.1)
    with LOCK:
        return PARTIALS.get(tid)


# ---- history: kept in history.json so it survives a restart
HISTORY_FILE = os.path.join(DATA_DIR, "history.json")
HISTORY_MAX = 2000
HISTORY_DIRTY = threading.Event()
ARRIVED = []             # received files not announced yet (see arrivals_loop)
# Opening one of these would run it, so the page only offers "Show in folder" for them.
RUNNABLE = {".exe", ".msi", ".bat", ".cmd", ".com", ".scr", ".ps1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".hta",
            ".lnk", ".reg", ".pif", ".cpl", ".jar", ".py", ".pyw", ".msc", ".url", ".appref-ms", ".msix", ".appx"}


IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".avif"}   # what the page can show
VIDEO_EXT = {".mp4", ".webm", ".m4v", ".mov", ".ogv"}


def add_history(direction, name, size, other, path=None, folder=None, folder_path=None, batch="", text=None, peer=""):
    entry = {"id": uuid.uuid4().hex[:12], "dir": direction, "name": name, "size": size, "other": other,
             "time": time.time(), "path": path, "folder": folder, "folder_path": folder_path, "batch": batch}
    if text is not None:                       # a message: text or a link instead of a file (1.6.0+)
        entry["text"] = text
        entry["peer"] = peer                   # the other device's id ("" for devices that don't send one)
    elif direction == "in":
        entry["opened"] = False                # shows "New" until it is opened or shown (1.7.1+)
    with LOCK:
        HISTORY.insert(0, entry)
        del HISTORY[HISTORY_MAX:]
        if direction == "in" and text is None:
            ARRIVED.append(entry)
    HISTORY_DIRTY.set()
    if direction == "in":
        flash_window()


def same_row(e, r):
    """e is r, or one more file of the folder that r's row stands for (see group_history). Hold LOCK."""
    return e is r or bool(r["folder"] and e["folder"] == r["folder"] and e["dir"] == r["dir"] and
                          (e["folder_path"] or e["batch"]) == (r["folder_path"] or r["batch"]))


def mark_opened(r):
    """It was opened or shown: no more "New" on it (on every file of it, for a folder)."""
    with LOCK:
        for e in HISTORY:
            if same_row(e, r):
                e["opened"] = True
    HISTORY_DIRTY.set()


def history_rows(ids):
    """The history entries the page's rows (by id) stand for, folder rows by their folder."""
    ids = set(ids)
    with LOCK:
        return [e for e in HISTORY if e["id"] in ids]


def row_path(r):
    return r["folder_path"] if r["folder"] else r["path"]


def flash_window():
    """Make LanShare's taskbar button blink orange until its window is looked at (Windows only)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes as w

        class FLASHWINFO(ctypes.Structure):
            _fields_ = [("cbSize", w.UINT), ("hwnd", w.HWND), ("dwFlags", w.DWORD), ("uCount", w.UINT),
                        ("dwTimeout", w.DWORD)]
        user = ctypes.WinDLL("user32")
        user.FindWindowW.argtypes, user.FindWindowW.restype = [w.LPCWSTR, w.LPCWSTR], w.HWND
        user.GetForegroundWindow.restype = w.HWND
        user.FlashWindowEx.argtypes = [ctypes.POINTER(FLASHWINFO)]
        hwnd = user.FindWindowW("Chrome_WidgetWin_1", "LanShare")
        if not hwnd or hwnd == user.GetForegroundWindow():
            return
        info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x2 | 0xC, 0, 0)   # FLASHW_TRAY | FLASHW_TIMERNOFG
        user.FlashWindowEx(ctypes.byref(info))
    except Exception as e:
        print(f"  ! flash: {e!r}")


def load_history():
    try:
        with open(HISTORY_FILE, encoding="utf-8") as f:
            data = json.load(f)
        need = ("id", "dir", "name", "size", "other", "time", "path", "folder", "folder_path", "batch")
        HISTORY[:] = [r for r in data if isinstance(r, dict) and all(k in r for k in need)][:HISTORY_MAX]
    except (OSError, ValueError, TypeError):
        pass


def save_history():
    HISTORY_DIRTY.clear()
    with LOCK:
        data = list(HISTORY)
    try:
        write_json(HISTORY_FILE, data)
    except OSError:
        pass


def history_writer():
    while True:
        HISTORY_DIRTY.wait()
        time.sleep(1)                          # a folder adds many rows at once: write them together
        save_history()


def arrivals_loop():
    """One notification per transfer, once it has gone quiet, instead of one per file."""
    while True:
        time.sleep(1)
        with LOCK:
            if not ARRIVED or INCOMING or time.time() - ARRIVED[-1]["time"] < 2:
                continue
            got = list(ARRIVED)
            ARRIVED.clear()
        who = ", ".join(sorted({r["other"] for r in got}))
        folders = {r["folder"] for r in got if r["folder"]}
        if len(got) == 1:
            what = got[0]["name"]
        elif len(folders) == 1 and all(r["folder"] for r in got):
            what = f"{folders.pop()} ({len(got)} files)"
        else:
            what = f"{len(got)} files"
        last = got[-1]
        TRAY.notify(f"Received from {who}", what, last["folder_path"] or os.path.dirname(last["path"]))


def shutdown_now():
    save_history()
    TRAY.remove()
    os._exit(0)


def ask_user(ip, sender, files, key=None, secret=""):
    """Show an Accept/Decline prompt and wait. True = accepted, False = declined, None = no answer."""
    if key and is_trusted(key, secret):        # trusted: no prompt
        with LOCK:
            APPROVED[ip] = time.time() + APPROVE_SECS
        print(f"  ok {sender} ({ip}) is trusted: accepting {len(files)} file(s)")
        return True
    with LOCK:
        offer = next((o for o in OFFERS.values() if o["ip"] == ip and o["decision"] is None), None)
        if offer is None:
            offer = {"id": uuid.uuid4().hex[:12], "ip": ip, "from": sender, "files": list(files),
                     "created": time.time(), "event": threading.Event(), "decision": None, "waiting": 0,
                     "key": key, "secret": secret_hash(secret)}
            OFFERS[offer["id"]] = offer
            no_page = time.time() - LAST_UI[0] > 3
        else:                                  # same sender asked again while the prompt is up
            offer["files"] += [f for f in files if f not in offer["files"]]
            no_page = False
        offer["waiting"] += 1
    print(f"  ?? {sender} ({ip}) wants to send {len(offer['files'])} file(s)")
    if no_page:                                # nobody is looking at LanShare: open it so the prompt is seen
        try:
            open_ui(f"http://127.0.0.1:{STATE['port']}/")
        except Exception:
            pass
    offer["event"].wait(OFFER_WAIT)
    with LOCK:
        offer["waiting"] -= 1
        if offer["waiting"] <= 0:
            OFFERS.pop(offer["id"], None)
        decision = offer["decision"]
        if decision is None:
            offer["decision"] = False          # expired: stop showing it
        if decision:
            APPROVED[ip] = time.time() + APPROVE_SECS
    return decision


# --------------------------------------------------------------------------- discovery
def hello_packet(kind="hello"):
    return json.dumps({"app": APP, "kind": kind, "id": STATE["id"],
                       "name": STATE["name"], "port": STATE["port"], "device": "laptop"}).encode()


def discovery_loop():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        sock.bind(("", DISCOVERY_PORT))
    except OSError as e:
        print(f"  ! auto-discovery unavailable (UDP {DISCOVERY_PORT}: {e}); add devices by IP instead")
        return

    def announcer():
        while True:
            for target in broadcast_targets():
                try:
                    sock.sendto(hello_packet(), (target, DISCOVERY_PORT))
                except OSError:
                    pass
            with LOCK:
                manual = list(MANUAL)
            for ip, port in manual:
                probe_manual(ip, port)
            time.sleep(ANNOUNCE_EVERY)

    threading.Thread(target=announcer, daemon=True).start()

    while True:
        try:
            data, (ip, _) = sock.recvfrom(4096)
            msg = json.loads(data.decode())
        except (OSError, ValueError):
            continue
        if msg.get("app") != APP or msg.get("id") == STATE["id"]:
            continue
        add_peer(msg["id"], msg.get("name", "?"), ip, int(msg.get("port", HTTP_PORT)), msg.get("device"))
        if msg.get("kind") == "hello":   # answer directly so new devices appear instantly
            try:
                sock.sendto(hello_packet("reply"), (ip, DISCOVERY_PORT))
            except OSError:
                pass


def broadcast_targets():
    targets = {"255.255.255.255"}
    ip = local_ip()
    if ip and ip.count(".") == 3:   # also the /24 broadcast; helps on macOS / multi-NIC
        targets.add(ip.rsplit(".", 1)[0] + ".255")
    return targets


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))   # no packet is sent; just picks the LAN interface
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def add_peer(pid, name, ip, port, device=None):
    # "device" is "laptop" or "phone"; older app versions don't send it
    with LOCK:
        PEERS[pid] = {"name": name, "ip": ip, "port": port, "last": time.time(),
                      "device": device if device in ("laptop", "phone") else "unknown"}


def probe_manual(ip, port):
    try:
        c = http.client.HTTPConnection(ip, port, timeout=2)
        c.request("GET", "/hello")
        info = json.loads(c.getresponse().read())
        if info.get("app") == APP and info.get("id") != STATE["id"]:
            add_peer(info["id"], info["name"], ip, port, info.get("device"))
    except (OSError, ValueError, KeyError):
        pass


def live_peers():
    now = time.time()
    trusted = trusted_devices()
    with LOCK:
        return [{"id": k, "name": v["name"], "ip": v["ip"], "port": v["port"],
                 "device": v.get("device", "unknown"),
                 "trusted": "id:" + k in trusted or f"name:{v['name']}@{v['ip']}" in trusted}
                for k, v in PEERS.items() if now - v["last"] < PEER_TIMEOUT]


# --------------------------------------------------------------------------- files
def safe_name(raw):
    name = os.path.basename(raw.replace("\\", "/")).strip().lstrip(".")
    name = "".join(ch for ch in name if ch not in '<>:"|?*\x00' and ord(ch) >= 32)
    return name or "file"


def safe_parts(raw):
    """'Trip/day 1/a.jpg' -> ['Trip', 'day 1', 'a.jpg'], with '..', drive letters and odd characters removed."""
    parts = []
    for piece in str(raw).replace("\\", "/").split("/"):
        piece = "".join(ch for ch in piece if ch not in '<>:"|?*\x00' and ord(ch) >= 32).strip().strip(".").strip()
        if piece:
            parts.append(piece[:120])
    parts = parts[-12:]                         # keep paths a sane depth
    return parts or ["file"]


def unique_dir(parent, name):
    path, n = os.path.join(parent, name), 1
    while os.path.exists(path):
        path = os.path.join(parent, f"{name} ({n})")
        n += 1
    os.makedirs(path)
    return path


def summarize(files):
    """Folders first (with how many files and bytes), then loose files: for the Accept prompt."""
    groups, loose = {}, []
    for f in files:
        parts = safe_parts(f.get("name", "file"))
        size = max(int(f.get("size") or 0), 0)
        if len(parts) > 1:
            g = groups.setdefault(parts[0], {"name": parts[0], "folder": True, "count": 0, "size": 0})
            g["count"] += 1
            g["size"] += size
        else:
            loose.append({"name": parts[0], "folder": False, "count": 1, "size": size})
    return list(groups.values()) + loose


def group_history(entries, limit):
    """History for the page: the files of one sent or received folder become one row."""
    out, seen = [], {}
    for r in entries:
        key = (r["dir"], r["folder_path"] or r["batch"], r["folder"]) if r["folder"] else None
        if key in seen:
            seen[key]["count"] += 1
            seen[key]["size"] += r["size"]
            continue
        if len(out) >= limit:
            if not seen:
                break
            continue
        row = {"id": r["id"], "dir": r["dir"], "name": r["folder"] or r["name"], "folder": bool(r["folder"]),
               "count": 1, "size": r["size"], "other": r["other"], "time": r["time"],
               "can_open": bool(r["folder_path"] if r["folder"] else r["path"]) and
               (bool(r["folder"]) or os.path.splitext(r["name"])[1].lower() not in RUNNABLE),
               "can_show": bool(r["folder_path"] or r["path"])}
        if isinstance(r.get("text"), str):
            row["text"] = r["text"]
            row["peer"] = r.get("peer") or ""
        elif not r["folder"] and r["path"]:
            ext = os.path.splitext(r["name"])[1].lower()
            row["media"] = "image" if ext in IMAGE_EXT else "video" if ext in VIDEO_EXT else ""
        if r["dir"] == "in" and r.get("opened") is False:
            row["new"] = True
        out.append(row)
        if key:
            seen[key] = row
    return out


def unique_path(folder, name):
    base, ext = os.path.splitext(name)
    path, n = os.path.join(folder, name), 1
    while os.path.exists(path) or os.path.exists(path + ".part"):
        path = os.path.join(folder, f"{base} ({n}){ext}")
        n += 1
    return path


def open_folder(path):
    os.makedirs(path, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(path)  # noqa
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def show_in_folder(path):
    if sys.platform.startswith("win"):
        subprocess.Popen(f'explorer /select,"{os.path.normpath(path)}"')
    else:
        open_folder(os.path.dirname(path))


def stage_paths(paths):
    """Files and folders given on the command line (right-click > Send to > LanShare)."""
    added = 0
    for top in paths:
        top = os.path.abspath(top)
        if os.path.isdir(top):
            base = os.path.basename(top.rstrip("\\/")) or "folder"
            found = ((os.path.join(d, n), base + "/" + os.path.relpath(os.path.join(d, n), top).replace(os.sep, "/"), top)
                     for d, _, names in os.walk(top) for n in names)
        else:
            found = [(top, os.path.basename(top), None)]
        for path, rel, top_path in found:
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if added >= 20000:
                return added
            with LOCK:
                STAGED[uuid.uuid4().hex] = {"path": path, "rel": rel, "size": size, "top_path": top_path, "taken": False}
            added += 1
    return added


# --------------------------------------------------------------------------- Windows: tray icon, start-up, Send to
class Tray:
    """Icon next to the clock, through the Windows API directly (no extra packages). Does nothing elsewhere."""
    def __init__(self):
        self.data = None
        self.folder = None
        self.show = False                      # clicking the notification opens LanShare (texts)

    def start(self):
        if os.name == "nt":
            threading.Thread(target=self._run_safely, daemon=True).start()

    def _run_safely(self):
        try:
            self._run()
        except Exception as e:                 # LanShare works fine without its icon
            self.data = None
            print(f"  ! no tray icon: {e!r}")

    def _run(self):
        import ctypes
        from ctypes import wintypes as w
        user, shell, kernel = ctypes.WinDLL("user32"), ctypes.WinDLL("shell32"), ctypes.WinDLL("kernel32")
        LRESULT = ctypes.c_ssize_t
        PROC = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

        class WNDCLASS(ctypes.Structure):
            _fields_ = [("style", w.UINT), ("proc", PROC), ("clsextra", ctypes.c_int), ("wndextra", ctypes.c_int),
                        ("instance", w.HINSTANCE), ("icon", w.HICON), ("cursor", w.HANDLE), ("brush", w.HBRUSH),
                        ("menu", w.LPCWSTR), ("name", w.LPCWSTR)]

        class ICONDATA(ctypes.Structure):      # NOTIFYICONDATAW
            _fields_ = [("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
                        ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * 128),
                        ("dwState", w.DWORD), ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256),
                        ("uVersion", w.UINT), ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
                        ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", w.HICON)]

        user.DefWindowProcW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        user.DefWindowProcW.restype = LRESULT
        user.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD] + [ctypes.c_int] * 4 + \
            [w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID]
        user.CreateWindowExW.restype = w.HWND
        user.LoadImageW.argtypes = [w.HINSTANCE, w.LPCWSTR, w.UINT, ctypes.c_int, ctypes.c_int, w.UINT]
        user.LoadImageW.restype = w.HANDLE
        user.CreatePopupMenu.restype = w.HMENU
        user.AppendMenuW.argtypes = [w.HMENU, w.UINT, ctypes.c_size_t, w.LPCWSTR]
        user.TrackPopupMenu.argtypes = [w.HMENU, w.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND, w.LPVOID]
        user.DestroyMenu.argtypes = [w.HMENU]
        user.SetForegroundWindow.argtypes = [w.HWND]
        user.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        user.GetMessageW.argtypes = [ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT]
        kernel.GetModuleHandleW.argtypes = [w.LPCWSTR]
        kernel.GetModuleHandleW.restype = w.HMODULE
        shell.Shell_NotifyIconW.argtypes = [w.DWORD, ctypes.POINTER(ICONDATA)]
        shell.Shell_NotifyIconW.restype = w.BOOL
        self.ctypes, self.shell = ctypes, shell
        callback, recreated = 0x8001, user.RegisterWindowMessageW("TaskbarCreated")

        def menu(hwnd):
            m = user.CreatePopupMenu()
            for i, text in enumerate(("Open LanShare", "Open received files", None, "Quit LanShare"), 1):
                user.AppendMenuW(m, 0 if text else 0x800, i if text else 0, text)
            pt = w.POINT()
            user.GetCursorPos(ctypes.byref(pt))
            user.SetForegroundWindow(hwnd)     # otherwise the menu doesn't close when clicking elsewhere
            pick = user.TrackPopupMenu(m, 0x0100 | 0x0002, pt.x, pt.y, 0, hwnd, None)
            user.PostMessageW(hwnd, 0, 0, 0)
            user.DestroyMenu(m)
            if pick == 1:
                show_ui()
            elif pick == 2:
                open_folder(STATE["dir"])
            elif pick == 4:
                print("quit from the tray icon")
                shutdown_now()

        def proc(hwnd, msg, wp, lp):
            try:
                if msg == callback:
                    if lp == 0x0202:           # left click
                        show_ui()
                    elif lp == 0x0205:         # right click
                        menu(hwnd)
                    elif lp == 0x0405 and self.show:                 # notification about a text clicked
                        show_ui()
                    elif lp == 0x0405 and self.folder and os.path.isdir(self.folder):   # notification clicked
                        open_folder(self.folder)
                    return 0
                if msg == recreated and self.data:   # Explorer restarted: the icon is gone, add it again
                    shell.Shell_NotifyIconW(0, ctypes.byref(self.data))
                    return 0
            except Exception as e:
                print(f"  ! tray: {e!r}")
            return user.DefWindowProcW(hwnd, msg, wp, lp)

        self.proc = PROC(proc)                 # keep a reference: Windows calls it later
        wc = WNDCLASS()
        wc.proc, wc.instance, wc.name = self.proc, kernel.GetModuleHandleW(None), "LanShareTray"
        user.RegisterClassW(ctypes.byref(wc))
        hwnd = user.CreateWindowExW(0, "LanShareTray", "LanShareTray", 0, 0, 0, 0, 0, None, None, wc.instance, None)
        if not hwnd:
            raise OSError("no window")
        size = user.GetSystemMetrics(49) or 16
        ico = os.path.join(RES_DIR, "lanshare.ico")
        icon = user.LoadImageW(None, ico, 1, size, size, 0x10)
        large = user.GetSystemMetrics(11) or 32
        d = ICONDATA()
        d.cbSize, d.hWnd, d.uID, d.uFlags = ctypes.sizeof(ICONDATA), hwnd, 1, 1 | 2 | 4
        d.hBalloonIcon = user.LoadImageW(None, ico, 1, large, large, 0x10)   # notifications need a large one
        d.uCallbackMessage, d.hIcon, d.szTip = callback, icon, f"LanShare: {STATE['name']}"[:127]
        for _ in range(60):                    # right after signing in, the taskbar may not be there yet
            if shell.Shell_NotifyIconW(0, ctypes.byref(d)):
                self.data = d
                break
            time.sleep(1)
        msg = w.MSG()
        while user.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user.TranslateMessage(ctypes.byref(msg))
            user.DispatchMessageW(ctypes.byref(msg))

    def notify(self, title, text, folder=None, show=False):
        d = self.data
        if not d:
            return
        self.folder, self.show = folder, show
        d.uFlags, d.szInfoTitle, d.szInfo, d.dwInfoFlags = 1 | 2 | 4 | 0x10, title[:63], text[:255], 4 | 0x20
        if not self.shell.Shell_NotifyIconW(1, self.ctypes.byref(d)):
            print("  ! tray: Windows did not take the notification")
        d.uFlags = 1 | 2 | 4                   # so re-adding the icon later doesn't repeat the message

    def remove(self):
        if self.data:
            self.shell.Shell_NotifyIconW(2, self.ctypes.byref(self.data))
            self.data = None


TRAY = Tray()


def focus_window():
    """Bring an open LanShare window to the front. False if there is none."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes as w
    user = ctypes.WinDLL("user32")
    user.FindWindowW.argtypes, user.FindWindowW.restype = [w.LPCWSTR, w.LPCWSTR], w.HWND
    user.ShowWindow.argtypes, user.SetForegroundWindow.argtypes = [w.HWND, ctypes.c_int], [w.HWND]
    user.IsIconic.argtypes = [w.HWND]
    hwnd = user.FindWindowW("Chrome_WidgetWin_1", "LanShare")
    if not hwnd:
        return False
    if user.IsIconic(hwnd):
        user.ShowWindow(hwnd, 9)
    user.SetForegroundWindow(hwnd)
    return True


def show_ui():
    if not focus_window():
        open_ui(f"http://127.0.0.1:{STATE['port']}/")


# Two shortcuts that Windows reads by itself; no registry changes. Deleting the file undoes it.
SHORTCUTS = {
    "autostart": (r"Microsoft\Windows\Start Menu\Programs\Startup\LanShare.lnk", "--no-browser"),
    "sendto": (r"Microsoft\Windows\SendTo\LanShare.lnk", "--send"),
}


def shortcut_path(kind):
    return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), SHORTCUTS[kind][0])


def integrations():
    if os.name != "nt":
        return None
    return {k: os.path.exists(shortcut_path(k)) for k in SHORTCUTS}


def set_shortcut(kind, on):
    path = shortcut_path(kind)
    if not on:
        if os.path.exists(path):
            os.remove(path)
        return
    exe, args = sys.executable, SHORTCUTS[kind][1]
    if not FROZEN:
        alt = os.path.join(os.path.dirname(exe), "pythonw.exe")     # no console window
        exe = alt if os.path.exists(alt) else exe
        args = f'"{os.path.abspath(__file__)}" {args}'
    env = dict(os.environ, LS_LNK=path, LS_EXE=exe, LS_ARGS=args, LS_DIR=APP_DIR,
               LS_ICON=os.path.join(RES_DIR, "lanshare.ico"))
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                    "$ErrorActionPreference='Stop';$l=(New-Object -ComObject WScript.Shell).CreateShortcut($env:LS_LNK);"
                    "$l.TargetPath=$env:LS_EXE;$l.Arguments=$env:LS_ARGS;$l.WorkingDirectory=$env:LS_DIR;"
                    "$l.IconLocation=$env:LS_ICON;$l.Description='Send files with LanShare';$l.Save()"],
                   env=env, check=True, timeout=60, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


# --------------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "LanShare"

    def log_message(self, fmt, *args):
        pass

    def is_local(self):
        """True for LanShare's own page on this laptop. A website open in the browser also connects from
        127.0.0.1, so its Origin (and Host, against DNS tricks) must be ours too."""
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return False
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        return host.rsplit(":", 1)[0] in ("127.0.0.1", "localhost") and origin in (None, "http://" + host)

    def query(self):
        return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---- GET
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/hello":                       # open to LAN: used for manual add
            return self.send_json({"app": APP, "id": STATE["id"], "name": STATE["name"], "device": "laptop"})
        if path == "/partial":                     # open to LAN: how much of an interrupted file arrived
            return self.report_partial(self.query())
        if not self.is_local():                    # the UI is only for this laptop
            return self.send_json({"error": "forbidden"}, 403)
        if path in ("/", "/lanshare"):         # /lanshare: the app window's address (see open_ui)
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if path == "/favicon.ico":                 # the LanShare icon, kept next to this script
            try:
                with open(os.path.join(RES_DIR, "lanshare.ico"), "rb") as f:
                    body = f.read()
            except OSError:
                return self.send_json({"error": "no icon"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", "image/x-icon")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if path.startswith("/api/browse"):         # look at a phone's photos/videos/files (phone must allow it)
            return self.browse_proxy(path, dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query)))
        if path == "/api/file":                    # a photo or video from History, for the Files grid
            return self.serve_history_file(self.query())
        if path == "/api/messages":                # every conversation: texts sent and received, oldest first
            with LOCK:
                msgs = [{"id": r["id"], "dir": r["dir"], "other": r["other"], "peer": r.get("peer") or "",
                         "text": r["text"], "time": r["time"]} for r in HISTORY if isinstance(r.get("text"), str)]
            return self.send_json({"messages": msgs[:MESSAGES_MAX][::-1]})
        if path == "/api/state":
            LAST_UI[0] = time.time()
            with LOCK:
                history = group_history(HISTORY, 100)
                incoming = [dict(v) for v in INCOMING.values()]
                offers = [{"id": o["id"], "from": o["from"], "ip": o["ip"], "count": len(o["files"]),
                           "total": sum(max(int(f.get("size") or 0), 0) for f in o["files"]),
                           "names": [str(f.get("name", "file"))[:120] for f in o["files"][:8]],
                           "items": summarize(o["files"])[:8], "groups": len(summarize(o["files"])),
                           "left": max(0, int(o["created"] + OFFER_WAIT - time.time()))}
                          for o in OFFERS.values() if o["decision"] is None]
            upd = UPDATE["available"]
            return self.send_json({"version": VERSION,
                                   "update": {"available": upd and {"version": upd.get("version"),
                                                                    "notes": upd.get("notes", "")},
                                              "error": UPDATE["error"], "checking": UPDATE["checking"],
                                              "needs_key": UPDATE["needs_key"],
                                              "installing": UPDATE["installing"]},
                                   "me": {"name": STATE["name"], "ip": local_ip(),
                                          "port": STATE["port"], "dir": STATE["dir"],
                                          "receiving": STATE["receiving"]},
                                   "peers": live_peers(), "history": history,
                                   "trusted": [{"key": k, "name": v.get("name", "?"), "ip": v.get("ip", "")}
                                               for k, v in trusted_devices().items()],
                                   "incoming": incoming, "offers": offers, "outgoing": dict(OUTGOING),
                                   "texts": list(TEXTS),
                                   "msg_stamp": next((f"{r['id']}:{len(HISTORY)}" for r in HISTORY
                                                      if isinstance(r.get("text"), str)), ""),
                                   "to_stage": any(not f["taken"] for f in list(STAGED.values())),
                                   "windows": integrations(), "setup_done": bool(load_settings().get("setup_done")),
                                   "now": time.time()})
        self.send_json({"error": "not found"}, 404)

    # ---- POST / PUT
    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        if u.path == "/upload":
            return self.receive_file(q)
        if u.path == "/offer":                     # a device asks before sending (see ask_user)
            return self.receive_offer(q)
        if u.path == "/discard":                   # the sender cancelled: drop what arrived
            return self.discard_partial(q)
        if u.path == "/text":                      # a device sends text or a link (1.6.0+)
            return self.receive_text(q)
        if not self.is_local():
            self.close_connection = True           # its body is not read: don't take it for the next request
            return self.send_json({"error": "forbidden"}, 403)
        if u.path == "/api/send":
            return self.forward_file(q)
        if u.path == "/api/send-path":             # a file from right-click > Send to: read it from disk
            return self.send_path(q)
        if u.path == "/api/partial":               # before retrying: how much did the other device get?
            return self.ask_partial(q)
        if u.path == "/api/cancel":
            return self.cancel_send(q)
        if u.path == "/api/stage-paths":           # from "lanshare.py --send ..."
            length = min(int(self.headers.get("Content-Length") or 0), 1 << 22)
            try:
                paths = [p for p in json.loads(self.rfile.read(length) or b"{}").get("paths", []) if isinstance(p, str)]
            except (ValueError, AttributeError):
                return self.send_json({"error": "bad request"}, 400)
            return self.send_json({"ok": True, "added": stage_paths(paths), "page": time.time() - LAST_UI[0] < 3})
        if u.path == "/api/staged/take":           # the page picks those files up, once
            with LOCK:
                new = [(k, f) for k, f in STAGED.items() if not f["taken"]]
                for _, f in new:
                    f["taken"] = True
            return self.send_json({"files": [{"pid": k, "name": os.path.basename(f["path"]), "rel": f["rel"],
                                              "size": f["size"]} for k, f in new]})
        if u.path == "/api/history/open":
            return self.open_history(q)
        if u.path in ("/api/history/copy", "/api/history/delete"):    # selected rows on the Files page
            length = min(int(self.headers.get("Content-Length") or 0), 1 << 20)
            try:
                ids = [i for i in json.loads(self.rfile.read(length) or b"{}").get("ids", []) if isinstance(i, str)]
            except (ValueError, AttributeError):
                return self.send_json({"error": "bad request"}, 400)
            rows = history_rows(ids)
            return self.copy_rows(rows) if u.path.endswith("copy") else self.delete_rows(rows, q.get("files") == "1")
        if u.path == "/api/history/clear":
            with LOCK:
                HISTORY.clear()
            HISTORY_DIRTY.set()
            return self.send_json({"ok": True})
        if u.path == "/api/windows":               # start with Windows / Send to menu, on or off
            try:
                for kind in SHORTCUTS:
                    if kind in q and os.name == "nt":
                        set_shortcut(kind, q[kind] == "1")
            except (OSError, subprocess.SubprocessError) as e:
                return self.send_json({"error": f"Windows did not allow that: {e}"}, 500)
            save_settings(setup_done=True)
            return self.send_json({"ok": True, "windows": integrations()})
        if u.path == "/api/send-text":             # send the text typed or pasted on the page
            return self.send_text(q)
        if u.path == "/api/text/seen":             # the page showed (or closed) a received text
            with LOCK:
                TEXTS[:] = [t for t in TEXTS if t["id"] != q.get("id")]
            return self.send_json({"ok": True})
        if u.path == "/api/open-link":             # "Open link" on a received text: the default browser
            url = (q.get("url") or "").strip()
            if not is_link(url):
                return self.send_json({"error": "not a web link"}, 400)
            webbrowser.open(url)
            return self.send_json({"ok": True})
        if u.path == "/api/offer":                 # ask the other device to accept a batch
            return self.forward_offer(q)
        if u.path == "/api/offer-reply":           # the user tapped Accept or Decline
            with LOCK:
                offer = OFFERS.get(q.get("id", ""))
                if offer and offer["decision"] is None:
                    offer["decision"] = q.get("ok") == "1"
                    offer["event"].set()
            if offer and offer["decision"] and q.get("trust") == "1" and offer.get("key"):
                set_trusted(offer["key"], {"name": offer["from"], "ip": offer["ip"], "since": time.time(),
                                           "secret": offer.get("secret", "")})
            return self.send_json({"ok": bool(offer)})
        if u.path == "/api/add-peer":
            host = q.get("ip", "").strip()
            port = int(q.get("port") or HTTP_PORT)
            if ":" in host:
                host, _, p = host.rpartition(":")
                port = int(p) if p.isdigit() else port
            with LOCK:
                MANUAL.add((host, port))
            probe_manual(host, port)
            return self.send_json({"ok": True})
        if u.path == "/api/untrust":               # "Remove" in the trusted devices list
            set_trusted(q.get("key", ""), None)
            return self.send_json({"ok": True})
        if u.path == "/api/open-folder":
            open_folder(STATE["dir"])
            return self.send_json({"ok": True})
        if u.path == "/api/quit":                  # the app runs without a window, so quit from the UI
            self.send_json({"ok": True})
            print("quit from the browser")
            threading.Timer(0.3, shutdown_now).start()
            return
        if u.path == "/api/rename":                # name other devices see; remembered across restarts
            name = " ".join((q.get("name") or "").split())[:40]
            if not name:
                return self.send_json({"error": "empty name"}, 400)
            STATE["name"] = name
            save_settings(name=name, renamed=True)
            return self.send_json({"ok": True, "name": name})
        if u.path == "/api/update/check":          # "Check for updates" button
            check_update()
            upd = UPDATE["available"]
            return self.send_json({"version": VERSION, "error": UPDATE["error"], "needs_key": UPDATE["needs_key"],
                                   "available": upd and {"version": upd.get("version"), "notes": upd.get("notes", "")}})
        if u.path == "/api/update/token":          # read-only GitHub key for the private repo
            length = int(self.headers.get("Content-Length") or 0)
            try:
                token = json.loads(self.rfile.read(min(length, 4096)) or b"{}").get("token", "").strip()
            except ValueError:
                token = ""
            if not token:
                return self.send_json({"error": "empty key"}, 400)
            save_settings(github_token=token)
            check_update()
            upd = UPDATE["available"]
            return self.send_json({"version": VERSION, "error": UPDATE["error"],
                                   "available": upd and {"version": upd.get("version"), "notes": upd.get("notes", "")}})
        if u.path == "/api/update/install":        # "Update now": download, swap files, restart
            if UPDATE["installing"]:
                return self.send_json({"error": "already updating"}, 409)
            UPDATE["installing"] = True
            try:
                install_update()
            except Exception as e:
                UPDATE["installing"] = False
                return self.send_json({"error": str(e)}, 500)
            self.send_json({"ok": True, "version": UPDATE["available"].get("version")})
            restart(self.server)
            return
        if u.path == "/api/receiving":
            STATE["receiving"] = q.get("on") == "1"
            return self.send_json({"ok": True})
        self.send_json({"error": "not found"}, 404)

    do_PUT = do_POST

    def refuse(self, length, obj, code):
        """Turn an upload down so that the sender sees why: hanging up in the middle would look like lost Wi-Fi."""
        self.drain(max(length, 0), 5)
        self.close_connection = True
        self.send_json(obj, code)

    def receive_file(self, q):
        """Another device is pushing a file to us. Stream it straight to disk."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
            offset = int(q.get("offset") or 0)
            total = int(q.get("total") or length)
        except ValueError:
            length = offset = total = -1
        if length < 0 or offset < 0 or offset + length != total:
            return self.refuse(length, {"error": "bad size"}, 400)
        if not STATE["receiving"]:
            return self.refuse(length, {"error": "receiving is turned off"}, 403)
        tid = clean_tid(q.get("tid"))
        parts = safe_parts(q.get("name", "file"))
        name = parts[-1]
        sender = q.get("from", self.client_address[0])[:64]
        ip = self.client_address[0]
        rec = None
        if tid and offset:                        # the rest of a file that was interrupted
            with LOCK:
                p = PARTIALS.get(tid)
                if p and not p["active"] and p["total"] == total and os.path.isfile(p["part"]) \
                        and os.path.getsize(p["part"]) == offset:
                    p.update(active=True, conn=self.connection, time=time.time())
                    rec = p
        if offset and not rec:
            return self.refuse(length, {"error": "can't continue this file"}, 409)
        if not rec:
            key = trust_key(ip, sender, q.get("id", "")[:64])
            if APPROVED.get(ip, 0) < time.time():     # not accepted yet (older sender, or trusted): ask now
                if not ask_user(ip, sender, [{"name": "/".join(parts), "size": total}], key,
                                self.headers.get("X-LanShare-Key", "")[:128]):
                    return self.refuse(length, {"error": f"{STATE['name']} did not accept the files"}, 403)
            APPROVED[ip] = time.time() + APPROVE_SECS
            if not self.has_space(total):
                return self.refuse(length, {"error": f"not enough free space on {STATE['name']}"}, 507)
            os.makedirs(STATE["dir"], exist_ok=True)
            folder, topdir = STATE["dir"], None
            if len(parts) > 1:                        # part of a folder: recreate it
                bkey = (ip, q.get("batch", ""), parts[0])
                with LOCK:                            # one fresh "Trip" (or "Trip (1)") per transfer
                    topdir = BATCH_DIRS.get(bkey)
                    if not topdir or not os.path.isdir(topdir):
                        topdir = BATCH_DIRS[bkey] = unique_dir(STATE["dir"], parts[0])
                folder = os.path.join(topdir, *parts[1:-1])
                os.makedirs(folder, exist_ok=True)
            stale = stop_partial(tid) if tid else None
            if stale and not stale["active"]:         # this file starts over: drop the earlier attempt
                remove_quietly(stale["part"])
            with LOCK:
                final = unique_path(folder, name)
                rec = {"part": final + ".part", "final": final, "total": total, "time": time.time(),
                       "topdir": topdir, "active": True, "conn": self.connection}
                open(rec["part"], "wb").close()       # claims the name
                if tid:
                    PARTIALS[tid] = rec
            if tid and total > 8 * CHUNK:             # big files can even continue after a restart
                save_partials()
        got = offset
        info = {"name": os.path.basename(rec["final"]), "from": sender, "got": got, "base": offset,
                "total": total, "start": time.time()}
        ikey = uuid.uuid4().hex
        with LOCK:
            INCOMING[ikey] = info
        self.connection.settimeout(60)                # Wi-Fi gone: notice, instead of waiting forever
        try:
            with open(rec["part"], "ab") as f:
                while got < total:
                    buf = self.rfile.read(min(CHUNK, total - got))
                    if not buf:
                        break
                    f.write(buf)
                    got += len(buf)
                    info["got"] = got
        except OSError:
            got = -1
        finally:
            with LOCK:
                INCOMING.pop(ikey, None)
        if got != total:
            with LOCK:
                discard = not tid or tid in CANCELLED
                if discard and tid:
                    PARTIALS.pop(tid, None)
                rec.update(conn=None, time=time.time())
            if discard:
                remove_quietly(rec["part"])
            rec["active"] = False
            save_partials()
            self.close_connection = True
            try:
                return self.send_json({"error": "incomplete"}, 400)
            except OSError:
                return
        with LOCK:
            final = rec["final"] if not os.path.exists(rec["final"]) else \
                unique_path(os.path.dirname(rec["final"]), os.path.basename(rec["final"]))
            os.replace(rec["part"], final)
            rec["active"] = False
            if tid:
                PARTIALS.pop(tid, None)
                DONE_TIDS[tid] = time.time()
        if tid and (offset or total > 8 * CHUNK):
            save_partials()
        topdir = rec["topdir"]
        add_history("in", os.path.basename(final), total, sender, path=final, batch=q.get("batch", ""),
                    folder=os.path.basename(topdir) if topdir else None, folder_path=topdir)
        print(f"  <- received {os.path.basename(final)} ({human(total)}) from {sender}" + (" (continued)" if offset else ""))
        self.connection.settimeout(None)
        self.send_json({"ok": True, "saved_as": os.path.basename(final)})

    def has_space(self, needed):
        folder = STATE["dir"]
        while not os.path.isdir(folder) and os.path.dirname(folder) != folder:
            folder = os.path.dirname(folder)
        try:
            return shutil.disk_usage(folder).free > needed + 100 * CHUNK
        except OSError:
            return True

    def report_partial(self, q):
        tid = clean_tid(q.get("tid"))
        if not tid:
            return self.send_json({"error": "bad id"}, 400)
        if tid in DONE_TIDS:
            return self.send_json({"ok": True, "done": True})
        p = stop_partial(tid)
        try:
            got = os.path.getsize(p["part"]) if p and not p["active"] else 0
        except OSError:
            got = 0
        self.send_json({"ok": True, "got": got})

    def discard_partial(self, q):
        tid = clean_tid(q.get("tid"))
        if tid:
            with LOCK:
                CANCELLED[tid] = time.time()
            p = stop_partial(tid)
            if p and not p["active"]:
                with LOCK:
                    PARTIALS.pop(tid, None)
                remove_quietly(p["part"])
                save_partials()
        self.send_json({"ok": True})

    def receive_offer(self, q):
        """Another device wants to send files: ask the user, answer when they decide."""
        length = min(int(self.headers.get("Content-Length", "0") or 0), 1 << 20)
        try:
            files = json.loads(self.rfile.read(length) or b"{}").get("files") or []
            files = [{"name": str(f.get("name", "file"))[:200], "size": int(f.get("size") or -1)}
                     for f in files if isinstance(f, dict)][:10000]
        except (ValueError, AttributeError, TypeError):
            return self.send_json({"error": "bad offer"}, 400)
        if not STATE["receiving"]:
            return self.send_json({"error": "receiving is turned off"}, 403)
        if not self.has_space(sum(max(f["size"], 0) for f in files)):
            return self.send_json({"error": f"not enough free space on {STATE['name']}"}, 507)
        sender = q.get("from", self.client_address[0])[:64]
        key = trust_key(self.client_address[0], sender, q.get("id", "")[:64])
        decision = ask_user(self.client_address[0], sender, files or [{"name": "files", "size": -1}], key,
                            self.headers.get("X-LanShare-Key", "")[:128])
        if decision:
            return self.send_json({"ok": True})
        if decision is None:
            return self.send_json({"error": f"no answer from {STATE['name']}"}, 408)
        return self.send_json({"error": f"{STATE['name']} declined"}, 403)

    def read_text_body(self):
        """The "text" of a JSON body, or None if it is missing or too long."""
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length < 0 or length > 4 * TEXT_MAX + 1024:
            self.drain(max(length, 0), 5)
            return None
        try:
            text = json.loads(self.rfile.read(length) or b"{}").get("text")
        except (ValueError, AttributeError):
            return None
        return text if isinstance(text, str) and 0 < len(text) <= TEXT_MAX else None

    def receive_text(self, q):
        """Another device sends text or a link: show it on the page (and copy it, if the device is trusted)."""
        text = self.read_text_body()
        if text is None:
            self.close_connection = True
            return self.send_json({"error": "bad text"}, 400)
        if not STATE["receiving"]:
            return self.send_json({"error": "receiving is turned off"}, 403)
        ip = self.client_address[0]
        sender = q.get("from", ip)[:64]
        trusted = is_trusted(trust_key(ip, sender, q.get("id", "")[:64]), self.headers.get("X-LanShare-Key", "")[:128])
        copied = False
        if trusted:
            try:
                copied = set_clipboard(text)
            except Exception as e:
                print(f"  ! clipboard: {e!r}")
        sid = "".join(c for c in q.get("id", "")[:64] if c.isalnum() or c == "-")
        add_history("in", text_title(text), len(text.encode("utf-8")), sender, text=text, peer=sid)
        with LOCK:
            TEXTS.append({"id": uuid.uuid4().hex[:12], "from": sender, "peer": sid, "text": text, "time": time.time(),
                          "copied": copied})
            del TEXTS[:-20]                    # a flood of texts must not pile up
        print(f"  <- text from {sender} ({ip}), {len(text)} characters" + (", copied" if copied else ""))
        if time.time() - LAST_UI[0] > 3:       # LanShare isn't open: say so next to the clock
            TRAY.notify(f"Message from {sender}" + (" (copied)" if copied else ""), text_title(text), show=True)
        return self.send_json({"ok": True, "copied": copied})

    def send_text(self, q):
        """Pass text from the page on to the peer."""
        text = self.read_text_body()
        if text is None:
            return self.send_json({"error": "The text is empty or too long (100,000 characters at most)."}, 400)
        peer = next((p for p in live_peers() if p["id"] == q.get("peer")), None)
        if not peer:
            return self.send_json({"error": "device is no longer online"}, 404)
        body = json.dumps({"text": text}).encode()
        try:
            conn = http.client.HTTPConnection(peer["ip"], peer["port"], timeout=20)
            conn.request("POST", "/text?" + urllib.parse.urlencode({"from": STATE["name"], "id": STATE["id"]}), body,
                         {"Content-Type": "application/json", "X-LanShare-Key": send_key(peer["id"])})
            resp = conn.getresponse()
            try:
                result = json.loads(resp.read() or b"{}")
            except ValueError:
                result = {}
            conn.close()
        except OSError as e:
            print(f"  ! could not reach {peer['name']}: {e}")
            return self.send_json({"error": f"could not reach {peer['name']}. Is LanShare open there, on the same Wi-Fi?"}, 502)
        if resp.status == 404 or (resp.status == 403 and result.get("error") == "forbidden"):
            return self.send_json({"error": f"{peer['name']} has an older LanShare that can't receive messages. "
                                            "Update LanShare there first."}, 409)
        if resp.status != 200:
            return self.send_json({"error": result.get("error") or f"not accepted ({resp.status})"}, 403)
        add_history("out", text_title(text), len(text.encode("utf-8")), peer["name"], text=text, peer=peer["id"])
        return self.send_json({"ok": True, "copied": bool(result.get("copied"))})

    def forward_offer(self, q):
        """Pass the browser's file list to the peer and wait for its user to accept."""
        length = min(int(self.headers.get("Content-Length", "0") or 0), 1 << 20)
        body = self.rfile.read(length) if length else b"{}"
        peer = next((p for p in live_peers() if p["id"] == q.get("peer")), None)
        if not peer:
            return self.send_json({"error": "device is no longer online"}, 404)
        try:
            conn = http.client.HTTPConnection(peer["ip"], peer["port"], timeout=OFFER_WAIT + 15)
            conn.request("POST", "/offer?" + urllib.parse.urlencode({"from": STATE["name"], "id": STATE["id"]}), body,
                         {"Content-Type": "application/json", "X-LanShare-Key": send_key(peer["id"])})
            resp = conn.getresponse()
            result = json.loads(resp.read() or b"{}")
            conn.close()
        except (OSError, ValueError) as e:
            print(f"  ! could not reach {peer['name']}: {e}")
            return self.send_json({"error": f"could not reach {peer['name']}. Is LanShare open there, on the same Wi-Fi?",
                                   "retry": True}, 502)
        if resp.status == 404 or (resp.status == 403 and result.get("error") == "forbidden"):
            # older LanShare (phone answers 404, laptop 403 "forbidden"): it doesn't ask, just send
            return self.send_json({"ok": True, "legacy": True})
        if resp.status != 200:
            return self.send_json({"error": result.get("error", "not accepted")}, 403)
        return self.send_json({"ok": True})

    def forward_file(self, q):
        """The browser uploads to us locally; we stream it on to the peer as it arrives."""
        length = int(self.headers.get("Content-Length", "0"))
        peer = next((p for p in live_peers() if p["id"] == q.get("peer")), None)
        if not peer:
            self.drain(length)
            return self.send_json({"error": "device is no longer online", "retry": True}, 404)
        tid = clean_tid(q.get("tid"))
        if tid in BROKEN and not int(q.get("offset") or 0):
            # The browser may repeat a broken upload by itself, from the start: skip what already arrived.
            had = self.peer_partial(peer, tid)
            if had.get("done"):
                self.drain(length)
                return self.send_json({"ok": True, "seconds": 0, "bytes": length})
            skip = min(int(had.get("got") or 0), length)
            if skip and self.drain(skip) == 0:
                q, length = {**q, "offset": str(skip)}, length - skip
        self.push(peer, q, length, self.rfile.read)

    def send_path(self, q):
        """Like forward_file, for a file on this laptop's disk (right-click > Send to > LanShare)."""
        item = STAGED.get(q.get("pid", ""))
        peer = next((p for p in live_peers() if p["id"] == q.get("peer")), None)
        if not item:
            return self.send_json({"error": "file not found"}, 410)
        if not peer:
            return self.send_json({"error": "device is no longer online", "retry": True}, 404)
        try:
            with open(item["path"], "rb") as f:
                size = os.fstat(f.fileno()).st_size
                offset = int(q.get("offset") or 0)
                if size != item["size"]:              # edited since it was picked: a resumed copy would be a mix
                    if offset:
                        return self.send_json({"error": "the file changed while it was being sent"}, 410)
                    item["size"] = size
                f.seek(offset)
                self.push(peer, {**q, "total": str(size)}, size - offset, f.read, item)
        except (OSError, ValueError) as e:
            self.send_json({"error": f"could not read the file: {e}"}, 410)

    def push(self, peer, q, length, read, item=None):
        """Upload `length` bytes from read(n) to the peer. Answers the page with ok, or error + retry."""
        tid = clean_tid(q.get("tid"))
        args = {"name": q.get("name", "file"), "from": STATE["name"], "id": STATE["id"], "batch": q.get("batch", "")}
        offset = int(q.get("offset") or 0)
        total = offset + length
        if tid:
            args.update(tid=tid, total=total, offset=offset)
        start = time.time()
        taken, sent, conn = 0, 0, None
        try:
            conn = http.client.HTTPConnection(peer["ip"], peer["port"], timeout=10)
            conn.connect()
            sock = conn.sock
            sock.settimeout(45)                       # for each chunk: longer than this means the Wi-Fi is gone
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * CHUNK)
            conn.putrequest("PUT", "/upload?" + urllib.parse.urlencode(args))
            conn.putheader("Content-Length", str(length))
            conn.putheader("Content-Type", "application/octet-stream")
            conn.putheader("X-LanShare-Key", send_key(peer["id"]))
            conn.endheaders()
            while sent < length and tid not in CANCELLED:
                buf = read(min(CHUNK, length - sent))
                if not buf:
                    break
                taken += len(buf)
                sock.sendall(buf)
                sent += len(buf)
                if item and tid:
                    OUTGOING[tid] = offset + sent
            if sent < length:                         # cancelled, or the page was closed
                self.close_connection = True
                return self.send_json({"error": "cancelled"}, 499)
            sock.settimeout(120)
            resp = conn.getresponse()
            result = json.loads(resp.read() or b"{}")
        except (OSError, ValueError, http.client.HTTPException) as e:
            if tid:
                BROKEN[tid] = time.time()
            self.finish_upload(item, length - taken)
            return self.send_json({"error": f"connection lost: {e}", "retry": True}, 502)
        finally:
            OUTGOING.pop(tid, None)
            if conn:
                conn.close()
        secs = max(time.time() - start, 1e-6)
        if resp.status != 200:
            return self.send_json({"error": result.get("error", "peer refused"),
                                   "retry": resp.status in (400, 409)}, 502)
        parts = safe_parts(q.get("name", "file"))
        add_history("out", parts[-1], total, peer["name"], path=item and item["path"], batch=q.get("batch", ""),
                    folder=parts[0] if len(parts) > 1 else None, folder_path=item and item["top_path"])
        print(f"  -> sent {q.get('name')} ({human(total)}) to {peer['name']} "
              f"at {human(length / secs)}/s")
        self.send_json({"ok": True, "seconds": secs, "bytes": length})

    def finish_upload(self, item, left):
        """Before answering with an error: take in the rest of what the browser is sending. If we just hung up,
        it would miss the answer and send the whole file again by itself."""
        if item is None and left and self.drain(left, 5):
            self.close_connection = True

    def peer_partial(self, peer, tid):
        """How much of this file the peer has: {got, done}, or {offline}."""
        try:
            conn = http.client.HTTPConnection(peer["ip"], peer["port"], timeout=10)
            conn.request("GET", "/partial?tid=" + tid)
            resp = conn.getresponse()
            result = json.loads(resp.read() or b"{}")
            conn.close()
        except (OSError, ValueError, http.client.HTTPException):
            return {"offline": True}
        if resp.status != 200:                        # older LanShare: start the file again
            result = {}
        return {"got": int(result.get("got") or 0), "done": bool(result.get("done"))}

    def ask_partial(self, q):
        peer = next((p for p in live_peers() if p["id"] == q.get("peer")), None)
        tid = clean_tid(q.get("tid"))
        if not peer or not tid:
            return self.send_json({"offline": True})
        self.send_json(self.peer_partial(peer, tid))

    def cancel_send(self, q):
        tid = clean_tid(q.get("tid"))
        peer = next((p for p in live_peers() if p["id"] == q.get("peer")), None)
        if tid:
            CANCELLED[tid] = time.time()

            def tell():                               # so the other device deletes the unfinished part
                try:
                    conn = http.client.HTTPConnection(peer["ip"], peer["port"], timeout=10)
                    conn.request("POST", "/discard?tid=" + tid, b"")
                    conn.getresponse().read()
                    conn.close()
                except (OSError, http.client.HTTPException):
                    pass
            if peer:
                threading.Thread(target=tell, daemon=True).start()
        self.send_json({"ok": True})

    def serve_history_file(self, q):
        """Only files listed in History, only photos and videos, with Range so videos can seek."""
        with LOCK:
            r = next((r for r in HISTORY if r["id"] == q.get("id")), None)
        path = r and not r["folder"] and r["path"]
        ext = os.path.splitext(path or "")[1].lower()
        if not path or ext not in IMAGE_EXT | VIDEO_EXT or not os.path.isfile(path):
            return self.send_json({"error": "not found"}, 404)
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes="):
            a, _, b = rng[6:].split(",")[0].partition("-")
            try:
                if a:
                    start, end = int(a), (int(b) if b else size - 1)
                elif b:
                    start = max(size - int(b), 0)
            except ValueError:
                pass
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(CHUNK, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (OSError, ConnectionError):
            self.close_connection = True

    def copy_rows(self, rows):
        """Copy the files (and folders) of the selected rows, ready to paste with Ctrl+V."""
        paths = list(dict.fromkeys(p for p in (row_path(r) for r in rows) if p and os.path.exists(p)))
        if not paths:
            return self.send_json({"error": "Those files are no longer there. They may have been moved or deleted."}, 404)
        if os.name != "nt":
            return self.send_json({"error": "Copying files works on Windows only."}, 400)
        if not set_clipboard_files(paths):
            return self.send_json({"error": "The clipboard is busy. Try again."}, 409)
        self.send_json({"ok": True, "copied": len(paths), "missing": len(rows) - len(paths)})

    def delete_rows(self, rows, files):
        """Take the selected rows off the list. With files=1, received files also go to the Recycle Bin;
        sent files are never touched: they are the originals."""
        deleted, failed = 0, []
        if files:
            for r in rows:
                p = row_path(r)
                if r["dir"] != "in" or not p or not os.path.exists(p):
                    continue
                if os.path.realpath(p) == os.path.realpath(STATE["dir"]):    # never the whole received folder
                    continue
                try:
                    to_recycle_bin(p)
                    deleted += 1
                except OSError as e:
                    failed.append(f"{r['folder'] or r['name']}: {e}")
        with LOCK:
            HISTORY[:] = [e for e in HISTORY if not any(same_row(e, r) for r in rows)]
        HISTORY_DIRTY.set()
        self.send_json({"ok": not failed, "removed": len(rows), "deleted": deleted, "failed": failed[:5]})

    def open_history(self, q):
        """Open or show something from the history list (only what is in the list, by its id)."""
        with LOCK:
            r = next((r for r in HISTORY if r["id"] == q.get("id")), None)
        path = r and (r["folder_path"] if r["folder"] else r["path"])
        if not path or not os.path.exists(path):
            return self.send_json({"error": "It is no longer there. It may have been moved or deleted."}, 404)
        try:
            if r["folder"]:
                open_folder(path)
            elif q.get("how") == "open" and os.path.splitext(path)[1].lower() not in RUNNABLE:
                if sys.platform.startswith("win"):
                    os.startfile(path)  # noqa
                else:
                    subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])
            else:
                show_in_folder(path)
        except OSError as e:
            return self.send_json({"error": f"Windows could not open it: {e}"}, 500)
        mark_opened(r)
        self.send_json({"ok": True})

    def browse_proxy(self, path, q):
        """Forward /api/browse[/thumb|/file] to the phone's /browse/list|thumb|file and stream the answer back."""
        peer = next((p for p in live_peers() if p["id"] == q.get("peer")), None)
        if not peer:
            return self.send_json({"error": "device is no longer online"}, 404)
        target = {"/api/browse": "/browse/list", "/api/browse/thumb": "/browse/thumb",
                  "/api/browse/file": "/browse/file"}.get(path)
        if not target:
            return self.send_json({"error": "not found"}, 404)
        fwd = {k: v for k, v in q.items() if k in ("kind", "id", "offset", "limit", "dl")}
        try:
            conn = http.client.HTTPConnection(peer["ip"], peer["port"], timeout=30)
            conn.request("GET", target + "?" + urllib.parse.urlencode(fwd))
            resp = conn.getresponse()
            self.send_response(resp.status)
            for h in ("Content-Type", "Content-Length", "Content-Disposition"):
                if resp.getheader(h):
                    self.send_header(h, resp.getheader(h))
            self.send_header("Cache-Control", "private, max-age=300" if target == "/browse/thumb" else "no-store")
            self.end_headers()
            while True:
                buf = resp.read(CHUNK)
                if not buf:
                    break
                self.wfile.write(buf)
            conn.close()
        except (OSError, http.client.HTTPException) as e:
            self.close_connection = True
            try:
                self.send_json({"error": f"could not reach the phone: {e}"}, 502)
            except OSError:
                pass

    def drain(self, n, secs=None):
        """Read and drop n bytes of the request, for at most `secs`. Returns how many are left."""
        end = time.time() + secs if secs else None
        try:
            while n > 0 and not (end and time.time() > end):
                buf = self.rfile.read(min(CHUNK, n))
                if not buf:
                    break
                n -= len(buf)
        except OSError:
            pass
        return n


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


# --------------------------------------------------------------------------- self-update
# The repo's update.json lists the newest version and the files that make it up, each with a
# SHA-256. "Update" downloads them, checks the hashes, swaps them in next to this script and
# restarts LanShare. The repo is public; a GitHub key ("github_token" in settings.json, set with the
# "Update key" button that appears when GitHub refuses) is only needed if it is ever made private.
APP_DIR = os.path.dirname(os.path.abspath(__file__))
UPDATE = {"checking": False, "available": None, "error": None, "checked": 0.0, "installing": False,
          "needs_key": False}
ARGV = list(sys.argv)


def version_tuple(v):
    return tuple(int(x) if x.isdigit() else 0 for x in str(v).split("."))


def github_get(path, timeout=20):
    """Raw bytes of a file in the repo at UPDATE_BRANCH."""
    url = (f"https://api.github.com/repos/{UPDATE_REPO}/contents/"
           f"{urllib.parse.quote(path)}?ref={UPDATE_BRANCH}")
    headers = {"Accept": "application/vnd.github.raw", "User-Agent": "LanShare-updater"}
    token = load_settings().get("github_token")
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as r:
        return r.read()


def check_update():
    """Ask GitHub for update.json; remember the newer version, if any."""
    if FROZEN:
        UPDATE["error"] = "This copy of LanShare is a packaged .exe and can't update itself."
        return UPDATE
    UPDATE["checking"] = True
    try:
        info = json.loads(github_get("update.json"))
        newer = version_tuple(info.get("version", "0")) > version_tuple(VERSION)
        UPDATE["available"] = info if newer else None
        UPDATE["error"] = None
        UPDATE["needs_key"] = False
    except Exception as e:      # offline, GitHub down, private repo without a token...
        code = getattr(e, "code", None)
        if code in (401, 403, 404):
            UPDATE["error"] = ("GitHub refused the update key. Paste a new one with \"Update key\"."
                               if load_settings().get("github_token") else
                               "Updates need a GitHub key first. Click \"Update key\" and paste it.")
            UPDATE["needs_key"] = True
        else:
            UPDATE["error"] = f"Could not check for updates: {e}"
    finally:
        UPDATE["checking"] = False
        UPDATE["checked"] = time.time()
    return UPDATE


def install_update():
    """Download every file in update.json, verify it, replace the local copies, restart."""
    # Read update.json again first: the one from the last check can be hours old, and if a newer
    # version came out since then, its checksums no longer match the files on GitHub.
    for attempt in range(2):
        check_update()
        info = UPDATE.get("available")
        if not info:
            raise RuntimeError(UPDATE.get("error") or "LanShare is already up to date.")
        try:
            return _install(info)
        except ChecksumMismatch:
            if attempt:
                raise RuntimeError("The update did not download correctly (checksum mismatch). Try again in a few minutes.")
            time.sleep(3)                               # GitHub was changing under us: read it all again


class ChecksumMismatch(Exception):
    pass


def _install(info):
    staged = []
    try:
        for name, meta in info.get("files", {}).items():
            if os.path.basename(name) != name:          # only files next to lanshare.py
                raise RuntimeError(f"bad file name in update.json: {name}")
            data = github_get(meta["path"], timeout=60)
            if hashlib.sha256(data).hexdigest() != meta["sha256"].lower():
                raise ChecksumMismatch(name)
            tmp = os.path.join(APP_DIR, name + ".new")
            with open(tmp, "wb") as f:
                f.write(data)
            staged.append((tmp, os.path.join(APP_DIR, name)))
        for tmp, dest in staged:
            if os.path.exists(dest):
                shutil.copy2(dest, dest + ".old")       # one step back, in case
            os.replace(tmp, dest)
    finally:
        for tmp, _ in staged:
            if os.path.exists(tmp):
                os.remove(tmp)
    print(f"updated to {info.get('version')}; restarting")


def restart(server):
    """Start a fresh LanShare on the same port and stop this one."""
    def go():
        time.sleep(0.5)                 # let the HTTP answer reach the page
        try:
            server.socket.close()       # free the port for the new process
        except OSError:
            pass
        args = ARGV[1:ARGV.index("--send")] if "--send" in ARGV else ARGV[1:]
        args = [a for a in args if a != "--no-browser"]
        if "--port" not in args:
            args += ["--port", str(STATE["port"])]
        exe = sys.executable
        if os.name == "nt" and sys.stdout is not sys.__stdout__:   # pythonw run: stay windowless
            alt = os.path.join(os.path.dirname(exe), "pythonw.exe")
            exe = alt if os.path.exists(alt) else exe
        subprocess.Popen([exe, os.path.join(APP_DIR, "lanshare.py")] + args + ["--no-browser"],
                         cwd=APP_DIR, close_fds=True)
        shutdown_now()
    threading.Thread(target=go, daemon=True).start()


def update_loop():
    """Look for updates a minute after start, then every 6 hours."""
    time.sleep(60)
    while True:
        check_update()
        prune_partials()
        time.sleep(6 * 3600)


# --------------------------------------------------------------------------- UI
PAGE = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>LanShare</title>
<link rel="icon" href="/favicon.ico">
<script>
// Theme before first paint: "system" (default), "light" or "dark", remembered on this laptop.
(function(){const m=matchMedia('(prefers-color-scheme: dark)'),pick=()=>{const t=localStorage.getItem('theme')||'system';
 document.documentElement.dataset.theme=t==='system'?(m.matches?'dark':'light'):t};pick();m.addEventListener('change',pick);window.applyTheme=pick})();
</script>
<style>
:root{color-scheme:light;--bg:#f4f6f9;--panel:#fff;--side:#fafbfc;--ink:#0f172a;--ink2:#334155;--mute:#64748b;--line:#e4e7ec;--line2:#f0f2f5;
 --acc:#2563eb;--acc-soft:#eaf1fe;--ok:#16a34a;--ok-soft:#dcfce7;--bad:#dc2626;--bad-soft:#fee2e2;
 --shadow:0 1px 2px rgba(16,24,40,.05),0 1px 3px rgba(16,24,40,.06);--shadow-lg:0 24px 60px rgba(15,23,42,.28)}
html[data-theme=dark]{color-scheme:dark;--bg:#0b0f15;--panel:#121821;--side:#0e131a;--ink:#e7ebf1;--ink2:#c3cbd7;--mute:#8b97a9;--line:#232c38;--line2:#19212b;
 --acc:#5b8def;--acc-soft:#162540;--ok:#22c55e;--ok-soft:#0f2f1c;--bad:#f87171;--bad-soft:#341619;--shadow:0 1px 2px rgba(0,0,0,.4);--shadow-lg:0 24px 60px rgba(0,0,0,.6)}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;display:flex;overflow:hidden;font:14px/1.5 "Segoe UI Variable Text","Segoe UI",system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--ink);-webkit-font-smoothing:antialiased}
svg.i{width:18px;height:18px;flex:none;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
/* ---- sidebar */
#side{width:236px;flex:none;background:var(--side);border-right:1px solid var(--line);display:flex;flex-direction:column;padding:18px 12px 14px}
.brand{display:flex;align-items:center;gap:10px;padding:2px 10px 20px;font-weight:700;font-size:16.5px;letter-spacing:-.01em}
.brand img{width:30px;height:30px;border-radius:8px}
nav{display:flex;flex-direction:column;gap:2px}
nav a{display:flex;align-items:center;gap:11px;padding:9px 11px;border-radius:9px;color:var(--ink2);text-decoration:none;font-weight:500;cursor:pointer;user-select:none}
nav a:hover{background:var(--line2)}nav a.on{background:var(--acc-soft);color:var(--acc)}
.badge{margin-left:auto;min-width:20px;text-align:center;background:var(--acc);color:#fff;border-radius:10px;font-size:11px;font-weight:600;padding:0 6px;line-height:19px}
.badge.dot{min-width:8px;width:8px;height:8px;padding:0;border-radius:50%}
.side-foot{margin-top:auto;border-top:1px solid var(--line);padding:14px 10px 0;display:flex;flex-direction:column;gap:10px}
.me b{display:block;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.me span{font-size:12.5px;color:var(--mute)}
.recvline{display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:13px;color:var(--ink2)}
.ver{font-size:11.5px;color:var(--mute)}
/* ---- top bar and views */
#main{flex:1;display:flex;flex-direction:column;min-width:0}
header.top{height:62px;flex:none;display:flex;align-items:center;gap:12px;padding:0 26px;border-bottom:1px solid var(--line);background:var(--panel)}
header.top h1{font-size:18px;font-weight:650;margin:0;flex:1;letter-spacing:-.01em}
.search{position:relative;width:min(340px,38vw)}
#q{width:100%;font:inherit;padding:8px 58px 8px 36px;border-radius:10px;border:1px solid var(--line);background:var(--bg);color:var(--ink);outline:none}
#q:focus{border-color:var(--acc);box-shadow:0 0 0 3px color-mix(in srgb,var(--acc) 20%,transparent)}
.search svg{position:absolute;left:11px;top:50%;transform:translateY(-50%);color:var(--mute);width:16px;height:16px}
.search kbd{position:absolute;right:9px;top:50%;transform:translateY(-50%);font-family:inherit;font-size:11px;line-height:1;color:var(--mute);border:1px solid var(--line);border-radius:5px;padding:3px 5px;background:var(--panel)}
.icon-btn{width:38px;height:38px;display:grid;place-items:center;border-radius:10px;border:1px solid var(--line);background:var(--panel);color:var(--ink2);cursor:pointer;padding:0}
.icon-btn:hover{background:var(--line2)}
.view{flex:1;overflow:auto;padding:24px 26px 40px;display:none}.view.on{display:block}
.wrap{max-width:1080px;margin:0 auto;display:flex;flex-direction:column;gap:18px}
.grid2{display:grid;grid-template-columns:minmax(0,.95fr) minmax(0,1.25fr);gap:18px;align-items:start}
@media (max-width:920px){#topupd span{display:none}.grid2{grid-template-columns:1fr}#side{width:68px}#side .lbl,.brand span,.side-foot{display:none}nav a{justify-content:center}.badge{position:absolute;margin:-22px 0 0 22px}}
/* ---- cards and controls */
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px 20px;box-shadow:var(--shadow)}
.card h2{font-size:12.5px;font-weight:650;color:var(--mute);text-transform:uppercase;letter-spacing:.06em;margin:0 0 14px;display:flex;align-items:center;gap:8px}
.card h2 .sp{flex:1}
.muted{color:var(--mute);font-size:13px}.err{color:var(--bad)}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
button{font:inherit;font-weight:500;padding:8px 14px;border-radius:9px;border:1px solid var(--line);background:var(--panel);color:var(--ink);cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:7px;white-space:nowrap}
button:hover{background:var(--line2)}button:disabled{opacity:.5;cursor:default}
button:focus-visible,a:focus-visible,input:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
.primary{background:var(--acc);border-color:var(--acc);color:#fff}.primary:hover{background:var(--acc);filter:brightness(1.07)}
.danger{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 35%,var(--line))}.danger:hover{background:var(--bad-soft)}
.bbtn{padding:4px 11px;font-size:12.5px;border-radius:8px}.x{padding:3px 8px;font-size:12px;border-radius:7px;color:var(--mute)}
input[type=text],input[type=password],input:not([type]){font:inherit;padding:8px 11px;border-radius:9px;border:1px solid var(--line);background:var(--bg);color:var(--ink);outline:none;min-width:0}
input[type=text]:focus,input[type=password]:focus,input:not([type]):focus{border-color:var(--acc);box-shadow:0 0 0 3px color-mix(in srgb,var(--acc) 20%,transparent)}
input.sw{appearance:none;-webkit-appearance:none;width:40px;height:23px;border-radius:12px;background:color-mix(in srgb,var(--mute) 40%,var(--line));position:relative;cursor:pointer;transition:background .2s;flex:none;margin:0}
input.sw::after{content:"";position:absolute;top:3px;left:3px;width:17px;height:17px;border-radius:50%;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.3);transition:left .2s}
input.sw:checked{background:var(--acc)}input.sw:checked::after{left:20px}
input[type=checkbox]:not(.sw){accent-color:var(--acc);width:16px;height:16px;margin:0}
/* ---- devices */
.peer{display:flex;align-items:center;gap:12px;padding:11px 12px;border:1px solid var(--line);border-radius:12px;margin-bottom:8px;cursor:pointer;transition:border-color .15s,background .15s}
.peer:hover{border-color:color-mix(in srgb,var(--acc) 45%,var(--line))}
.peer.sel{border-color:var(--acc);background:var(--acc-soft);box-shadow:0 0 0 3px color-mix(in srgb,var(--acc) 14%,transparent)}
.avatar{width:40px;height:40px;border-radius:11px;background:var(--acc-soft);color:var(--acc);display:grid;place-items:center;flex:none}
.peer.sel .avatar{background:var(--acc);color:#fff}
.dev{width:22px;height:22px}
.pinfo{flex:1;min-width:0}.pinfo b{display:block;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.pinfo span{font-size:12.5px;color:var(--mute)}
.online{width:8px;height:8px;border-radius:50%;background:var(--ok);box-shadow:0 0 0 3px var(--ok-soft);flex:none}
.empty{text-align:center;padding:26px 10px;color:var(--mute)}
.empty .ic{width:46px;height:46px;border-radius:12px;background:var(--line2);display:grid;place-items:center;margin:0 auto 10px;color:var(--mute)}
.spin{animation:spin 1.6s linear infinite}@keyframes spin{to{transform:rotate(360deg)}}
details summary{cursor:pointer;color:var(--mute);font-size:13px;margin-top:6px}
/* ---- send */
#drop{border:1.5px dashed color-mix(in srgb,var(--mute) 45%,transparent);border-radius:14px;padding:30px 20px;text-align:center;cursor:pointer;background:var(--bg);transition:border-color .15s,background .15s}
#drop:hover,#drop.over{border-color:var(--acc);background:var(--acc-soft)}
.drop-ic{width:50px;height:50px;border-radius:14px;background:var(--acc-soft);color:var(--acc);display:grid;place-items:center;margin:0 auto 12px}
#drop:hover .drop-ic,#drop.over .drop-ic{background:var(--acc);color:#fff}
#drop b{display:block;font-size:15px;margin-bottom:2px}
.staged{display:flex;align-items:center;gap:10px;padding:8px 2px;border-bottom:1px solid var(--line2)}
.staged b{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:500}
#stagebox{margin-top:14px;border:1px solid var(--line);border-radius:12px;padding:10px 14px 14px}
#textbox{margin-top:16px;padding-top:14px;border-top:1px solid var(--line2)}
textarea{font:inherit;width:100%;min-height:74px;max-height:260px;resize:vertical;padding:9px 11px;border-radius:10px;border:1px solid var(--line);background:var(--bg);color:var(--ink);outline:none;display:block}
textarea:focus{border-color:var(--acc);box-shadow:0 0 0 3px color-mix(in srgb,var(--acc) 20%,transparent)}
.textview{white-space:pre-wrap;overflow-wrap:anywhere;max-height:300px;overflow:auto;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin:10px 0 2px;font-size:14px;user-select:text}
.ft.text{--c:#0d9488}
.col{display:flex;flex-direction:column;gap:18px;min-width:0}
.rthumb{width:40px;height:40px;border-radius:10px;overflow:hidden;flex:none;background:var(--line2);position:relative}
.rrow .rthumb{width:34px;height:34px}
.rthumb img,.rthumb video,.gimg img,.gimg video{width:100%;height:100%;object-fit:cover;display:block}
.rthumb .play{position:absolute;inset:0;display:grid;place-items:center;color:#fff;font-size:12px;text-shadow:0 1px 4px rgba(0,0,0,.7)}
.fgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:14px;margin:4px 0 10px}
.gtile{border:1px solid var(--line);border-radius:12px;overflow:hidden;background:var(--panel);display:flex;flex-direction:column}
.gth{aspect-ratio:4/3;background:var(--line2);cursor:pointer;position:relative;display:grid;place-items:center}
.gimg{position:absolute;inset:0}.gimg .play{position:absolute;inset:0;display:grid;place-items:center;color:#fff;font-size:30px;text-shadow:0 1px 6px rgba(0,0,0,.6)}
.gicon .ft{width:64px;height:64px;font-size:14px;border-radius:14px}.gicon .ft svg{width:28px!important;height:28px!important}
.gmeta{padding:8px 10px 10px;min-width:0}.gmeta b{display:block;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.gmeta span{font-size:12px;color:var(--mute);display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.gact{display:flex;gap:6px;margin-top:6px;flex-wrap:wrap}
.seg button{display:inline-flex;gap:6px}
.avatar{position:relative}.shield{position:absolute;right:-5px;bottom:-5px;width:19px;height:19px;border-radius:50%;background:var(--ok);color:#fff;display:grid;place-items:center;border:2px solid var(--panel)}
.shield svg{width:11px;height:11px;stroke-width:2.4}
.rrow{display:flex;align-items:center;gap:12px;padding:7px 8px;margin:0 -8px;border-radius:10px;cursor:pointer}
.rrow:hover{background:var(--line2)}.rrow .ft{width:34px;height:34px;font-size:9.5px}
.rrow .hmain b{font-weight:600}
.reclist.open{max-height:420px;overflow:auto;margin-right:-10px;padding-right:10px}
.x.more{margin-top:6px;width:100%;color:var(--acc);font-weight:600}.rrow .hact{opacity:0}.rrow:hover .hact{opacity:1}
/* ---- messages */
#v-messages{padding:0;overflow:hidden}#v-messages.on{display:flex}
.convs{width:280px;flex:none;border-right:1px solid var(--line);background:var(--panel);overflow:auto;padding:12px 10px}
.conv{display:flex;align-items:center;gap:11px;padding:9px 10px;border-radius:11px;cursor:pointer;position:relative}
.conv:hover{background:var(--line2)}.conv.sel{background:var(--acc-soft)}
.conv .avatar{width:38px;height:38px;position:relative}.conv .online{position:absolute;right:-2px;bottom:-2px;border:2px solid var(--panel);box-shadow:none;width:11px;height:11px}
.conv .pinfo span{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.conv .badge{margin-left:0}
#selbar{display:none;position:sticky;top:0;z-index:5;align-items:center;gap:8px;padding:8px 10px;margin:4px 0 8px;border-radius:12px;background:var(--acc-soft);border:1px solid var(--acc)}
#selbar.on{display:flex}#selbar .sp{flex:1}#selbar b{font-size:14px;color:var(--ink)}
.bbtn.danger{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 40%,transparent)}.bbtn.danger:hover{background:var(--bad);color:#fff}
.ck{flex:none;width:20px;height:20px;border-radius:6px;border:2px solid var(--mute);background:var(--panel);display:grid;place-items:center;cursor:pointer;opacity:0;transition:opacity .12s}
.ck svg{width:13px;height:13px;stroke:#fff;stroke-width:3.2;fill:none;display:none}
.ck.on{background:var(--acc);border-color:var(--acc)}.ck.on svg{display:block}
.hrow:hover .ck,.gtile:hover .ck,.selmode .ck{opacity:1}
.selmode .hrow,.selmode .gth{cursor:pointer}.selmode .hact,.selmode .gact{visibility:hidden}
.hrow.sel{background:color-mix(in srgb,var(--acc) 12%,transparent)}
.gtile>.ck{position:absolute;top:8px;right:8px;z-index:3;box-shadow:0 1px 4px rgba(0,0,0,.3)}
.gtile.sel{border-color:var(--acc);box-shadow:0 0 0 2px var(--acc)}
.newtag,.hmain .newtag{display:inline-block;background:#ef4444;color:#fff;border-radius:9px;font-size:10px;font-weight:700;letter-spacing:.04em;padding:0 7px;line-height:17px;margin-right:6px;vertical-align:1px;text-transform:uppercase;flex:none}
.gtile{position:relative}.gtile>.newtag{position:absolute;top:8px;left:8px;z-index:2;box-shadow:0 1px 4px rgba(0,0,0,.3)}
.chat{flex:1;display:flex;flex-direction:column;min-width:0;background:var(--bg)}
.chat-head{height:58px;flex:none;display:flex;align-items:center;gap:11px;padding:0 22px;border-bottom:1px solid var(--line);background:var(--panel)}
.chat-head b{font-size:15px}
#msgs{flex:1;overflow:auto;padding:18px 22px;display:flex;flex-direction:column;gap:4px}
.bub{max-width:min(560px,75%);padding:8px 12px;border-radius:16px;white-space:pre-wrap;overflow-wrap:anywhere;position:relative;user-select:text;line-height:1.45}
.bub.in{align-self:flex-start;background:var(--panel);border:1px solid var(--line);border-bottom-left-radius:5px}
.bub.out{align-self:flex-end;background:var(--acc);color:#fff;border-bottom-right-radius:5px}
.bub a{color:inherit;text-decoration:underline;cursor:pointer}
.bub .meta{display:flex;justify-content:flex-end;align-items:center;gap:10px;margin-top:3px;font-size:11px}
.bub .meta .t{opacity:.65}
.bub .cp{font:inherit;font-weight:600;padding:1px 7px;border-radius:6px;border:0;background:transparent;color:inherit;opacity:.7;cursor:pointer}
.bub .cp:hover{opacity:1;background:color-mix(in srgb,currentColor 14%,transparent)}
.mday{align-self:center;font-size:11.5px;color:var(--mute);margin:12px 0 6px;font-weight:600}
.composer{flex:none;display:flex;gap:10px;align-items:flex-end;padding:12px 22px 16px;border-top:1px solid var(--line);background:var(--panel)}
.composer textarea{min-height:42px;max-height:160px;resize:none;border-radius:12px}
.toast.msg{cursor:pointer;background:var(--panel);color:var(--ink);border:1px solid var(--line);border-left:4px solid var(--acc)}
.toast.msg b{display:block}
/* ---- transfers */
.job{padding:12px 0;border-bottom:1px solid var(--line2)}.job:last-child{border-bottom:0}
.bar{height:6px;background:var(--line2);border-radius:4px;overflow:hidden;margin-top:8px}
.bar i{display:block;height:100%;background:var(--acc);width:0;border-radius:4px;transition:width .3s}
.done .bar i{background:var(--ok)}
/* ---- history */
.chips{display:flex;gap:6px;flex-wrap:wrap}
.chip{padding:5px 13px;border-radius:999px;font-size:13px;font-weight:500}
.chip.on{background:var(--ink);color:var(--panel);border-color:var(--ink)}
.hday{font-size:12px;font-weight:650;color:var(--mute);text-transform:uppercase;letter-spacing:.06em;margin:18px 10px 4px}
.hday:first-child{margin-top:4px}
.hrow{display:flex;align-items:center;gap:14px;padding:9px 10px;border-radius:11px}
.hrow:hover{background:var(--line2)}
.ft{--c:#64748b;width:40px;height:40px;border-radius:10px;display:grid;place-items:center;flex:none;background:color-mix(in srgb,var(--c) 14%,transparent);color:var(--c);font-size:10.5px;font-weight:700;letter-spacing:.02em}
html[data-theme=dark] .ft{background:color-mix(in srgb,var(--c) 24%,transparent);color:color-mix(in srgb,var(--c) 55%,#fff)}
.ft.photo{--c:#0284c7}.ft.video{--c:#db2777}.ft.audio{--c:#7c3aed}.ft.doc{--c:#4f46e5}.ft.zip{--c:#d97706}.ft.app{--c:#059669}.ft.folder{--c:#ca8a04}
.hmain{flex:1;min-width:0}.hmain b{display:block;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hmain span{font-size:12.5px;color:var(--mute)}
.dirin{color:var(--ok)}.dirout{color:var(--acc)}
.hact{display:flex;gap:6px;opacity:.85}.hrow:hover .hact{opacity:1}
mark{background:color-mix(in srgb,#facc15 45%,transparent);color:inherit;border-radius:3px;padding:0 1px}
/* ---- settings */
.set{display:flex;align-items:center;gap:16px;padding:14px 0;border-top:1px solid var(--line2)}
.card h2+.set{border-top:0;padding-top:4px}
.set .lbl{flex:1;min-width:0}.set .lbl b{display:block;font-weight:600}.set .lbl span{color:var(--mute);font-size:12.5px;overflow-wrap:anywhere}
.seg{display:inline-flex;background:var(--bg);border:1px solid var(--line);border-radius:11px;padding:3px;gap:2px}
.seg button{border:0;background:none;padding:6px 13px;border-radius:8px;color:var(--ink2)}
.seg button.on{background:var(--panel);color:var(--ink);box-shadow:var(--shadow)}
html[data-theme=dark] .seg button.on{background:var(--line)}
/* ---- dialogs, toasts, phone browser */
.overlay{position:fixed;inset:0;background:rgba(15,23,42,.5);backdrop-filter:blur(3px);display:none;align-items:center;justify-content:center;padding:16px;z-index:20}
.overlay.on{display:flex}
.dialog{background:var(--panel);border:1px solid var(--line);border-radius:16px;box-shadow:var(--shadow-lg);width:100%;max-width:470px;padding:22px 24px;animation:pop .16s ease-out}
.dialog h3{margin:0 0 8px;font-size:17px;font-weight:650}
.dialog ul{margin:10px 0 14px;padding-left:20px;max-height:190px;overflow:auto}
.dialog .acts{display:flex;justify-content:flex-end;gap:8px;margin-top:18px}
#ask .dialog{border-top:4px solid var(--acc)}
@keyframes pop{from{transform:scale(.97);opacity:0}to{transform:none;opacity:1}}
#toasts{position:fixed;right:22px;bottom:22px;display:flex;flex-direction:column;gap:8px;z-index:40;align-items:flex-end}
.toast{background:var(--ink);color:var(--panel);padding:11px 15px;border-radius:11px;box-shadow:var(--shadow-lg);font-size:13.5px;max-width:420px;animation:pop .16s ease-out}
.toast.bad{background:var(--bad);color:#fff}
#browser{position:fixed;inset:0;background:var(--bg);display:none;flex-direction:column;z-index:15}#browser.on{display:flex}
#browser header{display:flex;align-items:center;gap:8px;padding:12px 20px;border-bottom:1px solid var(--line);background:var(--panel);flex-wrap:wrap}
#browser header b{flex:1;min-width:120px;font-size:16px}.tab.on{background:var(--acc);border-color:var(--acc);color:#fff}
#grid{flex:1;overflow:auto;padding:18px 20px;display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:14px;align-content:start;grid-auto-rows:max-content}
.tile{background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden;display:flex;flex-direction:column}
.tile .th{aspect-ratio:1;flex:none;width:100%;background:var(--line2);display:flex;align-items:center;justify-content:center;cursor:pointer;position:relative;color:var(--mute);font-size:13px;overflow:hidden}
.tile .th img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}.tile .play{position:absolute;color:#fff;font-size:30px;text-shadow:0 1px 6px rgba(0,0,0,.6)}
.tile .meta{padding:7px 9px;font-size:12px;display:flex;align-items:center;gap:6px}.tile .meta span{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tile .meta a{text-decoration:none;color:var(--acc);font-size:15px}#bmsg{padding:24px 16px;text-align:center;grid-column:1/-1}
::-webkit-scrollbar{width:11px;height:11px}::-webkit-scrollbar-thumb{background:color-mix(in srgb,var(--mute) 35%,transparent);border-radius:8px;border:3px solid transparent;background-clip:padding-box}
</style></head><body>
<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>
<symbol id="i-send" viewBox="0 0 24 24"><path d="M22 2 11 13"/><path d="m22 2-7 20-4-9-9-4z"/></symbol>
<symbol id="i-hist" viewBox="0 0 24 24"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l3 2"/></symbol>
<symbol id="i-set" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></symbol>
<symbol id="i-search" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/></symbol>
<symbol id="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></symbol>
<symbol id="i-moon" viewBox="0 0 24 24"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></symbol>
<symbol id="i-up" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m17 8-5-5-5 5"/><path d="M12 3v12"/></symbol>
<symbol id="i-folder" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></symbol>
<symbol id="i-file" viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/></symbol>
<symbol id="i-radar" viewBox="0 0 24 24"><path d="M5 12.6a10 10 0 0 1 14 0M8.5 16.1a5 5 0 0 1 7 0"/><path d="M1.4 9a16 16 0 0 1 21.2 0"/><circle cx="12" cy="20" r="1"/></symbol>
<symbol id="i-in" viewBox="0 0 24 24"><path d="M12 5v14M19 12l-7 7-7-7"/></symbol>
<symbol id="i-out" viewBox="0 0 24 24"><path d="M12 19V5M5 12l7-7 7 7"/></symbol>
<symbol id="i-home" viewBox="0 0 24 24"><path d="m3 10 9-7 9 7v10a2 2 0 0 1-2 2h-4v-7H9v7H5a2 2 0 0 1-2-2z"/></symbol>
<symbol id="i-back" viewBox="0 0 24 24"><path d="M19 12H5M12 19l-7-7 7-7"/></symbol>
<symbol id="i-shield" viewBox="0 0 24 24"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></symbol>
<symbol id="i-grid" viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></symbol>
<symbol id="i-list" viewBox="0 0 24 24"><path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/></symbol>
<symbol id="i-refresh" viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-2.6-6.4L21 8"/><path d="M21 3v5h-5"/></symbol>
<symbol id="i-text" viewBox="0 0 24 24"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/><path d="M8 9h8M8 13h5"/></symbol>
<symbol id="i-check" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="4"/><path d="m8 12 3 3 5-6"/></symbol>
<symbol id="i-copy" viewBox="0 0 24 24"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></symbol>
<symbol id="i-trash" viewBox="0 0 24 24"><path d="M3 6h18M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6M10 11v6M14 11v6"/></symbol>
<symbol id="i-power" viewBox="0 0 24 24"><path d="M18.4 6.6a9 9 0 1 1-12.8 0"/><path d="M12 2v10"/></symbol>
</defs></svg>
<aside id="side">
 <div class="brand"><img src="/favicon.ico" alt=""><span>LanShare</span></div>
 <nav>
  <a data-v="share" class="on" onclick="go('share')"><svg class="i"><use href="#i-home"/></svg><span class="lbl">Home</span><span class="badge" id="b-share" style="display:none"></span></a>
  <a data-v="messages" onclick="go('messages')"><svg class="i"><use href="#i-text"/></svg><span class="lbl">Messages</span><span class="badge" id="b-messages" style="display:none"></span></a>
  <a data-v="history" onclick="go('history')"><svg class="i"><use href="#i-folder"/></svg><span class="lbl">Files</span><span class="badge" id="b-history" style="display:none"></span></a>
  <a data-v="settings" onclick="go('settings')"><svg class="i"><use href="#i-set"/></svg><span class="lbl">Settings</span><span class="badge dot" id="b-settings" style="display:none"></span></a>
 </nav>
 <div class="side-foot">
  <div class="me"><b id="myname">…</b><span id="myip"></span></div>
  <label class="recvline">Accept files <input type="checkbox" class="sw" id="recv" checked></label>
  <div class="ver" id="myver"></div>
 </div>
</aside>
<div id="main">
 <header class="top"><button id="homebtn" onclick="go('share')" title="Back to Home" style="display:none;height:38px;border-radius:10px"><svg class="i"><use href="#i-back"/></svg>Home</button><h1 id="vtitle">Home</h1>
  <div class="search" id="searchbox"><svg class="i"><use href="#i-search"/></svg><input id="q" placeholder="Search devices" autocomplete="off" spellcheck="false"><kbd>Ctrl K</kbd></div>
  <button id="topupd" onclick="topUpdate()" title="Check for updates" style="height:38px;border-radius:10px"><svg class="i"><use href="#i-refresh"/></svg><span>Check for updates</span></button>
  <button class="icon-btn" id="themebtn" onclick="cycleTheme()" title="Theme"><svg class="i"><use href="#i-moon"/></svg></button>
 </header>

 <section class="view on" id="v-share"><div class="wrap">
  <div class="card" id="updcard" style="display:none;border-color:var(--acc)"><div class="row" style="justify-content:space-between;flex-wrap:nowrap"><div><b id="updtitle"></b><div class="muted" id="updnotes"></div></div><button class="primary" id="updnow" onclick="installUpdate()">Update now</button></div></div>
  <div class="card" id="setupcard" style="display:none"><div class="row" style="flex-wrap:nowrap;gap:16px"><div style="flex:1"><b>Make LanShare easier to use</b>
   <div class="muted">Start it with Windows so this laptop can always receive, and add it to the right-click "Send to" menu. You can change both in Settings.</div></div>
   <button onclick="post('/api/windows').then(refresh)">Not now</button><button class="primary" id="setupbtn" onclick="setupAll()">Turn on both</button></div></div>
  <div class="grid2">
   <div class="col">
   <div class="card"><h2>Devices on this Wi-Fi<span class="sp"></span><span class="muted" style="text-transform:none;letter-spacing:0;font-weight:500" id="pcount"></span></h2>
    <div id="peers"></div>
    <div class="empty" id="nopeers"><div class="ic"><svg class="i spin" style="animation-duration:3s"><use href="#i-radar"/></svg></div><b style="color:var(--ink)">Looking for devices…</b><div class="muted">Open LanShare on your other laptop or phone. Both must be on the same Wi-Fi.</div></div>
    <div class="empty" id="nomatch" style="display:none">No device matches your search.</div>
    <details><summary>Not showing up? Add by IP address</summary>
     <div class="row" style="margin-top:10px;flex-wrap:nowrap"><input id="ip" placeholder="192.168.1.23 or IP:port" style="flex:1" onkeydown="if(event.key==='Enter')addPeer()"><button onclick="addPeer()">Add</button></div></details>
   </div>
   <div class="card"><h2>Latest message<span class="sp"></span><button class="bbtn" onclick="go('messages')" style="text-transform:none;letter-spacing:0">Open Messages</button></h2><div id="recmsgs"></div></div>
   <div class="card"><h2>Latest file<span class="sp"></span><button class="bbtn" onclick="go('history')" style="text-transform:none;letter-spacing:0">Open Files</button></h2><div id="recfiles"></div></div>
   </div>
   <div class="card"><h2>Send</h2>
    <div id="drop"><div class="drop-ic"><svg class="i" style="width:24px;height:24px"><use href="#i-up"/></svg></div><b>Drop files or folders here</b><span class="muted">or click to choose files · paste with Ctrl+V</span><div class="muted" id="target" style="margin-top:8px;font-weight:500"></div></div>
    <input type="file" id="pick" multiple hidden><input type="file" id="pickdir" webkitdirectory multiple hidden>
    <div class="row" style="margin-top:12px"><button onclick="$('pick').click()"><svg class="i"><use href="#i-file"/></svg>Choose files</button><button onclick="$('pickdir').click()"><svg class="i"><use href="#i-folder"/></svg>Choose a folder</button></div>
    <div id="stagebox" style="display:none"><div class="row" style="justify-content:space-between;margin-bottom:4px"><b id="stagehdr">Ready to send</b><button class="x" onclick="clearStaged()">Clear all</button></div>
     <div id="stagelist" style="max-height:240px;overflow:auto"></div><div class="row" style="justify-content:flex-end;margin-top:12px"><button class="primary" id="sendbtn" onclick="askSend()">Send</button></div></div>
    <div id="textbox"><b style="display:block;margin-bottom:6px">Text or a link</b>
     <textarea id="textinp" placeholder="Type or paste text, then send it. It arrives ready to copy." maxlength="100000" onkeydown="if(event.key==='Enter'&&(event.ctrlKey||event.metaKey)){event.preventDefault();sendText()}"></textarea>
     <div class="row" style="justify-content:space-between;margin-top:8px"><span class="muted">Ctrl+Enter sends</span><button id="textbtn" onclick="sendText()"><svg class="i"><use href="#i-text"/></svg>Send text</button></div></div>
   </div>
  </div>
  <div class="card" id="xfercard" style="display:none"><h2>Transfers<span class="sp"></span><button class="bbtn" id="clrdone" onclick="clearDone()" style="text-transform:none;letter-spacing:0">Clear finished</button></h2><div id="incoming"></div><div id="jobs"></div></div>
 </div></section>

 <section class="view" id="v-messages">
  <div class="convs" id="convs"></div>
  <div class="chat"><div class="chat-head" id="chathead"></div><div id="msgs"></div>
   <div class="composer"><textarea id="msginp" rows="1" maxlength="100000" placeholder="Write a message" oninput="growInput()" onkeydown="if(event.key==='Enter'&&!event.shiftKey){event.preventDefault();sendMsg()}"></textarea><button class="primary" id="msgbtn" onclick="sendMsg()"><svg class="i"><use href="#i-send"/></svg>Send</button></div></div>
 </section>

 <section class="view" id="v-history"><div class="wrap"><div class="card">
  <div class="row" style="justify-content:space-between;margin-bottom:6px">
   <div class="chips" id="chips"></div>
   <div class="seg" id="fview"><button data-f="list" onclick="setFView('list')" title="List"><svg class="i" style="width:16px;height:16px"><use href="#i-list"/></svg>List</button><button data-f="grid" onclick="setFView('grid')" title="Grid"><svg class="i" style="width:16px;height:16px"><use href="#i-grid"/></svg>Grid</button></div>
   <div class="row"><button class="bbtn" id="selbtn" onclick="startSel()"><svg class="i" style="width:15px;height:15px"><use href="#i-check"/></svg>Select</button><button class="bbtn" onclick="post('/api/open-folder')"><svg class="i" style="width:15px;height:15px"><use href="#i-folder"/></svg>Open received folder</button><button class="bbtn" id="hclear" onclick="clearHistory()">Clear history</button></div>
  </div>
  <div id="selbar"><b id="selcount">0 selected</b><button class="bbtn" id="selall" onclick="selAll()">Select all</button><span class="sp"></span>
   <button class="bbtn" id="selcopy" onclick="copySel()" title="Ctrl+C"><svg class="i" style="width:15px;height:15px"><use href="#i-copy"/></svg>Copy</button>
   <button class="bbtn danger" id="seldel" onclick="deleteSel()" title="Delete key"><svg class="i" style="width:15px;height:15px"><use href="#i-trash"/></svg>Delete</button>
   <button class="bbtn" onclick="endSel()">Done</button></div>
  <div id="received"></div>
 </div></div></section>

 <section class="view" id="v-settings"><div class="wrap" style="max-width:760px">
  <div class="card"><h2>This laptop</h2>
   <div class="set"><div class="lbl"><b>Name</b><span>What other devices see in their list.</span></div><input id="nameinp" style="width:220px" maxlength="40" onkeydown="if(event.key==='Enter')saveName()"><button onclick="saveName()">Save</button></div>
   <div class="set"><div class="lbl"><b>Accept files</b><span>Other devices can send files to this laptop. You are asked first, unless the device is trusted.</span></div><input type="checkbox" class="sw" id="recv2" onchange="setRecv(this.checked)"></div>
   <div class="set"><div class="lbl"><b>Save received files to</b><span id="savedir"></span></div><button onclick="post('/api/open-folder')">Open</button></div>
   <div class="set"><div class="lbl"><b>Network address</b><span id="netaddr"></span></div></div>
  </div>
  <div class="card"><h2>Appearance</h2>
   <div class="set"><div class="lbl"><b>Theme</b><span>System follows your Windows light or dark setting.</span></div>
    <div class="seg" id="themeseg"><button data-t="system" onclick="setTheme('system')">System</button><button data-t="light" onclick="setTheme('light')">Light</button><button data-t="dark" onclick="setTheme('dark')">Dark</button></div></div>
  </div>
  <div class="card" id="wincard" style="display:none"><h2>Windows</h2>
   <div class="set"><div class="lbl"><b>Start with Windows</b><span>Runs quietly next to the clock, so this laptop can always receive.</span></div><input type="checkbox" class="sw" id="w-autostart" onchange="setWin('autostart',this.checked)"></div>
   <div class="set"><div class="lbl"><b>Right-click "Send to" menu</b><span>On Windows 11: Show more options, then Send to, then LanShare.</span></div><input type="checkbox" class="sw" id="w-sendto" onchange="setWin('sendto',this.checked)"></div>
  </div>
  <div class="card"><h2>Trusted devices</h2>
   <div class="muted" style="margin-bottom:4px">Files from these devices arrive without asking. Tick "Always accept" in the incoming-files window to add one.</div>
   <div id="trusted"></div><div class="muted" id="notrust" style="padding:10px 0 2px">No trusted devices yet.</div>
  </div>
  <div class="card"><h2>Updates</h2>
   <div class="set"><div class="lbl"><b>LanShare <span id="setver" style="display:inline;color:inherit;font-size:inherit"></span></b><span id="updstate">Updates come from GitHub and install with one click.</span></div><button onclick="checkUpdate()" id="updbtn">Check for updates</button></div>
   <div class="set" id="keyrow" style="display:none"><div class="lbl"><b>GitHub key</b><span>Only needed if the LanShare repository is private.</span></div><input id="keyinp" type="password" placeholder="github_pat_…" style="width:200px"><button onclick="setKey()">Save</button></div>
  </div>
  <div class="card"><h2>LanShare</h2>
   <div class="set"><div class="lbl"><b>Quit LanShare</b><span>This laptop stops receiving files until you open LanShare again.</span></div><button class="danger" onclick="quitApp()"><svg class="i"><use href="#i-power"/></svg>Quit</button></div>
  </div>
 </div></section>
</div>

<div id="browser"><header><b id="btitle">Phone</b>
<button class="tab" data-k="images" onclick="bTab('images')">Photos</button><button class="tab" data-k="videos" onclick="bTab('videos')">Videos</button><button class="tab" data-k="received" onclick="bTab('received')">Received files</button>
<button onclick="closeBrowser()">Close</button></header><div id="grid"></div>
<div style="text-align:center;padding:0 0 16px"><button id="bmore" onclick="bLoad()" style="display:none">Load more</button></div></div>
<div id="modal" class="overlay"><div class="dialog"><h3>Send files?</h3><div id="mq"></div><ul id="mlist"></ul>
<div class="acts"><button onclick="closeModal()">Cancel</button><button class="primary" id="mok" onclick="confirmSend()">Yes, send</button></div></div></div>
<div id="ask" class="overlay"><div class="dialog"><h3>Incoming files</h3><div id="aq"></div><ul id="alist"></ul>
<label class="row" style="gap:9px;flex-wrap:nowrap"><input type="checkbox" id="atrust" checked><span>Always accept from <b id="aname">this device</b> <span class="muted">(don't ask again)</span></span></label>
<div class="acts" style="justify-content:space-between;align-items:center"><span class="muted" id="aleft"></span><div class="row"><button onclick="answer(false)">Decline</button><button class="primary" id="aok" onclick="answer(true)">Accept</button></div></div></div></div>
<div id="txt" class="overlay"><div class="dialog"><h3 id="txtt">Text</h3><div class="muted" id="txtq"></div><div class="textview" id="txtv"></div>
<div class="acts"><button onclick="closeText()">Close</button><button id="txtlink" style="display:none" onclick="openLink()">Open link</button><button class="primary" id="txtcopy" onclick="copyText()">Copy</button></div></div></div>
<div id="dlg" class="overlay"><div class="dialog"><h3 id="dlgt"></h3><div id="dlgx" class="muted" style="font-size:14px"></div>
<div class="acts"><button id="dlgno">Cancel</button><button class="primary" id="dlgok">OK</button></div></div></div>
<div id="toasts"></div>
<script>
let sel=null,peers=[],myName='',view='share',hist=[],hfilter='all',lastState=null;const $=id=>document.getElementById(id);
const fmt=n=>{const u=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<4){n/=1024;i++}return (i?n.toFixed(1):Math.round(n))+' '+u[i]};
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const shown={};function setH(id,h){if(shown[id]!==h){shown[id]=h;$(id).innerHTML=h}}
const when=t=>{const d=new Date(t*1000),n=new Date(),o={hour:'2-digit',minute:'2-digit'};return d.toDateString()===n.toDateString()?d.toLocaleTimeString([],o):d.toLocaleString([],{day:'numeric',month:'short',...(d.getFullYear()===n.getFullYear()?{}:{year:'numeric'}),...o})};
// ---- small UI helpers: toasts instead of alert(), a styled dialog instead of confirm()
function toast(msg,bad){const t=document.createElement('div');t.className='toast'+(bad?' bad':'');t.textContent=msg;$('toasts').appendChild(t);setTimeout(()=>t.remove(),bad?6500:3500)}
function dialog(title,text,ok,danger){return new Promise(res=>{$('dlgt').textContent=title;$('dlgx').textContent=text;const b=$('dlgok');b.textContent=ok||'OK';b.className=danger?'primary danger':'primary';
 if(danger){b.style.background='var(--bad)';b.style.borderColor='var(--bad)';b.style.color='#fff'}else{b.style.background=b.style.borderColor=b.style.color=''}
 const done=v=>{$('dlg').classList.remove('on');res(v)};b.onclick=()=>done(true);$('dlgno').onclick=()=>done(false);$('dlg').onclick=e=>{if(e.target.id==='dlg')done(false)};$('dlg').classList.add('on');b.focus()})}
// ---- navigation, search, theme
const TITLES={share:'Home',messages:'Messages',history:'Files',settings:'Settings'},HOLD={share:'Search devices',messages:'Search messages',history:'Search files and devices'};
function go(v){if(v!==view)newSince={k:null,t:0};view=v;for(const a of document.querySelectorAll('nav a'))a.classList.toggle('on',a.dataset.v===v);
 for(const s of document.querySelectorAll('.view'))s.classList.toggle('on',s.id==='v-'+v);$('vtitle').textContent=TITLES[v];
 $('searchbox').style.visibility=v==='settings'?'hidden':'';$('homebtn').style.display=v==='share'?'none':'';$('q').placeholder=HOLD[v]||'';history.replaceState(null,'','#'+v);
 if(v==='history'){localStorage.setItem('seen',String(Date.now()/1000));$('b-history').style.display='none'}render();if(v==='messages'){loadMessages();scrollChat(true)}}
$('q').oninput=()=>render();
document.addEventListener('keydown',e=>{if((e.ctrlKey||e.metaKey)&&(e.key==='k'||e.key==='f')){e.preventDefault();if(view==='settings')go('share');$('q').focus();$('q').select()}
 if(e.key==='Escape'&&document.activeElement===$('q')){$('q').value='';render();$('q').blur()}});
function setTheme(t){localStorage.setItem('theme',t);applyTheme();themeUI()}
function cycleTheme(){const cur=document.documentElement.dataset.theme;setTheme(cur==='dark'?'light':'dark')}
function themeUI(){const t=localStorage.getItem('theme')||'system',dark=document.documentElement.dataset.theme==='dark';
 for(const b of document.querySelectorAll('#themeseg button'))b.classList.toggle('on',b.dataset.t===t);
 $('themebtn').innerHTML=`<svg class="i"><use href="#i-${dark?'sun':'moon'}"/></svg>`;$('themebtn').title=dark?'Switch to light mode':'Switch to dark mode'}
matchMedia('(prefers-color-scheme: dark)').addEventListener('change',themeUI);
const qWords=()=>$('q').value.trim().toLowerCase().split(/\s+/).filter(Boolean);
const matches=(text,w)=>w.every(x=>text.toLowerCase().includes(x));
function hl(s,w){let h=esc(s);for(const x of w){if(!x)continue;const re=new RegExp('('+esc(x).replace(/[.*+?^${}()|[\]\\]/g,'\\$&')+')','ig');h=h.replace(/(<[^>]*>)|([^<]+)/g,(m,tag,txt)=>tag||txt.replace(re,'<mark>$1</mark>'))}return h}
// ---- file types for History filters and icons
const EXT={photo:'jpg jpeg png gif webp heic heif bmp tif tiff svg raw',video:'mp4 mov mkv avi webm m4v 3gp wmv',audio:'mp3 wav m4a aac flac ogg opus wma',
 doc:'pdf doc docx txt rtf odt xls xlsx csv ppt pptx md json html',zip:'zip rar 7z tar gz bz2 xz',app:'apk exe msi bat dmg'};
function kindOf(r){if(r.text!=null)return 'text';if(r.folder)return 'folder';const e=(r.name.split('.').pop()||'').toLowerCase();for(const k in EXT)if(EXT[k].split(' ').includes(e))return k;return 'other'}
function ftile(r){if(r.text!=null)return '<div class="ft text"><svg class="i" style="width:20px;height:20px"><use href="#i-text"/></svg></div>';const k=kindOf(r),e=r.folder?'':(r.name.includes('.')?r.name.split('.').pop().slice(0,4).toUpperCase():'FILE');
 return `<div class="ft ${k}">${r.folder?'<svg class="i" style="width:20px;height:20px"><use href="#i-folder"/></svg>':esc(e)}</div>`}
const CHIPS=[['all','All'],['in','Received'],['out','Sent'],['folder','Folders'],['photo','Photos'],['video','Videos'],['doc','Documents']];
function setFilter(f){hfilter=f;render()}
function dayOf(t){const d=new Date(t*1000),n=new Date(),y=new Date(n-864e5);if(d.toDateString()===n.toDateString())return 'Today';if(d.toDateString()===y.toDateString())return 'Yesterday';
 return d.toLocaleDateString([],{weekday:'long',day:'numeric',month:'long',...(d.getFullYear()===n.getFullYear()?{}:{year:'numeric'})})}
function histRow(r,w){const b=(how,t)=>`<button class="bbtn" onclick="openItem('${r.id}','${how}')">${t}</button>`;
 if(r.text!=null){const dir=r.dir==='in'?`<svg class="i dirin" style="width:13px;height:13px;vertical-align:-2px"><use href="#i-in"/></svg> from ${hl(r.other,w)}`:`<svg class="i dirout" style="width:13px;height:13px;vertical-align:-2px"><use href="#i-out"/></svg> to ${hl(r.other,w)}`;
  return `<div class="hrow">${ftile(r)}<div class="hmain" style="cursor:pointer" onclick="viewText('${r.id}')"><b title="${esc(r.text.slice(0,400))}">${hl(r.name,w)}</b><span>${dir} · ${isLink(r.text)?'link':'text'} · ${when(r.time)}</span></div><div class="hact"><button class="bbtn" onclick="viewText('${r.id}')">View</button><button class="bbtn" onclick="copyHist('${r.id}')">Copy</button></div></div>`}
 const dir=r.dir==='in'?`<svg class="i dirin" style="width:13px;height:13px;vertical-align:-2px"><use href="#i-in"/></svg> from ${hl(r.other,w)}`:`<svg class="i dirout" style="width:13px;height:13px;vertical-align:-2px"><use href="#i-out"/></svg> to ${hl(r.other,w)}`;
 return `<div class="hrow ${selIds.has(r.id)?'sel':''}" onclick="if(selMode)tapSel('${r.id}',event)"><span class="ck ${selIds.has(r.id)?'on':''}" onclick="event.stopPropagation();tapSel('${r.id}',event)"><svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg></span>${r.media?thumb(r,'rthumb'):ftile(r)}<div class="hmain"><b title="${esc(r.name)}">${r.new?'<span class="newtag">New</span>':''}${hl(r.name,w)}</b><span>${dir} · ${r.folder?r.count+' file'+(r.count===1?'':'s')+' · ':''}${fmt(r.size)} · ${when(r.time)}</span></div><div class="hact">${r.can_open?b('open','Open'):''}${r.can_show&&!r.folder?b('show','Show in folder'):''}</div></div>`}
// Files page: select rows (click the box, Shift+click for a range, Ctrl+A), then Copy or Delete them
let selMode=false,selIds=new Set(),selLast=null,shownRows=[];
function startSel(){selMode=true;renderHistory()}
function endSel(){selMode=false;selIds.clear();selLast=null;renderHistory()}
function tapSel(id,e){selMode=true;
 if(e&&e.shiftKey&&selLast&&shownRows.includes(selLast)){const a=shownRows.indexOf(selLast),b=shownRows.indexOf(id);for(const x of shownRows.slice(Math.min(a,b),Math.max(a,b)+1))selIds.add(x)}
 else if(selIds.has(id))selIds.delete(id);else selIds.add(id);
 selLast=id;renderHistory()}
function selAll(){const all=shownRows.length&&shownRows.every(id=>selIds.has(id));selMode=true;if(all)selIds.clear();else shownRows.forEach(id=>selIds.add(id));renderHistory()}
async function selPost(u){const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ids:[...selIds]})});let j={};try{j=await r.json()}catch(e){}return [r.ok,j]}
async function copySel(){if(!selIds.size)return;const [ok,j]=await selPost('/api/history/copy');
 if(!ok)return toast(j.error||'Could not copy.',true);toast(`Copied ${j.copied} item${j.copied===1?'':'s'}. Paste with Ctrl+V in a folder, a chat or a document.`+(j.missing?` ${j.missing} could not be found.`:''))}
async function deleteSel(){const rows=hist.filter(r=>selIds.has(r.id));if(!rows.length)return;
 const n=rows.length,inc=rows.filter(r=>r.dir==='in').length,sent=n-inc;
 const what=n===1?'“'+rows[0].name+'”':n+' items';
 const txt=(inc?(inc===n?'':`${inc} received: `)+'the file'+(inc===1?' goes':'s go')+' to the Recycle Bin, so you can still restore '+(inc===1?'it':'them')+'. ':'')+(sent?(sent===n?'':`${sent} sent: `)+'only taken off this list; your original'+(sent===1?' stays':'s stay')+' where '+(sent===1?'it is':'they are')+'.':'');
 if(!await dialog('Delete '+what+'?',txt,'Delete',true))return;
 const [ok,j]=await selPost('/api/history/delete?files=1');
 if(j.failed&&j.failed.length)toast('Some could not be deleted: '+j.failed.join('; '),true);else if(!ok)return toast(j.error||'Could not delete.',true);
 else toast(j.deleted?`Deleted ${j.deleted} file${j.deleted===1?'':'s'} to the Recycle Bin.`:`Removed ${j.removed} from the list.`);
 selIds.clear();selMode=false;refresh()}
document.addEventListener('keydown',e=>{if(view!=='history'||$('dlg').classList.contains('on')||/INPUT|TEXTAREA/.test(document.activeElement.tagName))return;
 const k=e.key.toLowerCase(),mod=e.ctrlKey||e.metaKey;
 if(mod&&k==='a'){e.preventDefault();selMode=true;shownRows.forEach(id=>selIds.add(id));renderHistory()}
 else if(mod&&k==='c'&&selIds.size){e.preventDefault();copySel()}
 else if(e.key==='Delete'&&selIds.size){e.preventDefault();deleteSel()}
 else if(e.key==='Escape'&&selMode)endSel()});
// Files page: a list, or a grid with big pictures for photos and videos
let fview=localStorage.getItem('fview')||'list';
function setFView(v){fview=v;localStorage.setItem('fview',v);renderHistory()}
function thumb(r,cls){const u='/api/file?id='+r.id;
 if(r.media==='image')return `<div class="${cls}"><img loading="lazy" alt="" src="${u}" onerror="this.remove()"></div>`;
 if(r.media==='video')return `<div class="${cls}"><video preload="metadata" muted src="${u}#t=0.5"></video><span class="play">▶</span></div>`;
 return ftile(r)}
function gridTile(r,w){const act=r.can_open?`openItem('${r.id}','open')`:r.can_show?`openItem('${r.id}','show')`:'';
 return `<div class="gtile ${selIds.has(r.id)?'sel':''}" title="${esc(r.name)}">${r.new?'<span class="newtag">New</span>':''}<span class="ck ${selIds.has(r.id)?'on':''}" onclick="event.stopPropagation();tapSel('${r.id}',event)"><svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg></span><div class="gth" onclick="if(selMode)tapSel('${r.id}',event);else{${act}}">${r.media?thumb(r,'gimg'):`<div class="gicon">${ftile(r)}</div>`}</div>
  <div class="gmeta"><b>${hl(r.name,w)}</b><span>${r.dir==='in'?'from':'to'} ${hl(r.other,w)} · ${r.folder?r.count+' files · ':''}${fmt(r.size)}</span>
  <div class="gact">${r.can_open?`<button class="bbtn" onclick="openItem('${r.id}','open')">Open</button>`:''}${r.can_show&&!r.folder?`<button class="bbtn" onclick="openItem('${r.id}','show')">Show in folder</button>`:''}</div></div></div>`}
function renderHistory(){const w=qWords();
 for(const b of document.querySelectorAll('#fview button'))b.classList.toggle('on',b.dataset.f===fview);
 setH('chips',CHIPS.map(([k,l])=>`<button class="chip bbtn ${hfilter===k?'on':''}" onclick="setFilter('${k}')">${l}</button>`).join(''));
 const list=hist.filter(r=>r.text==null&&(hfilter==='all'||(hfilter==='in'||hfilter==='out'?r.dir===hfilter:kindOf(r)===hfilter))&&matches(r.name+' '+r.other+' '+(r.text||''),w));
 shownRows=list.map(r=>r.id);for(const id of [...selIds])if(!hist.some(r=>r.id===id))selIds.delete(id);
 $('received').classList.toggle('selmode',selMode);$('selbar').classList.toggle('on',selMode);$('selbtn').style.display=selMode||!list.length?'none':'';
 $('selcount').textContent=selIds.size+' selected';$('selcopy').disabled=$('seldel').disabled=!selIds.size;
 $('selall').textContent=list.length&&list.every(r=>selIds.has(r.id))?'Select none':'Select all';
 let out='',day=null;for(const r of list){const d=dayOf(r.time);if(d!==day){if(fview==='grid'&&day)out+='</div>';day=d;out+=`<div class="hday">${d}</div>`+(fview==='grid'?'<div class="fgrid">':'')}out+=fview==='grid'?gridTile(r,w):histRow(r,w)}
 if(fview==='grid'&&day)out+='</div>';
 setH('received',out||(hist.length?`<div class="empty"><div class="ic"><svg class="i"><use href="#i-search"/></svg></div>Nothing matches${w.length?' “'+esc($('q').value.trim())+'”':''}.</div>`
  :`<div class="empty"><div class="ic"><svg class="i"><use href="#i-hist"/></svg></div><b style="color:var(--ink)">No transfers yet</b><div class="muted">Files you send and receive will show up here.</div></div>`));
 $('hclear').style.display=hist.length?'':'none'}
function renderPeers(){const w=qWords(),list=peers.filter(p=>matches(p.name+' '+p.ip+' '+p.device,w));
 $('nopeers').style.display=peers.length?'none':'';$('nomatch').style.display=peers.length&&!list.length?'':'none';
 $('pcount').textContent=peers.length?peers.length+' online':'';
 setH('peers',list.map(p=>`<div class="peer ${p.id===sel?'sel':''}" onclick="choose('${p.id}')"><div class="avatar">${devIcon(p.device)}${p.trusted?SHIELD:''}</div><div class="pinfo"><b>${hl(p.name,w)}</b><span>${p.device==='phone'?'Phone':p.device==='laptop'?'Laptop':'Device'} · ${hl(p.ip,w)}${p.trusted?' · trusted':''}</span></div>${p.device==='phone'?`<button class="bbtn" onclick="event.stopPropagation();openBrowser('${p.id}')">Browse</button>`:''}<span class="online" title="Online"></span></div>`).join(''))}
const SHIELD='<span class="shield" title="Trusted: what it sends arrives without asking"><svg class="i"><use href="#i-shield"/></svg></span>';
// Something new and LanShare not looked at: a red dot on its icon (taskbar and tab)
let iconState=null;const baseIcon=new Image();baseIcon.src='/favicon.ico';
function badgeIcon(){const n=(+$('b-messages').textContent||0)*($('b-messages').style.display!=='none')+(+$('b-history').textContent||0)*($('b-history').style.display!=='none');
 const on=n>0&&!document.hasFocus();if(on===iconState||!baseIcon.complete)return;iconState=on;
 const c=document.createElement('canvas');c.width=c.height=64;const g=c.getContext('2d');g.drawImage(baseIcon,0,0,64,64);
 if(on){g.fillStyle='#ef4444';g.beginPath();g.arc(48,16,15,0,7);g.fill();g.strokeStyle='#fff';g.lineWidth=4;g.stroke()}
 let l=document.querySelector('link[rel=icon]');l.href=c.toDataURL('image/png')}
window.addEventListener('focus',()=>{iconState=null;badgeIcon()});
function render(){renderPeers();renderHistory();renderMessages();renderRecent()}
// ---- Share page: the latest messages and files, one click away
// Home page: only the newest message and the newest file; their pages have the rest.
function renderRecent(){
 const rm=msgs.slice(-1);
 setH('recmsgs',rm.length?rm.map(m=>`<div class="rrow" data-k="${esc(keyOf(m))}" onclick="openChat(this.dataset.k)">${ftile({text:''})}<div class="hmain"><b>${m.dir==='in'&&m.time>readAt(keyOf(m))?'<span class="newtag">New</span>':''}${esc(m.other)}</b><span style="display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${m.dir==='out'?'You: ':''}${esc(m.text.slice(0,120))}</span></div><span class="muted" style="font-size:12px">${when(m.time)}</span><div class="hact"><button class="bbtn" data-id="${m.id}" onclick="event.stopPropagation();copyMsg(this.dataset.id,this)">Copy</button></div></div>`).join('')
  :'<div class="muted" style="padding:4px 0">No messages yet. Open Messages to write to a device.</div>');
 const rf=hist.filter(r=>r.text==null).slice(0,1);
 setH('recfiles',rf.length?rf.map(r=>`<div class="rrow" ${r.can_open?`onclick="openItem('${r.id}','open')"`:r.can_show?`onclick="openItem('${r.id}','show')"`:''} title="${esc(r.name)}">${thumb(r,'rthumb')}<div class="hmain"><b style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:block">${r.new?'<span class="newtag">New</span>':''}${esc(r.name)}</b><span>${r.dir==='in'?'from':'to'} ${esc(r.other)} · ${r.folder?r.count+' file'+(r.count===1?'':'s')+' · ':''}${fmt(r.size)}</span></div><span class="muted" style="font-size:12px">${when(r.time)}</span><div class="hact">${r.can_show&&!r.folder?`<button class="bbtn" onclick="event.stopPropagation();openItem('${r.id}','show')">Show in folder</button>`:''}</div></div>`).join('')
  :'<div class="muted" style="padding:4px 0">No files yet. Files you send and receive show up here.</div>');badgeIcon()}
async function setWin(k,on){const r=await post('/api/windows?'+k+'='+(on?1:0));if(!r.ok)toast((await r.json()).error,true);else toast(on?'Turned on.':'Turned off.');refresh()}
async function setupAll(){const b=$('setupbtn');b.disabled=true;b.textContent='Turning on…';const r=await post('/api/windows?autostart=1&sendto=1');if(!r.ok)toast((await r.json()).error,true);else toast('LanShare now starts with Windows and is in the Send to menu.');b.disabled=false;b.textContent='Turn on both';refresh()}
async function openItem(id,how){const r=await post('/api/history/open?id='+id+'&how='+how);if(!r.ok)toast((await r.json()).error,true);else refresh()}
async function clearHistory(){if(await dialog('Clear history?','This removes the list of sent and received files. The files themselves are not deleted.','Clear history',true)){await post('/api/history/clear');refresh()}}
async function takeStaged(){const r=await (await post('/api/staged/take')).json();
 stage(r.files.map(f=>({name:f.name,size:f.size,_rel:f.rel,_pid:f.pid})));if(r.files.length)go('share')}
function post(u){return fetch(u,{method:'POST'})}
function setRecv(on){post('/api/receiving?on='+(on?1:0)).then(refresh);toast(on?'This laptop accepts files again.':'This laptop no longer accepts files.')}
let myVersion=null,updating=false;
// Top bar button: "Check for updates", or "Update to X" when one is waiting.
let topAvail=null;
function topUI(){const b=$('topupd');if(topAvail){b.className='primary';b.title='Install LanShare '+topAvail.version;b.innerHTML='<svg class="i"><use href="#i-up"/></svg><span>Update to '+esc(topAvail.version)+'</span>'}
 else{b.className='';b.title='Check for updates';b.innerHTML='<svg class="i"><use href="#i-refresh"/></svg><span>Check for updates</span>'}}
async function topUpdate(){if(topAvail)return installUpdate();const b=$('topupd');b.disabled=true;b.querySelector('span').textContent='Checking…';
 try{updResult(await (await post('/api/update/check')).json())}catch(e){toast('Could not check for updates.',true)}finally{b.disabled=false;topUI()}}
function showUpdate(u){const a=u&&u.available;topAvail=a||null;if(!$('topupd').disabled)topUI();$('updcard').style.display=a&&!updating?'':'none';$('b-settings').style.display=a?'':'none';
 if(a){$('updtitle').textContent='LanShare '+a.version+' is available (you have '+myVersion+')';$('updnotes').textContent=a.notes||'';$('updstate').textContent='Version '+a.version+' is available.'}}
async function checkUpdate(){const b=$('updbtn');b.disabled=true;b.textContent='Checking…';
 try{const r=await (await post('/api/update/check')).json();
  updResult(r)}
 catch(e){toast('Could not check for updates.',true)}finally{b.disabled=false;b.textContent='Check for updates'}}
function updResult(r){if(r.needs_key)$('keyrow').style.display='';if(r.error)toast(r.error,true);else if(!r.available){toast('LanShare is up to date.');$('updstate').textContent='You have the latest version.'}else{showUpdate({available:r.available});toast('LanShare '+r.available.version+' is available. Click Update at the top to install it.')}}
async function setKey(){const k=$('keyinp').value.trim();if(!k)return;
 try{const r=await (await fetch('/api/update/token',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:k})})).json();$('keyinp').value='';updResult(r)}catch(e){toast('Could not save the key.',true)}}
async function installUpdate(){const b=$('updnow');b.disabled=true;b.textContent='Updating…';
 try{const res=await post('/api/update/install');const r=await res.json();if(!res.ok)throw new Error(r.error||'update failed');
  updating=closing=true;clearInterval(ticker);go('share');$('updcard').style.display='';$('updtitle').textContent='Updated to '+r.version+'. Restarting LanShare…';$('updnotes').textContent='';b.style.display='none';
  const t0=Date.now();(async function wait(){try{const s=await (await fetch('/api/state')).json();if(s.version===r.version)return location.reload()}catch(e){}
   if(Date.now()-t0>30000){$('updtitle').textContent='Updated. Open LanShare again from its icon if this page does not come back.';return}setTimeout(wait,800)})()}
 catch(e){toast(e.message,true);b.disabled=false;b.textContent='Update now'}}
function addPeer(){const v=$('ip').value.trim();if(!v)return;post('/api/add-peer?ip='+encodeURIComponent(v));$('ip').value='';toast('Looking for '+v+'…')}
$('recv').onchange=e=>setRecv(e.target.checked);
async function refresh(){try{const s=await (await fetch('/api/state')).json();lastState=s;
 myName=s.me.name;myVersion=s.version;if(!updating)showUpdate(s.update);$('keyrow').style.display=s.update.needs_key?'':'none';
 const addr=s.me.ip+(s.me.port!=41817?':'+s.me.port:'');$('myname').textContent=s.me.name;$('myip').textContent=addr;$('myver').textContent='Version '+s.version;
 $('setver').textContent=s.version;$('savedir').textContent=s.me.dir;$('netaddr').textContent=addr+' · other devices find this laptop automatically';
 if(document.activeElement!==$('nameinp'))$('nameinp').value=s.me.name;
 peers=s.peers;if(sel&&!peers.find(p=>p.id===sel))sel=null;
 if(!sel&&peers.length===1)sel=peers[0].id;
 const t=peers.find(p=>p.id===sel);$('target').textContent=t?'Sending to '+t.name:peers.length?'Pick a device on the left first':'';updStage();
 $('recv').checked=$('recv2').checked=s.me.receiving;showAsk((s.offers||[]).find(o=>!answered.has(o.id)));showTexts(s.texts);if(s.msg_stamp!==msgStamp){msgStamp=s.msg_stamp;loadMessages()}
 $('incoming').innerHTML=s.incoming.map(r=>{const t=Math.max(s.now-r.start,.001);return `<div class="job"><div class="row" style="flex-wrap:nowrap"><svg class="i dirin" style="width:15px;height:15px"><use href="#i-in"/></svg><span style="flex:1;min-width:0;overflow-wrap:anywhere"><b>${esc(r.name)}</b> <span class="muted">from ${esc(r.from)} · ${fmt(r.got)} / ${fmt(r.total)} · ${fmt((r.got-r.base)/t)}/s</span></span></div><div class="bar"><i style="width:${r.total?r.got/r.total*100:0}%"></i></div></div>`}).join('');
 $('xfercard').style.display=s.incoming.length||$('jobs').children.length?'':'none';
 const active=s.incoming.length+queue.length+(busy?1:0);$('b-share').textContent=active;$('b-share').style.display=active?'':'none';
 hist=s.history;const seen=+localStorage.getItem('seen')||0,fresh=hist.filter(r=>r.dir==='in'&&r.text==null&&r.time>seen).length;
 $('b-history').textContent=fresh;$('b-history').style.display=fresh&&view!=='history'?'':'none';if(view==='history')localStorage.setItem('seen',String(s.now));
 render();
 outgoing=s.outgoing;if(current&&current.f._pid&&outgoing[current.tid]!=null)current.show(outgoing[current.tid]);
 if(s.to_stage)takeStaged();
 const w=s.windows;$('wincard').style.display=w?'':'none';$('setupcard').style.display=w&&!s.setup_done&&!(w.autostart&&w.sendto)?'':'none';
 if(w)for(const k in w){const el=$('w-'+k);if(el)el.checked=w[k]}
 const tr=s.trusted||[];$('notrust').style.display=tr.length?'none':'';
 setH('trusted',tr.map(d=>`<div class="set"><div class="avatar" style="width:34px;height:34px">${devIcon('unknown')}</div><div class="lbl"><b>${esc(d.name)}</b><span>${esc(d.ip)}</span></div><button class="bbtn" data-k="${esc(d.key)}" onclick="untrust(this.dataset.k)">Remove</button></div>`).join(''));
}catch(e){$('myname').textContent='LanShare is not running';$('myip').textContent=''}}
async function saveName(){const n=$('nameinp').value.trim();if(!n||n===myName)return;
 const r=await fetch('/api/rename?name='+encodeURIComponent(n),{method:'POST'});if(!r.ok){toast('Could not rename',true);return}$('nameinp').blur();toast('Other devices now see "'+n+'".');refresh()}
function choose(id){sel=id;refresh()}
let bPeer=null,bKind='images',bOff=0,bBusy=false;
function openBrowser(id){const p=peers.find(x=>x.id===id);if(!p)return;bPeer=id;$('btitle').textContent='Browsing '+p.name;$('browser').classList.add('on');bTab('images')}
function closeBrowser(){$('browser').classList.remove('on');bPeer=null;$('grid').innerHTML=''}
function bTab(k){bKind=k;bOff=0;$('grid').innerHTML='';document.querySelectorAll('.tab').forEach(t=>t.classList.toggle('on',t.dataset.k===k));bLoad()}
function bUrl(kind,what,id,extra){return '/api/browse'+what+'?peer='+bPeer+'&kind='+kind+'&id='+id+(extra||'')}
async function bLoad(){if(bBusy||!bPeer)return;bBusy=true;const kind=bKind,g=$('grid');$('bmore').style.display='none';
 if(!bOff)g.innerHTML='<div id="bmsg" class="muted">Loading…</div>';
 try{const r=await fetch('/api/browse?peer='+bPeer+'&kind='+kind+'&offset='+bOff+'&limit=60');const d=await r.json();
  if(kind!==bKind)return;if(!bOff)g.innerHTML='';
  if(!r.ok){g.innerHTML='<div id="bmsg" class="err">'+esc(d.error||'The phone said no')+'</div>';return}
  if(!d.items.length&&!bOff){g.innerHTML='<div id="bmsg" class="muted">Nothing here.</div>';return}
  for(const it of d.items){const t=document.createElement('div');t.className='tile';const media=it.mime.startsWith('image/')||it.mime.startsWith('video/');
   t.innerHTML=`<div class="th" title="Open ${esc(it.name)}">${it.mime.startsWith('video/')?'':`<span>${esc((it.name.includes('.')?it.name.split('.').pop():'file').toUpperCase().slice(0,5))}</span>`}${media?`<img loading="lazy" alt="" src="${bUrl(kind,'/thumb',it.id)}" onerror="this.remove()">`:''}${it.mime.startsWith('video/')?'<span class="play">▶</span>':''}</div>
    <div class="meta"><span title="${esc(it.name)}">${esc(it.name)}<br><span class="muted">${fmt(it.size)}</span></span><a href="${bUrl(kind,'/file',it.id,'&dl=1')}" title="Download to this laptop">⬇</a></div>`;
   t.querySelector('.th').onclick=()=>window.open(bUrl(kind,'/file',it.id),'_blank');g.appendChild(t)}
  bOff+=d.items.length;$('bmore').style.display=bOff<d.total?'':'none';
 }catch(e){g.innerHTML='<div id="bmsg" class="err">Could not reach the phone.</div>'}finally{bBusy=false}}
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&$('browser').classList.contains('on'))closeBrowser()});
const ICONS={laptop:'<rect x="4" y="5" width="16" height="11" rx="1.5"/><path d="M2 19h20"/>',
 phone:'<rect x="7" y="2.5" width="10" height="19" rx="2"/><path d="M11 18.5h2"/>',
 unknown:'<rect x="3" y="4" width="18" height="12" rx="1.5"/><path d="M8 20h8M12 16v4"/>'};
function devIcon(d){return `<svg class="dev" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[d]||ICONS.unknown}</svg>`}
async function quitApp(){if(!await dialog('Quit LanShare?','This laptop will stop receiving files until you open LanShare again.','Quit',true))return;
 closing=true;clearInterval(ticker);post('/api/quit').finally(()=>{document.body.innerHTML='<div style="margin:auto;text-align:center;padding:40px"><img src="/favicon.ico" width="48" height="48" alt=""><h2 style="margin:14px 0 4px">LanShare is closed</h2><p class="muted">Open it again from the LanShare icon on the desktop. You can close this window.</p></div>';setTimeout(()=>window.close(),1200)})}
const queue=[];let busy=false,current=null,outgoing={};
const RETRY=[2,3,5,8,15,15,30,30,60,60];   // seconds between tries: about four minutes in all
const newTid=()=>[...crypto.getRandomValues(new Uint8Array(16))].map(b=>b.toString(16).padStart(2,'0')).join('');
const sleep=s=>new Promise(r=>setTimeout(r,s*1000));
window.addEventListener('beforeunload',e=>{if(busy&&!closing)e.preventDefault()});let closing=false;
const relOf=f=>f._rel||f.webkitRelativePath||f.name;
const topOf=f=>{const r=relOf(f),i=r.indexOf('/');return i>0?r.slice(0,i):null};
async function untrust(key){if(!await dialog('Remove this trusted device?','LanShare will ask again before accepting files from it.','Remove',true))return;await post('/api/untrust?key='+encodeURIComponent(key));refresh()}
function jobCard(html,to){const el=document.createElement('div');el.className='job';
 el.innerHTML=`<div class="row" style="flex-wrap:nowrap"><svg class="i dirout" style="width:15px;height:15px"><use href="#i-out"/></svg><span style="flex:1;min-width:0;overflow-wrap:anywhere">${html} <span class="muted">→ ${esc(to)} · <span class="st">waiting for ${esc(to)} to accept…</span></span></span><button class="bbtn again" style="display:none">Try again</button><button class="bbtn stop">Cancel</button></div><div class="bar"><i></i></div>`;
 const g={el,jobs:[],count:0,total:0,sent:0,done:0,failed:[],cancelled:false,
  st:(t,bad)=>{const x=el.querySelector('.st');x.textContent=t;x.className='st'+(bad?' err':'')},
  bar:p=>{el.querySelector('i').style.width=p*100+'%'},
  btn:(stop,again)=>{el.querySelector('.stop').style.display=stop?'':'none';el.querySelector('.again').style.display=again?'':'none'}};
 el.querySelector('.stop').onclick=()=>cancelCard(g);el.querySelector('.again').onclick=()=>retryCard(g);
 $('jobs').prepend(el);$('xfercard').style.display='';return g}
async function enqueue(files){if(!sel){toast('Pick a device first',true);return}const t=peers.find(p=>p.id===sel),peer=sel,jobs=[],batch=newTid().slice(0,12),folders={},cards=[];
 for(const f of files){const top=topOf(f);let g=top&&folders[top];
  if(!g){g=jobCard(top?'📁 <b>'+esc(top)+'</b>':'<b>'+esc(f.name)+'</b>',t.name);g.folder=!!top;cards.push(g);if(top)folders[top]=g}
  const j={f,peer,g,batch,tid:newTid()};g.jobs.push(j);g.count++;g.total+=f.size;jobs.push(j)}
 let r={};try{const res=await fetch('/api/offer?peer='+peer,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({files:files.map(f=>({name:relOf(f),size:f.size}))})});r=await res.json();if(!res.ok&&!r.error)r.error='not accepted'}catch(e){r={error:'could not reach '+t.name}}
 for(const g of cards)if(!g.cancelled){if(r.error){g.st(r.error,true);if(r.retry)g.failed=g.jobs;g.btn(false,!!r.retry)}else g.st('waiting')}
 if(r.error)return;queue.push(...jobs.filter(j=>!j.g.cancelled));pump()}
function clearDone(){for(const el of [...$('jobs').children])if(el.classList.contains('done')||el.querySelector('.st.err')&&el.querySelector('.again').style.display==='none'&&el.querySelector('.stop').style.display==='none')el.remove();refresh()}
function cancelCard(g){g.cancelled=true;g.btn(false,false);g.st('cancelled',true);
 for(let i=queue.length-1;i>=0;i--)if(queue[i].g===g)queue.splice(i,1);
 const j=current&&current.g===g?current:null;
 if(j){post('/api/cancel?peer='+j.peer+'&tid='+j.tid);if(j.xhr)j.xhr.abort();if(j.wake)j.wake()}}
function retryCard(g){const again=g.failed;g.failed=[];g.btn(true,false);g.st('waiting');queue.push(...again);pump()}
/** One try. Resolves to {ok,secs} or {msg,retry}. */
function attempt(j,off){return new Promise(res=>{const f=j.f,x=j.xhr=new XMLHttpRequest();
 x.open('POST','/api/send'+(f._pid?'-path?pid='+f._pid+'&':'?')+'peer='+j.peer+'&name='+encodeURIComponent(relOf(f))+'&batch='+j.batch+'&tid='+j.tid+'&offset='+off);
 j.base=off;j.t0=performance.now();x.upload.onprogress=e=>j.show(off+e.loaded);
 x.onload=()=>{let r={};try{r=JSON.parse(x.responseText)}catch(e){}res(x.status===200?{ok:true,secs:r.seconds}:{msg:r.error||'failed',retry:r.retry})};
 x.onerror=()=>res({msg:'connection lost',retry:true});x.onabort=()=>res({msg:'cancelled'});
 if(f._pid)x.send();else x.send(off?f.slice(off):f)})}
async function sendJob(j){let r,off=0;
 for(let n=0;;n++){
  if(n){let p={offline:true};try{p=await (await post('/api/partial?peer='+j.peer+'&tid='+j.tid)).json()}catch(e){}
   if(j.g.cancelled)return{msg:'cancelled'};
   if(p.done)return{ok:true,secs:0};if(p.offline)r={msg:'the other device is not reachable',retry:true};off=p.got||0;if(p.offline)off=-1}
  if(off>=0)r=await attempt(j,off);
  if(r.ok||j.g.cancelled||!r.retry||n>=RETRY.length)return r;
  j.g.st('connection lost, will continue by itself… (try '+(n+1)+' of '+RETRY.length+')',true);
  await Promise.race([sleep(RETRY[n]),new Promise(w=>j.wake=w)]);if(j.g.cancelled)return{msg:'cancelled'}}}
async function pump(){if(busy||!queue.length)return;busy=true;const j=current=queue.shift(),g=j.g,f=j.f;
 j.show=at=>{const s=(performance.now()-j.t0)/1000,v=s>.3?' · '+fmt(Math.max(at-j.base,0)/s)+'/s':'';g.bar(Math.min(1,(g.done+at)/Math.max(g.total,1)));
  g.st((g.folder?`file ${g.sent+g.failed.length+1} of ${g.count} · `:'')+fmt(g.done+at)+' / '+fmt(g.total)+v)};
 const r=await sendJob(j);j.xhr=null;
 if(!g.cancelled){if(r.ok){g.done+=f.size;g.sent++}else{g.failed.push(j);g.msg=r.msg}
  if(g.sent+g.failed.length===g.count){g.btn(false,g.failed.length>0);
   if(g.failed.length)g.st(g.count>1?`${g.failed.length} of ${g.count} files failed (${g.msg})`:g.msg,true);
   else{g.el.classList.add('done');g.bar(1);g.st('done · '+(g.folder?g.count+' file'+(g.count===1?'':'s')+' · ':'')+fmt(g.total)+(!g.folder&&r.secs?' in '+r.secs.toFixed(1)+'s ('+fmt(f.size/Math.max(r.secs,.001))+'/s)':''))}}}
 busy=false;current=null;refresh();pump()}
// ---- text and links
const isLink=t=>/^https?:\/\/\S+$/i.test(t.trim());
async function sendText(){const inp=$('textinp'),text=inp.value,t=peers.find(p=>p.id===sel);if(!text.trim())return inp.focus();if(!t){toast('Pick a device first',true);return}
 const b=$('textbtn');b.disabled=true;
 try{const r=await fetch('/api/send-text?peer='+t.id,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text})});const d=await r.json();
  if(!r.ok)throw new Error(d.error||'not sent');if(inp.value===text)inp.value='';toast((isLink(text)?'Link':'Text')+' sent to '+t.name+(d.copied?'. It is on its clipboard.':'.'));refresh()}
 catch(e){toast(e.message||'Could not send the text',true)}finally{b.disabled=false}}
async function copy(text){try{await navigator.clipboard.writeText(text);return true}catch(e){
 const a=document.createElement('textarea');a.value=text;document.body.appendChild(a);a.select();const ok=document.execCommand('copy');a.remove();return ok}}
let textShown=null,textQueue=[];const textsSeen=new Set();
function showTexts(list){for(const t of list||[])if(!textsSeen.has(t.id)){textsSeen.add(t.id);post('/api/text/seen?id='+t.id);
  const key=t.peer||'name:'+t.from;if(view==='messages'&&chatKey===key&&document.hasFocus())continue;
  const el=document.createElement('div');el.className='toast msg';el.innerHTML=`<b>${esc(t.from)}${t.copied?' <span class="muted" style="font-weight:400">· copied</span>':''}</b>${esc(t.text.length>140?t.text.slice(0,140)+'…':t.text)}`;
  el.onclick=()=>{el.remove();openChat(key)};$('toasts').appendChild(el);setTimeout(()=>el.remove(),8000)}}
function openText(t){textShown=t;$('txtt').textContent=(t.dir==='out'?'Text to ':'Text from ')+t.from;$('txtv').textContent=t.text;
 $('txtq').textContent=t.copied?'Already copied to this laptop\'s clipboard.':t.time?when(t.time):'';$('txtlink').style.display=isLink(t.text)?'':'none';
 $('txtcopy').textContent='Copy';$('txt').classList.add('on');$('txtcopy').focus();if(t.id&&!t.hist)post('/api/text/seen?id='+t.id)}
function closeText(){$('txt').classList.remove('on');textShown=null;if(textQueue.length)setTimeout(()=>openText(textQueue.shift()),150)}
async function copyText(){if(!textShown)return;if(await copy(textShown.text)){$('txtcopy').textContent='Copied';toast('Copied to the clipboard.')}else toast('Could not copy. Select the text and press Ctrl+C.',true)}
function openLink(){if(textShown&&isLink(textShown.text))post('/api/open-link?url='+encodeURIComponent(textShown.text.trim()))}
function viewText(id){const r=hist.find(x=>x.id===id);if(r)openText({id,hist:true,from:r.other,dir:r.dir,text:r.text,time:r.time})}
async function copyHist(id){const r=hist.find(x=>x.id===id);if(r&&await copy(r.text))toast('Copied to the clipboard.')}
$('txt').onclick=e=>{if(e.target.id==='txt')closeText()};
// ---- Messages: one conversation per device, built from the texts in History
let msgs=[],msgStamp=null,chatKey=null,msgLoading=false;
const keyOf=m=>m.peer||'name:'+m.other;
async function loadMessages(){if(msgLoading)return;msgLoading=true;try{msgs=(await (await fetch('/api/messages')).json()).messages}catch(e){}finally{msgLoading=false}renderMessages()}
function readAt(k){return +localStorage.getItem('read:'+k)||0}
let newSince={k:null,t:0};   // messages that came after this time show "New" in the open chat
function convList(){const by={};
 for(const m of msgs){const k=keyOf(m),c=by[k]||(by[k]={key:k,name:m.other,peer:m.peer,last:null,unread:0});c.name=m.other;c.last=m;if(m.dir==='in'&&m.time>readAt(k))c.unread++}
 for(const p of peers){const k=by[p.id]?p.id:Object.keys(by).find(k=>k==='name:'+p.name&&!by[k].peer)||p.id;const c=by[k]||(by[k]={key:k,name:p.name,peer:p.id,last:null,unread:0});c.name=p.name;c.online=p}
 return Object.values(by).sort((a,b)=>(b.last?b.last.time:0)-(a.last?a.last.time:0)||a.name.localeCompare(b.name))}
function linkify(t){return esc(t).replace(/https?:\/\/[^\s<"]+/g,u=>`<a data-u="${u}" onclick="post('/api/open-link?url='+encodeURIComponent(this.dataset.u.replace(/&amp;/g,'&')))">${u}</a>`)}
function openChat(k){chatKey=k;if(view!=='messages')go('messages');else{renderMessages();scrollChat(true)}$('msginp').focus()}
function scrollChat(force){const b=$('msgs');if(force||b.scrollHeight-b.scrollTop-b.clientHeight<80)requestAnimationFrame(()=>b.scrollTop=b.scrollHeight)}
function growInput(){const t=$('msginp');t.style.height='auto';t.style.height=Math.min(t.scrollHeight,160)+'px'}
function renderMessages(){const convs=convList(),w=view==='messages'?qWords():[];
 const unread=convs.reduce((a,c)=>a+c.unread,0);$('b-messages').textContent=unread;$('b-messages').style.display=unread&&!(view==='messages'&&convs.length===1)?'':'none';
 if(view!=='messages')return;
 if(!chatKey||!convs.find(c=>c.key===chatKey))chatKey=(convs[0]||{}).key||null;
 const shownConvs=convs.filter(c=>!w.length||matches(c.name,w)||msgs.some(m=>keyOf(m)===c.key&&matches(m.text,w)));
 setH('convs',shownConvs.length?shownConvs.map(c=>`<div class="conv ${c.key===chatKey?'sel':''}" data-k="${esc(c.key)}" onclick="openChat(this.dataset.k)"><div class="avatar">${devIcon(c.online?c.online.device:'unknown')}${c.online&&c.online.trusted?SHIELD:c.online?'<span class="online"></span>':''}</div><div class="pinfo"><b>${esc(c.name)}</b><span>${c.last?(c.last.dir==='out'?'You: ':'')+esc(c.last.text.slice(0,80)):c.online?'Online · say hello':'Offline'}</span></div>${c.unread&&c.key!==chatKey?`<span class="badge">${c.unread}</span>`:''}</div>`).join('')
  :`<div class="empty"><div class="ic"><svg class="i"><use href="#i-text"/></svg></div>${w.length?'No conversation matches.':'No devices yet. Open LanShare on another device on this Wi-Fi.'}</div>`);
 const c=convs.find(c=>c.key===chatKey);
 setH('chathead',c?`<div class="avatar" style="width:34px;height:34px">${devIcon(c.online?c.online.device:'unknown')}</div><div><b>${esc(c.name)}</b><div class="muted" style="font-size:12px">${c.online?'Online · '+esc(c.online.ip):'Offline. Messages send when it is back on this Wi-Fi with LanShare open.'}</div></div>`:'<span class="muted">Pick a device</span>');
 if(newSince.k!==chatKey)newSince={k:chatKey,t:readAt(chatKey)};
 const list=msgs.filter(m=>keyOf(m)===chatKey);let out='',day=null;
 for(const m of list){const d=dayOf(m.time);if(d!==day){day=d;out+=`<div class="mday">${d}</div>`}
  out+=`<div class="bub ${m.dir}">${w.length?hl(m.text,w):linkify(m.text)}<div class="meta">${m.dir==='in'&&m.time>newSince.t?'<span class="newtag">New</span>':''}<button class="cp" data-id="${m.id}" onclick="copyMsg(this.dataset.id,this)">Copy</button><span class="t">${new Date(m.time*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'})}</span></div></div>`}
 const before=shown.msgs;setH('msgs',out||(c?`<div class="empty" style="margin:auto"><div class="ic"><svg class="i"><use href="#i-text"/></svg></div>No messages with ${esc(c.name)} yet.<div class="muted">Write one below. Links open in your browser when clicked.</div></div>`:''));
 if(before!==shown.msgs)scrollChat(false);
 if(c&&document.hasFocus()&&c.last)localStorage.setItem('read:'+c.key,String(c.last.time));
 const ok=!!(c&&c.online);$('msginp').disabled=!ok;$('msgbtn').disabled=!ok;$('msginp').placeholder=c?(ok?'Write a message to '+c.name+' (Enter sends, Shift+Enter for a new line)':c.name+' is offline'):'Pick a device'}
async function copyMsg(id,b){const m=msgs.find(x=>x.id===id);if(m&&await copy(m.text)){toast('Copied to the clipboard.');if(b){b.textContent='Copied';setTimeout(()=>{b.textContent='Copy'},1500)}}}
async function sendMsg(){const inp=$('msginp'),text=inp.value,c=convList().find(c=>c.key===chatKey);if(!text.trim()||!c||!c.online)return;
 inp.value='';growInput();$('msgbtn').disabled=true;
 try{const r=await fetch('/api/send-text?peer='+c.online.id,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text})});const d=await r.json();
  if(!r.ok){if(!inp.value)inp.value=text;throw new Error(d.error||'not sent')}await loadMessages();scrollChat(true)}
 catch(e){toast(e.message||'Could not send the message',true)}finally{$('msgbtn').disabled=false;inp.focus()}}
window.addEventListener('focus',()=>{if(view==='messages')renderMessages()});
// ---- someone wants to send us files
let askId=null;const answered=new Set();
function showAsk(o){if(!o){if(askId){askId=null;$('ask').classList.remove('on');document.title='LanShare'}return}
 $('aleft').textContent='Waiting for your answer · '+o.left+'s';if(askId===o.id&&$('ask').classList.contains('on'))return;askId=o.id;
 const n=o.count,tot=o.total>0?' ('+fmt(o.total)+')':'',items=o.items||[],nf=items.filter(i=>i.folder).length;
 $('aq').innerHTML=`<b>${esc(o.from)}</b> <span class="muted">(${esc(o.ip)})</span> wants to send you <b>${n} file${n===1?'':'s'}</b>${nf?` in ${nf} folder${nf===1?'':'s'}`:''}${tot}.`;
 $('alist').innerHTML=items.map(i=>i.folder?`<li>📁 <b>${esc(i.name)}</b> <span class="muted">${i.count} file${i.count===1?'':'s'}${i.size?' · '+fmt(i.size):''}</span></li>`:`<li>${esc(i.name)}</li>`).join('')+(o.groups>items.length?`<li class="muted">and ${o.groups-items.length} more</li>`:'');
 $('aname').textContent=o.from;$('atrust').checked=true;
 $('ask').classList.add('on');document.title='⬇ '+o.from+' wants to send files';$('aok').focus()}
function answer(ok){if(!askId)return;answered.add(askId);post('/api/offer-reply?id='+askId+'&ok='+(ok?1:0)+(ok&&$('atrust').checked?'&trust=1':''));askId=null;$('ask').classList.remove('on');document.title='LanShare'}
let staged=[];
function stage(files){for(const f of files){if(!staged.some(g=>relOf(g)===relOf(f)&&g.size===f.size&&g.lastModified===f.lastModified))staged.push(f)}renderStage()}
function unstage(i){staged.splice(i,1);renderStage()}
function unstageFolder(top){staged=staged.filter(f=>topOf(f)!==top);renderStage()}
function stageRows(list){const rows=[],seen={};list.forEach((f,i)=>{const top=topOf(f);
 if(!top){rows.push({file:f,i});return}if(!seen[top]){seen[top]={top,count:0,size:0};rows.push(seen[top])}seen[top].count++;seen[top].size+=f.size});return rows}
function clearStaged(){staged=[];renderStage()}
function renderStage(){$('stagebox').style.display=staged.length?'':'none';const rows=stageRows(staged);
 $('stagehdr').textContent='Ready to send · '+staged.length+' file'+(staged.length===1?'':'s')+(rows.some(r=>r.top)?' in '+rows.length+' item'+(rows.length===1?'':'s'):'')+' · '+fmt(staged.reduce((a,f)=>a+f.size,0));
 $('stagelist').innerHTML=rows.map(r=>r.top?`<div class="staged">${ftile({folder:true,name:r.top})}<b title="${esc(r.top)}">${esc(r.top)}</b><span class="muted">${r.count} file${r.count===1?'':'s'} · ${fmt(r.size)}</span><button class="x" title="Remove folder" data-t="${esc(r.top)}" onclick="unstageFolder(this.dataset.t)">✕</button></div>`
  :`<div class="staged">${ftile({name:r.file.name})}<b title="${esc(r.file.name)}">${esc(r.file.name)}</b><span class="muted">${fmt(r.file.size)}</span><button class="x" title="Remove" onclick="unstage(${r.i})">✕</button></div>`).join('');updStage()}
function updStage(){const t=peers.find(p=>p.id===sel);$('textbtn').innerHTML='<svg class="i"><use href="#i-text"/></svg>'+(t?'Send text to '+esc(t.name):'Send text');$('sendbtn').disabled=!staged.length||!t;$('sendbtn').innerHTML=t?'<svg class="i"><use href="#i-send"/></svg>Send to '+esc(t.name):'Pick a device first'}
let pending=null;
function askSend(){const t=peers.find(p=>p.id===sel);if(!t||!staged.length)return;pending={files:staged.slice(),peer:t.id};
 const n=staged.length,tot=fmt(staged.reduce((a,f)=>a+f.size,0));
 $('mq').innerHTML=`Send <b>${n} file${n===1?'':'s'}</b> (${tot}) to <b>${esc(t.name)}</b> <span class="muted">(${esc(t.ip)})</span>?`;
 const rows=stageRows(staged);$('mlist').innerHTML=rows.slice(0,8).map(r=>r.top?`<li>📁 <b>${esc(r.top)}</b> <span class="muted">${r.count} file${r.count===1?'':'s'} · ${fmt(r.size)}</span></li>`:`<li>${esc(r.file.name)}</li>`).join('')+(rows.length>8?`<li class="muted">and ${rows.length-8} more</li>`:'');
 $('modal').classList.add('on');$('mok').focus()}
function closeModal(){$('modal').classList.remove('on');pending=null}
function confirmSend(){if(!pending)return;if(!peers.find(p=>p.id===pending.peer)){toast('That device went offline.',true);return closeModal()}
 sel=pending.peer;const files=pending.files;closeModal();staged=staged.filter(f=>!files.includes(f));renderStage();enqueue(files)}
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&$('txt').classList.contains('on')){closeText();return}});
document.addEventListener('keydown',e=>{if(e.key==='Escape'){if($('modal').classList.contains('on'))closeModal();if($('dlg').classList.contains('on'))$('dlgno').click()}});
$('modal').onclick=e=>{if(e.target.id==='modal')closeModal()};
document.addEventListener('paste',e=>{if(e.target.tagName==='INPUT'||e.target.tagName==='TEXTAREA')return;const fs=[...(e.clipboardData&&e.clipboardData.files||[])];
 const pasted=!fs.length&&e.clipboardData&&e.clipboardData.getData('text/plain');
 if(pasted){e.preventDefault();go('share');const inp=$('textinp');inp.value=pasted;inp.focus();return}
 if(fs.length){e.preventDefault();go('share');stage(fs.map((f,i)=>f.name&&f.name!=='image.png'?f:new File([f],'pasted-'+new Date().toISOString().replace(/[:.]/g,'-').slice(0,19)+(fs.length>1?'-'+(i+1):'')+'.'+((f.type.split('/')[1]||'bin').replace('jpeg','jpg')),{type:f.type})))}});
const d=$('drop');d.onclick=()=>$('pick').click();$('pick').onchange=e=>{stage(e.target.files);e.target.value=''};
$('pickdir').onchange=e=>{stage(e.target.files);e.target.value=''};
function readEntry(entry,out){return new Promise(res=>{
 if(entry.isFile)entry.file(f=>{f._rel=entry.fullPath.replace(/^\/+/,'');out.push(f);res()},()=>res());
 else if(entry.isDirectory){const rd=entry.createReader(),all=[];const more=()=>rd.readEntries(async es=>{if(!es.length){for(const c of all)await readEntry(c,out);return res()}all.push(...es);more()},()=>res());more()}
 else res()})}
async function dropped(dt){const entries=[...(dt.items||[])].map(i=>i.webkitGetAsEntry&&i.webkitGetAsEntry()).filter(Boolean);
 if(!entries.length||!entries.some(e=>e.isDirectory))return stage(dt.files);
 const out=[];$('target').textContent='Reading folder…';for(const e of entries)await readEntry(e,out);stage(out);refresh()}
d.ondragover=e=>{e.preventDefault();d.classList.add('over')};d.ondragleave=()=>d.classList.remove('over');
d.ondrop=e=>{e.preventDefault();d.classList.remove('over');dropped(e.dataTransfer)};
// dropping anywhere on the Share page works too
document.addEventListener('dragover',e=>{if(view==='share')e.preventDefault()});
document.addEventListener('drop',e=>{if(view==='share'&&!d.contains(e.target)){e.preventDefault();dropped(e.dataTransfer)}});
const fromHash=()=>{const h=location.hash.slice(1);if(TITLES[h]&&h!==view)go(h)};window.addEventListener('hashchange',fromHash);
themeUI();go(TITLES[location.hash.slice(1)]?location.hash.slice(1):'share');
refresh();const ticker=setInterval(refresh,700);
</script></body></html>
"""


# --------------------------------------------------------------------------- main
def already_running(ports):
    """Port of a LanShare already running on this laptop, or None."""
    for port in ports:
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
            c.request("GET", "/hello")
            r = c.getresponse()
            if json.loads(r.read() or b"{}").get("app") == APP:
                return port
        except (OSError, ValueError):
            pass
    return None


def main():
    ap = argparse.ArgumentParser(description="Share files between laptops on the same Wi-Fi.")
    ap.add_argument("--name", help="name other devices see (default: computer name)")
    ap.add_argument("--port", type=int, default=HTTP_PORT, help=f"HTTP port (default {HTTP_PORT})")
    ap.add_argument("--dir", help="where received files are saved (default ~/Downloads/LanShare)")
    ap.add_argument("--no-browser", action="store_true", help="don't open the LanShare window")
    ap.add_argument("--send", nargs="*", metavar="PATH", help="open LanShare with these files ready to send")
    a = ap.parse_args()
    if sys.stdout is None:      # started with pythonw (no console): keep a log next to the script
        log = open(os.path.join(DATA_DIR, "lanshare.log"), "a", buffering=1, encoding="utf-8")
        sys.stdout = sys.stderr = log
    candidates = [a.port] + list(range(a.port + 2, a.port + 40, 2))
    port_file = os.path.join(DATA_DIR, "lanshare.port")
    try:
        with open(port_file) as f:
            last_port = int(f.read().strip())
    except (OSError, ValueError):
        last_port = None
    # Only probe 1-2 ports: on Windows a refused localhost connect can stall until the timeout.
    running = already_running([a.port] + ([last_port] if last_port and last_port != a.port else []))
    if running:                 # opened the shortcut twice: just show the one that's running
        page = False
        try:                    # hand over the files from --send; also tells us if its window is open
            c = http.client.HTTPConnection("127.0.0.1", running, timeout=60)
            c.request("POST", "/api/stage-paths", json.dumps({"paths": a.send or []}),
                      {"Content-Type": "application/json"})
            page = json.loads(c.getresponse().read() or b"{}").get("page")
        except (OSError, ValueError, http.client.HTTPException):
            pass
        if not a.no_browser and not (page and focus_window()):
            open_ui(f"http://127.0.0.1:{running}/")
        print(f"LanShare is already running on port {running}")
        return
    saved = load_settings()
    if saved.get("renamed") and saved.get("name"):     # a name picked with "Rename" always wins
        STATE["name"] = saved["name"]
    elif a.name:                # the .vbs/.bat launchers may pass one; remember it for starts without it
        STATE["name"] = a.name
        save_settings(name=a.name)
    elif saved.get("name"):
        STATE["name"] = saved["name"]
    if a.dir:
        STATE["dir"] = os.path.abspath(os.path.expanduser(a.dir))
    if saved.get("device_id"):  # keep the same id across restarts, so "trusted" survives
        STATE["id"] = saved["device_id"]
    else:
        save_settings(device_id=STATE["id"])
    load_history()
    load_partials()
    prune_partials()
    if a.send:
        stage_paths(a.send)
    server = None
    for port in candidates + [0]:
        try:
            server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
            break
        except OSError as e:   # port in use or reserved by Windows (WinError 10013/10048)
            last = e
    if server is None:
        print(f"Could not open a network port: {last}")
        sys.exit(1)
    server.daemon_threads = True
    a.port = STATE["port"] = server.server_address[1]
    try:
        with open(port_file, "w") as f:
            f.write(str(a.port))
    except OSError:
        pass
    threading.Thread(target=discovery_loop, daemon=True).start()
    threading.Thread(target=history_writer, daemon=True).start()
    threading.Thread(target=arrivals_loop, daemon=True).start()
    TRAY.start()
    if not FROZEN:
        threading.Thread(target=update_loop, daemon=True).start()

    url = f"http://127.0.0.1:{a.port}/"
    print(f"LanShare running as '{STATE['name']}' on {local_ip()}:{a.port}")
    print(f"  open {url}   (Ctrl+C to quit)")
    print(f"  received files -> {STATE['dir']}")
    if not a.no_browser:
        threading.Timer(0.6, lambda: open_ui(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
        shutdown_now()


if __name__ == "__main__":
    main()
