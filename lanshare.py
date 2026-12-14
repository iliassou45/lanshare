#!/usr/bin/env python3
"""
LanShare - fast file sharing between your own devices on the same Wi-Fi.

Run this on every laptop:   python3 lanshare.py
A browser tab opens. Devices find each other automatically (UDP broadcast),
then files go straight from one laptop to the other over HTTP on your LAN.
No internet, no accounts, no dependencies beyond Python 3.8+.

Before files arrive, LanShare asks you to Accept or Decline them.
Received files land in ~/Downloads/LanShare (change with --dir).
"""
import argparse
import hashlib
import http.client
import json
import os
import platform
import shutil
import ssl
import socket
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
VERSION = "1.3.0"            # bump with tools/release.py, which also writes update.json
UPDATE_REPO = "iliassou45/lanshare"
UPDATE_BRANCH = "main"
# Below 49152 on purpose: Windows (Hyper-V/WSL/Docker) reserves random port blocks above it.
HTTP_PORT = 41817
DISCOVERY_PORT = 41818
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


def save_settings(**kw):
    s = load_settings()
    s.update(kw)
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(s, f)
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
RECEIVED = []    # newest first: {name, size, from, time, path}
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
# laptops) are known by name + IP. Fine for a home network: it is not cryptographic pairing.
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
LAST_UI = [0.0]          # last time the browser page polled /api/state


def ask_user(ip, sender, files, key=None):
    """Show an Accept/Decline prompt and wait. True = accepted, False = declined, None = no answer."""
    if key and key in trusted_devices():       # trusted: no prompt
        with LOCK:
            APPROVED[ip] = time.time() + APPROVE_SECS
        print(f"  ok {sender} ({ip}) is trusted: accepting {len(files)} file(s)")
        return True
    with LOCK:
        offer = next((o for o in OFFERS.values() if o["ip"] == ip and o["decision"] is None), None)
        if offer is None:
            offer = {"id": uuid.uuid4().hex[:12], "ip": ip, "from": sender, "files": list(files),
                     "created": time.time(), "event": threading.Event(), "decision": None, "waiting": 0,
                     "key": key}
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
    with LOCK:
        return [{"id": k, "name": v["name"], "ip": v["ip"], "port": v["port"],
                 "device": v.get("device", "unknown")}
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


def group_received(entries, limit):
    """Received list for the page: the files of one received folder become one row."""
    out = []
    for r in entries:
        last = out[-1] if out else None
        if r.get("folder_path") and last and last.get("folder_path") == r["folder_path"]:
            last["count"] += 1
            last["size"] += r["size"]
            continue
        if len(out) >= limit:
            break
        if r.get("folder_path"):
            out.append({"name": r["folder"], "folder": True, "count": 1, "size": r["size"], "from": r["from"],
                        "time": r["time"], "folder_path": r["folder_path"]})
        else:
            out.append({"name": r["name"], "folder": False, "count": 1, "size": r["size"],
                        "from": r["from"], "time": r["time"]})
    return out


def unique_path(folder, name):
    base, ext = os.path.splitext(name)
    path, n = os.path.join(folder, name), 1
    while os.path.exists(path):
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


# --------------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "LanShare"

    def log_message(self, fmt, *args):
        pass

    def is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1")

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
        if path == "/api/state":
            LAST_UI[0] = time.time()
            with LOCK:
                received = group_received(RECEIVED, 50)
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
                                   "peers": live_peers(), "received": received,
                                   "trusted": [{"key": k, "name": v.get("name", "?"), "ip": v.get("ip", "")}
                                               for k, v in trusted_devices().items()],
                                   "incoming": incoming, "offers": offers, "now": time.time()})
        self.send_json({"error": "not found"}, 404)

    # ---- POST / PUT
    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        if u.path == "/upload":
            return self.receive_file(q)
        if u.path == "/offer":                     # a device asks before sending (see ask_user)
            return self.receive_offer(q)
        if not self.is_local():
            return self.send_json({"error": "forbidden"}, 403)
        if u.path == "/api/send":
            return self.forward_file(q)
        if u.path == "/api/offer":                 # ask the other device to accept a batch
            return self.forward_offer(q)
        if u.path == "/api/offer-reply":           # the user tapped Accept or Decline
            with LOCK:
                offer = OFFERS.get(q.get("id", ""))
                if offer and offer["decision"] is None:
                    offer["decision"] = q.get("ok") == "1"
                    offer["event"].set()
            if offer and offer["decision"] and q.get("trust") == "1" and offer.get("key"):
                set_trusted(offer["key"], {"name": offer["from"], "ip": offer["ip"], "since": time.time()})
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
            target = STATE["dir"]
            if q.get("folder"):                    # a received folder (only ones we created)
                with LOCK:
                    paths = {r["folder_path"] for r in RECEIVED if r.get("folder_path")}
                target = q["folder"] if q["folder"] in paths else target
            open_folder(target)
            return self.send_json({"ok": True})
        if u.path == "/api/quit":                  # the app runs without a window, so quit from the UI
            self.send_json({"ok": True})
            print("quit from the browser")
            threading.Timer(0.3, os._exit, (0,)).start()
            return
        if u.path == "/api/rename":                # name other devices see; remembered across restarts
            name = " ".join((q.get("name") or "").split())[:40]
            if not name:
                return self.send_json({"error": "empty name"}, 400)
            STATE["name"] = name
            save_settings(name=name)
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

    def receive_file(self, q):
        """Another device is pushing a file to us. Stream it straight to disk."""
        length = int(self.headers.get("Content-Length", "0"))
        if not STATE["receiving"]:
            self.close_connection = True
            return self.send_json({"error": "receiving is turned off"}, 403)
        parts = safe_parts(q.get("name", "file"))
        name = parts[-1]
        sender = q.get("from", self.client_address[0])[:64]
        ip = self.client_address[0]
        key = trust_key(ip, sender, q.get("id", "")[:64])
        if APPROVED.get(ip, 0) < time.time():     # not accepted yet (older sender, or trusted): ask now
            if not ask_user(ip, sender, [{"name": "/".join(parts), "size": length}], key):
                self.close_connection = True
                return self.send_json({"error": f"{STATE['name']} did not accept the files"}, 403)
        APPROVED[ip] = time.time() + APPROVE_SECS
        os.makedirs(STATE["dir"], exist_ok=True)
        folder, top, topdir = STATE["dir"], None, None
        if len(parts) > 1:                        # part of a folder: recreate it
            top = parts[0]
            bkey = (ip, q.get("batch", ""), top)
            with LOCK:                            # one fresh "Trip" (or "Trip (1)") per transfer
                topdir = BATCH_DIRS.get(bkey)
                if not topdir or not os.path.isdir(topdir):
                    topdir = BATCH_DIRS[bkey] = unique_dir(STATE["dir"], top)
            folder = os.path.join(topdir, *parts[1:-1])
            os.makedirs(folder, exist_ok=True)
        final = unique_path(folder, name)
        part = final + ".part"
        got = 0
        tid = uuid.uuid4().hex
        info = {"name": os.path.basename(final), "from": sender, "got": 0,
                "total": length, "start": time.time()}
        with LOCK:
            INCOMING[tid] = info
        try:
            with open(part, "wb") as f:
                while got < length:
                    buf = self.rfile.read(min(CHUNK, length - got))
                    if not buf:
                        break
                    f.write(buf)
                    got += len(buf)
                    info["got"] = got
        except OSError:
            pass
        finally:
            with LOCK:
                INCOMING.pop(tid, None)
        if got != length:
            try:
                os.remove(part)
            except OSError:
                pass
            self.close_connection = True
            return self.send_json({"error": "incomplete"}, 400)
        os.replace(part, final)
        with LOCK:
            RECEIVED.insert(0, {"name": os.path.basename(final), "size": got,
                                "from": sender, "time": time.time(), "path": final,
                                "folder": os.path.basename(topdir) if topdir else None,
                                "folder_path": topdir, "batch": q.get("batch", "")})
            del RECEIVED[2000:]
        print(f"  <- received {os.path.basename(final)} ({human(got)}) from {sender}")
        self.send_json({"ok": True, "saved_as": os.path.basename(final)})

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
        sender = q.get("from", self.client_address[0])[:64]
        key = trust_key(self.client_address[0], sender, q.get("id", "")[:64])
        decision = ask_user(self.client_address[0], sender, files or [{"name": "files", "size": -1}], key)
        if decision:
            return self.send_json({"ok": True})
        if decision is None:
            return self.send_json({"error": f"no answer from {STATE['name']}"}, 408)
        return self.send_json({"error": f"{STATE['name']} declined"}, 403)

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
                         {"Content-Type": "application/json"})
            resp = conn.getresponse()
            result = json.loads(resp.read() or b"{}")
            conn.close()
        except (OSError, ValueError) as e:
            return self.send_json({"error": f"could not reach {peer['name']}: {e}"}, 502)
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
            return self.send_json({"error": "device is no longer online"}, 404)
        qs = urllib.parse.urlencode({"name": q.get("name", "file"), "from": STATE["name"],
                                     "id": STATE["id"], "batch": q.get("batch", "")})
        start = time.time()
        try:
            conn = http.client.HTTPConnection(peer["ip"], peer["port"], timeout=120)
            conn.putrequest("PUT", "/upload?" + qs)
            conn.putheader("Content-Length", str(length))
            conn.putheader("Content-Type", "application/octet-stream")
            conn.endheaders()
            sock = conn.sock
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * CHUNK)
            sent = 0
            while sent < length:
                buf = self.rfile.read(min(CHUNK, length - sent))
                if not buf:
                    break
                sock.sendall(buf)
                sent += len(buf)
            resp = conn.getresponse()
            result = json.loads(resp.read() or b"{}")
            conn.close()
        except (OSError, ValueError) as e:
            self.close_connection = True
            return self.send_json({"error": f"transfer failed: {e}"}, 502)
        secs = max(time.time() - start, 1e-6)
        if resp.status != 200:
            return self.send_json({"error": result.get("error", "peer refused")}, 502)
        print(f"  -> sent {q.get('name')} ({human(length)}) to {peer['name']} "
              f"at {human(length / secs)}/s")
        self.send_json({"ok": True, "seconds": secs, "bytes": length})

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

    def drain(self, n):
        while n > 0:
            buf = self.rfile.read(min(CHUNK, n))
            if not buf:
                break
            n -= len(buf)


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
    info = UPDATE.get("available")
    if not info:
        raise RuntimeError("No update to install. Check for updates first.")
    staged = []
    try:
        for name, meta in info.get("files", {}).items():
            if os.path.basename(name) != name:          # only files next to lanshare.py
                raise RuntimeError(f"bad file name in update.json: {name}")
            data = github_get(meta["path"], timeout=60)
            if hashlib.sha256(data).hexdigest() != meta["sha256"].lower():
                raise RuntimeError(f"{name} did not download correctly (checksum mismatch). Try again.")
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
        args = [a for a in ARGV[1:] if a != "--no-browser"]
        if "--port" not in args:
            args += ["--port", str(STATE["port"])]
        exe = sys.executable
        if os.name == "nt" and sys.stdout is not sys.__stdout__:   # pythonw run: stay windowless
            alt = os.path.join(os.path.dirname(exe), "pythonw.exe")
            exe = alt if os.path.exists(alt) else exe
        subprocess.Popen([exe, os.path.join(APP_DIR, "lanshare.py")] + args + ["--no-browser"],
                         cwd=APP_DIR, close_fds=True)
        os._exit(0)
    threading.Thread(target=go, daemon=True).start()


def update_loop():
    """Look for updates a minute after start, then every 6 hours."""
    time.sleep(60)
    while True:
        check_update()
        time.sleep(6 * 3600)


# --------------------------------------------------------------------------- UI
PAGE = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>LanShare</title>
<link rel="icon" href="/favicon.ico">
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1c1f24;--mute:#6b7280;--line:#e3e6ea;--acc:#2563eb;--ok:#16a34a;--bad:#dc2626}
@media (prefers-color-scheme:dark){:root{--bg:#111418;--card:#1a1e24;--ink:#e8eaed;--mute:#9aa3ad;--line:#2a3038;--acc:#5b8def}}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;background:var(--bg);color:var(--ink)}
main{max-width:760px;margin:0 auto;padding:24px 16px}h1{font-size:22px;margin:0 0 4px}h2{font-size:15px;margin:0 0 10px;color:var(--mute);font-weight:600;text-transform:uppercase;letter-spacing:.04em}
.sub{color:var(--mute);margin-bottom:20px}.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:16px}
.peer{display:flex;align-items:center;gap:12px;padding:10px;border:2px solid var(--line);border-radius:10px;margin-bottom:8px;cursor:pointer}
.peer.sel{border-color:var(--acc)}.dev{width:26px;height:26px;color:var(--acc);flex:none}.peer b{flex:1}.dot{width:10px;height:10px;border-radius:50%;background:var(--ok)}
.muted{color:var(--mute);font-size:13px}#drop{border:2px dashed var(--line);border-radius:12px;padding:28px;text-align:center;cursor:pointer}
#drop.over{border-color:var(--acc);background:color-mix(in srgb,var(--acc) 8%,transparent)}
button{font:inherit;padding:7px 12px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer}
input{font:inherit;padding:7px 10px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--ink);width:160px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.job{padding:8px 0;border-bottom:1px solid var(--line)}
.bar{height:6px;background:var(--line);border-radius:3px;overflow:hidden;margin-top:6px}.bar i{display:block;height:100%;background:var(--acc);width:0}
.done .bar i{background:var(--ok)}.err{color:var(--bad)}
.staged{display:flex;align-items:center;gap:8px;padding:6px 0;border-bottom:1px solid var(--line)}.staged b{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:500}
.x{padding:2px 9px;line-height:1.2}.primary{background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600}.primary:disabled{opacity:.45;cursor:default}
#ask{position:fixed;inset:0;background:rgba(0,0,0,.5);display:none;align-items:center;justify-content:center;padding:16px;z-index:10}#ask.on{display:flex}
#ask .card{max-width:460px;width:100%;margin:0;box-shadow:0 12px 40px rgba(0,0,0,.3);border:2px solid var(--acc)}#ask ul{margin:8px 0 14px;padding-left:18px;max-height:180px;overflow:auto}
#modal{position:fixed;inset:0;background:rgba(0,0,0,.45);display:none;align-items:center;justify-content:center;padding:16px}#modal.on{display:flex}
#modal .card{max-width:440px;width:100%;margin:0;box-shadow:0 12px 40px rgba(0,0,0,.3)}#modal ul{margin:8px 0 14px;padding-left:18px;max-height:180px;overflow:auto}
#browser{position:fixed;inset:0;background:var(--bg);display:none;flex-direction:column;z-index:5}#browser.on{display:flex}
#browser header{display:flex;align-items:center;gap:8px;padding:12px 16px;border-bottom:1px solid var(--line);background:var(--card);flex-wrap:wrap}
#browser header b{flex:1;min-width:120px}.tab.on{background:var(--acc);border-color:var(--acc);color:#fff}
#grid{flex:1;overflow:auto;padding:16px;display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px;align-content:start;grid-auto-rows:max-content}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden;display:flex;flex-direction:column}
.tile .th{aspect-ratio:1;flex:none;width:100%;background:var(--line);display:flex;align-items:center;justify-content:center;cursor:pointer;position:relative;color:var(--mute);font-size:13px;overflow:hidden}
.tile .th img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}.tile .play{position:absolute;color:#fff;font-size:30px;text-shadow:0 1px 6px rgba(0,0,0,.6)}
.tile .meta{padding:6px 8px;font-size:12px;display:flex;align-items:center;gap:6px}.tile .meta span{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tile .meta a{text-decoration:none;color:var(--acc);font-size:15px}#bmsg{padding:24px 16px;text-align:center;grid-column:1/-1}
.bbtn{padding:3px 10px;font-size:13px}
</style></head><body><main>
<div class="row" style="justify-content:space-between"><h1 style="display:flex;align-items:center;gap:10px"><img src="/favicon.ico" width="32" height="32" alt="">LanShare</h1><div class="row"><button onclick="checkUpdate()" id="updbtn" title="Look for a newer LanShare on GitHub">Check for updates</button><button onclick="setKey()" id="keybtn" style="display:none" title="Paste the GitHub key that lets this laptop download updates">Update key</button><button onclick="quitApp()" title="Stop LanShare on this laptop">Quit LanShare</button></div></div>
<div class="card" id="updcard" style="display:none;border-color:var(--acc)"><div class="row" style="justify-content:space-between"><div><b id="updtitle"></b><div class="muted" id="updnotes"></div></div><button class="primary" id="updnow" onclick="installUpdate()">Update now</button></div></div><div class="sub"><span id="me">…</span> <button class="bbtn" onclick="renameMe()" title="Change the name other devices see">Rename</button></div>
<div class="card"><h2>Devices on this Wi-Fi</h2><div id="peers"></div>
<div class="muted" id="nopeers">Looking for other devices… open LanShare on the other laptop or phone too.</div>
<details style="margin-top:10px"><summary class="muted">Not showing up? Add by IP</summary>
<div class="row" style="margin-top:8px"><input id="ip" placeholder="192.168.1.23 or IP:port"><button onclick="addPeer()">Add</button></div></details></div>
<div class="card"><h2>Send</h2><div id="drop">Drop files or folders here, click to choose files, or paste with Ctrl+V<br><span class="muted" id="target">Pick a device above first</span></div>
<input type="file" id="pick" multiple hidden><input type="file" id="pickdir" webkitdirectory multiple hidden>
<div class="row" style="margin-top:8px"><button onclick="$('pick').click()">Choose files</button><button onclick="$('pickdir').click()">Choose a folder</button></div>
<div id="stagebox" style="display:none;margin-top:12px"><div class="row" style="justify-content:space-between"><b id="stagehdr">Ready to send</b><button class="x" onclick="clearStaged()">Clear</button></div>
<div id="stagelist"></div><div class="row" style="justify-content:flex-end;margin-top:10px"><button class="primary" id="sendbtn" onclick="askSend()">Send</button></div></div>
<div id="jobs"></div></div>
<div id="browser"><header><b id="btitle">Phone</b>
<button class="tab" data-k="images" onclick="bTab('images')">Photos</button><button class="tab" data-k="videos" onclick="bTab('videos')">Videos</button><button class="tab" data-k="received" onclick="bTab('received')">Received files</button>
<button onclick="closeBrowser()">Close</button></header><div id="grid"></div>
<div style="text-align:center;padding:0 0 16px"><button id="bmore" onclick="bLoad()" style="display:none">Load more</button></div></div>
<div id="modal"><div class="card"><h2>Confirm</h2><div id="mq"></div><ul id="mlist"></ul>
<div class="row" style="justify-content:flex-end"><button onclick="closeModal()">Cancel</button><button class="primary" id="mok" onclick="confirmSend()">Yes, send</button></div></div></div>
<div id="ask"><div class="card"><h2>Incoming files</h2><div id="aq"></div><ul id="alist"></ul>
<label class="muted" style="display:block;margin:-4px 0 12px"><input type="checkbox" id="atrust" style="width:auto" checked> Always accept from <span id="aname">this device</span> (don't ask again)</label>
<div class="row" style="justify-content:space-between"><span class="muted" id="aleft"></span><div class="row"><button onclick="answer(false)">Decline</button><button class="primary" id="aok" onclick="answer(true)">Accept</button></div></div></div></div>
<div class="card" id="incard" style="display:none"><h2>Receiving now</h2><div id="incoming"></div></div>
<div class="card"><div class="row" style="justify-content:space-between"><h2 style="margin:0">Received</h2>
<div class="row"><label class="muted"><input type="checkbox" id="recv" style="width:auto" checked> Accept files</label><button onclick="post('/api/open-folder')">Open folder</button></div></div>
<div id="received" style="margin-top:10px"></div></div>
<div class="card" id="trustcard" style="display:none"><h2>Trusted devices</h2><div class="muted" style="margin-bottom:6px">Files from these devices come in without asking.</div><div id="trusted"></div></div>
</main><script>
let sel=null,peers=[],myName='';const $=id=>document.getElementById(id);
const fmt=n=>{const u=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<4){n/=1024;i++}return (i?n.toFixed(1):n)+' '+u[i]};
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function post(u){return fetch(u,{method:'POST'})}
let myVersion=null,updating=false;
function showUpdate(u){const a=u&&u.available;$('updcard').style.display=a&&!updating?'':'none';
 if(a){$('updtitle').textContent='LanShare '+a.version+' is available (you have '+myVersion+')';$('updnotes').textContent=a.notes||''}}
async function checkUpdate(){const b=$('updbtn');b.disabled=true;b.textContent='Checking…';
 try{const r=await (await post('/api/update/check')).json();
  updResult(r)}
 catch(e){alert('Could not check for updates.')}finally{b.disabled=false;b.textContent='Check for updates'}}
function updResult(r){if(r.needs_key)$('keybtn').style.display='';if(r.error)alert(r.error);else if(!r.available)alert('LanShare is up to date (version '+r.version+').');else showUpdate({available:r.available})}
async function setKey(){const k=prompt('Paste the GitHub key for LanShare updates (it starts with github_pat_). It is saved on this laptop only.');if(k==null||!k.trim())return;
 try{const r=await (await fetch('/api/update/token',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:k.trim()})})).json();updResult(r)}catch(e){alert('Could not save the key.')}}
async function installUpdate(){const b=$('updnow');b.disabled=true;b.textContent='Updating…';
 try{const res=await post('/api/update/install');const r=await res.json();if(!res.ok)throw new Error(r.error||'update failed');
  updating=true;clearInterval(ticker);$('updcard').style.display='';$('updtitle').textContent='Updated to '+r.version+'. Restarting LanShare…';$('updnotes').textContent='';b.style.display='none';
  const t0=Date.now();(async function wait(){try{const s=await (await fetch('/api/state')).json();if(s.version===r.version)return location.reload()}catch(e){}
   if(Date.now()-t0>30000){$('updtitle').textContent='Updated. Open LanShare again from its icon if this page does not come back.';return}setTimeout(wait,800)})()}
 catch(e){alert(e.message);b.disabled=false;b.textContent='Update now'}}
function addPeer(){post('/api/add-peer?ip='+encodeURIComponent($('ip').value));$('ip').value=''}
$('recv').onchange=e=>post('/api/receiving?on='+(e.target.checked?1:0));
async function refresh(){try{const s=await (await fetch('/api/state')).json();
 myName=s.me.name;myVersion=s.version;if(!updating)showUpdate(s.update);$('keybtn').style.display=s.update.needs_key?'':'none';$('me').textContent='This laptop: '+s.me.name+' · '+s.me.ip+(s.me.port!=41817?':'+s.me.port:'')+' · saving to '+s.me.dir+' · v'+s.version;
 peers=s.peers;if(sel&&!peers.find(p=>p.id===sel))sel=null;
 $('nopeers').style.display=peers.length?'none':'';
 $('peers').innerHTML=peers.map(p=>`<div class="peer ${p.id===sel?'sel':''}" onclick="choose('${p.id}')">${devIcon(p.device)}<b>${esc(p.name)}<span class="muted" style="font-weight:400"> · ${p.device==='phone'?'Phone':p.device==='laptop'?'Laptop':'Device'}</span></b>${p.device==='phone'?`<button class="bbtn" onclick="event.stopPropagation();openBrowser('${p.id}')">Browse</button>`:''}<span class="dot" title="online"></span><span class="muted">${p.ip}</span></div>`).join('');
 if(!sel&&peers.length===1)sel=peers[0].id;
 const t=peers.find(p=>p.id===sel);$('target').textContent=t?'Will send to '+t.name+' after you press Send':'Pick a device above first';updStage();
 $('recv').checked=s.me.receiving;showAsk((s.offers||[]).find(o=>!answered.has(o.id)));
 $('incard').style.display=s.incoming.length?'':'none';
 $('incoming').innerHTML=s.incoming.map(r=>{const t=Math.max(s.now-r.start,.001);return `<div class="job"><b>${esc(r.name)}</b> <span class="muted">from ${esc(r.from)} · ${fmt(r.got)} / ${fmt(r.total)} · ${fmt(r.got/t)}/s</span><div class="bar"><i style="width:${r.total?r.got/r.total*100:0}%"></i></div></div>`}).join('');
 $('received').innerHTML=s.received.length?s.received.map(r=>r.folder?`<div class="job row" style="justify-content:space-between"><span>📁 <b>${esc(r.name)}</b> <span class="muted">${r.count} file${r.count===1?'':'s'} · ${fmt(r.size)} from ${esc(r.from)} · ${new Date(r.time*1000).toLocaleTimeString()}</span></span><button class="bbtn" data-p="${esc(r.folder_path)}" onclick="post('/api/open-folder?folder='+encodeURIComponent(this.dataset.p))">Open</button></div>`:`<div class="job"><b>${esc(r.name)}</b> <span class="muted">${fmt(r.size)} from ${esc(r.from)} · ${new Date(r.time*1000).toLocaleTimeString()}</span></div>`).join(''):'<div class="muted">Nothing yet.</div>';
 const tr=s.trusted||[];$('trustcard').style.display=tr.length?'':'none';
 $('trusted').innerHTML=tr.map(d=>`<div class="staged"><b>${esc(d.name)}</b><span class="muted">${esc(d.ip)}</span><button class="bbtn" data-k="${esc(d.key)}" onclick="untrust(this.dataset.k)">Remove</button></div>`).join('');
}catch(e){$('me').textContent='LanShare is not running.'}}
function choose(id){sel=id;refresh()}
let bPeer=null,bKind='images',bOff=0,bBusy=false;
async function renameMe(){const n=prompt('Name other devices see for this laptop:',myName||'');if(n==null||!n.trim())return;
 const r=await fetch('/api/rename?name='+encodeURIComponent(n.trim()),{method:'POST'});if(!r.ok){alert('Could not rename');return}refresh()}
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
function quitApp(){if(!confirm('Quit LanShare? This laptop will stop receiving files until you open it again.'))return;
 clearInterval(ticker);post('/api/quit').finally(()=>{document.body.innerHTML='<main><h1>LanShare is closed</h1><p class="muted">Open it again from the LanShare icon on the desktop. You can close this window.</p></main>';setTimeout(()=>window.close(),1200)})}
const queue=[];let busy=false;
const relOf=f=>f._rel||f.webkitRelativePath||f.name;
const topOf=f=>{const r=relOf(f),i=r.indexOf('/');return i>0?r.slice(0,i):null};
async function untrust(key){if(!confirm('Ask again before accepting files from this device?'))return;await post('/api/untrust?key='+encodeURIComponent(key));refresh()}
async function enqueue(files){if(!sel){alert('Pick a device first');return}const t=peers.find(p=>p.id===sel),peer=sel,jobs=[],batch=Math.random().toString(36).slice(2,10),groups={};
 for(const f of files){const top=topOf(f);let el,grp=null;
  if(top){grp=groups[top];if(!grp){el=document.createElement('div');el.className='job';el.innerHTML=`📁 <b>${esc(top)}</b> <span class="muted">→ ${esc(t.name)} · <span class="st">waiting for ${esc(t.name)} to accept…</span></span><div class="bar"><i></i></div>`;$('jobs').prepend(el);grp=groups[top]={el,count:0,total:0,sent:0,done:0,failed:0}}
   grp.count++;grp.total+=f.size;el=grp.el}
  else{el=document.createElement('div');el.className='job';el.innerHTML=`<b>${esc(f.name)}</b> <span class="muted">→ ${esc(t.name)} · <span class="st">waiting for ${esc(t.name)} to accept…</span></span><div class="bar"><i></i></div>`;$('jobs').prepend(el)}
  jobs.push({f,peer,el,grp,batch})}
 const els=[...new Set(jobs.map(j=>j.el))];
 let r={};try{const res=await fetch('/api/offer?peer='+peer,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({files:files.map(f=>({name:relOf(f),size:f.size}))})});r=await res.json();if(!res.ok&&!r.error)r.error='not accepted'}catch(e){r={error:'could not reach '+t.name}}
 if(r.error){for(const el of els)el.querySelector('.st').innerHTML='<span class="err">'+esc(r.error)+'</span>';return}
 for(const el of els)el.querySelector('.st').textContent='waiting';queue.push(...jobs);pump()}
function pump(){if(busy||!queue.length)return;busy=true;const {f,peer,el,grp,batch}=queue.shift();const st=el.querySelector('.st'),bar=el.querySelector('i');
 const x=new XMLHttpRequest();const t0=performance.now();
 const show=(loaded,s)=>{if(grp){bar.style.width=((grp.done+loaded)/Math.max(grp.total,1)*100)+'%';st.textContent=`file ${grp.sent+grp.failed+1} of ${grp.count} · `+fmt(grp.done+loaded)+' / '+fmt(grp.total)+(s>.3?' · '+fmt(loaded/s)+'/s':'')}
  else{bar.style.width=(loaded/Math.max(f.size,1)*100)+'%';st.textContent=fmt(loaded)+' / '+fmt(f.size)+(s>.3?' · '+fmt(loaded/s)+'/s':'')}};
 x.open('POST','/api/send?peer='+peer+'&name='+encodeURIComponent(relOf(f))+'&batch='+batch);
 x.upload.onprogress=e=>show(e.loaded,(performance.now()-t0)/1000);
 const fin=(ok,msg,secs)=>{if(grp){if(ok){grp.done+=f.size;grp.sent++}else grp.failed++;
   if(grp.sent+grp.failed===grp.count){if(!grp.failed){el.classList.add('done');bar.style.width='100%';st.textContent=`done · ${grp.count} file${grp.count===1?'':'s'} · ${fmt(grp.total)}`}
    else st.innerHTML=`<span class="err">${grp.failed} of ${grp.count} files failed (${esc(msg||'')})</span>`}}
  else if(ok){el.classList.add('done');bar.style.width='100%';st.textContent='done · '+fmt(f.size)+' in '+secs.toFixed(1)+'s ('+fmt(f.size/Math.max(secs,.001))+'/s)'}
  else st.innerHTML='<span class="err">'+esc(msg||'failed')+'</span>';busy=false;pump()};
 x.onload=()=>{let r={};try{r=JSON.parse(x.responseText)}catch(e){}if(x.status===200)fin(true,'',r.seconds);else fin(false,r.error||'failed')};
 x.onerror=()=>fin(false,'failed');x.send(f)}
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
 $('stagehdr').textContent='Ready to send: '+staged.length+' file'+(staged.length===1?'':'s')+(rows.some(r=>r.top)?' in '+rows.length+' item'+(rows.length===1?'':'s'):'')+' · '+fmt(staged.reduce((a,f)=>a+f.size,0));
 $('stagelist').innerHTML=rows.map(r=>r.top?`<div class="staged">📁<b title="${esc(r.top)}">${esc(r.top)}</b><span class="muted">${r.count} file${r.count===1?'':'s'} · ${fmt(r.size)}</span><button class="x" title="Remove folder" data-t="${esc(r.top)}" onclick="unstageFolder(this.dataset.t)">✕</button></div>`
  :`<div class="staged"><b title="${esc(r.file.name)}">${esc(r.file.name)}</b><span class="muted">${fmt(r.file.size)}</span><button class="x" title="Remove" onclick="unstage(${r.i})">✕</button></div>`).join('');updStage()}
function updStage(){const t=peers.find(p=>p.id===sel);$('sendbtn').disabled=!staged.length||!t;$('sendbtn').textContent=t?'Send to '+t.name:'Pick a device first'}
let pending=null;
function askSend(){const t=peers.find(p=>p.id===sel);if(!t||!staged.length)return;pending={files:staged.slice(),peer:t.id};
 const n=staged.length,tot=fmt(staged.reduce((a,f)=>a+f.size,0));
 $('mq').innerHTML=`Do you want to send <b>${n} file${n===1?'':'s'}</b> (${tot}) to <b>${esc(t.name)}</b> <span class="muted">(${esc(t.ip)})</span>?`;
 const rows=stageRows(staged);$('mlist').innerHTML=rows.slice(0,8).map(r=>r.top?`<li>📁 <b>${esc(r.top)}</b> <span class="muted">${r.count} file${r.count===1?'':'s'} · ${fmt(r.size)}</span></li>`:`<li>${esc(r.file.name)}</li>`).join('')+(rows.length>8?`<li class="muted">and ${rows.length-8} more</li>`:'');
 $('modal').classList.add('on');$('mok').focus()}
function closeModal(){$('modal').classList.remove('on');pending=null}
function confirmSend(){if(!pending)return;if(!peers.find(p=>p.id===pending.peer)){alert('That device went offline.');return closeModal()}
 sel=pending.peer;const files=pending.files;closeModal();staged=staged.filter(f=>!files.includes(f));renderStage();enqueue(files)}
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&$('modal').classList.contains('on'))closeModal()});
$('modal').onclick=e=>{if(e.target.id==='modal')closeModal()};
document.addEventListener('paste',e=>{if(e.target.tagName==='INPUT')return;const fs=[...(e.clipboardData&&e.clipboardData.files||[])];
 if(fs.length){e.preventDefault();stage(fs.map((f,i)=>f.name&&f.name!=='image.png'?f:new File([f],'pasted-'+new Date().toISOString().replace(/[:.]/g,'-').slice(0,19)+(fs.length>1?'-'+(i+1):'')+'.'+((f.type.split('/')[1]||'bin').replace('jpeg','jpg')),{type:f.type})))}});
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
refresh();const ticker=setInterval(refresh,700);
</script></body></html>"""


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
        if not a.no_browser:
            open_ui(f"http://127.0.0.1:{running}/")
        print(f"LanShare is already running on port {running}")
        return
    saved = load_settings()
    if a.name:                  # --name wins (the old .vbs/.bat launchers pass it)
        STATE["name"] = a.name
    elif saved.get("name"):     # otherwise the name picked with "Rename" in the UI
        STATE["name"] = saved["name"]
    if a.dir:
        STATE["dir"] = os.path.abspath(os.path.expanduser(a.dir))
    if saved.get("device_id"):  # keep the same id across restarts, so "trusted" survives
        STATE["id"] = saved["device_id"]
    else:
        save_settings(device_id=STATE["id"])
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


if __name__ == "__main__":
    main()
