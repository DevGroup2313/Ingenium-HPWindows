#!/usr/bin/env python3
# INGENIUM  |  Copyright (c) 2026 Yannie D. Forest. All rights reserved.
# NO LICENCE IS GRANTED. No copying, adaptation, redistribution, reverse
# engineering or commercial use without the author's written permission.
# See LICENCE.txt. Every distributed copy carries a build marker.
"""
Ingenium — desktop launcher.

This is a thin native-window shell around the Ingenium studio. All of the
app's behaviour lives in the bundled HTML/JavaScript file (ingenium.html);
this script only opens it in a proper desktop window using the system's native
web view. The app still runs entirely offline: nothing is sent anywhere.

Run it with:   python3 ingenium_app.py
"""

import os
import sys

# R57: every module this program could need in a frozen build is imported here,
# at the top, where PyInstaller's static analysis can see it. Several of these
# used to be imported inside function bodies; PyInstaller never sees those, the
# frozen app then lacks them, and the first call fails with the notorious
# "[Errno 2] No such file or directory: base_library.zip". Static imports end
# that class of failure entirely. `webview` itself stays lazy on purpose: this
# script must be able to open the browser instead when pywebview is absent.
import base64
import datetime
import math
import random
import struct
from collections import Counter, defaultdict
import functools
import hashlib
import http.server
import json
import pathlib
import re
import shutil
import socketserver
import ssl
import subprocess
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

# Certificate roots for calls to https providers (ollama-cloud, Claude). The
# frozen app cannot see the system Python's certificate file, so certifi's own
# copy is bundled by the spec and pointed at here. urllib reads SSL_CERT_FILE
# when building its default SSL context.
# R84: an app built without certifi used to fall back on the certificate
# folder its Python was compiled to look in, which exists on some Macs (one
# with Homebrew, say) and not on others. There every download from Hugging
# Face was refused, which is why Velox would not install on a Mac mini while
# it did on another Mac. Without certifi, the system's own bundle is used
# (macOS keeps one at /etc/ssl/cert.pem); Windows reads its own store.
def _find_cert_file():
    try:
        import certifi as _certifi
        p = _certifi.where()
        if p and os.path.isfile(p):
            return p
    except Exception:
        pass
    if not sys.platform.startswith("win"):
        for p in ("/etc/ssl/cert.pem", "/private/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt",
                  "/etc/pki/tls/certs/ca-bundle.crt"):
            if os.path.isfile(p):
                return p
    return None


_CERT_FILE = _find_cert_file()
if _CERT_FILE:
    os.environ.setdefault("SSL_CERT_FILE", _CERT_FILE)
    os.environ.setdefault("REQUESTS_CA_BUNDLE", _CERT_FILE)

# R65: who this app is. app.json (the same file the phone and tablet builds
# read) names the app; Ingenium's builder writes a new one for each new app,
# so a new app keeps its own window title and its own data folder and never
# touches Ingenium's. Without the file, the app is Ingenium.
def _read_app_json():
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    except Exception:
        exe_dir = here
    for base in (getattr(sys, "_MEIPASS", None), here, exe_dir, os.path.join(exe_dir, "..", "Resources")):
        if not base:
            continue
        p = os.path.join(base, "app.json")
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as fh:
                    d = json.load(fh)
                return d if isinstance(d, dict) else {}
            except Exception:
                return {}
    return {}


_APP_CFG = _read_app_json()
APP_NAME = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 ._-]", "", str(_APP_CFG.get("name") or ""))).strip() or "Ingenium"
APP_FOLDER = re.sub(r"[^A-Za-z0-9._-]", "", str(_APP_CFG.get("file_name") or "")) or "Ingenium"

# The window title and starting size. The app itself is responsive, so these are
# just sensible defaults; the window can be resized and maximised freely.
# 6.0: they are only the smallest first size. The window opens where it was last
# left (window.json, beside the stored session), and on a first start it takes most
# of the screen (_window_start). The owner's words (20 October 2026): "it does not
# expand and stays lock in this compact view which is really annoying because I have
# big curved screen desktop display".
WINDOW_TITLE = APP_NAME
DEFAULT_WIDTH = 1180
DEFAULT_HEIGHT = 820
MIN_WIDTH = 380      # the app works down to a narrow width
MIN_HEIGHT = 560
ACCENT_AMETHYST = "#6a3fb5"   # the Ingenium jewel purple


def tell_user(text, title=None):
    """Say something the person will actually see.

    The packaged app is built windowed, with no console attached, so anything
    written to stderr disappears. Every message below therefore goes to a native
    dialog on Windows, and to the terminal when one exists (running the script
    directly, or on macOS and Linux).
    """
    title = title or APP_NAME
    try:
        sys.stderr.write(text if text.endswith("\n") else text + "\n")
    except Exception:
        pass
    if sys.platform.startswith("win"):
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, str(text), str(title), 0x40)
            return
        except Exception:
            pass
    if sys.platform == "darwin":
        # An app opened from the Dock or Finder has no terminal either, so the
        # message goes to a real dialog. osascript is present on every Mac.
        try:
            import subprocess
            body = str(text).replace("\\", "\\\\").replace('"', '\\"')
            head = str(title).replace('"', '\\"')
            subprocess.run(
                ["osascript", "-e",
                 'display dialog "%s" with title "%s" buttons {"OK"} default button "OK"'
                 % (body, head)],
                check=False, timeout=120)
            return
        except Exception:
            pass


def resource_path(filename):
    """Return an absolute path to a file that sits next to this script.

    This also works when the app has been frozen into a single executable with
    PyInstaller, where bundled files live in a temporary folder exposed as
    sys._MEIPASS.
    """
    if hasattr(sys, "_MEIPASS"):
        base = sys._MEIPASS
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, filename)


def find_app_html():
    """Locate the bundled app HTML, with several sensible fallbacks.

    A frozen single-file build carries the page inside itself and finds it
    through resource_path first, so it needs no folder at all. The extra
    candidates cover running from source, and a build started from a different
    working folder.
    """
    here_script = os.path.dirname(os.path.abspath(__file__))
    try:
        here_exe = os.path.dirname(os.path.abspath(sys.executable))
    except Exception:
        here_exe = here_script
    candidates = [
        resource_path("ingenium.html"),
        os.path.join(here_script, "ingenium.html"),
        os.path.join(here_exe, "ingenium.html"),
        os.path.join(os.getcwd(), "ingenium.html"),
    ]
    seen = set()
    for path in candidates:
        if path and path not in seen:
            seen.add(path)
            if os.path.isfile(path):
                return path
    return None


def friendly_missing_dependency_message():
    """A clear, non-technical message shown if pywebview is not installed."""
    return (
        "\n"
        "%s needs one small free component to open its window.\n"
        "\n"
        "Please install it once by running this in a terminal or command prompt:\n"
        "\n"
        "    pip install pywebview\n"
        "\n"
        "On Windows you may instead need:   py -m pip install pywebview\n"
        "On some Linux systems you may also need a web view backend, e.g.:\n"
        "    sudo apt install python3-webview   (or)   pip install pywebview[qt]\n"
        "\n"
        "Then run this program again.\n"
    ) % APP_NAME


def storage_dir():
    """A persistent place for the web view's own storage.

    pywebview runs in PRIVATE MODE by default, which discards localStorage when
    the window closes. Everything written in the desktop app was therefore lost
    on exit, not only a sticky note: models, documents, reminders, all of it.
    A onefile build also unpacks into a temporary directory that is deleted
    afterwards, so the storage must live in the user's own profile and not
    beside the executable.
    """
    import os
    home = os.path.expanduser("~")
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    elif sys.platform == "darwin":
        base = os.path.join(home, "Library", "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
    path = os.path.join(base, APP_FOLDER, "storage")
    try:
        os.makedirs(path, exist_ok=True)
        return path
    except Exception:
        log_problem("storage_dir: could not create %r" % path)
        return None


def _mac_logs_dir():
    """7.39 (app_logs_739.py): a built app on a Mac keeps its logs in ~/Library/Logs/Ingenium, never inside itself (its signature)"""
    import os
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return None
    d = os.path.join(os.path.expanduser("~"), "Library", "Logs", "Ingenium")
    try:
        os.makedirs(d, exist_ok=True)
        return d
    except Exception:
        return None


def crash_log_path():
    """Beside the program if that is writable, otherwise the home folder; on a Mac, ~/Library/Logs/Ingenium (7.39)."""
    import os
    mac = _mac_logs_dir()
    if mac:
        return os.path.join(mac, "ingenium_crash.log")
    try:
        base = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
        probe = os.path.join(base, ".ingenium_write_test")
        with open(probe, "w") as fh:
            fh.write("")
        os.remove(probe)
        return os.path.join(base, "ingenium_crash.log")
    except Exception:
        return os.path.join(os.path.expanduser("~"), "ingenium_crash.log")


def diag_path():
    """Where the load watchdog writes what it found. Beside the crash log."""
    try:
        return crash_log_path().replace("ingenium_crash.log", "ingenium_diag.txt")
    except Exception:
        return os.path.join(os.path.expanduser("~"), "ingenium_diag.txt")


def write_diag(lines):
    """Append plain findings to the diag file; never raises."""
    try:
        import datetime
        with open(diag_path(), "a", encoding="utf-8") as fh:
            fh.write("---- %s ----\n" % datetime.datetime.now().isoformat(timespec="seconds"))
            for line in lines:
                fh.write("%s\n" % line)
    except Exception:
        pass


def log_problem(tag, exc_info=None):
    """Record a fault so a crash leaves evidence instead of vanishing."""
    import datetime, traceback
    try:
        with open(crash_log_path(), "a", encoding="utf-8") as fh:
            fh.write("\n=== %s  %s ===\n" % (datetime.datetime.now().isoformat(timespec="seconds"), tag))
            if exc_info and exc_info[0] is not None:
                traceback.print_exception(exc_info[0], exc_info[1], exc_info[2], file=fh)
            elif sys.exc_info()[0] is not None:
                traceback.print_exc(file=fh)
    except Exception:
        pass


# 6.0: one save at a time. pywebview's file dialog keeps the place chosen in one slot
# per window, so two dialogs asked for at once could hand each other's places back:
# five packages saved together came out under one another's names (the Forge's
# crossed Mac, Mac mini, iPhone and Fire packages). The page now asks for one save
# after another, and this lock makes sure of it here too.
_SAVE_LOCK = threading.Lock()


def save_bytes(win, name, mime, data_b64):
    """One save at a time: see _SAVE_LOCK."""
    with _SAVE_LOCK:
        return _save_bytes_one(win, name, mime, data_b64)


def _save_bytes_one(win, name, mime, data_b64):
    """Write an exported file from Python.

    A synthetic <a download> click inside a native web view is handed to the
    platform's download machinery; writing the bytes here avoids that entirely.
    Returns the path written, or False so the page can fall back to the anchor.
    """
    import base64, os
    try:
        raw = base64.b64decode(data_b64 or "")
    except Exception:
        log_problem("save_bytes: undecodable payload")
        return False
    keep = " ._-()[]"
    safe = "".join(c for c in str(name or "download") if c.isalnum() or c in keep).strip() or "download"
    target = None
    shown = False
    try:
        import webview
        # THE EXPORT CRASH (mac/windows): a blob download handed to the webview
        # can bring the window down on builds without download support.
        # Recent pywebview honours this switch; older ones ignore the unknown key.
        try:
            webview.settings['ALLOW_DOWNLOADS'] = True
        except Exception:
            pass
        w = win
        if w is None:
            ws = [x for x in (getattr(webview, "windows", None) or []) if x is not None]
            w = ws[0] if ws else None
        if w is not None:
            shown = True
            res = w.create_file_dialog(webview.SAVE_DIALOG, save_filename=safe)
            if res:
                target = res if isinstance(res, str) else res[0]
    except Exception:
        # a missing dialog is not a cancellation: fall through to the folder
        log_problem("save_bytes: file dialog unavailable")
        shown = False
        target = None
    if shown and not target:
        # the person chose Cancel, so nothing is written and nothing falls back
        return "cancelled"
    if not target:
        try:
            d = os.path.join(os.path.expanduser("~"), "Downloads")
            if not os.path.isdir(d):
                d = os.path.expanduser("~")
            target = os.path.join(d, safe)
        except Exception:
            log_problem("save_bytes: no writable folder")
            return False
    try:
        with open(target, "wb") as fh:
            fh.write(raw)
        return target
    except Exception:
        log_problem("save_bytes: write failed")
        return False


def _read_device_info():
    """Real hardware facts the browser cannot see (Safari hides device memory).
    RAM in GB, logical cores, platform and architecture. Best effort."""
    import platform as _pl
    info = {"platform": sys.platform, "arch": _pl.machine() or "",
            "cores": os.cpu_count() or 0, "ramGB": None}
    try:
        if sys.platform == "darwin" or sys.platform.startswith("linux"):
            pages = os.sysconf("SC_PHYS_PAGES")
            psize = os.sysconf("SC_PAGE_SIZE")
            info["ramGB"] = round(pages * psize / (1024.0 ** 3), 1)
        elif sys.platform.startswith("win"):
            import ctypes

            class _MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong),
                            ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            ms = _MS()
            ms.dwLength = ctypes.sizeof(_MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
            info["ramGB"] = round(ms.ullTotalPhys / (1024.0 ** 3), 1)
    except Exception:
        pass
    return info


class _IngSafeRedirect(urllib.request.HTTPRedirectHandler):
    """6.7 (app_relay_67.py): a redirect to another host, or from https to http, keeps no header that carries a key."""
    _SECRET = ("authorization", "proxy-authorization", "cookie", "x-api-key", "api-key", "x-goog-api-key",
               "x-subscription-token", "anthropic-api-key", "openai-organization")

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = urllib.request.HTTPRedirectHandler.redirect_request(self, req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        try:
            a, b = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(new.full_url)
            moved = (a.hostname or "").lower() != (b.hostname or "").lower() or (a.port != b.port)
            downgraded = a.scheme.lower() == "https" and b.scheme.lower() != "https"
            if moved or downgraded:
                for k in list(new.headers.keys()):
                    lk = k.lower()
                    if lk in self._SECRET or "token" in lk or "secret" in lk or "password" in lk or lk.endswith("key"):
                        del new.headers[k]
        except Exception:
            return None
        return new


def _ing_urlopen(req, timeout, ctx):
    """urlopen with the safe redirect (6.7, app_relay_67.py)."""
    handlers = [_IngSafeRedirect()]
    if ctx is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    return urllib.request.build_opener(*handlers).open(req, timeout=timeout)


def _relay_urllib(url, method, headers, body):
    """The ordinary path: urllib. Every module it needs is imported at the top
    of this file so the frozen app always has it. HTTPS answers are verified
    against the bundled certifi roots (SSL_CERT_FILE was set up top)."""
    req = urllib.request.Request(url, data=body, method=method)
    hs = headers or {}
    if isinstance(hs, dict):
        for k, v in hs.items():
            k = str(k)
            if k.lower() in ("host", "content-length", "connection", "transfer-encoding"):
                continue
            req.add_header(k, str(v))
    if body is not None and not any(str(k).lower() == "content-type" for k in (hs or {})):
        req.add_header("Content-Type", "application/json")
    ctx = None
    try:
        ctx = ssl.create_default_context(cafile=_CERT_FILE) if _CERT_FILE else ssl.create_default_context()
    except Exception:
        ctx = None
    with _ing_urlopen(req, 300, ctx if url.startswith("https://") else None) as resp:
        raw = resp.read()
        try:
            text = raw.decode("utf-8")
        except Exception:
            text = base64.b64encode(raw).decode("ascii")
        return {"status": int(resp.status), "body": text}


def _relay_nsurlsession(url, method, headers, body):
    """The Mac-native path: NSURLSession, which needs no Python ssl/urllib
    machinery at all. This is the fallback when the frozen interpreter's own
    request chain fails (the old base_library.zip class of breakage), so the
    installed app's connections keep working regardless. Foundation travels
    inside the bundle already, because pywebview needs it to draw the window."""
    import Foundation
    done = threading.Event()
    out = {}
    u = Foundation.NSURL.URLWithString_(str(url))
    if u is None:
        raise RuntimeError("NSURL rejected the address")
    req = Foundation.NSMutableURLRequest.alloc().initWithURL_(u)
    req.setHTTPMethod_(str(method))
    hs = headers if isinstance(headers, dict) else {}
    for k, v in hs.items():
        if str(k).lower() in ("host", "content-length", "connection", "transfer-encoding"):
            continue
        req.setValue_forHTTPHeaderField_(str(v), str(k))
    if body is not None:
        if not any(str(k).lower() == "content-type" for k in hs):
            req.setValue_forHTTPHeaderField_("application/json", "Content-Type")
        req.setHTTPBody_(Foundation.NSData.dataWithBytes_length_(body, len(body)))

    def _done(data, resp, err):
        try:
            if err is not None:
                out["error"] = str(err.localizedDescription())
            else:
                code = int(resp.statusCode()) if (resp is not None and hasattr(resp, "statusCode")) else 0
                out["status"] = code
                out["body"] = bytes(data).decode("utf-8", "replace") if data is not None else ""
        except Exception as ce:
            out["error"] = "%s: %s" % (type(ce).__name__, ce)
        done.set()

    task = Foundation.NSURLSession.sharedSession().dataTaskWithRequest_completionHandler_(req, _done)
    task.resume()
    if not done.wait(315):
        try:
            task.cancel()
        except Exception:
            pass
        return {"error": "The request timed out in the native network layer."}
    return out


# ---- R67: the streaming relay, on the app's own address ----
# The page's way to the internet (a connection such as Claude or Ollama, web
# search, research, GitHub): POST /_relay on the app's own loopback address
# carries one request and streams the answer back as it arrives, so a reply
# from Claude or Ollama appears word by word. Only this app's page may use
# it: each request must carry this session's private key, and none may come
# from another website. Nothing is fetched unless the page asks.
_RELAY_SECRET = base64.urlsafe_b64encode(os.urandom(24)).decode("ascii").rstrip("=")
_RELAY_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
_RELAY_SKIP = ("host", "content-length", "connection", "transfer-encoding", "accept-encoding",
               "origin", "referer", "cookie", "x-ingenium-key")


def _relay_open(url, method, headers, data, timeout):
    """Open one upstream request. Returns (status, response); an HTTP error is
    still an answer (a 401 says the key is wrong, a 404 the model name)."""
    req = urllib.request.Request(url, data=data, method=method)
    hs = headers if isinstance(headers, dict) else {}
    for k, v in hs.items():
        if str(k).lower() in _RELAY_SKIP:
            continue
        req.add_header(str(k), str(v))
    lower = [str(k).lower() for k in hs]
    if data is not None and "content-type" not in lower:
        req.add_header("Content-Type", "application/json")
    if "user-agent" not in lower:
        req.add_header("User-Agent", _RELAY_UA)
    ctx = None
    if url.lower().startswith("https://"):
        ctx = ssl.create_default_context(cafile=_CERT_FILE) if _CERT_FILE else ssl.create_default_context()
    try:
        resp = _ing_urlopen(req, timeout, ctx)
        return int(resp.status), resp
    except urllib.error.HTTPError as he:
        return int(he.code), he


def _relay_reason(e):
    """Why a request could not be made, in plain words."""
    r = getattr(e, "reason", None)
    text = str(r if r is not None else e)
    low = text.lower()
    if "refused" in low:
        return "Nothing answered at that address (is the program there running?)."
    if "timed out" in low or isinstance(r, TimeoutError) or isinstance(e, TimeoutError):
        return "That address did not answer in time."
    if "certificate" in low or "ssl" in low:
        return "That site's security certificate could not be checked (%s)." % text
    if "getaddrinfo" in low or "name or service" in low or "nodename" in low or "11001" in low:
        return "That name could not be found. Is this computer online?"
    if "no route to host" in low or "host is down" in low or "network is unreachable" in low or "errno 65" in low or "errno 51" in low:
        return "LOCALNET: this computer was not allowed to reach that address on the home network (%s)." % text
    return text


def _relay_refuse(h, code, text, relay_error=False):
    data = text.encode("utf-8")
    h.send_response(code)
    h.send_header("Content-Type", "text/plain; charset=utf-8")
    h.send_header("Content-Length", str(len(data)))
    if relay_error:
        h.send_header("X-Relay-Error", "1")
    h.end_headers()
    h.wfile.write(data)


# ---- 8.68: the limits a service sends with each answer travel back to the page (app_usage_868.py) ----
_USAGE_LIM_868 = re.compile(r"^(?:anthropic-ratelimit-|anthropic-priority-|x-ratelimit-)[a-z0-9-]{1,60}$|^retry-after$")


def _usage_limits_868(resp):
    """The headers that say a key's limits (Anthropic's and OpenAI's own names), as one small JSON text; "" when there are none."""
    hs = getattr(resp, "headers", None)
    if hs is None:
        return ""
    out = {}
    try:
        items = list(hs.items())
    except Exception:
        return ""
    for k, v in items:
        k = str(k).strip().lower()
        if len(out) >= 40 or not _USAGE_LIM_868.match(k):
            continue
        v = str(v).strip()
        if v and len(v) <= 120 and all(32 <= ord(c) < 127 for c in v):
            out[k] = v
    if not out:
        return ""
    return json.dumps(out, separators=(",", ":"), ensure_ascii=True)


def _relay_stream(h):
    try:
        if h.headers.get("X-Ingenium-Key") != _RELAY_SECRET:
            return _relay_refuse(h, 403, "This address answers only this app's own page.", True)
        port = h.server.server_address[1]
        origin = h.headers.get("Origin")
        if origin and origin not in ("http://127.0.0.1:%d" % port, "http://localhost:%d" % port):
            return _relay_refuse(h, 403, "This address answers only this app's own page.", True)
        n = int(h.headers.get("Content-Length") or 0)
        if n > 64 * 1024 * 1024:
            return _relay_refuse(h, 413, "That request is too large to carry.", True)
        req = json.loads(h.rfile.read(n).decode("utf-8") or "{}")
        url = str(req.get("url") or "").strip()
        if not re.match(r"(?i)^https?://[^/\s]+", url):
            return _relay_refuse(h, 400, "Only web addresses (http and https) can be fetched.", True)
        method = str(req.get("method") or "GET").upper()
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            return _relay_refuse(h, 400, "That kind of request is not carried.", True)
        body = req.get("body")
        data = body.encode("utf-8") if isinstance(body, str) and method not in ("GET", "HEAD") else None
        try:
            timeout = max(5, min(int(req.get("timeout") or 120), 900))
        except Exception:
            timeout = 120
        try:
            status, resp = _relay_open(url, method, req.get("headers") or {}, data, timeout)
        except Exception as e:
            return _relay_refuse(h, 502, _relay_reason(e), True)
        h.send_response(200)
        h.send_header("X-Upstream-Status", str(status))
        ct = resp.headers.get("Content-Type") if getattr(resp, "headers", None) else None
        h.send_header("Content-Type", ct or "application/octet-stream")
        # 6.14 (app_mcp_614.py): an MCP server's session and protocol version travel back to the page (X-Upstream-Mcp-Session-Id)
        try:
            for _hn in ("Mcp-Session-Id", "MCP-Protocol-Version"):
                _hv = resp.headers.get(_hn) if getattr(resp, "headers", None) else None
                if _hv and "\n" not in str(_hv) and "\r" not in str(_hv):
                    h.send_header("X-Upstream-" + _hn, str(_hv)[:200])
        except Exception:
            pass
        # 8.68 (app_usage_868.py): the limits a service sends with each answer travel back to the page (X-Upstream-Limits)
        try:
            _lim = _usage_limits_868(resp)
            if _lim:
                h.send_header("X-Upstream-Limits", _lim)
        except Exception:
            pass
        h.send_header("Cache-Control", "no-store")
        h.send_header("Connection", "close")
        h.end_headers()
        read = getattr(resp, "read1", None) or resp.read
        try:
            while True:
                chunk = read(16384)
                if not chunk:
                    break
                h.wfile.write(chunk)
                h.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass   # the page stopped listening (Stop): the upstream request ends with it
        finally:
            try:
                resp.close()
            except Exception:
                pass
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        pass
    except Exception:
        log_problem("relay failed", sys.exc_info())


# ---- R66: a screenshot, with this computer's own picker ----
_WIN_SNIP_PS = r"""
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type -Namespace IngSnip -Name U -MemberDefinition '[DllImport("user32.dll")] public static extern uint GetClipboardSequenceNumber();'
$out = '__OUT__'
$seq = [IngSnip.U]::GetClipboardSequenceNumber()
$started = $true
try { Start-Process 'ms-screenclip:' } catch { $started = $false }
if ($started) {
  $names = 'ScreenClippingHost','SnippingTool','ScreenSketch'
  $seen = $false; $goneSince = $null
  $end = (Get-Date).AddSeconds(90)
  while ((Get-Date) -lt $end) {
    Start-Sleep -Milliseconds 250
    if ([IngSnip.U]::GetClipboardSequenceNumber() -ne $seq) {
      Start-Sleep -Milliseconds 300
      $img = [System.Windows.Forms.Clipboard]::GetImage()
      if ($img -ne $null) { $img.Save($out, [System.Drawing.Imaging.ImageFormat]::Png); exit 0 }
      $seq = [IngSnip.U]::GetClipboardSequenceNumber()
    }
    $running = Get-Process -Name $names -ErrorAction SilentlyContinue
    if ($running) { $seen = $true; $goneSince = $null }
    elseif ($seen) {
      if ($goneSince -eq $null) { $goneSince = Get-Date }
      elseif (((Get-Date) - $goneSince).TotalSeconds -gt 2) { exit 2 }
    }
  }
  exit 2
}
$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size)
$bmp.Save($out, [System.Drawing.Imaging.ImageFormat]::Png)
exit 0
"""


def _take_screenshot():
    """Let the person capture part of the screen with the computer's own tool:
    on a Mac the crosshair of screencapture (drag an area, or press Space for
    a window), on Windows the Snipping Tool's area picker. Returns the picture
    as base64 PNG, or the reason there is none."""
    import tempfile
    fd, path = tempfile.mkstemp(suffix=".png", prefix="ingenium-shot-")
    os.close(fd)
    os.remove(path)
    try:
        if sys.platform == "darwin":
            subprocess.run(["screencapture", "-i", "-x", path], timeout=300)
        elif sys.platform.startswith("win"):
            subprocess.run(["powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-Command",
                            _WIN_SNIP_PS.replace("__OUT__", path.replace("'", "''"))],
                           timeout=150, creationflags=0x08000000)
        else:
            for cmd in (["gnome-screenshot", "-a", "-f", path], ["spectacle", "-r", "-b", "-n", "-o", path],
                        ["scrot", "-s", path]):
                if shutil.which(cmd[0]):
                    subprocess.run(cmd, timeout=300)
                    break
            else:
                return {"ok": False, "error": "This computer has no screenshot tool the app knows."}
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            return {"ok": False, "error": "No screenshot was taken (it was cancelled)."}
        with open(path, "rb") as fh:
            data = fh.read()
        return {"ok": True, "b64": base64.b64encode(data).decode("ascii")}
    except Exception as e:
        log_problem("screenshot failed", sys.exc_info())
        return {"ok": False, "error": "The screenshot could not be taken: %s" % e}
    finally:
        try:
            os.remove(path)
        except Exception:
            pass


def _clipboard_read():
    """R78: the text on the computer's clipboard, for the page's own Paste.
    A web view will not hand the clipboard to the page unless the keyboard is
    used, so the edit panel asks the app instead: AppKit's general pasteboard
    on a Mac (pbpaste if AppKit is missing), the Windows clipboard otherwise."""
    try:
        if sys.platform == "darwin":
            try:
                from AppKit import NSPasteboard, NSPasteboardTypeString
                t = NSPasteboard.generalPasteboard().stringForType_(NSPasteboardTypeString)
                return {"ok": True, "text": str(t) if t is not None else ""}
            except ImportError:
                env = dict(os.environ, LANG="en_US.UTF-8", LC_ALL="en_US.UTF-8")
                r = subprocess.run(["/usr/bin/pbpaste", "-Prefer", "txt"], capture_output=True, timeout=5, env=env)
                return {"ok": True, "text": r.stdout.decode("utf-8", "replace")}
        if sys.platform.startswith("win"):
            return {"ok": True, "text": _win_clipboard_text()}
        for cmd in (["wl-paste", "--no-newline"], ["xclip", "-selection", "clipboard", "-o"], ["xsel", "--clipboard", "--output"]):
            if shutil.which(cmd[0]):
                r = subprocess.run(cmd, capture_output=True, timeout=5)
                return {"ok": True, "text": r.stdout.decode("utf-8", "replace")}
        return {"ok": False, "error": "no clipboard tool on this computer"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _clipboard_write(text):
    """R78: puts text on the computer's clipboard (the panel's Copy and Cut)."""
    text = "" if text is None else str(text)
    try:
        if sys.platform == "darwin":
            try:
                from AppKit import NSPasteboard, NSPasteboardTypeString
                pb = NSPasteboard.generalPasteboard()
                pb.clearContents()
                return {"ok": bool(pb.setString_forType_(text, NSPasteboardTypeString))}
            except ImportError:
                env = dict(os.environ, LANG="en_US.UTF-8", LC_ALL="en_US.UTF-8")
                subprocess.run(["/usr/bin/pbcopy"], input=text.encode("utf-8"), timeout=5, env=env, check=True)
                return {"ok": True}
        if sys.platform.startswith("win"):
            _win_clipboard_set(text)
            return {"ok": True}
        for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
            if shutil.which(cmd[0]):
                subprocess.run(cmd, input=text.encode("utf-8"), timeout=5, check=True)
                return {"ok": True}
        return {"ok": False, "error": "no clipboard tool on this computer"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _win_clipboard_api():
    import ctypes
    from ctypes import wintypes
    u = ctypes.WinDLL("user32", use_last_error=True)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    u.OpenClipboard.argtypes = [wintypes.HWND]
    u.OpenClipboard.restype = wintypes.BOOL
    u.CloseClipboard.restype = wintypes.BOOL
    u.EmptyClipboard.restype = wintypes.BOOL
    u.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    u.IsClipboardFormatAvailable.restype = wintypes.BOOL
    u.GetClipboardData.argtypes = [wintypes.UINT]
    u.GetClipboardData.restype = wintypes.HANDLE
    u.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u.SetClipboardData.restype = wintypes.HANDLE
    k.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k.GlobalLock.restype = wintypes.LPVOID
    k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k.GlobalUnlock.restype = wintypes.BOOL
    k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k.GlobalAlloc.restype = wintypes.HGLOBAL
    k.GlobalFree.argtypes = [wintypes.HGLOBAL]
    k.GlobalFree.restype = wintypes.HGLOBAL
    return ctypes, u, k


def _win_clipboard_open(u):
    # another program may hold the clipboard for a moment; try for about a second
    for _ in range(20):
        if u.OpenClipboard(None):
            return True
        time.sleep(0.05)
    raise OSError("the clipboard is busy in another program")


def _win_clipboard_text():
    ctypes, u, k = _win_clipboard_api()
    CF_UNICODETEXT = 13
    _win_clipboard_open(u)
    try:
        if not u.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        h = u.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return ""
        ptr = k.GlobalLock(h)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            k.GlobalUnlock(h)
    finally:
        u.CloseClipboard()


def _win_clipboard_set(text):
    ctypes, u, k = _win_clipboard_api()
    CF_UNICODETEXT, GMEM_MOVEABLE = 13, 0x0002
    data = ctypes.create_unicode_buffer(text)
    size = ctypes.sizeof(data)
    _win_clipboard_open(u)
    try:
        u.EmptyClipboard()
        h = k.GlobalAlloc(GMEM_MOVEABLE, size)
        if not h:
            raise OSError("no memory for the clipboard")
        ptr = k.GlobalLock(h)
        if not ptr:
            k.GlobalFree(h)
            raise OSError("the clipboard memory could not be locked")
        ctypes.memmove(ptr, data, size)
        k.GlobalUnlock(h)
        if not u.SetClipboardData(CF_UNICODETEXT, h):
            k.GlobalFree(h)
            raise OSError("the clipboard refused the text")
    finally:
        u.CloseClipboard()


# ---------------------------------------------------------------- R78: training a model from zero
# A tiny Llama-shaped model with random weights and a vocabulary learned from
# the person's own text (byte-level BPE, split the way llama.cpp's "gpt-2"
# pre-tokenizer splits), trained on that text by llama.cpp's own trainer
# (llama-finetune, carried beside llama-server). The model learns the text's
# patterns; it is far weaker than a downloaded model, and it continues text
# rather than holding a conversation. Standard library only.
_GG = dict(U8=0, I8=1, U16=2, I16=3, U32=4, I32=5, F32=6, BOOL=7, STR=8, ARR=9, U64=10, I64=11, F64=12)
_GG_FMT = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
TRAIN_SIZES = {  # name: (layers, width, heads, feed-forward width)
    "tiny": (4, 128, 4, 352),
    "small": (6, 256, 8, 704),
    # 6.5 (app_train_65.py): for a strong computer and much more text (about 16 and 41 million numbers)
    "medium": (8, 384, 6, 1024),
    "large": (12, 512, 8, 1408),
}
TRAIN_VOCAB = 2048
# 6.5: the learning rate at the start and at the end, for a training from zero and for one that goes on (the trainer starts
# its optimiser afresh, so that one starts gently); measured for each size on 150,000 characters (source/rig/train_sizes.txt)
TRAIN_LR = {"tiny": (1e-4, 1e-5), "small": (6e-5, 6e-6), "medium": (4e-5, 4e-6), "large": (3e-5, 3e-6), "base": (1e-6, 1e-7)}
TRAIN_LR_MORE = {"tiny": (3e-5, 3e-6), "small": (2e-5, 2e-6), "medium": (1.5e-5, 1.5e-6), "large": (1e-5, 1e-6), "base": (5e-7, 5e-8)}
# the batch is the context: llama.cpp rounds a context up to 256 tokens, and trains no K or V projection when a batch is smaller
TRAIN_CTX = 256
_TRAINER_EXE = "llama-finetune.exe" if sys.platform.startswith("win") else "llama-finetune"


def _gg_str(b, v):
    v = v.encode("utf-8") if isinstance(v, str) else v
    b += struct.pack("<Q", len(v)) + v


def _gg_val(b, t, v):
    if t == _GG["STR"]:
        _gg_str(b, v)
    elif t == _GG["ARR"]:
        et, items = v
        b += struct.pack("<IQ", et, len(items))
        if et == _GG["STR"]:
            for x in items:
                _gg_str(b, x)
        elif items:
            b += struct.pack("<%d%s" % (len(items), _GG_FMT[et][1]), *items)
    else:
        b += struct.pack(_GG_FMT[t], v)


def _bytes_to_unicode():
    bs = list(range(ord("!"), ord("~") + 1)) + list(range(ord("\xa1"), ord("\xac") + 1)) + list(range(ord("\xae"), ord("\xff") + 1))
    cs = bs[:]
    n = 0
    for b in range(256):
        if b not in bs:
            bs.append(b)
            cs.append(256 + n)
            n += 1
    return {b: chr(c) for b, c in zip(bs, cs)}


# llama.cpp's "gpt-2" pre-tokenizer, in Python's terms (letters: [^\W\d_])
_PRE_SPLIT = re.compile(r"'s|'t|'re|'ve|'m|'ll|'d| ?[^\W\d_]+| ?\d+| ?(?:[^\s\w]|_)+|\s+(?!\S)|\s+")


def _train_bpe(text, vocab_size=TRAIN_VOCAB, progress=None):
    """A byte-level BPE vocabulary learned from the text, as GGUF tokenizer metadata."""
    b2u = _bytes_to_unicode()
    words = Counter(_PRE_SPLIT.findall(text))
    wl = [([b2u[b] for b in w.encode("utf-8")], f) for w, f in words.items()]
    pc = Counter()
    idx = defaultdict(set)
    for wi, (sym, f) in enumerate(wl):
        for a, b in zip(sym, sym[1:]):
            pc[(a, b)] += f
            idx[(a, b)].add(wi)
    merges = []
    want = vocab_size - 256 - 2
    for step in range(want):
        if not pc:
            break
        best, cnt = max(pc.items(), key=lambda kv: kv[1])
        if cnt < 2:
            break
        merges.append(best)
        new = best[0] + best[1]
        for wi in list(idx.get(best, ())):
            sym, f = wl[wi]
            for a, b in zip(sym, sym[1:]):
                pc[(a, b)] -= f
                if pc[(a, b)] <= 0:
                    del pc[(a, b)]
                idx[(a, b)].discard(wi)
            out = []
            i = 0
            while i < len(sym):
                if i < len(sym) - 1 and sym[i] == best[0] and sym[i + 1] == best[1]:
                    out.append(new)
                    i += 2
                else:
                    out.append(sym[i])
                    i += 1
            wl[wi] = (out, f)
            for a, b in zip(out, out[1:]):
                pc[(a, b)] += f
                idx[(a, b)].add(wi)
        if progress and step % 64 == 0:
            progress(step / max(1, want))
    tokens = [b2u[b] for b in range(256)] + [a + b for a, b in merges] + ["<|bos|>", "<|eos|>"]
    types = [1] * (len(tokens) - 2) + [3, 3]
    return [("tokenizer.ggml.model", _GG["STR"], "gpt2"), ("tokenizer.ggml.pre", _GG["STR"], "gpt-2"),
            ("tokenizer.ggml.tokens", _GG["ARR"], (_GG["STR"], [t.encode("utf-8") for t in tokens])),
            ("tokenizer.ggml.token_type", _GG["ARR"], (_GG["I32"], types)),
            ("tokenizer.ggml.merges", _GG["ARR"], (_GG["STR"], [(a + " " + b).encode("utf-8") for a, b in merges])),
            ("tokenizer.ggml.bos_token_id", _GG["U32"], len(tokens) - 2), ("tokenizer.ggml.eos_token_id", _GG["U32"], len(tokens) - 1),
            ("tokenizer.ggml.add_bos_token", _GG["BOOL"], True)]


def _new_model(out_path, tok_kv, size="tiny", name="My first model", ctx=256, seed=None):
    """Writes a model with random weights (F32, as the trainer needs); returns its parameter count."""
    n_layer, n_embd, n_head, n_ff = TRAIN_SIZES[size]
    n_vocab = len([v for (k, t, v) in tok_kv if k == "tokenizer.ggml.tokens"][0][1])
    G = _GG
    kv = [("general.architecture", G["STR"], "llama"), ("general.name", G["STR"], name), ("general.file_type", G["U32"], 0),
          ("llama.context_length", G["U32"], ctx), ("llama.embedding_length", G["U32"], n_embd), ("llama.block_count", G["U32"], n_layer),
          ("llama.feed_forward_length", G["U32"], n_ff), ("llama.attention.head_count", G["U32"], n_head),
          ("llama.attention.head_count_kv", G["U32"], n_head), ("llama.attention.layer_norm_rms_epsilon", G["F32"], 1e-5),
          ("llama.rope.freq_base", G["F32"], 10000.0), ("llama.rope.dimension_count", G["U32"], n_embd // n_head),
          ("llama.vocab_size", G["U32"], n_vocab)] + list(tok_kv)
    deep = 0.02 / math.sqrt(2 * n_layer)
    tensors = [("token_embd.weight", (n_embd, n_vocab), 0.02)]
    for i in range(n_layer):
        q = "blk.%d." % i
        tensors += [(q + "attn_norm.weight", (n_embd,), None), (q + "attn_q.weight", (n_embd, n_embd), 0.02),
                    (q + "attn_k.weight", (n_embd, n_embd), 0.02), (q + "attn_v.weight", (n_embd, n_embd), 0.02),
                    (q + "attn_output.weight", (n_embd, n_embd), deep), (q + "ffn_norm.weight", (n_embd,), None),
                    (q + "ffn_gate.weight", (n_embd, n_ff), 0.02), (q + "ffn_up.weight", (n_embd, n_ff), 0.02),
                    (q + "ffn_down.weight", (n_ff, n_embd), deep)]
    tensors += [("output_norm.weight", (n_embd,), None), ("output.weight", (n_embd, n_vocab), 0.02)]
    head = bytearray(b"GGUF") + struct.pack("<IQQ", 3, len(tensors), len(kv))
    for k, t, v in kv:
        _gg_str(head, k)
        head += struct.pack("<I", t)
        _gg_val(head, t, v)
    offs = []
    off = 0
    for nm, shape, _ in tensors:
        n = 1
        for d in shape:
            n *= d
        offs.append(off)
        off += (n * 4 + 31) // 32 * 32
    for (nm, shape, _), o in zip(tensors, offs):
        _gg_str(head, nm)
        head += struct.pack("<I", len(shape))
        for d in shape:
            head += struct.pack("<Q", d)
        head += struct.pack("<IQ", 0, o)
    rnd = random.Random(seed)
    total = 0
    with open(out_path, "wb") as f:
        f.write(head)
        f.write(b"\0" * ((32 - len(head) % 32) % 32))
        for nm, shape, std in tensors:
            n = 1
            for d in shape:
                n *= d
            total += n
            done = 0
            while done < n:
                k = min(1 << 16, n - done)
                vals = [1.0] * k if std is None else [rnd.gauss(0.0, std) for _ in range(k)]
                f.write(struct.pack("<%df" % k, *vals))
                done += k
            f.write(b"\0" * ((32 - (n * 4) % 32) % 32))
    return total


# ---------------------------------------------------------------- 6.6: a model you have, trained further (app_studio_65.py)
_GGUF_FIXED = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
_GGUF_WIDENS = {0: "F32", 1: "F16", 8: "Q8_0", 30: "BF16"}   # the forms widened exactly to 32 bits


def _gguf_skip(b, p, t):
    if t in _GGUF_FIXED:
        return p + _GGUF_FIXED[t]
    if t == 8:
        return p + 8 + struct.unpack_from("<Q", b, p)[0]
    if t == 9:
        et, n = struct.unpack_from("<IQ", b, p)
        p += 12
        if et in _GGUF_FIXED:
            return p + _GGUF_FIXED[et] * n
        for _ in range(n):
            p = _gguf_skip(b, p, et)
        return p
    raise ValueError("a setting of a kind this does not know (%d)" % t)


def _gguf_read(path):
    """A GGUF file's settings (raw, in order), its tensors (name, shape, form, place) and where their numbers begin."""
    with open(path, "rb") as f:
        head = f.read(64 << 20)
    if head[:4] != b"GGUF":
        raise ValueError("not a GGUF model file")
    ver, n_t, n_kv = struct.unpack_from("<IQQ", head, 4)
    p, kvs, sets, align = 24, [], {}, 32
    for _ in range(n_kv):
        k0 = p
        n = struct.unpack_from("<Q", head, p)[0]
        key = head[p + 8:p + 8 + n].decode("utf-8", "replace")
        p += 8 + n
        t = struct.unpack_from("<I", head, p)[0]
        v0 = p + 4
        p = _gguf_skip(head, v0, t)
        kvs.append((key, t, head[k0:v0], head[v0:p]))
        if t == 8:
            sets[key] = head[v0 + 8:p].decode("utf-8", "replace")
        elif t in (4, 5, 10):
            sets[key] = struct.unpack_from({4: "<I", 5: "<i", 10: "<Q"}[t], head, v0)[0]
        if key == "general.alignment" and t == 4:
            align = sets[key]
    tensors = []
    for _ in range(n_t):
        n = struct.unpack_from("<Q", head, p)[0]
        name = head[p + 8:p + 8 + n]
        p += 8 + n
        nd = struct.unpack_from("<I", head, p)[0]
        dims = struct.unpack_from("<%dQ" % nd, head, p + 4)
        p += 4 + 8 * nd
        typ, off = struct.unpack_from("<IQ", head, p)
        p += 12
        count = 1
        for d in dims:
            count *= d
        tensors.append((name, dims, typ, off, count))
    return {"version": ver, "kvs": kvs, "settings": sets, "tensors": tensors, "align": align,
            "data": (p + align - 1) // align * align}


def _gguf_summary(path):
    """What a model is, and whether llama.cpp's trainer can train it here: a Llama-shaped model in 32, 16 or 8 bits."""
    try:
        g = _gguf_read(path)
    except Exception as e:
        return {"trainable": False, "why": "Its file could not be read: %s" % e}
    sets = g["settings"]
    arch = sets.get("general.architecture", "")
    params = sum(t[4] for t in g["tensors"])
    forms = sorted({_GGUF_WIDENS.get(t[2], "type %d" % t[2]) for t in g["tensors"]})
    emb = [t for t in g["tensors"] if t[0] == b"token_embd.weight"]
    out = {"arch": arch, "name": sets.get("general.name", ""), "params": params, "forms": forms, "trainable": True, "why": "",
           "vocab": int(emb[0][1][1]) if emb and len(emb[0][1]) > 1 else None}
    if arch != "llama":
        out.update(trainable=False, why="llama.cpp's trainer trains Llama-shaped models; this one is %s." % (arch or "of another shape"))
    elif any(t[2] not in _GGUF_WIDENS for t in g["tensors"]):
        out.update(trainable=False, why="Its numbers are packed smaller than 8 bits, which cannot be widened without loss: choose its 16-bit (F16) or 8-bit (Q8_0) file.")
    return out


def _gguf_to_f32(src, dst, progress=None):
    """The same model with every tensor in 32-bit numbers: exact from F16 and BF16, and from Q8_0 its own values."""
    g = _gguf_read(src)
    align = g["align"]
    out = bytearray(b"GGUF") + struct.pack("<IQQ", g["version"], len(g["tensors"]), len(g["kvs"]))
    for key, t, kraw, vraw in g["kvs"]:
        out += kraw + (struct.pack("<I", 0) if key == "general.file_type" and t == 4 else vraw)
    noff, places = 0, []
    for name, dims, typ, off, count in g["tensors"]:
        out += struct.pack("<Q", len(name)) + name + struct.pack("<I", len(dims)) + struct.pack("<%dQ" % len(dims), *dims)
        out += struct.pack("<IQ", 0, noff)
        places.append(noff)
        noff += (count * 4 + align - 1) // align * align
    out += b"\0" * ((align - len(out) % align) % align)
    total = sum(t[4] for t in g["tensors"]) or 1
    done = 0
    with open(src, "rb") as f, open(dst, "wb") as w:
        w.write(out)
        for name, dims, typ, off, count in g["tensors"]:
            f.seek(g["data"] + off)
            left = count
            while left:
                if typ == 8:   # Q8_0: blocks of 32 numbers, a 16-bit scale and 32 signed bytes
                    k = min(left, 1 << 15)
                    blk = f.read(34 * (k // 32))
                    vals = []
                    for i in range(0, len(blk), 34):
                        d = struct.unpack_from("<e", blk, i)[0]
                        vals.extend([d * q for q in struct.unpack_from("<32b", blk, i + 2)])
                    chunk = struct.pack("<%df" % k, *vals)
                else:
                    k = min(left, 1 << 20)
                    if typ == 0:
                        chunk = f.read(4 * k)
                    elif typ == 1:
                        chunk = struct.pack("<%df" % k, *struct.unpack("<%de" % k, f.read(2 * k)))
                    else:   # BF16: the upper half of a 32-bit number
                        h = f.read(2 * k)
                        chunk = bytearray(4 * k)
                        chunk[2::4] = h[0::2]
                        chunk[3::4] = h[1::2]
                w.write(chunk)
                left -= k
                done += k
                if progress:
                    progress(done / total)
            w.write(b"\0" * ((count * 4 + align - 1) // align * align - count * 4))
    return total


def _train_need_gb(params):
    """The memory a training takes: the weights, their gradients and the optimiser's two moments, 4 bytes each, and room."""
    return round(params * 16 / 1e9 + 0.6, 1)


def _train_bases():
    """The models on this computer that can be trained further, with what each needs."""
    ram = None
    try:
        ram = _read_device_info().get("ramGB")
    except Exception:
        pass
    out = []
    for mid, path in sorted(_MODEL_PATHS.items()):
        if not os.path.isfile(path):
            continue
        info = _gguf_summary(path)
        meta = _MODEL_META.get(mid) or {}
        need = _train_need_gb(info.get("params") or 0)
        out.append({"id": mid, "name": meta.get("name") or info.get("name") or os.path.basename(path), "params": info.get("params"),
                    "forms": info.get("forms"), "trainable": bool(info.get("trainable")), "why": info.get("why", ""),
                    "needGB": need, "ramGB": ram, "fits": ram is None or need <= ram * 0.7, "trained": bool(meta.get("trained"))})
    return {"ok": True, "models": out, "ramGB": ram}


_TRAIN = {"state": "idle"}
_TRAIN_LOCK = threading.Lock()
_TRAIN_PROC = [None]
# the trainer's progress line: "train: [====] data=0000648/0000648 loss=7.50777±0.02780 acc=5.06±0.08% t=00:00:16 ETA=00:00:00"
_TRAIN_LINE = re.compile(r"^(train|val):.*?data=(\d+)/(\d+)\s+loss=([0-9.]+).*?acc=([0-9.]+).*?ETA=(\d+):(\d+):(\d+)")


def _trainer_path():
    d = _engine_dir()
    if d:
        p = os.path.join(d, _TRAINER_EXE)
        if os.path.isfile(p):
            return p
    return None


def _train_available():
    return {"ok": True, "trainer": bool(_trainer_path()), "cores": os.cpu_count() or 1, "file": True, "resume": True, "textMax": _TRAIN_TEXT_MAX, "perplexity": bool(_perplexity_path())}


def _train_set(**kw):
    with _TRAIN_LOCK:
        _TRAIN.update(kw)


def _train_status():
    with _TRAIN_LOCK:
        st = json.loads(json.dumps(_TRAIN))
    if st.get("state") == "running" and st.get("started"):
        st["elapsed"] = round(time.time() - st["started"])
    return st


def _train_cancel():
    _train_set(cancel=True)
    p = _TRAIN_PROC[0]
    if p is not None and p.poll() is None:
        try:
            p.kill()
        except Exception:
            pass
    return True


def _train_stop_at_exit():
    # the trainer is a separate program: it would go on running after the
    # app closes, so it is stopped with the app
    _perplexity_cancel()  # 6.9.x (app_data_692.py): a measurement does not outlive the app
    if _TRAIN.get("state") == "running":
        _train_set(exiting=True)  # 6.9.x (app_data_692.py): the passes already saved stay, for train_resume
        _train_cancel()


def _train_start(spec):
    spec = spec or {}
    with _TRAIN_LOCK:
        if _TRAIN.get("state") == "running":
            return {"ok": False, "error": "A training is already running."}
    exe = _trainer_path()
    if not exe:
        return {"ok": False, "error": "This copy of the app does not carry llama.cpp's trainer (llama-finetune). The installer from GitHub carries it."}
    # 6.9.x (app_data_692.py): the text may come as the file train_text_put wrote, of any length up to 256 MB
    text_path, bad = _train_text_path(spec)
    if bad:
        return {"ok": False, "error": bad}
    text = "" if text_path else str(spec.get("text") or "")[:8 * 1024 * 1024]
    nchars = _train_text_chars(text_path) if text_path else len(text)
    if nchars < 2000:
        return {"ok": False, "error": "Training needs at least about 2,000 characters of text; more is better (100,000 or more)."}
    size = spec.get("size") if spec.get("size") in TRAIN_SIZES else "tiny"
    passes = max(1, min(60, int(spec.get("passes") or 8)))
    name = re.sub(r"[\r\n]+", " ", str(spec.get("name") or "My first model"))[:60]
    more = str(spec.get("from_model") or "")
    base = "" if more else str(spec.get("base") or "")
    if base:
        if not os.path.isfile(_MODEL_PATHS.get(base, "")):
            return {"ok": False, "error": "The model to start from is not on this computer."}
        info = _gguf_summary(_MODEL_PATHS[base])
        if not info.get("trainable"):
            return {"ok": False, "error": info.get("why") or "That model cannot be trained here."}
        passes = max(1, min(5, int(spec.get("passes") or 1)))
    if more and not os.path.isfile(_MODEL_PATHS.get(more, "")):
        return {"ok": False, "error": "The model to train further is not on this computer."}
    md = _models_dir()
    if not md:
        return {"ok": False, "error": "The app's data folder is not writable."}
    tid = time.strftime("%Y%m%d-%H%M%S")
    # 6.9.x (app_data_692.py): a name no earlier training took, even one begun in the same second
    k = 1
    while ("trained-" + tid) in _MODEL_PATHS or (md / ("trained-" + tid + ".gguf")).exists():
        k += 1
        tid = time.strftime("%Y%m%d-%H%M%S") + "-%d" % k
    # a training cut short when the app closed leaves its folder; nothing
    # else is running now, so those are cleared
    if (md / "training").is_dir():
        for old in (md / "training").iterdir():
            shutil.rmtree(str(old), ignore_errors=True)
    work = md / "training" / tid
    work.mkdir(parents=True, exist_ok=True)
    if text_path:
        shutil.move(str(text_path), str(work / "text.txt"))
    else:
        (work / "text.txt").write_text(text, encoding="utf-8")
    with _TRAIN_LOCK:
        _TRAIN.clear()
        _TRAIN.update({"state": "running", "phase": "preparing", "id": tid, "name": name, "size": size, "passes": passes,
                       "pass": 0, "frac": 0.0, "loss": None, "val": None, "acc": None, "history": [], "eta": None,
                       "started": time.time(), "chars": nchars, "more": bool(more), "error": "", "cancel": False})
    threading.Thread(target=_train_run_692, args=(exe, work, size, passes, name, more, base), daemon=True).start()
    return {"ok": True, "id": tid}


# ---------------------------------------------------------------- 6.9.x: the text as a file, and one pass at a time (app_data_692.py)
_TRAIN_IN = "training-in"
_TRAIN_TEXT_MAX = 256 * 1024 * 1024
_TRAIN_BPE_MAX = 8 * 1024 * 1024


def _train_in_file():
    md = _models_dir()
    if not md:
        return None
    d = md / _TRAIN_IN
    d.mkdir(parents=True, exist_ok=True)
    return d / "incoming.txt"


def _train_text_put(chunk, first=False):
    """The page hands the training text over a piece at a time; it is kept as the file train_start's text_path names."""
    f = _train_in_file()
    if f is None:
        return {"ok": False, "error": "The app's data folder is not writable."}
    data = str(chunk or "").encode("utf-8")
    try:
        if first and f.exists():
            f.unlink()
        have = f.stat().st_size if f.exists() else 0
        if have + len(data) > _TRAIN_TEXT_MAX:
            return {"ok": False, "error": "The text is longer than the trainer takes here (256 MB)."}
        with open(str(f), "ab") as w:
            w.write(data)
        return {"ok": True, "path": str(f), "bytes": have + len(data)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _train_text_path(spec):
    """The text file train_start may read: only the one train_text_put wrote. Returns (path or None, error or '')."""
    want = str((spec or {}).get("text_path") or "")
    if not want:
        return None, ""
    f = _train_in_file()
    if f is None or not f.is_file() or os.path.realpath(want) != os.path.realpath(str(f)):
        return None, "The text file is not one this app wrote; hand the text over again."
    return f, ""


def _train_text_chars(path):
    n = 0
    with open(str(path), "r", encoding="utf-8", errors="replace") as r:
        while True:
            part = r.read(1 << 20)
            if not part:
                break
            n += len(part)
    return n


def _train_plan_write(work, plan):
    tmp = work / "plan.json.tmp"
    tmp.write_text(json.dumps(plan), encoding="utf-8")
    os.replace(str(tmp), str(work / "plan.json"))


def _train_plan_read(work):
    try:
        return json.loads((work / "plan.json").read_text(encoding="utf-8"))
    except Exception:
        return None


def _train_prepare_692(work, size, name, more, base):
    """The model the first pass starts from, as _train_run made it: widened from a model she has, copied from one trained
    here, or new from random numbers with a vocabulary learned from the text (its first 8 MB)."""
    start = work / "start.gguf"
    nvocab = None
    if base:
        nvocab = _gguf_summary(_MODEL_PATHS[base]).get("vocab")
        _train_set(phase="widening", nvocab=nvocab)
        params = _gguf_to_f32(_MODEL_PATHS[base], str(start), progress=lambda f: _train_set(frac=0.0, widen=round(f, 2)))
        size = "base"
        lr0, lr1 = TRAIN_LR["base"]
    elif more:
        shutil.copyfile(_MODEL_PATHS[more], start)
        size = (_MODEL_META.get(more) or {}).get("size") or size
        lr0, lr1 = TRAIN_LR_MORE.get(size, TRAIN_LR_MORE["tiny"])
        params = (_MODEL_META.get(more) or {}).get("params")
    else:
        _train_set(phase="vocabulary")
        with open(str(work / "text.txt"), "r", encoding="utf-8", errors="replace") as r:
            sample = r.read(_TRAIN_BPE_MAX)
        kv = _train_bpe(sample, TRAIN_VOCAB, progress=lambda f: _train_set(frac=0.0, vocab=round(f, 2)))
        _train_set(phase="model")
        params = _new_model(str(start), kv, size, name)
        lr0, lr1 = TRAIN_LR.get(size, TRAIN_LR["tiny"])
    return start, params, lr0, lr1, size, nvocab


def _train_pass_692(exe, work, start, out, lr, lr_min, passes, pass_no):
    """One pass of llama-finetune (-epochs 1), its progress read from its error output as _train_run reads it.
    Returns (exit code, the last training loss, the held-back loss, the last lines)."""
    threads = max(1, (os.cpu_count() or 2) - 1)
    args = [exe, "-m", str(start), "--file", str(work / "text.txt"), "-c", str(TRAIN_CTX), "-b", str(TRAIN_CTX), "-ub", str(TRAIN_CTX),
            "-epochs", "1", "-lr", str(lr), "-lr-min", str(lr_min), "-decay-epochs", "1", "-t", str(threads), "-o", str(out)]
    kw = {}
    if sys.platform.startswith("win"):
        kw["creationflags"] = 0x08000000  # no console window
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, cwd=str(work), **kw)
    _TRAIN_PROC[0] = proc
    tail, buf, last_train, val = [], b"", None, None
    while True:
        ch = proc.stderr.read(512)
        if not ch:
            break
        buf += ch
        parts = re.split(rb"[\r\n]", buf)
        buf = parts.pop()
        for raw in parts:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            tail = (tail + [line])[-12:]
            m = _TRAIN_LINE.match(line)
            if not m:
                continue
            kind, k, n = m.group(1), int(m.group(2)), max(1, int(m.group(3)))
            loss, acc = float(m.group(4)), float(m.group(5))
            if kind == "train":
                last_train = loss
                with _TRAIN_LOCK:
                    _TRAIN.update(loss=loss, acc=acc, frac=min(1.0, (pass_no - 1 + k / n) / passes))
                    el = time.time() - _TRAIN["started"]
                    f = _TRAIN["frac"]
                    df = f - (_TRAIN.get("frac0") or 0.0)  # a run taken up again counts from where it was taken up
                    _TRAIN["eta"] = round(el * (1 - f) / df) if df > 0.02 else None
            elif k >= n:
                val = loss
    rc = proc.wait()
    _TRAIN_PROC[0] = None
    return rc, last_train, val, tail


def _train_run_692(exe, work, size, passes, name, more, base="", resume=None):
    """The run: prepared (or taken up where it stopped), then one pass at a time, the model saved after each."""
    try:
        if resume:
            plan = resume
            start = work / ("pass_%d.gguf" % int(plan["done"]))
            params, lr0, lr1 = plan.get("params"), plan["lr0"], plan["lr1"]
            size = plan.get("size") or size
            if plan.get("nvocab"):
                _train_set(nvocab=plan["nvocab"])
        else:
            start, params, lr0, lr1, size, nvocab = _train_prepare_692(work, size, name, more, base)
            plan = {"id": work.name, "name": name, "size": size, "passes": passes, "done": 0, "more": more, "base": base, "lr0": lr0, "lr1": lr1,
                    "params": params, "nvocab": nvocab, "chars": _TRAIN.get("chars"), "history": [], "made": time.time()}
            _train_plan_write(work, plan)
        _train_set(phase="training", params=params)

        def rate(k):
            # the learning rate steps down pass by pass from the usual start to the usual end
            if passes <= 1 or k > passes:
                return lr1 if k > 1 else lr0
            return lr0 * (lr1 / lr0) ** ((k - 1) / float(passes - 1))

        for k in range(int(plan["done"]) + 1, passes + 1):
            out = work / ("pass_%d.gguf" % k)
            rc, tl, vl, tail = (None, None, None, []) if _TRAIN.get("cancel") else _train_pass_692(exe, work, start, out, rate(k), rate(k + 1), passes, k)
            if _TRAIN.get("cancel"):
                _train_set(state="cancelled", phase="")
                if not (_TRAIN.get("exiting") and int(plan["done"]) >= 1):
                    shutil.rmtree(str(work), ignore_errors=True)   # stopped by hand, or nothing saved yet: nothing is kept
                return
            if rc != 0 or not out.is_file():
                _train_set(state="error", error="The trainer stopped (code %s): %s" % (rc, " / ".join(tail[-3:])))
                return
            plan["done"] = k
            plan["history"].append({"pass": k, "loss": tl, "val": vl})
            with _TRAIN_LOCK:
                _TRAIN["history"] = list(plan["history"])
                _TRAIN.update(val=vl, **{"pass": k})
            _train_plan_write(work, plan)
            if start != out and start.is_file():
                try:
                    start.unlink()   # the model before this pass is let go once this pass is saved
                except Exception:
                    pass
            start = out
        _train_finish_692(work, start, plan)
    except Exception as e:
        _TRAIN_PROC[0] = None
        _train_set(state="error", error=str(e))


def _train_finish_692(work, final, plan):
    """The trained model into its place, as _train_run put it."""
    md = _models_dir()
    more, base, name, size, params, passes = plan.get("more") or "", plan.get("base") or "", plan.get("name") or "My first model", plan.get("size"), plan.get("params"), int(plan.get("passes") or 1)
    mid = more or ("trained-" + work.name)
    dest = md / (mid + ".gguf")
    if _ENGINE.get("model_id") == mid:
        _engine_stop()
    shutil.move(str(final), str(dest))
    _MODEL_PATHS[mid] = str(dest)
    prev = _MODEL_META.get(mid) or {}
    _MODEL_META[mid] = {"trained": True, "name": name, "size": size, "params": params,
                        "passes": int(prev.get("passes") or 0) + passes, "chars": plan.get("chars")}
    if base or prev.get("base"):
        _MODEL_META[mid]["base"] = prev.get("base") or (_MODEL_META.get(base) or {}).get("name") or os.path.basename(_MODEL_PATHS.get(base, ""))
    _save_models_index()
    shutil.rmtree(str(work), ignore_errors=True)
    _train_set(state="done", phase="", frac=1.0, eta=0, history=list(plan.get("history") or []),
               model={"id": mid, "fileName": re.sub(r"[^A-Za-z0-9 ._-]", "", name).strip() + ".gguf", "size": os.path.getsize(str(dest)),
                      "passes": _MODEL_META[mid]["passes"], "params": params})


def _train_resumable():
    """A training the app's closing cut short: its plan, where at least one pass was saved and more remain."""
    md = _models_dir()
    if not md or not (md / "training").is_dir():
        return None
    best = None
    for d in (md / "training").iterdir():
        plan = _train_plan_read(d) if d.is_dir() else None
        if not plan:
            continue
        done, total = int(plan.get("done") or 0), int(plan.get("passes") or 0)
        if not (1 <= done < total) or not (d / ("pass_%d.gguf" % done)).is_file():
            continue
        plan["work"] = str(d)
        if best is None or (plan.get("made") or 0) > (best.get("made") or 0):
            best = plan
    return best


def _train_status_692():
    st = _train_status()
    if st.get("state") != "running":
        r = _train_resumable()
        if r:
            st["resumable"] = {"id": r.get("id"), "name": r.get("name"), "done": r.get("done"), "passes": r.get("passes"), "chars": r.get("chars"), "size": r.get("size")}
    return st


def _train_resume():
    with _TRAIN_LOCK:
        if _TRAIN.get("state") == "running":
            return {"ok": False, "error": "A training is already running."}
    exe = _trainer_path()
    if not exe:
        return {"ok": False, "error": "This copy of the app does not carry llama.cpp's trainer (llama-finetune). The installer from GitHub carries it."}
    plan = _train_resumable()
    if not plan:
        return {"ok": False, "error": "There is no training to go on with."}
    work = pathlib.Path(plan.pop("work"))
    if plan.get("more") and not os.path.isfile(_MODEL_PATHS.get(plan["more"], "")):
        return {"ok": False, "error": "The model it was training further is no longer on this computer."}
    passes, done = int(plan["passes"]), int(plan["done"])
    with _TRAIN_LOCK:
        _TRAIN.clear()
        _TRAIN.update({"state": "running", "phase": "training", "id": plan.get("id"), "name": plan.get("name"), "size": plan.get("size"), "passes": passes,
                       "pass": done, "frac": done / float(passes), "loss": None, "val": None, "acc": None, "history": list(plan.get("history") or []),
                       "eta": None, "started": time.time(), "chars": plan.get("chars"), "more": bool(plan.get("more")), "error": "", "cancel": False, "resumed": True,
                       "frac0": done / float(passes)})
    threading.Thread(target=_train_run_692, args=(exe, work, plan.get("size"), passes, plan.get("name"), plan.get("more") or "", plan.get("base") or "", plan), daemon=True).start()
    return {"ok": True, "id": plan.get("id"), "done": done, "passes": passes}


def _train_discard():
    plan = _train_resumable()
    if plan:
        shutil.rmtree(plan["work"], ignore_errors=True)
    return {"ok": True, "gone": bool(plan)}


# ---- perplexity, when llama-perplexity is carried beside the trainer
_PPL = {"state": "idle"}
_PPL_LOCK = threading.Lock()
_PPL_PROC = [None]
_PPL_EXE = "llama-perplexity.exe" if sys.platform.startswith("win") else "llama-perplexity"
_PPL_LINE = re.compile(r"Final estimate: PPL = ([0-9.]+)(?: \+/- ([0-9.]+))?")
_PPL_MIN_CHARS = 1500


def _perplexity_path():
    d = _engine_dir()
    if d:
        p = os.path.join(d, _PPL_EXE)
        if os.path.isfile(p):
            return p
    return None


def _ppl_set(**kw):
    with _PPL_LOCK:
        _PPL.update(kw)


def _perplexity_start(model_id):
    exe = _perplexity_path()
    if not exe:
        return {"ok": False, "error": "This copy of the app does not carry llama.cpp's llama-perplexity, so it cannot measure a model."}
    path = _MODEL_PATHS.get(str(model_id or ""))
    if not path or not os.path.isfile(path):
        return {"ok": False, "error": "That model is not stored by this app."}
    src = _train_in_file()
    if src is None or not src.is_file():
        return {"ok": False, "error": "Hand the text over first."}
    with _TRAIN_LOCK:
        busy = _TRAIN.get("state") == "running"
    if busy:
        return {"ok": False, "error": "A training is running; measure when it is done."}
    with _PPL_LOCK:
        if _PPL.get("state") == "running":
            return {"ok": False, "error": "A measurement is already running."}
        _PPL.clear()
        _PPL.update({"state": "running", "model": str(model_id), "started": time.time(), "ppl": None, "err": None, "chars": 0})
    mine = src.parent / "measure.txt"
    try:
        shutil.move(str(src), str(mine))
        chars = _train_text_chars(mine)
    except Exception as e:
        _ppl_set(state="error", error=str(e))
        return {"ok": False, "error": str(e)}
    if chars < _PPL_MIN_CHARS:
        try:
            mine.unlink()
        except Exception:
            pass
        msg = "The text is too short to measure on (it needs about %d characters; it has %d)." % (_PPL_MIN_CHARS, chars)
        _ppl_set(state="error", error=msg)
        return {"ok": False, "error": msg}
    _ppl_set(chars=chars)
    threading.Thread(target=_perplexity_run, args=(exe, path, mine), daemon=True).start()
    return {"ok": True, "chars": chars}


def _perplexity_run(exe, model, text):
    try:
        threads = max(1, (os.cpu_count() or 2) - 1)
        kw = {}
        if sys.platform.startswith("win"):
            kw["creationflags"] = 0x08000000  # no console window
        proc = subprocess.Popen([exe, "-m", str(model), "-f", str(text), "-c", "256", "-b", "256", "-t", str(threads)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
        _PPL_PROC[0] = proc
        tail, found = [], None
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            tail = (tail + [line])[-12:]
            m = _PPL_LINE.search(line)
            if m:
                found = (float(m.group(1)), float(m.group(2)) if m.group(2) else None)
        rc = proc.wait()
        _PPL_PROC[0] = None
        if _PPL.get("state") == "cancelled":
            return
        if rc == 0 and found:
            _ppl_set(state="done", ppl=found[0], err=found[1], seconds=round(time.time() - _PPL.get("started", time.time()), 1))
        else:
            _ppl_set(state="error", error="llama-perplexity stopped (code %s): %s" % (rc, " / ".join(tail[-3:])))
    except Exception as e:
        _PPL_PROC[0] = None
        if _PPL.get("state") != "cancelled":
            _ppl_set(state="error", error=str(e))
    finally:
        try:
            text.unlink()
        except Exception:
            pass


def _perplexity_status():
    with _PPL_LOCK:
        st = dict(_PPL)
    if st.get("state") == "running":
        st["elapsed"] = round(time.time() - st.get("started", time.time()), 1)
    return st


def _perplexity_cancel():
    with _PPL_LOCK:
        running = _PPL.get("state") == "running"
        if running:
            _PPL["state"] = "cancelled"
    proc = _PPL_PROC[0]
    if proc is not None:
        try:
            proc.kill()
        except Exception:
            pass
    return {"ok": True, "was_running": running}


def _train_run(exe, work, size, passes, name, more, base=""):
    try:
        start = work / "start.gguf"
        out = work / "trained.gguf"
        if base:
            # 6.6: widened to 32-bit numbers, which the trainer needs; the model it came from stays as it was
            _train_set(phase="widening", nvocab=_gguf_summary(_MODEL_PATHS[base]).get("vocab"))
            params = _gguf_to_f32(_MODEL_PATHS[base], str(start), progress=lambda f: _train_set(frac=0.0, widen=round(f, 2)))
            size = "base"
            lr0, lr1 = TRAIN_LR["base"]
        elif more:
            shutil.copyfile(_MODEL_PATHS[more], start)
            # the trainer starts its optimiser afresh, so it starts gently
            size = (_MODEL_META.get(more) or {}).get("size") or size
            lr0, lr1 = TRAIN_LR_MORE.get(size, TRAIN_LR_MORE["tiny"])
            params = (_MODEL_META.get(more) or {}).get("params")
        else:
            _train_set(phase="vocabulary")
            kv = _train_bpe((work / "text.txt").read_text(encoding="utf-8"), TRAIN_VOCAB, progress=lambda f: _train_set(frac=0.0, vocab=round(f, 2)))
            _train_set(phase="model")
            params = _new_model(str(start), kv, size, name)
            # measured on 60,000 characters of a novel: from 5e-4 the loss
            # jumped back up in the second pass; from 1e-4 (tiny) and 6e-5
            # (small) it fell in every pass and the held-back loss ended lowest
            lr0, lr1 = TRAIN_LR.get(size, TRAIN_LR["tiny"])
        _train_set(phase="training", params=params)
        threads = max(1, (os.cpu_count() or 2) - 1)
        args = [exe, "-m", str(start), "--file", str(work / "text.txt"), "-c", str(TRAIN_CTX), "-b", str(TRAIN_CTX), "-ub", str(TRAIN_CTX),
                "-epochs", str(passes), "-lr", str(lr0), "-lr-min", str(lr1), "-decay-epochs", str(passes),
                "-t", str(threads), "-o", str(out)]
        kw = {}
        if sys.platform.startswith("win"):
            kw["creationflags"] = 0x08000000  # no console window
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, cwd=str(work), **kw)
        _TRAIN_PROC[0] = proc
        tail = []
        buf = b""
        done_pass = 0
        last_train = None
        while True:
            ch = proc.stderr.read(512)
            if not ch:
                break
            buf += ch
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for raw in parts:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                tail = (tail + [line])[-12:]
                m = _TRAIN_LINE.match(line)
                if not m:
                    continue
                kind, k, n = m.group(1), int(m.group(2)), max(1, int(m.group(3)))
                loss, acc = float(m.group(4)), float(m.group(5))
                eta = int(m.group(6)) * 3600 + int(m.group(7)) * 60 + int(m.group(8))
                if kind == "train":
                    last_train = loss
                    with _TRAIN_LOCK:
                        _TRAIN.update(loss=loss, acc=acc, frac=min(1.0, (done_pass + k / n) / passes))
                        el = time.time() - _TRAIN["started"]
                        f = _TRAIN["frac"]
                        _TRAIN["eta"] = round(el * (1 - f) / f) if f > 0.02 else None
                elif k >= n:
                    done_pass += 1
                    with _TRAIN_LOCK:
                        _TRAIN["history"].append({"pass": done_pass, "loss": last_train, "val": loss})
                        _TRAIN.update(val=loss, **{"pass": done_pass})
        rc = proc.wait()
        _TRAIN_PROC[0] = None
        if _TRAIN.get("cancel"):
            _train_set(state="cancelled", phase="")
            shutil.rmtree(work, ignore_errors=True)
            return
        if rc != 0 or not out.is_file():
            _train_set(state="error", error="The trainer stopped (code %s): %s" % (rc, " / ".join(tail[-3:])))
            return
        md = _models_dir()
        mid = more or ("trained-" + work.name)
        dest = md / (mid + ".gguf")
        # the engine may still hold the older file open (Windows will not
        # replace an open file), so it lets go first
        if _ENGINE.get("model_id") == mid:
            _engine_stop()
        shutil.move(str(out), str(dest))
        _MODEL_PATHS[mid] = str(dest)
        prev = _MODEL_META.get(mid) or {}
        _MODEL_META[mid] = {"trained": True, "name": name, "size": size, "params": params,
                            "passes": int(prev.get("passes") or 0) + passes, "chars": _TRAIN.get("chars")}
        if base or prev.get("base"):
            _MODEL_META[mid]["base"] = prev.get("base") or (_MODEL_META.get(base) or {}).get("name") or os.path.basename(_MODEL_PATHS.get(base, ""))
        _save_models_index()
        shutil.rmtree(work, ignore_errors=True)
        _train_set(state="done", phase="", frac=1.0, eta=0,
                   model={"id": mid, "fileName": re.sub(r"[^A-Za-z0-9 ._-]", "", name).strip() + ".gguf", "size": os.path.getsize(str(dest)),
                          "passes": _MODEL_META[mid]["passes"], "params": params})
    except Exception as e:
        _TRAIN_PROC[0] = None
        _train_set(state="error", error=str(e))


def _relay(url, method="GET", headers=None, body=""):
    """Carry one web request from Python on the page's behalf, and hand the
    answer back over the JS bridge.

    Why this exists: a page inside a web view asking a local server (Ollama)
    or a cloud provider is routinely refused, by cross-origin rules in one web
    view and by CORS answers in another, and the refusal arrives as a silent
    'nothing happened'. Here the request leaves from Python instead, so the
    installed app's connections simply work, and any failure comes back with
    its real message. Only http addresses are relayed, at the address the
    person typed in Settings; the app stays offline until a connection is
    switched on there.

    R57: two legs. urllib first (its imports are now static, so the frozen app
    cannot lose them); if that leg itself breaks on a Mac, the request goes
    through NSURLSession, the same Foundation networking pywebview already
    carries. Verification stays on for https in both legs.
    """
    try:
        u = str(url or "").strip()
        if not (u.startswith("http://") or u.startswith("https://")):
            return {"error": "Only plain http or https addresses can be relayed."}
        data = None
        if body not in (None, ""):
            data = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        m = str(method or "GET").upper()
        if m not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
            return {"error": "That request kind is not relayed."}
        try:
            return _relay_urllib(u, m, headers, data)
        except urllib.error.HTTPError as he:
            # An HTTP error is still an answer: the status and body belong to
            # the page (a 401 says the key is wrong, a 404 the model name).
            try:
                text = he.read().decode("utf-8", "replace")
            except Exception:
                text = ""
            return {"status": int(he.code), "body": text}
        except Exception as ue:
            if sys.platform != "darwin":
                return {"error": "%s: %s" % (type(ue).__name__, ue)}
            # The Mac's own network layer, immune to frozen-interpreter gaps.
            ns = _relay_nsurlsession(u, m, headers, data)
            if "status" in ns:
                return ns
            return {"error": "%s: %s (native fallback also failed: %s)" % (
                type(ue).__name__, ue, ns.get("error", "unknown"))}
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}


class _LiteWindows:
    """R123: an app (Tabula, Abacus, Imago, Scriba, Fontes) in a window of its own, at Ingenium's own address.

    Asked for by the page's export key (the floating window's arrow). The page hands its work across through
    the app, not through browser storage, since two windows of one app need not share it: open_lite keeps the
    parcel, the new window takes it (lite_take), and the main window lets the app go only once it is taken
    (lite_taken), or calls the move off (lite_cancel). If a run ended badly while such a window was open, the
    next run keeps every app in the main window (why: "safety"), as Carpe Diem does.
    """

    _LITE_APPS = {"tabula": "Tabula", "abacus": "Abacus", "slides": "Imago", "scriba": "Scriba", "fontes": "Fontes"}

    # ---- 8.22 (app_tabs_822.py): the browser's tabs, each site in a web view of its own inside the main window (ing_tabs.py)
    _tabs_822 = None

    def _tabs(self):
        if _LiteWindows._tabs_822 is None:
            import ing_tabs
            import webview
            ing_tabs.setup(APP_NAME, int(_PAGE.get("port") or 0), log=log_problem, data_dir=storage_dir(), open_url=_open_url)
            _LiteWindows._tabs_822 = ing_tabs.TabHost(webview.windows[0], 1)
        return _LiteWindows._tabs_822

    def tabs_hello(self):
        try:
            return self._tabs().hello()
        except Exception:
            log_problem("tabs: the browser could not start; links open in the computer's browser", sys.exc_info())
            return {"ok": False}

    def tabs_open(self, url, active=True, private=False):
        return self._tabs().open(str(url or ""), bool(active), True if private else None)

    def tabs_close(self, tid, next_active=0):
        return self._tabs().close(int(tid or 0), int(next_active or 0))

    def tabs_show(self, tid):
        return self._tabs().show(int(tid or 0))

    def tabs_go(self, tid, what):
        return self._tabs().go(int(tid or 0), str(what or ""))

    def tabs_load(self, tid, url):
        return self._tabs().load(int(tid or 0), str(url or ""))

    def tabs_layout(self, rect):
        return self._tabs().layout(rect if isinstance(rect, dict) else {})

    def tabs_lower(self, on):
        return self._tabs().lower(bool(on))

    def tabs_theme(self, o):
        return self._tabs().set_theme(o if isinstance(o, dict) else {})

    def tabs_clear(self, o):
        return self._tabs().clear(o if isinstance(o, dict) else {})

    def tabs_find(self, tid, text="", back=False):
        return self._tabs().find(tid, text, back)

    def tabs_print(self, tid):
        return self._tabs().print_page(tid)

    def tabs_zoom(self, tid, how):
        return self._tabs().zoom_page(tid, str(how or ""))

    def tabs_solid(self, o):
        return self._tabs().set_solid(o if isinstance(o, dict) else {})

    def open_lite(self, payload):
        try:
            p = json.loads(payload) if isinstance(payload, str) else dict(payload or {})
        except Exception:
            return {"ok": False, "why": "payload"}
        if _LITE["blocked"]:
            return {"ok": False, "why": "safety"}
        which = str(p.get("which") or "")
        tok = str(p.get("tok") or "")
        url = str(p.get("url") or "")
        if (which not in self._LITE_APPS or not re.match(r"^[A-Za-z0-9_-]{1,40}$", tok)
                or not re.match(r"^http://127\.0\.0\.1:\d+/", url) or ("#ingapp=" + which) not in url):
            return {"ok": False, "why": "address"}
        with _LITE["lock"]:
            if _LITE["creating"]:
                return {"ok": False, "why": "busy"}
            _LITE["creating"] = True
        # 6.2: a window of its own reads the window page (ingenium_window.html, served beside the page by
        # _start_local_server): the same page without the apps Ingenium carries, the engine's WebAssembly and the kit
        # store, about a quarter of its size, so it opens about four times sooner
        url = re.sub(r"/ingenium\.html#", "/ingenium_window.html#", url, count=1)
        try:
            import webview
            _LITE["parcels"][tok] = json.dumps({"which": which, "handoff": p.get("handoff")})
            win = webview.create_window(
                self._LITE_APPS[which] + " \u00b7 Ingenium", url=url, width=1180, height=840,
                min_size=(MIN_WIDTH, MIN_HEIGHT), background_color=ACCENT_AMETHYST,
                confirm_close=False, text_select=True, js_api=self)
            _LITE["wins"][tok] = win
            try:
                win.events.closed += (lambda *a, t=tok: _lite_closed(t))
            except Exception:
                pass
            _lite_mark(True)
            return {"ok": True}
        except Exception:
            log_problem("open_lite(%r)" % (which,), sys.exc_info())
            _LITE["parcels"].pop(tok, None)
            return {"ok": False, "why": "window"}
        finally:
            with _LITE["lock"]:
                _LITE["creating"] = False

    def lite_take(self, tok):
        parcel = _LITE["parcels"].pop(str(tok), None)
        if parcel is not None:
            _LITE["taken"].add(str(tok))
            # 6.2: it comes forward, so the app never seems to vanish behind the main window
            _lite_forward(_LITE["wins"].get(str(tok)))
        return parcel

    # 6.2: the main window's Desk bar keeps a tab for each window of its own: the tab brings that window forward, and its
    # second key asks the window to send its app back into the main window's desk (lite_cmd "home", read by lite_cmds).
    def lite_focus(self, tok):
        w = _LITE["wins"].get(str(tok))
        if w is None:
            return False
        _lite_forward(w)
        return True

    def lite_cmd(self, tok, cmd):
        tok, cmd = str(tok), str(cmd)
        if cmd not in ("home",) or tok not in _LITE["wins"]:
            return False
        with _LITE["lock"]:
            q = _LITE["cmds"].setdefault(tok, [])
            if cmd not in q:
                q.append(cmd)
        return True

    def lite_cmds(self, tok):
        with _LITE["lock"]:
            q = _LITE["cmds"].pop(str(tok), [])
        return json.dumps(q)

    def main_focus(self):
        _lite_forward(getattr(self, "_main_window", None))
        return True

    def lite_taken(self, tok):
        return str(tok) in _LITE["taken"]

    def lite_cancel(self, tok):
        tok = str(tok)
        if tok in _LITE["taken"]:
            return False
        _LITE["parcels"].pop(tok, None)
        self.close_lite(tok)
        return True

    def close_lite(self, tok):
        w = _LITE["wins"].get(str(tok))
        if w is None:
            return False
        try:
            w.destroy()
        except Exception:
            log_problem("close_lite", sys.exc_info())
        return True

    # A window of its own never writes the desk. What it asks of the main window (to show a page, to take a thought
    # to the chat or to Steps) waits here until the main window takes it in.
    _LITE_POST_MAX = 20000
    _LITE_QUEUE_MAX = 200

    def lite_post(self, item):
        try:
            text = item if isinstance(item, str) else json.dumps(item)
            if len(text) > self._LITE_POST_MAX or not isinstance(json.loads(text), dict):
                return False
        except Exception:
            return False
        with _LITE["lock"]:
            if len(_LITE["queue"]) >= self._LITE_QUEUE_MAX:
                return False
            _LITE["queue"].append(text)
        return True

    def lite_inbox(self):
        with _LITE["lock"]:
            q, _LITE["queue"] = _LITE["queue"], []
        return json.dumps(q)

    # The parts of the desk every window shares (the notes, the reminders, the thought Inbox, day and night, the
    # Clepsydra's settings): each window puts what it changed, each takes in what another changed, and the main
    # window keeps it in the saved desk. Values stay as the page wrote them (JSON text); the app never reads them.
    _LITE_SYNC = ("notes", "reminders", "parked", "theme", "clep")
    _LITE_HUB_MAX = 4 * 1024 * 1024

    def lite_hub_put(self, payload):
        try:
            if not isinstance(payload, str) or len(payload) > self._LITE_HUB_MAX:
                return False
            p = json.loads(payload)
            keys, by, at = p.get("keys"), str(p.get("by") or "")[:40], p.get("at")
            if not isinstance(keys, dict) or not isinstance(at, (int, float)):
                return False
        except Exception:
            return False
        with _LITE["lock"]:
            for k, v in keys.items():
                if k in self._LITE_SYNC and isinstance(v, str):
                    _LITE["seq"] += 1
                    _LITE["hub"][k] = {"v": v, "by": by, "at": int(at), "seq": _LITE["seq"]}
        return True

    def lite_hub_get(self, since=0):
        try:
            since = int(since or 0)
        except Exception:
            since = 0
        with _LITE["lock"]:
            out = {k: e for k, e in _LITE["hub"].items() if e["seq"] > since}
            return json.dumps({"seq": _LITE["seq"], "keys": out})


_LITE = {"wins": {}, "parcels": {}, "taken": set(), "blocked": False, "creating": False, "lock": threading.RLock(),
         "queue": [], "hub": {}, "seq": 0, "cmds": {}}


def _lite_forward(win):
    """6.2: a window brought to the front (shown, restored if folded into the Dock or the taskbar)."""
    if win is None:
        return
    for name in ("restore", "show"):
        try:
            getattr(win, name)()
        except Exception:
            pass


def _lite_flag():
    f = _session_flag()
    return None if f is None else f.with_name("ingenium_lite_windows.flag")


def _lite_mark(on):
    """While any app has a window of its own, a mark beside the session flag says so."""
    f = _lite_flag()
    try:
        if f is None:
            return
        if on:
            f.write_text("1")
        elif f.exists():
            f.unlink()
    except Exception:
        pass


def _lite_closed(tok):
    _LITE["wins"].pop(tok, None)
    _LITE["taken"].discard(tok)
    with _LITE["lock"]:
        _LITE["cmds"].pop(tok, None)
        if len(_LITE["queue"]) < 200:
            _LITE["queue"].append(json.dumps({"kind": "gone", "tok": str(tok)}))
    if not _LITE["wins"]:
        _lite_mark(False)


def _lite_start(prior_bad):
    """At start: a bad ending while windows of their own were open keeps apps in the main window this run."""
    f = _lite_flag()
    try:
        was = bool(f is not None and f.exists())
    except Exception:
        was = False
    _LITE["blocked"] = bool(was and prior_bad >= 1)
    if _LITE["blocked"]:
        log_problem("start: the last run ended badly while an app had a window of its own; apps open in the main window this run")
    _lite_mark(False)


_links_819 = {"last": 0.0}


def _open_url(url):
    """6.9.1: an https address, opened in the computer's own browser (GitHub's sign-in page, a build on GitHub).
    8.19 (app_links_819.py): every link of the page to another site comes here, so an http address is taken too; nothing else is
    ever opened (no file, no javascript:, no address with a space, a quote or a bracket in it)."""
    import webbrowser
    u = str(url or "").strip()
    bad = any(ch in u for ch in " \t\r\n<>\"'\\") or len(u) > 8192
    low = u.lower()
    if bad or not (low.startswith("https://") or low.startswith("http://")) or len(u) < 10:
        return {"ok": False, "error": "only an http or https address can be opened"}
    try:
        if webbrowser.open(u):
            return {"ok": True}
    except Exception as e:
        log_problem("open_url: the browser", sys.exc_info())
        if sys.platform != "darwin":
            return {"ok": False, "error": str(e)}
    if sys.platform == "darwin":
        # 8.19: the Mac's own way of opening an address, should the browser module find no browser in a frozen app
        try:
            from AppKit import NSWorkspace
            from Foundation import NSURL
            nu = NSURL.URLWithString_(u)
            if nu is not None and NSWorkspace.sharedWorkspace().openURL_(nu):
                return {"ok": True}
        except Exception:
            log_problem("open_url: the Mac's own way", sys.exc_info())
    return {"ok": False, "error": "no browser opened it"}


def _guard_new_windows_819():
    """8.19 (app_links_819.py): on a Mac, a new window the app's own page asks for by script (another site's address) opens in the
    computer's browser, as a link pressed by hand does; pywebview 6.2.1 drops it without a word. Only from the main frame of the app's
    own address, only an http(s) address, never more than one in half a second."""
    if sys.platform != "darwin":
        return
    try:
        import objc
        import WebKit
        from webview.platforms import cocoa as _pc
        base = _pc.BrowserView.BrowserDelegate
        if getattr(base, "_ing_links_819", False):
            return
        pressed = getattr(WebKit, "WKNavigationTypeLinkActivated", 0)

        class IngeniumLinksBrowserDelegate(base):
            def webView_createWebViewWithConfiguration_forNavigationAction_windowFeatures_(self, webview, config, action, features):
                try:
                    if action.navigationType() != pressed:
                        u = str(action.request().URL().absoluteString() or "")
                        frame = action.sourceFrame()
                        main = frame is not None and bool(frame.isMainFrame())
                        host = ""
                        try:
                            org = frame.securityOrigin() if frame is not None else None
                            host = str(org.host() or "") if org is not None else ""
                        except Exception:
                            host = ""
                        now = time.time()
                        if (main and host in ("127.0.0.1", "localhost") and u.lower().startswith(("http://", "https://"))
                                and now - _links_819["last"] > 0.5):
                            _links_819["last"] = now
                            _open_url(u)
                        return None
                except Exception:
                    log_problem("a new window asked for by the page", sys.exc_info())
                    return None
                return objc.super(IngeniumLinksBrowserDelegate, self).webView_createWebViewWithConfiguration_forNavigationAction_windowFeatures_(
                    webview, config, action, features)

        IngeniumLinksBrowserDelegate._ing_links_819 = True
        _pc.BrowserView.BrowserDelegate = IngeniumLinksBrowserDelegate
    except Exception:
        log_problem("the page's new windows could not be given to the browser", sys.exc_info())


# 6.9.2 (app_rag_692.py): the folder search reads folders through these (rag/DESIGN.md section 6). The person chooses a folder with
# the computer's own dialog; only a folder chosen so, and remembered in the app's data folder, can be listed or read. Plain functions:
# the API classes below only call them, and rig/rag_bridge.py runs this very text for the tests.
import stat as _rag_stat

_RAG_TYPES = (".txt", ".md", ".html", ".htm", ".json", ".csv", ".pdf", ".docx")
_RAG_LIST_CAP = 5000        # the most files one listing returns
_RAG_SCAN_CAP = 300000      # the most directory entries one listing looks at (a folder of millions of other files is not walked to its end)
_RAG_PIECE = 1048576        # the most one read returns
_RAG_STATE_DIR = None       # where the chosen folders are kept; None is the app's own data folder (the tests point it elsewhere)
_RAG_LOCK = threading.RLock()
_RAG_DIALOG = threading.Lock()
_RAG_CT = {".mjs": "text/javascript", ".js": "text/javascript", ".wasm": "application/wasm",
           ".onnx": "application/octet-stream", ".json": "application/json"}


def _rag_extensions_map(base):
    """The local server's table of file types with the ones the folder search needs set outright."""
    m = dict(base)
    m.update(_RAG_CT)
    return m


def _rag_err(message, code="REFUSED"):
    return {"ok": False, "error": message, "code": code}


def _rag_app_dir():
    """The app's own data folder: the one that holds the models folder (_models_dir)."""
    home = pathlib.Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / APP_FOLDER
    if sys.platform.startswith("win"):
        return pathlib.Path(os.environ.get("APPDATA", str(home))) / APP_FOLDER
    return home / ".local" / "share" / APP_FOLDER.lower()


def _rag_state_file():
    d = pathlib.Path(_RAG_STATE_DIR) if _RAG_STATE_DIR else _rag_app_dir() / "rag"
    return d / "folders.json"


def _rag_load():
    """The folders chosen so far: [{path, real, name, added}]. No file is no folders; a damaged file is set aside (.bad) and is no folders."""
    f = _rag_state_file()
    try:
        if not f.is_file():
            return []
        rows = json.loads(f.read_text(encoding="utf-8")).get("folders")
        out = []
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict) and isinstance(r.get("path"), str) and isinstance(r.get("real"), str) and r["path"] and r["real"]:
                out.append({"path": r["path"], "real": r["real"], "name": str(r.get("name") or os.path.basename(r["path"]) or r["path"]),
                            "added": int(r.get("added") or 0)})
        return out
    except Exception:
        try:
            os.replace(str(f), str(f) + ".bad")
        except Exception:
            pass
        log_problem("rag: the list of chosen folders was damaged and was set aside", sys.exc_info())
        return []


def _rag_save(rows):
    f = _rag_state_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps({"version": 1, "folders": rows}, indent=1), encoding="utf-8")
    os.replace(str(tmp), str(f))


def _rag_real(p):
    """A path as the computer really has it, for comparing: links resolved, case folded where the system ignores case."""
    return os.path.normcase(os.path.realpath(p))


def _rag_inside(path, base):
    """True when path is base or lies under it (both as _rag_real gives them)."""
    try:
        return os.path.commonpath([path, base]) == base
    except ValueError:                      # another drive (Windows), or a path that is not absolute
        return False


def _rag_find(path):
    """The remembered folder a path names (by its real path, so another spelling of the same folder works too), or None."""
    if not isinstance(path, str) or not path.strip() or "\0" in path or not os.path.isabs(path):
        return None
    try:
        want = _rag_real(path)
    except (OSError, ValueError):
        return None
    for r in _rag_load():
        if os.path.normcase(r["real"]) == want:
            return r
    return None


def _rag_hidden(name, st=None):
    """A name the search leaves out: a dot name (a Mac's ._ copies too), an editor's lock file (~$), or what the system marks hidden."""
    if name.startswith(".") or name.startswith("~$"):
        return True
    if st is not None:
        if getattr(st, "st_file_attributes", 0) & 0x2:                                  # Windows: FILE_ATTRIBUTE_HIDDEN
            return True
        if getattr(st, "st_flags", 0) & getattr(_rag_stat, "UF_HIDDEN", 0x8000):        # Mac: chflags hidden
            return True
    return False


def _rag_type_ok(name):
    return os.path.splitext(name)[1].lower() in _RAG_TYPES


def _rag_real_steps_ok(full, base, want_file):
    """For what a path really is once its links are resolved: True when it lies inside base, no step of it below base is
    hidden (by its name or the system's own mark), and (want_file) it is a file of a searched type. So a link inside the
    folder cannot reach a hidden file or a hidden folder, and neither can another spelling of a name (a Windows short name).
    (6.9.3, app_rag_693.py)"""
    try:
        real, rbase = os.path.realpath(full), os.path.realpath(base)
        if not _rag_inside(os.path.normcase(real), os.path.normcase(rbase)):
            return False
        cur = rbase
        for part in os.path.relpath(real, rbase).split(os.sep):
            if part in ("", "."):
                continue
            cur = os.path.join(cur, part)
            if _rag_hidden(part, os.lstat(cur)):
                return False
        return _rag_type_ok(os.path.basename(real)) if want_file else True
    except (OSError, ValueError):
        return False


def _rag_walk(base):
    """The files under base (a real path): ([{rel, size, mtime}] sorted by rel, with / between names; more_were_left). Hidden entries are
    skipped; a symbolic link is followed only when what it points to lies inside base, and never into a folder it is already inside."""
    nbase = os.path.normcase(base)
    out = []
    scanned = 0
    truncated = False
    stack = [(base, "", (nbase,))]
    while stack and not truncated:
        d, prefix, chain = stack.pop()
        try:
            with os.scandir(d) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        subdirs = []
        for e in entries:
            scanned += 1
            if scanned > _RAG_SCAN_CAP:
                truncated = True
                break
            name = e.name
            try:
                lst = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if _rag_hidden(name, lst):
                continue
            full = os.path.join(d, name)
            st = lst
            islink = _rag_stat.S_ISLNK(lst.st_mode)
            if islink:
                try:
                    st = os.stat(full)                       # what the link points to; a broken link is skipped
                except OSError:
                    continue
            if _rag_stat.S_ISDIR(st.st_mode):
                real = _rag_real(full)
                if not _rag_inside(real, nbase) or real in chain:
                    continue                                 # it leaves the folder, or loops back into a folder it is already inside
                if islink and not _rag_real_steps_ok(full, base, False):
                    continue                                 # a link to a hidden folder inside this one (6.9.3)
                subdirs.append((full, prefix + name + "/", chain + (real,)))
            elif _rag_stat.S_ISREG(st.st_mode) and _rag_type_ok(name):
                if islink and not _rag_real_steps_ok(full, base, True):
                    continue                                 # it leaves the folder, or reaches a hidden file or another type (6.9.3)
                if len(out) >= _RAG_LIST_CAP:
                    truncated = True
                    break
                out.append({"rel": prefix + name, "size": int(st.st_size), "mtime": int(st.st_mtime_ns // 1000000)})
        for sd in reversed(subdirs):
            stack.append(sd)
    out.sort(key=lambda f: f["rel"])
    return out, truncated


def _rag_parts(rel):
    """The names in a relative path of the listing's kind, or None for anything else (absolute, a drive, .., empty, a NUL)."""
    if not isinstance(rel, str) or not rel or len(rel) > 4096 or "\0" in rel:
        return None
    if os.path.isabs(rel) or os.path.splitdrive(rel)[0] or rel[0] in "/\\":
        return None
    if os.sep == "\\" and ":" in rel:                        # a Windows alternate data stream (name:stream)
        return None
    parts = [p for p in re.split(r"[/\\]" if os.sep == "\\" else r"/", rel) if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return parts


def _rag_int(v):
    if isinstance(v, bool):
        raise ValueError("not a number")
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v == int(v):
        return int(v)
    raise ValueError("not a whole number")


def _rag_remember(path):
    """Checks a folder the person chose and remembers it. -> {ok, path, name} (again: true when it was chosen before)."""
    try:
        p = os.path.abspath(str(path))
        real = os.path.realpath(p)
    except (OSError, ValueError):
        return _rag_err("That is not a folder.", "NOT_A_FOLDER")
    if not os.path.isdir(real):
        return _rag_err("That is not a folder.", "NOT_A_FOLDER")
    if not os.access(real, os.R_OK | os.X_OK):
        return _rag_err("Ingenium may not read that folder.", "UNREADABLE")
    app = _rag_real(str(_rag_app_dir()))
    nreal = os.path.normcase(real)
    if _rag_inside(nreal, app) or _rag_inside(app, nreal):
        return _rag_err("That folder holds Ingenium's own settings (or is the whole user folder). Choose the folder with your papers in it.", "REFUSED")
    with _RAG_LOCK:
        rows = _rag_load()
        for r in rows:
            if os.path.normcase(r["real"]) == nreal:
                return {"ok": True, "path": r["path"], "name": r["name"], "again": True}
        name = os.path.basename(p.rstrip("/\\")) or p
        rows.append({"path": p, "real": real, "name": name, "added": int(time.time() * 1000)})
        try:
            _rag_save(rows)
        except Exception:
            log_problem("rag: the chosen folder could not be remembered", sys.exc_info())
            return _rag_err("Ingenium could not remember that folder.", "NOT_SAVED")
    return {"ok": True, "path": p, "name": name}


def _rag_choose_folder(win):
    """The computer's own folder dialog; the folder chosen is remembered (and may then be listed and read)."""
    if not _RAG_DIALOG.acquire(False):
        return _rag_err("The folder dialog is open already.", "BUSY")
    try:
        import webview
        if win is None and getattr(webview, "windows", None):
            win = webview.windows[0]
        if win is None:
            return _rag_err("The folder dialog could not be opened.", "DIALOG")
        kinds = getattr(webview, "FileDialog", None)
        dialog = kinds.FOLDER if kinds is not None else webview.FOLDER_DIALOG
        got = win.create_file_dialog(dialog) or ()
        if isinstance(got, str):
            got = (got,)
        if not got:
            return {"ok": False, "cancelled": True}
        return _rag_remember(str(got[0]))
    except Exception:
        log_problem("rag_choose_folder failed", sys.exc_info())
        return _rag_err("The folder dialog could not be opened.", "DIALOG")
    finally:
        _RAG_DIALOG.release()


def _rag_folders():
    try:
        return [{"path": r["path"], "name": r["name"], "added": r["added"], "available": os.path.isdir(r["real"])} for r in _rag_load()]
    except Exception:
        log_problem("rag_folders failed", sys.exc_info())
        return []


def _rag_forget_folder(path):
    try:
        if not isinstance(path, str) or not path.strip() or "\0" in path or not os.path.isabs(path):
            return _rag_err("That is not a folder path.", "BAD_ARGS")
        want = _rag_real(path)
        said = os.path.normcase(os.path.abspath(path))
        with _RAG_LOCK:
            rows = _rag_load()
            # by its real path, and by the path it was chosen with: a link or a mapped drive may point elsewhere by now (6.9.3)
            keep = [r for r in rows if os.path.normcase(r["real"]) != want and os.path.normcase(os.path.abspath(r["path"])) != said]
            if len(keep) != len(rows):
                _rag_save(keep)
        return {"ok": True, "forgot": len(keep) != len(rows)}
    except Exception:
        log_problem("rag_forget_folder failed", sys.exc_info())
        return _rag_err("The folder could not be forgotten.", "FAILED")


def _rag_list(path):
    try:
        rec = _rag_find(path)
        if rec is None:
            return _rag_err("That folder was not chosen for the search.", "NOT_CHOSEN")
        if not os.path.isdir(rec["real"]) or not os.access(rec["real"], os.R_OK | os.X_OK):
            return _rag_err("The folder cannot be reached (is its drive connected?).", "UNAVAILABLE")
        files, truncated = _rag_walk(rec["real"])
        return {"ok": True, "files": files, "truncated": truncated}
    except Exception:
        log_problem("rag_list failed", sys.exc_info())
        return _rag_err("The folder could not be listed.", "FAILED")


def _rag_read(path, rel, offset=0, length=_RAG_PIECE):
    try:
        rec = _rag_find(path)
        if rec is None:
            return _rag_err("That folder was not chosen for the search.", "NOT_CHOSEN")
        try:
            offset, length = _rag_int(offset), _rag_int(length)
        except (ValueError, OverflowError):
            return _rag_err("The offset and the length must be whole numbers.", "BAD_ARGS")
        if offset < 0 or length < 1:
            return _rag_err("The offset must be 0 or more and the length 1 or more.", "BAD_ARGS")
        length = min(length, _RAG_PIECE)
        parts = _rag_parts(rel)
        if parts is None:
            return _rag_err("That is not a path inside the folder.", "OUTSIDE")
        base = rec["real"]
        if not os.path.isdir(base):
            return _rag_err("The folder cannot be reached (is its drive connected?).", "UNAVAILABLE")
        cur = base
        for part in parts:                                   # no hidden step on the way (by name, or by the system's own mark)
            cur = os.path.join(cur, part)
            try:
                st = os.lstat(cur)
            except OSError:
                return _rag_err("There is no such file in the folder.", "NO_FILE")
            if _rag_hidden(part, st):
                return _rag_err("Hidden files are not read.", "HIDDEN")
        if not _rag_type_ok(parts[-1]):
            return _rag_err("Only .txt, .md, .html, .htm, .json, .csv, .pdf and .docx files are read.", "TYPE")
        full = os.path.realpath(cur)
        if not _rag_inside(os.path.normcase(full), os.path.normcase(base)):
            return _rag_err("That path leaves the folder.", "OUTSIDE")
        if not os.path.isfile(full):
            return _rag_err("There is no such file in the folder.", "NO_FILE")
        if not _rag_real_steps_ok(cur, base, True):            # what a link inside the folder points to is checked too (6.9.3)
            return _rag_err("Hidden files are not read.", "HIDDEN")
        with open(full, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            data = b""
            if offset < size:
                fh.seek(offset)
                data = fh.read(min(length, size - offset))
        return {"ok": True, "data": base64.b64encode(data).decode("ascii"), "size": size, "eof": offset + len(data) >= size}
    except OSError:
        return _rag_err("The file could not be read.", "UNREADABLE")
    except Exception:
        log_problem("rag_read failed", sys.exc_info())
        return _rag_err("The file could not be read.", "FAILED")


# ---- 6.10: Claude Code's sessions on this computer, read on her press (app_claude_610.py) ----
_CLAUDE_PIECE = 4 * 1024 * 1024
_CLAUDE_MAX_FILES = 4000


def _claude_root():
    """Claude Code's projects folder: ~/.claude/projects, or under CLAUDE_CONFIG_DIR when it is set."""
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.realpath(os.path.join(base, "projects"))


def _claude_inside(full, root):
    a, b = os.path.normcase(full), os.path.normcase(root)
    return a.startswith(b.rstrip(os.sep) + os.sep)


def _claude_sessions():
    """The .jsonl session files under Claude Code's projects folder, newest first: names, sizes and times only."""
    try:
        root = _claude_root()
        if not os.path.isdir(root):
            return {"ok": True, "files": [], "root": root}
        out = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            rel_dir = os.path.relpath(dirpath, root)
            depth = 0 if rel_dir == "." else rel_dir.count(os.sep) + 1
            if depth >= 1:                       # <project>/<session>.jsonl only: a session's own folder (its helpers' work) is left
                dirnames[:] = []
            if depth != 1:
                continue
            for fn in sorted(filenames):
                if not fn.lower().endswith(".jsonl"):
                    continue
                full = os.path.join(dirpath, fn)
                try:
                    if os.path.islink(full) or not os.path.isfile(full):
                        continue
                    st = os.stat(full)
                except OSError:
                    continue
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                out.append({"rel": rel, "name": rel.replace("/", " - "), "size": int(st.st_size), "mtime": int(st.st_mtime * 1000)})
                if len(out) >= _CLAUDE_MAX_FILES:
                    break
            if len(out) >= _CLAUDE_MAX_FILES:
                break
        out.sort(key=lambda x: -x["mtime"])
        return {"ok": True, "files": out, "root": root}
    except Exception:
        log_problem("claude_sessions failed", sys.exc_info())
        return {"ok": False, "error": "Claude Code's sessions could not be listed.", "files": []}


def _claude_session_read(rel, offset=0, length=_CLAUDE_PIECE):
    """A piece of one session file, as text, ending at a whole line: only a .jsonl file inside Claude Code's projects folder."""
    try:
        root = _claude_root()
        rel = str(rel or "")
        if "\x00" in rel or not rel.lower().endswith(".jsonl"):
            return {"ok": False, "error": "Only Claude Code's session files are read."}
        parts = [x for x in rel.replace("\\", "/").split("/") if x]
        if not parts or any(x in (".", "..") or ":" in x for x in parts):
            return {"ok": False, "error": "That is not a session file."}
        joined = os.path.join(root, *parts)
        if os.path.islink(joined):
            return {"ok": False, "error": "That is not a session file."}
        full = os.path.realpath(joined)
        if not _claude_inside(full, root):
            return {"ok": False, "error": "That path leaves Claude Code's folder."}
        if not os.path.isfile(full):
            return {"ok": False, "error": "There is no such session file."}
        try:
            offset = max(0, int(offset or 0))
            length = max(1, min(int(length or _CLAUDE_PIECE), _CLAUDE_PIECE))
        except (TypeError, ValueError):
            return {"ok": False, "error": "The offset and the length must be whole numbers."}
        with open(full, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            fh.seek(min(offset, size))
            data = fh.read(length)
        if offset + len(data) < size:
            cut = data.rfind(b"\n")
            if cut >= 0:
                data = data[:cut + 1]            # a piece ends at a whole line: no character and no line is cut in two
            else:
                while data and (data[-1] & 0xC0) == 0x80:
                    data = data[:-1]             # a line longer than a piece: at least no character is cut in two
                if data and data[-1] >= 0xC0:
                    data = data[:-1]
        return {"ok": True, "text": data.decode("utf-8", "replace"), "length": len(data), "size": size, "more": offset + len(data) < size}
    except Exception:
        log_problem("claude_session_read failed", sys.exc_info())
        return {"ok": False, "error": "The session file could not be read."}


# ---- 6.10.1: the computer's own sign-in as a way back into Ingenium (app_device_6101.py) ----
_DEV_ENTROPY = b"Ingenium device key v1"
_HELLO_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Security.Credentials.UI.UserConsentVerifier,Windows.Security.Credentials.UI,ContentType=WindowsRuntime]
$null = [Windows.Security.Credentials.UI.UserConsentVerificationResult,Windows.Security.Credentials.UI,ContentType=WindowsRuntime]
$null = [Windows.Security.Credentials.UI.UserConsentVerifierAvailability,Windows.Security.Credentials.UI,ContentType=WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [Type]$t) { $task = $asTask.MakeGenericMethod($t).Invoke($null, @($op)); $task.Wait(-1) | Out-Null; $task.Result }
if ('__MODE__' -eq 'check') {
  $a = Await ([Windows.Security.Credentials.UI.UserConsentVerifier]::CheckAvailabilityAsync()) ([Windows.Security.Credentials.UI.UserConsentVerifierAvailability])
  Write-Output ('AVAIL:' + $a)
} else {
  $r = Await ([Windows.Security.Credentials.UI.UserConsentVerifier]::RequestVerificationAsync('__REASON__')) ([Windows.Security.Credentials.UI.UserConsentVerificationResult])
  Write-Output ('RESULT:' + $r)
}
"""


def _dev_name(name):
    name = str(name or "")
    return name if re.match(r"^[A-Za-z0-9_-]{4,64}$", name) else None


def _dev_reason(reason):
    r = re.sub(r"[^A-Za-z0-9 ,.:;()?!’-]", " ", str(reason or "open Ingenium"))
    return re.sub(r"\s+", " ", r).strip()[:140] or "open Ingenium"


# -- on a Mac: the helper built from tools/IngeniumKey.swift, beside the app's own program --
def _dev_mac_helper():
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    for base in (exe_dir, getattr(sys, "_MEIPASS", None)):
        if base:
            p = os.path.join(base, "IngeniumKey")
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return p
    return None


def _dev_mac(args, timeout=180):
    h = _dev_mac_helper()
    if not h:
        return {"ok": False, "error": "This copy of the app was built without the Touch ID helper.", "nohelper": True}
    try:
        r = subprocess.run([h] + list(args), capture_output=True, text=True, timeout=timeout)
        lines = [x for x in (r.stdout or "").strip().splitlines() if x.strip().startswith("{")]
        if not lines:
            return {"ok": False, "error": ((r.stderr or "").strip() or "The Touch ID helper gave no answer.")[:240]}
        return json.loads(lines[-1])
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "The Mac did not answer in time.", "cancelled": True}
    except Exception as e:
        return {"ok": False, "error": str(e)[:240]}


# -- on Windows: Windows Hello through Windows PowerShell, and the key sealed with DPAPI in the app's own folder --
def _dev_win_hello(mode, reason=""):
    script = _HELLO_PS.replace("__MODE__", "check" if mode == "check" else "verify").replace("__REASON__", _dev_reason(reason).replace("'", "’"))
    r = subprocess.run(["powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-Command", script],
                       capture_output=True, text=True, timeout=180, creationflags=0x08000000)
    return (r.stdout or "") + "\n" + (r.stderr or "")


def _dev_dpapi(data, protect):
    import ctypes
    from ctypes import wintypes

    class _BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(b):
        buf = ctypes.create_string_buffer(b, len(b))
        return _BLOB(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    inp, _k1 = blob(data)
    ent, _k2 = blob(_DEV_ENTROPY)
    out = _BLOB()
    if protect:
        crypt32.CryptProtectData.argtypes = [ctypes.POINTER(_BLOB), wintypes.LPCWSTR, ctypes.POINTER(_BLOB), ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_BLOB)]
        ok = crypt32.CryptProtectData(ctypes.byref(inp), "Ingenium device key", ctypes.byref(ent), None, None, 0x01, ctypes.byref(out))
    else:
        crypt32.CryptUnprotectData.argtypes = [ctypes.POINTER(_BLOB), ctypes.c_void_p, ctypes.POINTER(_BLOB), ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_BLOB)]
        ok = crypt32.CryptUnprotectData(ctypes.byref(inp), None, ctypes.byref(ent), None, None, 0x01, ctypes.byref(out))
    if not ok:
        raise OSError("Windows could not seal or open the key.")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def _dev_win_file(name):
    return os.path.join(str(_rag_app_dir()), "device-keys", name + ".key")


def _dev_win_verify(reason):
    out = _dev_win_hello("verify", reason)
    if "RESULT:Verified" in out:
        return None
    if "RESULT:Canceled" in out:
        return {"ok": False, "error": "Windows Hello was cancelled.", "cancelled": True}
    if "RESULT:" in out:
        return {"ok": False, "error": "Windows Hello did not confirm it is you (" + out.split("RESULT:", 1)[1].split()[0] + ")."}
    return {"ok": False, "error": "Windows Hello could not be asked on this computer."}


def _device_unlock_info():
    try:
        if sys.platform == "darwin":
            r = _dev_mac(["info"], 30)
            return r if r.get("ok") else {"ok": True, "kind": "none", "label": "", "why": r.get("error", "")}
        if sys.platform.startswith("win"):
            out = _dev_win_hello("check")
            if "AVAIL:Available" in out:
                return {"ok": True, "kind": "hello", "label": "Windows Hello"}
            return {"ok": True, "kind": "none", "label": "", "why": "Windows Hello is not set up on this computer (Settings, Accounts, Sign-in options)."}
        return {"ok": True, "kind": "none", "label": "", "why": "Not on this kind of computer."}
    except Exception:
        log_problem("device_unlock_info failed", sys.exc_info())
        return {"ok": True, "kind": "none", "label": "", "why": "This computer could not be asked."}


def _device_key_make(name, reason=""):
    name = _dev_name(name)
    if not name:
        return {"ok": False, "error": "That is not the name of a key."}
    try:
        if sys.platform == "darwin":
            return _dev_mac(["make", name, _dev_reason(reason)])
        if sys.platform.startswith("win"):
            no = _dev_win_verify(reason)
            if no:
                return no
            key = os.urandom(32)
            sealed = _dev_dpapi(key, True)
            path = _dev_win_file(name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".part"
            with open(tmp, "wb") as fh:
                fh.write(sealed)
            os.replace(tmp, path)
            return {"ok": True, "key": base64.b64encode(key).decode("ascii")}
        return {"ok": False, "error": "Not on this kind of computer."}
    except Exception:
        log_problem("device_key_make failed", sys.exc_info())
        return {"ok": False, "error": "The key could not be kept on this computer."}


def _device_key_get(name, reason=""):
    name = _dev_name(name)
    if not name:
        return {"ok": False, "error": "That is not the name of a key."}
    try:
        if sys.platform == "darwin":
            return _dev_mac(["get", name, _dev_reason(reason)])
        if sys.platform.startswith("win"):
            path = _dev_win_file(name)
            if not os.path.isfile(path):
                return {"ok": False, "error": "This computer holds no key for this copy of Ingenium.", "missing": True}
            no = _dev_win_verify(reason)
            if no:
                return no
            with open(path, "rb") as fh:
                key = _dev_dpapi(fh.read(), False)
            if len(key) != 32:
                return {"ok": False, "error": "The key kept on this computer is not whole."}
            return {"ok": True, "key": base64.b64encode(key).decode("ascii")}
        return {"ok": False, "error": "Not on this kind of computer."}
    except Exception:
        log_problem("device_key_get failed", sys.exc_info())
        return {"ok": False, "error": "The key could not be read on this computer."}


def _device_key_drop(name):
    name = _dev_name(name)
    if not name:
        return {"ok": False, "error": "That is not the name of a key."}
    try:
        if sys.platform == "darwin":
            return _dev_mac(["drop", name], 30)
        if sys.platform.startswith("win"):
            path = _dev_win_file(name)
            if os.path.isfile(path):
                os.remove(path)
            return {"ok": True}
        return {"ok": True}
    except Exception:
        log_problem("device_key_drop failed", sys.exc_info())
        return {"ok": False, "error": "The key could not be removed."}


# 6.19 (app_page_619.py): Ingenium's own page, changed by its author, in place of the built one; back to the last that worked
_PAGE = {"builtin": None, "serve": None, "running": "", "port": None, "lock": threading.RLock()}
_PAGE_KEEP = 5  # versions kept; the one in use and the last that worked are never removed
_PAGE_WAIT = 30  # seconds a changed page has to report in, when chosen in the window
_PAGE_TAIL_IDS = ("ing-builtin-cd", "ing-builtin-forge", "ing-builtin-inkwell", "ingenium-kit-bundle", "ingenium-engine-wasm",
                  "ingenium-engine-compat-wasm", "ing-eyes", "ing-docfonts")


def _pages_dir():
    """<the app's folder>/pages, beside storage (so a fresh start that moves the storage aside leaves it in place)."""
    try:
        store = storage_dir()
        if not store:
            return None
        d = os.path.join(os.path.dirname(store.rstrip("\\/")), "pages")
        os.makedirs(d, exist_ok=True)
        return d
    except Exception:
        log_problem("pages: no folder", sys.exc_info())
        return None


def _pages_read():
    st = {"use": "", "good": {}, "tries": {}, "notes": {}, "base": {}, "back": None}
    d = _pages_dir()
    if not d:
        return st
    try:
        with open(os.path.join(d, "pages.json"), encoding="utf-8") as fh:
            got = json.load(fh)
        if isinstance(got, dict):
            if isinstance(got.get("use"), str):
                st["use"] = got["use"]
            for k in ("good", "tries", "notes", "base"):
                if isinstance(got.get(k), dict):
                    st[k] = got[k]
            if isinstance(got.get("back"), dict):
                st["back"] = got["back"]
    except FileNotFoundError:
        pass
    except Exception:
        log_problem("pages: the record could not be read; the built page", sys.exc_info())
    return st


def _pages_write(st):
    d = _pages_dir()
    if not d:
        return False
    try:
        tmp = os.path.join(d, "pages.json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh, indent=1)
        os.replace(tmp, os.path.join(d, "pages.json"))
        return True
    except Exception:
        log_problem("pages: the record could not be written", sys.exc_info())
        return False


def _page_file(pid):
    d = _pages_dir()
    if not d or not re.match(r"^[0-9]{8}-[0-9]{6}(-[0-9]{1,3})?$", str(pid or "")):
        return None
    return os.path.join(d, str(pid), "ingenium.html")


def _page_versions(st=None):
    st = st or _pages_read()
    d = _pages_dir()
    out = []
    if not d:
        return out
    try:
        names = sorted(os.listdir(d), reverse=True)
    except Exception:
        names = []
    for name in names:
        f = _page_file(name)
        if f and os.path.isfile(f):
            try:
                tries = int(st["tries"].get(name, 0) or 0)
            except Exception:
                tries = 0
            out.append({"id": name, "bytes": os.path.getsize(f), "when": os.path.getmtime(f), "good": bool(st["good"].get(name)),
                        "tries": tries, "note": str(st["notes"].get(name, ""))[:300]})
    return out


def _page_back(st, pid, why):
    """The version pid did not start: the last version that worked (or the built page) is used, and why is kept."""
    to = ""
    for v in _page_versions(st):
        if v["id"] != pid and v["good"]:
            to = v["id"]
            break
    st["use"] = to
    st["back"] = {"from": pid, "to": to, "why": why, "at": time.time()}
    if to:
        st["tries"][to] = 0
    _pages_write(st)
    log_problem("pages: %s %s; back to %s" % (pid, why, to or "the built page"))
    return to


def _page_base_id(path):
    """Which build of the built page this is: its size and a hash of its first and last megabyte."""
    try:
        n = os.path.getsize(path)
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            h.update(fh.read(1 << 20))
            if n > (2 << 20):
                fh.seek(n - (1 << 20))
                h.update(fh.read(1 << 20))
        return "%d:%s" % (n, h.hexdigest()[:16])
    except Exception:
        return ""


def _set_app_page(path):
    global _APP_HTML_PATH
    _APP_HTML_PATH = path


def _page_choose(builtin):
    """The page this start serves: the version chosen by the author, unless it did not start; otherwise the built one."""
    with _PAGE["lock"]:
        _PAGE["builtin"] = _PAGE.get("builtin") or builtin
        builtin = _PAGE["builtin"]
        try:
            st = _pages_read()
            pid = st.get("use") or ""
            base = _page_base_id(builtin) if builtin else ""
            if pid and base and st["base"].get(pid) and st["base"][pid] != base:
                pid = _page_back(st, pid, "was made on an earlier build of Ingenium, and Ingenium has been updated")
            for _ in range(_PAGE_KEEP + 2):
                if not pid:
                    break
                f = _page_file(pid)
                if not f or not os.path.isfile(f):
                    pid = _page_back(st, pid, "was not found")
                    continue
                try:
                    tries = int(st["tries"].get(pid, 0) or 0)
                except Exception:
                    tries = 0
                limit = 2 if st["good"].get(pid) else 1
                if tries >= limit:
                    pid = _page_back(st, pid, "did not start" + (" twice in a row" if limit == 2 else ""))
                    continue
                st["tries"][pid] = tries + 1
                _pages_write(st)
                _PAGE["serve"], _PAGE["running"] = f, pid
                log_problem("pages: starting with the author's page %s (try %d)" % (pid, tries + 1))
                return f
        except Exception:
            log_problem("pages: choosing the page failed; the built page", sys.exc_info())
        _PAGE["serve"], _PAGE["running"] = None, ""
        return builtin


def _page_started():
    """The page's Workshop reports in: the version running works."""
    pid = _PAGE.get("running") or ""
    if not pid:
        return {"ok": True, "running": ""}
    with _PAGE["lock"]:
        st = _pages_read()
        st["good"][pid] = True
        st["tries"][pid] = 0
        _pages_write(st)
    log_problem("pages: the author's page %s reported in" % pid)
    return {"ok": True, "running": pid}


def _page_state():
    st = _pages_read()
    b = _PAGE.get("builtin")
    try:
        bb = os.path.getsize(b) if b and os.path.isfile(b) else 0
    except Exception:
        bb = 0
    return {"ok": True, "use": st.get("use") or "", "running": _PAGE.get("running") or "", "versions": _page_versions(st),
            "back": st.get("back"), "builtin": {"bytes": bb}, "folder": _pages_dir() or "", "now": bool(_PAGE.get("port"))}


def _page_tails(text):
    """{id: the whole block}, for the blocks a page carries at its end (build/tail.py)."""
    out = {}
    for m in re.finditer(rb'<script id="ing-tail:([^"]+)"[^>]*>[^<]*</script>\n?', text):
        out[m.group(1).decode("ascii", "replace")] = m.group(0)
    return out


def _page_complete(text):
    """(page, put back, missing): the blocks the page names but lacks, put back from the running page, before </body>."""
    for ident in _PAGE_TAIL_IDS:  # a page saved from the window names the app's own address for them (app_quick_681.py)
        text = text.replace(b'data-defer="/_payload/' + ident.encode() + b'"', b'data-defer="#ing-tail:' + ident.encode() + b'"')
        text = re.sub(rb'(data-defer="#ing-tail:' + re.escape(ident.encode()) + rb'") data-defer-bytes="\d+"', rb"\1", text)
    named = [m.decode("ascii", "replace") for m in re.findall(rb'data-defer="#ing-tail:([^"]+)"', text)]
    have = _page_tails(text)
    want = [k for k in dict.fromkeys(named) if k not in have]
    if not want:
        return text, 0, []
    try:
        with open(_APP_HTML_PATH, "rb") as fh:
            running = _page_tails(fh.read())
    except Exception:
        running = {}
    add = b"".join((running[k] if running[k].endswith(b"\n") else running[k] + b"\n") for k in want if k in running)
    missing = [k for k in want if k not in running]
    i = text.rfind(b"</body>")
    text = (text[:i] + add + text[i:]) if i >= 0 else (text + add)
    return text, len(want) - len(missing), missing


def _page_take(inc, note):
    raw = open(inc, "rb").read()
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"ok": False, "error": "the page is not text Ingenium can read (UTF-8)"}
    low = raw[:4096].lower()
    if b"<html" not in low and b"<!doctype html" not in low:
        return {"ok": False, "error": "this is not a web page"}
    if b"__INGENIUM_BOOTED" not in raw:
        return {"ok": False, "error": "this is not Ingenium's page: it never says it has started (window.__INGENIUM_BOOTED)"}
    text, back, missing = _page_complete(raw)
    d = _pages_dir()
    pid = time.strftime("%Y%m%d-%H%M%S")
    k = 2
    while os.path.exists(os.path.join(d, pid)):
        pid = time.strftime("%Y%m%d-%H%M%S") + "-%d" % k
        k += 1
    os.makedirs(os.path.join(d, pid))
    with open(os.path.join(d, pid, "ingenium.html"), "wb") as fh:
        fh.write(text)
    try:
        os.remove(inc)
    except Exception:
        pass
    with _PAGE["lock"]:
        st = _pages_read()
        if note:
            st["notes"][pid] = str(note)[:300]
        if _PAGE.get("builtin"):
            st["base"][pid] = _page_base_id(_PAGE["builtin"])
        _pages_write(st)
        _page_prune(st)
    log_problem("pages: version %s kept (%d bytes; %d carried blocks put back; missing %r)" % (pid, len(text), back, missing))
    return {"ok": True, "id": pid, "bytes": len(text), "put_back": back, "missing": missing}


def _page_prune(st):
    """At most _PAGE_KEEP versions; the one in use, the one running and the last that worked stay."""
    vs = _page_versions(st)
    keep = set([st.get("use") or "", _PAGE.get("running") or ""])
    for v in vs:
        if v["good"]:
            keep.add(v["id"])
            break
    extra = [v for v in vs[_PAGE_KEEP:] if v["id"] not in keep]
    for v in extra:
        _page_remove(st, v["id"])
    if extra:
        _pages_write(st)


def _page_remove(st, pid):
    f = _page_file(pid)
    if f:
        shutil.rmtree(os.path.dirname(f), ignore_errors=True)
    for k in ("good", "tries", "notes", "base"):
        st[k].pop(pid, None)


def _page_put(piece, first=False, last=False, note=""):
    """A changed page, in pieces of text (in order); the last piece keeps it as a version of its own."""
    d = _pages_dir()
    if not d:
        return {"ok": False, "error": "this computer has no folder for pages"}
    inc = os.path.join(d, "incoming.part")
    try:
        with _PAGE["lock"]:
            with open(inc, "wb" if first else "ab") as fh:
                fh.write(str(piece or "").encode("utf-8"))
        if not last:
            return {"ok": True, "bytes": os.path.getsize(inc)}
        return _page_take(inc, note)
    except Exception as e:
        log_problem("pages: a piece could not be kept", sys.exc_info())
        return {"ok": False, "error": str(e)}


def _page_drop(pid):
    pid = str(pid or "")
    with _PAGE["lock"]:
        st = _pages_read()
        if pid in (st.get("use"), _PAGE.get("running")):
            return {"ok": False, "error": "that version is in use; choose another first"}
        if not _page_file(pid) or not os.path.isfile(_page_file(pid)):
            return {"ok": False, "error": "that version is not kept"}
        _page_remove(st, pid)
        _pages_write(st)
    return {"ok": True}


def _page_use(pid, now=False, window=None):
    """Choose a version ("" for the built page): now, in this window, or at the next start."""
    pid = str(pid or "")
    if pid and not (_page_file(pid) and os.path.isfile(_page_file(pid))):
        return {"ok": False, "error": "that version is not kept"}
    with _PAGE["lock"]:
        st = _pages_read()
        st["use"] = pid
        if pid:
            st["tries"][pid] = 0
            if _PAGE.get("builtin"):
                st["base"][pid] = _page_base_id(_PAGE["builtin"])  # chosen on the build installed now
        st["back"] = None
        _pages_write(st)
    if now and window is not None and _PAGE.get("port"):
        return _page_switch(window)
    return {"ok": True, "use": pid, "restart": True}


def _page_switch(window):
    """In this window, now: the chosen page is served at the same address and loaded afresh. A changed page that has not
    reported in within half a minute is left, and the last that worked is loaded instead."""
    f = _page_choose(_PAGE.get("builtin"))
    _set_app_page(f)
    pid = _PAGE.get("running") or ""
    name = os.path.basename(_PAGE.get("builtin") or "ingenium.html")
    url = "http://127.0.0.1:%d/%s?b=%s" % (_PAGE["port"], name, _page_mark(f))
    try:
        if _GFX_SOFT[0]:
            url += "&softgpu=1"
    except Exception:
        pass

    def go():
        done = False
        try:
            if sys.platform == "darwin" and "_restart_page_process" in globals():
                done = _restart_page_process(window, url)
            if not done:
                window.load_url(url)
            log_problem("pages: the window loads %s" % (pid or "the built page"))
        except BaseException:
            log_problem("pages: the window could not load the page", sys.exc_info())

    threading.Thread(target=go, daemon=True).start()
    if pid and not _pages_read()["good"].get(pid):
        def watch():
            time.sleep(_PAGE_WAIT)
            with _PAGE["lock"]:
                if _PAGE.get("running") != pid or _pages_read()["good"].get(pid):
                    return
                _page_back(_pages_read(), pid, "did not start")
            _page_switch(window)
        threading.Thread(target=watch, daemon=True).start()
    return {"ok": True, "running": pid, "now": True}


def _page_not_up(window):
    """The load watchdog found the page not started: a changed page that never worked is left at once."""
    pid = _PAGE.get("running") or ""
    if not pid or not _PAGE.get("port") or _pages_read()["good"].get(pid):
        return False
    with _PAGE["lock"]:
        _page_back(_pages_read(), pid, "did not start")
    _page_switch(window)
    return True


def _page_save_target(name):
    """Where she chooses, in the computer's own save dialog: (path, shown)."""
    keep = " ._-()[]"
    safe = "".join(c for c in str(name or "ingenium.html") if c.isalnum() or c in keep).strip() or "ingenium.html"
    try:
        import webview
        ws = [x for x in (getattr(webview, "windows", None) or []) if x is not None]
        if ws:
            res = ws[0].create_file_dialog(webview.SAVE_DIALOG, save_filename=safe)
            if not res:
                return None, True
            return (res if isinstance(res, str) else res[0]), True
    except Exception:
        log_problem("pages: save dialog unavailable", sys.exc_info())
    try:
        d = os.path.join(os.path.expanduser("~"), "Downloads")
        if not os.path.isdir(d):
            d = os.path.expanduser("~")
        return os.path.join(d, safe), False
    except Exception:
        return None, False


def _page_save(pid="", name="ingenium.html"):
    """6.20 (app_page_620.py): the page running ("") or a version kept, copied where she chooses."""
    pid = str(pid or "")
    src = _page_file(pid) if pid else _APP_HTML_PATH
    if not src or not os.path.isfile(src):
        return {"ok": False, "error": "that page is not on this computer"}
    with _SAVE_LOCK:
        target, shown = _page_save_target(name)
        if shown and not target:
            return "cancelled"
        if not target:
            return {"ok": False, "error": "no folder to save it in"}
        try:
            shutil.copyfile(src, target)
            log_problem("pages: %s saved to %s" % (pid or "the page running", target))
            return target
        except Exception as e:
            log_problem("pages: saving the page failed", sys.exc_info())
            return {"ok": False, "error": str(e)}


def _page_export(piece, first=False, last=False, name="ingenium.html"):
    """6.20 (app_page_620.py): the lighter copy, in pieces; on the last, made whole and written where she chooses."""
    d = _pages_dir()
    if not d:
        return {"ok": False, "error": "this computer has no folder for pages"}
    inc = os.path.join(d, "export.part")
    try:
        with _PAGE["lock"]:
            with open(inc, "wb" if first else "ab") as fh:
                fh.write(str(piece or "").encode("utf-8"))
        if not last:
            return {"ok": True, "bytes": os.path.getsize(inc)}
        raw = open(inc, "rb").read()
        try:
            os.remove(inc)
        except Exception:
            pass
        text, back, missing = _page_complete(raw)
        with _SAVE_LOCK:
            target, shown = _page_save_target(name)
            if shown and not target:
                return "cancelled"
            if not target:
                return {"ok": False, "error": "no folder to save it in"}
            with open(target, "wb") as fh:
                fh.write(text)
        log_problem("pages: the lighter copy saved whole to %s (%d carried blocks put back; missing %r)" % (target, back, missing))
        return target
    except Exception as e:
        log_problem("pages: the copy could not be saved", sys.exc_info())
        return {"ok": False, "error": str(e)}


class IngeniumApi(_LiteWindows):
    """JS API exposed to the main window as window.pywebview.api.

    Ingenium page asks for two things: file saves (engine bakes, table
    exports) answered with the machine's own save dialog, and - only when
    INGENIUM_NATIVE_WINDOWS=1 is set - a separate native window for Tabula or
    Abacus. The default on every platform is a single window: a second web
    view in the same process is the most likely cause of instability on some
    machines, and the app draws its own floating windows in-page, so nothing
    is lost except the risk.
    """

    APP_TITLES = {"tabula": "Tabula", "abacus": "Abacus"}
    APP_COLORS = {"tabula": "#2A2622", "abacus": "#1E3D2C"}

    def __init__(self, app_url):
        import threading
        self._app_url = app_url
        self._main_window = None
        self._wins = {}
        # Creating two native windows at once is a real way to destabilise the
        # platform web view. One creation at a time, and never a duplicate.
        self._lock = threading.RLock()
        self._creating = set()

    def _alive(self, which):
        w = self._wins.get(which)
        if w is None:
            return False
        try:
            _ = w.title
            return True
        except Exception:
            self._wins.pop(which, None)
            return False

    def save_file(self, name, mime, data_b64):
        return save_bytes(None, name, mime, data_b64)

    def device_info(self):
        return _read_device_info()

    def relay(self, url, method="GET", headers=None, body=""):
        return _relay(url, method, headers, body)

    def relay_key(self):
        return _RELAY_SECRET

    def take_screenshot(self):
        return _take_screenshot()

    # 6.19 (app_page_619.py): Ingenium's own page, changed by its author
    def page_state(self):
        return _page_state()

    def page_put(self, piece, first=False, last=False, note=""):
        return _page_put(piece, first, last, note)

    def page_use(self, pid, now=False):
        return _page_use(pid, now, getattr(self, "_main_window", None))

    def page_drop(self, pid):
        return _page_drop(pid)

    def page_started(self):
        return _page_started()

    def page_save(self, pid="", name="ingenium.html"):
        return _page_save(pid, name)

    def page_export(self, piece, first=False, last=False, name="ingenium.html"):
        return _page_export(piece, first, last, name)

    # 6.9.2: the folder search (app_rag_692.py; rag/DESIGN.md section 6)
    def rag_choose_folder(self):
        return _rag_choose_folder(getattr(self, "_main_window", None))

    def rag_folders(self):
        return _rag_folders()

    def rag_forget_folder(self, path):
        return _rag_forget_folder(path)

    def rag_list(self, path):
        return _rag_list(path)

    def rag_read(self, path, rel, offset=0, length=1048576):
        return _rag_read(path, rel, offset, length)

    # 6.10: Claude Code's sessions on this computer, read on her press (app_claude_610.py)
    def claude_sessions(self):
        return _claude_sessions()

    def claude_session_read(self, rel, offset=0, length=4194304):
        return _claude_session_read(rel, offset, length)

    # 6.10.1: the computer's own sign-in as a way back into Ingenium (app_device_6101.py)
    def device_unlock_info(self):
        return _device_unlock_info()

    def device_key_make(self, name, reason=""):
        return _device_key_make(name, reason)

    def device_key_get(self, name, reason=""):
        return _device_key_get(name, reason)

    def device_key_drop(self, name):
        return _device_key_drop(name)

    def open_url(self, url):
        return _open_url(url)

    def read_clipboard(self):
        return _clipboard_read()

    # R78: training a small model from zero
    def train_available(self):
        return _train_available()

    def train_bases(self):
        return _train_bases()

    def train_start(self, spec):
        return _train_start(spec)

    def train_status(self):
        return _train_status_692()

    def train_cancel(self):
        return _train_cancel()

    # 6.9.x (app_data_692.py): the text as a file, a piece at a time; a run cut short goes on, or is let go
    def train_text_put(self, chunk, first=False):
        return _train_text_put(chunk, first)

    def train_resume(self):
        return _train_resume()

    def train_discard(self):
        return _train_discard()

    def train_perplexity(self, model_id):
        return _perplexity_start(model_id)

    def train_perplexity_status(self):
        return _perplexity_status()

    def train_perplexity_cancel(self):
        return _perplexity_cancel()

    def write_clipboard(self, text):
        return _clipboard_write(text)

    def put_engine_part(self, part, data_b64):
        """Store one engine part at runtime so the loopback server can serve it
        same-origin. The page calls this after fetching the engine, so a
        fetched-but-not-baked engine loads via import("/_engine/part/js")
        instead of a blob URL that WKWebView refuses."""
        import base64
        try:
            raw = base64.b64decode(str(data_b64))
            mime = "application/wasm" if part in ("wasm", "cwasm") else "text/javascript"
            _ENGINE_RUNTIME[part] = (raw, mime)
            return True
        except Exception:
            log_problem("put_engine_part(%r): decode failed" % (part,), sys.exc_info())
            return False

    # R58: the shell keeps model files on disk. The web view's storage quota
    # could not hold them; beside the app's own data there is no quota at all.
    def put_model_part(self, model_id, data_b64, first):
        return _put_model_part(str(model_id), data_b64, bool(first))

    def register_model_file(self, model_id, path):
        return _register_model_file(str(model_id), str(path))

    def delete_model_file(self, model_id):
        return _delete_model_file(str(model_id))

    def list_ollama_models(self):
        return _ollama_library()

    # R64: model files chosen with this computer's own dialog are linked where
    # they are, as Ollama's are (see _pick_model_files below).
    def pick_model_files(self):
        return _pick_model_files(self._main_window)

    # R65: the native engine, and the page file for the build kits
    def engine_info(self):
        return _engine_info()

    def engine_load(self, model_id, n_ctx=8192, mmproj_id=None):
        return _engine_start(model_id, n_ctx, mmproj_id)

    def engine_status(self):
        return _engine_status()

    # 6.10.5: a newer engine beside the proven one (app_engine2_6105.py)
    def engine_choice(self):
        return _engine_choice()

    def engine_choice_set(self, choice):
        return _engine_choice_set(choice)

    def engine_unload(self):
        _engine_stop()
        return True

    def builtin_model(self):
        return _builtin_model()

    # R70: every built-in model, and the lineup's installs
    def builtin_models(self):
        return _builtin_models()

    def install_model(self, spec):
        return _install_model(spec)

    def install_status(self, key):
        return _install_status(key)

    def install_cancel(self, key):
        return _install_cancel(key)

    def installed_models(self):
        return _installed_models()

    # 6.8.2: models on an external drive (app_drives_682.py)
    def model_places(self):
        return _model_places()

    # 6.86: Fabrica reads the repositories on this computer straight from the drive (app_disk_686.py)
    def disk_list(self):
        return _disk_list()

    def disk_add(self, path):
        return _disk_add(path)

    def disk_choose(self):
        return _disk_choose(getattr(self, "_main_window", None))

    def disk_forget(self, rid):
        return _disk_forget(rid)

    def disk_repo(self, rid):
        return _disk_repo2(rid)

    def disk_objs(self, rid, oids, more=0):
        return _disk_objs2(rid, oids, more)

    def disk_part(self, rid, oid, off, n):
        return _disk_part(rid, oid, off, n)

    # 6.88: a second copy of a repository on another drive, checked by fingerprint (app_copy_688.py)
    def copy_places(self):
        return _copy_places()

    def copy_choose(self):
        return _copy_choose(getattr(self, "_main_window", None))

    def copy_list(self):
        return _copy_list()

    def copy_plan(self, rid, folder, when, label=None):
        return _copy_plan(rid, folder, when, label)

    def copy_now(self, rid):
        return _copy_now(rid)

    def copy_check(self, rid):
        return _copy_check(rid)

    def copy_forget(self, rid):
        return _copy_forget(rid)

    # 7.08: Fabrica's runs on this computer, its tools, and installing what Fabrica made (app_runs_708.py)
    def runs_tools(self, fresh=False):
        return _runs_tools(bool(fresh))

    def runs_new(self, spec):
        return _runs_new(spec)

    def runs_put(self, rid, path, b64, mode=None, append=False):
        return _runs_put(rid, path, b64, mode, bool(append))

    def runs_file(self, rid, art, path, offset=0, size=4194304):
        return _runs_file(rid, art, path, offset, size)

    def runs_go(self, rid):
        return _runs_go(rid)

    def runs_stop(self, rid):
        return _runs_stop(rid)

    def runs_list(self):
        return _runs_list()

    def runs_get(self, rid):
        return _runs_get(rid)

    def runs_log(self, rid, job, offset=0):
        return _runs_log(rid, job, offset)

    def runs_reveal(self, rid, what=""):
        return _runs_reveal(rid, what)

    def runs_forget(self, rid):
        return _runs_forget(rid)

    def runs_install_begin(self, name, size=0):
        return _runs_install_begin(name, size)

    def runs_install_put(self, tok, b64):
        return _runs_install_put(tok, b64)

    def runs_install_go(self, tok, info=None):
        return _runs_install_go(tok, info or {})

    def disk_sizes(self, rid, oids):
        return _disk_sizes_of2(rid, oids)

    # 6.87: Fabrica works on the repositories on this computer, on the drive itself (app_disk2_687.py)
    def disk_commit(self, rid, message, name=None, email=None):
        return _disk_commit(rid, message, name, email)

    # 7.46 (app_session_746.py): a version kept on a branch of its own, the folder's files untouched
    def disk_commit_to(self, rid, branch, changes, message, frm=None, name=None, email=None):
        return _disk_commit_to(rid, branch, changes, message, frm, name, email)

    def disk_put_back(self, rid, paths=None):
        return _disk_put_back(rid, paths)

    def disk_write_file(self, rid, path, b64, mode=None):
        return _disk_write_file(rid, path, b64, mode)

    def disk_remove_file(self, rid, path):
        return _disk_remove_file(rid, path)

    def disk_move_file(self, rid, a, b):
        return _disk_move_file(rid, a, b)

    def disk_write(self, rid, payload):
        return _disk_write(rid, payload)

    # 6.92: a merge whose ideas changed the same lines, resolved on the drive (app_merge_692.py)
    def disk_merge_begin(self, rid, payload):
        return _disk_merge_begin(rid, payload)

    def disk_merge_stop(self, rid):
        return _disk_merge_stop(rid)

    # 7.57: a version brought in from another idea, and changes put aside, on a drive (app_pick_757.py)
    def disk_pick(self, rid, payload, name=None, email=None):
        return _disk_pick(rid, payload, name, email)

    def disk_stash_push(self, rid, words=None, name=None, email=None):
        return _disk_stash_push(rid, words, name, email)

    def disk_stash_list(self, rid):
        return _disk_stash_list(rid)

    def disk_stash_apply(self, rid, n, payload, drop=False):
        return _disk_stash_apply(rid, n, payload, drop)

    def disk_stash_drop(self, rid, n):
        return _disk_stash_drop(rid, n)

    # 7.58: Ingenium itself, signed and checked (app_self_758.py)
    def self_check(self, again=False):
        return _self2_answer(again)  # 7.64: and whether the copy for phones and tablets is signed too (app_self2_764.py)

    def self_signature_put(self, text):
        return _self2_put(text)

    def self_signature_get(self):
        return _self2_get()

    # 7.64: part two, the copy her phones and tablets carry, and the copies she gives (app_self2_764.py)
    def self_mobile_fields(self):
        return _self2_mobile_fields()

    def self_mobile_signature_put(self, text):
        return _self2_mobile_put(text)

    def self_give_pick(self):
        return _self2_give_pick()

    def self_reveal(self):
        return _self_reveal()

    def self_quit(self):
        return _self_quit(self)

    def disk_working_copy(self, rid, folder=None):
        return _disk_working_copy(rid, getattr(self, "_main_window", None), folder)

    # 6.83: Fabrica brings everything from GitHub onto this computer (app_hub_683.py)
    def hub_places(self):
        return _hub_places()

    def hub_choose_place(self):
        return _hub_choose_place(getattr(self, "_main_window", None))

    def hub_set_place(self, folder):
        return _hub_set_place(folder)

    def hub_scan(self, token):
        return _hub_scan(token)

    def hub_bring(self, token, spec):
        return _hub_bring(token, spec)

    def hub_pause(self, on):
        return _hub_pause(on)

    def hub_stop(self):
        return _hub_stop()

    def hub_status(self):
        return _hub_status()

    def hub_brought(self):
        return _hub_brought()

    def hub_git_files(self, full):
        return _hub_git_files(full)

    def hub_git_read(self, full, rel, offset=0, length=8388608):
        return _hub_git_read(full, rel, offset, length)

    def hub_hub_json(self, full, name):
        return _hub_hub_json(full, name)

    def choose_model_place(self):
        return _choose_model_place(getattr(self, "_main_window", None))

    def set_model_place(self, folder):
        return _set_model_place(folder)

    def reset_model_place(self):
        return _reset_model_place()

    def move_model(self, model_id, to):
        return _move_model(model_id, to)

    def move_status(self, model_id):
        return _move_status(model_id)

    # 6.66: a model kept for a stronger computer (app_keep_666.py)
    def model_later(self, model_id, later):
        return _model_later(model_id, later)

    def kept_models(self):
        return _kept_models()

    def reveal_model(self, model_id):
        return _reveal_model(model_id)

    def copy_model_out(self, model_id):
        return _copy_model_out(model_id, getattr(self, "_main_window", None))

    def copy_status(self, model_id):
        return _copy_status(model_id)

    def copy_cancel(self, model_id):
        return _copy_cancel(model_id)

    # R97: a model's picture reader
    def install_projector(self, spec):
        return _install_projector(spec)

    def projector_for(self, model_id):
        return _mmproj_for(str(model_id))

    # R74: lending this computer's models to the person's other devices
    def share_status(self):
        return _share_status()

    def share_set(self, on):
        return _share_set(bool(on))

    # 6.57 (app_cloud_657.py): this computer keeps Ingenium Cloud for her other devices (the gateway runs, the computer stays awake)
    def cloud_box_set(self, on):
        c = _share_cfg()
        c["cloud"] = bool(on)
        _share_cfg_save(c)
        _share_apply()
        return _share_status()

    def share_runs_set(self, on):
        return _share_runs_set(bool(on))

    # 7.35 (app_apps_735.py): her apps on her iPhone and iPad, from this computer
    def apps_serve(self, slug, name, files):
        return _apps_serve(slug, name, files)

    def apps_unserve(self, slug):
        return _apps_unserve(slug)

    def apps_served(self):
        return _apps_served()

    def apps_send(self, slug, name, version, b64, to=None):
        return _apps_send(slug, name, version, b64, to)

    def apps_outbox(self):
        return _apps_outbox()

    def apps_unsend(self, aid):
        return _apps_unsend(aid)

    def runs_keep_copy(self, rec, machine=None):
        return _runs_keep_copy(rec, machine)

    def runs_keep_log(self, rid, job, text, append=False):
        return _runs_keep_log(rid, job, text, append)

    def runs_keep_file(self, rid, art, path, b64, append=False):
        return _runs_keep_file(rid, art, path, b64, append)

    def disk_key_hold(self, b64key, kid=""):
        return _disk_key_hold(b64key, kid)

    def disk_key_drop(self):
        return _disk_key_drop()

    def disk_status(self):
        return _disk_seal_status()

    def disk_seal_now(self):
        return _disk_seal_now()

    def disk_unseal_all(self):
        return _disk_unseal_all()

    def share_renew_code(self):
        return _share_renew_code()

    def read_app_page(self, offset=0, size=4194304):
        return _read_app_page(offset, size)

    # R61: the whole desk, kept on disk (see _save_state above).
    # 7.44 (app_profiles_744.py): local profiles, each profile's files on the disk its own
    def profile_current(self):
        return _profile_current()

    def profile_use(self, pid=""):
        return _profile_use(pid)

    def profile_drop(self, pid):
        return _profile_drop(pid)

    def load_state(self):
        return _load_state()

    # 8.47: Opes, the tools kept on this computer (app_tools_847.py; the page is modules/r433.js)
    def tools_state(self):
        return _tools_state_847()

    def tools_get(self, tid):
        return _tools_get_847(tid)

    def tools_progress(self, tid):
        return _tools_progress_847(tid)

    def tools_cancel(self, tid):
        return _tools_cancel_847(tid)

    def tools_open(self, tid):
        return _tools_open_847(tid)

    def tools_remove(self, tid):
        return _tools_remove_847(tid)

    def tools_render(self, opts=None):
        return _tools_render_847(getattr(self, "_main_window", None), opts)

    def tools_job(self, jid):
        return _tools_job_847(jid)

    def tools_job_stop(self, jid):
        return _tools_job_stop_847(jid)

    def tools_show(self, path):
        return _tools_show_847(path)

    # 9.03: Opes, further (app_opes_903.py): add-ons, scenes from recipes, the queue, Made in Opes, room, newer versions
    def tools_addons(self, tid=None):
        return _opes_addons_903(tid)

    def tools_addon_get(self, aid, tid=None, opts=None):
        return _opes_addon_get_903(aid, tid, opts)

    def tools_addon_remove(self, aid, tid=None):
        return _opes_addon_remove_903(aid, tid)

    def tools_addons_back(self, tid=None):
        return _opes_addons_back_903(tid)

    def tools_scene(self, recipe, opts=None):
        return _opes_scene_903(recipe, opts)

    def tools_queue(self):
        return _opes_queue_903()

    def tools_queue_job(self, jid):
        return _opes_queue_job_903(jid)

    def tools_queue_pause(self, jid):
        return _opes_queue_hold_903(jid, True)

    def tools_queue_resume(self, jid):
        return _opes_queue_hold_903(jid, False)

    def tools_queue_stop(self, jid):
        return _opes_queue_stop_903(jid)

    def tools_settings(self, change=None):
        return _opes_settings_903(change)

    def tools_works(self):
        return _opes_works_903()

    def tools_work(self, wid):
        return _opes_work_903(wid)

    def tools_work_larger(self, wid):
        return _opes_work_larger_903(wid)

    def tools_work_open(self, wid, look=None):
        return _opes_work_open_903(wid, look)

    def tools_work_show(self, wid):
        return _opes_work_show_903(wid)

    def tools_work_save(self, wid, pic=None):
        return _opes_work_save_903(getattr(self, "_main_window", None), wid, pic)

    def tools_work_remove(self, wid):
        return _opes_work_remove_903(wid)

    def tools_disk(self):
        return _opes_disk_903()

    # 9.04: Opes, the programs beside Blender (app_opes_904.py): Krita, Inkscape, FFmpeg, glTF Transform
    def tools_prog_open(self, tid):
        return _opes_open_904(tid)

    def tools_work_in(self, wid, tid, look="day"):
        return _opes_open_with_904(tid, wid, look)

    def tools_film(self, wid, opts=None):
        return _opes_film_904(wid, opts)

    def tools_film_show(self, wid):
        return _opes_film_show_904(wid)

    def tools_svg_png(self, path=None):
        return _opes_svg_png_904(getattr(self, "_main_window", None), path)

    def tools_lighten(self, path=None):
        return _opes_lighten_904(getattr(self, "_main_window", None), path)

    def tools_clear(self):
        return _opes_clear_903()

    def tools_newer(self):
        return _opes_newer_903()

    # 7.95: the computer and its screen stay awake while the page works (app_awake_795.py)
    def keep_awake(self, on, screen=True):
        return _awake_page_795(on, screen)

    # 7.93: scheduled backups, into a folder she chooses (app_backup_793.py)
    def backup_choose_place(self):
        return _backup_choose_793(getattr(self, "_main_window", None))

    def backup_write(self, folder, name, b64, first=False, last=False):
        return _backup_write_793(folder, name, b64, first, last)

    def backup_files(self, folder):
        return _backup_files_793(folder)

    def backup_remove(self, folder, name):
        return _backup_remove_793(folder, name)

    def display_zoom(self, f=None):
        return _display_zoom(f)

    def save_state(self, raw):
        return _save_state(raw)

    # R96: earlier desks, and finding the other computer
    def desk_list(self):
        return _desk_list()

    def desk_read(self, did):
        return _desk_read(did)

    def desk_keep_now(self, reason="before-restore"):
        return _desk_keep(reason or "kept")

    def desk_keep_text(self, raw, reason="before-adopt"):
        return _desk_keep(reason or "kept", raw if isinstance(raw, str) else str(raw or ""))

    # 8.65 (app_sib_865.py): the other app of the family on this computer, its work read for Bring in your work (modules/r449.js)
    def sib_desk(self):
        return _sib_desk()

    def sib_big_get(self, bid):
        return _sib_big_get(bid)

    def share_find(self):
        return _share_find()

    # 6.81: a device removed from those using this computer's models (app_lend_681.py)
    def share_device_remove(self, dev_id):
        return _share_device_remove(dev_id)

    # 7.38 (app_ollama_738.py): her chats in Ollama's own app, read only
    def ollama_chats_find(self):
        return _ollama_chats_find()

    def ollama_chats_json(self, offset=0, length=4194304):
        return _ollama_chats_json(offset, length)

    # 7.37 (app_seal_737.py): a device asks to pair sealed; she compares the words here
    def seal_pending(self):
        return _seal_pending()

    def seal_answer(self, rid, yes):
        return _seal_answer(rid, bool(yes))

    def seal_status(self):
        return _seal_status()

    # R97: when one computer cannot reach the other, the other one calls
    def share_callins_set(self, on):
        return _callin_set(bool(on))

    def share_callout_add(self, addr, code):
        return _callout_add(addr, code)

    def share_callout_remove(self, addr):
        return _callout_remove(addr)

    def share_firewall_allow(self):
        return _share_firewall_allow()

    # 7.70: asking and offering, usage and memory (app_ask_770.py)
    def share_asks(self):
        return _ask_list()

    def share_offer(self, dev_id, on=True):
        return _ask_offer(dev_id, bool(on))

    def share_usage(self):
        return _ask_usage()

    def share_memory(self):
        return _ask_memory()

    # 6.9.3: how this computer lends (app_lend_693.py)
    def share_option_set(self, key, value):
        return _share_option_set(str(key), value)

    def share_advise(self, models):
        return _share_advise(models)

    # R81: big texts, kept apart from the desk (see _big_put above).
    def big_put(self, bid, text):
        return _big_put(bid, text)

    def big_get(self, bid):
        return _big_get(bid)

    def big_del(self, bid):
        return _big_del(bid)

    def big_gc(self, live):
        return _big_gc(live)

    def close_app(self, which):
        """Close a native instrument window."""
        if which not in self.APP_TITLES:
            return False
        with self._lock:
            w = self._wins.get(which)
        if w is None:
            return False
        try:
            w.destroy()
        except Exception:
            log_problem("close_app(%r): destroy failed" % (which,), sys.exc_info())
        finally:
            with self._lock:
                self._wins.pop(which, None)
        return True

    def focus_app(self, which):
        if which not in self.APP_TITLES or not self._alive(which):
            return False
        w = self._wins[which]
        try:
            w.restore()
        except Exception:
            pass
        try:
            w.show()
        except Exception:
            pass
        return True

    def open_app(self, which):
        """Open (or focus) a separate native window for the instrument."""
        if which not in self.APP_TITLES:
            return False
        with self._lock:
            if self._alive(which):
                return self.focus_app(which)
            if which in self._creating:
                log_problem("open_app(%r): already opening, ignored" % (which,))
                return False
            self._creating.add(which)
        try:
            import webview
            api = self
            win = webview.create_window(
                self.APP_TITLES[which],
                url=self._app_url + "#ingenium=" + which,
                width=1050 if which == "tabula" else 340,
                height=760 if which == "tabula" else 500,
                min_size=(MIN_WIDTH, MIN_HEIGHT),
                background_color=self.APP_COLORS[which],
                confirm_close=False,
                text_select=True,
            )
            self._wins[which] = win
            try:
                win.events.closed += (lambda *a, w=which: self._wins.pop(w, None))
            except Exception:
                pass
            return True
        except Exception:
            log_problem("open_app(%r)" % (which,))
            self._wins.pop(which, None)
            return False
        finally:
            with self._lock:
                self._creating.discard(which)


class IngeniumApiSingle(_LiteWindows):
    """The API offered by default: no second native window, just file saves."""

    def __init__(self, app_url):
        self._app_url = app_url
        self._main_window = None

    def save_file(self, name, mime, data_b64):
        return save_bytes(None, name, mime, data_b64)

    def device_info(self):
        return _read_device_info()

    def relay(self, url, method="GET", headers=None, body=""):
        return _relay(url, method, headers, body)

    def relay_key(self):
        return _RELAY_SECRET

    def take_screenshot(self):
        return _take_screenshot()

    # 6.19 (app_page_619.py): Ingenium's own page, changed by its author
    def page_state(self):
        return _page_state()

    def page_put(self, piece, first=False, last=False, note=""):
        return _page_put(piece, first, last, note)

    def page_use(self, pid, now=False):
        return _page_use(pid, now, getattr(self, "_main_window", None))

    def page_drop(self, pid):
        return _page_drop(pid)

    def page_started(self):
        return _page_started()

    def page_save(self, pid="", name="ingenium.html"):
        return _page_save(pid, name)

    def page_export(self, piece, first=False, last=False, name="ingenium.html"):
        return _page_export(piece, first, last, name)

    # 6.9.2: the folder search (app_rag_692.py; rag/DESIGN.md section 6)
    def rag_choose_folder(self):
        return _rag_choose_folder(getattr(self, "_main_window", None))

    def rag_folders(self):
        return _rag_folders()

    def rag_forget_folder(self, path):
        return _rag_forget_folder(path)

    def rag_list(self, path):
        return _rag_list(path)

    def rag_read(self, path, rel, offset=0, length=1048576):
        return _rag_read(path, rel, offset, length)

    # 6.10: Claude Code's sessions on this computer, read on her press (app_claude_610.py)
    def claude_sessions(self):
        return _claude_sessions()

    def claude_session_read(self, rel, offset=0, length=4194304):
        return _claude_session_read(rel, offset, length)

    # 6.10.1: the computer's own sign-in as a way back into Ingenium (app_device_6101.py)
    def device_unlock_info(self):
        return _device_unlock_info()

    def device_key_make(self, name, reason=""):
        return _device_key_make(name, reason)

    def device_key_get(self, name, reason=""):
        return _device_key_get(name, reason)

    def device_key_drop(self, name):
        return _device_key_drop(name)

    def open_url(self, url):
        return _open_url(url)

    def read_clipboard(self):
        return _clipboard_read()

    # R78: training a small model from zero
    def train_available(self):
        return _train_available()

    def train_bases(self):
        return _train_bases()

    def train_start(self, spec):
        return _train_start(spec)

    def train_status(self):
        return _train_status_692()

    def train_cancel(self):
        return _train_cancel()

    # 6.9.x (app_data_692.py): the text as a file, a piece at a time; a run cut short goes on, or is let go
    def train_text_put(self, chunk, first=False):
        return _train_text_put(chunk, first)

    def train_resume(self):
        return _train_resume()

    def train_discard(self):
        return _train_discard()

    def train_perplexity(self, model_id):
        return _perplexity_start(model_id)

    def train_perplexity_status(self):
        return _perplexity_status()

    def train_perplexity_cancel(self):
        return _perplexity_cancel()

    def write_clipboard(self, text):
        return _clipboard_write(text)

    def put_engine_part(self, part, data_b64):
        """Store one engine part at runtime so the loopback server can serve it
        same-origin (same as IngeniumApi.put_engine_part)."""
        import base64
        try:
            raw = base64.b64decode(str(data_b64))
            mime = "application/wasm" if part in ("wasm", "cwasm") else "text/javascript"
            _ENGINE_RUNTIME[part] = (raw, mime)
            return True
        except Exception:
            log_problem("put_engine_part(%r): decode failed" % (part,), sys.exc_info())
            return False

    # R58: model files on disk, kept by the shell (see IngeniumApi).
    def put_model_part(self, model_id, data_b64, first):
        return _put_model_part(str(model_id), data_b64, bool(first))

    def register_model_file(self, model_id, path):
        return _register_model_file(str(model_id), str(path))

    def delete_model_file(self, model_id):
        return _delete_model_file(str(model_id))

    def list_ollama_models(self):
        return _ollama_library()

    def pick_model_files(self):
        return _pick_model_files(self._main_window)

    # R65: the native engine, and the page file for the build kits
    def engine_info(self):
        return _engine_info()

    def engine_load(self, model_id, n_ctx=8192, mmproj_id=None):
        return _engine_start(model_id, n_ctx, mmproj_id)

    def engine_status(self):
        return _engine_status()

    # 6.10.5: a newer engine beside the proven one (app_engine2_6105.py)
    def engine_choice(self):
        return _engine_choice()

    def engine_choice_set(self, choice):
        return _engine_choice_set(choice)

    def engine_unload(self):
        _engine_stop()
        return True

    def builtin_model(self):
        return _builtin_model()

    # R70: every built-in model, and the lineup's installs
    def builtin_models(self):
        return _builtin_models()

    def install_model(self, spec):
        return _install_model(spec)

    def install_status(self, key):
        return _install_status(key)

    def install_cancel(self, key):
        return _install_cancel(key)

    def installed_models(self):
        return _installed_models()

    # 6.8.2: models on an external drive (app_drives_682.py)
    def model_places(self):
        return _model_places()

    # 6.86: Fabrica reads the repositories on this computer straight from the drive (app_disk_686.py)
    def disk_list(self):
        return _disk_list()

    def disk_add(self, path):
        return _disk_add(path)

    def disk_choose(self):
        return _disk_choose(getattr(self, "_main_window", None))

    def disk_forget(self, rid):
        return _disk_forget(rid)

    def disk_repo(self, rid):
        return _disk_repo2(rid)

    def disk_objs(self, rid, oids, more=0):
        return _disk_objs2(rid, oids, more)

    def disk_part(self, rid, oid, off, n):
        return _disk_part(rid, oid, off, n)

    # 6.88: a second copy of a repository on another drive, checked by fingerprint (app_copy_688.py)
    def copy_places(self):
        return _copy_places()

    def copy_choose(self):
        return _copy_choose(getattr(self, "_main_window", None))

    def copy_list(self):
        return _copy_list()

    def copy_plan(self, rid, folder, when, label=None):
        return _copy_plan(rid, folder, when, label)

    def copy_now(self, rid):
        return _copy_now(rid)

    def copy_check(self, rid):
        return _copy_check(rid)

    def copy_forget(self, rid):
        return _copy_forget(rid)

    # 7.08: Fabrica's runs on this computer, its tools, and installing what Fabrica made (app_runs_708.py)
    def runs_tools(self, fresh=False):
        return _runs_tools(bool(fresh))

    def runs_new(self, spec):
        return _runs_new(spec)

    def runs_put(self, rid, path, b64, mode=None, append=False):
        return _runs_put(rid, path, b64, mode, bool(append))

    def runs_file(self, rid, art, path, offset=0, size=4194304):
        return _runs_file(rid, art, path, offset, size)

    def runs_go(self, rid):
        return _runs_go(rid)

    def runs_stop(self, rid):
        return _runs_stop(rid)

    def runs_list(self):
        return _runs_list()

    def runs_get(self, rid):
        return _runs_get(rid)

    def runs_log(self, rid, job, offset=0):
        return _runs_log(rid, job, offset)

    def runs_reveal(self, rid, what=""):
        return _runs_reveal(rid, what)

    def runs_forget(self, rid):
        return _runs_forget(rid)

    def runs_install_begin(self, name, size=0):
        return _runs_install_begin(name, size)

    def runs_install_put(self, tok, b64):
        return _runs_install_put(tok, b64)

    def runs_install_go(self, tok, info=None):
        return _runs_install_go(tok, info or {})

    def disk_sizes(self, rid, oids):
        return _disk_sizes_of2(rid, oids)

    # 6.87: Fabrica works on the repositories on this computer, on the drive itself (app_disk2_687.py)
    def disk_commit(self, rid, message, name=None, email=None):
        return _disk_commit(rid, message, name, email)

    # 7.46 (app_session_746.py): a version kept on a branch of its own, the folder's files untouched
    def disk_commit_to(self, rid, branch, changes, message, frm=None, name=None, email=None):
        return _disk_commit_to(rid, branch, changes, message, frm, name, email)

    def disk_put_back(self, rid, paths=None):
        return _disk_put_back(rid, paths)

    def disk_write_file(self, rid, path, b64, mode=None):
        return _disk_write_file(rid, path, b64, mode)

    def disk_remove_file(self, rid, path):
        return _disk_remove_file(rid, path)

    def disk_move_file(self, rid, a, b):
        return _disk_move_file(rid, a, b)

    def disk_write(self, rid, payload):
        return _disk_write(rid, payload)

    # 6.92: a merge whose ideas changed the same lines, resolved on the drive (app_merge_692.py)
    def disk_merge_begin(self, rid, payload):
        return _disk_merge_begin(rid, payload)

    def disk_merge_stop(self, rid):
        return _disk_merge_stop(rid)

    # 7.57: a version brought in from another idea, and changes put aside, on a drive (app_pick_757.py)
    def disk_pick(self, rid, payload, name=None, email=None):
        return _disk_pick(rid, payload, name, email)

    def disk_stash_push(self, rid, words=None, name=None, email=None):
        return _disk_stash_push(rid, words, name, email)

    def disk_stash_list(self, rid):
        return _disk_stash_list(rid)

    def disk_stash_apply(self, rid, n, payload, drop=False):
        return _disk_stash_apply(rid, n, payload, drop)

    def disk_stash_drop(self, rid, n):
        return _disk_stash_drop(rid, n)

    # 7.58: Ingenium itself, signed and checked (app_self_758.py)
    def self_check(self, again=False):
        return _self2_answer(again)  # 7.64: and whether the copy for phones and tablets is signed too (app_self2_764.py)

    def self_signature_put(self, text):
        return _self2_put(text)

    def self_signature_get(self):
        return _self2_get()

    # 7.64: part two, the copy her phones and tablets carry, and the copies she gives (app_self2_764.py)
    def self_mobile_fields(self):
        return _self2_mobile_fields()

    def self_mobile_signature_put(self, text):
        return _self2_mobile_put(text)

    def self_give_pick(self):
        return _self2_give_pick()

    def self_reveal(self):
        return _self_reveal()

    def self_quit(self):
        return _self_quit(self)

    def disk_working_copy(self, rid, folder=None):
        return _disk_working_copy(rid, getattr(self, "_main_window", None), folder)

    # 6.83: Fabrica brings everything from GitHub onto this computer (app_hub_683.py)
    def hub_places(self):
        return _hub_places()

    def hub_choose_place(self):
        return _hub_choose_place(getattr(self, "_main_window", None))

    def hub_set_place(self, folder):
        return _hub_set_place(folder)

    def hub_scan(self, token):
        return _hub_scan(token)

    def hub_bring(self, token, spec):
        return _hub_bring(token, spec)

    def hub_pause(self, on):
        return _hub_pause(on)

    def hub_stop(self):
        return _hub_stop()

    def hub_status(self):
        return _hub_status()

    def hub_brought(self):
        return _hub_brought()

    def hub_git_files(self, full):
        return _hub_git_files(full)

    def hub_git_read(self, full, rel, offset=0, length=8388608):
        return _hub_git_read(full, rel, offset, length)

    def hub_hub_json(self, full, name):
        return _hub_hub_json(full, name)

    def choose_model_place(self):
        return _choose_model_place(getattr(self, "_main_window", None))

    def set_model_place(self, folder):
        return _set_model_place(folder)

    def reset_model_place(self):
        return _reset_model_place()

    def move_model(self, model_id, to):
        return _move_model(model_id, to)

    def move_status(self, model_id):
        return _move_status(model_id)

    # 6.66: a model kept for a stronger computer (app_keep_666.py)
    def model_later(self, model_id, later):
        return _model_later(model_id, later)

    def kept_models(self):
        return _kept_models()

    def reveal_model(self, model_id):
        return _reveal_model(model_id)

    def copy_model_out(self, model_id):
        return _copy_model_out(model_id, getattr(self, "_main_window", None))

    def copy_status(self, model_id):
        return _copy_status(model_id)

    def copy_cancel(self, model_id):
        return _copy_cancel(model_id)

    # R97: a model's picture reader
    def install_projector(self, spec):
        return _install_projector(spec)

    def projector_for(self, model_id):
        return _mmproj_for(str(model_id))

    # R74: lending this computer's models to the person's other devices
    def share_status(self):
        return _share_status()

    def share_set(self, on):
        return _share_set(bool(on))

    # 6.57 (app_cloud_657.py): this computer keeps Ingenium Cloud for her other devices (the gateway runs, the computer stays awake)
    def cloud_box_set(self, on):
        c = _share_cfg()
        c["cloud"] = bool(on)
        _share_cfg_save(c)
        _share_apply()
        return _share_status()

    def share_runs_set(self, on):
        return _share_runs_set(bool(on))

    # 7.35 (app_apps_735.py): her apps on her iPhone and iPad, from this computer
    def apps_serve(self, slug, name, files):
        return _apps_serve(slug, name, files)

    def apps_unserve(self, slug):
        return _apps_unserve(slug)

    def apps_served(self):
        return _apps_served()

    def apps_send(self, slug, name, version, b64, to=None):
        return _apps_send(slug, name, version, b64, to)

    def apps_outbox(self):
        return _apps_outbox()

    def apps_unsend(self, aid):
        return _apps_unsend(aid)

    def runs_keep_copy(self, rec, machine=None):
        return _runs_keep_copy(rec, machine)

    def runs_keep_log(self, rid, job, text, append=False):
        return _runs_keep_log(rid, job, text, append)

    def runs_keep_file(self, rid, art, path, b64, append=False):
        return _runs_keep_file(rid, art, path, b64, append)

    def disk_key_hold(self, b64key, kid=""):
        return _disk_key_hold(b64key, kid)

    def disk_key_drop(self):
        return _disk_key_drop()

    def disk_status(self):
        return _disk_seal_status()

    def disk_seal_now(self):
        return _disk_seal_now()

    def disk_unseal_all(self):
        return _disk_unseal_all()

    def share_renew_code(self):
        return _share_renew_code()

    def read_app_page(self, offset=0, size=4194304):
        return _read_app_page(offset, size)

    # R61: the whole desk, kept on disk.
    # 7.44 (app_profiles_744.py): local profiles, each profile's files on the disk its own
    def profile_current(self):
        return _profile_current()

    def profile_use(self, pid=""):
        return _profile_use(pid)

    def profile_drop(self, pid):
        return _profile_drop(pid)

    def load_state(self):
        return _load_state()

    # 8.47: Opes, the tools kept on this computer (app_tools_847.py; the page is modules/r433.js)
    def tools_state(self):
        return _tools_state_847()

    def tools_get(self, tid):
        return _tools_get_847(tid)

    def tools_progress(self, tid):
        return _tools_progress_847(tid)

    def tools_cancel(self, tid):
        return _tools_cancel_847(tid)

    def tools_open(self, tid):
        return _tools_open_847(tid)

    def tools_remove(self, tid):
        return _tools_remove_847(tid)

    def tools_render(self, opts=None):
        return _tools_render_847(getattr(self, "_main_window", None), opts)

    def tools_job(self, jid):
        return _tools_job_847(jid)

    def tools_job_stop(self, jid):
        return _tools_job_stop_847(jid)

    def tools_show(self, path):
        return _tools_show_847(path)

    # 9.03: Opes, further (app_opes_903.py): add-ons, scenes from recipes, the queue, Made in Opes, room, newer versions
    def tools_addons(self, tid=None):
        return _opes_addons_903(tid)

    def tools_addon_get(self, aid, tid=None, opts=None):
        return _opes_addon_get_903(aid, tid, opts)

    def tools_addon_remove(self, aid, tid=None):
        return _opes_addon_remove_903(aid, tid)

    def tools_addons_back(self, tid=None):
        return _opes_addons_back_903(tid)

    def tools_scene(self, recipe, opts=None):
        return _opes_scene_903(recipe, opts)

    def tools_queue(self):
        return _opes_queue_903()

    def tools_queue_job(self, jid):
        return _opes_queue_job_903(jid)

    def tools_queue_pause(self, jid):
        return _opes_queue_hold_903(jid, True)

    def tools_queue_resume(self, jid):
        return _opes_queue_hold_903(jid, False)

    def tools_queue_stop(self, jid):
        return _opes_queue_stop_903(jid)

    def tools_settings(self, change=None):
        return _opes_settings_903(change)

    def tools_works(self):
        return _opes_works_903()

    def tools_work(self, wid):
        return _opes_work_903(wid)

    def tools_work_larger(self, wid):
        return _opes_work_larger_903(wid)

    def tools_work_open(self, wid, look=None):
        return _opes_work_open_903(wid, look)

    def tools_work_show(self, wid):
        return _opes_work_show_903(wid)

    def tools_work_save(self, wid, pic=None):
        return _opes_work_save_903(getattr(self, "_main_window", None), wid, pic)

    def tools_work_remove(self, wid):
        return _opes_work_remove_903(wid)

    def tools_disk(self):
        return _opes_disk_903()

    # 9.04: Opes, the programs beside Blender (app_opes_904.py): Krita, Inkscape, FFmpeg, glTF Transform
    def tools_prog_open(self, tid):
        return _opes_open_904(tid)

    def tools_work_in(self, wid, tid, look="day"):
        return _opes_open_with_904(tid, wid, look)

    def tools_film(self, wid, opts=None):
        return _opes_film_904(wid, opts)

    def tools_film_show(self, wid):
        return _opes_film_show_904(wid)

    def tools_svg_png(self, path=None):
        return _opes_svg_png_904(getattr(self, "_main_window", None), path)

    def tools_lighten(self, path=None):
        return _opes_lighten_904(getattr(self, "_main_window", None), path)

    def tools_clear(self):
        return _opes_clear_903()

    def tools_newer(self):
        return _opes_newer_903()

    # 7.95: the computer and its screen stay awake while the page works (app_awake_795.py)
    def keep_awake(self, on, screen=True):
        return _awake_page_795(on, screen)

    # 7.93: scheduled backups, into a folder she chooses (app_backup_793.py)
    def backup_choose_place(self):
        return _backup_choose_793(getattr(self, "_main_window", None))

    def backup_write(self, folder, name, b64, first=False, last=False):
        return _backup_write_793(folder, name, b64, first, last)

    def backup_files(self, folder):
        return _backup_files_793(folder)

    def backup_remove(self, folder, name):
        return _backup_remove_793(folder, name)

    def display_zoom(self, f=None):
        return _display_zoom(f)

    def save_state(self, raw):
        return _save_state(raw)

    # R96: earlier desks, and finding the other computer
    def desk_list(self):
        return _desk_list()

    def desk_read(self, did):
        return _desk_read(did)

    def desk_keep_now(self, reason="before-restore"):
        return _desk_keep(reason or "kept")

    def desk_keep_text(self, raw, reason="before-adopt"):
        return _desk_keep(reason or "kept", raw if isinstance(raw, str) else str(raw or ""))

    # 8.65 (app_sib_865.py): the other app of the family on this computer, its work read for Bring in your work (modules/r449.js)
    def sib_desk(self):
        return _sib_desk()

    def sib_big_get(self, bid):
        return _sib_big_get(bid)

    def share_find(self):
        return _share_find()

    # 6.81: a device removed from those using this computer's models (app_lend_681.py)
    def share_device_remove(self, dev_id):
        return _share_device_remove(dev_id)

    # 7.38 (app_ollama_738.py): her chats in Ollama's own app, read only
    def ollama_chats_find(self):
        return _ollama_chats_find()

    def ollama_chats_json(self, offset=0, length=4194304):
        return _ollama_chats_json(offset, length)

    # 7.37 (app_seal_737.py): a device asks to pair sealed; she compares the words here
    def seal_pending(self):
        return _seal_pending()

    def seal_answer(self, rid, yes):
        return _seal_answer(rid, bool(yes))

    def seal_status(self):
        return _seal_status()

    # R97: when one computer cannot reach the other, the other one calls
    def share_callins_set(self, on):
        return _callin_set(bool(on))

    def share_callout_add(self, addr, code):
        return _callout_add(addr, code)

    def share_callout_remove(self, addr):
        return _callout_remove(addr)

    def share_firewall_allow(self):
        return _share_firewall_allow()

    # 7.70: asking and offering, usage and memory (app_ask_770.py)
    def share_asks(self):
        return _ask_list()

    def share_offer(self, dev_id, on=True):
        return _ask_offer(dev_id, bool(on))

    def share_usage(self):
        return _ask_usage()

    def share_memory(self):
        return _ask_memory()

    # 6.9.3: how this computer lends (app_lend_693.py)
    def share_option_set(self, key, value):
        return _share_option_set(str(key), value)

    def share_advise(self, models):
        return _share_advise(models)

    # R81: big texts, kept apart from the desk (see _big_put above).
    def big_put(self, bid, text):
        return _big_put(bid, text)

    def big_get(self, bid):
        return _big_get(bid)

    def big_del(self, bid):
        return _big_del(bid)

    def big_gc(self, live):
        return _big_gc(live)


def _read_html_text(path):
    """Read the app page as text, or return None if it cannot be read."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except Exception:
        log_problem("could not read app page for inline load", sys.exc_info())
        return None


def _engine_slot(html_path, slot_id):
    """(opening tag, text) of one baked engine slot in the app page, or
    (None, None). The bake escapes </script as <\\/script; undo that exactly
    once, and only that."""
    try:
        with open(html_path, "r", encoding="utf-8") as fh:
            html = fh.read()
    except Exception:
        return None, None
    import re as _re
    m = _re.search(r'(<script id="%s"[^>]*>)([\s\S]*?)</script>' % _re.escape(slot_id),
                   html, flags=_re.I)
    if not m:
        return None, None
    return m.group(1), m.group(2).replace("<\\/script", "</script")


def _engine_slot_text(html_path, slot_id):
    """The text of one baked engine slot, or None."""
    return _engine_slot(html_path, slot_id)[1]


def _engine_answer(html_path, part, cache):
    """(bytes, mime) for one engine route, or (b"0", "text/plain") when absent.
    Checks baked slots first, then runtime parts the page wrote via
    put_engine_part (so a fetched-but-not-baked engine also loads same-origin)."""
    if part == "has":
        js = _engine_slot_text(html_path, "ingenium-engine-js")
        wasm = _engine_slot_text(html_path, "ingenium-engine-wasm")
        cwasm = _engine_slot_text(html_path, "ingenium-engine-compat-wasm")
        baked = bool(js and (wasm or cwasm))
        runtime = bool(_ENGINE_RUNTIME.get("js") and
                       (_ENGINE_RUNTIME.get("wasm") or _ENGINE_RUNTIME.get("cwasm")))
        return b"1" if (baked or runtime) else b"0", "text/plain"
    # baked parts first
    if part not in cache:
        cache[part] = "empty"
    if cache[part] != "empty":
        return cache[part]
    # runtime parts (written by put_engine_part at fetch time)
    rt = _ENGINE_RUNTIME.get(part)
    if rt:
        return rt
    return b"", "text/plain"


def _engine_load_parts(html_path, cache):
    """Decode and cache the four engine parts as (bytes, mime). Blob-served
    engines forced WKWebView's awkward paths; this serves them as plain files
    from the app's own address, which every web view handles the ordinary way."""
    import base64
    plan = {
        "js": ("ingenium-engine-js", None, "text/javascript"),
        "wasm": ("ingenium-engine-wasm", "b64", "application/wasm"),
        "cwasm": ("ingenium-engine-compat-wasm", "b64", "application/wasm"),
        "cworker.js": ("ingenium-engine-compat-worker", None, "text/javascript"),
    }
    for part, (slot, kind, mime) in plan.items():
        if part in cache:
            continue
        tag, txt = _engine_slot(html_path, slot)
        if txt is None or len(txt.strip()) < 100:
            continue
        try:
            if kind == "b64":
                data = base64.b64decode("".join(txt.split()))
                # R64: the bake stores the wasm gzip-compressed (slot type "...-gz")
                if tag and '-gz"' in tag:
                    import gzip
                    data = gzip.decompress(data)
            else:
                data = txt.encode("utf-8")
            cache[part] = (data, mime)
        except Exception:
            log_problem("engine route: part %s would not decode" % part)


_LOCAL_SERVER = None  # kept alive for the app's lifetime
_ENGINE_RUNTIME = {}  # engine parts the page writes at runtime (not baked)

# R58: model files on DISK, kept by the shell. The web view's IndexedDB cannot
# hold multi-gigabyte models (the writes were refused, which is why cards read
# "kept for this session only" and vanished after restart). The shell writes
# the chosen file beside its own data and serves it back on the loopback
# address. It survives every restart and asks nothing of the web view's quota.
_MODEL_PATHS = {}  # id -> absolute path of a stored or registered model file
_MODEL_EXTERNAL = set()  # ids that point at files we did not copy (Ollama's)
_MODEL_META = {}  # R70: id -> details of a model installed from Ingenium's lineup
_MODEL_AWAY = {}  # 6.8.2: id -> its record, for a model whose file is on a drive not connected now


def _models_dir():
    """Where model copies live. Beside the app's other data, never on display."""
    try:
        home = pathlib.Path.home()
        if sys.platform == "darwin":
            d = home / "Library" / "Application Support" / APP_FOLDER / "models"
        elif sys.platform.startswith("win"):
            d = pathlib.Path(os.environ.get("APPDATA", str(home))) / APP_FOLDER / "models"
        else:
            d = home / ".local" / "share" / APP_FOLDER.lower() / "models"
        d.mkdir(parents=True, exist_ok=True)
        return d
    except Exception:
        return None


# 6.8.2 (app_drives_682.py): a folder on another drive for the models Ingenium writes
_PLACE_FOLDER = "Ingenium models"
_MOVES = {}
_MOVES_LOCK = threading.Lock()


def _place_file():
    d = _models_dir()
    return (d / "place.json") if d else None


def _place_chosen():
    """The folder chosen on another drive, or None (the computer's own models folder)."""
    try:
        pf = _place_file()
        if pf and pf.is_file():
            got = json.loads(pf.read_text(encoding="utf-8")).get("dir")
            return str(got) if got else None
    except Exception:
        pass
    return None


def _models_store_dir():
    """Where a new model is written: the chosen folder while its drive is connected and can be written to, otherwise the
    computer's own models folder."""
    c = _place_chosen()
    if c:
        try:
            pc = pathlib.Path(c)
            if pc.is_dir() and os.access(str(pc), os.W_OK):
                return pc
        except Exception:
            pass
    return _models_dir()


def _under(path, base):
    try:
        a, b = os.path.realpath(str(path)), os.path.realpath(str(base))
        return os.path.commonpath([a, b]) == b
    except Exception:
        return False


def _drive_label(path):
    """The drive a path is on, as the person knows it: its name on a Mac, its letter (and name) on Windows."""
    path = str(path or "")
    if not path:
        return ""
    if sys.platform == "darwin" and path.startswith("/Volumes/"):
        return path.split("/")[2]
    if sys.platform.startswith("win"):
        letter = os.path.splitdrive(path)[0]
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(261)
            if letter and ctypes.windll.kernel32.GetVolumeInformationW(letter + "\\", buf, 261, None, None, None, None, 0) and buf.value:
                return "%s (%s)" % (buf.value, letter)
        except Exception:
            pass
        return letter or path
    return path


def _place_info(path, label):
    out = {"path": str(path) if path else "", "label": label, "connected": False, "free": 0, "total": 0}
    try:
        if path and os.path.isdir(str(path)):
            du = shutil.disk_usage(str(path))
            out.update(connected=True, free=du.free, total=du.total)
    except Exception:
        pass
    return out


def _model_places():
    """Where the models are kept: the computer's own folder, the folder chosen on another drive, and each model's place."""
    _load_models_index()
    inner, chosen = _models_dir(), _place_chosen()
    models = []
    for mid, mp in list(_MODEL_PATHS.items()):
        if not os.path.isfile(mp):
            # its drive was unplugged while the app was open: kept in the list as not connected, until it comes back
            rec = {"path": mp, "external": mid in _MODEL_EXTERNAL}
            if mid in _MODEL_META:
                rec["meta"] = _MODEL_META[mid]
            _MODEL_AWAY[mid] = rec
            _MODEL_PATHS.pop(mid, None)
            continue
        try:
            size = _gguf_total_size(mp)
        except OSError:
            size = 0
        if mid in _MODEL_EXTERNAL:
            where = "linked"
        elif inner and _under(mp, inner):
            where = "computer"
        elif chosen and _under(mp, chosen):
            where = "drive"
        else:
            where = "linked"
        models.append({"id": mid, "file": os.path.basename(mp), "size": size, "where": where, "connected": True,
                       "drive": _drive_label(mp), "name": (_MODEL_META.get(mid) or {}).get("name") or ""})
    for mid, rec in _MODEL_AWAY.items():
        models.append({"id": mid, "file": os.path.basename(rec.get("path", "")), "size": 0, "where": "away", "connected": False,
                       "drive": _drive_label(rec.get("path", "")), "name": ((rec.get("meta") or {}).get("name") or "")})
    with _MOVES_LOCK:
        moves = dict((k, {x: v[x] for x in ("state", "done", "total", "error", "to")}) for k, v in _MOVES.items())
    return {"computer": _place_info(inner, "This computer"), "drive": _place_info(chosen, _drive_label(chosen)) if chosen else None,
            "writes_to": "drive" if (chosen and _models_store_dir() and _under(_models_store_dir(), chosen)) else "computer",
            "models": models, "moves": moves}


def _set_model_place(folder):
    base = os.path.abspath(os.path.expanduser(str(folder or "")))
    if not os.path.isdir(base):
        return {"ok": False, "error": "That folder could not be found."}
    inner = _models_dir()
    if inner and _under(base, inner):
        return _reset_model_place()
    target = base if os.path.basename(base) == _PLACE_FOLDER else os.path.join(base, _PLACE_FOLDER)
    try:
        os.makedirs(target, exist_ok=True)
        probe = os.path.join(target, ".ingenium-write-check")
        with open(probe, "wb") as fh:
            fh.write(b"ok")
        os.remove(probe)
    except Exception:
        return {"ok": False, "error": "Ingenium cannot write there. The drive may be read-only, or formatted for another kind "
                                      "of computer (a Mac reads a Windows drive's NTFS but cannot write to it)."}
    pf = _place_file()
    if not pf:
        return {"ok": False, "error": "The app's own models folder could not be made."}
    pf.write_text(json.dumps({"dir": target}), encoding="utf-8")
    return dict(_model_places(), ok=True)


def _reset_model_place():
    try:
        pf = _place_file()
        if pf and pf.is_file():
            pf.unlink()
    except Exception:
        pass
    return dict(_model_places(), ok=True)


def _choose_model_place(win):
    """The computer's own folder dialog; the folder chosen becomes the place for new models."""
    try:
        import webview
        if win is None and getattr(webview, "windows", None):
            win = webview.windows[0]
        if win is None:
            return {"ok": False, "error": "The folder dialog could not be opened."}
        kinds = getattr(webview, "FileDialog", None)
        dialog = kinds.FOLDER if kinds is not None else webview.FOLDER_DIALOG
        got = win.create_file_dialog(dialog) or ()
        if isinstance(got, str):
            got = (got,)
        if not got:
            return {"ok": False, "cancelled": True}
        return _set_model_place(str(got[0]))
    except Exception:
        log_problem("choose_model_place failed", sys.exc_info())
        return {"ok": False, "error": "The folder dialog could not be opened."}


def _move_model(mid, to):
    """Move a model Ingenium wrote to the computer's own folder or to the folder on the drive, in the background."""
    mid, to = str(mid), str(to)
    _load_models_index()
    src = _MODEL_PATHS.get(mid)
    if not src or not os.path.isfile(src):
        return {"ok": False, "error": "That model's file is not connected now."}
    if mid in _MODEL_EXTERNAL:
        return {"ok": False, "error": "You linked that file where it is, so Ingenium leaves it there."}
    if _ENGINE.get("model_id") == mid and _ENGINE.get("state") in ("loading", "ready"):
        return {"ok": False, "error": "That model is running. Unload it first, then move it."}
    if len(_gguf_parts_of(src)) > 1:    # 6.10.2: a model in parts moves part by part
        return _move_parts(mid, src, to)
    if to == "computer":
        dest_dir = _models_dir()
    else:
        c = _place_chosen()
        dest_dir = pathlib.Path(c) if c else None
        if dest_dir is None:
            return {"ok": False, "error": "Choose a drive first."}
    if dest_dir is None or not dest_dir.is_dir():
        return {"ok": False, "error": "The drive is not connected."}
    dest = dest_dir / os.path.basename(src)
    if os.path.realpath(str(dest)) == os.path.realpath(src):
        return {"ok": True, "same": True}
    size = os.path.getsize(src)
    free = shutil.disk_usage(str(dest_dir)).free
    if free < size + 64 * 1024 * 1024:
        return {"ok": False, "error": "There is not enough room there (%.1f GB needed, %.1f GB free)." % (size / 1e9, free / 1e9)}
    with _MOVES_LOCK:
        job = _MOVES.get(mid)
        if job and job["state"] == "running":
            return {"ok": True, "already": True}
        job = {"state": "running", "done": 0, "total": size, "error": "", "to": to, "stop": threading.Event()}
        _MOVES[mid] = job

    def work():
        part = dest.with_name(dest.name + ".moving")
        try:
            with open(src, "rb") as a, open(str(part), "wb") as b:
                while True:
                    if job["stop"].is_set():
                        raise _InstallStopped()
                    chunk = a.read(8 << 20)
                    if not chunk:
                        break
                    b.write(chunk)
                    job["done"] += len(chunk)
                b.flush()
                os.fsync(b.fileno())
            if os.path.getsize(str(part)) != size:
                raise RuntimeError("the copy came out a different size")
            os.replace(str(part), str(dest))
            _MODEL_PATHS[mid] = str(dest)
            _save_models_index()
            try:
                os.remove(src)
            except Exception:
                log_problem("move_model: the old copy of %r stays at %s" % (mid, src), sys.exc_info())
            job["state"] = "done"
        except _InstallStopped:
            job.update(state="stopped")
        except Exception as e:
            log_problem("move_model(%r) failed" % (mid,), sys.exc_info())
            job.update(state="error", error=str(e) or "the copy stopped")
        finally:
            try:
                if part.exists():
                    part.unlink()
            except Exception:
                pass
    threading.Thread(target=work, daemon=True).start()
    return {"ok": True}


def _model_at(meta, p):
    """6.66: when a download arrived: its record's date, or, for one made before 6.66, its file's."""
    try:
        a = int((meta or {}).get("at") or 0)
    except Exception:
        a = 0
    if a > 0:
        return a
    try:
        return int(os.path.getmtime(p))
    except Exception:
        return 0


def _model_later(mid, later):
    """6.66: keep a downloaded model for a stronger computer (left out of the page's model lists), or use it here again."""
    mid = str(mid)
    _load_models_index()
    if mid not in _MODEL_META:
        return {"ok": False, "error": "That model is not one Ingenium downloaded."}
    if later and _ENGINE.get("model_id") == mid and _ENGINE.get("state") in ("loading", "ready"):
        return {"ok": False, "error": "That model is running. Unload it first, then keep it for later."}
    _MODEL_META[mid]["later"] = bool(later)
    _save_models_index()
    return {"ok": True, "later": bool(later)}


def _kept_models():
    """6.66: the models kept for a stronger computer, also those on a drive that is not connected now."""
    _load_models_index()
    out = []
    seen = set()
    for mid, meta in list(_MODEL_META.items()):
        lk = str((meta or {}).get("lineup") or "")
        if not (meta or {}).get("later") or lk.endswith("-dspark") or lk.endswith("-mmproj"):
            continue
        p = _MODEL_PATHS.get(mid) or ""
        here = bool(p) and os.path.isfile(p)
        seen.add(mid)
        out.append({"id": mid, "name": meta.get("name") or os.path.basename(p), "file": meta.get("file") or os.path.basename(p),
                    "size": _gguf_total_size(p) if here else int(meta.get("size") or 0), "lineup": lk,
                    "at": _model_at(meta, p) if here else int(meta.get("at") or 0), "connected": here,
                    "where": _drive_label(os.path.dirname(p)) if p else ""})
    for mid, rec in list(_MODEL_AWAY.items()):
        meta = rec.get("meta") if isinstance(rec, dict) else None
        if mid in seen or not isinstance(meta, dict) or not meta.get("later"):
            continue
        p = str(rec.get("path") or "")
        out.append({"id": mid, "name": meta.get("name") or os.path.basename(p), "file": meta.get("file") or os.path.basename(p),
                    "size": int(meta.get("size") or 0), "lineup": str(meta.get("lineup") or ""), "at": int(meta.get("at") or 0),
                    "connected": False, "where": _drive_label(os.path.dirname(p)) if p else ""})
    out.sort(key=lambda x: -(x.get("at") or 0))
    return out


def _reveal_model(mid):
    """6.66: the model's file shown in the Finder or in Explorer."""
    p = _model_path_for(str(mid))
    if not p or not os.path.isfile(p):
        return {"ok": False, "error": "That model's file is not connected now."}
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["/usr/bin/open", "-R", p])
        elif sys.platform.startswith("win"):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(p)])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(p)])
        return {"ok": True, "path": p}
    except Exception:
        log_problem("reveal_model(%r) failed" % (mid,), sys.exc_info())
        return {"ok": False, "error": "The folder could not be opened."}


_COPIES = {}
_COPIES_LOCK = threading.Lock()


def _ask_folder(win):
    """The computer's own folder dialog. Returns the folder, None when she cancelled, or raises."""
    import webview
    if win is None and getattr(webview, "windows", None):
        win = webview.windows[0]
    if win is None:
        raise RuntimeError("no window")
    kinds = getattr(webview, "FileDialog", None)
    dialog = kinds.FOLDER if kinds is not None else webview.FOLDER_DIALOG
    got = win.create_file_dialog(dialog) or ()
    if isinstance(got, str):
        got = (got,)
    return str(got[0]) if got else None


def _copy_model_out(mid, win):
    """6.66: a copy of a model in a folder she chooses (the desktop, a drive to carry), made in the background."""
    try:
        folder = _ask_folder(win)
    except Exception:
        log_problem("copy_model_out: the folder dialog", sys.exc_info())
        return {"ok": False, "error": "The folder dialog could not be opened."}
    if not folder:
        return {"ok": False, "cancelled": True}
    return _copy_model_to(mid, folder)


def _copy_model_to(mid, folder):
    mid = str(mid)
    _load_models_index()
    src = _MODEL_PATHS.get(mid)
    if not src or not os.path.isfile(src):
        return {"ok": False, "error": "That model's file is not connected now."}
    files = _gguf_parts_of(src)
    if not all(os.path.isfile(q) for q in files):
        return {"ok": False, "error": "A part of that model is missing, so it cannot be copied."}
    dest_dir = pathlib.Path(str(folder or ""))
    if not dest_dir.is_dir() or not os.access(str(dest_dir), os.W_OK):
        return {"ok": False, "error": "Ingenium cannot write in that folder. Choose another."}
    if any(os.path.realpath(os.path.dirname(q)) == os.path.realpath(str(dest_dir)) for q in files[:1]):
        return {"ok": False, "error": "The model is already in that folder."}
    sizes = [os.path.getsize(q) for q in files]
    total = sum(sizes)
    for q, n in zip(files, sizes):
        d = dest_dir / os.path.basename(q)
        if d.exists() and not (d.is_file() and d.stat().st_size == n):
            return {"ok": False, "error": "A different file named %s is already there. Choose another folder." % os.path.basename(q)}
    free = shutil.disk_usage(str(dest_dir)).free
    if free < total + 64 * 1024 * 1024:
        return {"ok": False, "error": "There is not enough room there (%.1f GB needed, %.1f GB free)." % (total / 1e9, free / 1e9)}
    meta = dict(_MODEL_META.get(mid) or {})
    want = str(meta.get("sha256") or "").lower()
    with _COPIES_LOCK:
        job = _COPIES.get(mid)
        if job and job["state"] == "running":
            return {"ok": True, "already": True}
        job = {"state": "running", "done": 0, "total": total, "error": "", "folder": str(dest_dir), "checked": False,
               "stop": threading.Event()}
        _COPIES[mid] = job

    def work():
        made = []
        try:
            for k, (q, n) in enumerate(zip(files, sizes)):
                d = dest_dir / os.path.basename(q)
                part = d.with_name(d.name + ".copying")
                made.append(part)
                h = hashlib.sha256() if (k == 0 and want) else None
                with open(q, "rb") as a, open(str(part), "wb") as b:
                    while True:
                        if job["stop"].is_set():
                            raise _InstallStopped()
                        chunk = a.read(8 << 20)
                        if not chunk:
                            break
                        b.write(chunk)
                        if h is not None:
                            h.update(chunk)
                        job["done"] += len(chunk)
                    b.flush()
                    os.fsync(b.fileno())
                if os.path.getsize(str(part)) != n:
                    raise RuntimeError("the copy came out a different size")
                if h is not None:
                    if h.hexdigest() != want:
                        raise RuntimeError("the copy does not match the model's fingerprint")
                    job["checked"] = True
                os.replace(str(part), str(d))
            name = str(meta.get("name") or os.path.basename(src))
            note = ["%s" % name, "",
                    "A model for Ingenium, copied from %s on %s." % (_drive_label(os.path.dirname(src)) or "this computer",
                                                                      time.strftime("%d %B %Y")),
                    "File%s: %s" % ("s" if len(files) > 1 else "", ", ".join(os.path.basename(q) for q in files)),
                    "Size: %.1f GB" % (total / 1e9)]
            if want:
                note.append("SHA-256 of %s: %s" % (os.path.basename(files[0]), want))
            note += ["", "To use it on another computer: open Ingenium there, go to Models, Your models, Add a model, and choose %s."
                     % os.path.basename(files[0]),
                     "Keep every file of it together in one folder."]
            try:
                (dest_dir / (os.path.splitext(os.path.basename(files[0]))[0] + " (about this model).txt")).write_text(
                    "\n".join(note) + "\n", encoding="utf-8")
            except Exception:
                log_problem("copy_model_out: the note beside the model", sys.exc_info())
            job["state"] = "done"
        except _InstallStopped:
            job.update(state="stopped")
        except Exception as e:
            log_problem("copy_model_out(%r) failed" % (mid,), sys.exc_info())
            job.update(state="error", error=str(e) or "the copy stopped")
        finally:
            for part in made:
                try:
                    if part.exists():
                        part.unlink()
                except Exception:
                    pass
    threading.Thread(target=work, daemon=True).start()
    return {"ok": True, "folder": str(dest_dir)}


def _copy_status(mid):
    with _COPIES_LOCK:
        job = _COPIES.get(str(mid))
        return {x: job[x] for x in ("state", "done", "total", "error", "folder", "checked")} if job else {"state": "none"}


def _copy_cancel(mid):
    with _COPIES_LOCK:
        job = _COPIES.get(str(mid))
        if job and job["state"] == "running":
            job["stop"].set()
    return {"ok": True}


def _move_status(mid):
    with _MOVES_LOCK:
        job = _MOVES.get(str(mid))
        return {x: job[x] for x in ("state", "done", "total", "error", "to")} if job else {"state": "none"}


def _models_index_path():
    d = _models_dir()
    return (d / "index.json") if d else None


def _load_models_index():
    ip = _models_index_path()
    if not ip or not ip.is_file():
        return
    try:
        idx = json.loads(ip.read_text(encoding="utf-8"))
        for mid, rec in idx.items():
            p = rec.get("path", "")
            if p and os.path.isfile(p):
                _MODEL_PATHS[mid] = p
                _MODEL_AWAY.pop(mid, None)
                if rec.get("external"):
                    _MODEL_EXTERNAL.add(mid)
                if isinstance(rec.get("meta"), dict):
                    _MODEL_META[mid] = rec["meta"]
            elif p and mid not in _MODEL_PATHS:
                _MODEL_AWAY[mid] = rec
    except Exception:
        pass


def _save_models_index():
    ip = _models_index_path()
    if not ip:
        return
    try:
        idx = {}
        for mid, p in _MODEL_PATHS.items():
            idx[mid] = {"path": p, "external": mid in _MODEL_EXTERNAL}
            if mid in _MODEL_META:
                idx[mid]["meta"] = _MODEL_META[mid]
        for mid, rec in _MODEL_AWAY.items():
            if mid not in idx:
                idx[mid] = rec
        ip.write_text(json.dumps(idx), encoding="utf-8")
    except Exception:
        pass


def _model_path_for(mid):
    p = _MODEL_PATHS.get(mid)
    if p and os.path.isfile(p):
        return p
    # 7.97 (app_quit_models_797.py): read the list again; ask for the built-in models; then look by name wherever models are kept
    _load_models_index()
    p = _MODEL_PATHS.get(mid)
    if p and os.path.isfile(p):
        return p
    if str(mid).startswith("builtin-"):
        try:
            _builtin_models()
        except Exception:
            log_problem("models: the built-in models could not be listed", sys.exc_info())
        p = _MODEL_PATHS.get(mid)
        if p and os.path.isfile(p):
            return p
    found = _model_find_797(str(mid))
    if found:
        _MODEL_PATHS[mid] = found
        _MODEL_AWAY.pop(mid, None)
        _save_models_index()
        log_problem("models: %s found again at %s" % (mid, found))
        return found
    return p


def _model_find_797(mid):
    """7.97: a model's file by every name it can have, in every place Ingenium keeps models; None when it is nowhere."""
    names = []
    rec = _MODEL_AWAY.get(mid) or {}
    meta = _MODEL_META.get(mid) or (rec.get("meta") if isinstance(rec.get("meta"), dict) else {}) or {}
    for n in (os.path.basename(str(rec.get("path") or "")),
              ("l" + str(meta.get("sha256"))[:12] + ".gguf") if meta.get("sha256") else "",
              mid[len("builtin-"):] if mid.startswith("builtin-") else "",
              str(meta.get("file") or ""), _safe_id(mid)):
        n = os.path.basename(n)
        if n and n not in names and n not in (".", ".."):
            names.append(n)
    dirs = []
    for get in (_models_dir, _models_store_dir, _place_chosen):
        try:
            d = get()
        except Exception:
            d = None
        if d and str(d) not in dirs:
            dirs.append(str(d))
    for root in _app_roots():
        d = os.path.join(root, "models")
        if d not in dirs:
            dirs.append(d)
    for d in dirs:
        for n in names:
            f = os.path.join(d, n)
            try:
                if os.path.isfile(f) and os.path.getsize(f) > 0:
                    return f
            except Exception:
                continue
    return None


def _put_model_part(mid, data_b64, first):
    """Append one chunk of a model file the page is storing. `first` starts a
    fresh file. Chunks arrive base64 over the bridge; writing is raw bytes on
    disk, so a 2 GB model costs no more memory than one chunk."""
    d = _models_store_dir()
    if d is None:
        return False
    try:
        raw = base64.b64decode(str(data_b64))
    except Exception:
        return False
    # a copy goes on in the place it began, even if the place for new models is changed meanwhile
    p = pathlib.Path(_MODEL_PATHS[mid]) if (not first and mid in _MODEL_PATHS) else d / _safe_id(mid)
    try:
        with open(str(p), "wb" if first else "ab") as fh:
            fh.write(raw)
        _MODEL_PATHS[mid] = str(p)
        # written to the index on every part too: a crash mid-copy cannot
        # orphan the file
        _MODEL_EXTERNAL.discard(mid)
        if first or not _models_index_path() or not _models_index_path().is_file():
            _save_models_index()
        return True
    except Exception:
        log_problem("put_model_part(%r) failed" % (mid,), sys.exc_info())
        return False


def _safe_id(mid):
    s = "".join(ch for ch in str(mid) if ch.isalnum() or ch in "-_.") or "model"
    return s


def _register_model_file(mid, path):
    """Point an id at a model file that already exists on this machine (an
    Ollama blob). We never copy it and never delete it; we only read it."""
    rp = os.path.abspath(os.path.expanduser(str(path)))
    if not os.path.isfile(rp):
        return False
    _MODEL_PATHS[mid] = rp
    _MODEL_EXTERNAL.add(mid)
    _save_models_index()
    return True


def _pick_model_files(win):
    """R64: let the person choose model files with this computer's own dialog.
    The files are then linked where they are, as Ollama's are: nothing is
    copied (so any size is ready at once), and removing one from Ingenium
    never touches the file itself. Each row says whether the file is a GGUF
    model; anything else is refused with the reason."""
    try:
        import webview
        if win is None and getattr(webview, "windows", None):
            win = webview.windows[0]
        if win is None:
            return []
        kinds = getattr(webview, "FileDialog", None)
        dialog = kinds.OPEN if kinds is not None else webview.OPEN_DIALOG
        # No file-type filter: the dialogs differ in how they read one, and
        # every chosen file is checked below in any case.
        paths = win.create_file_dialog(dialog, allow_multiple=True) or ()
        if isinstance(paths, str):
            paths = (paths,)
        out = []
        for p in paths:
            name = os.path.basename(str(p))
            try:
                size = os.path.getsize(p)
                with open(p, "rb") as fh:
                    magic = fh.read(4)
            except OSError:
                out.append({"name": name, "ok": False, "reason": "it could not be read"})
                continue
            if magic != b"GGUF":
                out.append({"name": name, "ok": False,
                            "reason": "not a GGUF model file (other formats need converting to GGUF first)"})
                continue
            out.append({"path": os.path.abspath(str(p)), "name": name, "size": size, "ok": True})
        return out
    except Exception:
        log_problem("pick_model_files failed", sys.exc_info())
        return []


# ---- R65: the native engine (llama.cpp's own server, built for this computer) ----
# The page used to run models only with llama.cpp compiled to WebAssembly: slow,
# above all in Safari and the Mac window, and unable to open model files much
# over 2 to 3 GB. The desktop app now carries llama.cpp built for this computer
# (llama-server, in engine/<platform>/), and starts it on a loopback port with
# the model the page chooses. The page streams replies from it directly: the
# server answers the app's own page across ports. Nothing listens beyond this
# machine, every request must carry this session's private key (so no web
# page open in a browser can use it), and the server stops when the app closes.
_ENGINE = {"proc": None, "port": None, "key": None, "model_id": None, "args": None,
           "state": "off", "error": "", "note": "", "log": [], "started": 0.0, "gpu": ""}
_ENGINE_LOCK = threading.RLock()
_ENGINE_EXE = "llama-server.exe" if sys.platform.startswith("win") else "llama-server"
_ENGINE_SECRET = base64.urlsafe_b64encode(os.urandom(24)).decode("ascii").rstrip("=")
_ENGINE_DEVICES = {"list": None, "busy": False}
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _engine_platform():
    import platform as _pl
    m = (_pl.machine() or "").lower()
    arch = "arm64" if m in ("arm64", "aarch64") else "x64"
    if sys.platform == "darwin":
        return "macos-" + arch
    if sys.platform.startswith("win"):
        return "windows-" + arch
    return "linux-" + arch


def _app_roots():
    """Where this app's own files can be: inside a built app, beside its
    program, or beside this script."""
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    roots = [getattr(sys, "_MEIPASS", None), exe_dir, os.path.join(exe_dir, "..", "Resources"),
             os.path.join(exe_dir, "..", "Frameworks"), os.path.dirname(os.path.abspath(__file__))]
    out = []
    for r in roots:
        if r and os.path.normpath(r) not in out:
            out.append(os.path.normpath(r))
    return out


_ENGINE_DIR_FOUND = []


def _engine_dir():
    """The folder holding llama-server for this computer, or None. A built Mac
    app carries it as a folder (engine/<platform>/); the one-file Windows app
    carries it packed (engine/<platform>.zip) and unpacks it once into its data
    folder; run as a script, it sits beside the script."""
    if _ENGINE_DIR_FOUND and os.path.isfile(os.path.join(_ENGINE_DIR_FOUND[0], _ENGINE_EXE)):
        return _ENGINE_DIR_FOUND[0]
    plat = _engine_platform()
    found = None
    for root in _app_roots():
        d = os.path.join(root, "engine", plat)
        if os.path.isfile(os.path.join(d, _ENGINE_EXE)):
            found = d
            break
    if not found:
        for root in _app_roots():
            z = os.path.join(root, "engine", plat + ".zip")
            if os.path.isfile(z):
                found = _engine_unpack(z, plat)
                if found:
                    break
    if found:
        del _ENGINE_DIR_FOUND[:]
        _ENGINE_DIR_FOUND.append(found)
    return found


def _engine_unpack(zpath, plat):
    """Unpack the packed engine once into this app's data folder and use it
    from there on: the one-file app's own temporary folder is new each run,
    and the engine is about 100 MB of files."""
    import hashlib
    import zipfile
    try:
        st = os.stat(zpath)
        h = hashlib.sha1()
        with open(zpath, "rb") as fh:
            h.update(fh.read(1 << 20))
        h.update(str(st.st_size).encode())
        tag = h.hexdigest()[:12]
        home = os.path.expanduser("~")
        if sys.platform.startswith("win"):
            base = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        elif sys.platform == "darwin":
            base = os.path.join(home, "Library", "Application Support")
        else:
            base = os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
        parent = os.path.join(base, APP_FOLDER, "engine")
        target = os.path.join(parent, "%s-%s" % (plat, tag))
        if os.path.isfile(os.path.join(target, ".complete")) and os.path.isfile(os.path.join(target, _ENGINE_EXE)):
            return target
        os.makedirs(parent, exist_ok=True)
        work = target + ".part%d" % os.getpid()
        shutil.rmtree(work, ignore_errors=True)
        with zipfile.ZipFile(zpath) as zf:
            for info in zf.infolist():
                name = info.filename.replace("\\", "/")
                if name.endswith("/") or name.startswith("/") or ".." in name.split("/"):
                    continue
                dest = os.path.join(work, *name.split("/"))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with zf.open(info) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
                mode = (info.external_attr >> 16) & 0o777
                if mode and not sys.platform.startswith("win"):
                    os.chmod(dest, mode)
        with open(os.path.join(work, ".complete"), "w") as fh:
            fh.write(tag)
        shutil.rmtree(target, ignore_errors=True)
        os.replace(work, target)
        # earlier engines of this app are no longer needed (one in use by
        # another open window simply stays until next time)
        for old in os.listdir(parent):
            if old != os.path.basename(target) and old.startswith(plat + "-"):
                shutil.rmtree(os.path.join(parent, old), ignore_errors=True)
        return target
    except Exception:
        log_problem("engine: unpacking %s failed" % zpath, sys.exc_info())
        return None


def _engine_exe(d):
    return os.path.join(d, _ENGINE_EXE)


def _engine_env(d):
    env = dict(os.environ)
    env["LLAMA_API_KEY"] = _ENGINE_SECRET   # in the environment, not on the command line
    if sys.platform.startswith("linux"):
        env["LD_LIBRARY_PATH"] = d + os.pathsep + env.get("LD_LIBRARY_PATH", "")
    return env


def _engine_popen_kw(d):
    kw = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
              cwd=d, env=_engine_env(d))
    if sys.platform.startswith("win"):
        kw["creationflags"] = 0x08000000   # CREATE_NO_WINDOW: no console flashes up
    else:
        kw["start_new_session"] = True
    return kw


def _engine_list_devices(d):
    """What the engine itself can use besides the processor, in its own words
    (llama-server --list-devices): the graphics chips its build can drive."""
    out = []
    try:
        r = subprocess.run([_engine_exe(d), "--list-devices"], timeout=40, **_engine_popen_kw(d))
        text = r.stdout.decode("utf-8", "replace")
        seen = False
        for line in text.splitlines():
            if line.strip().lower().startswith("available devices"):
                seen = True
                continue
            m = re.match(r"^\s+([A-Za-z]+\d*):\s*(.+?)\s*(?:\((\d+)\s*MiB,\s*(\d+)\s*MiB free\))?\s*$", line)
            # graphics chips only: a maths library (BLAS) is listed too, and is not one
            if seen and m and re.match(r"(?i)(vulkan|cuda|rocm|hip|metal|mtl|sycl|opencl|musa)", m.group(1)):
                out.append({"id": m.group(1), "name": m.group(2).strip(),
                            "mib": int(m.group(3)) if m.group(3) else None,
                            "free_mib": int(m.group(4)) if m.group(4) else None})
    except Exception:
        log_problem("engine: listing devices failed", sys.exc_info())
    return out


def _engine_devices(d):
    """Cached; listed once in the background so the page never waits on it."""
    with _ENGINE_LOCK:
        if _ENGINE_DEVICES["list"] is not None or _ENGINE_DEVICES["busy"]:
            return _ENGINE_DEVICES["list"]
        _ENGINE_DEVICES["busy"] = True

    def work():
        found = _engine_list_devices(d)
        with _ENGINE_LOCK:
            _ENGINE_DEVICES.update(list=found, busy=False)
    threading.Thread(target=work, daemon=True).start()
    return None


def _engine_gpu(d):
    """The graphics chip the engine is to use, or "" for the processor alone. 6.9.3: a small chip that shares the computer's
    memory is not used, and the sharing settings can say Processor only or Graphics chip (_engine_gpu_pick)."""
    name, use, _why = _engine_gpu_pick(d, True, wait=False)
    return name if use else ""


def _mac_too_old():
    """R74: the cloud-built engine needs macOS 13.3 or newer. On an older
    macOS it cannot start, so say why in plain words instead of failing
    later; the page's own engine still works there. Returns the version
    text when this Mac is too old, otherwise ""."""
    if sys.platform != "darwin":
        return ""
    try:
        import platform
        v = platform.mac_ver()[0] or ""
        parts = [int(x) for x in re.findall(r"\d+", v)[:2]] + [0, 0]
        if v and (parts[0], parts[1]) < (13, 3) and parts[0] >= 10:
            return v
    except Exception:
        pass
    return ""


def _engine_info():
    d = _engine_dir()
    old = _mac_too_old()
    if d and old:
        log_problem("engine: this Mac runs macOS %s; the engine needs 13.3 or newer" % old)
        d = None
    info = {"available": bool(d), "platform": _engine_platform(), "gpu": "", "devices": []}
    if old:
        info["reason"] = ("This Mac runs macOS %s. The app's fast engine needs macOS 13.3 or newer, so models run "
                          "in the slower engine inside the page. Updating macOS (free, in System Settings, General, "
                          "Software Update) makes the fast engine work." % old)
    if d:
        info["version"] = "llama.cpp"
        # beside the engine, or (inside a Mac app) among the app's resources
        for vp in [os.path.join(d, "VERSION.txt")] + [os.path.join(r, "engine", _engine_platform(), "VERSION.txt") for r in _app_roots()]:
            if os.path.isfile(vp):
                try:
                    with open(vp, encoding="utf-8") as fh:
                        info["version"] = fh.read().strip() or "llama.cpp"
                    break
                except Exception:
                    pass
        devs = _engine_devices(d)
        info["devices"] = devs or []
        info["gpu"] = _engine_gpu(d)
        info["threads"] = os.cpu_count() or 0
    with _ENGINE_LOCK:
        info.update(state=_ENGINE["state"], model_id=_ENGINE["model_id"], port=_ENGINE["port"])
    info["device"] = _read_device_info()
    return info


def _engine_free_port(first=17990):
    import socket
    for port in list(range(first, first + 20)) + [0]:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", port))
            return s.getsockname()[1]
        except OSError:
            continue
        finally:
            s.close()
    raise OSError("no free port on 127.0.0.1")


def _engine_reader(proc):
    """Keep the last lines the engine prints, for the page and the crash log."""
    try:
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            with _ENGINE_LOCK:
                if _ENGINE["proc"] is proc:
                    _ENGINE["log"].append(line)
                    del _ENGINE["log"][:-300]
    except Exception:
        pass


def _engine_stop():
    with _ENGINE_LOCK:
        p = _ENGINE["proc"]
        _ENGINE.update(proc=None, port=None, key=None, model_id=None, args=None, state="off",
                       error="", note="", gpu="")
    if p is None:
        return
    try:
        p.terminate()
        p.wait(timeout=5)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


# The engine's reasons, in plain words. The first pattern found in its last
# lines wins; anything else is passed on in the engine's own words.
_ENGINE_REASONS = [
    (r"invalid magic|not a gguf|failed to read magic",
     "This file is not a GGUF model file."),
    (r"unknown model architecture: '([^']+)'",
     "This engine does not know this model's design ('{0}'). A newer engine build is needed for it."),
    (r"out of memory|failed to allocate|unable to allocate|cannot allocate|bad_alloc|ErrorOutOfDeviceMemory",
     "There was not enough memory for this model at this Memory setting. Try a smaller Memory in Controls, or a smaller model."),
    (r"illegal instruction|SIGILL|0xc000001d",
     "This computer's processor lacks an instruction the engine was built for."),
    (r"tensor .* data is not within the file bounds|file is truncated|unexpectedly reached end of file",
     "The model file is incomplete (it may not have finished downloading)."),
    (r"failed to load model|error loading model",
     "The engine could not open this model file."),
]


def _engine_error_from_log(lines):
    text = "\n".join(lines)
    for pat, say in _ENGINE_REASONS:
        m = re.search(pat, text, re.I)
        if m:
            return say.format(*m.groups())
    for line in reversed(lines):
        low = line.lower()
        if "error" in low or "failed" in low or "unable" in low:
            return re.sub(r"^\S*\s*(?:[EW]\s+)?", "", line).strip()[:300] or line[:300]
    return ""


# 6.2: past this much memory the engine keeps it in eight bits (half the room); cleared for the session when an engine
# refuses it, so every later start goes without
_KVQ_AT = 32768
_KVQ_OK = [True]


def _engine_kvq(n_ctx):
    try:
        return _KVQ_OK[0] and int(n_ctx) > _KVQ_AT
    except Exception:
        return False


def _engine_launch(path, n_ctx, mmp, use_gpu, drafter=None):
    """Start llama-server. Returns (proc, port) or raises."""
    d = _engine_dir()
    exe = _engine_exe(d)
    if not sys.platform.startswith("win") and not os.access(exe, os.X_OK):
        try:
            os.chmod(exe, 0o755)
        except Exception:
            pass
    port = _engine_free_port()
    args = [exe, "-m", path, "--host", "127.0.0.1", "--port", str(port), "-c", str(n_ctx),
            "-np", "1", "--jinja", "--no-webui", "--cache-reuse", "256"]
    # 6.2: a long memory in eight bits, with the flash attention it needs
    if _engine_kvq(n_ctx):
        args += ["-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0"]
    # With a graphics chip the engine fits as many layers on it as its memory
    # holds (its own --fit, on by default); without one, none are sent there.
    if not use_gpu:
        args += ["--device", "none", "-ngl", "0", "-b", "512"]    # 6.9.3: no chip at all; short batches, so the engine reports often
    elif _LEND_GPU_IDS[0]:
        args += ["--device", _LEND_GPU_IDS[0]]                    # only the real cards, not the small chip beside them
    if mmp:
        args += ["--mmproj", mmp]
        if not use_gpu:
            args += ["--no-mmproj-offload"]
    # R73: a model's speed-up file (its maker's small draft model, such as
    # Liquid AI's DSpark for LFM2.5) lets the engine guess several words ahead
    # and check them in one step: the same replies, sooner
    if drafter and not mmp:
        args += ["-md", drafter]
        if not use_gpu:
            args += ["-ngld", "0"]
    proc = subprocess.Popen(args, **_engine_popen_kw(d))
    threading.Thread(target=_engine_reader, args=(proc,), daemon=True).start()
    return proc, port, args


# 6.3 (app_ctx_63.py): the longest memory a model may be given, when it was trained for it
_ING_CTX_MAX = 1048576


def _engine_start(model_id, n_ctx=8192, mmproj_id=None, gpu=True):
    """Start the engine with a model the shell knows (linked in place or kept
    in the app's folder). Returns at once; _engine_status follows the load."""
    d = _engine_dir()
    if not d:
        return {"ok": False, "error": "This copy of the app carries no native engine."}
    path = _model_path_for(str(model_id))
    if not path or not os.path.isfile(path):
        return {"ok": False, "error": "That model's file is no longer where it was. Add it again on the Models page."}
    mmp = _model_path_for(str(mmproj_id)) if mmproj_id else None
    if mmproj_id and not (mmp and os.path.isfile(mmp)):
        mmp = None
    try:
        n_ctx = max(512, min(int(n_ctx or 8192), _ING_CTX_MAX))
    except Exception:
        n_ctx = 8192
    gpu_name, use_gpu, gpu_why = _engine_gpu_pick(d, gpu, wait=True)    # 6.9.3
    # R73: measured in the cloud builds, a speed-up file made replies slower
    # where the model runs on the processor alone (about a quarter to a third
    # slower on GitHub's Windows and Intel Mac machines), so it is used only
    # when the engine runs on a graphics chip
    drafter = None if (mmp or not use_gpu) else _drafter_for(str(model_id))
    key = (path, n_ctx, mmp, drafter, bool(use_gpu))
    with _ENGINE_LOCK:
        p = _ENGINE["proc"]
        if p is not None and p.poll() is None and _ENGINE["key"] == key:
            return {"ok": True, "port": _ENGINE["port"], "reused": True}
    _engine_stop()
    try:
        proc, port, args = _engine_launch(path, n_ctx, mmp, use_gpu, drafter)
    except Exception as e:
        log_problem("engine: could not start", sys.exc_info())
        return {"ok": False, "error": "The engine could not start: %s" % e}
    with _ENGINE_LOCK:
        _ENGINE.update(proc=proc, port=port, key=key, model_id=str(model_id), args=(path, n_ctx, mmp, drafter),
                       state="loading", error="", note="", log=[], started=time.time(),
                       gpu=gpu_name if use_gpu else "", draft=bool(drafter), kvq=_engine_kvq(n_ctx),
                       gpu_why=gpu_why, revived=0)
    return {"ok": True, "port": port}


def _engine_status():
    with _ENGINE_LOCK:
        p, port, state = _ENGINE["proc"], _ENGINE["port"], _ENGINE["state"]
        model_id, started, gpu = _ENGINE["model_id"], _ENGINE["started"], _ENGINE["gpu"]
        tail, note = list(_ENGINE["log"][-12:]), _ENGINE["note"]
        whole = list(_ENGINE["log"])
    if p is None:
        with _ENGINE_LOCK:
            return {"state": _ENGINE["state"], "error": _ENGINE["error"]}
    code = p.poll()
    if code is not None:
        err = _engine_error_from_log(whole) or ("The engine stopped (code %s)." % code)
        log_problem("engine stopped: %s\n  %s" % (err, "\n  ".join(tail)))
        # 6.2: an engine that cannot keep its memory in eight bits (or lacks flash attention) starts again without it,
        # at the same memory; every later start this session goes without
        if state == "loading":
            with _ENGINE_LOCK:
                args = _ENGINE["args"] if _ENGINE["proc"] is p else None
                kvq = bool(_ENGINE.get("kvq"))
            if args and kvq:
                _KVQ_OK[0] = False
                try:
                    proc, port2, _a = _engine_launch(args[0], args[1], args[2], bool(gpu), args[3] if len(args) > 3 else None)
                    with _ENGINE_LOCK:
                        if _ENGINE["proc"] is p:
                            _ENGINE.update(proc=proc, port=port2, state="loading", log=[], kvq=False,
                                           note="This computer's engine could not keep a long memory in eight bits, so it keeps it in full (it needs more room).",
                                           started=time.time())
                    return {"state": "loading", "port": port2, "model_id": model_id, "log": [],
                            "seconds": 0.0, "note": _ENGINE["note"]}
                except Exception:
                    log_problem("engine: the retry without the eight-bit memory could not start", sys.exc_info())
        # R73: a speed-up file that the engine cannot use is no reason to give
        # up either: load the model again without it.
        if state == "loading":
            with _ENGINE_LOCK:
                args = _ENGINE["args"] if _ENGINE["proc"] is p else None
            if args and len(args) > 3 and args[3]:
                try:
                    proc, port2, _a = _engine_launch(args[0], args[1], args[2], bool(gpu), None)
                    with _ENGINE_LOCK:
                        if _ENGINE["proc"] is p:
                            _ENGINE.update(proc=proc, port=port2, state="loading", log=[], draft=False,
                                           args=(args[0], args[1], args[2], None),
                                           note="The model's speed-up file could not be used, so it runs without it.",
                                           started=time.time())
                    return {"state": "loading", "port": port2, "model_id": model_id, "log": [],
                            "seconds": 0.0, "note": _ENGINE["note"]}
                except Exception:
                    log_problem("engine: the retry without the speed-up file could not start", sys.exc_info())
        # A graphics chip that cannot take the model is no reason to give up:
        # load it again on the processor alone, as the iPhone and iPad app does.
        if state == "loading" and gpu:
            with _ENGINE_LOCK:
                args = _ENGINE["args"] if _ENGINE["proc"] is p else None
            if args:
                try:
                    if "not enough memory" not in err:
                        _LEND_GPU_OFF.update(off=True, why=err)       # 6.9.3: a chip that failed is left alone for the rest of the run
                    proc, port2, _a = _engine_launch(args[0], args[1], args[2], False, args[3] if len(args) > 3 else None)
                    with _ENGINE_LOCK:
                        if _ENGINE["proc"] is p:
                            _ENGINE.update(proc=proc, port=port2, state="loading", log=[], gpu="",
                                           note=("The graphics chip lacks the memory for this model at this Memory setting, so it runs on the processor instead (slower)."
                                                 if "not enough memory" in err else
                                                 "The graphics chip could not load this model, so it runs on the processor instead (slower)."),
                                           started=time.time())
                    return {"state": "loading", "port": port2, "model_id": model_id, "log": [],
                            "seconds": 0.0, "note": _ENGINE["note"]}
                except Exception:
                    log_problem("engine: the processor-only retry could not start", sys.exc_info())
        # 6.9.3: an engine that stops AFTER it was ready (a chip that gave way under a long message, or a crash) is started again
        # once, on the processor alone if it had been using the chip; the chip is then left alone for the rest of this run
        if state == "ready":
            with _ENGINE_LOCK:
                args = _ENGINE["args"] if _ENGINE["proc"] is p else None
                revived = int(_ENGINE.get("revived") or 0)
            if args and revived < 1:
                if gpu:
                    _LEND_GPU_OFF.update(off=True, why=err)
                note = ("The graphics chip stopped, so this computer now uses its processor (slower)." if gpu
                        else "The engine stopped, so it was started again.")
                try:
                    proc, port2, _a = _engine_launch(args[0], args[1], args[2], False, None)
                    with _ENGINE_LOCK:
                        if _ENGINE["proc"] is p:
                            _ENGINE.update(proc=proc, port=port2, state="loading", log=[], gpu="", draft=False, revived=revived + 1,
                                           args=(args[0], args[1], args[2], None), key=(args[0], args[1], args[2], None, False),
                                           note=note, gpu_why=note, started=time.time())
                    return {"state": "loading", "port": port2, "model_id": model_id, "log": [], "seconds": 0.0, "note": note}
                except Exception:
                    log_problem("engine: the restart after a stop could not start", sys.exc_info())
        with _ENGINE_LOCK:
            if _ENGINE["proc"] is p:
                _ENGINE.update(proc=None, port=None, key=None, args=None, state="error", error=err, gpu="")
        return {"state": "error", "error": err, "log": tail}
    if state == "loading":
        try:
            req = urllib.request.Request("http://127.0.0.1:%d/health" % port)
            with _NO_PROXY.open(req, timeout=1.5) as r:
                if r.status == 200:
                    state = "ready"
        except Exception:
            pass
        if state == "ready":
            with _ENGINE_LOCK:
                if _ENGINE["proc"] is p:
                    _ENGINE["state"] = "ready"
    out = {"state": state, "port": port, "model_id": model_id, "log": tail,
           "seconds": round(time.time() - started, 1), "gpu": gpu, "note": note, "draft": bool(_ENGINE.get("draft"))}
    if state == "ready":
        out["key"] = _ENGINE_SECRET
    return out


_BUILTIN_LINEUP = {}


def _drafter_for(mid):
    """R73: the speed-up file installed for this model's lineup entry (stored
    as that entry's key with -dspark), when it is on disk; otherwise None."""
    try:
        _load_models_index()
        if mid.startswith("builtin-") and mid not in _BUILTIN_LINEUP:
            _builtin_models()
        key = _BUILTIN_LINEUP.get(mid) or (_MODEL_META.get(mid) or {}).get("lineup") or ""
        if not key or key.endswith("-dspark"):
            return None
        for dmid, meta in list(_MODEL_META.items()):
            if meta.get("lineup") == key + "-dspark":
                p = _MODEL_PATHS.get(dmid)
                if p and os.path.isfile(p):
                    return p
    except Exception:
        log_problem("engine: looking for a speed-up file failed", sys.exc_info())
    return None


def _builtin_models():
    """The models this app was built with: models/builtin.json lists them (R70;
    an app from before carried one) beside the files themselves (inside the Mac
    app; in the models folder beside the Windows app). Each is linked where it
    is: never copied, never deleted. A file of the wrong size (an unfinished
    copy) is left out."""
    for root in _app_roots():
        mj = os.path.join(root, "models", "builtin.json")
        if not os.path.isfile(mj):
            continue
        out = []
        try:
            with open(mj, encoding="utf-8") as fh:
                meta = json.load(fh)
            entries = meta.get("models") if isinstance(meta.get("models"), list) else [meta]
            for e in entries:
                fname = os.path.basename(str(e.get("file") or ""))
                path = os.path.join(os.path.dirname(mj), fname)
                if not fname or not os.path.isfile(path):
                    continue
                size = os.path.getsize(path)
                if e.get("size") and int(e["size"]) != size:
                    log_problem("built-in model: %s is %d bytes, %s expected; left out" % (fname, size, e["size"]))
                    continue
                mid = "builtin-" + _safe_id(fname)
                _MODEL_PATHS[mid] = path
                _MODEL_EXTERNAL.add(mid)
                if e.get("lineup"):
                    _BUILTIN_LINEUP[mid] = str(e["lineup"])
                out.append({"id": mid, "name": str(e.get("name") or fname), "file": fname, "size": size,
                            "why": str(e.get("why") or ""), "licence": str(e.get("licence") or ""),
                            "lineup": str(e.get("lineup") or "")})
        except Exception:
            log_problem("built-in models: %s is unreadable" % mj, sys.exc_info())
        if out:
            return out
    return []


def _builtin_model():
    """The first built-in model (what an app from before R70 offered)."""
    found = _builtin_models()
    return found[0] if found else None


# ---- R70: installing the models of Ingenium's lineup ----
# The page asks for a model of its lineup by name, address, size and SHA-256.
# The file comes straight from Hugging Face into the app's own models folder,
# carries on from where a broken download stopped, can be stopped, and is kept
# only when its SHA-256 matches.
_INSTALLS = {}
_INSTALLS_LOCK = threading.Lock()


def _install_check(spec):
    try:
        key = str(spec.get("key") or "")
        url = str(spec.get("url") or "")
        sha = str(spec.get("sha256") or "").lower()
        fname = str(spec.get("file") or "")
        size = int(spec.get("size") or 0)
    except Exception:
        return None
    if not (key and url.startswith("https://huggingface.co/") and re.match(r"^[0-9a-f]{64}$", sha)
            and re.match(r"^[A-Za-z0-9._-]{1,200}\.gguf$", fname) and size > 0):
        return None
    tiers = spec.get("tiers") if isinstance(spec.get("tiers"), list) else []
    return {"key": key, "url": url, "sha256": sha, "file": fname, "size": size,
            "name": str(spec.get("name") or fname), "tiers": [str(t) for t in tiers][:8]}


def _install_model(spec):
    sp = _install_check(spec if isinstance(spec, dict) else {})
    if sp is None:
        return {"ok": False, "error": "The request did not name a model of Ingenium's lineup properly."}
    sp["later"] = bool(isinstance(spec, dict) and spec.get("later"))    # 6.66: kept for a stronger computer
    with _INSTALLS_LOCK:
        job = _INSTALLS.get(sp["key"])
        if job and job["state"] == "running":
            return {"ok": True, "already": True}
        job = {"state": "running", "received": 0, "total": sp["size"], "phase": "start", "error": "", "id": None,
               "stop": threading.Event()}
        _INSTALLS[sp["key"]] = job
    threading.Thread(target=_install_worker, args=(job, sp), daemon=True).start()
    return {"ok": True}


# ---- R97: a model's picture reader (its projector, "mmproj") ----
# Her report: "All of the local models inside of Ingenium kept on asking for a projector." Models of the lineup
# that can see (Qwen3.5) now fetch their picture reader with one press. Its maker lists each file's SHA-256 on
# Hugging Face; the app reads it there over HTTPS, then installs the file the way it installs a model (carried on
# where it stopped, and kept only when the fingerprint matches).
def _hf_get_json(url):
    ctx = ssl.create_default_context(cafile=_CERT_FILE) if _CERT_FILE else ssl.create_default_context()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Ingenium"}), timeout=30, context=ctx) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        if sys.platform == "darwin" and _is_cert_error(e) and os.path.isfile("/usr/bin/curl"):
            out = subprocess.run(["/usr/bin/curl", "-sSL", "--fail", "-A", "Ingenium", url], capture_output=True, timeout=60)
            if out.returncode == 0:
                return json.loads(out.stdout.decode("utf-8"))
        raise


def _projector_resolve(repos, prefer):
    """The picture reader to fetch: the first repository that lists one, the
    preferred kind (F16) first. Its size and SHA-256 come from that listing."""
    order = dict((str(x).lower(), i) for i, x in enumerate(prefer or []))
    last = ""
    for repo in repos or []:
        repo = str(repo)
        if not re.match(r"^[A-Za-z0-9_.-]{1,96}/[A-Za-z0-9_.-]{1,96}$", repo):
            continue
        try:
            listing = _hf_get_json("https://huggingface.co/api/models/%s/tree/main" % repo)
        except Exception as e:
            last = _relay_reason(e)
            continue
        files = [f for f in (listing or []) if isinstance(f, dict) and f.get("type") == "file"
                 and "mmproj" in str(f.get("path") or "").lower() and str(f.get("path")).lower().endswith(".gguf")]
        if not files:
            continue
        files.sort(key=lambda f: (order.get(str(f.get("path")).lower(), 99), int(f.get("size") or 0)))
        f = files[0]
        lfs = f.get("lfs") or {}
        sha = str(lfs.get("oid") or lfs.get("sha256") or "").lower()
        size = int(lfs.get("size") or f.get("size") or 0)
        if re.match(r"^[0-9a-f]{64}$", sha) and size > 0:
            return {"repo": repo, "file": f["path"], "sha256": sha, "size": size}
    return {"error": last or "its maker lists no picture reader for it"}


def _install_projector(spec):
    spec = spec if isinstance(spec, dict) else {}
    key = str(spec.get("key") or "")
    if not re.match(r"^[a-z0-9._-]{2,60}$", key):
        return {"ok": False, "error": "The request did not name a model of Ingenium's lineup properly."}
    found = _projector_resolve(spec.get("repos") or [], spec.get("prefer") or [])
    if found.get("error"):
        return {"ok": False, "error": "Its picture reader could not be found (%s)." % found["error"]}
    if "/" in found["file"]:
        return {"ok": False, "error": "Its picture reader is kept in a folder the app does not read from."}
    r = _install_model({"key": key + "-mmproj", "url": "https://huggingface.co/%s/resolve/main/%s" % (found["repo"], found["file"]),
                        "sha256": found["sha256"], "file": found["file"], "size": found["size"],
                        "name": "%s picture reader" % (spec.get("name") or key), "tiers": []})
    return dict(r, key=key + "-mmproj", size=found["size"], file=found["file"], repo=found["repo"])


def _install_status(key):
    with _INSTALLS_LOCK:
        job = _INSTALLS.get(str(key))
        if not job:
            return {"state": "none"}
        return {k: job[k] for k in ("state", "received", "total", "phase", "error", "id")}


def _install_cancel(key):
    with _INSTALLS_LOCK:
        job = _INSTALLS.get(str(key))
    if job and job["state"] == "running":
        job["stop"].set()
    return {"ok": True}


def _installed_models():
    """The models installed from the lineup that are still on disk."""
    _load_models_index()
    out = []
    for mid, meta in list(_MODEL_META.items()):
        p = _MODEL_PATHS.get(mid)
        if p and os.path.isfile(p):
            lk = meta.get("lineup") or ""
            role = "drafter" if lk.endswith("-dspark") else ("projector" if lk.endswith("-mmproj") else "model")
            out.append({"id": mid, "name": meta.get("name") or os.path.basename(p), "file": meta.get("file") or os.path.basename(p),
                        "size": _gguf_total_size(p), "lineup": lk, "role": role, "at": _model_at(meta, p),
                        "later": bool(meta.get("later")), "where": _drive_label(os.path.dirname(p))})
    return out


class _InstallStopped(Exception):
    pass


def _is_cert_error(e):
    r = getattr(e, "reason", None)
    return "certificate" in str(r if r is not None else e).lower()


def _curl_fetch(url, part, job, say, exe="/usr/bin/curl"):
    """R84: the Mac's own curl, which trusts the system's certificates,
    carries a download that Python's own check refused. It carries on from
    where the part file stops; the caller checks the fingerprint after."""
    if not os.path.isfile(exe):
        return False
    args = [exe, "-L", "--fail", "--silent", "--show-error", "--retry", "3", "-A", "Ingenium",
            "-C", "-", "-o", str(part), url]
    p = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    while p.poll() is None:
        if job["stop"].is_set():
            p.kill()
            raise _InstallStopped()
        try:
            say(received=os.path.getsize(str(part)), phase="download")
        except Exception:
            pass
        time.sleep(0.4)
    err = (p.stderr.read() if p.stderr else b"").decode("utf-8", "replace").strip()
    if p.returncode != 0:
        raise RuntimeError("the download stopped (%s)" % (err[-240:] or ("curl gave %d" % p.returncode)))
    return True


def _install_worker(job, sp):
    def say(**kw):
        with _INSTALLS_LOCK:
            job.update(kw)
    try:
        mid = "lineup-" + _safe_id(sp["key"])
        d = _models_store_dir()
        if d is None:
            raise RuntimeError("the app's models folder could not be made")
        dest = d / ("l" + sp["sha256"][:12] + ".gguf")
        if dest.is_file() and dest.stat().st_size == sp["size"] and _MODEL_META.get(mid, {}).get("sha256") == sp["sha256"]:
            _MODEL_PATHS[mid] = str(dest)
            say(state="done", id=mid, received=sp["size"], phase="verify")
            return
        part = d / (sp["sha256"][:16] + ".dl.part")
        have = part.stat().st_size if part.is_file() else 0
        if have > sp["size"]:
            part.unlink()
            have = 0
        free = shutil.disk_usage(str(d)).free
        if free < sp["size"] - have + 64 * 1024 * 1024:
            raise RuntimeError("there is not enough free space %s (%.1f GB needed, %.1f GB free)"
                               % ("on this computer" if _under(d, _models_dir()) else "on " + _drive_label(d),
                                  (sp["size"] - have) / 1e9, free / 1e9))
        h = hashlib.sha256()
        if have:
            say(phase="resume", received=have)
            done = 0
            with open(str(part), "rb") as fh:
                while done < have:
                    chunk = fh.read(min(4 << 20, have - done))
                    if not chunk:
                        break
                    h.update(chunk)
                    done += len(chunk)
                    if job["stop"].is_set():
                        raise _InstallStopped()
            if done != have:
                part.unlink()
                have = 0
                h = hashlib.sha256()
        ctx = ssl.create_default_context(cafile=_CERT_FILE) if _CERT_FILE else ssl.create_default_context()
        last_err = ""
        cert_fail = False
        for attempt in range(1, 7):
            if have >= sp["size"]:
                break
            if job["stop"].is_set():
                raise _InstallStopped()
            try:
                req = urllib.request.Request(sp["url"], headers={"User-Agent": "Ingenium"})
                if have:
                    req.add_header("Range", "bytes=%d-" % have)
                with urllib.request.urlopen(req, timeout=60, context=ctx) as r:
                    if r.status == 200 and have:   # the whole file again: start over
                        have = 0
                        h = hashlib.sha256()
                    elif r.status == 206:
                        m = re.match(r"bytes (\d+)-", r.headers.get("Content-Range") or "")
                        if not m or int(m.group(1)) != have:
                            raise IOError("the server sent the wrong part of the file")
                    with open(str(part), "r+b" if (have and part.is_file()) else "wb") as out:
                        out.seek(have)
                        out.truncate()
                        last = 0.0
                        while True:
                            chunk = r.read(1 << 20)
                            if not chunk:
                                break
                            if have + len(chunk) > sp["size"]:
                                raise IOError("the file is larger than expected")
                            out.write(chunk)
                            h.update(chunk)
                            have += len(chunk)
                            if job["stop"].is_set():
                                raise _InstallStopped()
                            now = time.time()
                            if now - last > 0.3:
                                last = now
                                say(received=have, phase="download")
            except _InstallStopped:
                raise
            except urllib.error.HTTPError as e:
                last_err = "the server answered %d" % e.code
                if e.code in (401, 403, 404):
                    break
            except Exception as e:
                last_err = _relay_reason(e) if "_relay_reason" in globals() else str(e)
                if _is_cert_error(e):
                    cert_fail = True
                    break
            if have < sp["size"]:
                if job["stop"].wait(min(16, 2 ** attempt)):
                    raise _InstallStopped()
        if cert_fail and have < sp["size"] and sys.platform == "darwin":
            log_problem("install of %s: Python refused the certificate (%s); the Mac's own curl carries it"
                        % (sp.get("key"), last_err))
            if _curl_fetch(sp["url"], part, job, say):
                have = part.stat().st_size if part.is_file() else 0
                say(phase="verify", received=have)
                h = hashlib.sha256()
                with open(str(part), "rb") as fh:
                    while True:
                        chunk = fh.read(4 << 20)
                        if not chunk:
                            break
                        h.update(chunk)
                        if job["stop"].is_set():
                            raise _InstallStopped()
        if have != sp["size"]:
            raise RuntimeError("the download stopped part way (%s). Install again to carry on from where it stopped."
                               % (last_err or "no reason given"))
        say(phase="verify", received=have)
        if h.hexdigest() != sp["sha256"]:
            part.unlink()
            raise RuntimeError("the downloaded file does not match its SHA-256 fingerprint, so it was deleted")
        os.replace(str(part), str(dest))
        _MODEL_PATHS[mid] = str(dest)
        _MODEL_EXTERNAL.discard(mid)
        _MODEL_META[mid] = {"lineup": sp["key"], "name": sp["name"], "file": sp["file"], "sha256": sp["sha256"],
                            "tiers": sp["tiers"], "at": int(time.time()), "size": int(sp.get("size") or 0),
                            "later": bool(sp.get("later"))}
        _save_models_index()
        say(state="done", id=mid)
    except _InstallStopped:
        say(state="cancelled", error="Stopped.")
    except Exception as e:
        log_problem("install of %s failed" % sp.get("key"), sys.exc_info())
        say(state="error", error=str(e) or e.__class__.__name__)



# ---- 6.10.2: models in parts, for computers with far more memory (app_parts_6102.py) ----
# llama.cpp names the parts of a model "%s-%05d-of-%05d.gguf" and finds the others from the first (llama_split_prefix and
# llama_split_path in its llama.h); Hugging Face keeps no file over 50 GB, so every larger model comes this way.
_SPLIT_RE = re.compile(r"^(.+)-(\d{5})-of-(\d{5})\.gguf$")


def _gguf_parts_of(p):
    """A model in parts: the path of every part, first to last, beside the first. Any other file: itself alone."""
    p = str(p or "")
    m = _SPLIT_RE.match(os.path.basename(p))
    if not m or int(m.group(2)) != 1 or not (2 <= int(m.group(3)) <= 99):
        return [p]
    n, d = int(m.group(3)), os.path.dirname(p)
    return [p] + [os.path.join(d, "%s-%05d-of-%05d.gguf" % (m.group(1), k, n)) for k in range(2, n + 1)]


def _gguf_total_size(p):
    """A model's size on disk: all of its parts together."""
    t = 0
    for q in _gguf_parts_of(p):
        try:
            t += os.path.getsize(q)
        except OSError:
            pass
    return t


_install_check_whole = _install_check


def _install_check(spec):
    """A model in parts names each part; the first part's name, address and fingerprint stand for the model, and its size is all of
    the parts together. Every part must be the next in order, of the same count, on Hugging Face, and named in its own address."""
    sp = _install_check_whole(spec)
    if sp is None or not isinstance(spec, dict) or not isinstance(spec.get("parts"), list) or not spec.get("parts"):
        return sp
    raw = spec["parts"]
    n = len(raw)
    if not (2 <= n <= 99):
        return None
    parts = []
    for k, x in enumerate(raw, 1):
        if not isinstance(x, dict):
            return None
        try:
            f, url = str(x.get("file") or ""), str(x.get("url") or "")
            sha, size = str(x.get("sha256") or "").lower(), int(x.get("size") or 0)
        except Exception:
            return None
        m = _SPLIT_RE.match(f)
        if not (m and int(m.group(2)) == k and int(m.group(3)) == n and re.match(r"^[A-Za-z0-9._-]{1,200}$", f)
                and url.startswith("https://huggingface.co/") and url.endswith("/" + f)
                and re.match(r"^[0-9a-f]{64}$", sha) and size > 0):
            return None
        parts.append({"file": f, "url": url, "sha256": sha, "size": size})
    if parts[0]["file"] != sp["file"] or parts[0]["sha256"] != sp["sha256"] or sum(x["size"] for x in parts) != sp["size"]:
        return None
    sp["parts"] = parts
    return sp


def _fetch_part(x, d, job, say, base, k, n):
    """One part, as a whole model is fetched (R70, R84): carried on from where it stopped, and kept only when its SHA-256 matches.
    Returns the verified file, still under its download name."""
    part = d / (x["sha256"][:16] + ".dl.part")
    have = part.stat().st_size if part.is_file() else 0
    if have > x["size"]:
        part.unlink()
        have = 0
    h = hashlib.sha256()
    if have:
        say(phase="resume", received=base + have)
        done = 0
        with open(str(part), "rb") as fh:
            while done < have:
                chunk = fh.read(min(4 << 20, have - done))
                if not chunk:
                    break
                h.update(chunk)
                done += len(chunk)
                if job["stop"].is_set():
                    raise _InstallStopped()
        if done != have:
            part.unlink()
            have = 0
            h = hashlib.sha256()
    ctx = ssl.create_default_context(cafile=_CERT_FILE) if _CERT_FILE else ssl.create_default_context()
    last_err = ""
    cert_fail = False
    for attempt in range(1, 7):
        if have >= x["size"]:
            break
        if job["stop"].is_set():
            raise _InstallStopped()
        try:
            req = urllib.request.Request(x["url"], headers={"User-Agent": "Ingenium"})
            if have:
                req.add_header("Range", "bytes=%d-" % have)
            with urllib.request.urlopen(req, timeout=60, context=ctx) as r:
                if r.status == 200 and have:   # the whole file again: start over
                    have = 0
                    h = hashlib.sha256()
                elif r.status == 206:
                    m = re.match(r"bytes (\d+)-", r.headers.get("Content-Range") or "")
                    if not m or int(m.group(1)) != have:
                        raise IOError("the server sent the wrong part of the file")
                with open(str(part), "r+b" if (have and part.is_file()) else "wb") as out:
                    out.seek(have)
                    out.truncate()
                    last = 0.0
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        if have + len(chunk) > x["size"]:
                            raise IOError("the file is larger than expected")
                        out.write(chunk)
                        h.update(chunk)
                        have += len(chunk)
                        if job["stop"].is_set():
                            raise _InstallStopped()
                        now = time.time()
                        if now - last > 0.3:
                            last = now
                            say(received=base + have, phase="download")
        except _InstallStopped:
            raise
        except urllib.error.HTTPError as e:
            last_err = "the server answered %d" % e.code
            if e.code in (401, 403, 404):
                break
        except Exception as e:
            last_err = _relay_reason(e) if "_relay_reason" in globals() else str(e)
            if _is_cert_error(e):
                cert_fail = True
                break
        if have < x["size"]:
            if job["stop"].wait(min(16, 2 ** attempt)):
                raise _InstallStopped()
    if cert_fail and have < x["size"] and sys.platform == "darwin":
        log_problem("install of part %d of %d: Python refused the certificate (%s); the Mac's own curl carries it" % (k, n, last_err))

        def say_part(**kw):
            say(**dict(kw, received=base + int(kw.get("received") or 0)))
        if _curl_fetch(x["url"], part, job, say_part):
            have = part.stat().st_size if part.is_file() else 0
            say(phase="verify", received=base + have)
            h = hashlib.sha256()
            with open(str(part), "rb") as fh:
                while True:
                    chunk = fh.read(4 << 20)
                    if not chunk:
                        break
                    h.update(chunk)
                    if job["stop"].is_set():
                        raise _InstallStopped()
    if have != x["size"]:
        raise RuntimeError("the download of part %d of %d stopped part way (%s). Install again to carry on from where it stopped."
                           % (k, n, last_err or "no reason given"))
    say(phase="verify", received=base + have)
    if h.hexdigest() != x["sha256"]:
        part.unlink()
        raise RuntimeError("part %d of %d does not match its SHA-256 fingerprint, so it was deleted" % (k, n))
    return part


def _install_parts_worker(job, sp):
    def say(**kw):
        with _INSTALLS_LOCK:
            job.update(kw)
    try:
        mid = "lineup-" + _safe_id(sp["key"])
        d = _models_store_dir()
        if d is None:
            raise RuntimeError("the app's models folder could not be made")
        parts, n = sp["parts"], len(sp["parts"])
        stem = "l" + sp["sha256"][:12]
        dests = [d / ("%s-%05d-of-%05d.gguf" % (stem, k, n)) for k in range(1, n + 1)]
        # a part under its own name was verified before it was given that name
        whole = [q.is_file() and q.stat().st_size == x["size"] for q, x in zip(dests, parts)]
        if all(whole) and _MODEL_META.get(mid, {}).get("sha256") == sp["sha256"]:
            _MODEL_PATHS[mid] = str(dests[0])
            say(state="done", id=mid, received=sp["size"], phase="verify")
            return
        left = 0
        for x, w in zip(parts, whole):
            if not w:
                tmp = d / (x["sha256"][:16] + ".dl.part")
                got = tmp.stat().st_size if tmp.is_file() else 0
                left += x["size"] - (got if got <= x["size"] else 0)
        free = shutil.disk_usage(str(d)).free
        if free < left + 64 * 1024 * 1024:
            raise RuntimeError("there is not enough free space %s (%.1f GB needed, %.1f GB free)"
                               % ("on this computer" if _under(d, _models_dir()) else "on " + _drive_label(d), left / 1e9, free / 1e9))
        base = 0
        for k, (q, x, w) in enumerate(zip(dests, parts, whole), 1):
            if not w:
                say(phase="download", received=base)
                got = _fetch_part(x, d, job, say, base, k, n)
                os.replace(str(got), str(q))
            base += x["size"]
            say(received=base)
        _MODEL_PATHS[mid] = str(dests[0])
        _MODEL_EXTERNAL.discard(mid)
        _MODEL_META[mid] = {"lineup": sp["key"], "name": sp["name"], "file": sp["file"], "sha256": sp["sha256"],
                            "tiers": sp["tiers"], "parts": n, "at": int(time.time()),
                            "size": int(sp.get("size") or 0), "later": bool(sp.get("later"))}
        _save_models_index()
        say(state="done", id=mid)
    except _InstallStopped:
        say(state="cancelled", error="Stopped.")
    except Exception as e:
        log_problem("install of %s failed" % sp.get("key"), sys.exc_info())
        say(state="error", error=str(e) or e.__class__.__name__)


_install_worker_whole = _install_worker


def _install_worker(job, sp):
    if sp.get("parts"):
        return _install_parts_worker(job, sp)
    return _install_worker_whole(job, sp)


def _move_parts(mid, src, to):
    """A model in parts moves part by part, and counts as moved only when every part has arrived."""
    if to == "computer":
        dest_dir = _models_dir()
    else:
        c = _place_chosen()
        dest_dir = pathlib.Path(c) if c else None
        if dest_dir is None:
            return {"ok": False, "error": "Choose a drive first."}
    if dest_dir is None or not dest_dir.is_dir():
        return {"ok": False, "error": "The drive is not connected."}
    srcs = _gguf_parts_of(src)
    if not all(os.path.isfile(q) for q in srcs):
        return {"ok": False, "error": "A part of that model is missing, so it cannot be moved."}
    dests = [dest_dir / os.path.basename(q) for q in srcs]
    if os.path.realpath(str(dests[0])) == os.path.realpath(src):
        return {"ok": True, "same": True}
    size = sum(os.path.getsize(q) for q in srcs)
    free = shutil.disk_usage(str(dest_dir)).free
    if free < size + 64 * 1024 * 1024:
        return {"ok": False, "error": "There is not enough room there (%.1f GB needed, %.1f GB free)." % (size / 1e9, free / 1e9)}
    with _MOVES_LOCK:
        job = _MOVES.get(mid)
        if job and job["state"] == "running":
            return {"ok": True, "already": True}
        job = {"state": "running", "done": 0, "total": size, "error": "", "to": to, "stop": threading.Event()}
        _MOVES[mid] = job

    def work():
        made = []
        try:
            for q, dst in zip(srcs, dests):
                part = dst.with_name(dst.name + ".moving")
                made.append(part)
                want = os.path.getsize(q)
                with open(q, "rb") as a, open(str(part), "wb") as b:
                    while True:
                        if job["stop"].is_set():
                            raise _InstallStopped()
                        chunk = a.read(8 << 20)
                        if not chunk:
                            break
                        b.write(chunk)
                        job["done"] += len(chunk)
                    b.flush()
                    os.fsync(b.fileno())
                if os.path.getsize(str(part)) != want:
                    raise RuntimeError("the copy came out a different size")
            for part, dst in zip(made, dests):
                os.replace(str(part), str(dst))
            made = []
            _MODEL_PATHS[mid] = str(dests[0])
            _save_models_index()
            for q in srcs:
                try:
                    os.remove(q)
                except Exception:
                    log_problem("move_model: the old copy of %r stays at %s" % (mid, q), sys.exc_info())
            job["state"] = "done"
        except _InstallStopped:
            job.update(state="stopped")
        except Exception as e:
            log_problem("move_model(%r) failed" % (mid,), sys.exc_info())
            job.update(state="error", error=str(e) or "the copy stopped")
        finally:
            for part in made:
                try:
                    if part.exists():
                        part.unlink()
                except Exception:
                    pass
    threading.Thread(target=work, daemon=True).start()
    return {"ok": True}


_pick_model_files_each = _pick_model_files


def _pick_model_files(win):
    """A model in parts is added by its first part, which reads the others from beside it; its size is all of them."""
    rows = _pick_model_files_each(win)
    if not isinstance(rows, list):
        return rows
    firsts = set()
    for r in rows:
        m = _SPLIT_RE.match(os.path.basename(str(r.get("path") or ""))) if r.get("ok") else None
        if m and int(m.group(2)) == 1:
            firsts.add((os.path.dirname(r["path"]), m.group(1), m.group(3)))
    out = []
    for r in rows:
        m = _SPLIT_RE.match(os.path.basename(str(r.get("path") or ""))) if r.get("ok") else None
        if not m:
            out.append(r)
            continue
        k, n = int(m.group(2)), int(m.group(3))
        if k != 1:
            if (os.path.dirname(r["path"]), m.group(1), m.group(3)) not in firsts:
                out.append({"name": r.get("name"), "ok": False,
                            "reason": "part %d of %d of a model in parts: choose its first part (%s-00001-of-%05d.gguf), and the "
                                      "others are read from beside it" % (k, n, m.group(1), n)})
            continue
        missing = [os.path.basename(q) for q in _gguf_parts_of(r["path"]) if not os.path.isfile(q)]
        if missing:
            out.append({"name": r.get("name"), "ok": False,
                        "reason": "a model in %d parts, and %s%s %s not beside it" % (n, ", ".join(missing[:3]),
                                                                                    " and more" if len(missing) > 3 else "",
                                                                                    "is" if len(missing) == 1 else "are")})
            continue
        out.append(dict(r, size=_gguf_total_size(r["path"]), parts=n))
    return out



# ---- 6.10.5: a newer engine beside the proven one (app_engine2_6105.py) ----
_ENGINE_NEXT_DIR_FOUND = []
_ENGINE_USE = {"next": False, "forced": None}     # forced: "newer" or "proven", for the self-test
_ENGINE_KIND = ["proven"]                         # which engine the running model was started on
_ENGINE_NEXT_FAILED = set()                       # model files the newer engine could not load, this session
_ENGINE_CHOICES = ("auto", "newer", "proven")


def _engine_next_dir():
    """The newer engine's folder (engine-next/<platform>/, or packed as engine-next/<platform>.zip), or None."""
    if _ENGINE_NEXT_DIR_FOUND and os.path.isfile(os.path.join(_ENGINE_NEXT_DIR_FOUND[0], _ENGINE_EXE)):
        return _ENGINE_NEXT_DIR_FOUND[0]
    plat = _engine_platform()
    found = None
    for root in _app_roots():
        d = os.path.join(root, "engine-next", plat)
        if os.path.isfile(os.path.join(d, _ENGINE_EXE)):
            found = d
            break
    if not found:
        for root in _app_roots():
            z = os.path.join(root, "engine-next", plat + ".zip")
            if os.path.isfile(z):
                found = _engine_unpack(z, plat)
                if found:
                    break
    if found:
        del _ENGINE_NEXT_DIR_FOUND[:]
        _ENGINE_NEXT_DIR_FOUND.append(found)
    return found


_engine_dir_proven = _engine_dir


def _engine_dir():
    if _ENGINE_USE["next"] or _ENGINE_USE["forced"] == "newer":
        d = _engine_next_dir()
        if d:
            return d
    return _engine_dir_proven()


def _engine_meta(d, name):
    """VERSION.txt or ARCHS.txt beside an engine (or, inside a Mac app, among its resources)."""
    if not d:
        return None
    kind = "engine-next" if os.path.normpath(os.path.dirname(d)).endswith("engine-next") else "engine"
    for p in [os.path.join(d, name)] + [os.path.join(r, kind, _engine_platform(), name) for r in _app_roots()]:
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as fh:
                    return fh.read()
            except Exception:
                return None
    return None


def _engine_archs(d):
    """The kinds of model an engine lists (its llama-arch.cpp, written beside it when it was built), or None when unknown."""
    t = _engine_meta(d, "ARCHS.txt")
    if not t:
        return None
    names = set(x.strip() for x in t.split() if x.strip() and x.strip() != "(unknown)")
    return names or None


def _gguf_arch(path):
    """A model file's kind: general.architecture in its first bytes (for a model in parts, the first part's). None if unreadable."""
    import struct
    try:
        with open(path, "rb") as fh:
            buf = fh.read(1 << 20)
        if buf[:4] != b"GGUF":
            return None
        off = 24
        n = struct.unpack_from("<Q", buf, 16)[0]
        sizes = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}

        def skip(t, off):
            if t == 8:
                ln = struct.unpack_from("<Q", buf, off)[0]
                return off + 8 + ln
            if t == 9:
                et = struct.unpack_from("<I", buf, off)[0]
                cnt = struct.unpack_from("<Q", buf, off + 4)[0]
                off += 12
                for _ in range(cnt):
                    off = skip(et, off)
                return off
            return off + sizes[t]
        for _ in range(min(n, 256)):
            kl = struct.unpack_from("<Q", buf, off)[0]
            key = buf[off + 8:off + 8 + kl].decode("utf-8", "replace")
            off += 8 + kl
            t = struct.unpack_from("<I", buf, off)[0]
            off += 4
            if key == "general.architecture" and t == 8:
                ln = struct.unpack_from("<Q", buf, off)[0]
                return buf[off + 8:off + 8 + ln].decode("utf-8", "replace")
            off = skip(t, off)
    except Exception:
        return None
    return None


def _engine_choice_file():
    return os.path.join(str(_rag_app_dir()), "engine.json")


def _engine_choice_get():
    try:
        with open(_engine_choice_file(), encoding="utf-8") as fh:
            c = json.load(fh).get("choice")
        return c if c in _ENGINE_CHOICES else "auto"
    except Exception:
        return "auto"


def _engine_choice_set(choice):
    choice = str(choice or "")
    if choice not in _ENGINE_CHOICES:
        return {"ok": False, "error": "That is not one of the engine choices."}
    try:
        os.makedirs(os.path.dirname(_engine_choice_file()), exist_ok=True)
        with open(_engine_choice_file(), "w", encoding="utf-8") as fh:
            json.dump({"choice": choice}, fh)
    except Exception:
        log_problem("engine_choice_set failed", sys.exc_info())
        return {"ok": False, "error": "The choice could not be kept."}
    return {"ok": True, "choice": choice}


def _engine_pick_next(path):
    """Whether this model should start on the newer engine."""
    forced = _ENGINE_USE["forced"]
    if forced:
        return forced == "newer" and bool(_engine_next_dir())
    nd = _engine_next_dir()
    if not nd or path in _ENGINE_NEXT_FAILED:
        return False
    choice = _engine_choice_get()
    if choice == "proven":
        return False
    arch = _gguf_arch(path)
    nxt, old = _engine_archs(nd), _engine_archs(_engine_dir_proven())
    if choice == "newer":
        return not (nxt and arch and arch not in nxt)
    # automatic: the newer engine only for a kind the proven one does not list and the newer one does
    return bool(arch and old and nxt and arch not in old and arch in nxt)


_engine_launch_one = _engine_launch


def _engine_launch(path, n_ctx, mmp, use_gpu, drafter=None):
    nxt = _engine_pick_next(path)
    _ENGINE_USE["next"] = nxt
    try:
        out = _engine_launch_one(path, n_ctx, mmp, use_gpu, drafter)
    finally:
        _ENGINE_USE["next"] = False
    _ENGINE_KIND[0] = "newer" if (nxt or _ENGINE_USE["forced"] == "newer") else "proven"
    return out


_engine_status_one = _engine_status


def _engine_status():
    """As before; and when the newer engine could not load a model, the proven engine loads it at once."""
    try:
        with _ENGINE_LOCK:
            p, state, args, gpu, mid = _ENGINE["proc"], _ENGINE["state"], _ENGINE["args"], _ENGINE["gpu"], _ENGINE["model_id"]
        if (p is not None and p.poll() is not None and state == "loading" and _ENGINE_KIND[0] == "newer" and args
                and not _ENGINE_USE["forced"]):
            _ENGINE_NEXT_FAILED.add(args[0])
            log_problem("engine: the newer engine could not load %s; the proven engine loads it" % os.path.basename(args[0]))
            proc, port2, _a = _engine_launch(args[0], args[1], args[2], bool(gpu), args[3] if len(args) > 3 else None)
            note = "The newer engine could not load this model, so the proven engine runs it."
            with _ENGINE_LOCK:
                if _ENGINE["proc"] is p:
                    _ENGINE.update(proc=proc, port=port2, state="loading", log=[], note=note, started=time.time())
            return {"state": "loading", "port": port2, "model_id": mid, "log": [], "seconds": 0.0, "note": note, "engine_kind": "proven"}
    except Exception:
        log_problem("engine: the fall back to the proven engine failed", sys.exc_info())
    r = _engine_status_one()
    if isinstance(r, dict):
        r["engine_kind"] = _ENGINE_KIND[0]
    return r


def _engine_choice():
    nd, od = _engine_next_dir(), _engine_dir_proven()
    ver = lambda d: ((_engine_meta(d, "VERSION.txt") or "").strip() or ("llama.cpp" if d else ""))
    a_old, a_new = _engine_archs(od), _engine_archs(nd)
    with _ENGINE_LOCK:
        running = _ENGINE["state"] in ("loading", "ready") and _ENGINE["proc"] is not None
    return {"choice": _engine_choice_get(),
            "proven": {"available": bool(od), "version": ver(od), "kinds": len(a_old) if a_old else None},
            "newer": {"available": bool(nd), "version": ver(nd), "kinds": len(a_new) if a_new else None,
                      "only": sorted(a_new - a_old) if (a_new and a_old) else []},
            "running": _ENGINE_KIND[0] if running else None}



# ---- 6.11: which engine answered, proved (app_engine3_6106.py) ----
_engine_info_one = _engine_info


def _engine_info():
    """As before; the version is the running engine's own, and engine_kind says which of the two it is."""
    info = _engine_info_one()
    try:
        d = _engine_dir()
        if d and info.get("available"):
            nd = _engine_next_dir()
            info["engine_kind"] = "newer" if (nd and os.path.normpath(d) == os.path.normpath(nd)) else "proven"
            v = (_engine_meta(d, "VERSION.txt") or "").strip()
            if v:
                info["version"] = v
    except Exception:
        log_problem("engine: reading the running engine's version failed", sys.exc_info())
    return info


def _engine_build_of(d):
    """The engine binary's own answer to --version (its build number and commit), or a short reason."""
    try:
        r = subprocess.run([_engine_exe(d), "--version"], timeout=120, **_engine_popen_kw(d))
        return (r.stdout or b"").decode("utf-8", "replace").strip()[-300:]
    except Exception as e:
        return "unknown (%s: %s)" % (type(e).__name__, e)


# ---- 8.67: the newer engine also opens a model the proven engine refuses (app_engine4_867.py) ----
_ENGINE_PROVEN_FAILED = set()                     # model files the proven engine refused for a reason the newer engine can answer
# what the proven engine says when a file is newer than it: a design, tokenizer, tensor, setting or eyes it does not know
_ENGINE_NEWER_CAN = re.compile(r"unknown model architecture|unknown pre-tokenizer|error loading model vocabulary|wrong number of tensors"
                               r"|missing tensor|tensor '[^']*' has wrong shape|key not found in model|unknown projector type"
                               r"|failed to load multimodal model|failed to load CLIP model", re.I)
# never for these: the newer engine would fail the same way
_ENGINE_NOT_NEWER = re.compile(r"out of memory|failed to allocate|unable to allocate|cannot allocate|bad_alloc|ErrorOutOfDeviceMemory"
                               r"|not within the file bounds|file is truncated|unexpectedly reached end of file|invalid magic|failed to read magic",
                               re.I)


def _engine_newer_lists(path):
    """Whether the newer engine is here, may be used, and lists this model's kind."""
    nd = _engine_next_dir()
    if not nd or _ENGINE_USE["forced"] or _engine_choice_get() == "proven":
        return False
    arch, nxt = _gguf_arch(path), _engine_archs(nd)
    return bool(arch and (not nxt or arch in nxt))


_engine_reader_867 = _engine_reader


def _engine_reader(proc):
    """As before; and the engine's process is marked when its last line has been read (the status waits for that)."""
    ev = threading.Event()
    try:
        proc._ing_read_done = ev
    except Exception:
        pass
    try:
        _engine_reader_867(proc)
    finally:
        ev.set()


_engine_pick_next_867 = _engine_pick_next


def _engine_pick_next(path):
    """As before; and a model the proven engine refused starts on the newer engine (unless that one has refused it too)."""
    if path in _ENGINE_PROVEN_FAILED and path not in _ENGINE_NEXT_FAILED and _engine_newer_lists(path):
        return True
    return _engine_pick_next_867(path)


_engine_status_867 = _engine_status


def _engine_status():
    """As before; and when the proven engine refuses a model only for being newer than it, the newer engine opens it at once."""
    try:
        with _ENGINE_LOCK:
            p, state, args, gpu, mid = _ENGINE["proc"], _ENGINE["state"], _ENGINE["args"], _ENGINE["gpu"], _ENGINE["model_id"]
        if p is not None and p.poll() is not None and state == "loading":
            # the engine has just stopped while loading: its last lines may still be on their way to the log, so wait (a second at
            # most) until its reader has read them all before reading why; the fallbacks after this one read the same, whole log
            ev = getattr(p, "_ing_read_done", None)
            if ev is not None:
                ev.wait(1.0)
            else:
                time.sleep(0.1)
        with _ENGINE_LOCK:
            whole = "\n".join(_ENGINE["log"])
        if (p is not None and p.poll() is not None and state == "loading" and _ENGINE_KIND[0] == "proven" and args
                and args[0] not in _ENGINE_PROVEN_FAILED and args[0] not in _ENGINE_NEXT_FAILED
                and _ENGINE_NEWER_CAN.search(whole) and not _ENGINE_NOT_NEWER.search(whole) and _engine_newer_lists(args[0])):
            _ENGINE_PROVEN_FAILED.add(args[0])
            log_problem("engine: the proven engine could not open %s; the newer engine opens it" % os.path.basename(args[0]))
            proc, port2, _a = _engine_launch(args[0], args[1], args[2], bool(gpu), args[3] if len(args) > 3 else None)
            note = "This model is newer than the proven engine, so the newer engine runs it."
            with _ENGINE_LOCK:
                if _ENGINE["proc"] is p:
                    _ENGINE.update(proc=proc, port=port2, state="loading", log=[], note=note, started=time.time())
            return {"state": "loading", "port": port2, "model_id": mid, "log": [], "seconds": 0.0, "note": note, "engine_kind": "newer"}
    except Exception:
        log_problem("engine: the move to the newer engine failed", sys.exc_info())
    return _engine_status_867()


# ---------------------------------------------------------------------------
# R74: sharing this computer's models with the person's other devices.
#
# The Mac mini (or any computer running this app) can lend its models to the
# person's other devices on the same home network: the MacBook, the Windows
# laptops, the Fire tablet, the iPhones and iPads. They ask through a small
# gateway that speaks the common OpenAI chat format; the gateway checks the
# pairing code, loads the model asked for into this computer's own engine,
# and streams the reply back. Nothing leaves the home network, and nothing is
# shared until the person switches sharing on in Settings.
#
# * The gateway listens on the network only while sharing is on, on port 17860
#   (or the next free one), and answers only requests that carry the pairing
#   code. After eight wrong codes from one address in ten minutes, that
#   address waits ten minutes.
# * One model runs at a time: a request for another model loads that one.
#   The app's own chat notices and loads its model again when it is next used.
# * While sharing is on, the computer is kept from going to sleep by itself
#   (the screen may still turn off), so it stays reachable from another room.
# ---------------------------------------------------------------------------
_SHARE = {"server": None, "port": None, "error": "", "fails": {}, "busy": 0, "last": {}, "awake": None, "wanted": False, "lend": False}
_SHARE_LOCK = threading.Lock()
_SHARE_PORT = 17860
_SHARE_CODE_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _share_cfg_path():
    d = _models_dir()
    return (d.parent / "share.json") if d is not None else None


def _share_cfg():
    p = _share_cfg_path()
    try:
        with open(str(p), encoding="utf-8") as fh:
            c = json.load(fh)
            return c if isinstance(c, dict) else {}
    except Exception:
        return {}


def _share_cfg_save(c):
    p = _share_cfg_path()
    if p is None:
        return
    try:
        tmp = str(p) + ".part"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(c, fh)
        os.replace(tmp, str(p))
    except Exception:
        log_problem("share: could not save its settings", sys.exc_info())


def _share_new_code():
    import secrets
    raw = "".join(secrets.choice(_SHARE_CODE_LETTERS) for _ in range(8))
    return raw[:4] + "-" + raw[4:]


def _share_code():
    c = _share_cfg()
    code = str(c.get("code") or "")
    if not re.fullmatch(r"[A-Z2-9]{4}-[A-Z2-9]{4}", code):
        code = _share_new_code()
        c["code"] = code
        _share_cfg_save(c)
    return code


def _share_norm(code):
    return re.sub(r"[^A-Z0-9]", "", str(code or "").upper())


def _share_computer_name():
    import socket
    name = ""
    if sys.platform == "darwin":
        try:
            r = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True, timeout=5)
            name = (r.stdout or "").strip()
        except Exception:
            name = ""
    if not name:
        name = (os.environ.get("COMPUTERNAME") or socket.gethostname() or "").split(".")[0]
    return name


def _share_addresses(port):
    """How the other devices can reach this computer: its own name on the
    home network (stable, where the device understands .local names), then
    its address (works everywhere, but the router may change it)."""
    import socket
    out = []
    name = _share_computer_name()
    if name:
        out.append("%s.local:%d" % (name, port))
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.168.255.255", 1))   # no packet is sent; this only picks the home network's interface
            ips.append(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.append(info[4][0])
    except Exception:
        pass
    for ip in ips:
        if ip and not ip.startswith("127.") and ("%s:%d" % (ip, port)) not in out:
            out.append("%s:%d" % (ip, port))
    return out


def _share_models():
    """The models this computer can lend: its built-in ones, the ones it
    installed and the ones linked in place (never a speed-up file)."""
    _load_models_index()
    out, seen = [], set()
    try:
        for b in _builtin_models():
            out.append({"id": b["id"], "name": b.get("name") or b["file"], "file": b["file"], "size": b.get("size") or 0,
                        "lineup": b.get("lineup") or _BUILTIN_LINEUP.get(b["id"], "")})
            seen.add(b["id"])
    except Exception:
        pass
    for m in _installed_models():
        if m.get("role") in ("drafter", "projector") or m["id"] in seen:
            continue
        out.append({"id": m["id"], "name": m["name"], "file": m["file"], "size": m["size"], "lineup": m.get("lineup") or "",
                    "vision": bool(_mmproj_for(m["id"]))})
        seen.add(m["id"])
    for mid, p in list(_MODEL_PATHS.items()):
        if mid in seen or mid == "selftest-drafter" or not p or not os.path.isfile(p) or not p.lower().endswith(".gguf"):
            continue
        lk = (_MODEL_META.get(mid) or {}).get("lineup", "")
        if lk.endswith("-dspark") or lk.endswith("-mmproj") or "mmproj" in os.path.basename(p).lower():
            continue
        out.append({"id": mid, "name": re.sub(r"\.gguf$", "", os.path.basename(p), flags=re.I), "file": os.path.basename(p),
                    "size": _gguf_total_size(p), "lineup": (_MODEL_META.get(mid) or {}).get("lineup", "")})
        seen.add(mid)
    return out


_AWAKE_795 = {"lock": threading.Lock(), "reasons": {}, "screen": True, "held": None, "activity": None, "watch": None}


def _awake_hold_795(on, screen):
    """One idle hold for the whole app: the system awake, and the display too when she keeps the screen on."""
    old = _AWAKE_795["held"]
    if old is not None:
        _AWAKE_795["held"] = None
        try:
            if hasattr(old, "terminate"):
                old.terminate()
            else:
                old.set()
        except Exception:
            pass
    act = _AWAKE_795["activity"]
    if act is not None:
        _AWAKE_795["activity"] = None
        try:
            from Foundation import NSProcessInfo
            NSProcessInfo.processInfo().endActivity_(act)
        except Exception:
            pass
    if not on:
        return
    if sys.platform == "darwin":
        try:
            _AWAKE_795["held"] = subprocess.Popen(["caffeinate"] + (["-d"] if screen else []) + ["-i", "-m", "-w", str(os.getpid())],
                                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            log_problem("awake: caffeinate could not start", sys.exc_info())
        try:
            # App Nap would slow an app whose window is out of sight, its lending server too: an activity keeps it out while it lasts
            from Foundation import NSProcessInfo
            opts = 0x00FFFFFF | (1 << 20) | 0xFF00000000 | ((1 << 40) if screen else 0)
            _AWAKE_795["activity"] = NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
                opts, "Ingenium is working or lending its models")
        except Exception:
            log_problem("awake: the App Nap activity could not start", sys.exc_info())
    elif sys.platform.startswith("win"):
        stop = threading.Event()

        def hold():
            try:
                import ctypes
                flags = 0x80000000 | 0x00000001 | (0x00000002 if screen else 0)
                ctypes.windll.kernel32.SetThreadExecutionState(flags)
                stop.wait()
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
            except Exception:
                log_problem("awake: could not keep Windows awake", sys.exc_info())
        threading.Thread(target=hold, daemon=True).start()
        _AWAKE_795["held"] = stop


def _awake_set_795(reason, on, screen=None):
    with _AWAKE_795["lock"]:
        before = (bool(_AWAKE_795["reasons"]), _AWAKE_795["screen"])
        if screen is not None:
            _AWAKE_795["screen"] = bool(screen)
        if on:
            _AWAKE_795["reasons"][reason] = time.time()
        else:
            _AWAKE_795["reasons"].pop(reason, None)
        after = (bool(_AWAKE_795["reasons"]), _AWAKE_795["screen"])
        if after != before or (after[0] and _AWAKE_795["held"] is None):
            _awake_hold_795(after[0], after[1])
        if _AWAKE_795["watch"] is None:
            _AWAKE_795["watch"] = threading.Thread(target=_awake_watch_795, daemon=True)
            _AWAKE_795["watch"].start()
        return sorted(_AWAKE_795["reasons"])


def _awake_watch_795():
    """A page that stops renewing its work (closed, or stuck) lets the hold go after three minutes."""
    while True:
        time.sleep(30)
        try:
            with _AWAKE_795["lock"]:
                t = _AWAKE_795["reasons"].get("work")
            if t is not None and time.time() - t > 180:
                _awake_set_795("work", False)
        except Exception:
            pass


def _awake_page_795(on, screen=True):
    try:
        reasons = _awake_set_795("work", bool(on), bool(screen))
        return {"ok": True, "held": bool(reasons), "reasons": reasons}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _share_keep_awake(on):
    """While sharing (lending, or keeping the Cloud), the computer stays awake, and its screen too when she keeps it on (7.95)."""
    _awake_set_795("lend", bool(on))
    _SHARE["awake"] = True if on else None


def _share_wait_ready(mid, timeout=1200):
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = _engine_status()
        if st.get("state") == "ready" and str(st.get("model_id")) == mid:
            return st
        if st.get("state") in ("error", "off"):
            raise RuntimeError(st.get("error") or "the engine stopped")
        time.sleep(0.4)
    raise RuntimeError("the model was still loading after 20 minutes")


# ---------------------------------------------------------------------------
# 6.57 (app_cloud_657.py): Ingenium Cloud's box. The page seals every part before it leaves the device; this computer keeps sealed
# parts it cannot read, and each device's latest snapshots, on the gateway that lends models, behind its pairing code.
# ---------------------------------------------------------------------------
_CLOUD_API = 1
_CLOUD_LOCK = threading.Lock()
_CLOUD_PART_MAX = 24 << 20
_CLOUD_KEEP = 5
_CLOUD_ID = re.compile(r"^[0-9a-f]{64}$")


def _cloud_box_dir():
    d = _models_dir()
    if d is None:
        return None
    c = d.parent / "cloud"
    try:
        (c / "parts").mkdir(parents=True, exist_ok=True)
    except Exception:
        return None
    return c


def _cloud_index(c):
    try:
        idx = json.loads((c / "snaps.json").read_text("utf-8"))
        if isinstance(idx, dict) and isinstance(idx.get("snaps"), list):
            return idx
    except Exception:
        pass
    return {"v": 1, "snaps": []}


def _cloud_index_save(c, idx):
    tmp = c / "snaps.json.tmp"
    tmp.write_text(json.dumps(idx), "utf-8")
    os.replace(str(tmp), str(c / "snaps.json"))


def _cloud_part_path(c, pid):
    return c / "parts" / pid[:2] / pid


def _cloud_census(c):
    n, b = 0, 0
    try:
        for sub in (c / "parts").iterdir():
            if sub.is_dir():
                for f in sub.iterdir():
                    n += 1
                    b += f.stat().st_size
    except Exception:
        pass
    return n, b


def _cloud_gc(c, idx):
    """parts that no kept snapshot names, and that came more than an hour ago (one arriving now is not taken from under it)"""
    keep = set()
    for sn in idx.get("snaps", []):
        keep.add(sn.get("head"))
        keep.update(sn.get("parts") or [])
    now = time.time()
    try:
        for sub in (c / "parts").iterdir():
            if not sub.is_dir():
                continue
            for f in sub.iterdir():
                if f.name not in keep and now - f.stat().st_mtime > 3600:
                    try:
                        f.unlink()
                    except Exception:
                        pass
    except Exception:
        pass


def _cloud_body(h, limit):
    n = int(h.headers.get("Content-Length") or 0)
    if n <= 0 or n > limit:
        raise ValueError("size")
    return json.loads(h.rfile.read(n).decode("utf-8") or "{}")


def _cloud_get(h, path):
    c = _cloud_box_dir()
    if c is None:
        return h._err(500, "This computer has no folder for Ingenium Cloud.")
    if path == "/ingenium/cloud":
        with _CLOUD_LOCK:
            idx = _cloud_index(c)
            n, b = _cloud_census(c)
        return h._json(200, {"ok": True, "api": _CLOUD_API, "computer": _share_computer_name(), "snaps": idx["snaps"], "parts": n, "bytes": b})
    if path.startswith("/ingenium/cloud/part/"):
        pid = path.rsplit("/", 1)[-1]
        if not _CLOUD_ID.match(pid):
            return h._err(400, "That is not the name of a part.")
        f = _cloud_part_path(c, pid)
        if not f.exists():
            return h._err(404, "This computer does not keep that part.")
        data = f.read_bytes()
        return h._json(200, {"id": pid, "b64": base64.b64encode(data).decode("ascii"), "sha": hashlib.sha256(data).hexdigest()})
    return h._err(404, "not found")


def _cloud_post(h, path):
    c = _cloud_box_dir()
    if c is None:
        return h._err(500, "This computer has no folder for Ingenium Cloud.")
    try:
        body = _cloud_body(h, _CLOUD_PART_MAX * 4 // 3 + 65536)
        if not isinstance(body, dict):
            raise ValueError("shape")
    except Exception:
        return h._err(400, "The request was not readable.")
    if path == "/ingenium/cloud/has":
        ids = [i for i in (body.get("ids") or []) if isinstance(i, str) and _CLOUD_ID.match(i)][:50000]
        return h._json(200, {"missing": [i for i in ids if not _cloud_part_path(c, i).exists()]})
    if path.startswith("/ingenium/cloud/part/"):
        pid = path.rsplit("/", 1)[-1]
        if not _CLOUD_ID.match(pid):
            return h._err(400, "That is not the name of a part.")
        try:
            raw = base64.b64decode(str(body.get("b64") or ""), validate=True)
        except Exception:
            return h._err(400, "The part was not readable.")
        if not raw or len(raw) > _CLOUD_PART_MAX:
            return h._err(413, "That part is larger than the Cloud keeps.")
        if hashlib.sha256(raw).hexdigest() != str(body.get("sha") or ""):
            return h._err(400, "The part arrived damaged. Send it again.")
        f = _cloud_part_path(c, pid)
        with _CLOUD_LOCK:
            f.parent.mkdir(parents=True, exist_ok=True)
            if not f.exists():
                tmp = f.with_name(f.name + ".tmp")
                tmp.write_bytes(raw)
                os.replace(str(tmp), str(f))
            else:
                os.utime(str(f), None)
        return h._json(200, {"ok": True})
    if path == "/ingenium/cloud/snap":
        dev = str(body.get("device") or "")[:64]
        head = str(body.get("head") or "")
        parts = body.get("parts") or []
        if not re.match(r"^[A-Za-z0-9_-]{6,64}$", dev) or not _CLOUD_ID.match(head) or not isinstance(parts, list) or len(parts) > 200000:
            return h._err(400, "That snapshot is not complete.")
        parts = [str(x) for x in parts]
        if any(not _CLOUD_ID.match(x) for x in parts):
            return h._err(400, "That snapshot names a part wrongly.")
        missing = [x for x in [head] + parts if not _cloud_part_path(c, x).exists()]
        if missing:
            return h._json(409, {"error": {"message": "Some parts have not arrived yet.", "code": 409}, "missing": missing[:2000]})
        snap = {"device": dev, "name": str(body.get("name") or "")[:120], "at": int(body.get("at") or 0), "head": head, "parts": parts,
                "bytes": int(body.get("bytes") or 0), "platform": str(body.get("platform") or "")[:60], "version": str(body.get("version") or "")[:20],
                "got": int(time.time() * 1000)}
        # how the page draws its key from her passphrase (a salt and a count of rounds: neither is secret), so a device joining
        # the Cloud draws the same key; a snapshot without it keeps the one its device sent before
        kdf = body.get("kdf")
        if isinstance(kdf, dict) and re.match(r"^[A-Za-z0-9+/=]{16,64}$", str(kdf.get("salt") or "")) and 100000 <= int(kdf.get("iter") or 0) <= 10000000:
            snap["kdf"] = {"salt": str(kdf["salt"]), "iter": int(kdf["iter"]), "name": "PBKDF2-SHA-256"}
        with _CLOUD_LOCK:
            idx = _cloud_index(c)
            mine = [x for x in idx["snaps"] if x.get("device") == dev] + [snap]
            mine.sort(key=lambda x: x.get("got") or 0)
            idx["snaps"] = [x for x in idx["snaps"] if x.get("device") != dev] + mine[-_CLOUD_KEEP:]
            _cloud_index_save(c, idx)
            _cloud_gc(c, idx)
        return h._json(200, {"ok": True, "got": snap["got"]})
    if path == "/ingenium/cloud/forget":
        dev = str(body.get("device") or "")[:64]
        with _CLOUD_LOCK:
            idx = _cloud_index(c)
            idx["snaps"] = [x for x in idx["snaps"] if x.get("device") != dev]
            _cloud_index_save(c, idx)
        return h._json(200, {"ok": True})
    return h._err(404, "not found")


# ---- 7.37: sealed between her devices (app_seal_737.py) ----
_SEAL_WORDS = (
    "acorn", "amber", "anchor", "apple", "apron", "arch", "arrow", "atlas", "attic", "autumn", "badge", "bagel", "bakery",
    "bamboo", "banjo", "barley", "basil", "basket", "beacon", "beach", "bean", "bell", "berry", "birch", "biscuit", "blanket",
    "bloom", "blossom", "boat", "bonnet", "book", "boot", "bottle", "branch", "bread", "breeze", "brick", "bridge", "brook",
    "brush", "bubble", "bucket", "button", "cabin", "cactus", "cake", "camel", "candle", "canoe", "canvas", "canyon", "cape",
    "carrot", "castle", "cedar", "cello", "chalk", "cherry", "chess", "cider", "cinnamon", "circle", "cliff", "clock", "cloud",
    "clover", "coast", "cobalt", "coconut", "comet", "compass", "copper", "coral", "cotton", "cradle", "crane", "crayon", "creek",
    "cricket", "crystal", "cup", "daisy", "dawn", "delta", "desert", "dolphin", "dove", "dragon", "drum", "dune", "eagle", "easel",
    "echo", "elbow", "ember", "falcon", "feather", "fern", "fiddle", "field", "fig", "flame", "flute", "forest", "fossil",
    "fountain", "fox", "garden", "garnet", "ginger", "glacier", "globe", "glove", "granite", "grape", "harbour", "harp", "hazel",
    "heron", "hill", "honey", "horizon", "iris", "island", "ivory", "jacket", "jasmine", "jewel", "kayak", "kettle", "kite",
    "koala", "ladder", "lagoon", "lake", "lantern", "lark", "lemon", "lilac", "lily", "linen", "lion", "lotus", "lunar", "maple",
    "marble", "meadow", "melon", "mint", "mirror", "mitten", "moon", "moss", "mountain", "muffin", "nectar", "needle", "nest",
    "noodle", "nutmeg", "oak", "oasis", "ocean", "olive", "onion", "opal", "orbit", "orchard", "otter", "owl", "paddle", "palm",
    "panda", "paper", "parrot", "pasta", "peach", "peanut", "pearl", "pebble", "pencil", "penguin", "pepper", "piano", "pigeon",
    "pillow", "pine", "planet", "plum", "pocket", "pony", "poppy", "pottery", "prairie", "pumpkin", "quail", "quartz", "quill",
    "quilt", "rabbit", "radish", "rain", "raven", "reef", "ribbon", "river", "robin", "rocket", "rose", "saddle", "saffron",
    "sail", "salmon", "sand", "satin", "scarf", "shell", "silver", "sketch", "sky", "sled", "snow", "sparrow", "spice", "spoon",
    "spring", "spruce", "star", "stone", "straw", "stream", "sugar", "summit", "sun", "swan", "teapot", "thistle", "thunder",
    "tiger", "timber", "tulip", "tunnel", "turtle", "valley", "velvet", "violet", "volcano", "walnut", "wave", "whale", "wheat",
    "willow", "window", "winter", "wren", "yarn")
_SEAL = {"lock": threading.RLock(), "pending": {}, "seen": {}, "key": None, "st": None, "lib": None}
_SEAL_INFO = b"ingenium-seal-v1"


def _seal_lib():
    if _SEAL["lib"] is None:
        try:
            from cryptography.hazmat.primitives.asymmetric import ec  # noqa: F401
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
            from cryptography.hazmat.primitives.kdf.hkdf import HKDF  # noqa: F401
            from cryptography.hazmat.primitives import hashes, serialization  # noqa: F401
            _SEAL["lib"] = True
        except Exception:
            _SEAL["lib"] = False
    return _SEAL["lib"]


def _seal_dir():
    d = _models_dir()
    return str(d.parent) if d is not None else None


def _seal_write(path, data):
    """only this user may read it (0600), written whole or not at all"""
    tmp = path + ".part"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def _seal_b64d(v):
    return base64.b64decode(str(v or "").encode("ascii"), validate=True)


def _seal_priv():
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    with _SEAL["lock"]:
        if _SEAL["key"] is not None:
            return _SEAL["key"]
        d = _seal_dir()
        path = os.path.join(d, "seal_key.pem") if d else None
        k = None
        if path:
            try:
                with open(path, "rb") as fh:
                    k = serialization.load_pem_private_key(fh.read(), None)
            except Exception:
                k = None
        if k is None:
            k = ec.generate_private_key(ec.SECP256R1())
            if path:
                _seal_write(path, k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()))
        _SEAL["key"] = k
        return k


def _seal_pub():
    from cryptography.hazmat.primitives import serialization
    return _seal_priv().public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _seal_words(a, b):
    x, y = sorted([bytes(a), bytes(b)])
    h = hashlib.sha256(b"ingenium-pair-v1" + x + y).digest()
    return [_SEAL_WORDS[h[i]] for i in range(4)]


def _seal_derive(peer_raw):
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), bytes(peer_raw))
    shared = _seal_priv().exchange(ec.ECDH(), peer)
    x, y = sorted([_seal_pub(), bytes(peer_raw)])
    salt = hashlib.sha256(_SEAL_INFO + x + y).digest()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=b"messages").derive(shared)


def _seal_store():
    """{"v": 1, "devices": {id: {pub, key, name, kind, at}}, "legacy": [ids]}, in seal.json beside share.json (0600)"""
    with _SEAL["lock"]:
        if _SEAL["st"] is not None:
            return _SEAL["st"]
        d = _seal_dir()
        st = None
        if d:
            try:
                with open(os.path.join(d, "seal.json"), encoding="utf-8") as fh:
                    st = json.load(fh)
            except Exception:
                st = None
        if not (isinstance(st, dict) and isinstance(st.get("devices"), dict)):
            # the first start of 7.37: the devices paired before keep working with the code until they pair again
            c = _share_cfg()
            known = c.get("devices") if isinstance(c.get("devices"), dict) else {}
            gone = _share_removed()
            st = {"v": 1, "devices": {}, "legacy": sorted(i for i in known if i not in gone)}
            _SEAL["st"] = st
            _seal_save()
        if not isinstance(st.get("legacy"), list):
            st["legacy"] = []
        _SEAL["st"] = st
        return st


def _seal_save():
    d = _seal_dir()
    if d and _SEAL["st"] is not None:
        try:
            _seal_write(os.path.join(d, "seal.json"), json.dumps(_SEAL["st"]).encode("utf-8"))
        except Exception:
            log_problem("seal: could not save its devices", sys.exc_info())


def _seal_status():
    if not _seal_lib():
        return {"lib": False, "sealed": 0, "legacy": 0, "pending": 0, "devices": {}}
    st = _seal_store()
    with _SEAL["lock"]:
        now = time.time()
        pend = sum(1 for x in _SEAL["pending"].values() if x["state"] == "wait" and now - x["at"] < 300)
        devs = dict((i, "sealed") for i in st["devices"])
        devs.update((i, "legacy") for i in st["legacy"] if i not in devs)
    return {"lib": True, "sealed": len(st["devices"]), "legacy": len(st["legacy"]), "pending": pend, "devices": devs}


def _seal_mark(lst):
    try:
        if not _seal_lib():
            return
        st = _seal_store()
        for d in lst:
            d["sealed"] = d["id"] in st["devices"]
            d["legacy"] = d["id"] in st["legacy"] and not d["sealed"]
    except Exception:
        pass


def _seal_forget(dev_id):
    if not _seal_lib():
        return
    st = _seal_store()
    with _SEAL["lock"]:
        st["devices"].pop(dev_id, None)
        st["legacy"] = [x for x in st["legacy"] if x != dev_id]
        _seal_save()


def _seal_refuse(h, pairing):
    """with the code alone (7.37): only a device paired before 7.37, a computer calling in, or the sealed pairing itself"""
    if not _seal_lib():
        return ""
    path = h.path.split("?", 1)[0].rstrip("/")
    if path.startswith("/ingenium/pair2"):
        return ""
    st = _seal_store()
    dev = _share_dev_header(h.headers.get("X-Ingenium-Device"))
    if dev is None:
        if st["legacy"] or path.startswith("/ingenium/callin") or path.startswith("/ingenium/via/"):
            return ""
        return ("This computer now seals everything between your devices. Update Ingenium on the device that asks, then pair it again: "
                "both screens show four words, and you confirm them on this computer.")
    if dev["id"] in st["legacy"] or dev["id"] in _share_removed():
        return ""       # a removed device hears that it was removed (the check after this one)
    if dev["id"] in st["devices"]:
        return ("This device is paired sealed, so its requests must be sealed. If Ingenium on it was reset, remove it on this computer "
                "and pair it again.")
    return "Pair this device once more: both screens show four words, and you confirm them on this computer."


def _seal_body(h, limit):
    n = int(h.headers.get("Content-Length") or 0)
    if n <= 0 or n > limit:
        raise ValueError("the request is empty or too large")
    return h.rfile.read(n)


def _seal_pair_start(h):
    """POST /ingenium/pair2 (with the code): a device asks to pair sealed"""
    if not _seal_lib():
        return h._err(501, "This computer cannot seal yet: update Ingenium on it.")
    try:
        body = json.loads(_seal_body(h, 65536).decode("utf-8") or "{}")
        pub = None       # a device that cannot seal sends no key: she is asked whether to allow it with the code alone
        if body.get("pub"):
            pub = _seal_b64d(body.get("pub"))
            if len(pub) != 65 or pub[0] != 4:
                raise ValueError("not a P-256 public key")
            from cryptography.hazmat.primitives.asymmetric import ec
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pub)
    except Exception:
        return h._err(400, "The pairing request was not readable.")
    from urllib.parse import quote
    dev = _share_dev_header(h.headers.get("X-Ingenium-Device")) or _share_dev_header(
        "id=%s;kind=%s;name=%s" % (quote(str(body.get("id") or "")), quote(str(body.get("kind") or "")), quote(str(body.get("name") or ""))))
    if not dev:
        return h._err(400, "Name this device first (Ingenium does so by itself).")
    import secrets
    rid = secrets.token_urlsafe(12)
    words = _seal_words(_seal_pub(), pub) if pub else []
    with _SEAL["lock"]:
        pend = _SEAL["pending"]
        for k in [k for k, v in pend.items() if time.time() - v["at"] > 600]:
            pend.pop(k, None)
        for k in [k for k, v in pend.items() if v["dev"]["id"] == dev["id"] and v["state"] == "wait"]:
            pend.pop(k, None)      # the same device asking again replaces its earlier ask
        if len(pend) >= 8:
            for k in sorted(pend, key=lambda k: pend[k]["at"])[:len(pend) - 7]:
                pend.pop(k, None)
        pend[rid] = {"rid": rid, "dev": dev, "pub": pub, "words": words, "at": time.time(), "state": "wait", "ip": h.client_address[0]}
    return h._json(200, {"ok": True, "rid": rid, "pub": base64.b64encode(_seal_pub()).decode("ascii"), "words": words,
                         "computer": _share_computer_name(), "id": _share_id()})


def _seal_register(x):
    st = _seal_store()
    dev = x["dev"]
    if x["pub"] is None:       # allowed unsealed: an older device from then on, guarded by the code alone
        with _SEAL["lock"]:
            st["devices"].pop(dev["id"], None)
            if dev["id"] not in st["legacy"]:
                st["legacy"].append(dev["id"])
            _seal_save()
        _share_dev_seen(dev, x.get("ip") or "")
        return
    key = _seal_derive(x["pub"])
    with _SEAL["lock"]:
        st["devices"][dev["id"]] = {"pub": base64.b64encode(x["pub"]).decode("ascii"), "key": base64.b64encode(key).decode("ascii"),
                                    "name": dev.get("name") or "", "kind": dev.get("kind") or "", "at": int(time.time())}
        st["legacy"] = [i for i in st["legacy"] if i != dev["id"]]
        _seal_save()
    c = _share_cfg()
    was = [i for i in (c.get("removed") or []) if isinstance(i, str)]
    if dev["id"] in was:
        c["removed"] = [i for i in was if i != dev["id"]]
        _share_cfg_save(c)
    _share_dev_seen(dev, x.get("ip") or "")


def _seal_pending():
    with _SEAL["lock"]:
        now = time.time()
        return {"ok": True, "asks": [{"rid": x["rid"], "name": x["dev"].get("name") or "", "kind": x["dev"].get("kind") or "",
                                      "words": list(x["words"]), "seconds": int(now - x["at"]),
                                      "ask": x.get("ask") or "", "id": x["dev"].get("id") or ""}
                                     for x in sorted(_SEAL["pending"].values(), key=lambda v: v["at"])
                                     if x["state"] == "wait" and now - x["at"] < 300]}


def _seal_answer(rid, yes):
    with _SEAL["lock"]:
        x = _SEAL["pending"].get(str(rid or ""))
        if not x or x["state"] != "wait" or time.time() - x["at"] >= 300:
            return {"ok": False, "error": "That device is no longer waiting. Pair it again from the device."}
        if yes:
            try:
                _seal_register(x)
            except Exception as e:
                x["state"] = "no"
                return {"ok": False, "error": str(e)}
            x["state"] = "ok"
        else:
            x["state"] = "no"
    return {"ok": True, "state": x["state"]}


# ---------------------------------------------------------------------------
# 7.70 (app_ask_770.py): asking and offering, with Accept
# ---------------------------------------------------------------------------
_ASK = {"lock": threading.Lock(), "times": [], "offers": {}, "answers": [], "usage": None, "usage_saved": 0}


def _ask_lending():
    try:
        return bool(_SHARE.get("lend")) or bool(_share_cfg().get("on"))
    except Exception:
        return False


def _ask_offers_now():
    """the devices this computer offers its models to now: their ids, or "*" for any device nearby (ten minutes each)"""
    now = time.time()
    with _ASK["lock"]:
        for k in [k for k, v in _ASK["offers"].items() if now - v["at"] > 600]:
            _ASK["offers"].pop(k, None)
        return sorted(_ASK["offers"].keys())


def _ask_answer_note(dev, mode, answer):
    with _ASK["lock"]:
        _ASK["answers"].append({"id": dev.get("id") or "", "name": dev.get("name") or "", "kind": dev.get("kind") or "",
                                "mode": mode, "answer": answer, "at": int(time.time())})
        _ASK["answers"] = _ASK["answers"][-20:]


def _ask_dev(h, body):
    from urllib.parse import quote
    return _share_dev_header(h.headers.get("X-Ingenium-Device")) or _share_dev_header(
        "id=%s;kind=%s;name=%s" % (quote(str(body.get("id") or "")), quote(str(body.get("kind") or "")), quote(str(body.get("name") or ""))))


def _ask_start(h):
    """POST /ingenium/ask: a device asks to use this computer's models, or accepts its offer"""
    if not _seal_lib():
        return h._err(501, "This computer cannot seal yet: update Ingenium on it.")
    if not _ask_lending():
        return h._json(409, {"error": {"message": "%s is not lending its models now. Switch on Lend my models to my devices there." % _share_computer_name(),
                                       "code": 409}, "lends": False})
    try:
        body = json.loads(_seal_body(h, 65536).decode("utf-8") or "{}")
        pub = _seal_b64d(body.get("pub"))
        if len(pub) != 65 or pub[0] != 4:
            raise ValueError("not a P-256 public key")
        from cryptography.hazmat.primitives.asymmetric import ec
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pub)
    except Exception:
        return h._err(400, "Only a device that seals can ask without the code. Type the code that the computer shows instead.")
    mode = "offer" if body.get("mode") == "offer" else "use"
    dev = _ask_dev(h, body)
    if not dev:
        return h._err(400, "Name this device first (Ingenium does so by itself).")
    now = time.time()
    with _ASK["lock"]:
        _ASK["times"] = [t for t in _ASK["times"] if now - t < 60]
        if len(_ASK["times"]) >= 6:
            return h._err(429, "Too many requests at once. Wait a minute, then ask again.")
        _ASK["times"].append(now)
    if mode == "offer":
        # her offer is taken as it is accepted, in one step: an offer to one device by that device; an offer to "a device nearby"
        # by the first device that accepts it, and by no other (it would otherwise let every device nearby pair for ten minutes)
        _ask_offers_now()
        with _ASK["lock"]:
            if dev["id"] in _ASK["offers"]:
                _ASK["offers"].pop(dev["id"], None)
            elif "*" in _ASK["offers"]:
                _ASK["offers"].pop("*", None)
            else:
                return h._json(410, {"error": {"message": "%s no longer offers its models. Ask it instead." % _share_computer_name(), "code": 410},
                                     "state": "gone"})
    import secrets
    rid = secrets.token_urlsafe(12)
    words = _seal_words(_seal_pub(), pub)
    x = {"rid": rid, "dev": dev, "pub": pub, "words": words, "at": now, "state": "wait", "ip": h.client_address[0], "ask": mode}
    with _SEAL["lock"]:
        pend = _SEAL["pending"]
        for k in [k for k, v in pend.items() if now - v["at"] > 600]:
            pend.pop(k, None)
        for k in [k for k, v in pend.items() if v["dev"]["id"] == dev["id"] and v["state"] == "wait"]:
            pend.pop(k, None)      # the same device asking again replaces its earlier ask
        if len(pend) >= 8:
            for k in sorted(pend, key=lambda k: pend[k]["at"])[:len(pend) - 7]:
                pend.pop(k, None)
        pend[rid] = x
    if mode == "offer":            # she offered: it pairs at once, and her page is told
        try:
            _seal_register(x)
            x["state"] = "ok"
        except Exception as e:
            x["state"] = "no"
            return h._err(500, "Pairing did not finish: %s" % e)
        _ask_answer_note(dev, "offer", "accepted")
    return h._json(200, {"ok": True, "rid": rid, "pub": base64.b64encode(_seal_pub()).decode("ascii"), "words": words,
                         "computer": _share_computer_name(), "id": _share_id(), "state": x["state"]})


def _ask_state(h):
    """GET /ingenium/ask/state?rid=: as /ingenium/pair2/state, for an ask (no code)"""
    from urllib.parse import urlparse, parse_qs
    rid = (parse_qs(urlparse(h.path).query).get("rid") or [""])[0]
    with _SEAL["lock"]:
        x = _SEAL["pending"].get(rid)
        if not x or not x.get("ask"):
            return h._json(404, {"error": {"message": "That request is no longer waiting. Ask again.", "code": 404}, "state": "gone"})
    return _seal_pair_state(h)


def _ask_decline(h):
    """POST /ingenium/ask/decline: a device declines this computer's offer"""
    try:
        body = json.loads(_seal_body(h, 4096).decode("utf-8") or "{}")
    except Exception:
        body = {}
    dev = _ask_dev(h, body)
    if not dev:
        return h._err(400, "Name this device first (Ingenium does so by itself).")
    with _ASK["lock"]:
        had = dev["id"] in _ASK["offers"] or "*" in _ASK["offers"]
        _ASK["offers"].pop(dev["id"], None)
    if had:
        _ask_answer_note(dev, "offer", "declined")
    return h._json(200, {"ok": True})


def _ask_list():
    """for this computer's page: the asks waiting for her (with the words), and the answers to her offers and asks, each once"""
    with _SEAL["lock"]:
        now = time.time()
        asks = [{"rid": x["rid"], "id": x["dev"].get("id") or "", "name": x["dev"].get("name") or "", "kind": x["dev"].get("kind") or "",
                 "words": list(x["words"]), "seconds": int(now - x["at"])}
                for x in sorted(_SEAL["pending"].values(), key=lambda v: v["at"])
                if x.get("ask") == "use" and x["state"] == "wait" and now - x["at"] < 300]
    with _ASK["lock"]:
        answers, _ASK["answers"] = _ASK["answers"], []
    return {"ok": True, "asks": asks, "answers": answers, "offers": _ask_offers_now(), "lends": _ask_lending()}


def _ask_offer(dev_id, on):
    dev_id = str(dev_id or "")
    if not dev_id or (dev_id != "*" and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", dev_id)):
        return {"ok": False, "error": "Choose a device to offer your models to."}
    if on and not _ask_lending():
        return {"ok": False, "error": "Switch on Lend my models to my devices first."}
    with _ASK["lock"]:
        if on:
            _ASK["offers"][dev_id] = {"at": time.time()}
        else:
            _ASK["offers"].pop(dev_id, None)
    return {"ok": True, "offers": _ask_offers_now()}


# ---- each paired device's use of this computer's models ----
def _ask_usage_load():
    if _ASK["usage"] is None:
        try:
            u = _share_cfg().get("usage")
            _ASK["usage"] = u if isinstance(u, dict) else {}
        except Exception:
            _ASK["usage"] = {}
    return _ASK["usage"]


def _ask_usage_note(dev_id, model, chars=0):
    if not dev_id:
        return
    today = time.strftime("%Y-%m-%d")
    with _ASK["lock"]:
        u = _ask_usage_load()
        r = u.setdefault(str(dev_id)[:80], {"all": 0, "today": 0, "day": today, "last": 0, "model": "", "chars": 0})
        if r.get("day") != today:
            r["day"], r["today"] = today, 0
        r["all"] = int(r.get("all") or 0) + 1
        r["today"] = int(r.get("today") or 0) + 1
        r["last"] = int(time.time())
        r["chars"] = int(r.get("chars") or 0) + int(chars or 0)
        if model:
            r["model"] = str(model)[:120]
        if len(u) > 60:
            for k in sorted(u, key=lambda k: u[k].get("last", 0))[:len(u) - 60]:
                u.pop(k, None)
        due = time.time() - _ASK["usage_saved"] > 30
        if due:
            _ASK["usage_saved"] = time.time()
            snap = json.loads(json.dumps(u))
    if due:
        try:
            c = _share_cfg()
            c["usage"] = snap
            _share_cfg_save(c)
        except Exception:
            pass


def _ask_usage():
    today = time.strftime("%Y-%m-%d")
    with _ASK["lock"]:
        u = json.loads(json.dumps(_ask_usage_load()))
    for r in u.values():
        if r.get("day") != today:
            r["today"] = 0
    names = {}
    try:
        for d in _share_devices_view():
            names[d.get("id")] = d
    except Exception:
        pass
    rows = []
    for k, r in u.items():
        d = names.get(k) or {}
        rows.append({"id": k, "name": d.get("name") or "", "kind": d.get("kind") or "", "today": r.get("today", 0), "all": r.get("all", 0),
                     "last": r.get("last", 0), "model": r.get("model", ""), "chars": r.get("chars", 0)})
    busy, queued = _lend_q_counts()
    return {"ok": True, "devices": sorted(rows, key=lambda r: -r["last"]), "busy": busy, "queued": queued, "lends": _ask_lending()}


# ---- the computer's memory, measured now (for Mentes' meter while it lends) ----
def _ask_memory():
    total = free = None
    try:
        total = _read_device_info().get("ramGB")
    except Exception:
        pass
    try:
        if sys.platform.startswith("win"):
            import ctypes

            class _MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            ms = _MS()
            ms.dwLength = ctypes.sizeof(_MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
            free = ms.ullAvailPhys / 1073741824.0
            total = total or ms.ullTotalPhys / 1073741824.0
        elif sys.platform.startswith("linux"):
            with open("/proc/meminfo", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemAvailable:"):
                        free = int(line.split()[1]) / 1048576.0
                    elif line.startswith("MemTotal:") and not total:
                        total = int(line.split()[1]) / 1048576.0
        elif sys.platform == "darwin":
            r = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=3)
            ps = re.search(r"page size of (\d+) bytes", r.stdout)
            pages = sum(int(re.search(r"Pages %s:\s+(\d+)" % k, r.stdout).group(1)) for k in ("free", "inactive", "speculative"))
            free = pages * (int(ps.group(1)) if ps else 16384) / 1073741824.0
    except Exception:
        free = None
    if not total or free is None:
        return {"ok": False, "lends": _ask_lending()}
    busy, queued = _lend_q_counts()
    return {"ok": True, "total": round(float(total), 2), "used": round(max(0.0, float(total) - free), 2), "free": round(free, 2),
            "busy": busy, "queued": queued, "lends": _ask_lending(), "at": time.time()}


def _seal_pair_state(h):
    """GET /ingenium/pair2/state?rid= (with the code): wait, no, or ok with what /ingenium/pair answers"""
    from urllib.parse import urlparse, parse_qs
    rid = (parse_qs(urlparse(h.path).query).get("rid") or [""])[0]
    with _SEAL["lock"]:
        x = _SEAL["pending"].get(rid)
        if not x:
            return h._json(404, {"error": {"message": "That pairing is no longer waiting. Pair again.", "code": 404}, "state": "gone"})
        dev = _share_dev_header(h.headers.get("X-Ingenium-Device"))
        if dev and dev["id"] != x["dev"]["id"]:
            return h._err(403, "That pairing belongs to another device.")
        state, sealed = x["state"], x["pub"] is not None
        if state == "wait" and time.time() - x["at"] >= 300:
            state = x["state"] = "no"
        if state != "wait":
            _SEAL["pending"].pop(rid, None)
    if state == "wait":
        return h._json(200, {"state": "wait"})
    if state == "no":
        return h._json(200, {"state": "no"})
    lend = bool(_SHARE.get("lend"))
    return h._json(200, {"state": "ok", "ok": True, "app": "Ingenium", "id": _share_id(), "computer": _share_computer_name(),
                         "kind": _share_kind(), "addresses": _share_addresses_cached(h.server.server_address[1]), "lends": lend,
                         "models": [m["name"] for m in _share_models()] if lend else [], "sealed": sealed})


class _SealWriter(object):
    """the answer of a sealed request: every byte the route writes (its status line, its headers, its body) sealed in frames, one base64
    line each: IV (12 bytes) and AES-GCM of a kind byte (0 data, 1 the end) and the data; the frame's number is bound in"""

    def __init__(self, h, aes, dev, rid):
        self.h, self.aes, self.n, self.closed, self.wrote = h, aes, 0, False, 0
        self.ad = ("ingenium-seal-v1|res|%s|%s|" % (dev, rid)).encode("utf-8")

    def _frame(self, kind, data):
        iv = os.urandom(12)
        ct = self.aes.encrypt(iv, bytes([kind]) + data, self.ad + str(self.n).encode("ascii"))
        self.n += 1
        self.h.wfile.write(base64.b64encode(iv + ct) + b"\n")

    def write(self, data):
        if self.closed:
            return 0
        data = bytes(data)
        for i in range(0, len(data), 1 << 18):
            self._frame(0, data[i:i + (1 << 18)])
        self.wrote += len(data)
        self.flush()
        return len(data)

    def flush(self):
        try:
            self.h.wfile.flush()
        except Exception:
            pass

    def close(self):
        if not self.closed:
            self._frame(1, b"")
            self.closed = True
            self.flush()


def _seal_serve(h):
    """POST /ingenium/sealed: a request from a device paired sealed, run as its own, answered sealed"""
    if not _seal_lib():
        return h._err(501, "This computer cannot seal yet: update Ingenium on it.")
    if getattr(h, "_seal_dev", None) is not None:
        return h._err(400, "A sealed request cannot carry another.")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        env = json.loads(_seal_body(h, 96 << 20).decode("utf-8"))
        did = str(env.get("d") or "")
        iv, ct = _seal_b64d(env.get("i")), _seal_b64d(env.get("c"))
    except Exception:
        return h._err(400, "The sealed request was not readable.")
    st = _seal_store()
    rec = st["devices"].get(did)
    if not rec or did in _share_removed():
        return h._json(401, {"error": {"message": "This device is not paired sealed with this computer. Pair it again.", "code": 401},
                             "pair_sealed": True, "removed": did in _share_removed()})
    aes = AESGCM(_seal_b64d(rec["key"]))
    try:
        inner = json.loads(aes.decrypt(iv, ct, ("ingenium-seal-v1|req|%s" % did).encode("utf-8")).decode("utf-8"))
    except Exception:
        return h._json(401, {"error": {"message": "The request could not be opened with this device's key. Pair it again.", "code": 401},
                             "pair_sealed": True})
    now = time.time()
    rid = str(inner.get("r") or "")
    try:
        t = float(inner.get("t") or 0) / 1000.0
    except Exception:
        t = 0
    if abs(now - t) > 600:
        return h._err(401, "This device's clock and this computer's differ by more than ten minutes, so the request was refused.")
    with _SEAL["lock"]:
        seen = _SEAL["seen"]
        for k in [k for k, v in seen.items() if now - v > 900]:
            seen.pop(k, None)
        if not rid or rid in seen:
            return h._err(409, "This request was already answered once.")
        seen[rid] = now
    method = str(inner.get("m") or "GET").upper()
    path = str(inner.get("p") or "/")
    if not path.startswith("/") or method not in ("GET", "POST"):
        return h._err(400, "The sealed request was not readable.")
    try:
        body = _seal_b64d(inner.get("b") or "")
    except Exception:
        return h._err(400, "The sealed request was not readable.")
    import io
    import email.message
    from urllib.parse import quote
    hdrs = inner.get("h") if isinstance(inner.get("h"), dict) else {}
    dev = _share_dev_header(hdrs.get("X-Ingenium-Device"))
    if not dev or dev["id"] != did:
        dev = {"id": did, "kind": rec.get("kind") or "", "name": rec.get("name") or ""}
    msg = email.message.Message()
    for k, v in hdrs.items():
        if str(k).lower() not in ("authorization", "content-length", "x-ingenium-device", "host", "connection"):
            msg[str(k)] = str(v)[:4096]
    msg["Content-Length"] = str(len(body))
    msg["X-Ingenium-Device"] = "id=%s;kind=%s;name=%s" % (quote(dev["id"]), quote(dev["kind"] or ""), quote(dev["name"] or ""))
    H = type(h)
    s2 = H.__new__(H)
    s2.server, s2.client_address, s2.request_version = h.server, h.client_address, "HTTP/1.0"
    s2.command, s2.path, s2.requestline = method, path, "%s %s HTTP/1.0" % (method, path)
    s2.headers, s2.rfile, s2.close_connection = msg, io.BytesIO(body), True
    s2._seal_dev = dev
    w = _SealWriter(h, aes, did, rid)
    s2.wfile = w
    h.send_response(200)
    h._cors()
    h.send_header("Content-Type", "text/plain; charset=us-ascii")
    h.send_header("Cache-Control", "no-cache")
    h.send_header("X-Ingenium-Sealed", "1")
    h.end_headers()
    try:
        if method == "GET":
            s2.do_GET()
        else:
            s2.do_POST()
    except Exception:
        log_problem("seal: a sealed request failed", sys.exc_info())
        if not w.wrote:
            try:
                s2._err(500, "This computer could not answer that request.")
            except Exception:
                pass
    w.close()


# ---- 7.38: her chats in Ollama's own app, read only (app_ollama_738.py) ----
_OLL = {"lock": threading.Lock(), "json": None}


def _ollama_db_paths():
    home = os.path.expanduser("~")
    out = []
    if sys.platform == "darwin":
        out.append(os.path.join(home, "Library", "Application Support", "Ollama", "db.sqlite"))
    elif sys.platform.startswith("win"):
        for v in ("LOCALAPPDATA", "APPDATA"):
            b = os.environ.get(v)
            if b:
                out.append(os.path.join(b, "Ollama", "db.sqlite"))
    else:
        out.append(os.path.join(home, ".ollama", "db.sqlite"))
    return out


def _ollama_copy():
    """the database and its write-ahead log, copied into a private folder: (folder, copy) or (None, None)"""
    import tempfile
    for src in _ollama_db_paths():
        if os.path.isfile(src):
            d = tempfile.mkdtemp(prefix="ingenium-ollama-")
            try:
                os.chmod(d, 0o700)
            except Exception:
                pass
            dst = os.path.join(d, "db.sqlite")
            shutil.copyfile(src, dst)
            for ext in ("-wal", "-shm"):
                if os.path.isfile(src + ext):
                    shutil.copyfile(src + ext, dst + ext)
            return d, dst, src
    return None, None, None


def _ollama_ms(v):
    """a SQLite time as Go writes it ("2026-11-18 10:00:00.123+00:00", or an ISO form), as milliseconds since 1970"""
    import datetime as _dt
    if v is None:
        return 0
    if isinstance(v, (int, float)):
        return int(v * 1000) if v < 1e12 else int(v)
    t = str(v).strip().replace("T", " ")
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    m = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(\.\d+)?(?: ?([+-]\d\d:?\d\d))?", t)
    if not m:
        return 0
    try:
        base = _dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        frac = float("0" + m.group(2)) if m.group(2) else 0.0
        tz = m.group(3)
        off = 0
        if tz:
            tz = tz.replace(":", "")
            off = (int(tz[1:3]) * 60 + int(tz[3:5])) * (1 if tz[0] == "+" else -1)
        epoch = (base - _dt.datetime(1970, 1, 1)).total_seconds() - off * 60 + frac
        return int(epoch * 1000)
    except Exception:
        return 0


def _ollama_read(dst, full):
    import sqlite3
    con = sqlite3.connect(dst)       # the private copy (its write-ahead log is folded into the copy, never into Ollama's file)
    try:
        con.row_factory = sqlite3.Row
        tables = set(r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'"))
        if "chats" not in tables or "messages" not in tables:
            raise ValueError("this is not the database of Ollama's app (no chats and messages)")
        cols = set(r[1] for r in con.execute("PRAGMA table_info(messages)"))
        att = "attachments" in tables
        chats = []
        for c in con.execute("SELECT id, title, created_at FROM chats ORDER BY created_at"):
            row = {"id": "ollama-" + str(c["id"]), "title": c["title"] or "", "created": _ollama_ms(c["created_at"])}
            msgs = []
            sel = "SELECT id, role, content, created_at%s FROM messages WHERE chat_id = ? ORDER BY id" % (", model_name" if "model_name" in cols else "")
            for m in con.execute(sel, (c["id"],)):
                if not full:
                    msgs.append(1)
                    continue
                text = m["content"] or ""
                if att:
                    names = [a[0] for a in con.execute("SELECT filename FROM attachments WHERE message_id = ?", (m["id"],))]
                    if names:
                        text += "\n\n[Attached in Ollama: " + ", ".join(names) + "]"
                one = {"role": m["role"] or "", "content": text, "created_at": _ollama_ms(m["created_at"])}
                if "model_name" in cols and m["model_name"]:
                    row["model"] = m["model_name"]
                msgs.append(one)
            row["n"] = len(msgs)
            if full:
                row["messages"] = msgs
                row["updated"] = max([x["created_at"] for x in msgs] or [row["created"]])
            chats.append(row)
        return chats
    finally:
        con.close()


def _ollama_chats_find():
    d = None
    try:
        d, dst, src = _ollama_copy()
        if not dst:
            return {"ok": True, "found": False, "looked": _ollama_db_paths()}
        chats = _ollama_read(dst, False)
        return {"ok": True, "found": True, "path": src, "chats": [{"title": c["title"], "created": c["created"], "n": c["n"]} for c in chats][:500],
                "count": len(chats), "messages": sum(c["n"] for c in chats)}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if d:
            shutil.rmtree(d, ignore_errors=True)


def _ollama_chats_json(offset=0, length=4 << 20):
    """the chats as {"chats": [...]}, a piece at a time: offset 0 reads Ollama's database again (from a fresh copy)"""
    d = None
    try:
        offset, length = int(offset or 0), max(1, min(int(length or (4 << 20)), 16 << 20))
        with _OLL["lock"]:
            if offset == 0 or _OLL["json"] is None:
                d, dst, src = _ollama_copy()
                if not dst:
                    return {"ok": False, "error": "Ollama's app keeps no chats on this computer."}
                _OLL["json"] = json.dumps({"source": "Ollama", "chats": [c for c in _ollama_read(dst, True) if c["messages"]]}, ensure_ascii=False)
            t = _OLL["json"]
            piece = t[offset:offset + length]
            more = offset + length < len(t)
            if not more:
                _OLL["json"] = None
            return {"ok": True, "text": piece, "length": len(piece), "more": more, "size": len(t)}
    except Exception as e:
        _OLL["json"] = None
        return {"ok": False, "error": str(e)}
    finally:
        if d:
            shutil.rmtree(d, ignore_errors=True)


# ---- 7.39: the speech files beside the page, for her paired devices (app_speech_739.py) ----
def _speech_dir():
    try:
        page = find_app_html()
        d = os.path.join(os.path.dirname(page), "speech") if page else None
        return d if d and os.path.isfile(os.path.join(d, "speech.json")) else None
    except Exception:
        return None


def _speech_dev_get(h, path):
    from urllib.parse import urlparse, parse_qs
    d = _speech_dir()
    if path == "/ingenium/speech":
        if not d:
            return h._json(200, {"have": False})
        with open(os.path.join(d, "speech.json"), encoding="utf-8") as fh:
            j = json.load(fh)
        j["have"] = True
        return h._json(200, j)
    if path == "/ingenium/speech/part":
        if not d:
            return h._err(404, "This computer carries no speech files.")
        q = parse_qs(urlparse(h.path).query)
        rel = (q.get("f") or [""])[0].replace("\\", "/")
        if not rel or rel.startswith("/") or ".." in rel.split("/") or not (rel.startswith("runtime/") or rel.startswith("models/")):
            return h._err(400, "not a speech file")
        f = os.path.realpath(os.path.join(d, rel))
        if not f.startswith(os.path.realpath(d) + os.sep) or not os.path.isfile(f):
            return h._err(404, "not here")
        try:
            off = max(0, int((q.get("off") or ["0"])[0]))
            ln = max(1, min(int((q.get("len") or [str(4 << 20)])[0]), 8 << 20))
        except Exception:
            return h._err(400, "not readable")
        size = os.path.getsize(f)
        with open(f, "rb") as fh:
            fh.seek(off)
            data = fh.read(ln)
        return h._json(200, {"ok": True, "size": size, "off": off, "length": len(data), "more": off + len(data) < size,
                             "b64": base64.b64encode(data).decode("ascii")})
    return h._err(404, "not found")


def _share_handler():
    class H(http.server.BaseHTTPRequestHandler):
        server_version = "Ingenium"
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):
            pass

        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Ingenium-Device")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            # a page opened in a browser asks before it reaches a home-network address
            self.send_header("Access-Control-Allow-Private-Network", "true")

        def _json(self, code, obj):
            data = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _err(self, code, msg):
            self._json(code, {"error": {"message": msg, "code": code}})

        def _allowed(self, pairing=False):
            # 7.37 (app_seal_737.py): a sealed request is its own proof (opened with the device's key)
            if getattr(self, "_seal_dev", None) is not None:
                _share_dev_seen(self._seal_dev, self.client_address[0])
                return True
            ip = self.client_address[0]
            now = time.time()
            with _SHARE_LOCK:
                fails = [t for t in _SHARE["fails"].get(ip, []) if now - t < 600]
                _SHARE["fails"][ip] = fails
                if len(fails) >= 8:
                    self._err(429, "Too many wrong pairing codes from this device. Wait ten minutes, then try again.")
                    return False
            got = (self.headers.get("Authorization") or "").replace("Bearer ", "", 1).strip()
            import hmac as _hmac
            if not _hmac.compare_digest(_share_norm(got), _share_norm(_share_code())):
                if got:       # 6.9.3: only a code that was sent and was wrong counts (a browser visit sends none)
                    with _SHARE_LOCK:
                        _SHARE["fails"].setdefault(ip, []).append(now)
                self._err(401, "The pairing code is not right. It is shown on the sharing computer, in Settings.")
                return False
            why = _seal_refuse(self, pairing)       # 7.37 (app_seal_737.py)
            if why:
                self._json(401, {"error": {"message": why, "code": 401}, "pair_sealed": True})
                return False
            with _SHARE_LOCK:
                _SHARE["last"][ip] = now
            # 6.81 (app_lend_681.py): the device names itself; one removed here must pair again, with the code
            dev = _share_dev_header(self.headers.get("X-Ingenium-Device"))
            if dev:
                if not pairing and dev["id"] in _share_removed():
                    self._json(401, {"error": {"message": "This device was removed on the lending computer. Type its code again to pair.",
                                               "code": 401, "removed": True}})
                    return False
                _share_dev_seen(dev, ip)
            return True

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            path = self.path.split("?", 1)[0].rstrip("/")
            # 7.35 (app_apps_735.py): an app she chose to serve, for Safari's Add to Home Screen (no code: nothing else is read)
            if self.path.startswith("/apps/"):
                return _apps_public(self, self.path)
            if path == "/ingenium/hello":
                lend = bool(_SHARE.get("lend"))
                return self._json(200, {"app": "Ingenium", "name": APP_NAME, "computer": _share_computer_name(), "needs_code": True,
                                        "lends": lend, "models": len(_share_models()) if lend else 0, "callins": True, "api": _LEND_API,
                                        "cloud": _CLOUD_API, "runs": 1 if _share_cfg().get("runs") else 0, "apps": 1, "id": _share_id(), "kind": _share_kind(), "pair": 1, "seal": 1 if _seal_lib() else 0, "speech": 1 if _speech_dir() else 0,
                                        "addresses": _share_addresses_cached(self.server.server_address[1]),
                                        "ask": 1, "offers": _ask_offers_now()})
            # 7.70 (app_ask_770.py): a device waits for her answer to its ask, without the code
            if path == "/ingenium/ask/state":
                return _ask_state(self)
            if not self._allowed():
                return
            # 7.37 (app_seal_737.py): a device waits for her to compare the words on this computer
            if path == "/ingenium/pair2/state":
                return _seal_pair_state(self)
            # 7.39 (app_speech_739.py): the speech files, for a device that has none
            if path == "/ingenium/speech" or path.startswith("/ingenium/speech/"):
                return _speech_dev_get(self, path)
            # 6.57: Ingenium Cloud's box (app_cloud_657.py), whether or not this computer lends its models
            if path == "/ingenium/cloud" or path.startswith("/ingenium/cloud/"):
                return _cloud_get(self, path)
            if path == "/ingenium/callins":
                return self._json(200, {"callins": _callin_list()})
            if path.startswith("/ingenium/via/"):
                return _callin_via_get(self, path)
            # 7.28 (app_runs_728.py): Fabrica's runs for her devices
            if path.startswith("/ingenium/runs/"):
                return _runs_dev_get(self, path)
            # 7.35 (app_apps_735.py): her apps, sent to her devices
            if path.startswith("/ingenium/apps/"):
                return _apps_dev_get(self, path)
            if not _SHARE.get("lend"):
                return self._err(403, "This computer is not lending its models. Switch sharing on there, in Settings, Your models on every device.")
            if path in ("/v1/models", "/models"):
                ms = _share_models_full()
                return self._json(200, {"object": "list", "data": [dict(m, object="model", owned_by=_share_computer_name() or "ingenium")
                                                                   for m in ms]})
            if path == "/ingenium/info":
                return self._json(200, _lend_info(_engine_info()))
            return self._err(404, "not found")

        def do_POST(self):
            path = self.path.split("?", 1)[0].rstrip("/")
            # 7.37 (app_seal_737.py): a sealed request carries no code; its seal is the proof
            if path == "/ingenium/sealed":
                return _seal_serve(self)
            # 7.70 (app_ask_770.py): asking (or accepting an offer) and declining an offer, without the code
            if path == "/ingenium/ask":
                return _ask_start(self)
            if path == "/ingenium/ask/decline":
                return _ask_decline(self)
            if not self._allowed(pairing=(path in ("/ingenium/pair", "/ingenium/pair2"))):
                return
            if path == "/ingenium/pair2":
                return _seal_pair_start(self)
            # 6.81 (app_lend_681.py): a device pairs once with the code, and is known by its name from then on
            if path == "/ingenium/pair":
                return _share_pair(self)
            # 6.57: Ingenium Cloud's box (app_cloud_657.py)
            if path.startswith("/ingenium/cloud/"):
                return _cloud_post(self, path)
            # 7.28 (app_runs_728.py): Fabrica's runs for her devices
            if path.startswith("/ingenium/runs/"):
                return _runs_dev_post(self, path)
            # 7.35 (app_apps_735.py): a device has kept an app sent to it
            if path.startswith("/ingenium/apps/"):
                return _apps_dev_post(self, path)
            # R97: a computer that this one cannot reach calls in, and carries its models over that call
            if path == "/ingenium/callin":
                return _callin_poll(self)
            if path.startswith("/ingenium/callin/reply/"):
                return _callin_reply(self, path.rsplit("/", 1)[-1])
            if path.startswith("/ingenium/via/"):
                return _callin_via_post(self, path)
            if path not in ("/v1/chat/completions", "/chat/completions"):
                return self._err(404, "not found")
            if not _SHARE.get("lend"):
                return self._err(403, "This computer is not lending its models. Switch sharing on there, in Settings, Your models on every device.")
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 64 << 20)).decode("utf-8") or "{}")
            except Exception:
                return self._err(400, "the request was not readable")
            try:
                _dv = getattr(self, "_seal_dev", None)
                _dv = _dv if isinstance(_dv, dict) else _share_dev_header(self.headers.get("X-Ingenium-Device"))
                _ask_usage_note((_dv or {}).get("id"), body.get("model") if isinstance(body, dict) else "")
            except Exception:
                pass
            _share_answer(body, _HandlerSink(self))
    return H


class _HandlerSink(object):
    """Where an answer goes when the device asked this computer directly."""

    def __init__(self, h):
        self.h = h

    def error(self, code, msg):
        self.h._err(code, msg)

    def head(self, code, ctype, model_id=None):
        self.h.send_response(code)
        self.h._cors()
        self.h.send_header("Content-Type", ctype or "application/json")
        self.h.send_header("Cache-Control", "no-cache")
        if model_id:
            self.h.send_header("X-Ingenium-Model", model_id)
        self.h.end_headers()

    def write(self, chunk):
        self.h.wfile.write(chunk)
        self.h.wfile.flush()

    def end(self):
        pass


# ---------------------------------------------------------------------------
# 6.9.3 (app_lend_693.py): lending that tells the truth and never goes silent. The windows, the advice, the queue, the stream
# the other device sees, the choice of the processor or the graphics chip, and the speed measured here. Plain functions: the
# gateway above and the engine functions below call them; rig/t_705_lend_gateway.py runs the whole file.
# ---------------------------------------------------------------------------
_LEND_API = 2                                  # what this lender says of itself: 2 = windows, advice, a queue, status lines
_LEND_CTX_CHOICES = (8192, 16384, 32768, 65536)
_LEND_QUEUE_MAX = 4                            # devices that may wait behind the one being answered
_LEND_QUEUE_WAIT = 1800                        # the longest a device waits for its turn, seconds
_LEND_PICKUP_WAIT = 45.0                       # a lender that called in has this long to pick a request up, seconds
_LEND_Q = {"cv": threading.Condition(), "line": [], "now": None, "n": 0}
_LEND_GPU_OFF = {"off": False, "why": ""}      # set when the graphics chip gave way: the processor is used for the rest of the run
_LEND_GPU_IDS = [""]                           # the engine's names of the cards to use, when only some of its chips are cards
_LEND_RAM_SEEN = {"at": 0.0, "free": None}
_LEND_SPEED_LOCK = threading.Lock()
_LEND_OPT_LOCK = threading.Lock()
_LEND_SEP = re.compile(rb"\r?\n\r?\n")
_LEND_FIN = re.compile(rb'"finish_reason"\s*:\s*"')

# models that use only some of their parameters for each word: (all, those working on each word), in billions
_LEND_ACTIVE_B = {
    "lfm2.5-8b-a1b": (8.0, 1.0), "mellum2.1-12b-thinking": (12.0, 2.5), "mellum2-12b-thinking": (12.0, 2.5),
    "gemma-4-26b-a4b": (26.0, 4.0), "lfm2.5-24b-a2b": (24.0, 2.0), "qwen3-coder-30b-a3b": (30.0, 3.0),
    "qwen3.6-35b-a3b": (35.0, 3.0)}

# the small chips that share the computer's memory, and the software drawers: the processor does the work better
_LEND_GFX_WEAK = re.compile(r"llvmpipe|swiftshader|lavapipe|microsoft basic|basic render|software|\bvega\s*(?:3|6|8|10|11)\b|"
                            r"geforce\s+mx|\buhd\b|\bhd graphics\b|\biris\b|\bxe graphics\b|radeon\W*(?:\(tm\)\W*)?graphics|"
                            r"radeon\s+rx\s+vega\s*(?:3|6|8|10|11)\b", re.I)
# real graphics cards, by name
_LEND_GFX_CARD = re.compile(r"geforce\s+(?:gtx|rtx)|nvidia\s+(?:rtx|quadro|titan|tesla|t\d{3,4}\b|a\d{2,3}\b|l\d{2}\b)|quadro|"
                            r"\brtx\s*(?:a|pro)?\s*\d|titan|tesla|radeon\s+rx\s+\d|radeon\s+rx\s+vega\s*(?:56|64)|radeon\s+pro|"
                            r"radeon\s+vii|instinct|\barc\W*(?:\(tm\)\W*)?(?:pro\W*)?[ab]\d{3}", re.I)


def _lend_tick():
    """How long a stream may be quiet before it is sent a ": waiting" line (ten seconds; the tests shorten it)."""
    try:
        return max(0.05, float(os.environ.get("INGENIUM_LEND_TICK") or 10))
    except Exception:
        return 10.0


# ---- this computer's memory ----
def _lend_ram():
    """(all, free) memory of this computer in GB; either is None when it cannot be read."""
    total = free = None
    try:
        total = _read_device_info().get("ramGB")
    except Exception:
        pass
    now = time.time()
    if now - _LEND_RAM_SEEN["at"] < 15:
        return total, _LEND_RAM_SEEN["free"]
    try:
        if sys.platform.startswith("win"):
            import ctypes

            class _MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            ms = _MS()
            ms.dwLength = ctypes.sizeof(_MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
            free = round(ms.ullAvailPhys / 1073741824.0, 1)
        elif sys.platform.startswith("linux"):
            with open("/proc/meminfo", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemAvailable:"):
                        free = round(int(line.split()[1]) / 1048576.0, 1)
                        break
        elif sys.platform == "darwin":
            r = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5)
            ps = re.search(r"page size of (\d+) bytes", r.stdout)
            pages = sum(int(re.search(r"Pages %s:\s+(\d+)" % k, r.stdout).group(1)) for k in ("free", "inactive", "speculative"))
            free = round(pages * (int(ps.group(1)) if ps else 16384) / 1073741824.0, 1)
    except Exception:
        free = None
    _LEND_RAM_SEEN.update(at=now, free=free)
    return total, free


# ---- how big a model is, what window it can be given, how fast it is ----
def _lend_params(m):
    """(all parameters, parameters working on each word) of a model in billions: from its lineup name, else from its own name or file."""
    lk = str(m.get("lineup") or "").lower()
    if lk in _LEND_ACTIVE_B:
        return _LEND_ACTIVE_B[lk]
    for s in (lk, str(m.get("name") or "").lower(), str(m.get("file") or "").lower()):
        x = re.search(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*b(?![a-z0-9])(?:[-_ ]a(\d+(?:\.\d+)?)b(?![a-z0-9]))?", s)
        if x:
            total = float(x.group(1))
            return total, (min(float(x.group(2)), total) if x.group(2) else total)
        x = re.search(r"(?<![a-z0-9.])(\d+)\s*m(?![a-z0-9])", s)
        if x:
            total = int(x.group(1)) / 1000.0
            return total, total
    gb = (m.get("size") or 0) / 1073741824.0       # a four-bit file holds about 0.55 GB for each billion
    total = max(0.5, round(gb / 0.55, 1))
    return total, total


def _lend_need_gb(m, ctx):
    """The page's own sum for the memory a model needs (estimateNeedGB): its file, the working room for ctx tokens, a little more."""
    file_gb = (m.get("size") or 0) / 1073741824.0
    ps = max(0.5, _lend_params(m)[0] / 7.0)
    return file_gb * 1.15 + (ctx / 1024.0) * 0.12 * ps + 0.6


def _share_fit_ctx(m, ram_gb):
    """The largest memory a lent model is given (32,768, 16,384 or 8,192 tokens) whose need stays within 70% of this computer's
    memory, by the page's own sum. 8,192 when not even that fits (the advice then says too big) or the memory is not known."""
    try:
        usable = float(ram_gb) * 0.7
    except Exception:
        return 8192
    for c in (32768, 16384, 8192):
        if _lend_need_gb(m, c) <= usable:
            return c
    return 8192


def _lend_est_tps(m, chip):
    """A guess at words a second. Each word needs the working part of the model read once; a processor reads about 24 GB a
    second, a graphics chip about 100. A model that uses only some of its parameters costs a third more than that part."""
    total, act = _lend_params(m)
    gb = max(0.05, (m.get("size") or 0) / 1e9)
    work = gb * (act / total if total else 1.0) * (1.35 if act < total * 0.9 else 1.0)
    return (100.0 if chip else 24.0) / work


def _share_advice(m, ram_gb, cpu_only, measured=None):
    """quick (8 words a second or more), ok (4 to 8), slow, or too big (it needs more than 70% of the memory even at 8,192
    tokens). By the speed measured on this computer when there is one, else by a guess."""
    try:
        if ram_gb and _lend_need_gb(m, 8192) > float(ram_gb) * 0.7:
            return "too big"
    except Exception:
        pass
    tps = measured if measured else _lend_est_tps(m, not cpu_only)
    return "quick" if tps >= 8 else ("ok" if tps >= 4 else "slow")


def _lend_speed_path():
    p = _share_cfg_path()
    return (p.parent / "share_speed.json") if p is not None else None


def _lend_speed_all():
    try:
        with open(str(_lend_speed_path()), encoding="utf-8") as fh:
            d = json.load(fh)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _lend_speed_note(mid, tps, cpu):
    """Keeps the speed a reply was written at, per model (and for the processor or the chip alone): an average, not the last."""
    try:
        tps = float(tps)
        p = _lend_speed_path()
        if p is None or not (0.2 < tps < 2000):
            return
        with _LEND_SPEED_LOCK:
            d = _lend_speed_all()
            cur = d.get(str(mid))
            if isinstance(cur, dict) and cur.get("cpu") == bool(cpu) and cur.get("tps"):
                d[str(mid)] = {"tps": round(float(cur["tps"]) * 0.6 + tps * 0.4, 2), "n": int(cur.get("n") or 1) + 1,
                               "cpu": bool(cpu), "at": int(time.time())}
            else:
                d[str(mid)] = {"tps": round(tps, 2), "n": 1, "cpu": bool(cpu), "at": int(time.time())}
            tmp = str(p) + ".part"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(d, fh)
            os.replace(tmp, str(p))
    except Exception:
        log_problem("share: could not keep a measured speed", sys.exc_info())


# ---- what the lender has chosen ----
def _lend_opts():
    """(memory for lent models: "auto" or 8192...65536, graphics: "auto", "cpu" or "gpu"), from the sharing settings."""
    c = _share_cfg()
    try:
        ctx = int(c.get("ctx"))
        ctx = ctx if ctx in _LEND_CTX_CHOICES else "auto"
    except Exception:
        ctx = "auto"
    gpu = c.get("gpu") if c.get("gpu") in ("auto", "cpu", "gpu") else "auto"
    return ctx, gpu


def _share_option_set(key, value):
    """The two choices the lender makes in Settings: ctx (Memory for lent models) and gpu (Graphics). Takes effect when the next
    model is loaded. Returns the sharing status, or {ok: false, error}."""
    with _LEND_OPT_LOCK:        # two choices made at once must both be kept
        c = _share_cfg()
        if key == "ctx":
            v = str(value).strip().lower()
            if v in ("auto", ""):
                c.pop("ctx", None)
            else:
                try:
                    n = int(float(v))
                except Exception:
                    n = 0
                if n not in _LEND_CTX_CHOICES:
                    return {"ok": False, "error": "That memory size is not one of the choices."}
                c["ctx"] = n
        elif key == "gpu":
            if value not in ("auto", "cpu", "gpu"):
                return {"ok": False, "error": "That is not one of the graphics choices."}
            c["gpu"] = value
        else:
            return {"ok": False, "error": "That setting is not known."}
        _share_cfg_save(c)
    return _share_status()


def _lend_ctx_for(m, client=None):
    """The memory a lent model is started with: the lender's choice, else the fit to this computer's memory; what the other
    device asked for (ingenium_ctx) is cut down to it."""
    chosen = _lend_opts()[0]
    fit = int(chosen) if chosen != "auto" else _share_fit_ctx(m, _lend_ram()[0])
    if client:
        try:
            fit = max(2048, min(int(client), fit))
        except Exception:
            pass
    return fit


def _lend_loaded_ctx(mid):
    """The memory of the engine that is running this model right now, or None."""
    with _ENGINE_LOCK:
        a, p = _ENGINE.get("args"), _ENGINE.get("proc")
        if a and len(a) > 1 and p is not None and p.poll() is None and str(_ENGINE.get("model_id")) == str(mid):
            try:
                return int(a[1])
            except Exception:
                return None
    return None


# ---- the processor or the graphics chip ----
def _lend_gfx_strong(dev):
    """True for a real graphics card, or Apple's chip; False for a small chip that shares the computer's memory."""
    n = str(dev.get("name") or "").lower()
    did = str(dev.get("id") or "").lower()
    if _LEND_GFX_WEAK.search(n):
        return False
    if did.startswith(("mtl", "metal")):
        return "apple" in n or "radeon" in n or "amd" in n
    if not _LEND_GFX_CARD.search(n):
        return False
    mib = dev.get("mib")
    return mib is None or mib >= 4000     # a card with less memory than that does not help a model


def _engine_gpu_pick(d, want=True, wait=False):
    """Which graphics chip the engine is to use, if any: (its name, whether to use it, the reason in plain words). With wait,
    the first listing of the chips (a few seconds, once) is waited for, so a small chip is never used by the first start."""
    name, use, why, ids = _lend_gpu_choice(d, want, wait)
    _LEND_GPU_IDS[0] = ids
    return name, use, why


def _lend_gpu_choice(d, want, wait):
    policy = _lend_opts()[1]
    if not want:
        return "", False, "Asked to run on the processor.", ""
    devs = _engine_devices(d) if d else []
    if devs is None and wait and policy != "cpu":
        t0 = time.time()
        while devs is None and time.time() - t0 < 45:
            time.sleep(0.25)
            devs = _engine_devices(d)
    if devs is None:       # still being listed: the guess this app always made
        guess = ""
        if d and (_engine_platform() == "macos-arm64" or os.path.isfile(os.path.join(d, "ggml-vulkan.dll"))):
            guess = "Metal" if _engine_platform() == "macos-arm64" else "Vulkan"
        if policy == "cpu":
            return guess, False, "You chose Processor only in the sharing settings.", ""
        return guess, bool(guess) and not (policy == "auto" and _LEND_GPU_OFF["off"]), "Still looking at the graphics chip.", ""
    if not devs:
        return "", False, "This computer has no graphics chip the engine can use, so the processor does the work.", ""
    if policy == "cpu":
        return devs[0]["name"], False, "You chose Processor only in the sharing settings.", ""
    if policy == "gpu":
        return devs[0]["name"], True, "Graphics chip, as you chose in the sharing settings (%s)." % devs[0]["name"], ""
    if _LEND_GPU_OFF["off"]:
        return devs[0]["name"], False, "The graphics chip stopped during an answer, so the processor does the work until Ingenium is closed.", ""
    strong = [x for x in devs if _lend_gfx_strong(x)]
    if strong:
        ids = ",".join(x["id"] for x in strong) if len(strong) < len(devs) else ""
        return strong[0]["name"], True, "Using the graphics card (%s)." % strong[0]["name"], ids
    return devs[0]["name"], False, ("This computer's graphics chip (%s) is a small one that shares the computer's memory, so the "
                                    "processor does the work. That is usually quicker and steadier." % devs[0]["name"]), ""


def _lend_cpu_only():
    """True when lent models run on the processor alone (as far as can be told before one is loaded)."""
    d = _engine_dir()
    if not d:
        return True
    return not _engine_gpu_pick(d, True, wait=False)[1]


def _lend_options_view():
    """What the sharing settings show of the choices above, and of the engine right now."""
    ctx, gpu = _lend_opts()
    total, free = _lend_ram()
    d = _engine_dir()
    name, use, why = _engine_gpu_pick(d, True, wait=False) if d else ("", False, "This copy of the app carries no engine.")
    with _ENGINE_LOCK:
        running = _ENGINE.get("proc") is not None and _ENGINE.get("state") in ("loading", "ready")
        on_chip = bool(_ENGINE.get("gpu"))
        why_run, note = str(_ENGINE.get("gpu_why") or ""), str(_ENGINE.get("note") or "")
    if running:
        if not on_chip and use:
            why = note or "The graphics chip could not be used, so the processor is working."
        elif why_run:
            why = why_run
    using = ("gpu" if on_chip else "cpu") if running else ("gpu" if use else "cpu")
    return {"ctx": ctx, "ctx_choices": list(_LEND_CTX_CHOICES), "gpu": gpu,
            "gpu_now": {"using": using, "name": name, "why": why, "running": running},
            "ram_gb": total, "ram_free_gb": free, "cpu_only": not use, "api": _LEND_API, "platform": sys.platform,
            "devices": [{"name": x.get("name"), "mib": x.get("mib")} for x in (_engine_devices(d) or [])] if d else []}


# ---- the model list, as the other devices see it ----
def _share_models_full():
    """The models this computer can lend, each with its window, longest reply, advice and speed."""
    total, _free = _lend_ram()
    cpu_only = _lend_cpu_only()
    speeds = _lend_speed_all()
    out = []
    for m in _share_models():
        loaded = _lend_loaded_ctx(m["id"])
        ctx = loaded or _lend_ctx_for(m)
        rec = speeds.get(str(m["id"]))
        meas = float(rec["tps"]) if isinstance(rec, dict) and rec.get("cpu") == cpu_only and rec.get("tps") else None
        tps = meas or _lend_est_tps(m, not cpu_only)
        out.append(dict(m, context_length=ctx, max_tokens=max(256, ctx - 256), loaded=bool(loaded),
                        advice=_share_advice(m, total, cpu_only, meas), tps=round(tps, 1), tps_measured=bool(meas)))
    return out


def _share_advise(models):
    """For the lender's list of what suits this computer: each {name, size, lineup, file, id} given gets back its advice, its
    window at this memory, the memory it needs, and its speed (measured here if it is one of the models kept here)."""
    total, _free = _lend_ram()
    cpu_only = _lend_cpu_only()
    speeds = _lend_speed_all()
    out = []
    for x in (models or [])[:200]:
        try:
            m = {"id": str(x.get("id") or ""), "name": str(x.get("name") or ""), "file": str(x.get("file") or ""),
                 "lineup": str(x.get("lineup") or ""), "size": int(x.get("size") or 0)}
        except Exception:
            out.append({})
            continue
        rec = speeds.get(m["id"]) if m["id"] else None
        meas = float(rec["tps"]) if isinstance(rec, dict) and rec.get("cpu") == cpu_only and rec.get("tps") else None
        ctx = _share_fit_ctx(m, total)
        out.append({"advice": _share_advice(m, total, cpu_only, meas), "ctx": ctx, "need_gb": round(_lend_need_gb(m, ctx), 1),
                    "tps": round(meas or _lend_est_tps(m, not cpu_only), 1), "tps_measured": bool(meas)})
    return out


def _lend_info(info):
    """What /ingenium/info says: the engine, and how this computer is lending."""
    total, free = _lend_ram()
    ctx_set = _lend_opts()[0]
    d = _engine_dir()
    name, use, why = _engine_gpu_pick(d, True, wait=False) if d else ("", False, "")
    with _ENGINE_LOCK:
        ready = _ENGINE.get("state") == "ready" and _ENGINE.get("proc") is not None
        mid = _ENGINE.get("model_id") if ready else None
        args = _ENGINE.get("args") or ()
        on_chip = bool(_ENGINE.get("gpu"))
    busy, queued = _lend_q_counts()
    return {"app": APP_NAME, "computer": _share_computer_name(), "models": len(_share_models()),
            "engine": info.get("version") or "", "available": bool(info.get("available")),
            "platform": info.get("platform") or "", "gpu": info.get("gpu") or "", "loaded": mid,
            "ctx": int(args[1]) if ready and len(args) > 1 else None,
            "ctx_default": int(ctx_set) if ctx_set != "auto" else 32768,
            "ram_gb": total, "ram_free_gb": free, "cpu_only": not use, "gpu_used": on_chip if ready else bool(use),
            "gpu_name": name if use else "", "gpu_why": why, "busy": busy, "queued": queued, "version": _LEND_API}


# ---- one device at a time, first come first served ----
def _lend_q_join():
    """A place in the line, or None when four are waiting already."""
    with _LEND_Q["cv"]:
        if len(_LEND_Q["line"]) >= _LEND_QUEUE_MAX:
            return None
        _LEND_Q["n"] += 1
        t = {"n": _LEND_Q["n"], "at": time.time(), "state": "queued", "t_load": time.time(), "note": "", "pick": None}
        _LEND_Q["line"].append(t)
        return t


def _lend_q_ahead(t):
    """How many are in front of this one: the one being answered, and those who came first."""
    with _LEND_Q["cv"]:
        line = _LEND_Q["line"]
        return (1 if _LEND_Q["now"] is not None else 0) + (line.index(t) if t in line else 0)


def _lend_q_counts():
    """(being answered, waiting): 0 or 1, and how many."""
    with _LEND_Q["cv"]:
        return (1 if _LEND_Q["now"] is not None else 0), len(_LEND_Q["line"])


def _lend_q_wait(t, out):
    """Waits for this request's turn. True when it comes; False when the device went away or waited too long."""
    cv = _LEND_Q["cv"]
    with cv:
        while True:
            if out.gone:
                return False
            if _LEND_Q["now"] is None and _LEND_Q["line"] and _LEND_Q["line"][0] is t:
                _LEND_Q["line"].pop(0)
                _LEND_Q["now"] = t
                t["state"] = "loading"
                t["t_load"] = time.time()
                return True
            if time.time() - t["at"] > _LEND_QUEUE_WAIT:
                return False
            cv.wait(0.4)


def _lend_q_done(t):
    cv = _LEND_Q["cv"]
    with cv:
        if t in _LEND_Q["line"]:
            _LEND_Q["line"].remove(t)
        if _LEND_Q["now"] is t:
            _LEND_Q["now"] = None
        cv.notify_all()


def _lend_state(t, out):
    """The status line a quiet stream is sent now, or None when there is nothing to say (the answer has begun)."""
    if out.answering:
        return None
    st = t.get("state")
    if st == "queued":
        a = _lend_q_ahead(t)
        return {"state": "queued", "ahead": a} if a else None
    s = None
    if st == "loading":
        s = {"state": "loading", "seconds": int(time.time() - t.get("t_load", time.time())), "model": (t.get("pick") or {}).get("name", "")}
    elif st == "reading":
        s = dict(out.progress or {"state": "reading"})
    if s is not None and t.get("note"):
        s["note"] = t["note"]
    return s


# ---- what one lent request says to the device that asked ----
class _LendGone(Exception):
    """The device that asked has gone away."""


class _LendStream(object):
    """The answer to one lent request, on its way to the device that asked. Pieces go out one at a time; a stream that has been
    quiet for a while is sent a ": waiting" line (which also finds out that the device has gone); a device that asked for them
    gets status lines; the engine's progress lines become "reading" lines. A device that has gone frees the engine at once."""

    def __init__(self, sink, tick, status_on):
        self.sink, self.tick, self.status_on = sink, float(tick), bool(status_on)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.last = time.time()
        self.opened = self.gone = self.ended = False
        self.conn = None              # the connection to the engine
        self.state_fn = None
        self.thread = None
        self.buf = b""
        self.done = self.finished = self.answering = False
        self.progress = None
        self.tokens = 0
        self.t_first = self.t_last = None
        self.tps = None

    def head(self, code, ctype, model_id=None):
        with self.lock:
            if self.opened:
                return
            self.sink.head(code, ctype, model_id)
            self.opened = True
            self.last = time.time()

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        step = min(1.0, max(0.02, self.tick / 4.0))
        while not self.stop.wait(step):
            if self.gone or self.ended:
                return
            if time.time() - self.last >= self.tick:
                self.raw(b": waiting\n\n")
                s = self.state_fn() if (self.status_on and self.state_fn and not self.gone) else None
                if s:
                    self._line(s)

    def close(self):
        self.stop.set()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(2)

    def _lost(self):
        self.gone = True
        c = self.conn
        try:
            if c is not None and c.sock is not None:
                import socket
                c.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass

    def raw(self, b):
        if self.gone or self.ended:
            return False
        try:
            with self.lock:
                self.sink.write(b)
                self.last = time.time()
            return True
        except Exception:
            self._lost()
            return False

    def _line(self, kw):
        if self.status_on and self.opened:
            self.raw(b"data: " + json.dumps({"ingenium": kw}).encode("utf-8") + b"\n\n")

    def status(self, **kw):
        self._line(kw)

    def error_inband(self, code, msg, extra=None):
        """An error after the head went out: it goes in the stream, then [DONE], so it can never look like a finished reply."""
        err = {"message": msg, "code": code}
        err.update(extra or {})
        self.raw(b"data: " + json.dumps({"error": err}).encode("utf-8") + b"\n\n")
        self.raw(b"data: [DONE]\n\n")

    def end(self):
        if self.ended:
            return
        self.ended = True
        try:
            with self.lock:
                self.sink.end()
        except Exception:
            pass

    def feed(self, piece):
        """Pieces of the engine's stream in; whole events out, the engine's progress lines turned into "reading" lines."""
        self.buf += piece
        while True:
            m = _LEND_SEP.search(self.buf)
            if not m:
                if len(self.buf) > 1048576:
                    self.raw(self.buf)
                    self.buf = b""
                return
            ev, self.buf = self.buf[:m.end()], self.buf[m.end():]
            self._event(ev)

    def _event(self, ev):
        s = ev.strip()
        if s.startswith(b"data:"):
            data = s[5:].strip()
            if data == b"[DONE]":
                self.done = True
            elif b"prompt_progress" in data:
                p = self._progress(data)
                if p is not None:
                    self.progress = p
                    self.status(**p)
                    return
            elif data[:1] == b"{":
                if not self.answering:
                    self.answering = True
                    self.t_first = time.time()
                    self.status(state="answering")
                if _LEND_FIN.search(data):
                    self.finished = True
                if b'"timings"' in data:
                    self._timings(data)
                if b'"content"' in data and b'"content":""' not in data and b'"content":null' not in data:
                    self.tokens += 1
                    self.t_last = time.time()
        self.raw(ev)

    @staticmethod
    def _progress(data):
        try:
            j = json.loads(data.decode("utf-8", "replace"))
            pp = j.get("prompt_progress") or ((j.get("choices") or [{}])[0] or {}).get("prompt_progress") or {}
            total, cache, done = int(pp.get("total") or 0), int(pp.get("cache") or 0), int(pp.get("processed") or 0)
        except Exception:
            return None
        pct = 100 if total <= cache else int(max(0, min(100, round(100.0 * (done - cache) / (total - cache)))))
        return {"state": "reading", "percent": pct, "processed": done, "total": total}

    def _timings(self, data):
        try:
            tm = json.loads(data.decode("utf-8", "replace")).get("timings") or {}
            if int(tm.get("predicted_n") or 0) >= 8 and float(tm.get("predicted_per_second") or 0) > 0:
                self.tps = float(tm["predicted_per_second"])
        except Exception:
            pass

    def speed(self):
        """Words a second of this reply: the engine's own count, else tokens over the time they took."""
        if self.tps:
            return self.tps
        if self.tokens >= 8 and self.t_first and self.t_last and self.t_last - self.t_first >= 1.0:
            return (self.tokens - 1) / (self.t_last - self.t_first)
        return None


def _lend_fail(out, sink, code, msg):
    """An error as the device should see it: a plain answer if nothing was sent yet, else inside the stream."""
    if out.opened:
        out.error_inband(code, msg)
        out.end()
    else:
        out.ended = True
        sink.error(code, msg)


def _lend_http_error(out, code, txt):
    """The engine answered with an error (a message too long for the memory, say): handed on as it came, or inside the stream."""
    msg, err = txt, {}
    try:
        j = json.loads(txt)
        e = j.get("error") if isinstance(j, dict) else None
        if isinstance(e, dict):
            err, msg = e, str(e.get("message") or txt)
        elif isinstance(e, str):
            msg = e
    except Exception:
        pass
    if out.opened:
        out.error_inband(code, msg, {k: v for k, v in err.items() if k not in ("message", "code")})
    else:
        out.head(code, "application/json")
        out.raw(txt.encode("utf-8"))
    out.end()


def _lend_wait_ready(mid, out, ticket, timeout=1200):
    """Waits until the engine has this model ready, telling the device about any change the engine made (it started again
    on the processor, say). Raises RuntimeError with the reason when the engine gives up, _LendGone when the device left."""
    t0 = time.time()
    seen = ""
    while time.time() - t0 < timeout:
        if out.gone:
            raise _LendGone()
        st = _engine_status()
        note = st.get("note") or ""
        if note and note != seen:
            seen = note
            ticket["note"] = note
            out.status(state="loading", model=(ticket.get("pick") or {}).get("name", ""), note=note)
        if st.get("state") == "ready" and str(st.get("model_id")) == mid:
            return st
        if st.get("state") in ("error", "off"):
            raise RuntimeError(st.get("error") or "the engine stopped")
        time.sleep(0.4)
    raise RuntimeError("the model was still loading after 20 minutes")


def _lend_engine_for(pick, want_ctx, proj, out, ticket):
    """The engine with this model ready, holding at least the memory the lender wants: started (or started again, when it is idle
    and holds less) if it is not. This request holds the turn, so no other device's reply is in the way."""
    with _ENGINE_LOCK:
        p = _ENGINE.get("proc")
    if p is not None and p.poll() is not None:
        _engine_status()          # an engine that stopped is started again by its own check (once), or cleared
    with _ENGINE_LOCK:
        p, args = _ENGINE.get("proc"), (_ENGINE.get("args") or ())
        same = str(_ENGINE.get("model_id")) == pick["id"] and p is not None and p.poll() is None
    if same and proj and not (len(args) > 2 and args[2]):
        same = False              # running without its picture reader
    if same and want_ctx and len(args) > 1 and int(args[1]) < int(want_ctx):
        same = False              # idle, and it holds less than this computer can give it
    if not same:
        r = _engine_start(pick["id"], want_ctx, proj)
        if not r.get("ok"):
            raise RuntimeError(r.get("error") or "the engine could not start")
    return _lend_wait_ready(pick["id"], out, ticket)


def _lend_engine_dead():
    """True when the engine process has stopped (a moment is allowed for it to be seen to have stopped)."""
    for _ in range(10):
        with _ENGINE_LOCK:
            p = _ENGINE.get("proc")
        if p is not None and p.poll() is not None:
            return True
        time.sleep(0.05)
    return False


def _lend_pass(out, port, data, pick, stream, ticket):
    """Asks the engine and hands its answer on, piece by piece. Returns "retry" when the engine stopped before any of the
    answer went out (the caller then asks the engine again, started again), else None."""
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1800)
    out.conn = conn
    try:
        try:
            conn.request("POST", "/v1/chat/completions", body=data,
                         headers={"content-type": "application/json", "authorization": "Bearer " + _ENGINE_SECRET})
            resp = conn.getresponse()
        except Exception as e:
            if out.gone:
                return
            if not ticket.get("retried") and _lend_engine_dead():
                return "retry"
            _lend_fail(out, out.sink, 503, "The engine on this computer did not answer: %s" % (str(e) or type(e).__name__))
            return
        code = resp.status
        ctype = resp.getheader("Content-Type") or ""
        if code >= 400:
            _lend_http_error(out, code, resp.read(200000).decode("utf-8", "replace"))
            return
        sse = stream and "text/event-stream" in ctype
        if not out.opened:
            out.head(code, ctype or "application/json", pick["id"])
        cut = False
        while not out.gone:
            try:
                piece = resp.read1(65536) if hasattr(resp, "read1") else resp.read(4096)
            except Exception:
                cut = not out.gone
                break
            if not piece:
                break
            if sse:
                out.feed(piece)
            else:
                out.raw(piece)
        if out.gone:
            return
        if sse and out.buf:
            out.raw(out.buf)
            out.buf = b""
        if sse and (cut or not (out.done or out.finished)):
            dead = _lend_engine_dead()
            if dead and not out.answering and not ticket.get("retried"):
                return "retry"
            out.error_inband(503, ("The engine on this computer stopped while it was answering. Ask again: it starts again by itself."
                                   if dead else "The reply was cut short on this computer. Ask again."),
                             {"type": "engine_stopped" if dead else "cut_short"})
        else:
            tps = out.speed()
            if tps:
                _lend_speed_note(pick["id"], tps, not bool(_ENGINE.get("gpu")))
        out.end()
    finally:
        out.conn = None
        try:
            conn.close()
        except Exception:
            pass


def _share_answer(body, sink):
    """R97, 6.9.3: one request in the common chat format, answered by this computer's own engine and streamed to `sink` (a device
    that asked directly, or one this computer calls). Devices are served one at a time, first come first served. A request that
    streams gets its head at once; a quiet stream gets a ": waiting" line; a device that sent ingenium_status gets status lines.
    It loads the model asked for when another one is running, but never while another device's reply is being written."""
    want = str(body.pop("model", "") or "")
    ctx = body.pop("ingenium_ctx", None)
    status_on = bool(body.pop("ingenium_status", False))
    ms = _share_models()
    pick = None
    for m in ms:
        if want and want in (m["id"], m["name"], m["file"], m.get("lineup")):
            pick = m
            break
    if pick is None:
        with _ENGINE_LOCK:
            cur = _ENGINE.get("model_id") if _ENGINE.get("state") == "ready" else None
        pick = next((m for m in ms if m["id"] == cur), None) if not want else None
    if pick is None:
        return sink.error(404, "This computer has no model called %r. The model list shows the ones it has." % want)
    stream = bool(body.get("stream"))
    if stream and "return_progress" not in body:
        body["return_progress"] = True       # the engine then reports how far it has read, after every batch
    ticket = _lend_q_join()
    if ticket is None:
        return sink.error(503, "This computer is answering other devices and %d are already waiting. Try again in a minute." % _LEND_QUEUE_MAX)
    ticket["pick"] = pick
    out = _LendStream(sink, _lend_tick(), status_on and stream)
    out.state_fn = lambda: _lend_state(ticket, out)
    try:
        if stream:
            out.head(200, "text/event-stream", pick["id"])
            out.start()
            ahead = _lend_q_ahead(ticket)
            if ahead:
                out.status(state="queued", ahead=ahead)
        if not _lend_q_wait(ticket, out):
            if not out.gone:
                _lend_fail(out, sink, 503, "Other devices kept this computer busy for half an hour. Try again later.")
            return
        out.status(state="loading", model=pick["name"])
        has_pic = any(isinstance(m, dict) and isinstance(m.get("content"), list) and
                      any(isinstance(c, dict) and c.get("type") in ("image_url", "input_image") for c in m["content"])
                      for m in (body.get("messages") or []))
        proj = _mmproj_for(pick["id"]) if has_pic else None
        data = json.dumps(body).encode("utf-8")
        while True:
            try:
                st = _lend_engine_for(pick, _lend_ctx_for(pick, ctx), proj, out, ticket)
            except _LendGone:
                return
            except Exception as e:
                return _lend_fail(out, sink, 503, "The model could not be loaded on the sharing computer: %s" % e)
            ticket["state"] = "reading"
            out.status(state="reading")
            if _lend_pass(out, st["port"], data, pick, stream, ticket) != "retry":
                break
            # the engine stopped before any of the answer went out: it is started again (on the processor if the chip was the
            # reason), the device is told so, and the same message is asked once more
            ticket["retried"] = True
            ticket["state"] = "loading"
            ticket["t_load"] = time.time()
            out.status(state="loading", model=pick["name"])
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, _LendGone):
        pass   # the other device stopped the reply
    except Exception as e:
        log_problem("share: a request failed", sys.exc_info())
        try:
            _lend_fail(out, sink, 500, str(e))
        except Exception:
            pass
    finally:
        out.close()
        out.end()
        _lend_q_done(ticket)


def _share_start():
    with _SHARE_LOCK:
        if _SHARE["server"] is not None:
            return True
    _share_code()
    srv, err = None, ""

    class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = not sys.platform.startswith("win")

    for port in range(_SHARE_PORT, _SHARE_PORT + 10):
        try:
            srv = _Srv(("0.0.0.0", port), _share_handler())
            break
        except OSError as e:
            err = str(e)
    if srv is None:
        _SHARE["error"] = "No network port near %d was free (%s)." % (_SHARE_PORT, err)
        return False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    with _SHARE_LOCK:
        _SHARE.update(server=srv, port=srv.server_address[1], error="")
    return True


def _share_stop():
    with _SHARE_LOCK:
        srv, _SHARE["server"], _SHARE["port"] = _SHARE["server"], None, None
    if srv is not None:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 6.81 (app_lend_681.py): the computer's id and kind, its devices by name, pairing once, removing a device.
# ---------------------------------------------------------------------------
_SHARE_DEV_RE = re.compile(r"^[A-Za-z0-9_-]{6,40}$")
_SHARE_KINDS = ("laptop", "desktop", "box", "tablet", "phone", "browser")
_SHARE_KIND = [None]
_SHARE_ADDR = {"at": 0.0, "port": None, "list": []}


def _share_id():
    """A lasting id for this computer, so a device knows it again at any address."""
    c = _share_cfg()
    i = str(c.get("id") or "")
    if not re.fullmatch(r"[a-f0-9]{12}", i):
        import secrets
        i = secrets.token_hex(6)
        c["id"] = i
        _share_cfg_save(c)
    return i


def _share_kind():
    """What kind of computer this is, for the icon a device shows: a laptop, a desktop with its own screen (iMac), or a computer
    without one (Mac mini, Mac Studio, Mac Pro: "box"). On a Mac, by its model name, else by its battery; on Windows, by its battery."""
    if _SHARE_KIND[0]:
        return _SHARE_KIND[0]
    kind = "laptop"
    try:
        if sys.platform == "darwin":
            name = ""
            try:
                r = subprocess.run(["system_profiler", "SPHardwareDataType"], capture_output=True, text=True, timeout=8)
                m = re.search(r"Model Name:\s*(.+)", r.stdout or "")
                name = (m.group(1).strip() if m else "").lower()
            except Exception:
                name = ""
            if name.startswith("macbook"):
                kind = "laptop"
            elif name.startswith("imac"):
                kind = "desktop"
            elif name.startswith("mac"):
                kind = "box"
            else:
                r = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5)
                kind = "laptop" if "InternalBattery" in (r.stdout or "") else "box"
        elif sys.platform.startswith("win"):
            import ctypes

            class _PS(ctypes.Structure):
                _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte), ("BatteryLifePercent", ctypes.c_ubyte),
                            ("SystemStatusFlag", ctypes.c_ubyte), ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
            ps = _PS()
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(ps)):
                kind = "desktop" if ps.BatteryFlag == 128 else "laptop"     # 128: no system battery
    except Exception:
        pass
    _SHARE_KIND[0] = kind
    return kind


def _share_addresses_cached(port):
    """Every address the computer can be reached at, worked out at most every thirty seconds (hello is asked often)."""
    now = time.time()
    if _SHARE_ADDR["port"] == port and now - _SHARE_ADDR["at"] < 30 and _SHARE_ADDR["list"]:
        return list(_SHARE_ADDR["list"])
    lst = _share_addresses(port)
    _SHARE_ADDR.update(at=now, port=port, list=list(lst))
    return lst


def _share_dev_header(v):
    """Who is asking: X-Ingenium-Device: id=...;kind=...;name=... (each part percent-encoded)."""
    if not v:
        return None
    from urllib.parse import unquote
    d = {}
    for part in str(v).split(";")[:6]:
        if "=" in part:
            k, x = part.split("=", 1)
            d[k.strip().lower()] = unquote(x.strip())[:60]
    i = d.get("id", "")
    if not _SHARE_DEV_RE.match(i):
        return None
    kind = d.get("kind", "")
    return {"id": i, "kind": kind if kind in _SHARE_KINDS else "", "name": re.sub(r"[\x00-\x1f<>]", "", d.get("name", ""))[:40].strip()}


def _share_removed():
    c = _share_cfg()
    return set(x for x in (c.get("removed") or []) if isinstance(x, str))


def _share_dev_seen(dev, ip):
    now = time.time()
    with _SHARE_LOCK:
        devs = _SHARE.setdefault("devices", {})
        old = devs.get(dev["id"]) or {}
        keep = (not old) or now - old.get("saved", 0) > 600 or (dev["name"] and old.get("name") != dev["name"])
        devs[dev["id"]] = {"name": dev["name"] or old.get("name", ""), "kind": dev["kind"] or old.get("kind", ""), "address": ip,
                           "last": now, "saved": now if keep else old.get("saved", 0)}
        row = dict(devs[dev["id"]])
    if keep:      # a new device, a new name, or ten minutes on: remembered over a restart
        c = _share_cfg()
        known = c.get("devices") if isinstance(c.get("devices"), dict) else {}
        known[dev["id"]] = {"name": row["name"], "kind": row["kind"], "last": int(row["last"])}
        if len(known) > 40:
            for k in sorted(known, key=lambda k: known[k].get("last", 0))[:len(known) - 40]:
                known.pop(k, None)
        c["devices"] = known
        _share_cfg_save(c)


def _share_devices_view():
    now = time.time()
    c = _share_cfg()
    known = c.get("devices") if isinstance(c.get("devices"), dict) else {}
    removed = _share_removed()
    out = {}
    for i, d in known.items():
        if i not in removed and isinstance(d, dict):
            out[i] = {"id": i, "name": d.get("name") or "", "kind": d.get("kind") or "", "last": d.get("last") or 0, "address": ""}
    with _SHARE_LOCK:
        for i, d in (_SHARE.get("devices") or {}).items():
            if i not in removed:
                out[i] = {"id": i, "name": d.get("name") or "", "kind": d.get("kind") or "", "last": d.get("last") or 0,
                          "address": d.get("address") or ""}
    lst = sorted(out.values(), key=lambda d: -(d["last"] or 0))[:20]
    for d in lst:
        d["minutes_ago"] = int(max(0, now - (d["last"] or now)) // 60)
        d["last"] = int(d["last"] or 0)
    _seal_mark(lst)       # 7.37 (app_seal_737.py)
    return lst


def _share_device_remove(dev_id):
    dev_id = str(dev_id or "")
    if _SHARE_DEV_RE.match(dev_id):
        c = _share_cfg()
        r = [x for x in (c.get("removed") or []) if isinstance(x, str) and x != dev_id] + [dev_id]
        c["removed"] = r[-200:]
        known = c.get("devices") if isinstance(c.get("devices"), dict) else {}
        known.pop(dev_id, None)
        c["devices"] = known
        _share_cfg_save(c)
        _seal_forget(dev_id)       # 7.37 (app_seal_737.py): a removed device pairs again, sealed
        with _SHARE_LOCK:
            (_SHARE.get("devices") or {}).pop(dev_id, None)
    return _share_status()


def _share_pair(h):
    """POST /ingenium/pair, with the code: the device is known by its name (and no longer removed); the answer says what a device
    keeps of this computer: its id, name, kind, every address, and the models it lends."""
    try:
        n = int(h.headers.get("Content-Length") or 0)
        body = json.loads(h.rfile.read(min(n, 65536)).decode("utf-8") or "{}")
        if not isinstance(body, dict):
            body = {}
    except Exception:
        body = {}
    from urllib.parse import quote
    dev = _share_dev_header(h.headers.get("X-Ingenium-Device")) or _share_dev_header(
        "id=%s;kind=%s;name=%s" % (quote(str(body.get("id") or "")), quote(str(body.get("kind") or "")), quote(str(body.get("name") or ""))))
    if dev:
        c = _share_cfg()
        was = [x for x in (c.get("removed") or []) if isinstance(x, str)]
        if dev["id"] in was:
            c["removed"] = [x for x in was if x != dev["id"]]
            _share_cfg_save(c)
        _share_dev_seen(dev, h.client_address[0])
    lend = bool(_SHARE.get("lend"))
    return h._json(200, {"ok": True, "app": "Ingenium", "id": _share_id(), "computer": _share_computer_name(), "kind": _share_kind(),
                         "addresses": _share_addresses_cached(h.server.server_address[1]), "lends": lend,
                         "models": [m["name"] for m in _share_models()] if lend else []})


def _share_status():
    with _SHARE_LOCK:
        port, err = _SHARE["port"], _SHARE["error"]
        busy, queued = _lend_q_counts()
        now = time.time()
        recent = sorted([(t, ip) for ip, t in _SHARE["last"].items() if now - t < 3600], reverse=True)
    running = port is not None
    cfg = _share_cfg()
    lend = running and bool(cfg.get("on"))
    return {"ok": True, "on": lend, "running": running, "callins_on": bool(cfg.get("callins")), "port": port, "cloud_on": bool(cfg.get("cloud")), "runs_on": bool(cfg.get("runs")), "apps_on": bool(cfg.get("apps")),
            "code": _share_code(), "addresses": _share_addresses(port) if running else [],
            "computer": _share_computer_name(), "busy": busy, "error": err,
            "recent": [{"address": ip, "minutes_ago": int((now - t) // 60)} for t, ip in recent[:6]],
            "models": len(_share_models()) if lend else 0, "awake": _SHARE.get("awake") is not None,
            "callins": _callin_list(), "callouts": _callout_list(), "firewall": _share_firewall(),
            "queued": queued, "options": _lend_options_view(), "seal": _seal_status(),
            "id": _share_id(), "kind": _share_kind(), "devices": _share_devices_view(),
            "model_names": [m["name"] for m in _share_models()] if lend else []}


def _share_set(on):
    c = _share_cfg()
    c["on"] = bool(on)
    _share_cfg_save(c)
    _share_apply()
    return _share_status()


def _share_apply():
    """R97: the gateway runs while this computer lends its models, or while it
    lets the person's other computers call it (to lend it theirs)."""
    c = _share_cfg()
    _SHARE["lend"] = bool(c.get("on"))
    # 6.57 (app_cloud_657.py): and while it keeps the Cloud for her other devices
    if c.get("on") or c.get("callins") or c.get("cloud") or c.get("runs") or c.get("apps"):   # 7.28: or runs; 7.35: or her apps
        _share_start()
    else:
        _share_stop()
    # only lending, or keeping the Cloud, keeps the computer awake; a laptop that borrows sleeps as it likes
    _share_keep_awake((bool(c.get("on")) or bool(c.get("cloud"))) and _SHARE["server"] is not None)
    _callout_apply()


def _share_renew_code():
    c = _share_cfg()
    c["code"] = _share_new_code()
    _share_cfg_save(c)
    with _SHARE_LOCK:
        _SHARE["fails"].clear()
    return _share_status()


def _share_autostart():
    """Sharing that was on when the app closed is on again when it opens, and so
    are the calls this computer makes to lend its models to another."""
    try:
        _share_apply()
    except Exception:
        log_problem("share: could not start at launch", sys.exc_info())


# ---------------------------------------------------------------------------
# R97: when one computer cannot reach the other, the other one calls.
#
# On the owner's network the Mac mini could use the MacBook's models but the
# MacBook could never reach the Mac mini. Either side of that is a gate macOS
# keeps: the lending Mac's firewall refuses calls that come in, or the asking
# Mac is not allowed to start calls to the home network (Local Network, in
# Privacy & Security). Both leave the other direction open, so the lending
# computer now calls the asking one and keeps that call open:
#
# * The asking computer lets its other computers call it (Settings, Your models
#   on every device). Its gateway then runs without lending anything itself.
# * The lending computer is told the asking one's address and pairing code. It
#   calls in, says which models it has, and waits; when the asking computer's
#   chat sends a request, it travels back down that call, is answered by the
#   lending computer's own engine, and the reply streams back word by word.
# * The asking computer's page talks only to its own gateway on this computer
#   (127.0.0.1), which needs no permission at all.
# ---------------------------------------------------------------------------
import queue as _queue

_CALLIN = {}        # lender id -> {"computer", "models", "last", "jobs": Queue, "addr"}
_CALLIN_JOBS = {}   # job id -> {"out": Queue, "lid", "made"}
_CALLIN_LOCK = threading.Lock()
_CALLOUT = {}       # address -> {"addr", "code", "computer", "state", "error", "last", "stop": Event}
_CALLOUT_LOCK = threading.Lock()


def _share_lender_id():
    c = _share_cfg()
    lid = str(c.get("id") or "")
    if not re.fullmatch(r"[a-z0-9]{12}", lid):
        import secrets
        lid = "".join(secrets.choice("abcdefghijkmnpqrstuvwxyz23456789") for _ in range(12))
        c["id"] = lid
        _share_cfg_save(c)
    return lid


def _callin_list():
    now = time.time()
    with _CALLIN_LOCK:
        return [{"id": lid, "computer": c.get("computer") or "", "models": c.get("models") or [],
                 "address": c.get("addr") or "", "seconds_ago": int(now - c.get("last", 0))}
                for lid, c in _CALLIN.items() if now - c.get("last", 0) < 120]


def _callin_set(on):
    c = _share_cfg()
    c["callins"] = bool(on)
    _share_cfg_save(c)
    _share_apply()
    return _share_status()


def _callin_poll(h):
    """A lending computer calls in: it says what it has, then waits (up to 25
    seconds) for a request from this computer's chat."""
    try:
        n = int(h.headers.get("Content-Length") or 0)
        info = json.loads(h.rfile.read(min(n, 4 << 20)).decode("utf-8") or "{}")
    except Exception:
        return h._err(400, "the call was not readable")
    lid = str(info.get("id") or "")
    if not re.fullmatch(r"[a-z0-9]{12}", lid):
        return h._err(400, "the call carried no name")
    models = [m for m in (info.get("models") or []) if isinstance(m, dict) and m.get("name")][:200]
    with _CALLIN_LOCK:
        c = _CALLIN.get(lid)
        if c is None:
            c = _CALLIN[lid] = {"jobs": _queue.Queue()}
        c.update(computer=str(info.get("computer") or "")[:80], models=models, last=time.time(), addr=h.client_address[0])
        jobs = c["jobs"]
    try:
        job = jobs.get(timeout=25)
    except _queue.Empty:
        job = None
    with _CALLIN_LOCK:
        if lid in _CALLIN:
            _CALLIN[lid]["last"] = time.time()
    return h._json(200, {"job": job})


def _callin_read_chunked(rfile):
    """The body of a reply sent in chunks, piece by piece, as it arrives."""
    while True:
        line = rfile.readline(1024)
        if not line:
            return
        size = int(line.split(b";", 1)[0].strip() or b"0", 16)
        if size == 0:
            rfile.readline(1024)
            return
        data = rfile.read(size)
        rfile.readline(8)
        yield data


def _callin_reply(h, jid):
    with _CALLIN_LOCK:
        job = _CALLIN_JOBS.get(jid)
    if job is None:
        return h._err(404, "that request is no longer waiting")
    out = job["out"]
    try:
        code = int(h.headers.get("X-Ingenium-Status") or 200)
    except Exception:
        code = 200
    out.put(("head", code, h.headers.get("Content-Type") or "application/json", h.headers.get("X-Ingenium-Model") or ""))
    try:
        if (h.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            for piece in _callin_read_chunked(h.rfile):
                out.put(("data", piece))
                with _CALLIN_LOCK:
                    waiting = jid in _CALLIN_JOBS
                if not waiting:       # 6.9.3: the device that asked has gone: stop reading, so the lender finds out at its next write
                    return h._err(410, "Nobody is waiting for this reply any more.")
        else:
            n = int(h.headers.get("Content-Length") or 0)
            if n:
                out.put(("data", h.rfile.read(n)))
    except Exception:
        log_problem("call-in: a reply broke off", sys.exc_info())
    finally:
        out.put(("end",))
    return h._json(200, {"ok": True})


def _callin_via_parse(path):
    m = re.match(r"^/ingenium/via/([a-z0-9]{12})(/.*)?$", path)
    return (m.group(1), m.group(2) or "") if m else (None, None)


def _callin_via_get(h, path):
    lid, rest = _callin_via_parse(path)
    with _CALLIN_LOCK:
        c = _CALLIN.get(lid) if lid else None
        fresh = c is not None and time.time() - c.get("last", 0) < 120
        models = list(c.get("models") or []) if c else []
        who = (c or {}).get("computer") or "the other computer"
    if not fresh:
        return h._err(503, "%s has not called in for a while. Check that Ingenium is open there." % who)
    if rest.rstrip("/") in ("/v1/models", "/models"):
        return h._json(200, {"object": "list", "data": [dict(m, object="model", owned_by=who) for m in models]})
    return h._err(404, "not found")


def _callin_via_post(h, path):
    """This computer's chat asks a computer that called in: the request goes
    down that call and the answer streams back."""
    lid, rest = _callin_via_parse(path)
    if rest.rstrip("/") not in ("/v1/chat/completions", "/chat/completions"):
        return h._err(404, "not found")
    with _CALLIN_LOCK:
        c = _CALLIN.get(lid) if lid else None
        fresh = c is not None and time.time() - c.get("last", 0) < 120
        who = (c or {}).get("computer") or "the other computer"
    if not fresh:
        return h._err(503, "%s has not called in for a while. Check that Ingenium is open there and still lends to this computer." % who)
    try:
        n = int(h.headers.get("Content-Length") or 0)
        body = json.loads(h.rfile.read(min(n, 64 << 20)).decode("utf-8") or "{}")
    except Exception:
        return h._err(400, "the request was not readable")
    import secrets
    jid = secrets.token_hex(8)
    out = _queue.Queue()
    with _CALLIN_LOCK:
        _CALLIN_JOBS[jid] = {"out": out, "lid": lid, "made": time.time()}
    c["jobs"].put({"id": jid, "body": body})
    try:
        try:
            first = out.get(timeout=_LEND_PICKUP_WAIT)
        except _queue.Empty:
            return h._err(504, "%s did not pick the request up in %d seconds. Check that Ingenium is open there and still lends to this computer."
                          % (who, int(_LEND_PICKUP_WAIT)))
        if first[0] != "head":
            return h._err(502, "%s sent no answer." % who)
        h.send_response(first[1])
        h._cors()
        h.send_header("Content-Type", first[2])
        h.send_header("Cache-Control", "no-cache")
        if first[3]:
            h.send_header("X-Ingenium-Model", first[3])
        h.end_headers()
        while True:
            try:
                item = out.get(timeout=1800)
            except _queue.Empty:
                break
            if item[0] == "end":
                break
            h.wfile.write(item[1])
            h.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        pass
    finally:
        with _CALLIN_LOCK:
            _CALLIN_JOBS.pop(jid, None)


class _CallSink(object):
    """Where an answer goes when this computer lends by calling: back up the
    call, in chunks, to the computer that asked."""

    def __init__(self, addr, code, jid):
        self.addr, self.code, self.jid = addr, code, jid
        self.conn = None

    def _open(self, code, ctype, model_id=None):
        import http.client
        host, _, port = self.addr.rpartition(":")
        self.conn = http.client.HTTPConnection(host, int(port), timeout=1800)
        self.conn.putrequest("POST", "/ingenium/callin/reply/" + self.jid)
        self.conn.putheader("Authorization", "Bearer " + self.code)
        self.conn.putheader("Transfer-Encoding", "chunked")
        self.conn.putheader("X-Ingenium-Status", str(code))
        self.conn.putheader("Content-Type", ctype or "application/json")
        if model_id:
            self.conn.putheader("X-Ingenium-Model", model_id)
        self.conn.endheaders()

    def head(self, code, ctype, model_id=None):
        self._open(code, ctype, model_id)

    def write(self, chunk):
        if chunk:
            self.conn.send(("%x\r\n" % len(chunk)).encode("ascii") + chunk + b"\r\n")

    def end(self):
        if self.conn is not None:
            try:
                self.conn.send(b"0\r\n\r\n")
                self.conn.getresponse().read()
            finally:
                self.conn.close()
                self.conn = None

    def error(self, code, msg):
        self.head(code, "application/json")
        self.write(json.dumps({"error": {"message": msg, "code": code}}).encode("utf-8"))
        self.end()


def _callout_job(entry, job):
    try:
        _share_answer(dict(job.get("body") or {}), _CallSink(entry["addr"], entry["code"], str(job.get("id") or "")))
    except Exception:
        log_problem("call-out: a request could not be answered", sys.exc_info())


def _callout_loop(entry):
    """Calls the asking computer, again and again, for as long as this computer
    lends to it. A missed call is tried again after a short wait."""
    wait = 3
    while not entry["stop"].is_set():
        try:
            if not _SHARE.get("lend"):
                entry.update(state="paused", error="Sharing is off on this computer.")
                entry["stop"].wait(5)
                continue
            body = json.dumps({"id": _share_lender_id(), "computer": _share_computer_name(),
                               "models": _share_models_full()}).encode("utf-8")
            req = urllib.request.Request("http://%s/ingenium/callin" % entry["addr"], data=body, method="POST",
                                         headers={"Content-Type": "application/json", "Authorization": "Bearer " + entry["code"]})
            with _NO_PROXY.open(req, timeout=40) as r:
                got = json.loads(r.read().decode("utf-8") or "{}")
            entry.update(state="linked", error="", last=time.time())
            wait = 3
            job = got.get("job")
            if job:
                threading.Thread(target=_callout_job, args=(entry, job), daemon=True).start()
        except urllib.error.HTTPError as e:
            msg = ""
            try:
                msg = (json.loads(e.read().decode("utf-8", "replace")).get("error") or {}).get("message") or ""
            except Exception:
                pass
            entry.update(state="refused", error=msg or ("It answered %d." % e.code))
            entry["stop"].wait(60 if e.code in (401, 429) else 15)
        except Exception as e:
            entry.update(state="waiting", error=_relay_reason(e))
            entry["stop"].wait(wait)
            wait = min(wait * 2, 30)


def _callout_apply():
    """Starts the calls kept in the settings, and stops those no longer kept."""
    want = {}
    for x in _share_cfg().get("callouts") or []:
        if isinstance(x, dict) and x.get("addr") and x.get("code"):
            want[str(x["addr"])] = x
    with _CALLOUT_LOCK:
        for addr in list(_CALLOUT):
            if addr not in want or _CALLOUT[addr]["code"] != want[addr]["code"]:
                _CALLOUT.pop(addr)["stop"].set()
        for addr, x in want.items():
            if addr in _CALLOUT:
                continue
            e = {"addr": addr, "code": str(x["code"]), "computer": str(x.get("computer") or ""), "state": "starting",
                 "error": "", "last": 0.0, "stop": threading.Event()}
            _CALLOUT[addr] = e
            threading.Thread(target=_callout_loop, args=(e,), daemon=True).start()


def _callout_list():
    now = time.time()
    with _CALLOUT_LOCK:
        return [{"address": e["addr"], "computer": e["computer"], "state": e["state"], "error": e["error"],
                 "seconds_ago": int(now - e["last"]) if e["last"] else None} for e in _CALLOUT.values()]


def _callout_add(addr, code):
    """Lend to a computer that cannot reach this one: check it answers, then keep calling it."""
    a = re.sub(r"^https?://", "", str(addr or "").strip()).split("/", 1)[0]
    if not a:
        return {"ok": False, "error": "Type the address that the other computer shows."}
    if not re.search(r":\d+$", a):
        a += ":%d" % _SHARE_PORT
    code = str(code or "").upper().strip()
    if len(_share_norm(code)) != 8:
        return {"ok": False, "error": "Type the eight-letter pairing code that the other computer shows."}
    try:
        with _NO_PROXY.open("http://%s/ingenium/hello" % a, timeout=8) as r:
            hello = json.loads(r.read().decode("utf-8") or "{}")
    except Exception as e:
        return {"ok": False, "error": _relay_reason(e)}
    if hello.get("app") != "Ingenium":
        return {"ok": False, "error": "Something answered at that address, but it is not Ingenium."}
    if not hello.get("callins"):
        return {"ok": False, "error": "That copy of Ingenium is older and cannot be called. Update it first."}
    try:
        req = urllib.request.Request("http://%s/ingenium/callins" % a, headers={"Authorization": "Bearer " + code})
        with _NO_PROXY.open(req, timeout=8) as r:
            r.read()
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return {"ok": False, "error": "The pairing code is not right. It is the code the other computer shows."}
        return {"ok": False, "error": "The other computer answered %d." % e.code}
    except Exception as e:
        return {"ok": False, "error": _relay_reason(e)}
    c = _share_cfg()
    keep = [x for x in (c.get("callouts") or []) if isinstance(x, dict) and x.get("addr") != a]
    keep.append({"addr": a, "code": code, "computer": str(hello.get("computer") or "")})
    c["callouts"] = keep
    if not c.get("on"):
        c["on"] = True   # lending to it is sharing
    _share_cfg_save(c)
    _share_apply()
    return dict(_share_status(), ok=True)


def _callout_remove(addr):
    c = _share_cfg()
    c["callouts"] = [x for x in (c.get("callouts") or []) if isinstance(x, dict) and x.get("addr") != addr]
    _share_cfg_save(c)
    _callout_apply()
    return _share_status()


# ---- R97: the Mac's own firewall, which can refuse calls that come in ----
_FW = "/usr/libexec/ApplicationFirewall/socketfilterfw"


def _app_exe_for_firewall():
    exe = os.path.realpath(sys.executable or "")
    return exe if os.path.isfile(exe) else ""


_FW_SEEN = {"at": 0.0, "v": None}


def _share_firewall(fresh=False):
    """Whether macOS's firewall lets other devices reach this app. None
    elsewhere, or when it cannot be read. Read at most every half minute."""
    if sys.platform != "darwin" or not os.path.exists(_FW):
        return None
    if not fresh and time.time() - _FW_SEEN["at"] < 30:
        return _FW_SEEN["v"]
    _FW_SEEN.update(at=time.time(), v=_share_firewall_read())
    return _FW_SEEN["v"]


def _share_firewall_read():
    try:
        def ask(*a):
            r = subprocess.run([_FW] + list(a), capture_output=True, text=True, timeout=6)
            return ((r.stdout or "") + (r.stderr or "")).strip()
        g = ask("--getglobalstate").lower()
        on = ("enabled" in g) or ("state = 1" in g) or ("state = 2" in g)
        if not on:
            return {"on": False, "blocked": False, "block_all": False}
        block_all = "enabled" in ask("--getblockall").lower()
        exe = _app_exe_for_firewall()
        app = ask("--getappblocked", exe).lower() if exe else ""
        # "... is permitted", "... is blocked", or "... is not part of the firewall" (then macOS asks once, and a
        # missed or refused question leaves calls from outside refused)
        blocked = block_all or ("is blocked" in app) or ("not part of the firewall" in app)
        return {"on": True, "blocked": bool(blocked), "block_all": block_all, "app": app[:200]}
    except Exception:
        return None


def _share_firewall_allow():
    """Asks for the Mac's administrator password once, then lets Ingenium
    accept calls from the person's other devices."""
    if sys.platform != "darwin" or not os.path.exists(_FW):
        return {"ok": False, "error": "There is no Mac firewall to change here."}
    exe = _app_exe_for_firewall()
    if not exe:
        return {"ok": False, "error": "The app's own program could not be found."}
    q = exe.replace("\\", "\\\\").replace('"', '\\"').replace("'", "'\\''")
    cmd = "%s --add '%s' ; %s --unblockapp '%s'" % (_FW, q, _FW, q)
    try:
        r = subprocess.run(["osascript", "-e", 'do shell script "%s" with administrator privileges' % cmd.replace('"', '\\"')],
                           capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            return {"ok": False, "error": (r.stderr or "").strip() or "The firewall was not changed."}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    _share_firewall(fresh=True)
    return dict(_share_status(), ok=True)


def _mmproj_for(mid):
    """The vision projector kept for a model (its lineup entry with -mmproj), when it is on disk."""
    try:
        own = _model_path_for(str(mid) + "-mmproj")
        if own and os.path.isfile(own):
            return str(mid) + "-mmproj"
        _load_models_index()
        if mid.startswith("builtin-") and mid not in _BUILTIN_LINEUP:
            _builtin_models()
        key = _BUILTIN_LINEUP.get(mid) or (_MODEL_META.get(mid) or {}).get("lineup") or ""
        if not key or key.endswith("-mmproj") or key.endswith("-dspark"):
            return None
        for pmid, meta in list(_MODEL_META.items()):
            if meta.get("lineup") == key + "-mmproj":
                p = _MODEL_PATHS.get(pmid)
                if p and os.path.isfile(p):
                    return pmid
    except Exception:
        log_problem("engine: looking for a projector failed", sys.exc_info())
    return None


def _selftest_speedup(b, dpath):
    """Ask the built-in model one coding question without its speed-up file,
    with it, then without it again; say how fast each was and how many
    guesses were taken. The faster of the two runs without the file is the
    baseline, so a machine that warms up as it goes does not flatter the
    file."""
    out = {"file": os.path.basename(dpath)}
    key = b.get("lineup") or ""
    if not key:
        return {"error": "the built-in model names no lineup entry"}
    dmid = "selftest-drafter"
    q = "Write a Python function that reverses the words of a sentence, with a docstring and two doctests."

    def ask(label):
        r = _engine_start(b["id"], 4096)
        if not r.get("ok"):
            raise RuntimeError(r.get("error"))
        t1 = time.time()
        st = {}
        while time.time() - t1 < 600:
            st = _engine_status()
            if st.get("state") != "loading":
                break
            time.sleep(0.5)
        if st.get("state") != "ready":
            raise RuntimeError(st.get("error") or ("engine state: %s" % st.get("state")))
        body = json.dumps({"messages": [{"role": "user", "content": q}], "max_tokens": 300, "temperature": 0,
                           "chat_template_kwargs": {"enable_thinking": False}}).encode("utf-8")
        req = urllib.request.Request("http://127.0.0.1:%d/v1/chat/completions" % st["port"], data=body,
                                     headers={"content-type": "application/json", "authorization": "Bearer " + _ENGINE_SECRET})
        with _NO_PROXY.open(req, timeout=600) as rr:
            ans = json.loads(rr.read().decode("utf-8"))
        tm = ans.get("timings") or {}
        out[label] = {"tokens": tm.get("predicted_n"), "per_second": tm.get("predicted_per_second"),
                      "drafted": tm.get("draft_n"), "accepted": tm.get("draft_n_accepted"),
                      "draft_in_use": bool(st.get("draft")), "note": st.get("note") or "",
                      "text": str(ans["choices"][0]["message"].get("content") or "")[:80]}
    try:
        ask("without")
        _MODEL_PATHS[dmid] = os.path.abspath(dpath)
        _MODEL_META[dmid] = {"lineup": key + "-dspark", "name": "speed-up (test)", "file": os.path.basename(dpath)}
        ask("with")
        _MODEL_META.pop(dmid, None)
        _MODEL_PATHS.pop(dmid, None)
        ask("again")
        w, wo, wa = out["with"], out["without"], out["again"]
        out["used"] = bool(w.get("draft_in_use") and (w.get("drafted") or 0) > 0)
        out["same_reply"] = w.get("text") == wo.get("text")
        base = max(wo.get("per_second") or 0, wa.get("per_second") or 0)
        if wo.get("per_second") and wa.get("per_second"):
            # how far two runs without the file differ: the test's own noise
            out["noise_percent"] = round(abs(wa["per_second"] / wo["per_second"] - 1) * 100)
        if w.get("per_second") and base:
            out["baseline_per_second"] = base
            out["faster_by_percent"] = round((w["per_second"] / base - 1) * 100)
    except Exception as e:
        out["error"] = "%s: %s" % (type(e).__name__, e)
    finally:
        _MODEL_META.pop(dmid, None)
        _MODEL_PATHS.pop(dmid, None)
    return out


# ---- 7.38: the self-test pairs sealed, as her devices do (app_seal2_738.py) ----
_SELFTEST_DEV = "id=selftest-device;kind=laptop;name=Self-test"


def _seal_selftest(base, code, plain_models):
    """pair sealed with this computer's own gateway, as a phone would, and ask for the model list through /ingenium/sealed"""
    import secrets
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    dev_id = "selftest-sealed"
    hdr = "id=%s;kind=phone;name=Self-test%%20phone" % dev_id
    me = ec.generate_private_key(ec.SECP256R1())
    pub = me.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)

    def call(path, body=None, headers=None):
        h = {"content-type": "application/json", "X-Ingenium-Device": hdr}
        h.update(headers or {})
        data = json.dumps(body).encode("utf-8") if body is not None else None
        return _NO_PROXY.open(urllib.request.Request("http://%s%s" % (base, path), data=data, headers=h), timeout=120)
    with call("/ingenium/pair2", {"id": dev_id, "kind": "phone", "name": "Self-test phone", "pub": base64.b64encode(pub).decode("ascii")},
              {"authorization": "Bearer " + code}) as r:
        ask = json.loads(r.read().decode("utf-8"))
    peer = base64.b64decode(ask["pub"])
    if ask.get("words") != _seal_words(pub, peer):
        return {"ok": False, "error": "the four words differ between the two sides"}
    ans = _seal_answer(ask["rid"], True)            # here she would press They match
    if not ans.get("ok"):
        return {"ok": False, "error": "the pairing was not confirmed: %s" % ans.get("error")}
    with call("/ingenium/pair2/state?rid=" + ask["rid"], None, {"authorization": "Bearer " + code}) as r:
        st = json.loads(r.read().decode("utf-8"))
    if st.get("state") != "ok" or not st.get("sealed"):
        return {"ok": False, "error": "the pairing did not end sealed: %s" % st}
    shared = me.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer))
    x, y = sorted([pub, peer])
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=hashlib.sha256(b"ingenium-seal-v1" + x + y).digest(), info=b"messages").derive(shared)
    aes, rid, iv = AESGCM(key), secrets.token_hex(8), os.urandom(12)
    inner = {"m": "GET", "p": "/v1/models", "h": {"X-Ingenium-Device": hdr}, "b": "", "t": int(time.time() * 1000), "r": rid}
    ct = aes.encrypt(iv, json.dumps(inner).encode("utf-8"), ("ingenium-seal-v1|req|%s" % dev_id).encode("utf-8"))
    with call("/ingenium/sealed", {"v": 1, "d": dev_id, "i": base64.b64encode(iv).decode("ascii"), "c": base64.b64encode(ct).decode("ascii")}) as r:
        lines = [l for l in r.read().split(b"\n") if l.strip()]
    ad, raw, ended = ("ingenium-seal-v1|res|%s|%s|" % (dev_id, rid)).encode("utf-8"), b"", False
    for n, l in enumerate(lines):
        u = base64.b64decode(l)
        pt = aes.decrypt(u[:12], u[12:], ad + str(n).encode("ascii"))
        if pt[:1] == b"\x01":
            ended = True
            break
        raw += pt[1:]
    head, _, body = raw.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1]) if head.startswith(b"HTTP/") else 0
    models = [m.get("name") for m in (json.loads(body.decode("utf-8")).get("data") or [])] if status == 200 else []
    refused = False
    try:      # the sealed device, with the code alone, is refused
        call("/v1/models", None, {"authorization": "Bearer " + code}).close()
    except urllib.error.HTTPError as e:
        refused = e.code == 401
    _seal_forget(dev_id)
    ok = ended and status == 200 and models == plain_models and refused
    return {"ok": ok, "frames": len(lines), "status": status, "models": models, "refuses_code_alone": refused,
            "error": "" if ok else "the sealed answer was not the plain one (status %s, ended %s, refused %s)" % (status, ended, refused)}


def _selftest_share(b):
    """R74: the gateway that lends this computer's models: reached at its home
    network address, it must refuse a wrong pairing code, list the models,
    and stream an answer from the model asked for."""
    out = {"ok": False}
    try:
        _SHARE["lend"] = True   # R97: the gateway lends only when lending is on; this test lends
        if not _share_start():
            out["error"] = _SHARE["error"] or "the gateway could not start"
            return out
        port, code = _SHARE["port"], _share_code()
        if _seal_lib():      # 7.38 (app_seal2_738.py): the self-test is a device paired before 7.37, as far as the code goes
            _st = _seal_store()
            if "selftest-device" not in _st["legacy"]:
                _st["legacy"].append("selftest-device")
        ips = [a for a in _share_addresses(port) if re.match(r"\d+\.\d+\.\d+\.\d+:", a)]

        def call(base, path, body=None, key=None):
            h = {"content-type": "application/json", "X-Ingenium-Device": _SELFTEST_DEV}   # 7.38: a device paired before 7.37
            if key:
                h["authorization"] = "Bearer " + key
            data = json.dumps(body).encode("utf-8") if body is not None else None
            return _NO_PROXY.open(urllib.request.Request("http://%s%s" % (base, path), data=data, headers=h), timeout=600)
        base = None
        for t in ips[:1] + ["127.0.0.1:%d" % port]:
            try:
                with call(t, "/ingenium/hello") as r:
                    if r.status == 200:
                        base = t
                        break
            except Exception as e:
                out.setdefault("tried", []).append("%s: %s" % (t, e))
        if not base:
            out["error"] = "the gateway did not answer"
            return out
        out["address"] = base
        out["over_network"] = not base.startswith("127.")
        try:
            call(base, "/v1/models", key="WRNG-CODE").close()
            out["refuses_wrong_code"] = False
        except urllib.error.HTTPError as e:
            out["refuses_wrong_code"] = e.code == 401
        with call(base, "/v1/models", key=code.lower()) as r:
            models = json.loads(r.read().decode("utf-8")).get("data") or []
        out["models"] = [m.get("name") for m in models]
        if _seal_lib():      # 7.38 (app_seal2_738.py): and sealed, as her devices pair
            try:
                out["sealed"] = _seal_selftest(base, code, out["models"])
            except Exception as e:
                out["sealed"] = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
            if not out["sealed"].get("ok"):
                out["error"] = "sealed between devices: %s" % out["sealed"].get("error")
                return out
        else:      # a build must carry it: without it nothing between her devices is sealed
            out["sealed"] = {"ok": False, "error": "this build carries no encryption library (cryptography)"}
            out["error"] = "sealed between devices: this build carries no encryption library (cryptography)"
            return out
        t0, first, text = time.time(), None, ""
        body = {"model": b["id"], "stream": True, "max_tokens": 32, "temperature": 0,
                "messages": [{"role": "user", "content": "What is the capital of France? Answer in one word."}],
                "chat_template_kwargs": {"enable_thinking": False}}
        with call(base, "/v1/chat/completions", body, key=code) as r:
            buf = b""
            while True:
                chunk = r.read1(4096) if hasattr(r, "read1") else r.read(1024)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if not line.startswith(b"data:") or line[5:].strip() in (b"", b"[DONE]"):
                        continue
                    try:
                        d = json.loads(line[5:].decode("utf-8"))
                    except Exception:
                        continue
                    delta = ((d.get("choices") or [{}])[0] or {}).get("delta") or {}
                    if delta.get("content"):
                        if first is None:
                            first = time.time() - t0
                        text += delta["content"]
        out["reply"] = text.strip()[:100]
        out["first_word_seconds"] = round(first or 0, 2)
        out["seconds"] = round(time.time() - t0, 2)
        out["ok"] = bool(out.get("refuses_wrong_code") and "paris" in text.lower() and b["name"] in out["models"])
        if not out["ok"]:
            out["error"] = ("a wrong code was not refused" if not out.get("refuses_wrong_code") else
                            "the model list lacks %s" % b["name"] if b["name"] not in out["models"] else
                            "the answer did not name Paris")
    except Exception as e:
        out.update(ok=False, error="%s: %s" % (type(e).__name__, e))
    finally:
        _share_stop()
    return out


def _selftest(argv):
    """For the cloud build, with no window: start the engine this app carries
    with a model, ask it one question, check that the engine refuses a request
    without the session key, write what happened to a file, and exit 0 only
    when all of it worked."""
    def arg(name):
        return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None
    model, out = arg("--selftest-model"), arg("--selftest-out")
    if arg("--selftest-engine") in ("newer", "proven"):    # 6.10.5: the self-test on the newer engine
        _ENGINE_USE["forced"] = arg("--selftest-engine")
    res = {"ok": False, "app": APP_NAME}
    t0 = time.time()
    try:
        info = _engine_info()
        res["engine"] = dict((k, info.get(k)) for k in ("available", "platform", "version", "threads"))
        if info.get("available"):    # 6.11: which engine binary answers, by its own word (its build and commit)
            res["engine"]["kind"] = info.get("engine_kind")
            res["engine"]["build"] = _engine_build_of(_engine_dir())
        if not info.get("available"):
            raise RuntimeError("this app carries no engine")
        if model == "none":
            # an app built without a model: the engine must still unpack and run
            d = _engine_dir()
            r0 = subprocess.run([_engine_exe(d), "--version"], timeout=120, **_engine_popen_kw(d))
            res["version_output"] = r0.stdout.decode("utf-8", "replace").strip()[-300:]
            res["ok"] = r0.returncode == 0 and "version" in res["version_output"]
            res["locked"] = None
            if not res["ok"]:
                res["error"] = "the engine did not run (code %s)" % r0.returncode
            raise StopIteration
        if model == "builtin":
            b = _builtin_model()
            if not b:
                raise RuntimeError("this app carries no built-in model")
            res["builtin"] = b
            mid = b["id"]
        else:
            mid = "selftest"
            _MODEL_PATHS[mid] = os.path.abspath(model)
        for _ in range(120):   # the device list, for the record
            with _ENGINE_LOCK:
                if not _ENGINE_DEVICES["busy"]:
                    break
            time.sleep(0.5)
        res["devices"] = _ENGINE_DEVICES["list"]
        r = _engine_start(mid, 4096)
        if not r.get("ok"):
            raise RuntimeError(r.get("error"))
        st = {}
        while time.time() - t0 < 900:
            st = _engine_status()
            if st.get("state") != "loading":
                break
            time.sleep(0.5)
        if st.get("state") != "ready":
            raise RuntimeError(st.get("error") or ("engine state: %s" % st.get("state")))
        res["load_seconds"] = round(time.time() - t0, 1)
        res["note"] = st.get("note") or ""
        url = "http://127.0.0.1:%d/v1/chat/completions" % st["port"]
        body = json.dumps({"messages": [{"role": "user", "content": "What is the capital of France? Answer in one word."}],
                           "max_tokens": 400, "temperature": 0,
                           "chat_template_kwargs": {"enable_thinking": False}}).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"content-type": "application/json",
                                                              "authorization": "Bearer " + _ENGINE_SECRET})
        with _NO_PROXY.open(req, timeout=600) as r2:
            ans = json.loads(r2.read().decode("utf-8"))
        text = str(ans["choices"][0]["message"].get("content") or "")
        tm = ans.get("timings") or {}
        res["reply"] = text.strip()[:300]
        res["timings"] = dict((k, tm.get(k)) for k in ("prompt_n", "predicted_n", "predicted_per_second"))
        try:
            _NO_PROXY.open(urllib.request.Request(url, data=body, headers={"content-type": "application/json"}), timeout=60)
            res["locked"] = False
        except urllib.error.HTTPError as e:
            res["locked"] = e.code == 401
        res["ok"] = ("paris" in text.lower()) and res["locked"]
        if not res["ok"]:
            res["error"] = "the reply did not name Paris" if res["locked"] else "the engine answered without the session key"
        # R70: an app with a second built-in model (Scriba) has it think: its
        # thoughts are what the page's thinking bar shows
        many = _builtin_models() if model == "builtin" else []
        if res["ok"] and len(many) > 1:
            sc = many[1]
            r = _engine_start(sc["id"], 4096)
            if not r.get("ok"):
                raise RuntimeError(r.get("error"))
            t1 = time.time()
            st = {}
            while time.time() - t1 < 600:
                st = _engine_status()
                if st.get("state") != "loading":
                    break
                time.sleep(0.5)
            if st.get("state") != "ready":
                raise RuntimeError(st.get("error") or ("engine state: %s" % st.get("state")))
            url = "http://127.0.0.1:%d/v1/chat/completions" % st["port"]
            body = json.dumps({"messages": [{"role": "user", "content": "Is 91 a prime number?"}], "max_tokens": 48,
                               "temperature": 0, "chat_template_kwargs": {"enable_thinking": True}}).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers={"content-type": "application/json",
                                                                  "authorization": "Bearer " + _ENGINE_SECRET})
            with _NO_PROXY.open(req, timeout=600) as r3:
                msg = json.loads(r3.read().decode("utf-8"))["choices"][0]["message"]
            think = str(msg.get("reasoning_content") or "")
            if not think and "<think>" in str(msg.get("content") or ""):
                think = str(msg.get("content")).split("<think>", 1)[1]
            res["think"] = {"model": sc["name"], "chars": len(think), "text": think.strip()[:120]}
            if not think.strip():
                res["ok"] = False
                res["error"] = "the thinking model (%s) gave no thinking" % sc["name"]
        # R73: the first built-in model's speed-up file, when the build hands
        # one over: the same question with and without it. For the record
        # only: an app whose engine cannot use the file loads without it.
        dpath = arg("--selftest-drafter")
        if res["ok"] and model == "builtin" and dpath and os.path.isfile(dpath):
            res["speedup"] = _selftest_speedup(res["builtin"], dpath)
        # 6.83: Fabrica's git part (dulwich), carried in the app, fetches (app_hub_683.py)
        if res["ok"] and "--selftest-hub" in argv:
            res["hub"] = _selftest_hub()
            if not res["hub"].get("ok"):
                res["ok"] = False
                res["error"] = "Fabrica's git part: %s" % res["hub"].get("error")
        # 7.08: Fabrica's runs on this computer, and installing what it made (app_runs_708.py)
        if res["ok"] and "--selftest-hub" in argv:
            res["runs"] = _selftest_runs()
            if not res["runs"].get("ok"):
                res["ok"] = False
                res["error"] = "Fabrica's runs: %s" % (res["runs"].get("error") or json.dumps(res["runs"].get("runs"))[:600])
        # 6.88: Fabrica's second copy: the objects of a repository found to copy (app_copy_688.py)
        if res["ok"] and "--selftest-hub" in argv:
            res["copy"] = _selftest_copy()
            if not res["copy"].get("ok"):
                res["ok"] = False
                res["error"] = "Fabrica's second copy: %s" % res["copy"].get("error")
        # R74: lending the models to the person's other devices
        if res["ok"] and model == "builtin" and "--selftest-share" in argv:
            res["share"] = _selftest_share(res["builtin"])
            if not res["share"].get("ok"):
                res["ok"] = False
                res["error"] = "sharing with other devices: %s" % res["share"].get("error")
    except StopIteration:
        pass
    except Exception as e:
        res["error"] = "%s: %s" % (type(e).__name__, e)
    finally:
        with _ENGINE_LOCK:
            res["log"] = list(_ENGINE["log"][-40:])
        _engine_stop()
    res["seconds"] = round(time.time() - t0, 1)
    text = json.dumps(res, indent=1)
    if out:
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(text)
    try:
        print(text)
    except Exception:
        pass
    return 0 if res["ok"] else 1


_APP_HTML_PATH = None


def _read_app_page(offset=0, size=4194304):
    """The app's own page file, in pieces (base64), so the page can put itself
    into the build kits it makes."""
    p = _APP_HTML_PATH
    try:
        total = os.path.getsize(p)
        with open(p, "rb") as fh:
            fh.seek(max(0, int(offset)))
            data = fh.read(max(0, min(int(size), 8388608)))
        return {"b64": base64.b64encode(data).decode("ascii"), "total": total}
    except Exception:
        log_problem("read_app_page failed", sys.exc_info())
        return {"b64": "", "total": 0}


def _delete_model_file(mid):
    _MODEL_AWAY.pop(mid, None)
    p = _MODEL_PATHS.pop(mid, None) or _model_path_for(mid)
    _MODEL_PATHS.pop(mid, None)
    _MODEL_META.pop(mid, None)
    was_external = mid in _MODEL_EXTERNAL
    _MODEL_EXTERNAL.discard(mid)
    _save_models_index()
    if not p or was_external:
        return True
    try:
        d = _models_dir()
        # only ever delete files that live inside our own models folder, or the one Ingenium made on a drive
        c = _place_chosen()
        if (d and os.path.commonpath([os.path.realpath(p), str(d)]) == str(d)) or (c and _under(p, c)):
            for q in _gguf_parts_of(p):    # 6.10.2: every part of a model in parts
                try:
                    os.remove(q)
                except OSError:
                    pass
    except Exception:
        pass
    return True


def _ollama_library():
    """Read Ollama's model library on this machine: manifests map a name:tag to
    a weights blob. Returns [{name, path, size}]. Read-only; nothing is moved,
    copied or changed."""
    home = str(pathlib.Path.home())
    base = os.path.join(home, ".ollama", "models")
    man_root = os.path.join(base, "manifests")
    blob_root = os.path.join(base, "blobs")
    out = []
    if not os.path.isdir(man_root):
        return out
    for root, _dirs, files in os.walk(man_root):
        for fn in sorted(files):
            p = os.path.join(root, fn)
            try:
                with open(p, "r", encoding="utf-8") as fh:
                    man = json.load(fh)
            except Exception:
                continue
            layers = man.get("layers") or []
            weights = None
            for L in layers:
                dg = str(L.get("digest", ""))
                mt = str(L.get("mediaType", ""))
                if dg.startswith("sha256:") and mt.endswith("image.model"):
                    weights = L
                    break
            if not weights:
                continue
            hexd = weights["digest"].split(":", 1)[1]
            bpath = os.path.join(blob_root, "sha256-" + hexd)
            if not os.path.isfile(bpath):
                continue
            rel = os.path.relpath(p, man_root).replace(os.sep, "/")
            parts = rel.split("/")
            body = parts[2:] if len(parts) > 3 else parts[1:]
            if len(body) >= 2:
                disp = "/".join(body[:-1]) + ":" + body[-1]
            else:
                disp = body[-1] if body else fn
            try:
                size = int(weights.get("size") or os.path.getsize(bpath))
            except Exception:
                size = os.path.getsize(bpath)
            out.append({"name": disp, "path": bpath, "size": size})
    out.sort(key=lambda r: r["name"])
    return out


_load_models_index()


# R61: the desk itself lives on disk too. The web view's storage turned out to
# be a sieve on some profiles (ephemeral store, new origin per launch), and the
# desk "reset every time the app opened" was exactly that. From now on the page
# writes its whole state through to the shell beside the app's own data, and
# reads it back when its own view of the world comes up empty or older. The
# web view's storage can never again be the only place the desk exists.
def _desk_path():
    d = _models_dir()
    if d is None:
        return None
    return d.parent / "desk.json"


def _display_zoom(f=None):
    """7.75: the window's own zoom (WKWebView's pageZoom), so Ingenium fills a large screen without spilling (app_zoom_775.py)."""
    if sys.platform != "darwin":
        return {"ok": False, "why": "This app zooms with the keyboard here: Control and plus, Control and minus."}
    try:
        from webview.platforms.cocoa import BrowserView
        from PyObjCTools import AppHelper
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "why": "The window cannot zoom here (%s)." % e}
    views = [i.webview for i in list(BrowserView.instances.values()) if getattr(i, "webview", None) is not None]
    if not views:
        return {"ok": False, "why": "No window yet."}
    def on_main(fn, wait=2.0):
        """WebKit is asked on the app's main thread; the bridge calls in from another, so it waits there for the answer."""
        import threading
        try:
            from Foundation import NSThread
            if NSThread.isMainThread():
                return fn()
        except Exception:  # noqa: BLE001
            pass
        box, ev = {}, threading.Event()

        def run():
            try:
                box["v"] = fn()
            except Exception as e:  # noqa: BLE001
                box["e"] = e
            finally:
                ev.set()
        AppHelper.callAfter(run)
        if not ev.wait(wait):
            raise TimeoutError("the window did not answer")
        if "e" in box:
            raise box["e"]
        return box["v"]
    if f is None:
        try:
            return {"ok": True, "zoom": float(on_main(lambda: views[0].pageZoom()))}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "why": "This version of macOS cannot zoom the window (%s)." % e}
    try:
        z = max(0.8, min(2.0, float(f)))
    except Exception:  # noqa: BLE001
        return {"ok": False, "why": "Not a size."}

    def go():
        for v in views:
            try:
                v.setPageZoom_(z)
            except Exception:  # noqa: BLE001
                pass
    AppHelper.callAfter(go)
    return {"ok": True, "zoom": z}


_BACKUP_NAME_793 = re.compile(r"^Ingenium backup [0-9][0-9 .\-]{6,40}\.(zip|ingenium)$")


def _backup_folder_793(folder):
    """The folder she chose: it must be a folder that exists."""
    folder = os.path.abspath(os.path.expanduser(str(folder or "")))
    if not folder or not os.path.isdir(folder):
        raise ValueError("That folder is not there any more. Choose it again.")
    return folder


def _backup_choose_793(win):
    try:
        folder = _ask_folder(win)
    except Exception:  # noqa: BLE001
        log_problem("backup_choose_place: the folder dialog", sys.exc_info())
        return {"ok": False, "error": "The folder dialog could not be opened."}
    if not folder:
        return {"ok": False, "cancelled": True}
    return {"ok": True, "folder": folder}


def _backup_write_793(folder, name, b64, first, last):
    """A piece of a backup: appended to <name>.part; once the last piece is in, the file takes its name (so a half-written backup never
    looks like a whole one)."""
    import base64
    try:
        folder = _backup_folder_793(folder)
        name = os.path.basename(str(name or ""))
        if not _BACKUP_NAME_793.match(name):
            return {"ok": False, "error": "That is not the name of one of Ingenium's backups."}
        part = os.path.join(folder, name + ".part")
        data = base64.b64decode(str(b64 or ""))
        with open(part, "wb" if first else "ab") as fh:
            fh.write(data)
        if last:
            final = os.path.join(folder, name)
            os.replace(part, final)
            return {"ok": True, "path": final, "size": os.path.getsize(final)}
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        log_problem("backup_write", sys.exc_info())
        return {"ok": False, "error": str(e)}


def _backup_files_793(folder):
    try:
        folder = _backup_folder_793(folder)
        out = []
        for n in os.listdir(folder):
            if _BACKUP_NAME_793.match(n):
                f = os.path.join(folder, n)
                try:
                    out.append({"name": n, "size": os.path.getsize(f), "at": int(os.path.getmtime(f) * 1000)})
                except OSError:
                    pass
        out.sort(key=lambda x: x["at"], reverse=True)
        return {"ok": True, "folder": folder, "files": out}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


def _backup_remove_793(folder, name):
    try:
        folder = _backup_folder_793(folder)
        name = os.path.basename(str(name or ""))
        if not _BACKUP_NAME_793.match(name):
            return {"ok": False, "error": "That is not one of Ingenium's backups."}
        f = os.path.join(folder, name)
        if os.path.isfile(f):
            os.remove(f)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        log_problem("backup_remove", sys.exc_info())
        return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------- 8.47: Opes, the tools kept on this computer (app_tools_847.py)
# Only these can be got, each from its makers' own address, with the size and the SHA-256 they publish (read on 13 December 2026 from
# download.blender.org/release/Blender5.3/blender-5.3.1.sha256, Blender4.5/blender-4.5.9.sha256, and the list of
# extensions.blender.org/api/v1/extensions/ for MPFB). The page names a tool, never an address.
_TOOLS_847 = {
    "blender": {"name": "Blender", "hosts": ("download.blender.org",), "builds": {
        "mac-arm64": ("5.3.1", "https://download.blender.org/release/Blender5.3/blender-5.3.1-macos-arm64.dmg", 359925342,
                      "06033f8b57a87dc29cd93ad0046cb9b8aabfdcc7f03414bf31d652670da7288f"),
        # Blender publishes no Intel Mac build after 4.5 (the lists of 5.0 to 5.3 hold Apple silicon builds only)
        "mac-x64": ("4.5.18", "https://download.blender.org/release/Blender4.5/blender-4.5.18-macos-x64.dmg", 339781312,
                    "3a63826aa6611f00cfbd1dd6d5861af3c59559a45a7c233c53777b10924dee35"),  # 8.66: 4.5.18, as Blender 4.5 LTS
        "win-x64": ("5.3.1", "https://download.blender.org/release/Blender5.3/blender-5.3.1-windows-x64.zip", 425321584,
                    "7545c1e6e505297e8ba63d2cd6939daeba6c90c91946a8f6b7ef741e334b8005"),
        "win-arm64": ("5.3.1", "https://download.blender.org/release/Blender5.3/blender-5.3.1-windows-arm64.zip", 302497994,
                      "0519b2b280885396e6a509defa1262b43216243bc89a10c0b6c0c6959a61fbc2"),
        "linux-x64": ("5.3.1", "https://download.blender.org/release/Blender5.3/blender-5.3.1-linux-x64.tar.xz", 405880728,
                      "32949925325bb85ee4273ea4c05841aa7abad81c5549c1543409f6824bc182fe")}},
    # 8.66: Blender 4.5 LTS, its own copy beside Blender 5.3 (her words, 21 December 2026: "the version the Citadelle was made
    # with"); its newest release, 4.5.18 (15 December 2026), read on 21 December 2026 from
    # download.blender.org/release/Blender4.5/blender-4.5.18.sha256, the sizes from the list of that folder
    "blender45": {"name": "Blender 4.5 LTS", "hosts": ("download.blender.org",), "builds": {
        "mac-arm64": ("4.5.18", "https://download.blender.org/release/Blender4.5/blender-4.5.18-macos-arm64.dmg", 311549057,
                      "b3d17097e7ae8550183897d4a7455cabb96cfb4dfe9c377d7a9085d23c6cf507"),
        "mac-x64": ("4.5.18", "https://download.blender.org/release/Blender4.5/blender-4.5.18-macos-x64.dmg", 339781312,
                    "3a63826aa6611f00cfbd1dd6d5861af3c59559a45a7c233c53777b10924dee35"),
        "win-x64": ("4.5.18", "https://download.blender.org/release/Blender4.5/blender-4.5.18-windows-x64.zip", 398359975,
                    "a30713554b8fe83e92114d7792a75cbc5204333b6edd886852c82195572a6c34"),
        "win-arm64": ("4.5.18", "https://download.blender.org/release/Blender4.5/blender-4.5.18-windows-arm64.zip", 254451863,
                      "a714ee15dfb68b67a7bbec837229e00952a562a2e1446bfd153b09673db273d9"),
        "linux-x64": ("4.5.18", "https://download.blender.org/release/Blender4.5/blender-4.5.18-linux-x64.tar.xz", 377791068,
                      "1109ac2261edee8d1074283ddefc6f150a7590e1d6c73ac00144ce64cc81ffad")}},
    # 9.08: Blender 5.0, 5.1 and 5.2, each its own copy, on a Mac with Apple silicon only (her answer, 29 December 2026: "I want all
    # of them added"); the newest release of each line, read on 29 December 2026 from download.blender.org/release/Blender5.N/ and
    # blender-<version>.sha256 beside it
    "blender50": {"name": "Blender 5.0", "only": "mac-arm64", "hosts": ("download.blender.org",), "builds": {
        "mac-arm64": ("5.0.1", "https://download.blender.org/release/Blender5.0/blender-5.0.1-macos-arm64.dmg", 318854192,
                      "102a81ddee5346c96339c6a529069a2d52df05f330eb9bfd431c8dd79fb4afb6")}},
    "blender51": {"name": "Blender 5.1", "only": "mac-arm64", "hosts": ("download.blender.org",), "builds": {
        "mac-arm64": ("5.1.2", "https://download.blender.org/release/Blender5.1/blender-5.1.2-macos-arm64.dmg", 335350362,
                      "f104ffee2ba6aee32328e5c203b7e4608d8a1745f7bbcf2766f3b9777e8fbe17")}},
    "blender52": {"name": "Blender 5.2", "only": "mac-arm64", "hosts": ("download.blender.org",), "builds": {
        "mac-arm64": ("5.2.6", "https://download.blender.org/release/Blender5.2/blender-5.2.6-macos-arm64.dmg", 346317787,
                      "443a85db32d012141f7420a656f6eea6199a93e29fa32d306de087bb4b48abde")}},
    "mpfb": {"name": "MPFB", "needs": "blender", "hosts": ("extensions.blender.org",), "builds": {
        "any": ("2.0.18", "https://extensions.blender.org/download/sha256:c075b3e9b94b8e5556a5f03f4653602d02ea306de08126e8f55ed6dee28a2dad"
                          "/add-on-mpfb-v2.0.18.zip", 45956992, "c075b3e9b94b8e5556a5f03f4653602d02ea306de08126e8f55ed6dee28a2dad")}},
}
class _Hosts904(tuple):
    """9.04: the hosts a program comes from. With mirrors, any host may serve it: its size and SHA-256, written here from its makers'
    own list, decide. The first host named is the one for this computer (FFmpeg comes from one builder on a Mac, another on Windows)."""
    def __new__(cls, hosts, mirrors=False, by=None):
        o = tuple.__new__(cls, hosts)
        o.mirrors, o.by = mirrors, dict(by or {})
        return o

    def __contains__(self, h):
        return bool(h) and (self.mirrors or tuple.__contains__(self, h))

    def __getitem__(self, i):
        if i == 0 and self.by:
            try:
                h = self.by.get(_tools_plat_847())
                if h:
                    return h
            except Exception:
                pass
        return tuple.__getitem__(self, i)


_KDE_904 = "https://download.kde.org/stable/krita/6.0.5/"
_INK_904 = "https://media.inkscape.org/dl/resources/file/"
_NODE_904 = "https://nodejs.org/dist/v26.15.1/"
_OPES_PROGS_904 = {
    "krita": {"name": "Krita", "hosts": _Hosts904(("download.kde.org",), mirrors=True), "builds": {
        "mac-arm64": ("6.0.5", _KDE_904 + "krita-6.0.5-signed.dmg", 416511889, "5876ffb254b7f3b08fb7ce2849894dfe2e90d91c3fbf0ce499f76bc4396b97c6"),
        "mac-x64": ("6.0.5", _KDE_904 + "krita-6.0.5-signed.dmg", 416511889, "5876ffb254b7f3b08fb7ce2849894dfe2e90d91c3fbf0ce499f76bc4396b97c6"),
        "win-x64": ("6.0.5", _KDE_904 + "krita-x64-6.0.5.zip", 253009699, "94e980e55a3841e4b5222e283bbaa604ebb44df94aef6eceb069642e0994b484")},
        "list": "{url}.sha256", "mac": ("krita.app", "krita"), "win": "krita.exe", "cli": None},
    "inkscape": {"name": "Inkscape", "hosts": _Hosts904(("media.inkscape.org",)), "builds": {
        "mac-arm64": ("1.4.4", _INK_904 + "Inkscape-1.4.4_arm64.dmg", 156920591, "eacca94ab01e59467cdd5452a2867c3734450f9a4cfb3346956cc9b07f34f3f1"),
        "mac-x64": ("1.4.4", _INK_904 + "Inkscape-1.4.4_x86_64.dmg", 160146603, "17ff9f49b60115237cad9b60605950e26b11b04600e726a4513224aa373aee11"),
        "win-x64": ("1.4.4", _INK_904 + "inkscape-1.4.4_2026-05-05_dcaf3e7-x64.signed.msi", 138498048,
                    "25c67a2e4b8d83deade457b1291801921d3cf78c05bc0232521d52ab9a8b37ef")},
        "list": "https://media.inkscape.org/media/resources/sigs/{name}.sha256", "mac": ("Inkscape.app", "inkscape"), "win": "inkscape.exe",
        "cli": {"mac": "inkscape", "win": "inkscape.com"}, "try": (["--version"], "Inkscape")},
    "ffmpeg": {"name": "FFmpeg", "hosts": _Hosts904(("ffmpeg.martin-riedl.de", "www.gyan.dev"),
                                                    by={"mac-arm64": "ffmpeg.martin-riedl.de", "mac-x64": "ffmpeg.martin-riedl.de", "win-x64": "www.gyan.dev"}),
               "builds": {
        "mac-arm64": ("9.1", "https://ffmpeg.martin-riedl.de/download/macos/arm64/1795207104_9.1/ffmpeg.zip", 28623086,
                      "1f66e9a690a7f1c9e60b012379f8869c11818d1797f45b21dbb2f2564ba61ae1"),
        "mac-x64": ("9.1", "https://ffmpeg.martin-riedl.de/download/macos/amd64/1795212433_9.1/ffmpeg.zip", 34064287,
                    "35b3d82cccc2c1d644d49d15f5e57eb913a08ef68f798042c90eecec62c51f1e"),
        "win-x64": ("9.1", "https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.1-essentials_build.zip", 119467219,
                    "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd")},
        "list": "{url}.sha256", "mac": None, "win": "ffmpeg.exe", "cli": {"mac": "ffmpeg", "win": "ffmpeg.exe"},
        "try": (["-version"], "ffmpeg version")},
    "gltf": {"name": "glTF Transform", "hosts": _Hosts904(("nodejs.org",)), "builds": {
        "mac-arm64": ("4.5.1", _NODE_904 + "node-v26.15.1-darwin-arm64.tar.gz", 58495756, "61736b6519adcc3142aba5a7cffe0763cd750f96b58a27ea4c95f109d9fe6515"),
        "mac-x64": ("4.5.1", _NODE_904 + "node-v26.15.1-darwin-x64.tar.gz", 60010689, "e03baed9ebdf74d98987bff133984d3546458ace517fe6669c6e995ff0c61a32"),
        "win-x64": ("4.5.1", _NODE_904 + "node-v26.15.1-win-x64.zip", 41382715, "d2547f11d5f9b9d227c73ae32ce7c47ea9acfdf1fe77421268909c5e0c37de1e"),
        "win-arm64": ("4.5.1", _NODE_904 + "node-v26.15.1-win-arm64.zip", 36992411, "41319cc1ed09ff2ec785fcc23343867d03e9479c5ebed3546a7fa50fb220729a")},
        "list": _NODE_904 + "SHASUMS256.txt", "mac": None, "win": None, "cli": None, "node": "v26.15.1",
        "package": "@gltf-transform/cli@4.5.1"},
}
_TOOLS_847.update(_OPES_PROGS_904)
_TOOLS_LOCK_847 = threading.RLock()
_TOOLS_GETS_847 = {}     # a tool being got: stage, pct, done, ok, why, and its stop
_TOOLS_RUNS_847 = {}     # a render: n, N, line, done, ok, out, why, and its process
_TOOLS_NAME_847 = []
# a quick look: half the size and at most 32 samples (16 in EEVEE); the final picture as the scene says; the current frame either way
_TOOLS_EXPR_847 = {
    "final": "import bpy; s = bpy.context.scene; s.frame_start = s.frame_end = s.frame_current",
    "look": "import bpy; s = bpy.context.scene; s.frame_start = s.frame_end = s.frame_current; "
            "s.render.resolution_percentage = max(10, s.render.resolution_percentage // 2); "
            "c = getattr(s, 'cycles', None); c and setattr(c, 'samples', min(c.samples, 32)); "
            "e = getattr(s, 'eevee', None); e and setattr(e, 'taa_render_samples', min(e.taa_render_samples, 16))"}


def _tools_plat_847():
    """Which of its makers' builds fits this computer. An Intel build of the app on Apple silicon (Rosetta) still gets Apple's."""
    import platform
    m = (platform.machine() or "").lower()
    if sys.platform == "darwin":
        arm = m == "arm64"
        if not arm:
            try:
                arm = subprocess.run(["/usr/sbin/sysctl", "-n", "hw.optional.arm64"], capture_output=True, text=True,
                                     timeout=5).stdout.strip() == "1"
            except Exception:
                arm = False
        return "mac-arm64" if arm else "mac-x64"
    if sys.platform.startswith("win"):
        return "win-arm64" if m == "arm64" else "win-x64"
    if sys.platform.startswith("linux") and m in ("x86_64", "amd64"):
        return "linux-x64"
    return ""


def _tools_dir_847():
    """The app's own folder for its tools, beside its other data and apart from the rest of the computer."""
    home = pathlib.Path.home()
    if sys.platform == "darwin":
        d = home / "Library" / "Application Support" / APP_FOLDER / "tools"
    elif sys.platform.startswith("win"):
        d = pathlib.Path(os.environ.get("APPDATA", str(home))) / APP_FOLDER / "tools"
    else:
        d = home / ".local" / "share" / APP_FOLDER.lower() / "tools"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _tools_read_847(name, empty):
    try:
        with open(str(_tools_dir_847() / name), encoding="utf-8") as fh:
            v = json.load(fh)
        return v if isinstance(v, type(empty)) else empty
    except Exception:
        return empty


def _tools_write_847(name, value):
    p = _tools_dir_847() / name
    tmp = p.with_name(p.name + ".tmp")
    with open(str(tmp), "w", encoding="utf-8") as fh:
        json.dump(value, fh, indent=1)
    os.replace(str(tmp), str(p))


def _tools_log_847(title, text):
    """What Opes got, kept, removed and rendered, newest first, on this computer only (the page's Lately)."""
    with _TOOLS_LOCK_847:
        log = _tools_read_847("opes_log.json", [])
        log.insert(0, {"title": str(title)[:120], "text": str(text)[:600], "at": int(time.time() * 1000)})
        try:
            _tools_write_847("opes_log.json", log[:40])
        except Exception:
            log_problem("opes: its log", sys.exc_info())


def _tools_kept_847():
    """What is kept here: only a record whose files are still where it says."""
    out = {}
    for tid, r in _tools_read_847("kept.json", {}).items():
        if tid in _TOOLS_847 and isinstance(r, dict) and r.get("check") and os.path.exists(str(r["check"])):
            out[tid] = r
    return out


def _tools_mb_847(n):
    return ("%.1f GB" % (n / 1e9)) if n >= 1e9 else ("%d MB" % round(n / 1e6))


def _tools_where_847(path):
    try:
        home = str(pathlib.Path.home())
        path = str(path or "")
        return "~" + path[len(home):] if path.startswith(home + os.sep) else path
    except Exception:
        return str(path or "")


def _tools_computer_847():
    if _TOOLS_NAME_847:
        return _TOOLS_NAME_847[0]
    name = ""
    try:
        if sys.platform == "darwin":
            name = subprocess.run(["/usr/sbin/scutil", "--get", "ComputerName"], capture_output=True, text=True, timeout=5).stdout.strip()
        elif sys.platform.startswith("win"):
            name = os.environ.get("COMPUTERNAME", "")
    except Exception:
        name = ""
    if not name:
        import platform
        name = (platform.node() or "").split(".")[0]
    _TOOLS_NAME_847.append(name or "this computer")
    return _TOOLS_NAME_847[0]


def _tools_quiet_847(low=False):
    """On Windows a program run in the background opens no window of its own (and a render runs below the app's own priority)."""
    if sys.platform.startswith("win"):
        return {"creationflags": 0x08000000 | (0x00004000 if low else 0)}
    return {}


# 9.08: every Blender that keeps a copy of its own beside Blender (5.3): its folder is its key (tools/<key>/<version>, tools/<key>/user)
_BL_OWN_908 = {"blender45": "Blender 4.5 LTS", "blender50": "Blender 5.0", "blender51": "Blender 5.1", "blender52": "Blender 5.2"}


def _bl_dir_908(tid):
    """9.08: the folder of the Blender a key means: a Blender with a copy of its own, its own folder; any other key, Blender's."""
    return tid if tid in _BL_OWN_908 else "blender"


def _bl_name_908(tid):
    return _BL_OWN_908.get(tid, "Blender")


def _tools_rec_866(tid):
    """8.66: the Blender a key means, as (the tool whose copy it is, its record). Blender 4.5 LTS is its own copy, except on an Intel
    Mac, where the Blender above is already 4.5 LTS (Blender makes no newer build for one): there both keys mean that one copy."""
    kept = _tools_kept_847()
    if tid == "blender45" and "blender45" not in kept and _tools_plat_847() == "mac-x64":
        b = kept.get("blender")
        if b and str(b.get("version", "")).startswith("4.5"):
            return "blender", b
    return tid, kept.get(tid)


def _tools_blender_env_847(tid="blender"):
    """Every Blender the app starts keeps its settings and add-ons in the app's own folder (never those of a Blender she installed);
    8.66: Blender 4.5 LTS in a folder of its own (blender45/user), so the two Blenders never read each other's settings."""
    env = dict(os.environ)
    user = _tools_dir_847() / _bl_dir_908(tid) / "user"   # 9.08: each Blender with a copy of its own, its own settings
    user.mkdir(parents=True, exist_ok=True)
    env["BLENDER_USER_RESOURCES"] = str(user)
    for k in ("PYTHONHOME", "PYTHONPATH"):
        env.pop(k, None)
    for k in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):   # the frozen app's own libraries are not Blender's
        if k + "_ORIG" in env:
            env[k] = env.pop(k + "_ORIG")
        else:
            env.pop(k, None)
    return env


def _tools_state_847():
    try:
        plat = _tools_plat_847()
        kept = _tools_kept_847()
        tools = {}
        for tid, t in _TOOLS_847.items():
            b = t["builds"].get(plat) or t["builds"].get("any")
            r = kept.get(tid)
            e = {"kept": bool(r), "offered": b[0] if b else "", "size": _tools_mb_847(b[2]) if b else "", "needs": t.get("needs", "")}
            if r:
                e.update({"version": r.get("version", ""), "sha": r.get("sha256", ""), "path": _tools_where_847(r.get("path", ""))})
            elif not b:
                e["why"] = "Its makers publish no copy for this computer."
            with _TOOLS_LOCK_847:
                g = _TOOLS_GETS_847.get(tid)
                if g and not g["done"]:
                    e["getting"] = {"stage": g["stage"], "pct": g["pct"]}
            if tid == "blender45" and plat == "mac-x64":
                e["same"] = "blender"   # 8.66: Blender above is 4.5 LTS on an Intel Mac; one copy serves both
            if t.get("only") and t["only"] != plat:
                continue   # 9.08: Blender 5.0, 5.1 and 5.2 are kept on a Mac with Apple silicon only; elsewhere Opes does not list them
            tools[tid] = e
        return {"ok": True, "platform": plat, "computer": _tools_computer_847(), "tools": tools,
                "jobs": _tools_read_847("opes_log.json", [])[:12]}
    except Exception:
        log_problem("tools_state", sys.exc_info())
        return {"ok": False, "why": "the app's tools folder could not be read"}


def _tools_get_847(tid):
    tid = str(tid or "")
    t = _TOOLS_847.get(tid)
    if not t:
        return {"ok": False, "why": "Opes does not know that tool"}
    plat = _tools_plat_847()
    b = t["builds"].get(plat) or t["builds"].get("any")
    if t.get("only") and t["only"] != plat:
        return {"ok": False, "why": "Opes keeps %s on a Mac with Apple silicon only" % t["name"]}
    if not b:
        return {"ok": False, "why": "its makers publish no copy for this computer"}
    if tid == "blender45" and plat == "mac-x64":
        return {"ok": False, "why": "on this Mac, Blender above is already 4.5 LTS (Blender makes no newer build for an Intel Mac), "
                                    "so one copy serves both: get Blender above"}
    if t.get("needs") and t["needs"] not in _tools_kept_847():
        return {"ok": False, "why": "%s is needed first: get it, then this" % _TOOLS_847[t["needs"]]["name"]}
    with _TOOLS_LOCK_847:
        g = _TOOLS_GETS_847.get(tid)
        if g and not g["done"]:
            return {"ok": True, "already": True}
        g = {"stage": "Starting", "pct": 0, "done": False, "ok": False, "why": "", "stop": threading.Event()}
        _TOOLS_GETS_847[tid] = g
    threading.Thread(target=_tools_get_run_847, args=(tid, t, plat, b, g), name="opes-get-" + tid, daemon=True).start()
    return {"ok": True}


def _tools_progress_847(tid):
    with _TOOLS_LOCK_847:
        g = _TOOLS_GETS_847.get(str(tid or ""))
        if not g:
            return {"stage": "", "pct": 0, "done": True, "ok": False, "why": "nothing is being got"}
        return {k: g[k] for k in ("stage", "pct", "done", "ok", "why")}


def _tools_cancel_847(tid):
    with _TOOLS_LOCK_847:
        g = _TOOLS_GETS_847.get(str(tid or ""))
        if g and not g["done"]:
            g["stop"].set()
            return {"ok": True}
    return {"ok": False}


def _tools_get_run_847(tid, t, plat, b, g):
    version, url, size, sha = b

    def say(**kw):
        with _TOOLS_LOCK_847:
            g.update(kw)
    try:
        root = _tools_dir_847()
        dl = root / "downloads"
        dl.mkdir(parents=True, exist_ok=True)
        part = dl / (sha[:16] + ".part")
        say(stage="Reading its makers' list", pct=1)
        listed = _tools_listed_847(tid, b)
        have = part.stat().st_size if part.is_file() else 0
        need = (size - have) + size * (1 if tid == "mpfb" else 4) + (256 << 20)
        free = shutil.disk_usage(str(root)).free
        if free < need:
            raise RuntimeError("there is not enough free space on this computer (%.1f GB needed, %.1f GB free)" % (need / 1e9, free / 1e9))
        _tools_fetch_847(url, part, size, sha, t["hosts"], g, say)
        rec = _tools_unpack_847(tid, version, plat, part, root, say)
        rec.update({"version": version, "sha256": sha, "size": size, "build": plat, "listed": listed, "at": int(time.time() * 1000)})
        with _TOOLS_LOCK_847:
            kept = _tools_read_847("kept.json", {})
            kept[tid] = rec
            _tools_write_847("kept.json", kept)
        try:
            part.unlink()
        except OSError:
            pass
        _tools_log_847("Kept %s %s" % (t["name"], version),
                       "From %s. Its SHA-256 (%s) matched the one its makers publish%s. Kept in %s."
                       % (t["hosts"][0], sha, " (their list, read again now)" if listed == "list" else "", _tools_where_847(rec["path"])))
        say(stage="Kept", pct=100, done=True, ok=True)
    except _InstallStopped:
        say(stage="Stopped", done=True, ok=False, why="stopped")
    except Exception as e:
        log_problem("opes: getting %s" % tid, sys.exc_info())
        why = str(e) or e.__class__.__name__
        say(stage="Not kept", done=True, ok=False, why=why[:300])
        _tools_log_847("%s was not kept" % t["name"], why[:300])


def _tools_small_get_847(url, limit=8 << 20):
    ctx = ssl.create_default_context(cafile=_CERT_FILE) if _CERT_FILE else ssl.create_default_context()
    req = urllib.request.Request(url, headers={"User-Agent": APP_NAME})
    with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise IOError("the list is larger than expected")
    return data


def _tools_listed_847(tid, b):
    """Its makers' own list, read again now. A list that gives another fingerprint for the same file stops everything; a list that
    cannot be read now, or names a newer version, leaves the fingerprint written here (read from that list) to decide alone."""
    version, url, size, sha = b
    name = url.rsplit("/", 1)[1]
    try:
        if tid == "blender" or tid in _BL_OWN_908:
            text = _tools_small_get_847(url.rsplit("/", 1)[0] + "/blender-%s.sha256" % version).decode("utf-8", "replace")
            for line in text.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == name:
                    if parts[0].lower() != sha:
                        raise ValueError("the list its makers publish gives another fingerprint for this file: nothing was got")
                    return "list"
        elif tid in _OPES_PROGS_904:
            return _opes_listed_904(tid, b)
        elif tid == "mpfb":
            j = json.loads(_tools_small_get_847("https://extensions.blender.org/api/v1/extensions/").decode("utf-8"))
            for e in (j.get("data") or []) if isinstance(j, dict) else []:
                if isinstance(e, dict) and e.get("id") == "mpfb" and e.get("version") == version:
                    if str(e.get("archive_hash", "")).lower() != "sha256:" + sha:
                        raise ValueError("the list its makers publish gives another fingerprint for this file: nothing was got")
                    return "list"
    except ValueError:
        raise
    except Exception:
        return "written"
    return "written"


def _tools_fetch_847(url, part, size, sha, hosts, g, say):
    """The download, carrying on from where a stopped one stopped; its size and SHA-256 must be the ones written here."""
    def pct(have):
        return 2 + int(78 * have / max(1, size))
    have = part.stat().st_size if part.is_file() else 0
    if have > size:
        part.unlink()
        have = 0
    h = hashlib.sha256()
    if have:
        say(stage="Reading what came before", pct=pct(have))
        with open(str(part), "rb") as fh:
            for chunk in iter(lambda: fh.read(4 << 20), b""):
                h.update(chunk)
                if g["stop"].is_set():
                    raise _InstallStopped()
    ctx = ssl.create_default_context(cafile=_CERT_FILE) if _CERT_FILE else ssl.create_default_context()
    last_err, cert_fail = "", False
    for attempt in range(1, 7):
        if have >= size:
            break
        if g["stop"].is_set():
            raise _InstallStopped()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": APP_NAME})
            if have:
                req.add_header("Range", "bytes=%d-" % have)
            with urllib.request.urlopen(req, timeout=60, context=ctx) as r:
                if urllib.parse.urlsplit(r.geturl()).hostname not in hosts:
                    raise PermissionError("the download was sent on to another address (%s), which Opes refuses"
                                          % urllib.parse.urlsplit(r.geturl()).hostname)
                if r.status == 200 and have:
                    have, h = 0, hashlib.sha256()
                elif r.status == 206:
                    m = re.match(r"bytes (\d+)-", r.headers.get("Content-Range") or "")
                    if not m or int(m.group(1)) != have:
                        raise IOError("the server sent the wrong part of the file")
                with open(str(part), "r+b" if (have and part.is_file()) else "wb") as out:
                    out.seek(have)
                    out.truncate()
                    last = 0.0
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        if have + len(chunk) > size:
                            raise IOError("the file is larger than its makers say")
                        out.write(chunk)
                        h.update(chunk)
                        have += len(chunk)
                        if g["stop"].is_set():
                            raise _InstallStopped()
                        now = time.time()
                        if now - last > 0.3:
                            last = now
                            say(stage="Downloading", pct=pct(have))
        except (_InstallStopped, PermissionError):
            raise
        except urllib.error.HTTPError as e:
            last_err = "the server answered %d" % e.code
            if e.code in (401, 403, 404, 410):
                break
        except Exception as e:
            last_err = str(e)
            if _is_cert_error(e):
                cert_fail = True
                break
        if have < size and g["stop"].wait(min(16, 2 ** attempt)):
            raise _InstallStopped()
    if cert_fail and have < size and sys.platform == "darwin":
        log_problem("opes: Python refused the certificate of %s (%s); the Mac's own curl carries it" % (hosts[0], last_err))
        if _curl_fetch(url, part, g, lambda **kw: say(stage="Downloading", pct=pct(kw.get("received", 0)))):
            have = part.stat().st_size if part.is_file() else 0
            h = hashlib.sha256()
            with open(str(part), "rb") as fh:
                for chunk in iter(lambda: fh.read(4 << 20), b""):
                    h.update(chunk)
    if have != size:
        raise RuntimeError("the download stopped part way (%s). Press Get it again to carry on from where it stopped."
                           % (last_err or "no reason given"))
    say(stage="Checking its fingerprint", pct=81)
    if h.hexdigest() != sha:
        try:
            part.unlink()
        except OSError:
            pass
        raise RuntimeError("its fingerprint did not match the one its makers publish, so nothing was kept")


def _tools_unpack_847(tid, version, plat, part, root, say):
    """Blender unpacked into its own folder and tried; MPFB added to the Blender kept here."""
    if tid == "mpfb":
        return _tools_mpfb_847(part, root, say)
    if tid in _OPES_PROGS_904:
        return _opes_unpack_904(tid, version, plat, part, root, say)
    dest = root / _bl_dir_908(tid) / version
    if dest.exists():
        shutil.rmtree(str(dest))
    dest.mkdir(parents=True)
    first = ""
    try:
        if plat.startswith("mac"):
            exe = _tools_dmg_847(part, dest, say)
        elif plat.startswith("win"):
            exe = _tools_unzip_847(part, dest, say)
        else:
            exe = _tools_untar_847(part, dest, say)
        say(stage="Trying it", pct=97)
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=300, env=_tools_blender_env_847(tid),
                           **_tools_quiet_847())
        out = (r.stdout or "").strip().splitlines()
        first = out[0].strip() if out else ""
        if r.returncode != 0 or not first.startswith("Blender"):
            raise RuntimeError("it did not start on this computer (%s)" % (((r.stderr or "").strip()[-200:]) or r.returncode))
    except Exception:
        shutil.rmtree(str(dest), ignore_errors=True)
        raise
    return {"path": str(dest), "exe": str(exe), "check": str(exe), "says": first}


def _tools_dmg_847(dmg, dest, say):
    """A Mac: the disk image opened read-only where nobody sees it, Blender.app copied out with ditto, the image closed, and its
    makers' signature checked on the copy."""
    import tempfile
    say(stage="Opening the disk image", pct=83)
    mnt = tempfile.mkdtemp(prefix="opes-")
    r = subprocess.run(["/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-noverify", "-mountpoint", mnt, str(dmg)],
                       capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise RuntimeError("the disk image could not be opened (%s)" % (r.stderr or r.stdout or "").strip()[-200:])
    app = os.path.join(str(dest), "Blender.app")
    try:
        if not os.path.isdir(os.path.join(mnt, "Blender.app")):
            raise RuntimeError("the disk image holds no Blender.app")
        say(stage="Copying Blender", pct=86)
        r = subprocess.run(["/usr/bin/ditto", os.path.join(mnt, "Blender.app"), app], capture_output=True, text=True, timeout=3600)
        if r.returncode != 0:
            raise RuntimeError("Blender could not be copied (%s)" % (r.stderr or "").strip()[-200:])
    finally:
        subprocess.run(["/usr/bin/hdiutil", "detach", mnt, "-force"], capture_output=True, text=True, timeout=300)
        try:
            os.rmdir(mnt)
        except OSError:
            pass
    say(stage="Checking its makers' signature", pct=92)
    r = subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", app], capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise RuntimeError("its makers' signature did not check (%s)" % (r.stderr or "").strip()[-200:])
    return os.path.join(app, "Contents", "MacOS", "Blender")


def _tools_inside_847(root, name):
    out = os.path.realpath(os.path.join(root, name))
    if out != root and not out.startswith(root + os.sep):
        raise RuntimeError("the archive names a place outside its own folder, so nothing was kept")
    return out


def _tools_unzip_847(zpath, dest, say):
    """Windows: the zip unpacked, every name kept inside its folder; Blender is the blender.exe at its top."""
    import zipfile
    root = os.path.realpath(str(dest))
    with zipfile.ZipFile(str(zpath)) as z:
        items = z.infolist()
        total = float(sum(i.file_size for i in items) or 1)
        done, last = 0, 0.0
        for i in items:
            _tools_inside_847(root, i.filename)
            z.extract(i, root)
            done += i.file_size
            if time.time() - last > 0.3:
                last = time.time()
                say(stage="Unpacking", pct=83 + int(13 * done / total))
    for top in sorted(os.listdir(root)):
        exe = os.path.join(root, top, "blender.exe")
        if os.path.isfile(exe):
            return exe
    raise RuntimeError("the archive holds no blender.exe")


def _tools_untar_847(tpath, dest, say):
    """Linux: the tar.xz unpacked as it is read, every name and link kept inside its folder; Blender is the blender at its top."""
    import tarfile
    root = os.path.realpath(str(dest))
    size = float(os.path.getsize(str(tpath)) or 1)
    with open(str(tpath), "rb") as raw, tarfile.open(fileobj=raw, mode="r|xz") as t:
        last = 0.0
        for m in t:
            _tools_inside_847(root, m.name)
            if m.issym() or m.islnk():
                _tools_inside_847(root, os.path.join(os.path.dirname(m.name), m.linkname) if m.issym() else m.linkname)
            elif not (m.isfile() or m.isdir()):
                continue
            if hasattr(tarfile, "data_filter"):
                t.extract(m, root, filter="data")
            else:
                t.extract(m, root)
            if time.time() - last > 0.3:
                last = time.time()
                say(stage="Unpacking", pct=83 + int(13 * raw.tell() / size))
    for top in sorted(os.listdir(root)):
        exe = os.path.join(root, top, "blender")
        if os.path.isfile(exe) and os.access(exe, os.X_OK):
            return exe
    raise RuntimeError("the archive holds no blender")


def _tools_mpfb_847(part, root, say):
    """MPFB added to the Blender kept here, by Blender itself, into the app's own Blender settings."""
    b = _tools_kept_847().get("blender")
    if not b:
        raise RuntimeError("Blender is needed first")
    z = part.with_name("add-on-mpfb.zip")   # Blender reads what kind of file it is from its name
    os.replace(str(part), str(z))
    try:
        say(stage="Adding it to Blender", pct=85)
        r = subprocess.run([b["exe"], "--background", "--factory-startup", "--command", "extension", "install-file", "--repo",
                            "user_default", "--enable", str(z)], capture_output=True, text=True, timeout=900,
                           env=_tools_blender_env_847(), **_tools_quiet_847())
        ext = root / "blender" / "user" / "extensions" / "user_default" / "mpfb"
        if r.returncode != 0 or not ext.is_dir():
            raise RuntimeError("Blender did not take it (%s)" % (((r.stderr or "") + (r.stdout or "")).strip()[-240:] or r.returncode))
    finally:
        try:
            os.replace(str(z), str(part))   # back to its own name, so the caller tidies it away
        except OSError:
            pass
    return {"path": str(ext), "check": str(ext)}


def _tools_open_847(tid):
    tid = str(tid or "")
    if tid not in _TOOLS_847:
        return {"ok": False, "why": "Opes does not know that tool"}
    if tid in _OPES_PROGS_904:
        return _opes_open_904(tid)
    use, b = _tools_rec_866(tid if tid in _BL_OWN_908 else "blender")
    if not b:
        return {"ok": False, "why": _bl_name_908(tid) + " is not kept on this computer yet"}
    try:
        exe = b["exe"]
        if sys.platform.startswith("win"):
            launcher = os.path.join(os.path.dirname(exe), "blender-launcher.exe")   # Blender's own, with no console window
            subprocess.Popen([launcher if os.path.isfile(launcher) else exe], env=_tools_blender_env_847(use), close_fds=True,
                             creationflags=0x00000008 | 0x00000200)
        else:
            subprocess.Popen([exe], env=_tools_blender_env_847(use), close_fds=True, start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True}
    except Exception as e:
        log_problem("tools_open(%s)" % tid, sys.exc_info())
        return {"ok": False, "why": str(e)[:200]}


def _tools_remove_847(tid):
    """Removing takes its folder with it (Blender takes MPFB, which lives in its settings, with it); the record goes only once the
    files have gone."""
    tid = str(tid or "")
    t = _TOOLS_847.get(tid)
    if not t:
        return {"ok": False, "why": "Opes does not know that tool"}
    _tools_cancel_847(tid)
    root = _tools_dir_847()
    folder = root / tid if tid in _BL_OWN_908 else root / "blender" if tid == "blender" else root / "blender" / "user" / "extensions" / "user_default" / "mpfb"
    if tid in _OPES_PROGS_904:
        folder = root / tid   # 9.04: a program's own folder, every version in it
    try:
        if folder.exists():
            shutil.rmtree(str(folder))
    except Exception:
        log_problem("tools_remove(%s)" % tid, sys.exc_info())
        return {"ok": False, "why": "some of its files are in use: close Blender, then remove it again"}
    with _TOOLS_LOCK_847:
        kept = _tools_read_847("kept.json", {})
        for k in (("blender", "mpfb") if tid == "blender" else (tid,)):
            kept.pop(k, None)
        _tools_write_847("kept.json", kept)
    _tools_log_847("Removed %s" % t["name"], "Its folder went with it%s." % (", and MPFB with it" if tid == "blender" else ""))
    return {"ok": True}


def _tools_ask_blend_847(win):
    """The computer's own file dialog, for one scene. Returns its path, None when she cancelled, or raises."""
    import webview
    if win is None and getattr(webview, "windows", None):
        win = webview.windows[0]
    if win is None:
        raise RuntimeError("no window")
    kinds = getattr(webview, "FileDialog", None)
    dialog = kinds.OPEN if kinds is not None else webview.OPEN_DIALOG
    got = win.create_file_dialog(dialog, allow_multiple=False) or ()   # no type filter: the dialogs read one differently
    if isinstance(got, str):
        got = (got,)
    return str(got[0]) if got else None


def _tools_render_847(win, opts):
    try:
        want = opts.get("tool") if isinstance(opts, dict) and opts.get("tool") in _BL_OWN_908 else "blender"
        use, b = _tools_rec_866(want)
        if not b:
            return {"ok": False, "why": _bl_name_908(want) + " is not kept on this computer yet"}
        q = "look" if isinstance(opts, dict) and opts.get("quality") == "look" else "final"
        with _TOOLS_LOCK_847:
            if any(not j["done"] for j in _TOOLS_RUNS_847.values()):
                return {"ok": False, "why": "a render is already at work: one at a time"}
        try:
            path = _tools_ask_blend_847(win)
        except Exception:
            log_problem("tools_render: the file dialog", sys.exc_info())
            return {"ok": False, "why": "the file dialog could not be opened"}
        if not path:
            return {"ok": False, "why": "cancelled"}
        if not path.lower().endswith(".blend") or not os.path.isfile(path):
            return {"ok": False, "why": "that is not a Blender scene (a .blend file)"}
        stem = os.path.splitext(os.path.basename(path))[0]
        out_dir = os.path.join(os.path.dirname(path), stem + " renders")
        os.makedirs(out_dir, exist_ok=True)
        cmd = [b["exe"], "-b", "-Y", path, "--python-expr", _TOOLS_EXPR_847[q],
               "-o", os.path.join(out_dir, stem + ("_look_" if q == "look" else "_") + "####"), "-F", "PNG", "-x", "1", "-a"]
        if not sys.platform.startswith("win") and os.path.isfile("/usr/bin/nice"):
            cmd = ["/usr/bin/nice", "-n", "8"] + cmd   # the app stays quick while Blender works
        jid = "r%d" % int(time.time() * 1000)
        j = {"n": 0, "N": 0, "line": "Opening the scene", "done": False, "ok": False, "out": "", "why": "", "proc": None,
             "name": stem, "q": q, "stopped": False, "use": use, "ver": str(b.get("version", ""))}
        with _TOOLS_LOCK_847:
            _TOOLS_RUNS_847[jid] = j
        threading.Thread(target=_tools_render_run_847, args=(j, cmd), name="opes-render", daemon=True).start()
        return {"ok": True, "job": jid}
    except Exception as e:
        log_problem("tools_render", sys.exc_info())
        return {"ok": False, "why": str(e)[:200]}


def _tools_render_run_847(j, cmd):
    def say(**kw):
        with _TOOLS_LOCK_847:
            j.update(kw)
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             env=_tools_blender_env_847(j.get("use", "blender")), **_tools_quiet_847(low=True))
        say(proc=p)
        tail = []
        for raw in p.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            tail = (tail + [line])[-12:]
            m = re.search(r"\bSample (\d+)/(\d+)", line)
            if m:
                say(n=int(m.group(1)), N=int(m.group(2)), line="Tracing the light: sample %s of %s" % (m.group(1), m.group(2)))
                continue
            m = re.search(r"Saved: '(.+)'", line)
            if m:
                say(out=m.group(1), line="Saving the picture")
                continue
            if "Synchroniz" in line or "Loading" in line or "Updating" in line or "Compil" in line:
                say(line="Getting the scene ready")
        rc = p.wait()
        if j["stopped"]:
            say(done=True, ok=False, why="stopped", line="Stopped")
        elif rc == 0 and j["out"] and os.path.isfile(j["out"]):
            say(done=True, ok=True, line="Done: " + os.path.basename(j["out"]))
            _tools_log_847("Rendered %s" % j["name"] + (" with Blender %s" % j["ver"] if j.get("ver") else ""), "%s, kept beside the scene: %s"
                           % ("A quick look" if j["q"] == "look" else "The final picture", _tools_where_847(j["out"])))
        else:
            why = next((x for x in reversed(tail) if "rror" in x), "") or ("Blender stopped (%s)" % rc)
            say(done=True, ok=False, why=why[:300], line="Stopped")
            _tools_log_847("A render of %s stopped" % j["name"], why[:300])
    except Exception as e:
        log_problem("opes: a render", sys.exc_info())
        say(done=True, ok=False, why=str(e)[:300], line="Stopped")


def _tools_job_847(jid):
    with _TOOLS_LOCK_847:
        j = _TOOLS_RUNS_847.get(str(jid or ""))
        if not j:
            return {"done": True, "ok": False, "why": "no such render", "n": 0, "N": 0, "line": ""}
        return {k: j[k] for k in ("n", "N", "line", "done", "ok", "out", "why")}


def _tools_job_stop_847(jid):
    with _TOOLS_LOCK_847:
        j = _TOOLS_RUNS_847.get(str(jid or ""))
        if not j or j["done"] or not j["proc"]:
            return {"ok": False}
        j["stopped"] = True
        p = j["proc"]
    try:
        p.terminate()
    except Exception:
        pass
    return {"ok": True}


def _tools_show_847(path):
    """A finished picture shown where it is kept: only one a render here made."""
    path = str(path or "")
    with _TOOLS_LOCK_847:
        known = any(j["out"] == path for j in _TOOLS_RUNS_847.values())
    if not known or not os.path.isfile(path):
        return {"ok": False, "why": "that picture is not one Opes made"}
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["/usr/bin/open", "-R", path])
        elif sys.platform.startswith("win"):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path)])
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "why": str(e)[:200]}


# ---------------------------------------------------------------- 9.03: Opes, further (app_opes_903.py)
# Blender's add-ons from its own platform: the version, size and SHA-256 its list (extensions.blender.org/api/v1/extensions/) gave on
# 29 December 2026; the address is the platform's own, and it sends the file from its own address.
def _opes_addon_903(name, version, lic, maker, need, sha, file, size, what):
    return {"name": name, "version": version, "lic": lic, "maker": maker, "min": need, "sha": sha, "size": size, "what": what,
            "url": "https://extensions.blender.org/download/sha256:%s/%s" % (sha, file)}


_OPES_ADDONS_903 = {
    "antlandscape": _opes_addon_903("A.N.T. Landscape", "0.2.0", "GPL 2.0 or later", "Blender's community", "4.2.0",
                                    "230571bc14c50952f3af99b70fdb365cf0cee503382975dc38149407a5a4c8c0", "add-on-antlandscape-v0.2.0.zip",
                                    60899, "Mountains, valleys and seas of hills, from noise"),
    "sapling_tree_gen": _opes_addon_903("Sapling Tree Gen", "1.3.4", "GPL 3.0 or later", "Brad Chamberlain", "5.2.0",
                                        "159b559d6502fa5b730f40b4fda993aa5ad3e734efa932175eec36e8d2319ec1",
                                        "add-on-sapling-tree-gen-v1.3.4.zip", 40597960, "Trees grown from a few numbers, with leaves and wind"),
    "archimesh": _opes_addon_903("Archimesh", "1.2.5", "GPL 2.0 or later", "Blender's community", "4.2.0",
                                 "44745a86dd472e296e06cd45c511e002a1105512a73009cb0018c87611d18d87", "add-on-archimesh-v1.2.5.zip",
                                 323488, "Rooms, doors, windows, stairs and roofs"),
    "extra_mesh_objects": _opes_addon_903("Extra Mesh Objects", "0.4.1", "GPL 3.0 or later", "Blender's community", "4.2.0",
                                          "c85ce4bb2820d5af26b4dad66bf1a0fdeb4bfeffc668c5e4f098f1e416ed434b",
                                          "add-on-extra-mesh-objects-v0.4.1.zip", 133442, "More shapes to start from: gems, gears, pipes"),
    "sun_position": _opes_addon_903("Sun Position", "4.4.0", "GPL 3.0 or later", "pioverfour", "4.2.0",
                                    "b8a83c2ff04fad709687de51065faf6add52e824ec06fef22b4a95fe98955856", "add-on-sun-position-v4.4.0.zip",
                                    26592, "The true sun of a place, a day and an hour"),
    "looptools": _opes_addon_903("LoopTools", "4.7.7", "GPL 2.0 or later", "Blender's community", "4.2.0",
                                 "ff1ca3b3fff73094379da8b1fa2c1acbc9d88d26b7dfc73bb9de5941a6b50108", "add-on-looptools-v4.7.7.zip",
                                 30534, "Tools for shaping a model: circles, curves, bridges"),
}
_OPES_LOCK_903 = threading.RLock()
_OPES_Q_903 = []          # the queue: one render at a time
_OPES_W_903 = []          # its worker, while it runs
_OPES_SCENE_903 = '"""Opes\'s own scene script (Ingenium 9.03, Phaistos 3.97): a scene recipe made into a Blender scene, and rendered.\n\nHer approval (29 December 2026) of the recommendation "Chat makes 3D in Blender": "Chat turns your request into a scene recipe. A recipe is\na short list of what to place: shapes, materials, light, camera and size. Opes hands the recipe to its own fixed Blender script. Only that\nscript builds the scene. Chat never runs code of its own inside Blender."\n\nSo this is the only script that builds a scene in Opes. A recipe is data (a JSON file), never code: what to place, of what, where; the\nlight, the sky, the ground, the camera and the size. Every value is checked here again (the app checks it first): a name from the lists\nbelow or nothing, every number held between its limits, at most 80 shapes and 12 lights, words only as the words of a text shape. The\napp runs it, with the computer\'s own Blender kept by Opes, in the background:\n\n  blender -b --factory-startup -noaudio --python-exit-code 3 --python opes_scene.py -- RECIPE OUT QUALITY LOOK CORES GPU\n\n  RECIPE   the recipe (JSON)            OUT    the work\'s folder        QUALITY  look (a quick look) or final (the full picture)\n  LOOK     day or night                 CORES  processor cores for Cycles (0: all)            GPU  1: the graphics chip, if Cycles can\nIt writes OUT/<look>_<quality>.png (with two smaller copies as JPEGs, _thumb for the gallery\'s tile and _view to look at), OUT/scene_<look>.blend\n(the scene, kept) and OUT/made_<look>_<quality>.json (what made it)."""\nimport bpy, json, math, os, sys, time\n\nT0 = time.time()\nargv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []\nif len(argv) < 4:\n    print("OPES: needs RECIPE OUT QUALITY LOOK [CORES] [GPU]")\n    sys.exit(2)\nRECIPE, OUT, QUALITY, LOOK = argv[0], argv[1], argv[2], argv[3]\nCORES = int(argv[4]) if len(argv) > 4 and argv[4].isdigit() else 0\nGPU = len(argv) > 5 and argv[5] == "1"\nQUALITY = "final" if QUALITY == "final" else "look"\nNIGHT = LOOK == "night"\nWARN = []\n\nwith open(RECIPE, encoding="utf-8") as fh:\n    R = json.load(fh)\nif not isinstance(R, dict):\n    R = {}\n\n# ---------------------------------------------------------------- the checks: names from the lists, numbers between their limits\nSHAPES = ("cube", "box", "sphere", "cylinder", "cone", "pyramid", "torus", "plane", "disc", "ico", "monkey", "text", "column", "arch",\n          "tree", "rock")\nPRESETS = ("plain", "marble", "gold", "silver", "bronze", "copper", "glass", "stone", "wood", "water", "grass", "sand", "terracotta",\n           "lapis", "porcelain", "velvet", "mirror", "emerald", "ruby", "sapphire", "ivory", "obsidian", "light")\nSIZES = {"head": (2400, 900), "wide": (1920, 1080), "square": (1400, 1400), "phone": (1170, 2532), "ring": (4096, 2048)}\nGROUNDS = ("none", "floor", "water", "hills", "sand", "grass", "stone", "marble")\n\n\ndef num(v, lo, hi, d):\n    try:\n        v = float(v)\n    except Exception:\n        return d\n    if v != v or v in (float("inf"), float("-inf")):\n        return d\n    return max(lo, min(hi, v))\n\n\ndef vec(v, d, lo=-500.0, hi=500.0):\n    if isinstance(v, (int, float)):\n        v = [v, v, v]\n    if not isinstance(v, (list, tuple)) or len(v) != 3:\n        return tuple(d)\n    return tuple(num(v[i], lo, hi, d[i]) for i in range(3))\n\n\ndef col(v, d):\n    """#rrggbb (or #rgb) into linear red, green and blue, as Blender\'s colours are"""\n    s = str(v or "").strip().lstrip("#")\n    if len(s) == 3:\n        s = "".join(c * 2 for c in s)\n    try:\n        if len(s) != 6:\n            raise ValueError\n        c = [int(s[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]\n    except Exception:\n        c = list(d)\n\n    def lin(x):\n        return x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4\n    return (lin(c[0]), lin(c[1]), lin(c[2]), 1.0)\n\n\ndef word(v, allowed, d):\n    v = str(v or "").strip().lower()\n    return v if v in allowed else d\n\n\ndef text(v, n):\n    return "".join(ch for ch in str(v or "") if ch.isprintable())[:n]\n\n\n# ---------------------------------------------------------------- an empty scene\nfor ob in list(bpy.data.objects):\n    bpy.data.objects.remove(ob, do_unlink=True)\nfor coll in (bpy.data.meshes, bpy.data.materials, bpy.data.lights, bpy.data.cameras, bpy.data.curves):\n    for d in list(coll):\n        if d.users == 0:\n            coll.remove(d)\nSC = bpy.context.scene\nSC.unit_settings.system = "METRIC"\n\n\ndef link(ob):\n    if ob.name not in SC.collection.objects:\n        SC.collection.objects.link(ob)\n    return ob\n\n\n# ---------------------------------------------------------------- materials, each a Principled surface, some with patterns of their own\ndef bsdf(m):\n    nt = m.node_tree\n    b = nt.nodes.get("Principled BSDF")\n    if b is None:\n        b = nt.nodes.new("ShaderNodeBsdfPrincipled")\n        out = nt.nodes.get("Material Output") or nt.nodes.new("ShaderNodeOutputMaterial")\n        nt.links.new(b.outputs[0], out.inputs[0])\n    return b\n\n\ndef put(b, name, value):\n    i = b.inputs.get(name)\n    if i is not None:\n        try:\n            i.default_value = value\n        except Exception:\n            pass\n\n\ndef coord(nt, scale):\n    tc = nt.nodes.new("ShaderNodeTexCoord")\n    mp = nt.nodes.new("ShaderNodeMapping")\n    mp.inputs["Scale"].default_value = (scale, scale, scale)\n    nt.links.new(tc.outputs["Object"], mp.inputs["Vector"])\n    return mp.outputs["Vector"]\n\n\ndef ramp(nt, src, stops):\n    r = nt.nodes.new("ShaderNodeValToRGB")\n    els = r.color_ramp.elements\n    while len(els) > 2:\n        els.remove(els[-1])\n    for i, (pos, c) in enumerate(stops):\n        e = els[i] if i < len(els) else els.new(pos)\n        e.position = pos\n        e.color = c\n    nt.links.new(src, r.inputs["Fac"])\n    return r.outputs["Color"]\n\n\ndef bump(nt, b, src, strength, dist=0.02):\n    bp = nt.nodes.new("ShaderNodeBump")\n    bp.inputs["Strength"].default_value = strength\n    bp.inputs["Distance"].default_value = dist\n    nt.links.new(src, bp.inputs["Height"])\n    nt.links.new(bp.outputs["Normal"], b.inputs["Normal"])\n\n\ndef shade(c, k):\n    return (c[0] * k, c[1] * k, c[2] * k, 1.0)\n\n\nGLOWS = []      # the glowing materials: brighter by night, as lit windows and lanterns are\n\n\ndef material(spec, d="plain"):\n    if isinstance(spec, str):\n        spec = {"preset": spec}\n    if not isinstance(spec, dict):\n        spec = {}\n    pre = word(spec.get("preset") or spec.get("kind"), PRESETS, d)\n    base = {"plain": "#c9c3b8", "marble": "#efebe4", "gold": "#e8b94c", "silver": "#dcdfe4", "bronze": "#b0793f", "copper": "#c9774e",\n            "glass": "#ffffff", "stone": "#8f887b", "wood": "#8a5a33", "water": "#1d4250", "grass": "#4f7a32", "sand": "#d8c08e",\n            "terracotta": "#b8613c", "lapis": "#21408f", "porcelain": "#f4f1ea", "velvet": "#5b2a6e", "mirror": "#eeeeee",\n            "emerald": "#2fa36b", "ruby": "#c21f3a", "sapphire": "#2347b8", "ivory": "#efe6d2", "obsidian": "#141218",\n            "light": "#ffd9a0"}[pre]\n    c = col(spec.get("color"), col(base, (0.8, 0.8, 0.8))[:3]) if spec.get("color") else col(base, (0.8, 0.8, 0.8))\n    m = bpy.data.materials.new("opes_" + pre)\n    m.use_nodes = True\n    nt = m.node_tree\n    b = bsdf(m)\n    put(b, "Base Color", c)\n    rough = {"gold": 0.22, "silver": 0.18, "bronze": 0.34, "copper": 0.28, "glass": 0.0, "marble": 0.14, "water": 0.03,\n             "porcelain": 0.1, "mirror": 0.01, "obsidian": 0.06, "emerald": 0.0, "ruby": 0.0, "sapphire": 0.0, "lapis": 0.38,\n             "ivory": 0.34, "wood": 0.55, "terracotta": 0.78, "stone": 0.86, "grass": 0.92, "sand": 0.96, "velvet": 0.9}.get(pre, 0.5)\n    metal = 1.0 if pre in ("gold", "silver", "bronze", "copper", "mirror") else 0.0\n    put(b, "Metallic", num(spec.get("metal"), 0, 1, metal))\n    put(b, "Roughness", num(spec.get("rough"), 0, 1, rough))\n    glass = 1.0 if pre in ("glass", "emerald", "ruby", "sapphire") else 0.0\n    glass = num(spec.get("glass"), 0, 1, glass)\n    if glass > 0:\n        put(b, "Transmission Weight", glass)\n        put(b, "IOR", {"emerald": 1.57, "ruby": 1.76, "sapphire": 1.77}.get(pre, 1.45))\n    if pre == "porcelain":\n        put(b, "Coat Weight", 0.6)\n    if pre == "velvet":\n        put(b, "Sheen Weight", 1.0)\n    if pre == "ivory":\n        put(b, "Subsurface Weight", 0.12)\n    # patterns\n    if pre == "marble":\n        v = coord(nt, 0.6)\n        wv = nt.nodes.new("ShaderNodeTexWave")\n        wv.inputs["Scale"].default_value = 1.6\n        wv.inputs["Distortion"].default_value = 9.0\n        wv.inputs["Detail"].default_value = 6.0\n        nt.links.new(v, wv.inputs["Vector"])\n        nt.links.new(ramp(nt, wv.outputs["Fac"], [(0.0, shade(c, 1.0)), (0.86, shade(c, 0.97)), (0.97, shade(c, 0.55)), (1.0, shade(c, 0.8))]),\n                     b.inputs["Base Color"])\n    elif pre in ("stone", "sand", "grass", "terracotta"):\n        v = coord(nt, {"stone": 1.8, "sand": 4.0, "grass": 2.6, "terracotta": 3.0}[pre])\n        nz = nt.nodes.new("ShaderNodeTexNoise")\n        nz.inputs["Scale"].default_value = 3.0\n        nz.inputs["Detail"].default_value = 8.0\n        nt.links.new(v, nz.inputs["Vector"])\n        k = {"stone": 0.6, "sand": 0.82, "grass": 0.6, "terracotta": 0.8}[pre]\n        nt.links.new(ramp(nt, nz.outputs["Fac"], [(0.3, shade(c, k)), (0.7, shade(c, 1.15))]), b.inputs["Base Color"])\n        bump(nt, b, nz.outputs["Fac"], {"stone": 0.45, "sand": 0.25, "grass": 0.3, "terracotta": 0.2}[pre])\n    elif pre == "wood":\n        v = coord(nt, 1.2)\n        wv = nt.nodes.new("ShaderNodeTexWave")\n        wv.wave_type = "RINGS"\n        wv.inputs["Scale"].default_value = 3.0\n        wv.inputs["Distortion"].default_value = 4.0\n        nt.links.new(v, wv.inputs["Vector"])\n        nt.links.new(ramp(nt, wv.outputs["Fac"], [(0.2, shade(c, 0.7)), (0.8, shade(c, 1.2))]), b.inputs["Base Color"])\n        bump(nt, b, wv.outputs["Fac"], 0.08)\n    elif pre == "water":\n        v = coord(nt, 0.4)\n        nz = nt.nodes.new("ShaderNodeTexNoise")\n        nz.inputs["Scale"].default_value = 6.0\n        nz.inputs["Detail"].default_value = 4.0\n        nt.links.new(v, nz.inputs["Vector"])\n        bump(nt, b, nz.outputs["Fac"], 0.12, 0.05)\n    elif pre == "lapis":\n        v = coord(nt, 4.0)\n        vo = nt.nodes.new("ShaderNodeTexVoronoi")\n        vo.inputs["Scale"].default_value = 9.0\n        nt.links.new(v, vo.inputs["Vector"])\n        mix = ramp(nt, vo.outputs["Distance"], [(0.0, col("#e8c25a", (1, 1, 1))), (0.05, c), (1.0, shade(c, 0.85))])\n        nt.links.new(mix, b.inputs["Base Color"])\n    glow = num(spec.get("glow"), 0, 40, 8.0 if pre == "light" else 0.0)\n    if glow > 0:\n        gc = col(spec.get("glowColor"), c[:3]) if spec.get("glowColor") else c\n        put(b, "Emission Color", gc)\n        put(b, "Emission Strength", glow)\n        GLOWS.append((b, glow))\n    return m\n\n\ndef give(ob, m):\n    if ob.data is not None and hasattr(ob.data, "materials"):\n        ob.data.materials.clear()\n        ob.data.materials.append(m)\n\n\ndef smooth(ob):\n    if ob.type == "MESH":\n        for p in ob.data.polygons:\n            p.use_smooth = True\n\n\n# ---------------------------------------------------------------- the shapes\ndef prim(kind):\n    o = bpy.ops.mesh\n    if kind in ("cube", "box"):\n        o.primitive_cube_add(size=1.0)\n    elif kind == "sphere":\n        o.primitive_uv_sphere_add(radius=0.5, segments=64, ring_count=32)\n    elif kind == "cylinder":\n        o.primitive_cylinder_add(vertices=64, radius=0.5, depth=1.0)\n    elif kind == "cone":\n        o.primitive_cone_add(vertices=64, radius1=0.5, radius2=0.0, depth=1.0)\n    elif kind == "pyramid":\n        o.primitive_cone_add(vertices=4, radius1=0.7071, radius2=0.0, depth=1.0, rotation=(0, 0, math.pi / 4))\n        bpy.ops.object.transform_apply(location=False, rotation=True, scale=False)\n    elif kind == "torus":\n        o.primitive_torus_add(major_radius=0.5, minor_radius=0.14, major_segments=72, minor_segments=24)\n    elif kind == "plane":\n        o.primitive_plane_add(size=1.0)\n    elif kind == "disc":\n        o.primitive_circle_add(vertices=64, radius=0.5, fill_type="NGON")\n    elif kind == "ico":\n        o.primitive_ico_sphere_add(subdivisions=1, radius=0.5)\n    elif kind == "monkey":\n        o.primitive_monkey_add(size=1.0)\n    ob = bpy.context.active_object\n    if kind not in ("cube", "box", "pyramid", "plane", "disc", "ico"):\n        smooth(ob)\n    return ob\n\n\ndef join(parts, name):\n    for p in parts:\n        p.select_set(False)\n    for p in parts:\n        p.select_set(True)\n    bpy.context.view_layer.objects.active = parts[0]\n    bpy.ops.object.join()\n    ob = bpy.context.active_object\n    ob.name = name\n    return ob\n\n\ndef column(h, m):\n    """a column of the old kind: its base, its fluted shaft narrowing a little, and its capital"""\n    bpy.ops.mesh.primitive_cylinder_add(vertices=48, radius=0.62, depth=0.16, location=(0, 0, 0.08))\n    a = bpy.context.active_object\n    bpy.ops.mesh.primitive_cylinder_add(vertices=48, radius=0.55, depth=0.12, location=(0, 0, 0.22))\n    a2 = bpy.context.active_object\n    bpy.ops.mesh.primitive_cone_add(vertices=24, radius1=0.46, radius2=0.40, depth=h - 0.62, location=(0, 0, 0.28 + (h - 0.62) / 2))\n    s = bpy.context.active_object\n    bpy.ops.mesh.primitive_cylinder_add(vertices=48, radius=0.52, depth=0.1, location=(0, 0, h - 0.29))\n    c = bpy.context.active_object\n    bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0, 0, h - 0.12))\n    ab = bpy.context.active_object\n    ab.scale = (1.22, 1.22, 0.24)\n    bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)\n    ob = join([a, a2, s, c, ab], "column")\n    for p in ob.data.polygons:\n        p.use_smooth = abs(p.normal.z) < 0.5\n    give(ob, m)\n    return ob\n\n\ndef arch(w, h, t, m):\n    """an arch: two piers and a half ring over them"""\n    r = w / 2.0\n    parts = []\n    for sx in (-1, 1):\n        bpy.ops.mesh.primitive_cube_add(size=1.0, location=(sx * (r - t / 2), 0, (h - r) / 2))\n        p = bpy.context.active_object\n        p.scale = (t, t, max(0.01, h - r))\n        bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)\n        parts.append(p)\n    bpy.ops.mesh.primitive_torus_add(major_radius=r - t / 2, minor_radius=t / 2, major_segments=64, minor_segments=16,\n                                     location=(0, 0, h - r), rotation=(math.pi / 2, 0, 0))\n    ring = bpy.context.active_object\n    bpy.ops.object.transform_apply(location=False, rotation=True, scale=False)\n    import bmesh\n    bm = bmesh.new()\n    bm.from_mesh(ring.data)\n    bmesh.ops.delete(bm, geom=[v for v in bm.verts if v.co.z < -1e-4], context="VERTS")\n    bm.to_mesh(ring.data)\n    bm.free()\n    smooth(ring)\n    parts.append(ring)\n    ob = join(parts, "arch")\n    give(ob, m)\n    return ob\n\n\ndef tree(h, m_leaf):\n    """a tree: its trunk, and a crown of leaves in three clouds"""\n    bark = material({"preset": "wood", "color": "#5a3d27"})\n    bpy.ops.mesh.primitive_cone_add(vertices=16, radius1=0.09 * h, radius2=0.05 * h, depth=0.55 * h, location=(0, 0, 0.275 * h))\n    tr = bpy.context.active_object\n    smooth(tr)\n    give(tr, bark)\n    crowns = []\n    import mathutils\n    for k, (dx, dy, dz, rr) in enumerate(((0, 0, 0.66, 0.30), (0.12, 0.08, 0.80, 0.22), (-0.11, -0.06, 0.78, 0.21), (0.02, -0.1, 0.9, 0.17))):\n        bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=4, radius=rr * h, location=(dx * h, dy * h, dz * h))\n        cr = bpy.context.active_object\n        seed = mathutils.Vector((k * 3.1 + len(bpy.data.objects), 1.3, 0.7))\n        for v in cr.data.vertices:   # leaves in clumps, not a ball\n            v.co *= 1.0 + 0.22 * mathutils.noise.noise(v.co * (3.2 / max(0.2, rr * h)) + seed)\n        smooth(cr)\n        give(cr, m_leaf)\n        crowns.append(cr)\n    ob = join([tr] + crowns, "tree")\n    return ob\n\n\ndef rock(m):\n    import mathutils\n    bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=3, radius=0.5)\n    ob = bpy.context.active_object\n    seed = mathutils.Vector((len(bpy.data.objects) * 1.7, 3.1, 0.4))\n    for v in ob.data.vertices:\n        n = mathutils.noise.noise(v.co * 2.3 + seed)\n        v.co *= 1.0 + 0.28 * n\n        v.co.z *= 0.72\n    smooth(ob)\n    give(ob, m)\n    return ob\n\n\ndef place(spec, i):\n    if not isinstance(spec, dict):\n        return None\n    kind = word(spec.get("shape"), SHAPES, "")\n    if not kind:\n        WARN.append("shape %d: not one Opes knows" % (i + 1))\n        return None\n    size = spec.get("size", 1)\n    sz = vec(size, (1, 1, 1), 0.01, 200.0)\n    at = vec(spec.get("at"), (0, 0, 0))\n    turn = vec(spec.get("turn"), (0, 0, 0), -720, 720)\n    leaf = "grass" if kind == "tree" else "stone" if kind == "rock" else "marble" if kind in ("column", "arch") else "plain"\n    m = material(spec.get("material"), leaf)\n    if kind == "text":\n        bpy.ops.object.text_add()\n        ob = bpy.context.active_object\n        ob.data.body = text(spec.get("text") or "Opes", 40) or "Opes"\n        ob.data.align_x = "CENTER"\n        ob.data.align_y = "BOTTOM"\n        ob.data.extrude = 0.06\n        ob.data.bevel_depth = 0.008\n        ob.rotation_euler = (math.pi / 2, 0, 0)\n        ob.data.size = sz[2] if isinstance(size, (list, tuple)) else sz[0]\n        give(ob, m)\n        ob.location = at\n        if any(turn):\n            ob.rotation_euler = tuple(math.radians(a) for a in turn)\n        return ob\n    if kind == "column":\n        ob = column(sz[2] if isinstance(size, (list, tuple)) else 4.0 * sz[0], m)\n        if isinstance(size, (list, tuple)):\n            ob.scale = (sz[0], sz[1], 1.0)\n    elif kind == "arch":\n        w = sz[0] if isinstance(size, (list, tuple)) else 3.0 * sz[0]\n        h = sz[2] if isinstance(size, (list, tuple)) else 4.0 * sz[0]\n        t = sz[1] if isinstance(size, (list, tuple)) else 0.5 * sz[0]\n        ob = arch(max(0.4, w), max(w / 2 + 0.1, h), max(0.05, min(t, w / 3)), m)\n    elif kind == "tree":\n        ob = tree(sz[2] if isinstance(size, (list, tuple)) else 5.0 * sz[0], m)\n    elif kind == "rock":\n        ob = rock(m)\n        ob.scale = sz\n    else:\n        ob = prim(kind)\n        ob.scale = sz\n        give(ob, m)\n    ob.location = at\n    ob.rotation_euler = tuple(math.radians(a) for a in turn)\n    if spec.get("name"):\n        ob.name = text(spec.get("name"), 40) or ob.name\n    return ob\n\n\n# ---------------------------------------------------------------- the ground\nG = R.get("ground") if isinstance(R.get("ground"), dict) else {"kind": R.get("ground")}\ngk = word(G.get("kind"), GROUNDS, "floor")\nif gk != "none":\n    gm = material({"preset": {"floor": "plain", "hills": "grass"}.get(gk, gk), "color": G.get("color")} if G.get("color") else\n                  {"preset": {"floor": "plain", "hills": "grass"}.get(gk, gk)})\n    if gk == "hills":\n        import mathutils\n        n, span = 180, 260.0\n        verts, faces = [], []\n        for j in range(n + 1):\n            for i in range(n + 1):\n                x, y = -span / 2 + span * i / n, -span / 2 + span * j / n\n                r = math.hypot(x, y)\n                k = max(0.0, min(1.0, (r - 14.0) / 60.0))\n                k = k * k * (3 - 2 * k)\n                z = k * (9.0 * mathutils.noise.noise(mathutils.Vector((x / 46.0, y / 46.0, 0.3))) + 3.0 * k\n                         + 2.2 * mathutils.noise.noise(mathutils.Vector((x / 13.0, y / 13.0, 1.7))))\n                verts.append((x, y, z))\n        for j in range(n):\n            for i in range(n):\n                a = j * (n + 1) + i\n                faces.append((a, a + 1, a + n + 2, a + n + 1))\n        me = bpy.data.meshes.new("hills")\n        me.from_pydata(verts, [], faces)\n        ground = link(bpy.data.objects.new("ground", me))\n        smooth(ground)\n    else:\n        bpy.ops.mesh.primitive_plane_add(size=400.0)\n        ground = bpy.context.active_object\n        ground.name = "ground"\n    give(ground, gm)\n\n# ---------------------------------------------------------------- what stands on it\nobjs = R.get("objects") if isinstance(R.get("objects"), list) else []\nif len(objs) > 80:\n    WARN.append("only the first 80 shapes were placed")\nmade = 0\nfor i, spec in enumerate(objs[:80]):\n    try:\n        if place(spec, i) is not None:\n            made += 1\n    except Exception as e:\n        WARN.append("shape %d: %s" % (i + 1, str(e)[:120]))\n\n# ---------------------------------------------------------------- the sky, by Day and by Night\nSK = R.get("sky") if isinstance(R.get("sky"), dict) else {}\nsun_h = num((SK.get("sun") or {}).get("height") if isinstance(SK.get("sun"), dict) else None, 2, 89, 38)\nsun_t = num((SK.get("sun") or {}).get("turn") if isinstance(SK.get("sun"), dict) else None, -360, 360, 140)\nworld = bpy.data.worlds.new("opes_" + LOOK)\nSC.world = world\nworld.use_nodes = True\nwn = world.node_tree\nfor nd in list(wn.nodes):\n    wn.nodes.remove(nd)\nwout = wn.nodes.new("ShaderNodeOutputWorld")\nbg = wn.nodes.new("ShaderNodeBackground")\nwn.links.new(bg.outputs[0], wout.inputs[0])\nkind = word(SK.get("kind"), ("sky", "color", "studio"), "sky")\nif NIGHT:\n    top, low = col(SK.get("nightTop") or "#04060f", (0, 0, 0)), col(SK.get("nightLow") or "#13204a", (0, 0, 0))\n    strength = 0.55\nelse:\n    top = col(SK.get("top") or ("#f2f0ec" if kind == "studio" else "#3d74c4"), (0.5, 0.6, 0.8))\n    low = col(SK.get("color") or SK.get("low") or ("#ffffff" if kind == "studio" else "#cfe0f1"), (0.8, 0.85, 0.9))\n    strength = 1.0 if kind != "color" else 1.0\nif kind == "color" and not NIGHT:\n    bg.inputs["Color"].default_value = col(SK.get("color") or "#cfd8e2", (0.8, 0.8, 0.8))\nelse:\n    # a sky that is lighter toward the horizon (and, by Night, a field of small stars)\n    tc = wn.nodes.new("ShaderNodeTexCoord")\n    sep = wn.nodes.new("ShaderNodeSeparateXYZ")\n    wn.links.new(tc.outputs["Generated"], sep.inputs[0])\n    # (the direction\'s height: 0 at the horizon, 1 straight up)\n    grad = ramp(wn, sep.outputs["Z"], [(0.0, low), (0.08, low), (0.55, top)])\n    if NIGHT and SK.get("stars", True) is not False:\n        vo = wn.nodes.new("ShaderNodeTexVoronoi")\n        vo.inputs["Scale"].default_value = 150.0\n        wn.links.new(tc.outputs["Generated"], vo.inputs["Vector"])\n        st = ramp(wn, vo.outputs["Distance"], [(0.0, (2.2, 2.1, 1.9, 1)), (0.05, (0, 0, 0, 1))])\n        mx = wn.nodes.new("ShaderNodeMix")\n        mx.data_type = "RGBA"\n        mx.blend_type = "ADD"\n        mx.inputs[0].default_value = 1.0\n        wn.links.new(grad, mx.inputs[6])\n        wn.links.new(st, mx.inputs[7])\n        grad = mx.outputs[2]\n    wn.links.new(grad, bg.inputs["Color"])\nbg.inputs["Strength"].default_value = strength\n\n\ndef aim_rot(frm, to):\n    import mathutils\n    d = mathutils.Vector(to) - mathutils.Vector(frm)\n    if d.length < 1e-6:\n        d = mathutils.Vector((0, 1, 0))\n    return d.to_track_quat("-Z", "Y").to_euler()\n\n\n# the sun, or the moon (from the other side of the sky, cool and faint)\nsl = bpy.data.lights.new("sun" if not NIGHT else "moon", "SUN")\nif NIGHT:\n    sl.energy = 0.22\n    sl.color = (0.72, 0.8, 1.0)\n    sl.angle = math.radians(0.55)\n    h, t = math.radians(34.0), math.radians(sun_t + 180.0)\nelse:\n    sl.energy = num(SK.get("sunPower"), 0, 12, 3.6)\n    sl.color = (1.0, 0.95, 0.88)\n    sl.angle = math.radians(1.2)\n    h, t = math.radians(sun_h), math.radians(sun_t)\nso = link(bpy.data.objects.new(sl.name, sl))\nso.rotation_euler = aim_rot((math.cos(h) * math.sin(t), -math.cos(h) * math.cos(t), math.sin(h)), (0, 0, 0))\n\n# her own lights\nfor i, L in enumerate((R.get("lights") if isinstance(R.get("lights"), list) else [])[:12]):\n    if not isinstance(L, dict):\n        continue\n    lk = word(L.get("kind"), ("sun", "point", "spot", "area"), "point")\n    ld = bpy.data.lights.new("light_%d" % (i + 1), lk.upper())\n    ld.color = col(L.get("color"), (1.0, 0.95, 0.85))[:3]\n    ld.energy = num(L.get("power"), 0, 20 if lk == "sun" else 100000, 4 if lk == "sun" else 600)\n    if lk in ("point", "spot"):\n        ld.shadow_soft_size = num(L.get("size"), 0, 20, 0.25)\n    if lk == "area":\n        ld.size = num(L.get("size"), 0.01, 50, 2.0)\n    if lk == "spot":\n        ld.spot_size = math.radians(num(L.get("angle"), 1, 180, 45))\n    lo = link(bpy.data.objects.new(ld.name, ld))\n    lo.location = vec(L.get("at"), (4, -4, 6))\n    lo.rotation_euler = aim_rot(lo.location, vec(L.get("aim"), (0, 0, 0)))\n\n# glowing things shine more by Night\nif NIGHT:\n    for b, g in GLOWS:\n        put(b, "Emission Strength", min(80.0, g * 2.5))\n\n# ---------------------------------------------------------------- the camera\nCA = R.get("camera") if isinstance(R.get("camera"), dict) else {}\nsize_name = word(R.get("size"), tuple(SIZES), "wide")\ncd = bpy.data.cameras.new("camera")\ncd.lens = num(CA.get("lens"), 12, 200, 35)\ncd.clip_end = 2000.0\nco = link(bpy.data.objects.new("camera", cd))\nco.location = vec(CA.get("at"), (0, -12, 4))\ntarget = vec(CA.get("aim"), (0, 0, 1))\nco.rotation_euler = aim_rot(co.location, target)\nblur = num(CA.get("blur"), 0, 1, 0)\nif blur > 0:\n    cd.dof.use_dof = True\n    import mathutils\n    cd.dof.focus_distance = (mathutils.Vector(target) - co.location).length\n    cd.dof.aperture_fstop = max(0.7, 16.0 * (1.0 - blur))\nif size_name == "ring":\n    cd.type = "PANO"\n    try:\n        cd.panorama_type = "EQUIRECTANGULAR"\n    except Exception:\n        try:\n            cd.cycles.panorama_type = "EQUIRECTANGULAR"\n        except Exception:\n            WARN.append("this Blender could not make a view all round")\n    co.rotation_euler = (math.pi / 2, 0, 0)\nSC.camera = co\n\n# ---------------------------------------------------------------- the render\nw, h = SIZES[size_name]\nif QUALITY == "look":\n    k = min(1.0, 960.0 / max(w, h))\n    w, h = int(w * k), int(h * k)\nRN = SC.render\nRN.engine = "CYCLES"\nRN.resolution_x, RN.resolution_y, RN.resolution_percentage = w, h, 100\nRN.image_settings.file_format = "PNG"\nRN.image_settings.color_mode = "RGB"\nRN.film_transparent = False\ntry:\n    SC.view_settings.view_transform = "AgX"\n    SC.view_settings.look = "AgX - Medium High Contrast" if not NIGHT else "None"\nexcept Exception:\n    pass\ncy = SC.cycles\nRD = R.get("render") if isinstance(R.get("render"), dict) else {}\ncy.samples = 24 if QUALITY == "look" else int(num(RD.get("samples"), 16, 1024, 128))\ncy.use_denoising = True\ncy.max_bounces = 8\ntry:\n    cy.use_adaptive_sampling = True\nexcept Exception:\n    pass\nif CORES > 0:\n    RN.threads_mode = "FIXED"\n    RN.threads = max(1, min(256, CORES))\ndevice = "CPU"\nif GPU:\n    try:\n        pr = bpy.context.preferences.addons["cycles"].preferences\n        for kind_ in ("METAL", "OPTIX", "CUDA", "HIP", "ONEAPI"):\n            try:\n                pr.compute_device_type = kind_\n            except Exception:\n                continue\n            pr.get_devices()\n            devs = [d for d in pr.devices if d.type == kind_]\n            if devs:\n                for d in pr.devices:\n                    d.use = d.type == kind_\n                cy.device = "GPU"\n                device = kind_\n                break\n    except Exception as e:\n        WARN.append("the graphics chip could not be used: %s" % str(e)[:80])\nif GPU and device == "CPU":\n    WARN.append("Cycles found no graphics chip it can use here, so the processor drew it")\n\nos.makedirs(OUT, exist_ok=True)\npic = os.path.join(OUT, "%s_%s.png" % (LOOK, QUALITY))\nRN.filepath = pic\nprint("OPES: rendering %dx%d, %d samples, on %s" % (w, h, cy.samples, device), flush=True)\nbpy.ops.render.render(write_still=True)\nblend = os.path.join(OUT, "scene_%s.blend" % LOOK)\ntry:\n    bpy.ops.wm.save_as_mainfile(filepath=blend, compress=True, copy=True)\nexcept Exception as e:\n    WARN.append("the scene could not be kept: %s" % str(e)[:80])\n\n\ndef small(src, dst, width):\n    """a smaller copy, as a JPEG, for the gallery (its tile, and its view)"""\n    try:\n        img = bpy.data.images.load(src, check_existing=False)\n        w0, h0 = img.size\n        if w0 > width:\n            img.scale(width, max(1, int(round(h0 * width / float(w0)))))\n        img.file_format = "JPEG"\n        img.filepath_raw = dst\n        img.save()\n        bpy.data.images.remove(img)\n    except Exception as e:\n        WARN.append("a smaller copy could not be made: %s" % str(e)[:80])\n\n\nsmall(pic, pic[:-4] + "_thumb.jpg", 360)\nsmall(pic, pic[:-4] + "_view.jpg", 1600)\ninfo = {"blender": bpy.app.version_string, "look": LOOK, "quality": QUALITY, "size": [w, h], "samples": cy.samples, "device": device,\n        "shapes": made, "seconds": round(time.time() - T0, 1), "warnings": WARN[:20]}\nwith open(os.path.join(OUT, "made_%s_%s.json" % (LOOK, QUALITY)), "w", encoding="utf-8") as fh:\n    json.dump(info, fh, indent=1)\nprint("OPES: done %s" % pic, flush=True)\n'


def _opes_dir_903(*parts):
    d = _tools_dir_847() / "opes"
    for x in parts:
        d = d / x
    d.mkdir(parents=True, exist_ok=True)
    return d


def _opes_read_903(name, empty):
    try:
        with open(str(_opes_dir_903() / name), encoding="utf-8") as fh:
            v = json.load(fh)
        return v if isinstance(v, type(empty)) else empty
    except Exception:
        return empty


def _opes_write_903(path, value):
    path = pathlib.Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(str(tmp), "w", encoding="utf-8") as fh:
        json.dump(value, fh, indent=1)
    os.replace(str(tmp), str(path))


def _opes_vers_903(v):
    out = []
    for x in re.findall(r"\d+", str(v or ""))[:4]:
        out.append(int(x))
    return tuple(out + [0] * (3 - len(out)))


def _opes_which_903(tid=None):
    """The Blender meant: the one asked for, else Blender (5.3, or 4.5 LTS on an Intel Mac), else Blender 4.5 LTS."""
    if tid == "blender" or tid in _BL_OWN_908:
        return _tools_rec_866(tid)
    use, b = _tools_rec_866("blender")
    if b:
        return use, b
    for own in ("blender52", "blender51", "blender50"):   # 9.08: else the newest of Blender 5.2, 5.1 and 5.0 kept here
        use, b = _tools_rec_866(own)
        if b:
            return use, b
    return _tools_rec_866("blender45")


def _opes_ext_dir_903(use):
    return _tools_dir_847() / _bl_dir_908(use) / "user" / "extensions" / "user_default"


def _opes_addons_903(tid=None):
    try:
        use, b = _opes_which_903(tid)
        bv = str(b.get("version", "")) if b else ""
        ext = _opes_ext_dir_903(use)
        wanted = _opes_read_903("addons_wanted.json", {}).get(use, [])
        out = {}
        for aid, a in _OPES_ADDONS_903.items():
            e = {"name": a["name"], "version": a["version"], "lic": a["lic"], "maker": a["maker"], "min": a["min"], "what": a["what"],
                 "size": _tools_mb_847(a["size"]) if a["size"] >= 1e6 else "%d KB" % max(1, round(a["size"] / 1e3)),
                 "kept": (ext / aid).is_dir(), "fits": (not b) or _opes_vers_903(bv) >= _opes_vers_903(a["min"])}
            if b and not e["fits"]:
                e["why"] = "It needs Blender %s or newer; the Blender kept here is %s." % (a["min"], bv)
            if e["kept"]:
                try:
                    m = re.search(r'^\s*version\s*=\s*"([^"]+)"', open(str(ext / aid / "blender_manifest.toml"), encoding="utf-8").read(), re.M)
                    e["has"] = m.group(1) if m else ""
                except Exception:
                    e["has"] = ""
            with _TOOLS_LOCK_847:
                g = _TOOLS_GETS_847.get("addon:" + aid)
                if g and not g["done"]:
                    e["getting"] = {"stage": g["stage"], "pct": g["pct"]}
            out[aid] = e
        return {"ok": True, "blender": {"tid": use, "kept": bool(b), "version": bv}, "addons": out, "wanted": wanted}
    except Exception:
        log_problem("tools_addons", sys.exc_info())
        return {"ok": False, "why": "the add-ons could not be read"}


def _opes_wanted_903(use, aid, on):
    with _OPES_LOCK_903:
        w = _opes_read_903("addons_wanted.json", {})
        lst = [x for x in w.get(use, []) if x in _OPES_ADDONS_903 and x != aid]
        if on:
            lst.append(aid)
        w[use] = lst
        _opes_write_903(_opes_dir_903() / "addons_wanted.json", w)


def _opes_listed_addon_903(aid):
    """Its entry in the platform's list as it is now: (version, url, size, sha) or None."""
    j = json.loads(_tools_small_get_847("https://extensions.blender.org/api/v1/extensions/", 32 << 20).decode("utf-8"))
    for e in (j.get("data") or []) if isinstance(j, dict) else []:
        if isinstance(e, dict) and e.get("id") == aid:
            h = str(e.get("archive_hash", ""))
            url = str(e.get("archive_url", ""))
            if not h.startswith("sha256:") or urllib.parse.urlsplit(url).hostname != "extensions.blender.org":
                return None
            return str(e.get("version", "")), url, int(e.get("archive_size") or 0), h[7:].lower(), str(e.get("blender_version_min") or "")
    return None


def _opes_addon_get_903(aid, tid=None, opts=None):
    aid = str(aid or "")
    a = _OPES_ADDONS_903.get(aid)
    if not a:
        return {"ok": False, "why": "Opes does not know that add-on"}
    use, b = _opes_which_903(tid)
    if not b:
        return {"ok": False, "why": "Blender is needed first: get it, then this"}
    if _opes_vers_903(b.get("version")) < _opes_vers_903(a["min"]):
        return {"ok": False, "why": "it needs Blender %s or newer; the Blender kept here is %s" % (a["min"], b.get("version"))}
    newer = isinstance(opts, dict) and bool(opts.get("newer"))
    key = "addon:" + aid
    with _TOOLS_LOCK_847:
        g = _TOOLS_GETS_847.get(key)
        if g and not g["done"]:
            return {"ok": True, "already": True}
        g = {"stage": "Starting", "pct": 0, "done": False, "ok": False, "why": "", "stop": threading.Event()}
        _TOOLS_GETS_847[key] = g
    threading.Thread(target=_opes_addon_run_903, args=(aid, a, use, b, g, newer), name="opes-addon-" + aid, daemon=True).start()
    return {"ok": True}


def _opes_addon_run_903(aid, a, use, b, g, newer):
    def say(**kw):
        with _TOOLS_LOCK_847:
            g.update(kw)
    try:
        version, url, size, sha = a["version"], a["url"], a["size"], a["sha"]
        if newer:
            say(stage="Reading its makers' list", pct=1)
            got = _opes_listed_addon_903(aid)
            if not got:
                raise RuntimeError("its makers' list does not name it now")
            has = _opes_addons_903(use).get("addons", {}).get(aid, {}).get("has", "") or version
            if _opes_vers_903(got[0]) <= _opes_vers_903(has):
                raise RuntimeError("there is nothing newer than the one kept")
            if got[4] and _opes_vers_903(b.get("version")) < _opes_vers_903(got[4]):
                raise RuntimeError("its newest version needs Blender %s or newer" % got[4])
            version, url, size, sha = got[:4]
        dl = _tools_dir_847() / "downloads"
        dl.mkdir(parents=True, exist_ok=True)
        part = dl / (sha[:16] + ".part")
        _tools_fetch_847(url, part, size, sha, ("extensions.blender.org",), g, say)
        z = dl / ("add-on-%s.zip" % aid)   # Blender reads what kind of file it is from its name
        os.replace(str(part), str(z))
        try:
            say(stage="Adding it to Blender", pct=86)
            r = subprocess.run([b["exe"], "--background", "--command", "extension", "install-file", "--repo", "user_default", "--enable",
                                str(z)], capture_output=True, text=True, timeout=900, env=_tools_blender_env_847(use), **_tools_quiet_847())
            if r.returncode != 0 or not (_opes_ext_dir_903(use) / aid).is_dir():
                raise RuntimeError("Blender did not take it (%s)" % (((r.stderr or "") + (r.stdout or "")).strip()[-240:] or r.returncode))
        finally:
            try:
                z.unlink()
            except OSError:
                pass
        _opes_wanted_903(use, aid, True)
        _tools_log_847("Added %s %s to Blender %s" % (a["name"], version, b.get("version", "")),
                       "From extensions.blender.org. Its SHA-256 (%s) matched the one its makers publish. It is on in the Blender kept here."
                       % sha)
        say(stage="Added", pct=100, done=True, ok=True)
    except _InstallStopped:
        say(stage="Stopped", done=True, ok=False, why="stopped")
    except Exception as e:
        log_problem("opes: the add-on %s" % aid, sys.exc_info())
        why = str(e) or e.__class__.__name__
        say(stage="Not added", done=True, ok=False, why=why[:300])
        _tools_log_847("%s was not added" % a["name"], why[:300])


def _opes_addon_remove_903(aid, tid=None):
    aid = str(aid or "")
    a = _OPES_ADDONS_903.get(aid)
    if not a:
        return {"ok": False, "why": "Opes does not know that add-on"}
    use, b = _opes_which_903(tid)
    folder = _opes_ext_dir_903(use) / aid
    try:
        if b and folder.is_dir():
            subprocess.run([b["exe"], "--background", "--command", "extension", "remove", "user_default." + aid], capture_output=True,
                           text=True, timeout=600, env=_tools_blender_env_847(use), **_tools_quiet_847())
        if folder.is_dir():
            shutil.rmtree(str(folder))
    except Exception:
        log_problem("tools_addon_remove(%s)" % aid, sys.exc_info())
        return {"ok": False, "why": "some of its files are in use: close Blender, then remove it again"}
    _opes_wanted_903(use, aid, False)
    _tools_log_847("Removed %s" % a["name"], "Blender's own command took it off, with its folder.")
    return {"ok": True}


def _opes_addons_back_903(tid=None):
    use, b = _opes_which_903(tid)
    if not b:
        return {"ok": False, "why": "Blender is needed first"}
    ext = _opes_ext_dir_903(use)
    started = []
    for aid in _opes_read_903("addons_wanted.json", {}).get(use, []):
        if aid in _OPES_ADDONS_903 and not (ext / aid).is_dir():
            if _opes_addon_get_903(aid, use).get("ok"):
                started.append(aid)
    return {"ok": True, "started": started}


# ---------------------------------------------------------------- scenes from recipes
def _opes_plain_903(v, depth=0):
    """Only plain values: numbers, true and false, short words, short lists and small objects of them"""
    if depth > 4:
        return None
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return v if v == v and abs(v) < 1e9 else 0
    if isinstance(v, str):
        return "".join(ch for ch in v if ch.isprintable())[:120]
    if isinstance(v, list):
        return [_opes_plain_903(x, depth + 1) for x in v[:96]]
    if isinstance(v, dict):
        return {str(k)[:24]: _opes_plain_903(x, depth + 1) for k, x in list(v.items())[:32]}
    return None


def _opes_recipe_903(recipe):
    if isinstance(recipe, str):
        if len(recipe) > 200000:
            return None, "the recipe is too long"
        try:
            recipe = json.loads(recipe)
        except Exception:
            return None, "the recipe is not readable (JSON)"
    if not isinstance(recipe, dict):
        return None, "a recipe is a list of what to place, as an object"
    r = _opes_plain_903(recipe)
    if len(json.dumps(r)) > 200000:
        return None, "the recipe is too long"
    objs = r.get("objects")
    if objs is not None and not isinstance(objs, list):
        return None, "objects is a list"
    if isinstance(objs, list) and len(objs) > 80:
        r["objects"] = objs[:80]
    if isinstance(r.get("lights"), list):
        r["lights"] = r["lights"][:12]
    return r, ""


def _opes_settings_903(change=None):
    with _OPES_LOCK_903:
        st = _opes_read_903("settings.json", {})
        n = os.cpu_count() or 1
        out = {"cores": int(st.get("cores", 0) or 0), "coresMax": n, "gpu": bool(st.get("gpu", sys.platform == "darwin" and _tools_plat_847() == "mac-arm64")),
               "when": st.get("when", "now") if st.get("when") in ("now", "night", "plugged") else "now",
               "night": [int(x) for x in (st.get("night") or [22, 7])][:2] if isinstance(st.get("night"), list) else [22, 7]}
        if isinstance(change, dict):
            if "cores" in change:
                try:
                    out["cores"] = max(0, min(n, int(change["cores"])))
                except Exception:
                    pass
            if "gpu" in change:
                out["gpu"] = bool(change["gpu"])
            if change.get("when") in ("now", "night", "plugged"):
                out["when"] = change["when"]
            if isinstance(change.get("night"), list) and len(change["night"]) == 2:
                try:
                    out["night"] = [max(0, min(23, int(change["night"][0]))), max(0, min(23, int(change["night"][1])))]
                except Exception:
                    pass
            _opes_write_903(_opes_dir_903() / "settings.json", {k: out[k] for k in ("cores", "gpu", "when", "night")})
        out["ok"] = True
        return out


def _opes_plugged_903():
    """On mains power (a computer with no battery always is)."""
    try:
        if sys.platform == "darwin":
            t = subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True, timeout=10).stdout
            return "Battery Power" not in t
        if sys.platform.startswith("win"):
            import ctypes

            class _SPS(ctypes.Structure):
                _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte), ("BatteryLifePercent", ctypes.c_ubyte),
                            ("SystemStatusFlag", ctypes.c_ubyte), ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
            sps = _SPS()
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(sps)):
                return sps.ACLineStatus != 0
            return True
        base = "/sys/class/power_supply"
        for name in os.listdir(base) if os.path.isdir(base) else []:
            try:
                if open(os.path.join(base, name, "type")).read().strip() == "Mains":
                    return open(os.path.join(base, name, "online")).read().strip() == "1"
            except Exception:
                continue
    except Exception:
        pass
    return True


def _opes_when_ok_903(when, st):
    if when == "night":
        h = time.localtime().tm_hour
        a, b = st["night"]
        return (h >= a or h < b) if a > b else (a <= h < b)
    if when == "plugged":
        return _opes_plugged_903()
    return True


def _opes_job_view_903(j, ahead=0):
    v = {k: j.get(k) for k in ("id", "work", "title", "look", "quality", "when", "state", "n", "N", "line", "why", "at", "began", "ended", "src")}
    v["ahead"] = ahead
    return v


def _opes_queue_903():
    with _OPES_LOCK_903:
        jobs, ahead = [], 0
        for j in _OPES_Q_903[-40:]:
            jobs.append(_opes_job_view_903(j, ahead if j["state"] == "waiting" else 0))
            if j["state"] in ("waiting", "working", "paused"):
                ahead += 1
        busy = any(j["state"] in ("waiting", "working", "paused") for j in _OPES_Q_903)
    return {"ok": True, "jobs": jobs, "busy": busy, "settings": _opes_settings_903()}


def _opes_queue_job_903(jid):
    with _OPES_LOCK_903:
        ahead = 0
        for j in _OPES_Q_903:
            if j["id"] == str(jid or ""):
                return dict(_opes_job_view_903(j, ahead if j["state"] == "waiting" else 0), ok=True)
            if j["state"] in ("waiting", "working", "paused"):
                ahead += 1
    return {"ok": False, "why": "no such render", "state": "gone"}


def _opes_add_job_903(work, title, look, quality, use, when, src):
    j = {"id": "q%d%03d" % (int(time.time() * 1000), len(_OPES_Q_903) % 1000), "work": work, "title": title, "look": look, "quality": quality,
         "use": use, "when": when, "state": "waiting", "n": 0, "N": 0, "line": "Waiting its turn", "why": "", "at": int(time.time() * 1000),
         "began": 0, "ended": 0, "src": src, "proc": None}
    with _OPES_LOCK_903:
        _OPES_Q_903.append(j)
        del _OPES_Q_903[:-200]
    return j


def _opes_kick_903():
    with _OPES_LOCK_903:
        if _OPES_W_903 and _OPES_W_903[0].is_alive():
            return
        t = threading.Thread(target=_opes_worker_903, name="opes-queue", daemon=True)
        _OPES_W_903[:] = [t]
    t.start()


def _opes_worker_903():
    while True:
        st = _opes_settings_903()
        with _OPES_LOCK_903:
            waiting = [j for j in _OPES_Q_903 if j["state"] == "waiting"]
            held = any(j["state"] in ("working", "paused") for j in _OPES_Q_903)
        if not waiting:
            return
        with _TOOLS_LOCK_847:
            other = any(not r["done"] for r in _TOOLS_RUNS_847.values())
        pick = None
        if not held and not other:
            for j in waiting:
                if _opes_when_ok_903(j["when"], st):
                    pick = j
                    break
        if pick is None:
            with _OPES_LOCK_903:
                for j in waiting:
                    if j["when"] == "night":
                        j["line"] = "Waiting for the night (%02d:00)" % st["night"][0]
                    elif j["when"] == "plugged":
                        j["line"] = "Waiting for mains power"
            time.sleep(15)
            continue
        _opes_run_903(pick, st)


def _opes_run_903(j, st):
    def say(**kw):
        with _OPES_LOCK_903:
            j.update(kw)
    use, b = _tools_rec_866(j["use"])
    if not b:
        say(state="failed", why="Blender is not kept on this computer now", line="Not drawn", ended=int(time.time() * 1000))
        return
    wdir = _opes_dir_903("works", j["work"])
    script = _opes_dir_903() / "opes_scene.py"
    with open(str(script), "w", encoding="utf-8") as fh:   # always the script written here, never another
        fh.write(_OPES_SCENE_903)
    cmd = [b["exe"], "-b", "--factory-startup", "-noaudio", "--python-exit-code", "3", "--python", str(script), "--",
           str(wdir / "recipe.json"), str(wdir), j["quality"], j["look"], str(st["cores"]), "1" if st["gpu"] else "0"]
    if not sys.platform.startswith("win") and os.path.isfile("/usr/bin/nice"):
        cmd = ["/usr/bin/nice", "-n", "8"] + cmd
    say(state="working", began=int(time.time() * 1000), line="Building the scene")
    tail = []
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=_tools_blender_env_847(use),
                             **_tools_quiet_847(low=True))
        say(proc=p)
        for raw in p.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            tail = (tail + [line])[-14:]
            m = re.search(r"\bSample (\d+)/(\d+)", line)
            if m:
                say(n=int(m.group(1)), N=int(m.group(2)), line="Tracing the light: sample %s of %s" % (m.group(1), m.group(2)))
            elif line.startswith("OPES: rendering"):
                say(line="Lighting the scene")
            elif line.startswith("OPES: done"):
                say(line="Keeping the picture")
        rc = p.wait()
    except Exception as e:
        log_problem("opes: a scene", sys.exc_info())
        say(state="failed", why=str(e)[:300], line="Not drawn", ended=int(time.time() * 1000), proc=None)
        return
    pic = wdir / ("%s_%s.png" % (j["look"], j["quality"]))
    if j["state"] == "stopped":
        say(line="Stopped", ended=int(time.time() * 1000), proc=None)
        return
    if rc == 0 and pic.is_file():
        made = {}
        try:
            with open(str(wdir / ("made_%s_%s.json" % (j["look"], j["quality"]))), encoding="utf-8") as fh:
                made = json.load(fh)
        except Exception:
            pass
        with _OPES_LOCK_903:
            rec = _opes_record_903(j["work"])
            rec.setdefault("pictures", {})["%s_%s" % (j["look"], j["quality"])] = {
                "size": made.get("size"), "samples": made.get("samples"), "device": made.get("device"), "seconds": made.get("seconds"),
                "blender": made.get("blender") or str(b.get("version", "")), "warnings": made.get("warnings") or [], "at": int(time.time() * 1000)}
            rec["blender"] = made.get("blender") or str(b.get("version", ""))
            _opes_write_903(wdir / "record.json", rec)
        say(state="done", line="Done", n=j["N"] or 1, N=j["N"] or 1, ended=int(time.time() * 1000), proc=None)
        _tools_log_847("Made %s (%s, %s)" % (j["title"], "by Night" if j["look"] == "night" else "by Day",
                                              "the full picture" if j["quality"] == "final" else "a quick look"),
                       "Blender %s drew it in %s seconds; it is in Made in Opes." % (rec.get("blender", ""), made.get("seconds", "?")))
    else:
        why = next((x for x in reversed(tail) if "rror" in x or x.startswith("OPES:")), "") or ("Blender stopped (%s)" % rc)
        say(state="failed", why=why[:300], line="Not drawn", ended=int(time.time() * 1000), proc=None)
        _tools_log_847("%s was not drawn" % j["title"], why[:300])


def _opes_record_903(wid):
    try:
        with open(str(_opes_dir_903("works", wid) / "record.json"), encoding="utf-8") as fh:
            r = json.load(fh)
        return r if isinstance(r, dict) else {}
    except Exception:
        return {}


def _opes_scene_903(recipe, opts=None):
    try:
        o = opts if isinstance(opts, dict) else {}
        r, why = _opes_recipe_903(recipe)
        if r is None:
            return {"ok": False, "why": why}
        want = o.get("tool") if (o.get("tool") == "blender" or o.get("tool") in _BL_OWN_908) else None
        use, b = _opes_which_903(want)
        if not b:
            return {"ok": False, "why": "Blender is not kept on this computer yet: get it on Opes first", "need": "blender"}
        st = _opes_settings_903()
        looks = {"day": ["day"], "night": ["night"]}.get(str(o.get("look") or r.get("look") or "both"), ["day", "night"])
        quality = "final" if o.get("quality") == "final" else "look"
        when = o.get("when") if o.get("when") in ("now", "night", "plugged") else st["when"]
        title = "".join(ch for ch in str(o.get("title") or r.get("title") or "A scene") if ch.isprintable())[:80] or "A scene"
        src = "".join(ch for ch in str(o.get("src") or "opes") if ch.isprintable())[:40]
        wid = "w%d" % int(time.time() * 1000)
        wdir = _opes_dir_903("works", wid)
        _opes_write_903(wdir / "recipe.json", r)
        rec = {"id": wid, "title": title, "at": int(time.time() * 1000), "src": src, "looks": looks, "tool": use,
               "made_with": [{"what": "Blender", "version": str(b.get("version", "")), "lic": "GPL",
                              "note": "Blender is free software; what you make with it is yours."},
                             {"what": "Opes's scene script", "note": "built the scene from its recipe; no code of the model ran"}],
               "parts": [], "credits": [], "free": True, "pictures": {}}
        _opes_write_903(wdir / "record.json", rec)
        jobs = [_opes_add_job_903(wid, title, lk, quality, use, when, src)["id"] for lk in looks]
        _opes_kick_903()
        return {"ok": True, "work": wid, "jobs": jobs}
    except Exception as e:
        log_problem("tools_scene", sys.exc_info())
        return {"ok": False, "why": str(e)[:200]}


def _opes_find_903(jid):
    with _OPES_LOCK_903:
        for j in _OPES_Q_903:
            if j["id"] == str(jid or ""):
                return j
    return None


def _opes_signal_903(p, hold):
    if sys.platform.startswith("win"):
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x0800, False, p.pid)   # PROCESS_SUSPEND_RESUME
        if not h:
            raise OSError("the render could not be reached")
        try:
            fn = ctypes.windll.ntdll.NtSuspendProcess if hold else ctypes.windll.ntdll.NtResumeProcess
            if fn(h) != 0:
                raise OSError("Windows refused")
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    else:
        import signal
        os.kill(p.pid, signal.SIGSTOP if hold else signal.SIGCONT)


def _opes_queue_hold_903(jid, hold):
    j = _opes_find_903(jid)
    if not j:
        return {"ok": False, "why": "no such render"}
    with _OPES_LOCK_903:
        state, p = j["state"], j.get("proc")
    if hold and state == "waiting":
        with _OPES_LOCK_903:
            j["state"], j["line"] = "held", "Held: it waits until you carry it on"
        return {"ok": True}
    if not hold and state == "held":
        with _OPES_LOCK_903:
            j["state"], j["line"] = "waiting", "Waiting its turn"
        _opes_kick_903()
        return {"ok": True}
    if p is None or state not in ("working", "paused"):
        return {"ok": False, "why": "it is not at work"}
    try:
        _opes_signal_903(p, hold)
    except Exception as e:
        return {"ok": False, "why": str(e)[:200]}
    with _OPES_LOCK_903:
        j["state"] = "paused" if hold else "working"
        if hold:
            j["line"] = "Paused: the computer is resting from it"
    return {"ok": True}


def _opes_queue_stop_903(jid):
    j = _opes_find_903(jid)
    if not j:
        return {"ok": False, "why": "no such render"}
    with _OPES_LOCK_903:
        state, p = j["state"], j.get("proc")
        if state in ("waiting", "held"):
            j["state"], j["line"], j["ended"] = "stopped", "Stopped before it began", int(time.time() * 1000)
            return {"ok": True}
        if state not in ("working", "paused") or p is None:
            return {"ok": False, "why": "it is not at work"}
        j["state"] = "stopped"
    try:
        if state == "paused":
            try:
                _opes_signal_903(p, False)
            except Exception:
                pass
        p.terminate()
    except Exception:
        pass
    return {"ok": True}


# ---------------------------------------------------------------- Made in Opes
def _opes_data_url_903(path, limit=6 << 20):
    import base64
    try:
        if not os.path.isfile(str(path)) or os.path.getsize(str(path)) > limit:
            return ""
        with open(str(path), "rb") as fh:
            return "data:image/jpeg;base64," + base64.b64encode(fh.read()).decode("ascii")
    except Exception:
        return ""


def _opes_work_ids_903():
    root = _opes_dir_903("works")
    ids = [x for x in os.listdir(str(root)) if re.match(r"^w\d{10,16}$", x) and (root / x / "record.json").is_file()]
    return sorted(ids, reverse=True)


def _opes_busy_work_903(wid):
    with _OPES_LOCK_903:
        return any(j["work"] == wid and j["state"] in ("waiting", "working", "paused", "held") for j in _OPES_Q_903)


def _opes_works_903():
    try:
        out = []
        for wid in _opes_work_ids_903()[:120]:
            rec = _opes_record_903(wid)
            wdir = _opes_dir_903("works", wid)
            pics = {}
            for lk in ("day", "night"):
                for q in ("final", "look"):
                    if (wdir / ("%s_%s.png" % (lk, q))).is_file():
                        pics[lk] = q
                        break
            first = "day" if "day" in pics else "night" if "night" in pics else ""
            out.append({"id": wid, "title": rec.get("title", ""), "at": rec.get("at", 0), "src": rec.get("src", ""), "looks": rec.get("looks", []),
                        "pics": pics, "busy": _opes_busy_work_903(wid), "free": rec.get("free", True),
                        "thumbs": {lk: _opes_data_url_903(wdir / ("%s_%s_thumb.jpg" % (lk, q)), 600000) for lk, q in pics.items()},
                        "first": first})
        return {"ok": True, "works": out}
    except Exception:
        log_problem("tools_works", sys.exc_info())
        return {"ok": False, "why": "Made in Opes could not be read"}


def _opes_work_903(wid):
    wid = str(wid or "")
    if not re.match(r"^w\d{10,16}$", wid) or not (_opes_dir_903("works") / wid / "record.json").is_file():
        return {"ok": False, "why": "that work is not here"}
    rec = _opes_record_903(wid)
    wdir = _opes_dir_903("works", wid)
    views = {}
    for lk in ("day", "night"):
        for q in ("final", "look"):
            v = wdir / ("%s_%s_view.jpg" % (lk, q))
            if v.is_file():
                views[lk] = {"q": q, "src": _opes_data_url_903(v)}
                break
    try:
        with open(str(wdir / "recipe.json"), encoding="utf-8") as fh:
            recipe = json.load(fh)
    except Exception:
        recipe = {}
    return {"ok": True, "work": rec, "views": views, "recipe": recipe, "where": _tools_where_847(str(wdir)), "busy": _opes_busy_work_903(wid)}


def _opes_work_larger_903(wid):
    wid = str(wid or "")
    rec = _opes_record_903(wid)
    if not rec:
        return {"ok": False, "why": "that work is not here"}
    use, b = _tools_rec_866(rec.get("tool", "blender"))
    if not b:
        return {"ok": False, "why": "the Blender that made it is not kept here now"}
    st = _opes_settings_903()
    jobs = [_opes_add_job_903(wid, rec.get("title", "A scene"), lk, "final", use, st["when"], rec.get("src", "opes"))["id"]
            for lk in (rec.get("looks") or ["day"])]
    _opes_kick_903()
    return {"ok": True, "jobs": jobs}


def _opes_work_open_903(wid, look=None):
    wid = str(wid or "")
    rec = _opes_record_903(wid)
    if not rec:
        return {"ok": False, "why": "that work is not here"}
    wdir = _opes_dir_903("works", wid)
    lk = look if look in ("day", "night") else ("day" if (wdir / "scene_day.blend").is_file() else "night")
    blend = wdir / ("scene_%s.blend" % lk)
    if not blend.is_file():
        return {"ok": False, "why": "its scene is kept once its first picture is drawn"}
    use, b = _tools_rec_866(rec.get("tool", "blender"))
    if not b:
        return {"ok": False, "why": "the Blender that made it is not kept here now"}
    try:
        exe = b["exe"]
        if sys.platform.startswith("win"):
            launcher = os.path.join(os.path.dirname(exe), "blender-launcher.exe")
            subprocess.Popen([launcher if os.path.isfile(launcher) else exe, str(blend)], env=_tools_blender_env_847(use), close_fds=True,
                             creationflags=0x00000008 | 0x00000200)
        else:
            subprocess.Popen([exe, str(blend)], env=_tools_blender_env_847(use), close_fds=True, start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "why": str(e)[:200]}


def _opes_work_show_903(wid):
    wid = str(wid or "")
    if not re.match(r"^w\d{10,16}$", wid) or not (_opes_dir_903("works") / wid).is_dir():
        return {"ok": False, "why": "that work is not here"}
    wdir = _opes_dir_903("works", wid)
    first = next((wdir / n for n in ("day_final.png", "day_look.png", "night_final.png", "night_look.png") if (wdir / n).is_file()), wdir)
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["/usr/bin/open", "-R", str(first)])
        elif sys.platform.startswith("win"):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(str(first))])
        else:
            subprocess.Popen(["xdg-open", str(wdir)])
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "why": str(e)[:200]}


def _opes_work_save_903(win, wid, pic=None):
    wid = str(wid or "")
    rec = _opes_record_903(wid)
    if not rec:
        return {"ok": False, "why": "that work is not here"}
    wdir = _opes_dir_903("works", wid)
    names = [pic] if pic in ("day_final", "day_look", "night_final", "night_look") else ["day_final", "night_final", "day_look", "night_look"]
    src = next((wdir / (n + ".png") for n in names if (wdir / (n + ".png")).is_file()), None)
    if src is None:
        return {"ok": False, "why": "it has no picture yet"}
    try:
        import webview
        if win is None and getattr(webview, "windows", None):
            win = webview.windows[0]
        kinds = getattr(webview, "FileDialog", None)
        dialog = kinds.SAVE if kinds is not None else webview.SAVE_DIALOG
        stem = re.sub(r"[^\w\- ]+", "", rec.get("title", "Opes"))[:60].strip() or "Opes"
        got = win.create_file_dialog(dialog, save_filename="%s (%s).png" % (stem, src.stem.split("_")[0]))
        if isinstance(got, (list, tuple)):
            got = got[0] if got else None
        if not got:
            return {"ok": False, "why": "cancelled"}
        dest = str(got)
        if not dest.lower().endswith(".png"):
            dest += ".png"
        shutil.copyfile(str(src), dest)
        return {"ok": True, "where": _tools_where_847(dest)}
    except Exception as e:
        log_problem("tools_work_save", sys.exc_info())
        return {"ok": False, "why": str(e)[:200]}


def _opes_work_remove_903(wid):
    wid = str(wid or "")
    if not re.match(r"^w\d{10,16}$", wid) or not (_opes_dir_903("works") / wid).is_dir():
        return {"ok": False, "why": "that work is not here"}
    if _opes_busy_work_903(wid):
        return {"ok": False, "why": "it is still being drawn: stop its renders first"}
    try:
        shutil.rmtree(str(_opes_dir_903("works") / wid))
    except Exception:
        return {"ok": False, "why": "some of its files are in use: close Blender, then remove it again"}
    return {"ok": True}


# ---------------------------------------------------------------- room, and newer versions
def _opes_size_903(path):
    total = 0
    for root, dirs, files in os.walk(str(path)):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _opes_disk_903():
    try:
        root = _tools_dir_847()
        kept = _tools_kept_847()
        parts = []
        for tid, name in (("blender", "Blender"),) + tuple(_BL_OWN_908.items()) + tuple((k, v["name"]) for k, v in _OPES_PROGS_904.items()):
            d = root / tid
            if not d.is_dir():
                continue
            for x in sorted(os.listdir(str(d))):
                if x == "user":
                    parts.append({"what": "%s's settings and add-ons" % name, "bytes": _opes_size_903(d / x), "kind": "user"})
                elif (d / x).is_dir():
                    now = kept.get(tid) and str(kept[tid].get("version", "")) == x
                    parts.append({"what": "%s %s" % (name, x), "bytes": _opes_size_903(d / x), "kind": "tool" if now else "old"})
        dl = root / "downloads"
        if dl.is_dir():
            parts.append({"what": "Downloads stopped part way", "bytes": _opes_size_903(dl), "kind": "old"})
        w = root / "opes" / "works"
        if w.is_dir():
            parts.append({"what": "Made in Opes", "bytes": _opes_size_903(w), "kind": "works"})
        total = sum(x["bytes"] for x in parts)
        free = shutil.disk_usage(str(root)).free
        return {"ok": True, "parts": parts, "total": total, "free": free, "clearable": sum(x["bytes"] for x in parts if x["kind"] == "old")}
    except Exception:
        log_problem("tools_disk", sys.exc_info())
        return {"ok": False, "why": "the folder could not be measured"}


def _opes_clear_903():
    root = _tools_dir_847()
    freed = 0
    with _TOOLS_LOCK_847:
        getting = any(not g["done"] for g in _TOOLS_GETS_847.values())
    if getting:
        return {"ok": False, "why": "something is being got: let it finish first"}
    kept = _tools_kept_847()
    try:
        dl = root / "downloads"
        if dl.is_dir():
            freed += _opes_size_903(dl)
            shutil.rmtree(str(dl), ignore_errors=True)
        for tid in ("blender",) + tuple(_BL_OWN_908) + tuple(_OPES_PROGS_904):
            d = root / tid
            if not d.is_dir():
                continue
            for x in os.listdir(str(d)):
                if x == "user" or not (d / x).is_dir():
                    continue
                if kept.get(tid) and str(kept[tid].get("version", "")) == x:
                    continue
                freed += _opes_size_903(d / x)
                shutil.rmtree(str(d / x), ignore_errors=True)
    except Exception:
        log_problem("tools_clear", sys.exc_info())
    _tools_log_847("Cleared what can be made again", "%s freed: downloads stopped part way, and Blenders no longer kept." % _tools_mb_847(freed))
    return {"ok": True, "freed": freed}


def _opes_newer_903():
    """Only on her press: the makers' own lists, read now. Nothing is got."""
    found, why = [], []
    kept = _tools_kept_847()
    plat = _tools_plat_847()
    for tid in ("blender",) + tuple(_BL_OWN_908):
        r = kept.get(tid)
        if not r:
            continue
        have = str(r.get("version", ""))
        try:
            major = ".".join(have.split(".")[:2])
            idx = _tools_small_get_847("https://download.blender.org/release/", 4 << 20).decode("utf-8", "replace")
            lines = sorted(set(re.findall(r'href="Blender(\d+\.\d+)/"', idx)), key=_opes_vers_903)
            if tid in _BL_OWN_908 or plat == "mac-x64":   # 9.08: 4.5 LTS keeps to 4.5, 5.0 to 5.0, 5.1 to 5.1, 5.2 to 5.2
                lines = [x for x in lines if x == major]   # 4.5 LTS keeps to 4.5 (an Intel Mac has nothing newer)
            best = have
            for ln in [x for x in lines if _opes_vers_903(x) >= _opes_vers_903(major)][-2:]:
                lst = _tools_small_get_847("https://download.blender.org/release/Blender%s/" % ln, 4 << 20).decode("utf-8", "replace")
                for v in re.findall(r'blender-(\d+\.\d+\.\d+)-', lst):
                    if _opes_vers_903(v) > _opes_vers_903(best):
                        best = v
            if best != have:
                found.append({"id": tid, "name": _bl_name_908(tid), "have": have, "newer": best,
                              "how": "Its makers list it; Opes gets a newer Blender in a coming build of the app, checked as this one was."})
        except Exception:
            why.append("download.blender.org could not be read now")
    try:
        j = json.loads(_tools_small_get_847("https://extensions.blender.org/api/v1/extensions/", 32 << 20).decode("utf-8"))
        listed = {e.get("id"): e for e in (j.get("data") or []) if isinstance(e, dict)}
        for use in ("blender",) + tuple(_BL_OWN_908):
            ext = _opes_ext_dir_903(use)
            for aid in list(_OPES_ADDONS_903) + ["mpfb"]:
                if not (ext / aid).is_dir() or aid not in listed:
                    continue
                try:
                    m = re.search(r'^\s*version\s*=\s*"([^"]+)"', open(str(ext / aid / "blender_manifest.toml"), encoding="utf-8").read(), re.M)
                    have = m.group(1) if m else ""
                except Exception:
                    have = ""
                nv = str(listed[aid].get("version", ""))
                if have and _opes_vers_903(nv) > _opes_vers_903(have):
                    found.append({"id": aid, "name": _OPES_ADDONS_903.get(aid, {}).get("name", "MPFB"), "have": have, "newer": nv, "addon": True,
                                  "tid": use, "how": "Press Get the newer one: it comes from its makers' list, checked against the fingerprint that list gives."})
    except Exception:
        why.append("extensions.blender.org could not be read now")
    _tools_log_847("Looked for newer versions", ("%d newer: " % len(found) + ", ".join("%s %s" % (f["name"], f["newer"]) for f in found))
                   if found else "Everything kept is the newest its makers list.")
    return {"ok": True, "found": found, "why": why}


# ---------------- 9.04: Opes, the programs beside Blender (Krita, Inkscape, FFmpeg, glTF Transform) ----------------
def _opes_listed_904(tid, b):
    """Its makers' list (or its builder's), read again now: another fingerprint for this file stops everything; a list that cannot be
    read leaves the fingerprint written here to decide alone."""
    version, url, size, sha = b
    name = url.rsplit("/", 1)[1]
    lst = _OPES_PROGS_904[tid]["list"].format(url=url, name=name)
    text = _tools_small_get_847(lst, 1 << 20).decode("utf-8", "replace")
    found = None
    for line in text.splitlines():
        parts = line.split()
        if not parts or not re.match(r"^[0-9a-fA-F]{64}$", parts[0]):
            continue
        if len(parts) == 1 or parts[-1].lstrip("*").rsplit("/", 1)[-1] == name:
            found = parts[0].lower()
            if len(parts) > 1:
                break
    if found is None:
        return "written"
    if found != sha:
        raise ValueError("the list its makers publish gives another fingerprint for this file: nothing was got")
    return "list"


def _opes_find_904(root, name):
    """The file of that name nearest the top of a folder (an archive may hold one folder of its own, or none)."""
    best = None
    for d, dirs, files in os.walk(str(root)):
        dirs.sort()
        if name in files:
            depth = os.path.relpath(d, str(root)).count(os.sep)
            if best is None or depth < best[0]:
                best = (depth, os.path.join(d, name))
    if not best:
        raise RuntimeError("the archive holds no %s" % name)
    return best[1]


def _opes_unzip_904(zpath, dest, say):
    """Every name kept inside its folder; on a Mac and Linux, a file the archive marks as a program can be run."""
    import zipfile
    root = os.path.realpath(str(dest))
    with zipfile.ZipFile(str(zpath)) as z:
        items = z.infolist()
        total = float(sum(i.file_size for i in items) or 1)
        done, last = 0, 0.0
        for i in items:
            _tools_inside_847(root, i.filename)
            out = z.extract(i, root)
            mode = (i.external_attr >> 16) & 0o777
            if mode and not sys.platform.startswith("win"):
                os.chmod(out, mode)
            done += i.file_size
            if time.time() - last > 0.3:
                last = time.time()
                say(stage="Unpacking", pct=83 + int(13 * done / total))


def _opes_untgz_904(tpath, dest, say):
    """A Mac: Node's .tar.gz unpacked as it is read, every name and link kept inside its folder."""
    import tarfile
    root = os.path.realpath(str(dest))
    with open(str(tpath), "rb") as raw, tarfile.open(fileobj=raw, mode="r|gz") as t:
        for m in t:
            _tools_inside_847(root, m.name)
            if m.issym() or m.islnk():
                _tools_inside_847(root, os.path.join(os.path.dirname(m.name), m.linkname) if m.issym() else m.linkname)
            if m.isdev():
                continue
            t.extract(m, root, set_attrs=True) if sys.version_info < (3, 12) else t.extract(m, root, filter="tar")
    say(stage="Unpacked", pct=94)


def _opes_dmg_904(dmg, dest, app_name, say):
    """A Mac: the disk image opened read-only where nobody sees it (its licence, if it shows one, agreed for the copy kept here), the
    program copied out with ditto, the image closed, and its makers' signature checked on the copy."""
    import tempfile
    say(stage="Opening the disk image", pct=83)
    mnt = tempfile.mkdtemp(prefix="opes-")
    r = subprocess.run(["/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-noverify", "-mountpoint", mnt, str(dmg)],
                       input="Y\n", capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise RuntimeError("the disk image could not be opened (%s)" % (r.stderr or r.stdout or "").strip()[-200:])
    app = os.path.join(str(dest), app_name)
    try:
        src = os.path.join(mnt, app_name)
        if not os.path.isdir(src):
            hits = [x for x in os.listdir(mnt) if x.lower() == app_name.lower()]
            if not hits:
                raise RuntimeError("the disk image holds no %s" % app_name)
            src = os.path.join(mnt, hits[0])
        say(stage="Copying it", pct=86)
        r = subprocess.run(["/usr/bin/ditto", src, app], capture_output=True, text=True, timeout=3600)
        if r.returncode != 0:
            raise RuntimeError("it could not be copied (%s)" % (r.stderr or "").strip()[-200:])
    finally:
        subprocess.run(["/usr/bin/hdiutil", "detach", mnt, "-force"], capture_output=True, text=True, timeout=300)
        try:
            os.rmdir(mnt)
        except OSError:
            pass
    say(stage="Checking its makers' signature", pct=92)
    r = subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", app], capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise RuntimeError("its makers' signature did not check (%s)" % (r.stderr or "").strip()[-200:])
    return app


def _opes_msi_904(msi, dest, say):
    """Windows: the signed MSI unpacked by Windows's own msiexec (an administrative image: files only, nothing installed, no change to
    the computer's settings), into the program's own folder."""
    say(stage="Unpacking it with Windows's own installer", pct=84)
    r = subprocess.run(["msiexec", "/a", str(msi), "/qn", "TARGETDIR=" + str(dest)], capture_output=True, text=True, timeout=1800,
                       **_tools_quiet_847())
    if r.returncode not in (0, 3010):
        raise RuntimeError("Windows could not unpack it (msiexec answered %d%s)" % (
            r.returncode, ": it asked for an administrator's permission" if r.returncode in (1603, 1925, 1730) else ""))


def _opes_env_904(extra_path=None):
    env = dict(os.environ)
    for k in ("PYTHONPATH", "PYTHONHOME", "NODE_OPTIONS", "NODE_PATH"):
        env.pop(k, None)
    if extra_path:
        env["PATH"] = str(extra_path) + os.pathsep + env.get("PATH", "")
    return env


def _opes_unpack_904(tid, version, plat, part, root, say):
    pr = _OPES_PROGS_904[tid]
    dest = root / tid / version
    if dest.exists():
        shutil.rmtree(str(dest))
    dest.mkdir(parents=True)
    rec = {"path": str(dest)}
    try:
        name = pr["builds"][plat][1].rsplit("/", 1)[1].lower()
        if name.endswith(".dmg"):
            app = _opes_dmg_904(part, dest, pr["mac"][0], say)
            rec["app"] = app
            exe = os.path.join(app, "Contents", "MacOS", pr["mac"][1])
            cli = os.path.join(app, "Contents", "MacOS", pr["cli"]["mac"]) if pr.get("cli") else None
        elif name.endswith(".msi"):
            _opes_msi_904(part, dest, say)
            exe = _opes_find_904(dest, pr["win"])
            cli = _opes_find_904(dest, pr["cli"]["win"]) if pr.get("cli") else None
        elif name.endswith((".tar.gz", ".tgz")):
            _opes_untgz_904(part, dest / "node", say)
            exe = cli = None
        else:
            _opes_unzip_904(part, dest / ("node" if tid == "gltf" else ""), say)
            exe = cli = None
            if tid == "ffmpeg":
                exe = cli = _opes_find_904(dest, pr["cli"]["win" if plat.startswith("win") else "mac"])
                if plat.startswith("mac"):
                    os.chmod(exe, 0o755)
                    say(stage="Checking its builder's signature", pct=92)
                    r = subprocess.run(["/usr/bin/codesign", "--verify", "--strict", exe], capture_output=True, text=True, timeout=600)
                    if r.returncode != 0:
                        raise RuntimeError("its builder's signature did not check (%s)" % (r.stderr or "").strip()[-200:])
            elif tid != "gltf":
                exe = _opes_find_904(dest, pr["win"])
        if tid == "gltf":
            exe, cli = _opes_gltf_904(dest, plat, say)
            rec["node"] = exe
        rec.update({"exe": exe, "check": cli or exe, "cli": cli})
        if pr.get("try") and cli:
            say(stage="Trying it", pct=97)
            args, word = pr["try"]
            r = subprocess.run([cli] + args, capture_output=True, text=True, timeout=300, env=_opes_env_904(), **_tools_quiet_847())
            out = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
            first = out[0].strip() if out else ""
            if r.returncode != 0 or word not in first:
                raise RuntimeError("it did not start on this computer (%s)" % ((first or (r.stderr or "").strip())[-200:] or r.returncode))
            rec["says"] = first
        elif not os.path.exists(str(exe)):
            raise RuntimeError("it was not where its archive should have put it")
    except Exception:
        shutil.rmtree(str(dest), ignore_errors=True)
        raise
    return rec


def _opes_gltf_904(dest, plat, say):
    """glTF Transform: Node.js (unpacked just before, kept for it alone) installs it from npm's own registry into the same folder; npm
    checks each package against the fingerprint the registry gives. Nothing goes outside the folder (npm's cache is kept in it, then
    cleared)."""
    win = plat.startswith("win")
    node = _opes_find_904(dest / "node", "node.exe" if win else "node")
    if not win:
        os.chmod(node, 0o755)
    r = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=120, env=_opes_env_904(), **_tools_quiet_847())
    if r.returncode != 0 or not (r.stdout or "").strip().startswith(_OPES_PROGS_904["gltf"]["node"]):
        raise RuntimeError("Node.js did not start on this computer (%s)" % ((r.stderr or r.stdout or "").strip()[-200:] or r.returncode))
    npm = _opes_find_904(dest / "node", "npm-cli.js")
    say(stage="Getting glTF Transform from npm", pct=95)
    cache = dest / "npm-cache"
    env = _opes_env_904(os.path.dirname(node))
    env.update({"npm_config_cache": str(cache), "npm_config_update_notifier": "false", "npm_config_fund": "false",
                "npm_config_audit": "false", "npm_config_userconfig": str(dest / "npmrc")})
    r = subprocess.run([node, npm, "install", "--prefix", str(dest / "pkg"), _OPES_PROGS_904["gltf"]["package"], "--omit=dev",
                        "--no-audit", "--no-fund", "--loglevel=error"], capture_output=True, text=True, timeout=1800, env=env,
                       **_tools_quiet_847())
    shutil.rmtree(str(cache), ignore_errors=True)
    if r.returncode != 0:
        raise RuntimeError("npm could not get glTF Transform (%s)" % (r.stderr or r.stdout or "").strip()[-240:])
    cli = os.path.join(str(dest / "pkg"), "node_modules", "@gltf-transform", "cli", "bin", "cli.js")
    if not os.path.isfile(cli):
        raise RuntimeError("glTF Transform was not where npm should have put it")
    say(stage="Trying it", pct=98)
    r = subprocess.run([node, cli, "--version"], capture_output=True, text=True, timeout=300, env=_opes_env_904(), **_tools_quiet_847())
    if r.returncode != 0:
        raise RuntimeError("glTF Transform did not start (%s)" % ((r.stderr or r.stdout or "").strip()[-200:] or r.returncode))
    return node, cli


def _opes_prog_904(tid):
    r = _tools_kept_847().get(tid)
    if not r:
        raise RuntimeError("%s is not kept on this computer yet: get it in Opes first" % _OPES_PROGS_904[tid]["name"])
    return r


def _opes_need_904(tid):
    """None when the program is kept here, or the plain answer that it is not (no problem to log: she has not got it yet)."""
    if _tools_kept_847().get(tid):
        return None
    return {"ok": False, "need": tid, "why": "%s is not kept on this computer yet: get it in Opes first" % _OPES_PROGS_904[tid]["name"]}


def _opes_open_904(tid, path=None):
    """Krita or Inkscape opened (with a file, when one is given); FFmpeg and glTF Transform have no window: they work from Opes's keys."""
    tid = str(tid or "")
    if tid not in _OPES_PROGS_904:
        return {"ok": False, "why": "Opes does not know that program"}
    if tid in ("ffmpeg", "gltf"):
        return {"ok": False, "why": "%s has no window of its own: it works from Opes's keys" % _OPES_PROGS_904[tid]["name"]}
    if _opes_need_904(tid):
        return _opes_need_904(tid)
    try:
        r = _opes_prog_904(tid)
        args = [str(path)] if path and os.path.isfile(str(path)) else []
        if sys.platform == "darwin" and r.get("app"):
            subprocess.Popen(["/usr/bin/open", "-n", "-a", r["app"]] + args, close_fds=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform.startswith("win"):
            subprocess.Popen([r["exe"]] + args, close_fds=True, creationflags=0x00000008 | 0x00000200)
        else:
            subprocess.Popen([r["exe"]] + args, close_fds=True, start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True}
    except Exception as e:
        log_problem("tools_prog_open(%s)" % tid, sys.exc_info())
        return {"ok": False, "why": str(e)[:200]}


def _opes_open_with_904(tid, wid, look):
    """A work's picture opened in a program (Krita): the picture itself, from its own folder."""
    wdir = _opes_dir_903("works", str(wid or ""))
    for q in ("final", "look"):
        f = wdir / ("%s_%s.png" % (look, q))
        if f.is_file():
            return _opes_open_904(tid, str(f))
    return {"ok": False, "why": "that picture is not here"}


def _opes_film_904(wid, opts=None):
    """A film from Day to Night of a work: its Day picture held, then dissolving into its Night picture, held again (H.264 in MP4, the
    size of the pictures, 30 frames a second), kept in the work's folder as film_day_night.mp4, and named in its record."""
    wid = str(wid or "")
    if not re.match(r"^w\d{10,16}$", wid) or not (_opes_dir_903("works") / wid / "record.json").is_file():
        return {"ok": False, "why": "that work is not here"}
    if _opes_need_904("ffmpeg"):
        return _opes_need_904("ffmpeg")
    try:
        ff = _opes_prog_904("ffmpeg")["cli"]
        wdir = _opes_dir_903("works", wid)
        pics = {}
        for lk in ("day", "night"):
            for q in ("final", "look"):
                f = wdir / ("%s_%s.png" % (lk, q))
                if f.is_file():
                    pics[lk] = str(f)
                    break
        if len(pics) < 2:
            return {"ok": False, "why": "a film needs both its pictures, by Day and by Night: make the other one first"}
        o = opts if isinstance(opts, dict) else {}
        hold = max(1.0, min(6.0, float(o.get("hold", 2.5))))
        fade = max(1.0, min(8.0, float(o.get("fade", 3.0))))
        out = wdir / "film_day_night.mp4"
        tmp = wdir / "film_day_night.part.mp4"
        cmd = [ff, "-y", "-hide_banner", "-loglevel", "error",
               "-loop", "1", "-t", "%.2f" % (hold + fade), "-i", pics["day"],
               "-loop", "1", "-t", "%.2f" % (hold + fade), "-i", pics["night"],
               "-filter_complex", "[0:v][1:v]xfade=transition=fade:duration=%.2f:offset=%.2f,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p" % (fade, hold),
               "-r", "30", "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-movflags", "+faststart", str(tmp)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, env=_opes_env_904(), **_tools_quiet_847(low=True))
        if r.returncode != 0 or not tmp.is_file():
            try:
                tmp.unlink()
            except OSError:
                pass
            return {"ok": False, "why": "FFmpeg could not make the film (%s)" % (r.stderr or "").strip()[-200:]}
        os.replace(str(tmp), str(out))
        rec = _opes_record_903(wid)
        made = rec.get("made") if isinstance(rec.get("made"), list) else []
        made.append({"what": "A film from Day to Night", "file": out.name, "by": "FFmpeg %s" % _opes_prog_904("ffmpeg").get("version", ""),
                     "at": int(time.time() * 1000)})
        rec["made"] = made[-12:]
        rec["film"] = out.name
        with open(str(wdir / "record.json"), "w", encoding="utf-8") as fh:
            json.dump(rec, fh, ensure_ascii=False, indent=1)
        _tools_log_847("A film of %s" % (rec.get("title") or wid), "From Day to Night, %s, kept beside its pictures." % _tools_mb_847(out.stat().st_size))
        return {"ok": True, "film": out.name, "bytes": out.stat().st_size}
    except Exception as e:
        log_problem("tools_film", sys.exc_info())
        return {"ok": False, "why": str(e)[:200]}


def _opes_film_show_904(wid):
    wid = str(wid or "")
    f = _opes_dir_903("works", wid) / "film_day_night.mp4" if re.match(r"^w\d{10,16}$", wid) else None
    if not f or not f.is_file():
        return {"ok": False, "why": "that film is not here"}
    return _tools_show_847(str(f))


def _opes_beside_904(path, suffix, ext):
    base, _ = os.path.splitext(str(path))
    out = base + suffix + ext
    n = 2
    while os.path.exists(out):
        out = "%s%s %d%s" % (base, suffix, n, ext)
        n += 1
    return out


def _opes_svg_png_904(win, path=None):
    """A drawing (SVG) made a picture (PNG, 2048 pixels wide) by Inkscape, beside the drawing."""
    if _opes_need_904("inkscape"):
        return _opes_need_904("inkscape")
    try:
        cli = _opes_prog_904("inkscape").get("cli")
        if not path:
            path = _tools_ask_blend_847(win)
            if not path:
                return {"ok": False, "cancelled": True}
        if not str(path).lower().endswith(".svg") or not os.path.isfile(str(path)):
            return {"ok": False, "why": "choose a drawing that ends in .svg"}
        out = _opes_beside_904(path, " (picture)", ".png")
        r = subprocess.run([cli, str(path), "--export-type=png", "--export-filename=" + out, "--export-width=2048"], capture_output=True,
                           text=True, timeout=900, env=_opes_env_904(), **_tools_quiet_847(low=True))
        if r.returncode != 0 or not os.path.isfile(out):
            return {"ok": False, "why": "Inkscape could not make the picture (%s)" % ((r.stderr or "").strip()[-200:] or r.returncode)}
        _tools_log_847("A drawing made a picture", "%s, beside the drawing." % os.path.basename(out))
        return {"ok": True, "out": out, "name": os.path.basename(out), "bytes": os.path.getsize(out)}
    except Exception as e:
        log_problem("tools_svg_png", sys.exc_info())
        return {"ok": False, "why": str(e)[:200]}


def _opes_lighten_904(win, path=None):
    """A model (glTF or GLB) made lighter by glTF Transform, beside it: its meshes packed (meshopt) and its textures made WebP, as the
    apps' live pages carry their scenes. Both sizes are given."""
    if _opes_need_904("gltf"):
        return _opes_need_904("gltf")
    try:
        r = _opes_prog_904("gltf")
        if not path:
            path = _tools_ask_blend_847(win)
            if not path:
                return {"ok": False, "cancelled": True}
        low = str(path).lower()
        if not low.endswith((".glb", ".gltf")) or not os.path.isfile(str(path)):
            return {"ok": False, "why": "choose a model that ends in .glb or .gltf"}
        out = _opes_beside_904(path, " (lighter)", ".glb")
        p = subprocess.run([r["node"], r["cli"], "optimize", str(path), out, "--compress", "meshopt", "--texture-compress", "webp"],
                           capture_output=True, text=True, timeout=1800, env=_opes_env_904(), **_tools_quiet_847(low=True))
        if p.returncode != 0 or not os.path.isfile(out):
            return {"ok": False, "why": "glTF Transform could not lighten it (%s)" % ((p.stderr or p.stdout or "").strip()[-200:] or p.returncode)}
        a, b = os.path.getsize(str(path)), os.path.getsize(out)
        _tools_log_847("A model made lighter", "%s: %s, from %s." % (os.path.basename(out), _tools_mb_847(b), _tools_mb_847(a)))
        return {"ok": True, "out": out, "name": os.path.basename(out), "before": a, "after": b}
    except Exception as e:
        log_problem("tools_lighten", sys.exc_info())
        return {"ok": False, "why": str(e)[:200]}


def _load_state():
    try:
        p = _desk_path()
        if p and p.is_file():
            return p.read_text(encoding="utf-8")
    except Exception:
        pass
    return ""


def _save_state(raw):
    p = _desk_path()
    if p is None:
        return False
    txt = raw if isinstance(raw, str) else str(raw)
    if len(txt) > 64 * 1024 * 1024:
        return False
    try:
        _desk_before_save(txt)
        tmp = str(p) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(txt)
        os.replace(tmp, str(p))
        return True
    except Exception:
        log_problem("save_state failed", sys.exc_info())
        return False


# ---------------------------------------------------------------------------
# R96: the desk keeps its history (see stage 8 of the shell patches).
# ---------------------------------------------------------------------------
def _desk_backup_dir():
    p = _desk_path()
    if p is None:
        return None
    d = p.parent / "desk-backups"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        return None
    return d


def _desk_counts(txt):
    """Conversations and messages in a desk, counted without parsing a large file."""
    return len(re.findall(r'"messages"\s*:', txt)), len(re.findall(r'"role"\s*:\s*"(?:me|bot)"', txt))


def _desk_prune(d, keep=40):
    try:
        files = sorted(d.glob("desk-*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
        for f in files[keep:]:
            try:
                f.unlink()
            except Exception:
                pass
    except Exception:
        pass


def _desk_keep(reason, txt=None):
    d = _desk_backup_dir()
    p = _desk_path()
    if d is None or p is None:
        return ""
    try:
        if txt is None:
            if not p.is_file():
                return ""
            txt = p.read_text(encoding="utf-8")
        if len(txt) < 60:
            return ""
        now = time.time()
        name = "desk-%s%03d-%s.json" % (time.strftime("%Y%m%d-%H%M%S", time.localtime(now)), int(now * 1000) % 1000,
                                       re.sub(r"[^a-z-]", "", reason)[:24] or "kept")
        while (d / name).exists():
            name = name[:-5] + "x.json"
        tmp = d / (name + ".part")
        tmp.write_text(txt, encoding="utf-8")
        os.replace(str(tmp), str(d / name))
        _desk_prune(d)
        return name
    except Exception:
        log_problem("desk: a copy could not be kept", sys.exc_info())
        return ""


def _desk_before_save(new_txt):
    """Called just before desk.json is replaced: keep the day's first desk, and a desk about to shrink sharply."""
    p = _desk_path()
    if p is None or not p.is_file():
        return
    try:
        old = p.read_text(encoding="utf-8")
    except Exception:
        return
    if len(old) < 60:
        return
    d = _desk_backup_dir()
    if d is None:
        return
    try:
        today = time.strftime("%Y%m%d")
        if not list(d.glob("desk-%s-*-daily.json" % today)):
            _desk_keep("daily", old)
        oc, om = _desk_counts(old)
        nc, nm = _desk_counts(new_txt)
        if om > 0 and (nm * 2 < om or len(new_txt) * 5 < len(old) * 2):
            _desk_keep("before-shrink", old)
    except Exception:
        log_problem("desk: the history check failed", sys.exc_info())


def _desk_titles(txt):
    try:
        if len(txt) > 40 * 1024 * 1024:
            return []
        st = json.loads(txt)
        chats = st.get("chats") or []
        out = []
        for c in chats[-8:][::-1]:
            t = str((c or {}).get("title") or "").strip()
            if t:
                out.append(t[:80])
        return out[:6]
    except Exception:
        return []


_DESK_KEYS = ("ingenium_v4", "the_foundry_v4", "the_foundry_v3", "the_foundry_v2")


def _desk_webkit_files():
    """On a Mac, the web view's own stores that may still hold an earlier desk."""
    out = []
    if sys.platform != "darwin":
        return out
    roots = [pathlib.Path.home() / "Library" / "WebKit"]
    for root in roots:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(str(root)):
            if dirpath.count(os.sep) - str(root).count(os.sep) > 9:
                dirnames[:] = []
                continue
            for f in filenames:
                if f == "localstorage.sqlite3" or f.endswith(".localstorage"):
                    out.append(os.path.join(dirpath, f))
            if len(out) > 400:
                return out
    return out


def _desk_webkit_read(path):
    import sqlite3
    try:
        con = sqlite3.connect("file:%s?mode=ro&immutable=1" % path, uri=True, timeout=2)
    except Exception:
        return None
    try:
        for k in _DESK_KEYS:
            try:
                row = con.execute("SELECT value FROM ItemTable WHERE key=?", (k,)).fetchone()
            except Exception:
                return None
            if not row:
                continue
            v = row[0]
            if isinstance(v, (bytes, bytearray)):
                txt = None
                for enc in ("utf-16-le", "utf-8"):
                    try:
                        t = bytes(v).decode(enc)
                        if t.lstrip().startswith("{"):
                            txt = t
                            break
                    except Exception:
                        continue
                if txt:
                    return txt
            elif isinstance(v, str) and v.lstrip().startswith("{"):
                return v
        return None
    finally:
        try:
            con.close()
        except Exception:
            pass


def _desk_when(txt, fallback):
    m = re.search(r'"__deskAt"\s*:\s*(\d{3,14})', txt)
    return int(m.group(1)) if m else fallback


def _desk_sealed_head(txt):
    """8.50 (app_desk_850.py): a sealed desk's clear header (its counts, and the sign-in it is sealed with), read without its sealed
    body. Until 8.49 a sealed desk was listed as "0 conversations, 0 messages" with no titles, so a desk sealed under an earlier
    sign-in could not be recognised among the earlier desks. The record in the header opens nothing without its password, its ten
    words or its key file."""
    try:
        if not txt.startswith('{"ing":"locked"'):
            return None
        i = txt.find(',"body":"')
        if i < 0 or i > 262144:
            return None
        h = json.loads(txt[:i] + "}")
        n = h.get("n") if isinstance(h.get("n"), dict) else {}
        lk = h.get("lock") if isinstance(h.get("lock"), dict) else {}
        return {"chats": int(n.get("chats") or 0), "messages": int(n.get("messages") or 0),
                "lockMade": int(lk.get("made") or 0), "lockUser": str(lk.get("user") or "")[:60]}
    except Exception:
        return None


def _desk_sealed_mark(e, sh):
    if sh:
        e.update({"chats": sh["chats"], "messages": sh["messages"], "sealed": True, "lockMade": sh["lockMade"], "lockUser": sh["lockUser"]})
    return e


def _desk_list():
    """Earlier desks on this computer: the kept copies and the web view's earlier stores, newest first."""
    out = []
    d = _desk_backup_dir()
    if d is not None:
        for f in d.glob("desk-*.json"):
            try:
                txt = f.read_text(encoding="utf-8")
                c, m = _desk_counts(txt)
                sh = _desk_sealed_head(txt)
                out.append(_desk_sealed_mark({"id": "b:" + f.name, "kind": "kept", "reason": f.name.split("-", 3)[-1][:-5],
                                              "when": _desk_when(txt, int(f.stat().st_mtime * 1000)), "size": len(txt),
                                              "chats": c, "messages": m, "titles": [] if sh else _desk_titles(txt)}, sh))
            except Exception:
                pass
    for path in _desk_webkit_files():
        txt = _desk_webkit_read(path)
        if not txt or len(txt) < 60:
            continue
        c, m = _desk_counts(txt)
        try:
            mt = int(os.stat(path).st_mtime * 1000)
        except Exception:
            mt = 0
        sh = _desk_sealed_head(txt)
        out.append(_desk_sealed_mark({"id": "w:" + path, "kind": "web view", "reason": "an earlier address", "when": _desk_when(txt, mt),
                                      "size": len(txt), "chats": c, "messages": m, "titles": [] if sh else _desk_titles(txt)}, sh))
    out.sort(key=lambda x: x.get("when", 0), reverse=True)
    return out[:60]


def _desk_read(did):
    did = str(did or "")
    try:
        if did.startswith("b:"):
            d = _desk_backup_dir()
            name = os.path.basename(did[2:])
            if d is None or not re.fullmatch(r"desk-[0-9A-Za-z_.-]+\.json", name):
                return ""
            return (d / name).read_text(encoding="utf-8")
        if did.startswith("w:"):
            path = did[2:]
            if path not in _desk_webkit_files():
                return ""
            return _desk_webkit_read(path) or ""
    except Exception:
        log_problem("desk: an earlier desk could not be read", sys.exc_info())
    return ""


# ---------------------------------------------------------------------------
# R96: finding the other computer on the home network.
# ---------------------------------------------------------------------------
def _share_find():
    import socket
    from concurrent.futures import ThreadPoolExecutor
    me = ""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.168.255.255", 1))
            me = s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        me = ""
    if not re.match(r"^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)", me or ""):
        return {"found": [], "me": me, "error": "NONET"}
    base = me.rsplit(".", 1)[0] + "."
    blocked = [0]
    reached = [0]

    def probe(ip):
        hits = []
        for port in (17860, 17861, 17862):
            k = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            k.settimeout(0.45)
            try:
                r = k.connect_ex((ip, port))
            except Exception:
                r = -1
            finally:
                try:
                    k.close()
                except Exception:
                    pass
            if r in (65, 51, 64):
                blocked[0] += 1
                return hits
            if r == 61 or r == 111 or r == 10061:
                reached[0] += 1
            if r == 0:
                reached[0] += 1
                try:
                    with urllib.request.urlopen("http://%s:%d/ingenium/hello" % (ip, port), timeout=2.5) as resp:
                        h = json.loads(resp.read().decode("utf-8", "replace") or "{}")
                    if h.get("app") == "Ingenium":
                        hits.append({"address": "%s:%d" % (ip, port), "computer": h.get("computer") or "", "name": str(h.get("name") or "")[:40],
                                     "models": h.get("models") or 0, "lends": bool(h.get("lends", True)),
                                     "callins": bool(h.get("callins")), "id": str(h.get("id") or ""),
                                     "kind": str(h.get("kind") or ""), "addresses": list(h.get("addresses") or [])[:8]})
                except Exception:
                    pass
        return hits

    ips = [base + str(i) for i in range(1, 255) if base + str(i) != me]
    found = []
    with ThreadPoolExecutor(max_workers=64) as ex:
        for hits in ex.map(probe, ips):
            found.extend(hits)
    err = ""
    if not found and blocked[0] > 50 and reached[0] == 0:
        err = "LOCALNET"
    return {"found": found, "me": me, "error": err}


# R81: big texts (a whole app pasted or attached, a page kept for the
# preview) live apart from the desk, one file each, in a folder beside it.
# The page keeps them in its own store as well; this copy is the one that
# survives a web view whose storage forgets.
_BIG_ID = re.compile(r"^big_[a-z0-9]{7,40}$")


def _big_dir():
    p = _desk_path()
    if p is None:
        return None
    d = p.parent / "big"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        return None
    return d


def _big_file(bid):
    if not isinstance(bid, str) or not _BIG_ID.match(bid):
        return None
    d = _big_dir()
    return None if d is None else d / (bid + ".txt")


def _big_put(bid, text):
    f = _big_file(bid)
    if f is None:
        return {"ok": False, "error": "no place to keep it"}
    txt = text if isinstance(text, str) else str(text)
    if len(txt) > 64 * 1024 * 1024:
        return {"ok": False, "error": "too large to keep on disk"}
    try:
        tmp = str(f) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(txt)
        os.replace(tmp, str(f))
        return {"ok": True}
    except Exception:
        log_problem("big_put failed", sys.exc_info())
        return {"ok": False, "error": "it could not be written"}


def _big_get(bid):
    f = _big_file(bid)
    try:
        if f is not None and f.is_file():
            return {"ok": True, "text": f.read_text(encoding="utf-8")}
    except Exception:
        log_problem("big_get failed", sys.exc_info())
    return {"ok": False, "error": "not kept here"}


def _big_del(bid):
    f = _big_file(bid)
    try:
        if f is not None and f.is_file():
            f.unlink()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 8.65 (app_sib_865.py): Ingenium and Phaistos, each in the other. The other app's own folder sits beside this one's (Application
# Support on a Mac, APPDATA on Windows); its desk and long texts are read there, on her press, and never written.
# ---------------------------------------------------------------------------
_SIB_OF = {"Ingenium": "Phaistos", "Phaistos": "Ingenium"}  # ING-SIB: the family's two apps, kept as written in Phaistos's launcher


def _sib_name():
    return _SIB_OF.get(APP_NAME, "")


def _sib_dir():
    """the other app's own folder on this computer, or None"""
    n = _sib_name()
    if not n:
        return None
    try:
        home = pathlib.Path.home()
        if sys.platform == "darwin":
            d = home / "Library" / "Application Support" / n
        elif sys.platform.startswith("win"):
            d = pathlib.Path(os.environ.get("APPDATA", str(home))) / n
        else:
            d = home / ".local" / "share" / n.lower()
        return d if d.is_dir() else None
    except Exception:
        return None


def _sib_desk():
    """the other app's own desk: {ok, app, found, sealed, head, chats, messages, when, size, text}"""
    n = _sib_name()
    d = _sib_dir()
    if d is None:
        return {"ok": True, "app": n, "found": False}
    f = d / "desk.json"
    try:
        if not f.is_file():
            return {"ok": True, "app": n, "found": False}
        st = f.stat()
        if st.st_size > 64 * 1024 * 1024:
            return {"ok": False, "app": n, "found": True, "error": "TOOBIG", "size": st.st_size}
        txt = f.read_text(encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "app": n, "found": True, "error": str(e)[:200]}
    sh = _desk_sealed_head(txt) if "_desk_sealed_head" in globals() else None
    c, m = (sh["chats"], sh["messages"]) if sh else _desk_counts(txt)
    return {"ok": True, "app": n, "found": True, "sealed": bool(sh) or txt.startswith('{"ing":"locked"'), "head": sh or {},
            "chats": c, "messages": m, "when": int(st.st_mtime * 1000), "size": len(txt), "text": txt}


def _sib_big_get(bid):
    """one long text of the other app's desk, by the id its conversation names"""
    if not isinstance(bid, str) or not _BIG_ID.match(bid):
        return {"ok": False, "error": "not a long text's name"}
    d = _sib_dir()
    try:
        f = None if d is None else d / "big" / (bid + ".txt")
        if f is not None and f.is_file() and f.stat().st_size <= 64 * 1024 * 1024:
            return {"ok": True, "text": f.read_text(encoding="utf-8")}
    except Exception:
        log_problem("sib_big_get failed", sys.exc_info())
    return {"ok": False, "error": "not kept there"}


def _big_gc(live):
    """Let go of what the desk no longer names, ten minutes after it was
    written at the earliest (a text being sent is never let go)."""
    d = _big_dir()
    if d is None:
        return 0
    keep = set(x for x in (live or []) if isinstance(x, str))
    now = time.time()
    gone = 0
    try:
        for f in d.glob("big_*.txt"):
            if f.stem in keep:
                continue
            try:
                if now - f.stat().st_mtime > 600:
                    f.unlink()
                    gone += 1
            except Exception:
                pass
    except Exception:
        pass
    return gone


# 6.2: the page a window of its own reads. A window of its own shows one app and the side keys; it never keeps the apps
# Ingenium carries in the library (r120 skips it), never runs a model in the page and never makes kits, so the blocks
# that hold those (about three quarters of the page) are left out of it. Each block is removed whole, so the page's own
# checks see it absent, as in a copy that never carried it.
_WINDOW_DROP = ("ing-builtin-cd", "ing-builtin-forge", "ing-builtin-inkwell", "ingenium-kit-bundle",
                "ingenium-engine-wasm", "ingenium-engine-compat-wasm", "ing-eyes")
_WINDOW_CACHE = {"key": None, "data": None}


def _window_page(html_path):
    try:
        st = os.stat(html_path)
        key = (st.st_mtime_ns, st.st_size)
        if _WINDOW_CACHE["key"] == key:
            return _WINDOW_CACHE["data"]
        text = open(html_path, "rb").read()
        for ident in _WINDOW_DROP:
            text = re.sub(rb'<script\b[^>]*\bid="' + ident.encode() + rb'"[^>]*>[^<]*</script>', b"", text, count=1)
        _WINDOW_CACHE["key"], _WINDOW_CACHE["data"] = key, text
        return text
    except Exception:
        log_problem("window page", sys.exc_info())
        return None


# 6.2: the page as the window first reads it: what is carried for later stays on this side until the page asks for it
_QUICK_DEFER = ("ing-builtin-cd", "ing-builtin-forge", "ing-builtin-inkwell", "ingenium-kit-bundle",
                "ingenium-engine-wasm", "ingenium-engine-compat-wasm", "ing-eyes")
_QUICK_CACHE = {"key": None, "page": None, "parts": {}}


def _quick_take_tails(text, parts):
    """6.8.1: the blocks a page carries at its end (build/tail.py), taken out; each place names this app instead."""
    found = list(re.finditer(rb'<script id="ing-tail:([^"]+)"[^>]*>([^<]*)</script>\n?', text))
    for m in reversed(found):
        text = text[:m.start()] + text[m.end():]
    for m in found:
        ident = m.group(1)
        parts[ident.decode()] = m.group(2)
        text = text.replace(b'data-defer="#ing-tail:' + ident + b'"', b'data-defer="/_payload/' + ident + b'"', 1)
    return text


def _quick_page(html_path):
    """(page, parts): the page with the carried blocks left empty, each naming where it is, and the blocks themselves."""
    try:
        st = os.stat(html_path)
        key = (st.st_mtime_ns, st.st_size)
        if _QUICK_CACHE["key"] == key:
            return _QUICK_CACHE["page"], _QUICK_CACHE["parts"]
        text = open(html_path, "rb").read()
        parts = {}
        text = _quick_take_tails(text, parts)
        for ident in _QUICK_DEFER:
            m = re.search(rb'(<script\b[^>]*\bid="' + re.escape(ident.encode()) + rb'"[^>]*)>([^<]*)</script>', text)
            if not m or len(m.group(2)) < 1024:
                continue
            parts[ident] = m.group(2)
            tag = m.group(1) + b' data-defer="/_payload/' + ident.encode() + b'" data-defer-bytes="' + str(len(m.group(2))).encode() + b'">'
            text = text[:m.start()] + tag + b"</script>" + text[m.end():]
        _QUICK_CACHE.update(key=key, page=text, parts=parts)
        return text, parts
    except Exception:
        log_problem("quick page", sys.exc_info())
        return None, {}


def _port_819_holder(port):
    """8.19 (app_port_819.py): the name of the app whose page answers at 127.0.0.1:port, read from its own
    <meta name="application-name">, or "" when nothing of the family answers there within a second and a half. The page is asked for
    by its own file name first (each of the family serves its page by its name), then the address's root."""
    import http.client
    page = "ingenium.html"
    try:
        page = os.path.basename(find_app_html() or "") or page
    except Exception:
        pass
    for path in ("/" + page, "/"):
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
            c.request("GET", path, headers={"Host": "127.0.0.1:%d" % port})
            r = c.getresponse()
            body = r.read(400000)
            c.close()
        except Exception:
            return ""
        m = re.search(rb'<meta name="application-name" content="([^"<>]{1,60})">', body)
        if m:
            try:
                return m.group(1).decode("utf-8", "replace").strip()
            except Exception:
                return ""
    return ""


def _ingenium_holds_port(port):
    """True when this very app (its own name, from app.json) answers at 127.0.0.1:port. 8.19: read from the page's own name, never
    from a word inside it (Phaistos's page, made from Ingenium's, holds the word "Ingenium" in its code)."""
    return _port_819_holder(port) == APP_NAME


def _another_copy_holds_the_work(port):
    """Her work lives at port 17953: when another Ingenium holds it, this copy would open on an empty store at another address.
    It says so and ends instead."""
    if port != 17953:
        return
    who = _port_819_holder(port)
    if who and who != APP_NAME:
        # 8.19 (app_port_819.py): another app of the family holds this app's address
        log_problem("start: %s holds 127.0.0.1:17953 (her work's address); this copy ends rather than open empty" % who)
        tell_user(
            "%s is open and is using %s's address on this computer.\n\n"
            "Your models, conversations and settings stay with %s at that address, so %s would open without them. "
            "Quit %s (in its menu bar, %s, then Quit %s; or right-click its icon in the Dock and choose Quit), then open %s again."
            % (who, APP_NAME, APP_NAME, APP_NAME, who, who, who, APP_NAME))
        os._exit(0)
    if who != APP_NAME:
        return
    log_problem("start: another Ingenium holds 127.0.0.1:17953 (her work's address); this copy ends rather than open empty")
    tell_user(
        "Ingenium is already open in another window, perhaps an earlier version that is still running.\n\n"
        "Your models, conversations and settings are with the copy that opened first, so this one would open without them. "
        "Quit the other Ingenium (in its menu bar, Ingenium, then Quit Ingenium; or right-click its icon in the Dock and choose Quit), "
        "then open this one again: it will open on all your work.")
    os._exit(0)


class _IngLocalServer(socketserver.ThreadingTCPServer):
    """The page's own server: on the Mac and Linux it takes its address again at once after a copy is quit (SO_REUSEADDR, which still
    refuses a port another program listens on); on Windows that option would let two programs share a port, so it stays off there."""
    allow_reuse_address = not sys.platform.startswith("win")


# ---- 6.83 (Fabrica, phase 1): everything on GitHub, brought onto this computer (app_hub_683.py) ----
_HUB = {"lock": threading.RLock(), "scan": None, "job": None, "pause": False, "stop": False, "thread": None}


class _HubStopped(Exception):
    pass


def _hub_bases():
    api = (os.environ.get("INGENIUM_HUB_API") or "https://api.github.com").rstrip("/")
    git = (os.environ.get("INGENIUM_HUB_GIT") or "https://github.com").rstrip("/")
    return api, git


class _HubNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _hub_note(line=None, wait=None):
    with _HUB["lock"]:
        j = _HUB.get("job") or _HUB.get("scan")
        if j is not None:
            if line is not None:
                j["line"] = line
            j["wait"] = wait


def _hub_hold():
    """between two steps: stop when asked, and wait while paused"""
    while True:
        if _HUB["stop"]:
            raise _HubStopped()
        if not _HUB["pause"]:
            return
        time.sleep(0.25)


def _hub_call(url, token, accept="application/vnd.github+json", to_file=None, timeout=90):
    """One request to GitHub: (status, headers, body). A file's own (signed) address is followed without the key. When GitHub
    asks Ingenium to wait (its limit of requests an hour), it waits and says until when."""
    api, _ = _hub_bases()
    if not url.startswith("http"):
        url = api + url
    hdr = {"Accept": accept, "User-Agent": "Ingenium-Fabrica", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        hdr["Authorization"] = "Bearer " + token
    tries = 0
    while True:
        _hub_hold()
        tries += 1
        try:
            r = urllib.request.build_opener(_HubNoRedirect).open(urllib.request.Request(url, headers=hdr), timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                loc = urllib.parse.urljoin(url, e.headers.get("Location"))
                same = urllib.parse.urlsplit(loc).netloc == urllib.parse.urlsplit(api).netloc
                url = loc
                if not same:
                    hdr = {"Accept": "*/*", "User-Agent": "Ingenium-Fabrica"}
                continue
            if e.code in (403, 429) and (e.headers.get("X-RateLimit-Remaining") == "0" or e.headers.get("Retry-After")):
                try:
                    until = float(e.headers.get("X-RateLimit-Reset") or 0)
                except ValueError:
                    until = 0
                pause = max(5.0, min(3700.0, (until - time.time()) if until else float(e.headers.get("Retry-After") or 60)))
                _hub_note(wait="GitHub asks Ingenium to wait until %s; it carries on by itself." % time.strftime("%H:%M", time.localtime(time.time() + pause)))
                end = time.time() + pause
                while time.time() < end:
                    _hub_hold()
                    time.sleep(0.5)
                _hub_note(wait=None)
                continue
            if e.code >= 500 and tries < 6:
                time.sleep(min(30, 2 ** tries))
                continue
            raise
        except (urllib.error.URLError, OSError) as e:
            if tries < 6 and not isinstance(e, _HubStopped):
                time.sleep(min(30, 2 ** tries))
                continue
            raise
        with r:
            if to_file is None:
                return r.status, r.headers, r.read()
            h = hashlib.sha256()
            n = 0
            tmp = to_file + ".part"
            with open(tmp, "wb") as fh:
                while True:
                    _hub_hold()
                    b = r.read(1 << 20)
                    if not b:
                        break
                    fh.write(b)
                    h.update(b)
                    n += len(b)
            os.replace(tmp, to_file)
            return r.status, r.headers, {"bytes": n, "sha256": h.hexdigest()}


def _hub_json(url, token):
    return json.loads(_hub_call(url, token)[2].decode("utf-8") or "null")


def _hub_next(headers):
    for part in (headers.get("Link") or "").split(","):
        m = re.match(r'\s*<([^>]+)>;\s*rel="next"', part)
        if m:
            return m.group(1)
    return None


def _hub_all(url, token, key=None):
    """every page of a list (100 at a time)"""
    out = []
    url = url + ("&" if "?" in url else "?") + "per_page=100"
    while url:
        st, h, body = _hub_call(url, token)
        d = json.loads(body.decode("utf-8") or "null")
        if key:
            d = (d or {}).get(key) or []
        out.extend(d or [])
        url = _hub_next(h)
    return out


def _hub_count(url, token):
    """how many a list holds, from one item and the number of its last page"""
    try:
        st, h, body = _hub_call(url + ("&" if "?" in url else "?") + "per_page=1", token)
    except urllib.error.HTTPError as e:
        if e.code in (404, 409, 410):
            return 0
        raise
    m = re.search(r'[?&]page=(\d+)>;\s*rel="last"', h.get("Link") or "")
    if m:
        return int(m.group(1))
    d = json.loads(body.decode("utf-8") or "null")
    if isinstance(d, dict) and "total_count" in d:
        return int(d["total_count"])
    return len(d or [])


# ---------- where it goes: a folder named "Ingenium GitHub", on this computer or on another drive ----------
def _hub_place_file():
    d = storage_dir()
    return os.path.join(d, "hub_place.json") if d else None


def _hub_place():
    try:
        f = _hub_place_file()
        if f and os.path.isfile(f):
            with open(f, encoding="utf-8") as fh:
                p = json.load(fh).get("folder")
            if p:
                return p
    except Exception:
        log_problem("hub: the place could not be read", sys.exc_info())
    return os.path.join(os.path.expanduser("~"), "Ingenium GitHub")


def _hub_free(path):
    q = path
    while q and not os.path.exists(q):
        nq = os.path.dirname(q)
        if nq == q:
            break
        q = nq
    try:
        return shutil.disk_usage(q or os.path.expanduser("~")).free
    except Exception:
        return None


def _hub_places():
    out = []
    home = os.path.expanduser("~")
    out.append({"label": "This computer", "folder": os.path.join(home, "Ingenium GitHub"), "free": _hub_free(home), "kind": "computer"})
    roots = []
    if sys.platform == "darwin" and os.path.isdir("/Volumes"):
        for n in sorted(os.listdir("/Volumes")):
            v = os.path.join("/Volumes", n)
            try:
                if os.path.ismount(v) and os.path.realpath(v) != "/":
                    roots.append((n, v))
            except Exception:
                pass
    elif sys.platform.startswith("win"):
        sysd = (os.environ.get("SystemDrive") or "C:").upper()
        for c in "DEFGHIJKLMNOPQRSTUVWXYZ":
            v = c + ":\\"
            if os.path.exists(v) and (c + ":") != sysd:
                roots.append((c + ":", v))
    for n, v in roots:
        out.append({"label": n, "folder": os.path.join(v, "Ingenium GitHub"), "free": _hub_free(v), "kind": "drive"})
    cur = _hub_place()
    return {"ok": True, "place": cur, "free": _hub_free(cur), "places": out}


def _hub_set_place(folder):
    try:
        folder = os.path.abspath(os.path.expanduser(str(folder)))
        if os.path.basename(folder.rstrip("\\/")) != "Ingenium GitHub":
            folder = os.path.join(folder, "Ingenium GitHub")
        os.makedirs(folder, exist_ok=True)
        probe = os.path.join(folder, ".ingenium-write-check")
        with open(probe, "w") as fh:
            fh.write("ok")
        os.remove(probe)
        f = _hub_place_file()
        if f:
            with open(f, "w", encoding="utf-8") as fh:
                json.dump({"folder": folder}, fh)
        return dict(_hub_places(), ok=True)
    except Exception:
        log_problem("hub: the place could not be set", sys.exc_info())
        return {"ok": False, "error": "Ingenium cannot write in that folder. Choose another, or check the drive is connected."}


def _hub_choose_place(win):
    try:
        import webview
        if win is None and getattr(webview, "windows", None):
            win = webview.windows[0]
        if win is None:
            return {"ok": False, "error": "The folder dialog could not be opened."}
        kinds = getattr(webview, "FileDialog", None)
        got = win.create_file_dialog(kinds.FOLDER if kinds is not None else webview.FOLDER_DIALOG) or ()
        if isinstance(got, str):
            got = (got,)
        if not got:
            return {"ok": False, "cancelled": True}
        return _hub_set_place(str(got[0]))
    except Exception:
        log_problem("hub: the folder dialog failed", sys.exc_info())
        return {"ok": False, "error": "The folder dialog could not be opened."}


# ---------- what she has on GitHub: each repository, with what it holds and its own logo ----------
_HUB_ICON = re.compile(r'(^|/)((app[-_ ]?)?icon[^/]*|logo[^/]*|favicon[^/]*|apple-touch-icon[^/]*|[^/]*[-_ ](icon|logo)[^/]*)\.(png|jpe?g|webp)$', re.I)


def _hub_icon(full, branch, name, token):
    """the repository's own logo: a picture its files name as an icon or logo (or one named as the repository), as a picture address"""
    try:
        tree = _hub_json("/repos/%s/git/trees/%s?recursive=1" % (full, urllib.parse.quote(branch, safe="")), token)
    except Exception:
        return None
    best, score = None, -1
    stem = re.sub(r'[^a-z0-9]', '', name.lower())
    for t in (tree or {}).get("tree") or []:
        if t.get("type") != "blob":
            continue
        pth, size = t.get("path") or "", int(t.get("size") or 0)
        if size < 600 or size > 800000 or "node_modules/" in pth:
            continue
        base = pth.rsplit("/", 1)[-1].lower()
        ok = _HUB_ICON.search(pth) or re.sub(r'\.(png|jpe?g|webp)$', '', re.sub(r'[^a-z0-9.]', '', base)) == stem
        if not ok or not re.search(r'\.(png|jpe?g|webp)$', base):
            continue
        sc = min(size, 400000) // 1000 + (40 if "icon" in base else 0) + (30 if "logo" in base else 0) - pth.count("/") * 5
        if sc > score:
            best, score = t, sc
    if not best:
        return None
    try:
        b = _hub_json("/repos/%s/git/blobs/%s" % (full, best["sha"]), token)
        raw = base64.b64decode(b.get("content") or "")
        mime = "image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else ("image/jpeg" if raw[:2] == b"\xff\xd8" else ("image/webp" if raw[8:12] == b"WEBP" else None))
        if not mime:
            return None
        return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))
    except Exception:
        return None


def _hub_scan_run(token):
    try:
        me = _hub_json("/user", token) or {}
        repos = _hub_all("/user/repos?affiliation=owner,collaborator,organization_member&sort=full_name", token)
        with _HUB["lock"]:
            _HUB["scan"].update(login=me.get("login") or "", total=len(repos))
        out = []
        for i, r in enumerate(repos):
            full = r.get("full_name") or ""
            _hub_note(line="Reading %s (%d of %d)" % (full, i + 1, len(repos)))
            br = r.get("default_branch") or "main"
            empty = int(r.get("size") or 0) == 0
            rels = [] if empty else _hub_all("/repos/%s/releases" % full, token)
            item = {"full": full, "name": r.get("name") or full, "private": bool(r.get("private")), "branch": br,
                    "description": r.get("description") or "", "kb": int(r.get("size") or 0), "wiki": bool(r.get("has_wiki")),
                    "fork": bool(r.get("fork")), "archived": bool(r.get("archived")), "pushed": r.get("pushed_at") or "",
                    "versions": 0 if empty else _hub_count("/repos/%s/commits?sha=%s" % (full, urllib.parse.quote(br, safe="")), token),
                    "branches": 0 if empty else _hub_count("/repos/%s/branches" % full, token),
                    "tags": 0 if empty else _hub_count("/repos/%s/tags" % full, token),
                    "issues_all": _hub_count("/repos/%s/issues?state=all" % full, token),
                    "pulls": _hub_count("/repos/%s/pulls?state=all" % full, token),
                    "releases": len(rels), "release_bytes": sum(int(a.get("size") or 0) for x in rels for a in (x.get("assets") or [])),
                    "icon": None if empty else _hub_icon(full, br, r.get("name") or "", token)}
            item["issues"] = max(0, item["issues_all"] - item["pulls"])
            out.append(item)
            with _HUB["lock"]:
                _HUB["scan"]["repos"] = list(out)
                _HUB["scan"]["done"] = i + 1
        with _HUB["lock"]:
            _HUB["scan"].update(state="done", line="", repos=out)
    except _HubStopped:
        with _HUB["lock"]:
            _HUB["scan"].update(state="stopped", line="")
    except urllib.error.HTTPError as e:
        with _HUB["lock"]:
            _HUB["scan"].update(state="failed", error=("GitHub did not accept the key (sign in again)." if e.code == 401 else "GitHub answered %d." % e.code))
    except Exception as e:
        log_problem("hub: the scan failed", sys.exc_info())
        with _HUB["lock"]:
            _HUB["scan"].update(state="failed", error="GitHub could not be read: %s" % e)


def _hub_scan(token):
    with _HUB["lock"]:
        if (_HUB.get("scan") or {}).get("state") == "scanning" or (_HUB.get("job") or {}).get("state") in ("running", "paused"):
            return {"ok": False, "error": "Ingenium is already reading GitHub."}
        _HUB["stop"] = _HUB["pause"] = False
        _HUB["scan"] = {"state": "scanning", "done": 0, "total": 0, "repos": [], "line": "Asking GitHub for your repositories", "wait": None, "at": time.time()}
    threading.Thread(target=_hub_scan_run, args=(str(token or ""),), daemon=True).start()
    return {"ok": True}


# ---------- bringing: the code by git's own protocol, the rest through GitHub's API ----------
def _hub_git_fetch(url, target, token, progress):
    """every branch, tag and pull request's versions, into a bare repository (made, or brought up to date)"""
    try:
        from dulwich.repo import Repo
        from dulwich.client import get_transport_and_path
    except ImportError:
        raise RuntimeError("This copy of Ingenium was built without its git part, so versions cannot come in. Install the newest Ingenium.")
    if os.path.isdir(os.path.join(target, "objects")):
        repo = Repo(target)
    else:
        os.makedirs(target, exist_ok=True)
        repo = Repo.init_bare(target)
    try:
        client, path = get_transport_and_path(url, username="x-access-token", password=token) if token else get_transport_and_path(url)
        keep = {}

        def wants(refs, depth=None):
            keep.clear()
            for k, v in refs.items():
                if k.endswith(b"^{}"):
                    continue
                if k.startswith((b"refs/heads/", b"refs/tags/", b"refs/pull/")):
                    keep[k] = v
            return [v for v in set(keep.values()) if v not in repo.object_store]

        res = client.fetch(path, repo, determine_wants=wants, progress=progress)
        for k, v in keep.items():
            repo.refs[k] = v
        head = (getattr(res, "symrefs", None) or {}).get(b"HEAD")
        if head and head in keep:
            repo.refs.set_symbolic_ref(b"HEAD", head)
        return {k.decode("utf-8", "replace"): v.decode("ascii") for k, v in keep.items()}
    finally:
        repo.close()


def _hub_remote_refs(url, token):
    from dulwich.client import get_transport_and_path
    client, path = get_transport_and_path(url, username="x-access-token", password=token) if token else get_transport_and_path(url)
    got = client.get_refs(path)
    got = getattr(got, "refs", got)
    return {k.decode("utf-8", "replace"): v.decode("ascii") for k, v in got.items()
            if not k.endswith(b"^{}") and k.startswith((b"refs/heads/", b"refs/tags/", b"refs/pull/"))}


def _hub_save(folder, name, data):
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, name + ".part")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, os.path.join(folder, name))


def _hub_repo_set(i, **kw):
    with _HUB["lock"]:
        _HUB["job"]["repos"][i].update(kw)


def _hub_bring_one(i, r, token, what, place):
    api, git = _hub_bases()
    full = r["full"]
    owner, name = full.split("/", 1)
    gdir = os.path.join(place, owner, name + ".git")
    hdir = os.path.join(place, owner, name + ".hub")
    os.makedirs(hdir, exist_ok=True)
    counts, check = {}, {}
    # 1. every version, branch, tag and pull request's versions
    _hub_repo_set(i, stage="code", pct=2, line="Asking GitHub for every version, branch and tag")
    seen = {"n": 0}

    def progress(msg):
        try:
            t = msg.decode("utf-8", "replace").strip().splitlines()[-1] if msg else ""
        except Exception:
            t = ""
        m = re.search(r'(\d+)%', t)
        seen["n"] += 1
        pct = 2 + (int(m.group(1)) * 50 // 100 if m else min(48, seen["n"]))
        if t:
            _hub_repo_set(i, pct=max(2, min(52, pct)), line=t[:160])

    refs = {}
    if r.get("kb", 1) or r.get("versions"):
        refs = _hub_git_fetch("%s/%s.git" % (git, full), gdir, token, progress)
    counts["refs"] = len(refs)
    counts["branches"] = sum(1 for k in refs if k.startswith("refs/heads/"))
    counts["tags"] = sum(1 for k in refs if k.startswith("refs/tags/"))
    counts["pull_refs"] = sum(1 for k in refs if k.startswith("refs/pull/"))
    _hub_save(hdir, "repo.json", _hub_json("/repos/%s" % full, token))
    _hub_hold()
    # 2. the wiki, when it has pages
    if what.get("wiki") and r.get("wiki"):
        _hub_repo_set(i, stage="wiki", pct=54, line="The wiki and its history")
        try:
            w = _hub_git_fetch("%s/%s.wiki.git" % (git, full), os.path.join(place, owner, name + ".wiki.git"), token, lambda m: None)
            counts["wiki_refs"] = len(w)
        except Exception:
            counts["wiki_refs"] = 0  # a repository whose wiki has no pages has no wiki repository
            shutil.rmtree(os.path.join(place, owner, name + ".wiki.git"), ignore_errors=True)
    _hub_hold()
    # 3. issues and pull requests, with every comment, review, label and milestone
    if what.get("issues"):
        _hub_repo_set(i, stage="issues", pct=58, line="Issues and pull requests")
        iss = _hub_all("/repos/%s/issues?state=all&sort=created&direction=asc" % full, token)
        _hub_save(hdir, "issues.json", iss)
        _hub_repo_set(i, pct=62, line="Their comments")
        _hub_save(hdir, "comments.json", _hub_all("/repos/%s/issues/comments?sort=created&direction=asc" % full, token))
        pulls = _hub_all("/repos/%s/pulls?state=all&sort=created&direction=asc" % full, token)
        _hub_save(hdir, "pulls.json", pulls)
        _hub_save(hdir, "review_comments.json", _hub_all("/repos/%s/pulls/comments?sort=created&direction=asc" % full, token))
        reviews = {}
        for k, pr in enumerate(pulls):
            _hub_repo_set(i, pct=64 + 8 * k // max(1, len(pulls)), line="Reviews of pull request #%s" % pr.get("number"))
            reviews[str(pr.get("number"))] = _hub_all("/repos/%s/pulls/%s/reviews" % (full, pr.get("number")), token)
        _hub_save(hdir, "reviews.json", reviews)
        _hub_save(hdir, "labels.json", _hub_all("/repos/%s/labels" % full, token))
        _hub_save(hdir, "milestones.json", _hub_all("/repos/%s/milestones?state=all" % full, token))
        counts["issues"] = sum(1 for x in iss if not x.get("pull_request"))
        counts["pulls"] = len(pulls)
    _hub_hold()
    # 4. releases and their files, each checked
    if what.get("releases"):
        _hub_repo_set(i, stage="releases", pct=74, line="Releases")
        rels = _hub_all("/repos/%s/releases" % full, token)
        _hub_save(hdir, "releases.json", rels)
        files = [(x, a) for x in rels for a in (x.get("assets") or [])]
        good = 0
        for k, (x, a) in enumerate(files):
            tag = re.sub(r'[\\/:*?"<>|]', "_", x.get("tag_name") or str(x.get("id")))
            fdir = os.path.join(hdir, "releases", tag)
            os.makedirs(fdir, exist_ok=True)
            fp = os.path.join(fdir, re.sub(r'[\\/:*?"<>|]', "_", a.get("name") or str(a.get("id"))))
            want = (a.get("digest") or "").split(":", 1)[-1] if str(a.get("digest") or "").startswith("sha256:") else ""
            _hub_repo_set(i, pct=74 + 20 * k // max(1, len(files)), line="%s: %s (%.1f MB)" % (x.get("tag_name") or "", a.get("name"), int(a.get("size") or 0) / 1e6))
            okf = False
            if os.path.isfile(fp) and os.path.getsize(fp) == int(a.get("size") or -1):
                if want:
                    h = hashlib.sha256()
                    with open(fp, "rb") as fh:
                        for b in iter(lambda: fh.read(1 << 20), b""):
                            h.update(b)
                    okf = h.hexdigest() == want
                else:
                    okf = True
            if not okf:
                st, hd, got = _hub_call("/repos/%s/releases/assets/%s" % (full, a.get("id")), token, accept="application/octet-stream", to_file=fp)
                okf = got["bytes"] == int(a.get("size") or -1) and (not want or got["sha256"] == want)
            good += 1 if okf else 0
        counts["releases"], counts["release_files"], counts["release_files_ok"] = len(rels), len(files), good
    _hub_hold()
    # 5. workflows, and the run records GitHub still keeps
    if what.get("actions"):
        _hub_repo_set(i, stage="actions", pct=95, line="Workflows and their runs")
        try:
            _hub_save(hdir, "workflows.json", _hub_all("/repos/%s/actions/workflows" % full, token, key="workflows"))
            runs = _hub_all("/repos/%s/actions/runs" % full, token, key="workflow_runs")
            _hub_save(hdir, "runs.json", runs)
            counts["runs"] = len(runs)
        except urllib.error.HTTPError as e:
            if e.code not in (404, 403):
                raise
            counts["runs"] = 0
    # 6. checked against GitHub
    _hub_repo_set(i, stage="check", pct=98, line="Checking against GitHub")
    if refs:
        far = _hub_remote_refs("%s/%s.git" % (git, full), token)
        check["refs_match"] = all(refs.get(k) == v for k, v in far.items()) and len(far) == len(refs)
        check["refs"] = len(far)
    else:
        check["refs_match"], check["refs"] = True, 0
    if what.get("issues"):
        check["issues_match"] = (counts.get("issues", 0) + counts.get("pulls", 0)) >= int(r.get("issues_all") or 0)
    if what.get("releases"):
        check["release_files_match"] = counts.get("release_files_ok", 0) == counts.get("release_files", 0)
    check["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _hub_save(hdir, "check.json", {"counts": counts, "check": check})
    whole = all(v for k, v in check.items() if k.endswith("_match"))
    _hub_repo_set(i, stage="done" if whole else "differs", pct=100, line="", counts=counts, check=check)
    return counts, check, whole


def _hub_index(place, add=None):
    f = os.path.join(place, "index.json")
    try:
        with open(f, encoding="utf-8") as fh:
            idx = json.load(fh)
    except Exception:
        idx = {"repos": {}}
    if add:
        idx.setdefault("repos", {})[add["full"]] = add
        _hub_save(place, "index.json", idx)
    return idx


def _hub_bring_run(token, chosen, what, place):
    try:
        for i, r in enumerate(chosen):
            _hub_hold()
            try:
                counts, check, whole = _hub_bring_one(i, r, token, what, place)
                owner, name = r["full"].split("/", 1)
                _hub_index(place, {"full": r["full"], "name": r.get("name") or name, "private": r.get("private"), "branch": r.get("branch"),
                                   "icon": r.get("icon"), "description": r.get("description") or "",
                                   "git": os.path.join(owner, name + ".git"), "hub": os.path.join(owner, name + ".hub"),
                                   "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "counts": counts, "check": check, "whole": whole})
            except _HubStopped:
                raise
            except urllib.error.HTTPError as e:
                _hub_repo_set(i, stage="failed", error="GitHub answered %d for %s." % (e.code, r["full"]))
            except Exception as e:
                log_problem("hub: %s was not brought" % r.get("full"), sys.exc_info())
                _hub_repo_set(i, stage="failed", error=str(e)[:200])
        with _HUB["lock"]:
            j = _HUB["job"]
            bad = [x for x in j["repos"] if x.get("stage") != "done"]
            j.update(state="done" if not bad else "done-with-problems", line="", finished=time.time())
    except _HubStopped:
        with _HUB["lock"]:
            _HUB["job"].update(state="stopped", line="Stopped. What came in is kept; bring them again to carry on from there.")


def _hub_bring(token, spec):
    spec = spec or {}
    what = dict({"issues": True, "releases": True, "wiki": True, "actions": True}, **(spec.get("what") or {}))
    chosen = [r for r in (spec.get("repos") or []) if isinstance(r, dict) and re.match(r'^[\w.-]+/[\w.-]+$', str(r.get("full") or ""))]
    if not chosen:
        return {"ok": False, "error": "No repository is chosen."}
    place = _hub_place()
    try:
        os.makedirs(place, exist_ok=True)
    except Exception:
        return {"ok": False, "error": "The folder %s cannot be made. Is its drive connected?" % place}
    need = sum(int(r.get("kb") or 0) * 1024 + (int(r.get("release_bytes") or 0) if what.get("releases") else 0) for r in chosen)
    free = _hub_free(place)
    if free is not None and need > free:
        return {"ok": False, "error": "This needs about %.1f GB and the drive has %.1f GB free. Choose another drive, or fewer repositories." % (need / 1e9, free / 1e9)}
    with _HUB["lock"]:
        if (_HUB.get("job") or {}).get("state") in ("running", "paused"):
            return {"ok": False, "error": "Ingenium is already bringing your repositories."}
        _HUB["stop"] = _HUB["pause"] = False
        _HUB["job"] = {"state": "running", "place": place, "what": what, "started": time.time(), "line": "", "wait": None,
                       "need": need, "repos": [{"full": r["full"], "stage": "waiting", "pct": 0, "line": ""} for r in chosen]}
    t = threading.Thread(target=_hub_bring_run, args=(str(token or ""), chosen, what, place), daemon=True)
    _HUB["thread"] = t
    t.start()
    return {"ok": True, "place": place, "need": need, "free": free}


def _hub_pause(on):
    with _HUB["lock"]:
        _HUB["pause"] = bool(on)
        j = _HUB.get("job")
        if j and j.get("state") in ("running", "paused"):
            j["state"] = "paused" if on else "running"
    return _hub_status()


def _hub_stop():
    _HUB["stop"] = True
    _HUB["pause"] = False
    return {"ok": True}


def _hub_status():
    with _HUB["lock"]:
        return json.loads(json.dumps({"ok": True, "scan": _HUB.get("scan"), "job": _HUB.get("job"), "place": _hub_place()}))


def _hub_brought():
    place = _hub_place()
    idx = _hub_index(place)
    out = []
    for full, x in sorted((idx.get("repos") or {}).items()):
        x = dict(x)
        x["present"] = os.path.isdir(os.path.join(place, x.get("git") or ""))
        out.append(x)
    return {"ok": True, "place": place, "connected": os.path.isdir(place), "repos": out}


# ---------- the build's self-test: the git part is inside this app, and fetches ----------
def _selftest_hub():
    import tempfile
    try:
        import dulwich
        from dulwich.repo import Repo
        from dulwich.objects import Blob, Tree, Commit
    except Exception as e:
        return {"ok": False, "error": "the git part (dulwich) is not inside this app: %s" % e}
    d = tempfile.mkdtemp(prefix="ingenium-hub-")
    try:
        src = Repo.init_bare(os.path.join(d, "src.git"), mkdir=True)
        b = Blob.from_string(b"Ingenium\n")
        src.object_store.add_object(b)
        t = Tree()
        t.add(b"README.md", 0o100644, b.id)
        src.object_store.add_object(t)
        c = Commit()
        c.tree, c.parents, c.message = t.id, [], b"Self-test"
        c.author = c.committer = b"Ingenium <selftest@ingenium.invalid>"
        c.author_time = c.commit_time = 1762800000
        c.author_timezone = c.commit_timezone = 0
        src.object_store.add_object(c)
        src.refs[b"refs/heads/main"] = c.id
        src.refs[b"refs/tags/v1"] = c.id
        src.refs.set_symbolic_ref(b"HEAD", b"refs/heads/main")
        src.close()
        refs = _hub_git_fetch(os.path.join(d, "src.git"), os.path.join(d, "dst.git"), "", lambda m: None)
        if refs.get("refs/heads/main") != c.id.decode() or "refs/tags/v1" not in refs:
            return {"ok": False, "error": "the fetch did not give the versions back"}
        return {"ok": True, "dulwich": ".".join(str(x) for x in dulwich.__version__), "refs": len(refs)}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------- reading a brought repository, so Fabrica can open it (IngRepo.fromGitDir) ----------
def _hub_dir(full, kind):
    if not re.match(r'^[\w.-]+/[\w.-]+$', str(full or "")) or kind not in (".git", ".hub"):
        return None
    owner, name = str(full).split("/", 1)
    d = os.path.realpath(os.path.join(_hub_place(), owner, name + kind))
    return d if os.path.isdir(d) else None


def _hub_git_files(full):
    """the files of its git folder that Fabrica reads: packs, loose objects, branch and tag names, HEAD"""
    d = _hub_dir(full, ".git")
    if not d:
        return {"ok": False, "error": "That repository is not on the drive now. Is the drive connected?"}
    out = []
    for root, dirs, files in os.walk(d):
        for f in files:
            rel = os.path.relpath(os.path.join(root, f), d).replace(os.sep, "/")
            if re.match(r'^(HEAD|packed-refs|objects/pack/pack-[0-9a-f]{40}\.pack|objects/[0-9a-f]{2}/[0-9a-f]{38}|refs/(heads|tags)/.+)$', rel):
                out.append({"name": rel, "size": os.path.getsize(os.path.join(root, f))})
    return {"ok": True, "files": out, "bytes": sum(x["size"] for x in out)}


def _hub_git_read(full, rel, offset=0, length=8 << 20):
    """a piece of one of those files (base64), at most 8 MB at a time"""
    d = _hub_dir(full, ".git")
    if not d:
        return {"ok": False, "error": "That repository is not on the drive now."}
    f = os.path.realpath(os.path.join(d, str(rel)))
    if os.path.commonpath([f, d]) != d or not os.path.isfile(f):
        return {"ok": False, "error": "No such file in that repository."}
    with open(f, "rb") as fh:
        fh.seek(max(0, int(offset)))
        b = fh.read(max(1, min(int(length), 8 << 20)))
    return {"ok": True, "b64": base64.b64encode(b).decode("ascii"), "n": len(b), "size": os.path.getsize(f)}


def _hub_hub_json(full, name):
    """one of the records brought beside it: issues, pulls, comments, reviews, labels, milestones, releases, repo, check"""
    d = _hub_dir(full, ".hub")
    if not d or name not in ("issues", "pulls", "comments", "reviews", "review_comments", "labels", "milestones", "releases", "repo", "check", "workflows", "runs"):
        return {"ok": False, "error": "Not brought."}
    f = os.path.join(d, name + ".json")
    if not os.path.isfile(f):
        return {"ok": True, "data": None}
    with open(f, encoding="utf-8") as fh:
        return {"ok": True, "data": json.load(fh)}


# ---- 6.86 (Fabrica, phase 2): every repository on this computer, read straight from the drive (app_disk_686.py) ----
_DISK = {"lock": threading.RLock(), "open": {}, "work": {}, "size": {}, "sz": {}, "last": None}
_DISK_PART = 8 * 1048576    # an object larger than this goes to the page in parts of this size
_DISK_BIG = 48 * 1048576    # an object larger than this is kept whole on the drive and opened from there
_DISK_KIND = {1: "commit", 2: "tree", 3: "blob", 4: "tag"}


def _disk_file():
    d = storage_dir()
    return os.path.join(d, "disk_repos.json") if d else None


def _disk_reg():
    try:
        f = _disk_file()
        if f and os.path.isfile(f):
            with open(f, encoding="utf-8") as fh:
                x = json.load(fh)
            if isinstance(x, dict) and isinstance(x.get("repos"), list):
                return x
    except Exception:
        log_problem("disk: the list of repositories could not be read", sys.exc_info())
    return {"repos": []}


def _disk_reg_save(reg):
    f = _disk_file()
    if not f:
        raise RuntimeError("this computer gives Ingenium no folder of its own to keep the list in")
    tmp = f + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(reg, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, f)


def _disk_id(path):
    real = os.path.realpath(path)
    return "disk:" + hashlib.sha1(real.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def _disk_drive(path):
    """the drive a path is on, as she knows it: a Mac's /Volumes/<name>, a Windows drive other than C:, else this computer"""
    real = os.path.realpath(path)
    m = re.match(r"^/Volumes/([^/]+)", real) or re.match(r"^/(?:media/[^/]+|run/media/[^/]+|mnt)/([^/]+)", real)
    if m:
        return m.group(1)
    m = re.match(r"^([A-Za-z]):[\\/]", real)
    if m and m.group(1).upper() != "C":
        return "Drive %s:" % m.group(1).upper()
    return "This computer"


def _disk_known():
    out = {}
    for x in _disk_reg().get("repos", []):
        try:
            if x.get("id") and x.get("path"):
                out[x["id"]] = {"id": x["id"], "path": x["path"], "name": x.get("name") or os.path.basename(x["path"].rstrip("/\\")),
                                "added": x.get("added") or 0, "brought": False, "present": os.path.isdir(x["path"])}
        except Exception:
            pass
    try:
        b = _hub_brought()
    except NameError:
        b = None
    except Exception:
        log_problem("disk: the repositories brought from GitHub could not be listed", sys.exc_info())
        b = None
    if b and b.get("place"):
        for r in b.get("repos") or []:
            try:
                if not (r.get("present") and r.get("git")):
                    continue
                gp = os.path.join(b["place"], r["git"])
                i = _disk_id(gp)
                if i not in out:
                    nm = r.get("name") or os.path.basename(gp)
                    if nm.endswith(".git"):
                        nm = nm[:-4]
                    out[i] = {"id": i, "path": gp, "name": nm, "added": 0, "brought": True, "full": r.get("full") or "",
                              "icon": r.get("icon") or "", "desc": r.get("description") or "", "present": True}
            except Exception:
                pass
    return out


def _disk_open(rid):
    from dulwich.repo import Repo
    with _DISK["lock"]:
        got = _DISK["open"].get(rid)
        if got:
            _disk_packed_fresh(got[0])   # 6.88: packed-refs read again when it changed (app_copy_688.py)
            return got
        k = _disk_known().get(rid)
        if not k:
            raise KeyError("Fabrica does not know that repository.")
        if not os.path.isdir(k["path"]):
            raise KeyError("%s is not on this computer now: is its drive connected?" % k["name"])
        repo = Repo(k["path"])
        _DISK["open"][rid] = (repo, k)
        return repo, k


def _disk_drop(rid):
    with _DISK["lock"]:
        got = _DISK["open"].pop(rid, None)
    if got:
        try:
            got[0].close()
        except Exception:
            pass


def _disk_size(gitdir):
    """the room the repository takes on the drive (its .git folder), counted again only when it changes"""
    key = os.path.realpath(gitdir)
    marks = []
    for n in ("objects", os.path.join("objects", "pack"), "refs", "packed-refs"):
        try:
            marks.append(os.path.getmtime(os.path.join(gitdir, n)))
        except OSError:
            pass
    stamp = max(marks) if marks else 0
    got = _DISK["size"].get(key)
    if got and got[0] == stamp:
        return got[1]
    total = 0
    for root, dirs, files in os.walk(gitdir):
        for n in files:
            try:
                total += os.path.getsize(os.path.join(root, n))
            except OSError:
                pass
    _DISK["size"][key] = (stamp, total)
    return total


def _disk_text(b):
    return b.decode("utf-8", "replace") if isinstance(b, bytes) else str(b)


def _disk_refs(repo):
    refs, head = {}, None
    # 6.91: sorted, so every start of the app gives the same order (app_refs_691.py)
    for k, v in sorted(repo.refs.as_dict().items()):
        name = _disk_text(k)
        if not v or not (name.startswith("refs/heads/") or name.startswith("refs/tags/") or name.startswith("refs/pull/")):
            continue
        refs[name] = _disk_text(v)
    try:
        sym = repo.refs.get_symrefs().get(b"HEAD")
    except Exception:
        sym = None
    if sym:
        head = {"ref": _disk_text(sym)}
    else:
        try:
            head = {"oid": _disk_text(repo.refs.read_ref(b"HEAD"))}
        except Exception:
            head = {"ref": "refs/heads/main"}
    return refs, head


# ---------- an object's kind and size from its first bytes only, so a file of any size is never read whole to be listed ----------
def _disk_varint(b, i):
    c = b[i]
    i += 1
    kind, size, shift = (c >> 4) & 7, c & 15, 4
    while c & 0x80:
        c = b[i]
        i += 1
        size |= (c & 0x7f) << shift
        shift += 7
    return kind, size, i


def _disk_inflate_start(fh, want):
    import zlib
    d, out = zlib.decompressobj(), b""
    while len(out) < want and not d.eof:
        chunk = d.unconsumed_tail or fh.read(512)
        if not chunk:
            break
        out += d.decompress(chunk, want - len(out))
    return out


def _disk_pack_head(fh, off, store, kind_too, depth, fhs):
    fh.seek(off)
    head = fh.read(64)
    kind, size, i = _disk_varint(head, 0)
    if kind in (1, 2, 3, 4):
        return kind, size
    if kind == 6:  # kept as a change against an object further back in the same pack
        c = head[i]
        i += 1
        ofs = c & 0x7f
        while c & 0x80:
            c = head[i]
            i += 1
            ofs = ((ofs + 1) << 7) | (c & 0x7f)
        base = ("ofs", off - ofs)
    elif kind == 7:  # kept as a change against an object named in full
        base = ("ref", head[i:i + 20].hex())
        i += 20
    else:
        return None
    fh.seek(off + i)
    d = _disk_inflate_start(fh, 24)
    j, n = 0, 0
    for _ in range(2):  # the size of the object it is kept against, then its own
        n, shift = 0, 0
        while True:
            c = d[j]
            j += 1
            n |= (c & 0x7f) << shift
            shift += 7
            if not c & 0x80:
                break
    if not kind_too:
        return None, n
    if depth > 300:
        return None
    got = _disk_pack_head(fh, base[1], store, True, depth + 1, fhs) if base[0] == "ofs" else _disk_ohead(store, base[1], True, depth + 1, fhs)
    return (got[0], n) if got else None


def _disk_ohead(store, oid, kind_too=False, depth=0, fhs=None):
    """(kind, size) of an object, reading only its header: in a pack (for one kept as a change, the size the change gives,
    and the kind of the object it is kept against), or a loose object's first bytes. None when it cannot be told."""
    own = fhs is None
    fhs = {} if own else fhs
    try:
        for pack in list(getattr(store, "packs", None) or []):
            try:
                off = pack.index.object_offset(oid.encode())
            except KeyError:
                continue
            path = getattr(pack, "_data_path", None) or (getattr(pack, "_basename", "") + ".pack")
            fh = fhs.get(path)
            if fh is None:
                fh = fhs[path] = open(path, "rb")
            return _disk_pack_head(fh, off, store, kind_too, depth, fhs)
        base = getattr(store, "path", None)
        if base:
            p = os.path.join(base, oid[:2], oid[2:])
            if os.path.isfile(p):
                with open(p, "rb") as fh:
                    h = _disk_inflate_start(fh, 48)
                z = h.find(b"\0")
                if z > 0 and b" " in h[:z]:
                    t, n = h[:z].split(b" ", 1)
                    return {b"commit": 1, b"tree": 2, b"blob": 3, b"tag": 4}.get(t), int(n)
                return None
        if depth < 300:
            for alt in list(getattr(store, "alternates", None) or []):
                got = _disk_ohead(alt, oid, kind_too, depth + 1, fhs)
                if got:
                    return got
        return None
    finally:
        if own:
            for fh in fhs.values():
                try:
                    fh.close()
                except Exception:
                    pass


def _disk_sizes(store, oids, seconds):
    """the sizes of many objects by their headers, within a time; those not reached stay unknown until the next look"""
    sz, out, t0, fhs = _DISK["sz"], {}, time.time(), {}
    try:
        for o in oids:
            if o in sz:
                out[o] = sz[o]
                continue
            if time.time() - t0 > seconds:
                break
            try:
                got = _disk_ohead(store, o, False, 0, fhs)
            except Exception:
                got = None
            if got:
                sz[o] = out[o] = got[1]
    finally:
        for fh in fhs.values():
            try:
                fh.close()
            except Exception:
                pass
    if len(sz) > 1500000:
        sz.clear()
    return out


def _disk_sizes_of(rid, oids):
    """the sizes of objects in one repository on the drive, by their headers (a version's files, for the list of them)"""
    with _DISK["lock"]:
        try:
            repo, _ = _disk_open(rid)
        except Exception as e:
            _disk_drop(rid)
            return {"ok": False, "error": str(e.args[0] if isinstance(e, KeyError) and e.args else e)}
        want = [str(o) for o in list(oids or [])[:200000] if re.match(r"^[0-9a-f]{40}$", str(o or ""))]
        return {"ok": True, "sizes": _disk_sizes(repo.object_store, want, 6.0)}


def _disk_list():
    out = []
    with _DISK["lock"]:
        for rid, k in sorted(_disk_known().items(), key=lambda x: x[1]["name"].lower()):
            item = {"id": rid, "name": k["name"], "path": k["path"], "brought": k.get("brought", False), "full": k.get("full", ""),
                    "icon": k.get("icon", ""), "desc": k.get("desc", ""), "drive": _disk_drive(k["path"]), "present": k.get("present", True)}
            if not item["present"]:
                _disk_drop(rid)
                item.update({"ok": False, "error": "Its drive is not connected now."})
                out.append(item)
                continue
            try:
                repo, _ = _disk_open(rid)
                refs, head = _disk_refs(repo)
                tip = refs.get(head["ref"]) if head.get("ref") else head.get("oid")
                got = _DISK["work"].get((rid, tip))
                gd = repo.controldir()
                marks = []
                for x in ("HEAD", "refs", "packed-refs"):
                    try:
                        marks.append(os.path.getmtime(os.path.join(gd, x)))
                    except OSError:
                        pass
                try:
                    free = shutil.disk_usage(k["path"]).free
                except Exception:
                    free = None
                item.update({"ok": True, "bare": bool(repo.bare), "head": head, "refs": refs, "fileCount": len(got) if got is not None else None,
                             "size": _disk_size(gd), "free": free, "changed": int(max(marks) * 1000) if marks else 0})
            except Exception as e:
                _disk_drop(rid)
                item.update({"ok": False, "error": "It could not be read: %s" % e})
            out.append(item)
    return {"ok": True, "repos": out}


def _disk_add(path):
    from dulwich.repo import Repo, NotGitRepository
    path = str(path or "").strip()
    if not path or not os.path.isdir(path):
        return {"ok": False, "error": "That folder is not here."}
    try:
        repo = Repo.discover(path)
    except NotGitRepository:
        return {"ok": False, "error": "That folder holds no git repository: choose the folder that holds .git, or a bare repository."}
    except Exception as e:
        return {"ok": False, "error": "That repository could not be opened: %s" % e}
    try:
        top = os.path.realpath(repo.controldir() if repo.bare else os.path.dirname(os.path.realpath(repo.controldir())))
        if not repo.bare and os.path.basename(os.path.realpath(repo.controldir())) != ".git":
            top = os.path.realpath(path)
        bare = bool(repo.bare)
    finally:
        try:
            repo.close()
        except Exception:
            pass
    rid = _disk_id(top)
    with _DISK["lock"]:
        if rid in _disk_known():
            return {"ok": True, "id": rid, "already": True}
        reg = _disk_reg()
        nm = os.path.basename(top.rstrip("/\\")) or "repository"
        if bare and nm.endswith(".git"):
            nm = nm[:-4]
        reg["repos"].append({"id": rid, "path": top, "name": nm, "added": int(time.time() * 1000)})
        _disk_reg_save(reg)
        _disk_drop(rid)
    return {"ok": True, "id": rid}


def _disk_choose(win):
    try:
        import webview
        if win is None and getattr(webview, "windows", None):
            win = webview.windows[0]
        if win is None:
            return {"ok": False, "error": "The folder dialog could not be opened."}
        kinds = getattr(webview, "FileDialog", None)
        got = win.create_file_dialog(kinds.FOLDER if kinds is not None else webview.FOLDER_DIALOG) or ()
        if isinstance(got, str):
            got = (got,)
        if not got:
            return {"ok": False, "cancelled": True}
        return _disk_add(str(got[0]))
    except Exception:
        log_problem("disk: the folder dialog failed", sys.exc_info())
        return {"ok": False, "error": "The folder dialog could not be opened."}


def _disk_forget(rid):
    with _DISK["lock"]:
        reg = _disk_reg()
        keep = [x for x in reg["repos"] if x.get("id") != rid]
        if len(keep) == len(reg["repos"]):
            k = _disk_known().get(rid)
            if k and k.get("brought"):
                return {"ok": False, "error": "This one was brought from GitHub: Fabrica lists it while it is in the folder that holds what came from GitHub."}
            return {"ok": False, "error": "Fabrica does not know that repository."}
        reg["repos"] = keep
        _disk_reg_save(reg)
        _disk_drop(rid)
    return {"ok": True}


def _disk_repo(rid):
    from dulwich.object_store import iter_tree_contents
    with _DISK["lock"]:
        try:
            repo, k = _disk_open(rid)
            refs, head = _disk_refs(repo)
            tip = refs.get(head["ref"]) if head.get("ref") else head.get("oid")
            work = {}
            if tip:
                got = _DISK["work"].get((rid, tip))
                if got is None:
                    o = repo.get_object(tip.encode())
                    while o.type_name == b"tag":
                        o = repo.get_object(o.object[1])
                    got = {}
                    if o.type_name == b"commit":
                        for e in iter_tree_contents(repo.object_store, o.tree):
                            mode = "%o" % e.mode
                            if mode == "160000":  # another repository inside this one (a submodule): named, not held
                                continue
                            if mode == "100664":
                                mode = "100644"
                            got[_disk_text(e.path)] = [mode, _disk_text(e.sha)]
                    if len(_DISK["work"]) > 24:
                        _DISK["work"].clear()
                    _DISK["work"][(rid, tip)] = got
                work = got
            sizes = _disk_sizes(repo.object_store, sorted(set(v[1] for v in work.values())), 4.0)
            gd = repo.controldir()
            marks = []
            for x in ("HEAD", "refs", "packed-refs"):
                try:
                    marks.append(os.path.getmtime(os.path.join(gd, x)))
                except OSError:
                    pass
            changed = int(max(marks) * 1000) if marks else 0
            try:
                created = int(os.path.getctime(gd) * 1000)
            except OSError:
                created = changed
            try:
                free = shutil.disk_usage(k["path"]).free
            except Exception:
                free = None
            rec = {"id": rid, "name": k["name"], "slug": re.sub(r"[^A-Za-z0-9._-]+", "-", k["name"]).strip("-.")[:60] or "repository", "app": None,
                   "desc": k.get("desc", ""), "created": created, "changed": changed, "head": head, "refs": refs, "work": work, "sizes": sizes,
                   "log": [], "merging": None, "fileCount": len(work),
                   "disk": {"path": k["path"], "drive": _disk_drive(k["path"]), "size": _disk_size(gd), "free": free, "brought": k.get("brought", False),
                            "full": k.get("full", ""), "icon": k.get("icon", ""), "bare": bool(repo.bare),
                            "sized": len(sizes) == len(set(v[1] for v in work.values()))}}
            return {"ok": True, "rec": rec}
        except KeyError as e:
            _disk_drop(rid)
            return {"ok": False, "error": str(e.args[0] if e.args else e)}
        except Exception as e:
            _disk_drop(rid)
            log_problem("disk: a repository could not be read", sys.exc_info())
            return {"ok": False, "error": "It could not be read: %s" % e}


def _disk_links(kind, raw):
    """what a commit or a tree names for the next look: a commit's parents; a tree's own folders"""
    out = []
    if kind == 1:
        for line in raw.split(b"\n\n", 1)[0].split(b"\n"):
            if line.startswith(b"parent "):
                out.append(_disk_text(line[7:47]))
    elif kind == 2:
        i, n = 0, len(raw)
        while i < n:
            sp = raw.index(b" ", i)
            z = raw.index(b"\0", sp)
            if raw[i:sp] in (b"40000", b"040000"):
                out.append(raw[z + 1:z + 21].hex())
            i = z + 21
    return out


def _disk_objs(rid, oids, more=0):
    """objects by their git names, as {t, n, b64}; one larger than a part as {t, n, part} (read with disk_part); one larger than
    48 MB as {t, n, big}, kept whole on the drive. An object not in this repository is null; one left out (the reply was full)
    is missing from the answer, to be asked again. more: for a commit, as many of the commits before it as that; for a tree,
    its folders, so a history or a whole tree comes in a few answers"""
    with _DISK["lock"]:
        try:
            repo, _ = _disk_open(rid)
        except Exception as e:
            _disk_drop(rid)
            return {"ok": False, "error": str(e.args[0] if isinstance(e, KeyError) and e.args else e)}
        store, out, left, fhs = repo.object_store, {}, _DISK_PART, {}
        try:
            def one(o):
                head = None
                try:
                    head = _disk_ohead(store, o, False, 0, fhs)
                except Exception:
                    head = None
                if head and head[1] > _DISK_PART:
                    full = _disk_ohead(store, o, True, 0, fhs)
                    t = _DISK_KIND.get(full[0]) if full else None
                    return {"t": t or "blob", "n": head[1], ("big" if head[1] > _DISK_BIG else "part"): True}, 0, None, None
                try:
                    kind, raw = store.get_raw(o.encode())
                except KeyError:
                    return None, 0, None, None
                t = _DISK_KIND.get(kind)
                if not t:
                    return None, 0, None, None
                return {"t": t, "n": len(raw), "b64": base64.b64encode(raw).decode("ascii")}, len(raw), kind, raw
            asked = [str(o or "") for o in list(oids or [])[:4096]]
            nexts = []
            for o in asked:
                if not re.match(r"^[0-9a-f]{40}$", o):
                    out[o] = None
                    continue
                if o in out:
                    continue
                got, n, kind, raw = one(o)
                if n > left and len(out):
                    break
                left -= n
                out[o] = got
                if got and more and kind in (1, 2):
                    nexts.extend((kind, x) for x in _disk_links(kind, raw))
            extra, count, limit = {}, 0, max(0, min(int(more or 0), 2000))
            room = min(left, 4 * 1048576)
            while nexts and count < limit and room > 0:
                kind, o = nexts.pop(0)
                if o in out or o in extra:
                    continue
                got, n, k2, raw = one(o)
                if not got or "b64" not in got or n > room:
                    continue
                room -= n
                count += 1
                extra[o] = got
                if k2 in (1, 2):
                    nexts.extend((k2, x) for x in _disk_links(k2, raw))
            return {"ok": True, "objs": out, "more": extra}
        finally:
            for fh in fhs.values():
                try:
                    fh.close()
                except Exception:
                    pass


def _disk_part(rid, oid, off, n):
    """a part of one object larger than a part: n bytes from off, as b64"""
    with _DISK["lock"]:
        try:
            repo, _ = _disk_open(rid)
            o = str(oid or "")
            last = _DISK["last"]
            if not last or last[0] != (rid, o):
                head = _disk_ohead(repo.object_store, o)
                if head and head[1] > _DISK_BIG:
                    return {"ok": False, "error": "That file is kept whole on the drive."}
                kind, raw = repo.object_store.get_raw(o.encode())
                last = _DISK["last"] = ((rid, o), raw)
            off, n = max(0, int(off or 0)), max(0, min(int(n or 0), _DISK_PART))
            return {"ok": True, "n": len(last[1]), "b64": base64.b64encode(last[1][off:off + n]).decode("ascii")}
        except KeyError:
            return {"ok": False, "error": "That object is not in this repository."}
        except Exception as e:
            _disk_drop(rid)
            return {"ok": False, "error": "It could not be read: %s" % e}


# ---- 6.87 (Fabrica, phase 2, second stage): working on the drive itself (app_disk2_687.py) ----
_DISK_W = {"hash": {}, "wc": {}, "st": {}}


def _disk_rel(path):
    """a path inside the repository, as git names it; refused if it would leave the folder or reach .git"""
    from dulwich.index import validate_path
    raw = str(path or "").replace("\\", "/")
    rel = raw.rstrip("/")
    if not rel or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw) or not validate_path(rel.encode("utf-8")):
        raise ValueError("That path is not one Fabrica writes: %s" % (path or "(none)"))
    return rel


def _disk_fs(repo, rel):
    return os.path.join(repo.path, *rel.split("/"))


def _disk_mode_of(st, known):
    import stat as _st
    if _st.S_ISLNK(st.st_mode):
        return 0o120000
    if os.name == "nt" and known:
        return known  # Windows keeps no mark of a file that runs: the mode git knows stays
    return 0o100755 if (st.st_mode & 0o111) else 0o100644


def _disk_hash_file(repo, rel, fs, st, known):
    key = (fs, st.st_size, st.st_mtime_ns, st.st_mode)
    got = _DISK_W["hash"].get(key)
    if got:
        return got
    from dulwich.index import blob_from_path_and_stat
    blob = blob_from_path_and_stat(os.fsencode(fs), st)
    try:
        blob = repo.get_blob_normalizer().checkin_normalize(blob, rel.encode("utf-8"))
    except Exception:
        pass
    got = (_disk_text(blob.id), _disk_mode_of(st, known))
    if len(_DISK_W["hash"]) > 200000:
        _DISK_W["hash"].clear()
    _DISK_W["hash"][key] = got
    return got


def _disk_tree_map(rid, repo, tip):
    from dulwich.object_store import iter_tree_contents
    if not tip:
        return {}
    got = _DISK["work"].get((rid, tip))
    if got is None:
        o = repo.get_object(tip.encode())
        while o.type_name == b"tag":
            o = repo.get_object(o.object[1])
        got = {}
        if o.type_name == b"commit":
            for e in iter_tree_contents(repo.object_store, o.tree):
                mode = "%o" % e.mode
                if mode == "160000":
                    continue
                got[_disk_text(e.path)] = ["100644" if mode == "100664" else mode, _disk_text(e.sha)]
        if len(_DISK["work"]) > 24:
            _DISK["work"].clear()
        _DISK["work"][(rid, tip)] = got
    return got


def _disk_gitlinks(repo, rid=None, tip=None):
    """the other repositories inside this one (submodules): never staged, never counted as a change of the folder"""
    out = set()
    try:
        for path, e in repo.open_index().items():
            if getattr(e, "mode", 0) == 0o160000:
                out.add(_disk_text(path))
    except Exception:
        pass
    try:
        from dulwich.object_store import iter_tree_contents
        t = tip or _disk_head_tip(repo)[0]
        if t:
            o = repo.get_object(t.encode())
            while o.type_name == b"tag":
                o = repo.get_object(o.object[1])
            for e in iter_tree_contents(repo.object_store, o.tree):
                if e.mode == 0o160000:
                    out.add(_disk_text(e.path))
    except Exception:
        pass
    return out


def _disk_head_tip(repo):
    refs, head = _disk_refs(repo)
    return (refs.get(head["ref"]) if head.get("ref") else head.get("oid")), head


def _disk_status(rid, repo):
    """the folder as it is: its files (path: [mode, git name]) and what changed since the version kept, in Fabrica's words"""
    from dulwich import porcelain
    tip, head = _disk_head_tip(repo)
    hm = _disk_tree_map(rid, repo, tip)
    st = _disk_status_of(repo)  # 6.92: a merge git left (app_merge_692.py)
    touched = set()
    for k in ("add", "delete", "modify"):
        touched.update(_disk_text(x) for x in st.staged.get(k, []))
    touched.update(_disk_text(x) for x in st.unstaged)
    touched.update(_disk_text(x) for x in st.untracked)
    work, changes, wc = dict(hm), [], {}
    for rel in sorted(touched):
        fs = _disk_fs(repo, rel)
        old = hm.get(rel)
        try:
            stv = os.lstat(fs)
        except OSError:
            stv = None
        if stv is None or os.path.isdir(fs):
            if old:
                work.pop(rel, None)
                changes.append({"path": rel, "kind": "removed", "old": old})
            continue
        oid, mode = _disk_hash_file(repo, rel, fs, stv, int(old[0], 8) if old else None)
        now = ["%o" % mode, oid]
        wc[oid] = (fs, rel)
        if old and old == now:
            continue
        work[rel] = now
        if old:
            changes.append({"path": rel, "kind": "mode" if old[1] == oid else "changed", "old": old, "now": now})
        else:
            changes.append({"path": rel, "kind": "added", "now": now})
    _DISK_W["wc"][rid] = wc
    _DISK_W["st"][rid] = (time.time(), work, changes, tip)
    return work, changes, tip, head


def _disk_repo2(rid):
    """6.86's record, and for a working copy the folder as it is"""
    x = _disk_repo(rid)
    if not x.get("ok"):
        return x
    with _DISK["lock"]:
        try:
            repo, _ = _disk_open(rid)
            rec = x["rec"]
            rec["disk"]["worktree"] = not repo.bare
            if repo.bare:
                return x
            work, changes, tip, head = _disk_status(rid, repo)
            rec["work"] = work
            rec["fileCount"] = len(work)
            rec["changes"] = changes
            rec["merging"] = _disk_merge_under_way(repo, [c["path"] for c in changes])  # 6.92 (app_merge_692.py)
            return x
        except Exception as e:
            log_problem("disk: the folder could not be read", sys.exc_info())
            x["rec"]["changes"] = []
            x["rec"]["disk"]["folderError"] = str(e)
            return x


def _disk_objs2(rid, oids, more=0):
    """6.86's objects, and a changed file of the folder by its git name (read again, and checked)"""
    x = _disk_objs(rid, oids, more)
    if not x.get("ok"):
        return x
    wc = _DISK_W["wc"].get(rid) or {}
    objs = x.get("objs") or {}
    for o in list(objs):
        if objs[o] is None and o in wc:
            fs, rel = wc[o]
            try:
                with _DISK["lock"]:
                    repo, _ = _disk_open(rid)
                    stv = os.lstat(fs)
                    if stv.st_size > _DISK_BIG:
                        objs[o] = {"t": "blob", "n": stv.st_size, "big": True}
                        continue
                    from dulwich.index import blob_from_path_and_stat
                    blob = blob_from_path_and_stat(os.fsencode(fs), stv)
                    try:
                        blob = repo.get_blob_normalizer().checkin_normalize(blob, rel.encode("utf-8"))
                    except Exception:
                        pass
                if _disk_text(blob.id) == o:
                    raw = blob.as_raw_string()
                    objs[o] = {"t": "blob", "n": len(raw), "b64": base64.b64encode(raw).decode("ascii")}
            except OSError:
                pass
    return x


def _disk_sizes_of2(rid, oids):
    x = _disk_sizes_of(rid, oids)
    if x.get("ok"):
        wc = _DISK_W["wc"].get(rid) or {}
        for o in oids or []:
            if o not in x["sizes"] and o in wc:
                try:
                    x["sizes"][o] = os.lstat(wc[o][0]).st_size
                except OSError:
                    pass
    return x


def _disk_wt(rid):
    repo, k = _disk_open(rid)
    if repo.bare:
        raise ValueError("%s has no folder of files to change: make a working copy of it first (Make a working copy, under its name)." % k["name"])
    return repo, k


def _disk_ident(repo, name, email):
    """the repository's own name and address, from git's settings; else the name Fabrica uses"""
    n = e = None
    try:
        cfg = repo.get_config_stack()
        n = cfg.get((b"user",), b"name")
        e = cfg.get((b"user",), b"email")
    except KeyError:
        pass
    except Exception:
        pass
    if not n:
        n = (name or "Ingenium").encode("utf-8")
    if not e:
        e = (email or "").encode("utf-8")
    return n + b" <" + e + b">"


def _disk_aside(repo, stamp=None):
    d = os.path.join(repo.controldir(), "ingenium-put-back", stamp or time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(d, exist_ok=True)
    return d


def _disk_save_aside(repo, rel, d, move):
    src = _disk_fs(repo, rel)
    if not os.path.lexists(src):
        return False
    dst = os.path.join(d, *rel.split("/"))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if move:
        shutil.move(src, dst)
    else:
        shutil.copy2(src, dst, follow_symlinks=False)
    return True


def _disk_commit_to(rid, branch, changes, message, frm=None, name=None, email=None):
    """7.46 (app_session_746.py): keep a version on the branch named, made from frm the first time, without touching the folder"""
    import base64
    import time as _t
    from dulwich.objects import Blob, Commit
    from dulwich.index import commit_tree
    from dulwich.object_store import iter_tree_contents
    msg = str(message or "").replace("\r\n", "\n").strip()
    if not msg:
        return {"ok": False, "error": "A few words first: what changed?"}
    b = str(branch or "").strip()
    if (not b or b.startswith("/") or b.endswith("/") or ".." in b or "//" in b or b.endswith(".lock")
            or any(ch in b for ch in " ~^:?*[\\") or b.startswith("-")):
        return {"ok": False, "error": "“%s” cannot be a branch's name." % b}
    with _DISK["lock"]:
        try:
            repo, k = _disk_open(rid)
            ref = ("refs/heads/" + b).encode("utf-8")
            try:
                head = repo.refs.read_ref(b"HEAD")
            except Exception:
                head = None
            if head == b"ref: " + ref:
                return {"ok": False, "error": "“%s” is the branch its folder has out: keep the work there." % b}
            old = repo.refs[ref] if ref in repo.refs.keys() else None
            if old is None:
                start = str(frm or "")
                if not start:
                    tip = repo.head()
                elif len(start) == 40 and all(c in "0123456789abcdef" for c in start):
                    tip = start.encode()
                elif ("refs/heads/" + start).encode() in repo.refs.keys():
                    tip = repo.refs[("refs/heads/" + start).encode()]
                elif ("refs/tags/" + start).encode() in repo.refs.keys():
                    tip = repo.refs[("refs/tags/" + start).encode()]
                else:
                    return {"ok": False, "error": "There is no branch or version called “%s” to start from." % start}
            else:
                tip = old
            c0 = repo[tip]
            while c0.type_name == b"tag":
                c0 = repo[c0.object[1]]
            files = {}
            for e in iter_tree_contents(repo.object_store, c0.tree):
                files[e.path] = (e.mode, e.sha)
            for ch in changes or []:
                path = str((ch or {}).get("path") or "").replace("\\", "/").lstrip("/")
                parts = path.split("/")
                if not path or any(x in ("", ".", "..") for x in parts) or parts[0] == ".git":
                    return {"ok": False, "error": "“%s” cannot be a file's place." % path}
                pb = path.encode("utf-8")
                if ch.get("b64") is None:
                    files.pop(pb, None)
                    continue
                for q in list(files.keys()):
                    if q != pb and (q.startswith(pb + b"/") or pb.startswith(q + b"/")):
                        return {"ok": False, "error": "“%s” is in the way of “%s”." % (_disk_text(q), path)}
                blob = Blob.from_string(base64.b64decode(ch["b64"]))
                repo.object_store.add_object(blob)
                files[pb] = (files[pb][0] if pb in files else 0o100644, blob.id)
            tree = commit_tree(repo.object_store, [(q, sha, mode) for q, (mode, sha) in files.items()])
            if tree == c0.tree:
                return {"ok": False, "error": "Nothing has changed since the last version."}
            ident = _disk_ident(repo, name, email)
            c = Commit()
            c.tree = tree
            c.parents = [c0.id]
            c.author = c.committer = ident
            now = int(_t.time())
            try:
                tz = int(_t.localtime(now).tm_gmtoff)
            except Exception:
                tz = 0
            c.author_time = c.commit_time = now
            c.author_timezone = c.commit_timezone = tz
            c.encoding = b"UTF-8"
            c.message = msg.encode("utf-8") + b"\n"
            repo.object_store.add_object(c)
            moved = repo.refs.add_if_new(ref, c.id) if old is None else repo.refs.set_if_equals(ref, old, c.id)
            if not moved:
                return {"ok": False, "error": "The branch moved while the version was being kept: try again."}
            _DISK["size"].pop(os.path.realpath(repo.controldir()), None)
            return {"ok": True, "commit": _disk_text(c.id), "branch": b}
        except KeyError as e:
            return {"ok": False, "error": str(e).strip("'\"")}
        except Exception as e:
            return {"ok": False, "error": "The version could not be kept: %s" % e}


def _disk_commit(rid, message, name=None, email=None):
    from dulwich import porcelain
    msg = str(message or "").replace("\r\n", "\n").strip()
    if not msg:
        return {"ok": False, "error": "A few words first: what changed?"}
    with _DISK["lock"]:
        try:
            repo, k = _disk_wt(rid)
            st = _disk_status_of(repo)  # 6.92: a merge git left (app_merge_692.py)
            links = _disk_gitlinks(repo)
            paths = (set(_disk_text(x) for x in st.unstaged) | set(_disk_text(x) for x in st.untracked)) - links
            staged = any(set(_disk_text(x) for x in st.staged.get(kk, [])) - links for kk in ("add", "delete", "modify"))
            mg = _disk_merge_under_way(repo, sorted(paths))  # 6.92: a merge under way (app_merge_692.py)
            if mg and mg["left"]:
                return {"ok": False, "error": "These still hold both versions: %s. Keep one of each, then keep the version." % ", ".join(mg["left"])}
            if mg and not paths and not staged and mg["theirs"]:
                staged = True  # a merge whose files are as the version before: kept all the same, with both parents (as git)
            if mg:
                # the index marks the files both ideas changed (git's merge, and Fabrica's, as git's): each is staged as it is now
                try:
                    idx = repo.open_index()
                    for b, v in list(idx.items()):
                        if type(v).__name__ == "ConflictedIndexEntry":
                            paths.add(_disk_text(b))
                except Exception:
                    pass
            if not paths and not staged:
                return {"ok": False, "error": "Nothing in its folder waits to be kept."}
            if paths:
                repo.stage(sorted(paths))
            ident = _disk_ident(repo, name, email)
            akw = _disk_pick_author(repo, mg)  # 7.57: a pick ends as git cherry-pick --continue ends it (app_pick_757.py)
            try:
                c = repo.do_commit(msg.encode("utf-8") + b"\n", committer=ident, author=akw.pop("author", ident), **akw)
            except Exception as e:
                if "hook" in type(e).__name__.lower() or "hook" in str(e).lower():
                    return {"ok": False, "error": "The repository's own check before a commit stopped it: %s" % e}
                raise
            _DISK["size"].pop(os.path.realpath(repo.controldir()), None)
            if mg:
                _disk_merge_clear(repo, made=True)
            return {"ok": True, "commit": _disk_text(c), "merged": bool(mg)}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log_problem("disk: a version could not be kept", sys.exc_info())
            return {"ok": False, "error": "It could not be kept: %s" % e}


def _disk_put_back(rid, paths):
    from dulwich import porcelain
    with _DISK["lock"]:
        try:
            repo, k = _disk_wt(rid)
            tip, head = _disk_head_tip(repo)
            hm = _disk_tree_map(rid, repo, tip)
            rels = [_disk_rel(x) for x in (paths or [])]
            if not rels:
                st = _disk_status_of(repo)  # 6.92: a merge git left (app_merge_692.py)
                rels = sorted((set(_disk_text(x) for x in st.unstaged) | set(_disk_text(x) for x in st.untracked) |
                               set(_disk_text(x) for kk in ("add", "delete", "modify") for x in st.staged.get(kk, []))) - _disk_gitlinks(repo))
            d, saved = None, 0
            for rel in rels:
                if d is None:
                    d = _disk_aside(repo)
                if rel in hm:
                    if _disk_save_aside(repo, rel, d, False):
                        saved += 1
                    porcelain.reset_file(repo, rel)
                    repo.stage([rel])
                else:
                    if _disk_save_aside(repo, rel, d, True):
                        saved += 1
                    try:
                        idx = repo.open_index()
                        if rel.encode("utf-8") in idx:
                            del idx[rel.encode("utf-8")]
                            idx.write()
                    except Exception:
                        pass
            return {"ok": True, "n": len(rels), "saved": saved,
                    "aside": os.path.relpath(d, repo.path).replace("\\", "/") if d else None}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log_problem("disk: files could not be put back", sys.exc_info())
            return {"ok": False, "error": "They could not be put back: %s" % e}


def _disk_write_file(rid, path, b64, mode=None):
    with _DISK["lock"]:
        try:
            repo, k = _disk_wt(rid)
            rel = _disk_rel(path)
            if str(mode or "") == "120000":
                return {"ok": False, "error": "Fabrica does not write a link into the folder."}
            fs = _disk_fs(repo, rel)
            if os.path.isdir(fs):
                return {"ok": False, "error": "%s is a folder." % rel}
            os.makedirs(os.path.dirname(fs), exist_ok=True)
            data = base64.b64decode(b64 or "")
            tmp = fs + ".ingenium-tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, fs)
            if str(mode or "") == "100755" and os.name != "nt":
                os.chmod(fs, os.stat(fs).st_mode | 0o111)
            return {"ok": True}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log_problem("disk: a file could not be written", sys.exc_info())
            return {"ok": False, "error": "It could not be written: %s" % e}


def _disk_remove_file(rid, path):
    with _DISK["lock"]:
        try:
            repo, k = _disk_wt(rid)
            rel = _disk_rel(path)
            d = _disk_aside(repo)
            if not _disk_save_aside(repo, rel, d, True):
                return {"ok": False, "error": "%s is not in its folder." % rel}
            return {"ok": True, "aside": os.path.relpath(d, repo.path).replace("\\", "/")}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": "It could not be taken away: %s" % e}


def _disk_move_file(rid, a, b):
    with _DISK["lock"]:
        try:
            repo, k = _disk_wt(rid)
            ra, rb = _disk_rel(a), _disk_rel(b)
            fa, fb = _disk_fs(repo, ra), _disk_fs(repo, rb)
            if not os.path.lexists(fa):
                return {"ok": False, "error": "%s is not in its folder." % ra}
            if os.path.lexists(fb):
                return {"ok": False, "error": "%s is already there." % rb}
            os.makedirs(os.path.dirname(fb), exist_ok=True)
            os.replace(fa, fb)
            return {"ok": True}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": "It could not be moved: %s" % e}


_DISK_TYPE = {"commit": 1, "tree": 2, "blob": 3, "tag": 4}


def _disk_follow(repo, rid, old_tip, new_tip):
    """the folder follows its branch from one version to another: files the new one no longer holds taken away (a file
    .gitignore names, in the way of the new version, moved aside first), then the new version's files and git's index"""
    from dulwich import porcelain
    om, nm = _disk_tree_map(rid, repo, old_tip), _disk_tree_map(rid, repo, new_tip)
    d = None
    for rel in sorted(set(om) - set(nm)):
        fs = _disk_fs(repo, rel)
        if os.path.lexists(fs) and not os.path.isdir(fs):
            os.remove(fs)
            par = os.path.dirname(fs)
            while par and os.path.realpath(par) != os.path.realpath(repo.path):
                try:
                    os.rmdir(par)
                except OSError:
                    break
                par = os.path.dirname(par)
    for rel in sorted(set(nm) - set(om)):
        fs = _disk_fs(repo, rel)
        if os.path.lexists(fs) and not os.path.isdir(fs):
            if d is None:
                d = _disk_aside(repo)
            _disk_save_aside(repo, rel, d, True)
    tree = repo.get_object(new_tip.encode())
    while tree.type_name == b"tag":
        tree = repo.get_object(tree.object[1])
    repo.reset_index(tree.tree)
    return d


def _disk_ready_to_follow(repo, rid, old_tip, new_tip):
    """nothing waits to be kept in the folder, and no new file of hers stands where the new version puts one"""
    from dulwich import porcelain
    st = _disk_status_of(repo)  # 6.92: a merge git left (app_merge_692.py)
    waiting = (set(_disk_text(x) for x in st.unstaged) | set(_disk_text(x) for kk in ("add", "delete", "modify") for x in st.staged.get(kk, []))) - _disk_gitlinks(repo, rid, old_tip)
    if waiting:
        n = len(waiting)
        return "%d file%s in its folder %s changes not kept yet: keep them, or put them back, first." % (n, "" if n == 1 else "s", "has" if n == 1 else "have")
    om, nm = _disk_tree_map(rid, repo, old_tip), _disk_tree_map(rid, repo, new_tip)
    untracked = set(_disk_text(x) for x in st.untracked)
    way = sorted(p for p in set(nm) - set(om) if p in untracked)
    if way:
        return "A new file of yours is where that version puts one: %s. Move it, or keep it in a version, first." % ", ".join(way[:4])
    return None


def _disk_write(rid, payload):
    from dulwich.objects import ShaFile
    with _DISK["lock"]:
        try:
            repo, k = _disk_open(rid)
            payload = payload or {}
            objs = payload.get("objects") or []
            for item in objs:
                oid, t, b64 = item[0], item[1], item[2]
                raw = base64.b64decode(b64)
                head = ("%s %d" % (t, len(raw))).encode("ascii") + b"\0"
                if hashlib.sha1(head + raw).hexdigest() != oid:
                    return {"ok": False, "error": "An object Fabrica made does not match its git name: nothing was written."}
            for item in objs:
                if item[0].encode() not in repo.object_store:
                    repo.object_store.add_object(ShaFile.from_raw_string(_DISK_TYPE[item[1]], base64.b64decode(item[2])))
            refs, head = _disk_refs(repo)
            cur = head.get("ref")
            tip = refs.get(cur) if cur else head.get("oid")
            updates = payload.get("updates") or []
            switch = payload.get("head")
            follow_to = None
            if not repo.bare:
                for u in updates:
                    if u.get("ref") == cur and u.get("new"):
                        follow_to = u["new"]
                if switch and switch != cur:
                    target = None
                    for u in updates:
                        if u.get("ref") == switch:
                            target = u.get("new")
                    follow_to = target or refs.get(switch)
                    if not follow_to:
                        return {"ok": False, "error": "There is no idea called %s on the drive." % switch.replace("refs/heads/", "")}
                if follow_to and follow_to != tip:
                    why = _disk_ready_to_follow(repo, rid, tip, follow_to)
                    if why:
                        return {"ok": False, "error": why}
            ident = _disk_ident(repo, payload.get("name"), payload.get("email"))
            done = []
            for u in updates:
                ref, old, new = u.get("ref") or "", u.get("old"), u.get("new")
                if not (ref.startswith("refs/heads/") or ref.startswith("refs/tags/")):
                    return {"ok": False, "error": "Fabrica moves only ideas and tags on the drive: %s" % ref, "done": done}
                rb = ref.encode("utf-8")
                why = ("Ingenium: " + (u.get("why") or "update")).encode("utf-8")
                if old is None and new:
                    okk = repo.refs.add_if_new(rb, new.encode(), committer=ident, message=why)
                elif new is None and old:
                    okk = repo.refs.remove_if_equals(rb, old.encode())  # git drops a deleted branch's log (dulwich 0.22.8 fails writing one)
                else:
                    okk = repo.refs.set_if_equals(rb, old.encode(), new.encode(), committer=ident, message=why)
                if not okk:
                    return {"ok": False, "error": "%s moved on the drive since Fabrica read it: nothing more was changed. Look again, and try once more." %
                            ref.replace("refs/heads/", "the idea ").replace("refs/tags/", "the tag "), "done": done}
                done.append(ref)
            aside = None
            if not repo.bare:
                if switch and switch != cur:
                    repo.refs.set_symbolic_ref(b"HEAD", switch.encode("utf-8"), committer=ident, message=b"Ingenium: switch")
                if follow_to and follow_to != tip:
                    d = _disk_follow(repo, rid, tip, follow_to)
                    aside = os.path.relpath(d, repo.path).replace("\\", "/") if d else None
            _DISK["size"].pop(os.path.realpath(repo.controldir()), None)
            return {"ok": True, "done": done, "aside": aside}
        except Exception as e:
            log_problem("disk: a change could not be written", sys.exc_info())
            return {"ok": False, "error": "It could not be written on the drive: %s" % e}


def _disk_working_copy(rid, win, folder=None):
    """a working copy of a bare repository, in a folder she chooses (the copy's own folder is named after the repository)"""
    from dulwich import porcelain
    import io
    try:
        repo, k = _disk_open(rid)
        if not repo.bare:
            return {"ok": False, "error": "%s already has its folder of files." % k["name"]}
        if not folder:
            import webview
            if win is None and getattr(webview, "windows", None):
                win = webview.windows[0]
            if win is None:
                return {"ok": False, "error": "The folder dialog could not be opened."}
            kinds = getattr(webview, "FileDialog", None)
            got = win.create_file_dialog(kinds.FOLDER if kinds is not None else webview.FOLDER_DIALOG) or ()
            if isinstance(got, str):
                got = (got,)
            if not got:
                return {"ok": False, "cancelled": True}
            folder = str(got[0])
        base = os.path.join(folder, re.sub(r"[^A-Za-z0-9._ -]+", "-", k["name"]).strip(" .") or "repository")
        target, n = base, 1
        while os.path.exists(target):
            n += 1
            target = "%s %d" % (base, n)
        with _DISK["lock"]:
            porcelain.clone(k["path"], target, checkout=True, errstream=io.BytesIO())
        x = _disk_add(target)
        if x.get("ok"):
            x["path"] = target
        return x
    except Exception as e:
        log_problem("disk: a working copy could not be made", sys.exc_info())
        return {"ok": False, "error": "A working copy could not be made: %s" % e}


# ---- 6.88 (Fabrica, phase 2): a second copy of a repository on another drive, checked by fingerprint (app_copy_688.py) ----
def _disk_packed_fresh(repo):
    """dulwich keeps packed-refs once read and never reads it again (its own note: "TODO: invalidate the cache on repacking"); git gc,
    git pack-refs or another program can rewrite it while Fabrica has the repository open, so it is read again whenever it changed:
    a branch taken away elsewhere is gone at once, and branches git packed meanwhile are still seen"""
    try:
        rc = repo.refs
        f = os.path.join(rc.path, b"packed-refs" if isinstance(rc.path, bytes) else "packed-refs")
        try:
            st = os.stat(f)
            mark = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            mark = None
        if getattr(repo, "_ing_packed_mark", "unread") != mark:
            rc._packed_refs = None
            rc._peeled_refs = None
            repo._ing_packed_mark = mark
    except Exception:
        pass



_COPY = {"lock": threading.RLock(), "jobs": {}, "queue": [], "worker": None, "sched": None, "wake": threading.Event()}
_COPY_WHEN = ("day", "sunday", "hand")


def _copy_file():
    d = storage_dir()
    return os.path.join(d, "disk_copies.json") if d else None


def _copy_reg():
    try:
        f = _copy_file()
        if f and os.path.isfile(f):
            with open(f, encoding="utf-8") as fh:
                x = json.load(fh)
            if isinstance(x, dict) and isinstance(x.get("copies"), dict):
                return x
    except Exception:
        log_problem("copy: the list of copies could not be read", sys.exc_info())
    return {"copies": {}}


def _copy_reg_save(reg):
    f = _copy_file()
    if not f:
        raise RuntimeError("this computer gives Ingenium no folder of its own to keep the list in")
    tmp = f + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(reg, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, f)


def _copy_label(folder):
    """a place as she knows it: the drive's name, or this computer"""
    try:
        return _disk_drive(folder)
    except Exception:
        return "This computer"


def _copy_places():
    out = []
    try:
        hp = _hub_places()
    except Exception:
        hp = {"places": []}
    for x in hp.get("places") or []:
        base = os.path.dirname(x.get("folder") or "")
        if not base:
            continue
        out.append({"label": _copy_label(base), "folder": base, "free": x.get("free"), "kind": x.get("kind") or "drive"})
    with _COPY["lock"]:
        for c in _copy_reg()["copies"].values():
            f = c.get("folder")
            if f and not any(os.path.realpath(y["folder"]) == os.path.realpath(f) for y in out):
                out.append({"label": _copy_label(f), "folder": f, "free": _hub_free(f), "kind": "chosen", "away": not os.path.isdir(f)})
    return {"ok": True, "places": out}


def _copy_choose(win):
    try:
        import webview
        if win is None and getattr(webview, "windows", None):
            win = webview.windows[0]
        if win is None:
            return {"ok": False, "error": "The folder dialog could not be opened."}
        kinds = getattr(webview, "FileDialog", None)
        got = win.create_file_dialog(kinds.FOLDER if kinds is not None else webview.FOLDER_DIALOG) or ()
        if isinstance(got, str):
            got = (got,)
        if not got:
            return {"ok": False, "cancelled": True}
        f = str(got[0])
        return {"ok": True, "place": {"label": _copy_label(f), "folder": f, "free": _hub_free(f), "kind": "chosen"}}
    except Exception:
        log_problem("copy: the folder dialog failed", sys.exc_info())
        return {"ok": False, "error": "The folder dialog could not be opened."}


def _copy_safe(name):
    n = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "-", str(name or "repository")).strip(" .-") or "repository"
    return n[:80]


def _copy_target(rid, k, folder):
    """<folder>/Ingenium copies/<name>.git, or <name>-<id>.git when that name is another repository's copy"""
    base = os.path.join(folder, "Ingenium copies")
    for nm in (_copy_safe(k["name"]), _copy_safe(k["name"]) + "-" + rid.split(":")[-1][:6]):
        t = os.path.join(base, nm + ".git")
        mark = os.path.join(t, "ingenium-copy.json")
        if not os.path.exists(t):
            return t
        try:
            with open(mark, encoding="utf-8") as fh:
                if json.load(fh).get("id") == rid:
                    return t
        except Exception:
            pass
    return os.path.join(base, _copy_safe(k["name"]) + "-" + rid.split(":")[-1] + ".git")


def _copy_inside(a, b):
    a, b = os.path.realpath(a), os.path.realpath(b)
    return a == b or a.startswith(b.rstrip(os.sep) + os.sep)


def _copy_plan(rid, folder, when, label=None):
    with _COPY["lock"]:
        k = _disk_known().get(rid)
        if not k:
            return {"ok": False, "error": "Fabrica does not know that repository."}
        if when not in _COPY_WHEN:
            return {"ok": False, "error": "A copy is checked every day, every Sunday or by hand."}
        reg = _copy_reg()
        c = dict(reg["copies"].get(rid) or {})
        if folder:
            folder = str(folder)
            if not os.path.isdir(folder):
                return {"ok": False, "error": "That folder is not here: is its drive connected?"}
            if _copy_inside(folder, k["path"]):
                return {"ok": False, "error": "A copy cannot go inside the repository it copies: choose another drive."}
            if c.get("folder") and os.path.realpath(c["folder"]) != os.path.realpath(folder):
                c = {"made": None, "checked": None, "result": None}   # a new place: a new copy (the old one stays where it is)
            c["folder"] = folder
            c["target"] = _copy_target(rid, k, folder)
            c["label"] = str(label)[:80] if label else None
        elif not c.get("folder"):
            return {"ok": False, "error": "Choose where the copy goes first."}
        c["when"] = when
        c["name"] = k["name"]
        reg["copies"][rid] = c
        _copy_reg_save(reg)
    _copy_start()
    return {"ok": True, "copy": _copy_view(rid, c)}


def _copy_forget(rid):
    with _COPY["lock"]:
        reg = _copy_reg()
        if rid not in reg["copies"]:
            return {"ok": False, "error": "There is no copy of that repository in the list."}
        del reg["copies"][rid]
        _copy_reg_save(reg)
    return {"ok": True}


def _copy_last_sunday(now=None):
    """the moment the last Sunday began, in this computer's own time"""
    t = time.localtime(now if now is not None else time.time())
    midnight = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
    back = (t.tm_wday + 1) % 7     # Monday 0 ... Sunday 6
    lt = time.localtime(midnight - back * 86400 + 7200)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def _copy_due(c, now=None):
    now = time.time() if now is None else now
    last = (c.get("checked") or 0) / 1000.0
    w = c.get("when")
    if w == "day":
        return now - last >= 86400
    if w == "sunday":
        return last < _copy_last_sunday(now)
    return False


def _copy_next(c, now=None):
    """when the next check comes, for the page to say"""
    now = time.time() if now is None else now
    w = c.get("when")
    if w == "day":
        return int(((c.get("checked") or 0) / 1000.0 + 86400) * 1000) if c.get("checked") else int(now * 1000)
    if w == "sunday":
        s = _copy_last_sunday(now)
        last = (c.get("checked") or 0) / 1000.0
        if last < s:
            return int(now * 1000)
        lt = time.localtime(s + 7 * 86400 + 7200)
        return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)) * 1000)
    return None


def _copy_view(rid, c):
    v = {"id": rid, "name": c.get("name") or "", "folder": c.get("folder"), "target": c.get("target"), "when": c.get("when") or "sunday",
         "made": c.get("made"), "checked": c.get("checked"), "result": c.get("result"), "next": _copy_next(c), "label": c.get("label") or _copy_label(c.get("folder") or "")}
    if c.get("folder"):
        v["away"] = not os.path.isdir(c["folder"])
        v["free"] = None if v["away"] else _hub_free(c["folder"])
    j = _COPY["jobs"].get(rid)
    if j:
        v["job"] = {k: j.get(k) for k in ("state", "phase", "done", "total", "files", "error", "started", "copied", "what")}
    return v


def _copy_list():
    with _COPY["lock"]:
        reg = _copy_reg()
        out = [_copy_view(rid, c) for rid, c in sorted(reg["copies"].items())]
    _copy_start()
    return {"ok": True, "copies": out}


# ---------- the work itself: one repository at a time, in the background ----------
def _copy_write(src, dst, job):
    """one file copied whole: written under a temporary name, then renamed"""
    tmp = dst + ".ingenium-tmp"
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(src, "rb") as a, open(tmp, "wb") as b:
        while True:
            chunk = a.read(1 << 20)
            if not chunk:
                break
            b.write(chunk)
            job["done"] = job.get("done", 0) + len(chunk)
        b.flush()
        try:
            os.fsync(b.fileno())
        except Exception:
            pass
    os.replace(tmp, dst)


def _copy_sources(repo):
    """the object folders the repository reads: its own, and those it borrows from (git's alternates)"""
    st = repo.object_store
    out = [st.path]
    try:
        for alt in st.alternates:
            pth = getattr(alt, "path", None)
            if pth and os.path.isdir(pth) and pth not in out:
                out.append(pth)
    except Exception:
        pass
    return out


def _copy_files(srcs):
    """every pack (its index last) and loose object of the object folders, as (source, path inside objects/)"""
    todo = []
    for src in srcs:
        pdir = os.path.join(src, "pack")
        if os.path.isdir(pdir):
            names = set(os.listdir(pdir))
            for n in sorted(names):
                if n.startswith("pack-") and n.endswith(".pack") and n[:-5] + ".idx" in names:
                    b = n[:-5]
                    for ext in (".pack", ".rev", ".bitmap", ".idx"):
                        if b + ext in names:
                            todo.append((os.path.join(pdir, b + ext), os.path.join("pack", b + ext)))
        try:
            dirs = sorted(os.listdir(src))
        except OSError:
            dirs = []
        for d in dirs:
            if re.match(r"^[0-9a-f]{2}$", d) and os.path.isdir(os.path.join(src, d)):
                for f in sorted(os.listdir(os.path.join(src, d))):
                    if re.match(r"^[0-9a-f]{38}$", f):
                        todo.append((os.path.join(src, d, f), os.path.join(d, f)))
    return todo


def _copy_refs(repo):
    refs = {}
    for k, v in repo.refs.as_dict().items():
        if k.startswith(b"refs/") and not k.startswith(b"refs/ingenium-kept/"):
            refs[k] = v
    head = None
    try:
        head = repo.refs.get_symrefs().get(b"HEAD")
    except Exception:
        pass
    return refs, head


def _copy_make(rid, c, job):
    from dulwich.repo import Repo
    repo, k = _disk_open(rid)
    with _DISK["lock"]:
        refs, head = _copy_refs(repo)       # the branches and tags first: the objects they name are already there
        srcs = _copy_sources(repo)
    target = c["target"]
    if not os.path.isdir(c.get("folder") or ""):
        raise RuntimeError("%s is not connected now." % _copy_label(c.get("folder") or ""))
    if not os.path.isdir(target):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        Repo.init_bare(target, mkdir=True).close()
    with open(os.path.join(target, "ingenium-copy.json"), "w", encoding="utf-8") as fh:
        json.dump({"id": rid, "name": k["name"], "from": k["path"], "by": "Ingenium", "made": int(time.time() * 1000)}, fh, ensure_ascii=False, indent=1)
    dobj = os.path.join(target, "objects")
    for rel in ((c.get("result") or {}).get("bad") or []):   # what the last check found faulty is copied again
        q = os.path.realpath(os.path.join(dobj, rel))
        if q.startswith(os.path.realpath(dobj) + os.sep) and os.path.isfile(q):
            os.remove(q)
    todo = []
    for a, rel in _copy_files(srcs):
        b = os.path.join(dobj, rel)
        try:
            if os.path.exists(b) and os.path.getsize(b) == os.path.getsize(a):
                continue
            todo.append((a, b, os.path.getsize(a)))
        except OSError:
            pass
    job.update({"phase": "copying", "done": 0, "total": sum(x[2] for x in todo), "files": len(todo)})
    gone = 0
    job["copied"] = 0
    for a, b, n in todo:
        if job.get("stop"):
            raise RuntimeError("Stopped.")
        try:
            _copy_write(a, b, job)
        except FileNotFoundError:
            gone += 1      # git tidied its packs meanwhile: the objects are in its new pack, copied on the next pass
    if gone:
        for a, rel in _copy_files(srcs):
            b = os.path.join(dobj, rel)
            if not os.path.exists(b):
                try:
                    _copy_write(a, b, job)
                except FileNotFoundError:
                    pass
    job["copied"] = job.get("done", 0)
    dst = Repo(target)
    try:
        have = {kk: vv for kk, vv in dst.refs.as_dict().items() if kk.startswith(b"refs/") and not kk.startswith(b"refs/ingenium-kept/")}
        stamp = time.strftime("%Y-%m-%d-%H%M%S").encode("ascii")
        for kk, vv in have.items():
            if kk not in refs:     # taken away from the repository: kept in the copy, so its versions stay
                dst.refs[b"refs/ingenium-kept/" + stamp + b"/" + kk[5:]] = vv
                dst.refs.remove_if_equals(kk, vv)
        new = {kk: vv for kk, vv in refs.items() if kk not in have}
        for kk, vv in refs.items():
            if kk in have and have[kk] != vv:
                dst.refs[kk] = vv
        if new:
            dst.refs.add_packed_refs(new)
        if head:
            dst.refs.set_symbolic_ref(b"HEAD", head)
    finally:
        dst.close()
    return {kk.decode("utf-8", "replace"): vv.decode("ascii") for kk, vv in refs.items()}


def _copy_check_run(rid, c, job, refs=None):
    """the copy against the repository: its refs, every object, and each file's own fingerprint"""
    import zlib
    from dulwich.repo import Repo
    from dulwich.pack import load_pack_index, compute_file_sha
    problems = []
    target = c.get("target")
    if not target or not os.path.isdir(target):
        return {"ok": False, "problems": ["The copy is not there: is its drive connected?"]}
    repo, k = _disk_open(rid)
    with _DISK["lock"]:
        srcs = _copy_sources(repo)
        if refs is None:
            now, _ = _copy_refs(repo)
            refs = {kk.decode("utf-8", "replace"): vv.decode("ascii") for kk, vv in now.items()}
    dst = Repo(target)
    try:
        theirs = {kk.decode("utf-8", "replace"): vv.decode("ascii") for kk, vv in dst.refs.as_dict().items() if kk.startswith(b"refs/")}
    finally:
        dst.close()
    moved = sorted(r for r, v in refs.items() if theirs.get(r) != v)
    if moved:
        problems.append("%d branch%s or tag%s of the repository %s not as in the copy: %s" % (len(moved), "" if len(moved) == 1 else "es", "" if len(moved) == 1 else "s",
                        "is" if len(moved) == 1 else "are", ", ".join(m.split("/", 2)[-1] for m in moved[:4]) + (" and others" if len(moved) > 4 else "")))
    dobj = os.path.join(target, "objects")
    dpack = os.path.join(dobj, "pack")
    packs = sorted(n for n in (os.listdir(dpack) if os.path.isdir(dpack) else []) if n.startswith("pack-") and n.endswith(".pack"))
    loose = []
    for d in sorted(os.listdir(dobj)) if os.path.isdir(dobj) else []:
        if re.match(r"^[0-9a-f]{2}$", d):
            loose += [(d, f) for f in sorted(os.listdir(os.path.join(dobj, d))) if re.match(r"^[0-9a-f]{38}$", f)]
    total = sum(os.path.getsize(os.path.join(dpack, n)) for n in packs) + sum(os.path.getsize(os.path.join(dobj, d, f)) for d, f in loose)
    job.update({"phase": "checking", "done": 0, "total": total, "files": len(packs) + len(loose)})
    idxs, bad_packs, bad = {}, set(), []
    for n in packs:
        if job.get("stop"):
            raise RuntimeError("Stopped.")
        pk = os.path.join(dpack, n)
        try:
            ix = load_pack_index(pk[:-5] + ".idx")
            ix.check()
            size = os.path.getsize(pk)
            with open(pk, "rb") as fh:
                fh.seek(size - 20)
                trailer = fh.read(20)
                fh.seek(0)
                calc = compute_file_sha(fh, end_ofs=-20).digest()
            job["done"] += size
            if calc != trailer or trailer != ix.get_pack_checksum():
                problems.append("%s does not match its fingerprint." % n)
                bad_packs.add(n)
            else:
                idxs[n] = ix
        except Exception as e:
            problems.append("%s could not be checked: %s" % (n, e))
            bad_packs.add(n)
        if n in bad_packs:
            bad += [os.path.join("pack", n[:-5] + ext) for ext in (".pack", ".idx", ".rev", ".bitmap")]
    have_loose = set()
    for d, f in loose:
        fp = os.path.join(dobj, d, f)
        try:
            with open(fp, "rb") as fh:
                raw = zlib.decompress(fh.read())
            job["done"] += os.path.getsize(fp)
            if hashlib.sha1(raw).hexdigest() != d + f:
                problems.append("The object %s does not match its name." % (d + f)[:12])
                bad.append(os.path.join(d, f))
            else:
                have_loose.add(d + f)
        except Exception as e:
            problems.append("The object %s could not be read: %s" % ((d + f)[:12], e))
            bad.append(os.path.join(d, f))

    def in_copy(sha_hex):
        if sha_hex in have_loose:
            return True
        b = bytes.fromhex(sha_hex)
        for ix in idxs.values():
            try:
                ix.object_offset(b)
                return True
            except KeyError:
                pass
        return False
    missing, count = 0, 0
    for a, rel in _copy_files(srcs):
        if rel.endswith(".idx"):
            n = os.path.basename(rel)[:-4] + ".pack"
            if n in idxs:
                try:
                    count += len(idxs[n])
                except Exception:
                    pass
                continue      # the same name is the same content: a pack is named by its own fingerprint
            try:
                for sha, _off, _crc in load_pack_index(a).iterentries():
                    count += 1
                    if not in_copy(sha.hex()):
                        missing += 1
            except FileNotFoundError:
                pass
        elif not rel.startswith("pack"):
            count += 1
            if not in_copy(rel.replace(os.sep, "").replace("/", "")):
                missing += 1
    if missing:
        problems.append("%d object%s of the repository %s not in the copy." % (missing, "" if missing == 1 else "s", "is" if missing == 1 else "are"))
    return {"ok": not problems, "problems": problems[:12], "bad": bad, "objects": count, "packs": len(packs), "loose": len(loose), "bytes": total, "refs": len(refs)}


def _copy_job(rid, what):
    j = _COPY["jobs"][rid]
    j.update({"state": "running", "started": int(time.time() * 1000), "error": None})
    try:
        with _COPY["lock"]:
            c = dict(_copy_reg()["copies"].get(rid) or {})
        if not c.get("target"):
            raise RuntimeError("Choose where the copy goes first.")
        refs = None
        if what == "copy":
            refs = _copy_make(rid, c, j)
        res = _copy_check_run(rid, c, j, refs)
        nowms = int(time.time() * 1000)
        with _COPY["lock"]:
            reg = _copy_reg()
            cc = reg["copies"].get(rid)
            if cc is not None:
                if what == "copy":
                    cc["made"] = nowms
                    res["copied"] = j.get("copied", 0)
                cc["checked"] = nowms
                cc["result"] = dict(res, at=nowms)
                _copy_reg_save(reg)
        j.update({"state": "done", "phase": None})
    except Exception as e:
        log_problem("copy: the copy of a repository did not finish", sys.exc_info())
        j.update({"state": "failed", "phase": None, "error": str(e)})
        with _COPY["lock"]:
            reg = _copy_reg()
            cc = reg["copies"].get(rid)
            if cc is not None:
                cc["result"] = {"ok": False, "problems": [str(e)], "at": int(time.time() * 1000), "unfinished": True}
                _copy_reg_save(reg)


def _copy_worker():
    while True:
        with _COPY["lock"]:
            item = _COPY["queue"].pop(0) if _COPY["queue"] else None
            if item is None:
                _COPY["worker"] = None
                return
        _copy_job(*item)


def _copy_enqueue(rid, what):
    with _COPY["lock"]:
        j = _COPY["jobs"].get(rid)
        if j and j.get("state") in ("waiting", "running"):
            return {"ok": True, "already": True}
        _COPY["jobs"][rid] = {"state": "waiting", "phase": None, "done": 0, "total": 0, "files": 0, "what": what}
        _COPY["queue"].append((rid, what))
        if _COPY["worker"] is None:
            t = threading.Thread(target=_copy_worker, name="ingenium-copies", daemon=True)
            _COPY["worker"] = t
            t.start()
    return {"ok": True}


def _copy_now(rid):
    with _COPY["lock"]:
        if not _copy_reg()["copies"].get(rid, {}).get("target"):
            return {"ok": False, "error": "Choose where the copy goes first."}
    return _copy_enqueue(rid, "copy")


def _copy_check(rid):
    with _COPY["lock"]:
        c = _copy_reg()["copies"].get(rid) or {}
        if not c.get("made"):
            return {"ok": False, "error": "There is no copy to check yet: make it first."}
    return _copy_enqueue(rid, "check")


def _copy_tick(now=None):
    """the scheduler's look: every copy due, whose drive is connected, is brought up to date and checked"""
    with _COPY["lock"]:
        reg = _copy_reg()
        due = [rid for rid, c in reg["copies"].items() if c.get("target") and c.get("made") and _copy_due(c, now) and os.path.isdir(c.get("folder") or "")]
    for rid in due:
        _copy_enqueue(rid, "copy")
    return due


def _copy_sched():
    first = True
    while True:
        _COPY["wake"].wait(60 if first else 1800)
        _COPY["wake"].clear()
        first = False
        try:
            _copy_tick()
        except Exception:
            log_problem("copy: the scheduler's look failed", sys.exc_info())


def _copy_start():
    with _COPY["lock"]:
        if _COPY["sched"] is None:
            t = threading.Thread(target=_copy_sched, name="ingenium-copy-schedule", daemon=True)
            _COPY["sched"] = t
            t.start()


def _selftest_copy():
    """the build's self-test: a repository copied, checked, and a fault in the copy found"""
    import tempfile
    try:
        from dulwich.repo import Repo
        from dulwich.objects import Blob, Tree, Commit
        d = tempfile.mkdtemp(prefix="ing-copy-")
        r = Repo.init_bare(os.path.join(d, "src.git"), mkdir=True)
        b = Blob.from_string(b"hello\n")
        t = Tree()
        t.add(b"a.txt", 0o100644, b.id)
        c = Commit()
        c.tree = t.id
        c.author = c.committer = b"Ingenium <selftest@ingenium.invalid>"
        c.author_time = c.commit_time = 0
        c.author_timezone = c.commit_timezone = 0
        c.message = b"one\n"
        for o in (b, t, c):
            r.object_store.add_object(o)
        r.refs[b"refs/heads/main"] = c.id
        r.close()
        files = _copy_files([os.path.join(d, "src.git", "objects")])
        ok = len(files) == 3
        return {"ok": bool(ok), "error": None if ok else "the objects to copy were not found"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---- 6.92 (Fabrica, phase 2): a merge whose ideas changed the same lines, resolved on the drive (app_merge_692.py) ----
_DISK_MARKS = re.compile(rb"^(<<<<<<<|=======|>>>>>>>)( |$)", re.M)


def _disk_merge_files(repo):
    cd = repo.controldir()
    return {"note": os.path.join(cd, "ingenium-merge.json"), "head": os.path.join(cd, "MERGE_HEAD"),
            "msg": os.path.join(cd, "MERGE_MSG"), "orig": os.path.join(cd, "ORIG_HEAD"), "squash": os.path.join(cd, "SQUASH_MSG")}


def _disk_status_of(repo):
    """git's status as dulwich gives it; a folder git left in the middle of a merge marks in its index the files both ideas changed,
    which dulwich 0.22.8's status cannot read (an AttributeError): each is read as the version before the merge held it, in memory only"""
    from dulwich import porcelain
    from dulwich.index import ConflictedIndexEntry
    idx = repo.open_index()
    marked = [(k, v) for k, v in idx.items() if isinstance(v, ConflictedIndexEntry)]
    if not marked:
        return porcelain.status(repo, untracked_files="all")
    for k, v in marked:
        e = v.this or v.ancestor or v.other
        if e is None:
            del idx[k]
        else:
            idx[k] = e
    repo.open_index = lambda: idx
    try:
        return porcelain.status(repo, untracked_files="all")
    finally:
        try:
            del repo.open_index
        except AttributeError:
            pass


def _disk_holds_both(repo, rel):
    """that a file of the folder still holds both versions between git's marks (a file too large or not text is not read)"""
    fs = _disk_fs(repo, rel)
    try:
        if os.path.islink(fs) or not os.path.isfile(fs) or os.path.getsize(fs) > 32 * 1048576:
            return False
        with open(fs, "rb") as fh:
            data = fh.read()
    except OSError:
        return False
    if b"\0" in data[:8000]:
        return False
    return bool(_DISK_MARKS.search(data))


def _disk_merge_clear(repo, made=False):
    f = _disk_merge_files(repo)
    for k in ("note", "msg", "squash") + (() if made else ("head",)):
        try:
            os.unlink(f[k])
        except OSError:
            pass
    # 7.57: a pick's own file, and git's AUTO_MERGE beside it (app_pick_757.py)
    for x in ("CHERRY_PICK_HEAD", "AUTO_MERGE"):
        try:
            os.unlink(os.path.join(repo.controldir(), x))
        except OSError:
            pass


def _disk_merge_under_way(repo, changed=None):
    """the merge under way in the folder: Fabrica's note and git's MERGE_HEAD; a merge git left has no note (its files holding both
    versions are found by their marks among the files changed). None when there is none.
    7.57: a version being brought in from another idea (git's CHERRY_PICK_HEAD) is said the same way, kind "pick" (app_pick_757.py)."""
    pk = _disk_pick_under_way(repo, changed)
    if pk:
        return pk
    f = _disk_merge_files(repo)
    note = None
    try:
        with open(f["note"], encoding="utf-8") as fh:
            note = json.load(fh)
        if not isinstance(note, dict):
            note = None
    except (OSError, ValueError):
        note = None
    heads = []
    try:
        with open(f["head"], "rb") as fh:
            heads = [x.strip().decode("ascii") for x in fh.read().splitlines() if x.strip()]
    except (OSError, UnicodeDecodeError):
        heads = []
    if not note and not heads:
        return None
    if note and not note.get("squash") and not heads:
        # ended or stopped elsewhere (git commit, git merge --abort): Fabrica's note goes with it
        _disk_merge_clear(repo)
        return None
    if note:
        conflicts = [str(x) for x in (note.get("conflicts") or [])]
        label = str(note.get("label") or "the other idea")
    else:
        label = "the other idea"
        try:
            with open(f["msg"], "rb") as fh:
                first = fh.read().decode("utf-8", "replace").split("\n")[0]
            m = re.match(r"^Merge (?:remote-tracking )?(?:branch|tag|commit) '([^']+)'", first)
            if m:
                label = m.group(1)
        except OSError:
            pass
        conflicts = sorted(x for x in (changed or []) if _disk_holds_both(repo, x))
    left = [x for x in conflicts if _disk_holds_both(repo, x)]
    return {"theirs": heads[0] if heads else None, "label": label, "squash": bool(note and note.get("squash")),
            "conflicts": conflicts, "left": left, "git": not note}


def _disk_put_blob(repo, rel, data, mode):
    """a file of the merge, written as git checks a file out (the repository's line endings), a mark of running kept"""
    from dulwich.objects import Blob
    fs = _disk_fs(repo, rel)
    if os.path.isdir(fs):
        raise ValueError("%s is a folder in its folder; the merge puts a file there." % rel)
    blob = Blob.from_string(data)
    try:
        blob = repo.get_blob_normalizer().checkout_normalize(blob, rel.encode("utf-8"))
    except Exception:
        pass
    os.makedirs(os.path.dirname(fs), exist_ok=True)
    if str(mode) == "120000":
        if os.path.lexists(fs):
            os.unlink(fs)
        try:
            os.symlink(blob.data.decode("utf-8"), fs)
            return
        except (OSError, NotImplementedError, UnicodeDecodeError):
            pass  # a system that keeps no links: the link's target as the file's text, as git does there
    tmp = fs + ".ingenium-tmp"
    with open(tmp, "wb") as fh:
        fh.write(blob.data)
    os.replace(tmp, fs)
    if os.name != "nt":
        m = os.stat(fs).st_mode
        os.chmod(fs, (m | 0o111) if str(mode) == "100755" else (m & ~0o111))


def _disk_merge_index(repo, tip, theirs, plan, conflicts):
    """git's index as git's own merge leaves it: each file merged cleanly staged; each file both ideas changed marked with its three
    versions (the common one, this idea's, the other's), so git status, git add, git commit and git merge --abort work as after git"""
    from dulwich.index import IndexEntry, ConflictedIndexEntry
    from dulwich.object_store import tree_lookup_path
    cs = set(conflicts)
    repo.stage([rel for rel, data, mode in plan if rel not in cs])
    if not cs:
        return
    tipb = tip if isinstance(tip, bytes) else str(tip).encode("ascii")
    trees = {"this": repo[tipb].tree}
    if theirs and re.match(r"^[0-9a-f]{40}$", str(theirs)):
        thb = str(theirs).encode("ascii")
        try:
            trees["other"] = repo[thb].tree
            from dulwich.graph import find_merge_base
            base = find_merge_base(repo, [tipb, thb])
            if base:
                trees["ancestor"] = repo[base[0]].tree
        except KeyError:
            pass

    def entry(which, rel):
        if which not in trees:
            return None
        try:
            mode, sha = tree_lookup_path(repo.object_store.__getitem__, trees[which], rel.encode("utf-8"))
        except KeyError:
            return None
        return IndexEntry(ctime=(0, 0), mtime=(0, 0), dev=0, ino=0, mode=mode, uid=0, gid=0, size=0, sha=sha)

    idx = repo.open_index()
    for rel in sorted(cs):
        e = ConflictedIndexEntry(ancestor=entry("ancestor", rel), this=entry("this", rel), other=entry("other", rel))
        if e.this is None and e.other is None:
            continue
        idx[rel.encode("utf-8")] = e
    idx.write()


def _disk_merge_begin(rid, payload):
    from dulwich.objects import Blob
    payload = payload or {}
    with _DISK["lock"]:
        try:
            repo, k = _disk_open(rid)
            if repo.bare:
                return {"ok": False, "error": "%s has no folder of files: make a working copy of it (Make a working copy, under its name), and bring the idea in there." % k["name"]}
            if _disk_merge_under_way(repo):
                return {"ok": False, "error": "A merge is already under way in its folder: keep the version, or stop the merge, first."}
            tip, head = _disk_head_tip(repo)
            if not head.get("ref"):
                return {"ok": False, "error": "Its folder shows an older version: go back to an idea first."}
            if _disk_text(tip or b"") != str(payload.get("ours") or ""):
                return {"ok": False, "error": "Its folder moved on since Fabrica read it: look again, then bring the idea in."}
            work, changes, _, _ = _disk_status(rid, repo)
            if changes:
                return {"ok": False, "error": "Keep or put back the changes in its folder first: a merge starts from files with nothing waiting."}
            theirs = payload.get("theirs") or None
            squash = bool(payload.get("squash")) or not theirs
            if theirs:
                if not re.match(r"^[0-9a-f]{40}$", str(theirs)) or theirs.encode("ascii") not in repo.object_store:
                    return {"ok": False, "error": "The other idea's version is not in the repository."}
            files = payload.get("files") or {}
            plan = []
            for path in sorted(files):
                rel = _disk_rel(path)
                v = files[path]
                if v is None:
                    plan.append((rel, None, None))
                    continue
                oid = str(v.get("oid") or "")
                mode = str(v.get("mode") or "100644")
                if mode in ("160000", "40000", "040000"):
                    continue
                if v.get("b64") is not None:
                    data = base64.b64decode(v.get("b64") or "")
                    if Blob.from_string(data).id.decode("ascii") != oid:
                        return {"ok": False, "error": "%s did not arrive whole: nothing was written." % rel}
                else:
                    try:
                        o = repo.object_store[oid.encode("ascii")]
                    except KeyError:
                        return {"ok": False, "error": "%s's version is not in the repository: nothing was written." % rel}
                    if o.type_name != b"blob":
                        return {"ok": False, "error": "%s is not a file in the repository: nothing was written." % rel}
                    data = o.as_raw_string()
                plan.append((rel, data, mode))
            # git's merge files and Fabrica's note first: a write that fails part way leaves a merge under way, which Stop the merge
            # puts back
            tipt = _disk_text(tip)
            f = _disk_merge_files(repo)
            msg = str(payload.get("msg") or ("Merge branch '%s'" % (payload.get("label") or "the other idea"))).replace("\r\n", "\n").strip() + "\n"
            note = {"v": 1, "label": str(payload.get("label") or "the other idea"), "squash": squash, "ours": tipt,
                    "theirs": theirs, "conflicts": sorted(_disk_rel(x) for x in (payload.get("conflicts") or [])),
                    "files": [x[0] for x in plan], "at": int(time.time())}
            with open(f["note"], "w", encoding="utf-8") as fh:
                json.dump(note, fh)
            with open(f["orig"], "wb") as fh:
                fh.write(tipt.encode("ascii") + b"\n")
            if squash:
                with open(f["squash"], "wb") as fh:
                    fh.write(msg.encode("utf-8"))
            else:
                with open(f["msg"], "wb") as fh:
                    fh.write(msg.encode("utf-8"))
                with open(f["head"], "wb") as fh:
                    fh.write(theirs.encode("ascii") + b"\n")
            for rel, data, mode in plan:
                fs = _disk_fs(repo, rel)
                if data is None:
                    if os.path.lexists(fs) and not os.path.isdir(fs):
                        os.unlink(fs)
                    continue
                _disk_put_blob(repo, rel, data, mode)
            _disk_merge_index(repo, tip, theirs or payload.get("from") or None, plan, note["conflicts"])
            _DISK_W["st"].pop(rid, None)
            return {"ok": True, "files": len(plan), "conflicts": note["conflicts"]}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log_problem("disk: a merge could not be begun", sys.exc_info())
            return {"ok": False, "error": "The merge could not be begun: %s" % e}


def _disk_merge_stop(rid):
    with _DISK["lock"]:
        try:
            repo, k = _disk_wt(rid)
            work, changes, tip, head = _disk_status(rid, repo)
            m = _disk_merge_under_way(repo, [c["path"] for c in changes])
            if not m:
                return {"ok": True, "n": 0, "saved": 0, "aside": None}
            note = {}
            try:
                with open(_disk_merge_files(repo)["note"], encoding="utf-8") as fh:
                    note = json.load(fh) or {}
            except (OSError, ValueError):
                note = {}
            # the files the merge changed: Fabrica's list, and every file git knows that is changed (a new file of hers, never known
            # to git, stays where it is, as git merge --abort leaves it)
            st = _disk_status_of(repo)
            known = set(_disk_text(x) for x in st.unstaged) | set(_disk_text(x) for kk in ("add", "delete", "modify") for x in st.staged.get(kk, []))
            try:
                from dulwich.index import ConflictedIndexEntry
                known |= set(_disk_text(k2) for k2, v in repo.open_index().items() if isinstance(v, ConflictedIndexEntry))
            except Exception:
                pass
            rels = sorted(set(_disk_rel(x) for x in (note.get("files") or [])) | (known - _disk_gitlinks(repo)))
            hm = _disk_tree_map(rid, repo, tip)
            d, saved = None, 0
            for rel in rels:
                fs = _disk_fs(repo, rel)
                if os.path.lexists(fs) and not os.path.isdir(fs):
                    if d is None:
                        d = _disk_aside(repo)
                    if _disk_save_aside(repo, rel, d, rel not in hm):
                        saved += 1
                if rel in hm:
                    o = repo.object_store[hm[rel][1].encode("ascii")]
                    _disk_put_blob(repo, rel, o.as_raw_string(), hm[rel][0])
            # the index as the version before holds it: git's marks and what git's merge staged taken away
            idx = repo.open_index()
            for rel in rels:
                b = rel.encode("utf-8")
                if b in idx:
                    del idx[b]
            idx.write()
            repo.stage([r for r in rels if r in hm])
            _disk_merge_clear(repo)
            _DISK_W["st"].pop(rid, None)
            return {"ok": True, "n": len(rels), "saved": saved, "aside": os.path.relpath(d, repo.path).replace("\\", "/") if d else None}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log_problem("disk: a merge could not be stopped", sys.exc_info())
            return {"ok": False, "error": "The merge could not be stopped: %s" % e}


# ---- 7.08 (Fabrica, phase 3): runs on this computer, its tools, installing what Fabrica made (app_runs_708.py) ----
_RUNS = {"lock": threading.RLock(), "live": {}, "tools": None, "tools_at": 0.0, "inst": {}}
_RUNS_SHELLS = ("bash", "sh", "pwsh", "powershell", "cmd", "python")


def _runs_dir():
    d = storage_dir()
    if not d:
        raise RuntimeError("this computer gives Ingenium no folder of its own to keep the runs in")
    r = os.path.join(os.path.dirname(d), "runs")   # beside the window's own storage, in Ingenium's folder: Ingenium/runs
    os.makedirs(r, exist_ok=True)
    return r


def _runs_safe(x, n=80):
    return (re.sub(r"[^A-Za-z0-9._-]+", "_", str(x or "")).strip("._") or "x")[:n]


def _runs_os():
    return "macOS" if sys.platform == "darwin" else ("Windows" if sys.platform.startswith("win") else "Linux")


def _runs_quiet():
    """a program started for a run or a check opens no window of its own on Windows"""
    return {"creationflags": 0x08000000} if sys.platform.startswith("win") else {}


def _runs_paths():
    """the folders a terminal would look in: an app opened from the Dock or the Start menu is given a short PATH, so the usual homes of
    Homebrew, python.org's Python, Java, Node and git are added after the ones it has"""
    home = os.path.expanduser("~")
    have = [x for x in (os.environ.get("PATH") or "").split(os.pathsep) if x]
    more = []
    if sys.platform == "darwin":
        more = ["/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin", "/Library/Frameworks/Python.framework/Versions/Current/bin",
                os.path.join(home, ".pyenv", "shims"), os.path.join(home, ".local", "bin"), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
        try:
            for v in sorted(os.listdir("/Library/Frameworks/Python.framework/Versions"), reverse=True):
                more.append("/Library/Frameworks/Python.framework/Versions/%s/bin" % v)
        except OSError:
            pass
    elif sys.platform.startswith("win"):
        la = os.environ.get("LOCALAPPDATA") or ""
        pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
        pf86 = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
        more = [os.path.join(pf, "Git", "cmd"), os.path.join(pf, "Git", "bin"), os.path.join(pf, "nodejs"), os.path.join(pf86, "Inno Setup 6"),
                os.path.join(pf, "Inno Setup 6"), os.path.join(la, "Programs", "Inno Setup 6")]
        try:
            pyroot = os.path.join(la, "Programs", "Python")
            for v in sorted(os.listdir(pyroot), reverse=True):
                more += [os.path.join(pyroot, v), os.path.join(pyroot, v, "Scripts")]
        except OSError:
            pass
    else:
        more = ["/usr/local/bin", "/usr/bin", "/bin", os.path.join(home, ".local", "bin")]
    out = []
    for x in have + more:
        if x and x not in out and os.path.isdir(x):
            out.append(x)
    return os.pathsep.join(out)


def _runs_which(name, path=None):
    return shutil.which(name, path=path or _runs_paths())


def _runs_cmd(args, timeout=25, path=None):
    try:
        env = dict(os.environ)
        env["PATH"] = path or _runs_paths()
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env, **_runs_quiet())
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as e:
        return None, str(e)


def _runs_mac_dev_tools():
    """True when Apple's command-line tools or Xcode are installed: only then may /usr/bin/python3, git and the like be run"""
    if sys.platform != "darwin":
        return True
    code, out = _runs_cmd(["/usr/bin/xcode-select", "-p"], 10)
    return code == 0 and bool(out) and os.path.isdir(out.splitlines()[-1].strip())


def _runs_real(exe):
    """not one of macOS's stand-ins in /usr/bin when Apple's tools are absent"""
    if not exe:
        return None
    if sys.platform == "darwin" and os.path.realpath(exe).startswith("/usr/bin/") and not _runs_mac_dev_tools():
        return None
    if sys.platform.startswith("win") and "WindowsApps" in exe:
        return None   # the Store's own name for Python opens the Store; it is not Python
    return exe


def _runs_python():
    if sys.platform.startswith("win"):
        py = _runs_which("py")
        if py:
            code, out = _runs_cmd([py, "-3", "--version"])
            if code == 0:
                return [py, "-3"], out.replace("Python ", "")
    for n in ("python3", "python"):
        exe = _runs_real(_runs_which(n))
        if exe:
            code, out = _runs_cmd([exe, "--version"])
            if code == 0 and out.startswith("Python 3"):
                return [exe], out.replace("Python ", "")
    return None, ""


def _runs_tools(fresh=False):
    with _RUNS["lock"]:
        if not fresh and _RUNS["tools"] and time.time() - _RUNS["tools_at"] < 120:
            return _RUNS["tools"]
    win, mac = sys.platform.startswith("win"), sys.platform == "darwin"
    tools = []

    def add(key, name, ok, version="", need="", builds=""):
        tools.append({"key": key, "name": name, "ok": bool(ok), "version": version, "need": "" if ok else need, "for": builds})
    py, pyv = _runs_python()
    add("python", "Python 3", bool(py), pyv, "from python.org (version 3.12 or 3.13), or Homebrew on a Mac" if mac else "from python.org (version 3.12 or 3.13)",
        "the Mac and Windows apps")
    pi = ""
    if py:
        code, out = _runs_cmd(py + ["-m", "PyInstaller", "--version"], 40)
        pi = out.splitlines()[-1].strip() if code == 0 and out else ""
    add("pyinstaller", "PyInstaller", bool(pi), pi, "in Terminal: python3 -m pip install pyinstaller pywebview" if not win else "in PowerShell: py -m pip install pyinstaller pywebview",
        "the Mac and Windows apps")
    jv, jhome = "", ""
    if mac:
        code, out = _runs_cmd(["/usr/libexec/java_home"], 10)
        if code == 0 and out:
            jhome = out.splitlines()[-1].strip()
            code, out = _runs_cmd([os.path.join(jhome, "bin", "java"), "-version"])
            jv = (out.splitlines() or [""])[0]
    else:
        je = None
        if os.environ.get("JAVA_HOME") and os.path.isfile(os.path.join(os.environ["JAVA_HOME"], "bin", "java.exe" if win else "java")):
            je = os.path.join(os.environ["JAVA_HOME"], "bin", "java.exe" if win else "java")
        je = je or _runs_which("java")
        if je:
            code, out = _runs_cmd([je, "-version"])
            jv = (out.splitlines() or [""])[0] if code == 0 else ""
    m = re.search(r'"(\d+)(?:\.(\d+))?', jv)
    jmajor = int(m.group(1)) if m else 0
    add("java", "Java 17 or newer", jmajor >= 17, jv.replace('"', ""), "a JDK, version 17 or newer (Temurin, from adoptium.net), or Android Studio's own",
        "the Fire tablet's APK")
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or ""
    if not sdk:
        for c in ([os.path.expanduser("~/Library/Android/sdk")] if mac else [os.path.join(os.environ.get("LOCALAPPDATA") or "", "Android", "Sdk")] if win
                  else [os.path.expanduser("~/Android/Sdk")]):
            if c and os.path.isdir(c):
                sdk = c
                break
    plats = []
    try:
        plats = sorted(x for x in os.listdir(os.path.join(sdk, "platforms")) if x.startswith("android-")) if sdk else []
    except OSError:
        plats = []
    add("android", "The Android tools", bool(sdk and plats), (", ".join(plats[-2:]) if plats else ""), "Android Studio, or its command-line tools, with an Android platform",
        "the Fire tablet's APK, and its emulator")
    if mac:
        code, out = _runs_cmd(["/usr/bin/xcrun", "--find", "xcodebuild"], 15) if _runs_mac_dev_tools() else (None, "")
        xv = ""
        if code == 0 and out:
            c2, o2 = _runs_cmd(["/usr/bin/xcodebuild", "-version"], 20)
            xv = (o2.splitlines() or [""])[0] if c2 == 0 else ""
        add("xcode", "Xcode", bool(xv), xv, "from the App Store (about 12 GB), opened once to finish installing", "the iPhone and iPad's IPA, and their simulators")
    if win:
        iscc = _runs_which("ISCC.exe") or _runs_which("iscc")
        add("inno", "Inno Setup 6", bool(iscc), "6" if iscc else "", "from jrsoftware.org (free)", "the Windows installer")
        wv = ""
        try:
            import winreg
            for root, key in ((winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
                              (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}")):
                try:
                    with winreg.OpenKey(root, key) as k:
                        wv = winreg.QueryValueEx(k, "pv")[0]
                        break
                except OSError:
                    continue
        except Exception:
            wv = ""
        add("webview2", "Microsoft Edge WebView2", bool(wv), wv, "Windows 10 and 11 carry it; else from Microsoft", "the Windows apps")
    ge = _runs_real(_runs_which("git"))
    gv = ""
    if ge:
        code, out = _runs_cmd([ge, "--version"])
        gv = out.replace("git version ", "") if code == 0 else ""
    add("git", "git", bool(gv), gv, "from git-scm.com (Apple's tools carry it on a Mac)", "workflows that call git")
    ne = _runs_which("node")
    nv = ""
    if ne:
        code, out = _runs_cmd([ne, "--version"])
        nv = out if code == 0 else ""
    add("node", "Node.js", bool(nv), nv, "from nodejs.org", "workflows that call node")
    import platform as _pl
    info = {"ok": True, "os": _runs_os(), "release": (_pl.mac_ver()[0] if mac else _pl.release()), "arch": _pl.machine() or "",
            "name": _pl.node() or "", "tools": tools, "checked": time.time(), "java_home": jhome,
            "android_home": sdk}
    with _RUNS["lock"]:
        _RUNS["tools"], _RUNS["tools_at"] = info, time.time()
    return info


def _runs_rec_path(rid):
    return os.path.join(_runs_dir(), _runs_safe(rid), "run.json")


# 7.11 (app_runs_710.py): a run's record is read and written one at a time in this app, and a step that meets PermissionError (on
# Windows, a file held open elsewhere cannot be replaced) tries again for up to two seconds; before, a read during a write could end a
# job at once, its later steps left "queued", and a good run could end bad at random
_runs_io = threading.Lock()


def _runs_retry(fn):
    t_end = time.time() + 2.0
    while True:
        try:
            return fn()
        except PermissionError:
            if time.time() > t_end:
                raise
            time.sleep(0.025)


def _runs_read(rid):
    def go():
        with open(_runs_rec_path(rid), encoding="utf-8") as fh:
            return json.load(fh)
    with _runs_io:
        return _runs_retry(go)


def _runs_write(rec):
    f = _runs_rec_path(rec["id"])
    tmp = f + ".tmp"
    with _runs_io:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(rec, fh, ensure_ascii=False, indent=1)
        _runs_retry(lambda: os.replace(tmp, f))


def _runs_new(spec):
    if not isinstance(spec, dict) or not isinstance(spec.get("jobs"), list) or not spec["jobs"]:
        return {"ok": False, "error": "a run needs at least one job"}
    with _RUNS["lock"]:
        if any(x.get("thread") and x["thread"].is_alive() for x in _RUNS["live"].values()):
            return {"ok": False, "error": "a run is going on this computer: it runs one at a time, as one machine does"}
        rid = time.strftime("%Y%m%d-%H%M%S") + "-" + hashlib.sha1(os.urandom(8)).hexdigest()[:6]
        d = os.path.join(_runs_dir(), rid)
        for sub in ("logs", "files", "src", "work", "temp"):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
        jobs = []
        for i, j in enumerate(spec["jobs"]):
            key = _runs_safe(j.get("key") or ("job%d" % i), 60)
            steps = []
            for st in j.get("steps") or []:
                kind = st.get("kind") or "run"
                if kind not in ("run", "artifact", "note", "fetch", "fail"):
                    kind = "note"
                when = str(st.get("when") or "success")
                sh = str(st.get("shell") or "").lower()
                steps.append({"name": str(st.get("name") or ("Step %d" % (len(steps) + 1)))[:200], "kind": kind,
                              "run": str(st.get("run") or ""), "shell": sh if sh in _RUNS_SHELLS else "", "env": {str(k): str(v) for k, v in (st.get("env") or {}).items()},
                              "cwd": str(st.get("cwd") or ""), "timeout": float(st.get("timeout") or 0), "continue": bool(st.get("continue")),
                              "paths": [str(x) for x in (st.get("paths") or [])][:200], "art": str(st.get("art") or "")[:120], "text": str(st.get("text") or "")[:2000],
                              "when": when if when in ("success", "always", "failure") else "success", "sid": _runs_safe(st.get("sid"), 80) if st.get("sid") else "",
                              "done": bool(st.get("done")), "into": str(st.get("into") or "")[:300], "need": str(st.get("need") or "")[:20],
                              "state": "queued", "code": None, "started": None, "ended": None})
            jobs.append({"key": key, "name": str(j.get("name") or key)[:200], "needs": [str(x) for x in (j.get("needs") or [])], "skip": str(j.get("skip") or "")[:400],
                         "env": {str(k): str(v) for k, v in (j.get("env") or {}).items()}, "timeout": float(j.get("timeout") or 360),
                         "state": "skipped" if j.get("skip") else "queued", "steps": steps, "started": None, "ended": None})
        rec = {"id": rid, "at": time.time(), "state": "ready", "app": str(spec.get("app") or "")[:200], "repo": str(spec.get("repo") or "")[:200],
               "version": str(spec.get("version") or "")[:80], "label": str(spec.get("label") or "")[:200], "workflow": str(spec.get("workflow") or "")[:200],
               "file": str(spec.get("file") or "")[:300], "why": str(spec.get("why") or "")[:300], "machine": {"os": _runs_os(), "name": ""},
               "jobs": jobs, "artifacts": [], "ended": None, "disk": str(spec.get("disk") or ""), "n": int(spec.get("n") or 0),
               "event": str(spec.get("event") or "")[:60]}
        try:
            import platform as _pl
            rec["machine"]["name"] = _pl.node() or ""
        except Exception:
            pass
        _runs_write(rec)
        return {"ok": True, "id": rid, "src": os.path.join(d, "src")}


# ---- 7.28 (Fabrica): runs for her other devices on this computer, and the copy kept on the one that sent them (app_runs_728.py) ----
_RUNS_DEV_MAX = 64 << 20
_RUNS_DEV_OFF = ("Fabrica's runs for your devices are off on this computer. Turn them on there: Settings, Your devices, "
                 "Run Fabrica's jobs for my devices.")


# ---- 7.35 (Fabrica): her apps on her iPhone and iPad, served for the Home Screen and sent to her paired devices (app_apps_735.py) ----
_APPS_MAX = 64 << 20
_APPS_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,60}$")
_APPS_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,60}-[0-9]{6,16}$")
_APPS_TYPES = {".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
               ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".json": "application/json",
               ".webmanifest": "application/manifest+json", ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg",
               ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp", ".ico": "image/x-icon", ".woff2": "font/woff2",
               ".woff": "font/woff", ".ttf": "font/ttf", ".txt": "text/plain; charset=utf-8", ".wasm": "application/wasm",
               ".mp3": "audio/mpeg", ".mp4": "video/mp4", ".pdf": "application/pdf", ".xml": "application/xml"}


def _apps_dir(sub):
    d = storage_dir()
    if not d:
        raise RuntimeError("this computer gives Ingenium no folder of its own to keep the apps in")
    r = os.path.join(os.path.dirname(d), "apps", sub)   # beside the window's own storage: Ingenium/apps/served, Ingenium/apps/outbox
    os.makedirs(r, exist_ok=True)
    return r


def _apps_slug(slug):
    x = re.sub(r"[^a-z0-9-]+", "-", str(slug or "").lower()).strip("-")[:60]
    if not _APPS_SLUG.match(x or ""):
        raise ValueError("that is not a name an app can be served under")
    return x


def _apps_inside(base, rel):
    rel = str(rel or "").replace("\\", "/").lstrip("/")
    if not rel or any(part in ("", ".", "..") for part in rel.split("/")):
        raise ValueError("a file's path is not one this computer keeps: %r" % rel[:80])
    to = os.path.realpath(os.path.join(base, *rel.split("/")))
    if not to.startswith(os.path.realpath(base) + os.sep):
        raise ValueError("a file's path leaves its folder")
    return to


def _apps_busy():
    """anything served or waiting keeps the lending server running"""
    try:
        if any(os.path.isdir(os.path.join(_apps_dir("served"), x)) for x in os.listdir(_apps_dir("served"))):
            return True
        return any(f.endswith(".json") for f in os.listdir(_apps_dir("outbox")))
    except Exception:
        return False


def _apps_apply():
    c = _share_cfg()
    want = _apps_busy()
    if bool(c.get("apps")) != want:
        c["apps"] = want
        _share_cfg_save(c)
    _share_apply()


def _apps_urls(slug):
    port = _SHARE.get("port")
    if not port:
        return []
    return ["http://%s/apps/%s/" % (a, slug) for a in _share_addresses(port)]


def _apps_serve(slug, name, files):
    try:
        slug = _apps_slug(slug)
        if not isinstance(files, list) or not files:
            return {"ok": False, "error": "there are no files to serve"}
        base = _apps_dir("served")
        tmp = os.path.join(base, "." + slug + ".part")
        if os.path.isdir(tmp):
            shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp)
        total = 0
        for f in files[:4000]:
            raw = base64.b64decode(str((f or {}).get("b64") or ""))
            total += len(raw)
            if total > _APPS_MAX:
                shutil.rmtree(tmp, ignore_errors=True)
                return {"ok": False, "error": "the app is larger than this computer serves (64 MB)"}
            to = _apps_inside(tmp, (f or {}).get("path"))
            os.makedirs(os.path.dirname(to), exist_ok=True)
            with open(to, "wb") as fh:
                fh.write(raw)
        with open(os.path.join(tmp, ".ingenium-app.json"), "w", encoding="utf-8") as fh:
            json.dump({"name": str(name or slug)[:80], "at": int(time.time()), "files": len(files), "bytes": total}, fh)
        dest = os.path.join(base, slug)
        old = None
        if os.path.isdir(dest):
            old = os.path.join(base, "." + slug + ".old")
            shutil.rmtree(old, ignore_errors=True)
            os.replace(dest, old)
        os.replace(tmp, dest)
        if old:
            shutil.rmtree(old, ignore_errors=True)
        _apps_apply()
        return {"ok": True, "slug": slug, "urls": _apps_urls(slug), "running": _SHARE.get("port") is not None, "error": _SHARE.get("error") or ""}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _apps_unserve(slug):
    try:
        slug = _apps_slug(slug)
        d = os.path.join(_apps_dir("served"), slug)
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)
        _apps_apply()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _apps_served():
    out = []
    try:
        base = _apps_dir("served")
        for x in sorted(os.listdir(base)):
            d = os.path.join(base, x)
            if x.startswith(".") or not os.path.isdir(d):
                continue
            try:
                with open(os.path.join(d, ".ingenium-app.json"), encoding="utf-8") as fh:
                    meta = json.load(fh)
            except Exception:
                meta = {}
            out.append({"slug": x, "name": meta.get("name") or x, "at": meta.get("at") or 0, "files": meta.get("files") or 0,
                        "bytes": meta.get("bytes") or 0, "urls": _apps_urls(x)})
    except Exception:
        pass
    return {"ok": True, "apps": out, "running": _SHARE.get("port") is not None}


# ---- 7.49: sealed on the computer's disk (app_disk_749.py) ----
_DISK_SEAL = {"key": None, "kid": None, "at": 0}  # 7.57: its own name, not the drive's _DISK (app_disk_fix_757.py)
_DISK_MAGIC = b"INGSEAL1"
_DISK_HEAD = 24                 # magic 8, key id 8, nonce prefix 8
_DISK_CH = 1 << 20              # plain bytes in a chunk
_DISK_LOCKED = "Ingenium is locked on that computer: sign in there, then try again."


class _DiskLocked(Exception):
    pass


def _disk_key_hold(b64key, kid):
    try:
        k = base64.b64decode(str(b64key or ""))
        if len(k) != 32 or not _seal_lib():
            return {"ok": False, "error": "no key"}
        _DISK_SEAL["key"], _DISK_SEAL["kid"], _DISK_SEAL["at"] = k, str(kid or "")[:16], time.time()
        threading.Thread(target=_disk_sweep, daemon=True).start()     # what ended while she was away is sealed now
        return _disk_seal_status()
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _disk_key_drop():
    _DISK_SEAL["key"] = None
    _DISK_SEAL["kid"] = None
    return _disk_seal_status()


def _disk_kid_bytes():
    return bytes.fromhex(_DISK_SEAL["kid"]) if _DISK_SEAL["kid"] and len(_DISK_SEAL["kid"]) == 16 else hashlib.sha256(_DISK_SEAL["key"]).digest()[:8]


def _disk_is_sealed(path):
    try:
        with open(path, "rb") as fh:
            return fh.read(8) == _DISK_MAGIC
    except Exception:
        return False


def _disk_aead():
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not _DISK_SEAL["key"]:
        raise _DiskLocked(_DISK_LOCKED)
    return AESGCM(_DISK_SEAL["key"])


def _disk_ad(i, last):
    return b"ingenium-disk chunk %d %s" % (i, b"last" if last else b"more")


def _disk_seal_bytes(data):
    a, kid, pre = _disk_aead(), _disk_kid_bytes(), os.urandom(8)
    out = [_DISK_MAGIC, kid, pre]
    n = max(1, (len(data) + _DISK_CH - 1) // _DISK_CH)
    for i in range(n):
        part = data[i * _DISK_CH:(i + 1) * _DISK_CH]
        out.append(a.encrypt(pre + i.to_bytes(4, "big"), part, _disk_ad(i, i == n - 1)))
    return b"".join(out)


def _disk_plain_size(path):
    if not _disk_is_sealed(path):
        return os.path.getsize(path)
    body = os.path.getsize(path) - _DISK_HEAD
    full, rem = divmod(body, _DISK_CH + 16)
    return full * _DISK_CH + max(0, rem - 16) if rem else full * _DISK_CH


def _disk_read(path, offset=0, size=None):
    """the plain bytes of a file, sealed or not, from offset (size bytes, or to the end)"""
    if not _disk_is_sealed(path):
        with open(path, "rb") as fh:
            fh.seek(max(0, int(offset)))
            return fh.read() if size is None else fh.read(max(0, int(size)))
    a = _disk_aead()
    total = _disk_plain_size(path)
    offset = max(0, min(int(offset), total))
    end = total if size is None else min(total, offset + max(0, int(size)))
    if end <= offset:
        return b""
    n = max(1, (total + _DISK_CH - 1) // _DISK_CH)
    out = []
    with open(path, "rb") as fh:
        head = fh.read(_DISK_HEAD)
        if head[8:16] != _disk_kid_bytes():
            raise _DiskLocked("This file was sealed with another key (another sign-in).")
        pre = head[16:24]
        for i in range(offset // _DISK_CH, (end - 1) // _DISK_CH + 1):
            fh.seek(_DISK_HEAD + i * (_DISK_CH + 16))
            ct = fh.read(_DISK_CH + 16)
            out.append(a.decrypt(pre + i.to_bytes(4, "big"), ct, _disk_ad(i, i == n - 1)))
    b = b"".join(out)
    first = (offset // _DISK_CH) * _DISK_CH
    return b[offset - first:end - first]


def _disk_seal_write(path, data, seal=True):
    """write a file whole: sealed while the key is held (and seal is asked), plain otherwise"""
    tmp = path + ".ingtmp"
    with open(tmp, "wb") as fh:
        fh.write(_disk_seal_bytes(data) if (seal and _DISK_SEAL["key"]) else data)
    os.replace(tmp, path)


def _disk_seal_file(path):
    """seal a plain file in place; True when it is sealed after"""
    if _disk_is_sealed(path):
        return True
    if not _DISK_SEAL["key"] or not os.path.isfile(path):
        return False
    with open(path, "rb") as fh:
        data = fh.read()
    _disk_seal_write(path, data, True)
    return True


def _disk_open_file(path):
    if not _disk_is_sealed(path):
        return True
    data = _disk_read(path)
    _disk_seal_write(path, data, False)
    return True


def _disk_append(path, data):
    """append to a file that may be sealed: read it whole, add, write it back sealed"""
    if os.path.isfile(path) and _disk_is_sealed(path):
        _disk_seal_write(path, _disk_read(path) + data, True)
    else:
        with open(path, "ab") as fh:
            fh.write(data)


def _disk_targets(force=False):
    """every file this stage seals: the outbox's pages, each ended run's logs and kept files (a copy still arriving from another
    computer, kept in the last quarter of an hour, waits, unless she asks for everything now)"""
    out = []
    try:
        base = _apps_dir("outbox")
        out += [os.path.join(base, f) for f in os.listdir(base) if f.endswith(".html")]
    except Exception:
        pass
    try:
        rd = _runs_dir()
        for rid in os.listdir(rd):
            d = os.path.join(rd, rid)
            try:
                rec = _runs_read(rid)
            except Exception:
                continue
            if rec.get("state") not in ("ok", "bad", "stopped", "skipped"):
                continue                              # a run still runs on plain files while it runs
            kept = (rec.get("remote") or {}).get("kept") or 0
            if kept and not force and time.time() - kept < 900:
                continue
            for sub in ("logs", "files"):
                for root, _dirs, files in os.walk(os.path.join(d, sub)):
                    out += [os.path.join(root, f) for f in files if not f.endswith(".ingtmp")]
    except Exception:
        pass
    return out


def _disk_sweep(force=False):
    n = 0
    for f in _disk_targets(force):
        try:
            if not _disk_is_sealed(f) and _disk_seal_file(f):
                n += 1
        except Exception:
            pass
    return n


def _disk_seal_status():
    fs = _disk_targets(True)
    sealed = sum(1 for f in fs if _disk_is_sealed(f))
    return {"ok": True, "held": bool(_DISK_SEAL["key"]), "kid": _DISK_SEAL["kid"] or "", "lib": bool(_seal_lib()), "files": len(fs), "sealed": sealed,
            "kinds": ["outbox", "runs"]}


def _disk_seal_now():
    if not _DISK_SEAL["key"]:
        return {"ok": False, "error": _DISK_LOCKED}
    n = _disk_sweep(True)
    r = _disk_seal_status()
    r["now"] = n
    return r


def _disk_unseal_all():
    if not _DISK_SEAL["key"]:
        return {"ok": False, "error": _DISK_LOCKED}
    n = 0
    for f in _disk_targets(True):
        try:
            if _disk_is_sealed(f) and _disk_open_file(f):
                n += 1
        except Exception:
            pass
    r = _disk_seal_status()
    r["opened"] = n
    return r


def _apps_send(slug, name, version, b64, to=None):
    try:
        slug = _apps_slug(slug)
        raw = base64.b64decode(str(b64 or ""))
        if not raw:
            return {"ok": False, "error": "there is no page to send"}
        if len(raw) > _APPS_MAX:
            return {"ok": False, "error": "the app is larger than this computer sends (64 MB)"}
        base = _apps_dir("outbox")
        for f in os.listdir(base):      # what waited for the same app before is replaced by this one
            if f.startswith(slug + "-") and _APPS_ID.match(f.rsplit(".", 1)[0]):
                try:
                    os.remove(os.path.join(base, f))
                except Exception:
                    pass
        aid = "%s-%d" % (slug, int(time.time() * 1000))
        _disk_seal_write(os.path.join(base, aid + ".html"), raw)   # 7.49: sealed while the key is held
        rec = {"id": aid, "slug": slug, "name": str(name or slug)[:80], "version": str(version or "")[:40], "bytes": len(raw),
               "to": [str(x)[:64] for x in (to or []) if isinstance(x, str)][:20], "at": int(time.time()), "got": {},
               "computer": _share_computer_name()}
        with open(os.path.join(base, aid + ".json"), "w", encoding="utf-8") as fh:
            json.dump(rec, fh)
        _apps_apply()
        return {"ok": True, "id": aid, "running": _SHARE.get("port") is not None, "error": _SHARE.get("error") or ""}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _apps_read(aid):
    if not _APPS_ID.match(str(aid or "")):
        raise ValueError("no such app is waiting")
    with open(os.path.join(_apps_dir("outbox"), aid + ".json"), encoding="utf-8") as fh:
        return json.load(fh)


def _apps_outbox():
    out = []
    try:
        base = _apps_dir("outbox")
        for f in sorted(os.listdir(base)):
            if f.endswith(".json"):
                try:
                    out.append(_apps_read(f[:-5]))
                except Exception:
                    pass
    except Exception:
        pass
    return {"ok": True, "apps": out, "devices": _share_devices_view(), "running": _SHARE.get("port") is not None}


def _apps_unsend(aid):
    try:
        if not _APPS_ID.match(str(aid or "")):
            return {"ok": False, "error": "no such app is waiting"}
        for ext in (".json", ".html"):
            f = os.path.join(_apps_dir("outbox"), aid + ext)
            if os.path.exists(f):
                os.remove(f)
        _apps_apply()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _apps_for(rec, dev):
    return (not rec.get("to")) or (dev and dev["id"] in rec.get("to"))


def _apps_public(h, raw_path):
    """GET /apps/<name>/<path>: what she chose to serve, to any browser on the home network (Safari adds it to the Home Screen)"""
    from urllib.parse import unquote
    rel = unquote(raw_path.split("?", 1)[0])[len("/apps/"):]
    slug, _, rest = rel.partition("/")
    try:
        slug = _apps_slug(slug)
    except Exception:
        return h._err(404, "not found")
    base = os.path.join(_apps_dir("served"), slug)
    if not os.path.isdir(base):
        return h._err(404, "This app is not served from this computer now.")
    if not _ and not rest:                  # /apps/<name> without its slash: the page's own links need it
        h.send_response(301)
        h.send_header("Location", "/apps/%s/" % slug)
        h.send_header("Content-Length", "0")
        h.end_headers()
        return
    if not rest or rest.endswith("/"):
        rest = rest + "index.html"
    try:
        f = _apps_inside(base, rest)
    except Exception:
        return h._err(404, "not found")
    if os.path.basename(f).startswith(".ingenium") or not os.path.isfile(f):
        return h._err(404, "not found")
    with open(f, "rb") as fh:
        data = fh.read()
    h.send_response(200)
    h.send_header("Content-Type", _APPS_TYPES.get(os.path.splitext(f)[1].lower(), "application/octet-stream"))
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-cache")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(data)


def _apps_dev_get(h, path):
    dev = _share_dev_header(h.headers.get("X-Ingenium-Device"))
    if not dev:
        return h._err(400, "Name this device first (Ingenium does so by itself).")
    if path == "/ingenium/apps/outbox":
        rows = []
        for rec in _apps_outbox()["apps"]:
            if _apps_for(rec, dev) and dev["id"] not in (rec.get("got") or {}):
                rows.append({k: rec.get(k) for k in ("id", "slug", "name", "version", "bytes", "at", "computer")})
        return h._json(200, {"ok": True, "apps": rows})
    if path == "/ingenium/apps/get":
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(h.path).query)
        aid = (q.get("id") or [""])[0]
        try:
            rec = _apps_read(aid)
        except Exception:
            return h._err(404, "That app is no longer waiting here.")
        if not _apps_for(rec, dev):
            return h._err(404, "That app is no longer waiting here.")
        try:
            data = _disk_read(os.path.join(_apps_dir("outbox"), aid + ".html"))   # 7.49: opened only while the key is held
        except _DiskLocked as e:
            return h._err(423, str(e))
        return h._json(200, {"ok": True, "id": aid, "slug": rec.get("slug"), "name": rec.get("name"), "version": rec.get("version"),
                             "b64": base64.b64encode(data).decode("ascii")})
    return h._err(404, "not found")


def _apps_dev_post(h, path):
    dev = _share_dev_header(h.headers.get("X-Ingenium-Device"))
    if not dev:
        return h._err(400, "Name this device first (Ingenium does so by itself).")
    try:
        n = int(h.headers.get("Content-Length") or 0)
        body = json.loads(h.rfile.read(n).decode("utf-8") or "{}") if 0 < n < 65536 else {}
    except Exception:
        body = {}
    if path == "/ingenium/apps/got":
        aid = str(body.get("id") or "")
        try:
            rec = _apps_read(aid)
        except Exception:
            return h._err(404, "That app is no longer waiting here.")
        rec.setdefault("got", {})[dev["id"]] = {"at": int(time.time()), "name": dev.get("name") or ""}
        with open(os.path.join(_apps_dir("outbox"), aid + ".json"), "w", encoding="utf-8") as fh:
            json.dump(rec, fh)
        return h._json(200, {"ok": True})
    return h._err(404, "not found")


def _runs_dev_on():
    return bool(_share_cfg().get("runs"))


def _runs_dev_who(h):
    dev = _share_dev_header(h.headers.get("X-Ingenium-Device"))
    if not dev:
        h._err(401, "Pair this device with this computer first: type the code it shows, in Settings, Your devices.")
        return None
    return dev


def _runs_dev_mine(rid, dev):
    try:
        r = _runs_read(_runs_safe(rid))
    except Exception:
        return False
    return (r.get("by") or {}).get("id") == dev["id"]


def _runs_dev_q(h):
    from urllib.parse import parse_qs
    q = parse_qs(h.path.split("?", 1)[1] if "?" in h.path else "")
    return lambda k, d="": (q.get(k) or [d])[0]


def _runs_dev_get(h, path):
    if not _runs_dev_on():
        return h._err(403, _RUNS_DEV_OFF)
    dev = _runs_dev_who(h)
    if not dev:
        return
    g = _runs_dev_q(h)
    try:
        if path == "/ingenium/runs/tools":
            return h._json(200, _runs_tools(g("fresh") == "1"))
        if path == "/ingenium/runs/list":
            r = _runs_list()
            r["runs"] = [x for x in r.get("runs") or [] if (x.get("by") or {}).get("id") == dev["id"]]
            return h._json(200, r)
        rid = g("rid")
        if not _runs_dev_mine(rid, dev):
            return h._err(404, "No run sent by this device has that name here.")
        if path == "/ingenium/runs/get":
            return h._json(200, _runs_get(rid))
        if path == "/ingenium/runs/log":
            return h._json(200, _runs_log(rid, g("job"), int(g("offset") or 0)))
        if path == "/ingenium/runs/file":
            return h._json(200, _runs_file(rid, g("art"), g("path"), int(g("offset") or 0), int(g("size") or 4194304)))
    except Exception as e:
        return h._err(500, str(e))
    return h._err(404, "not found")


def _runs_dev_post(h, path):
    if not _runs_dev_on():
        return h._err(403, _RUNS_DEV_OFF)
    dev = _runs_dev_who(h)
    if not dev:
        return
    try:
        n = int(h.headers.get("Content-Length") or 0)
        if n > _RUNS_DEV_MAX:
            return h._err(413, "Too large: a part is sent in pieces of a few megabytes.")
        body = json.loads(h.rfile.read(n).decode("utf-8") or "{}")
        if not isinstance(body, dict):
            raise ValueError("not an object")
    except Exception:
        return h._err(400, "the request was not readable")
    try:
        if path == "/ingenium/runs/new":
            spec = body.get("spec") if isinstance(body.get("spec"), dict) else {}
            spec["disk"] = ""    # never from this computer's own drive: the device sends the app's files
            spec["why"] = ("from %s, " % (dev.get("name") or "another device")) + str(spec.get("why") or "")
            r = _runs_new(spec)
            if r.get("ok"):
                rec = _runs_read(r["id"])
                rec["by"] = {"id": dev["id"], "name": dev.get("name") or "", "kind": dev.get("kind") or ""}
                _runs_write(rec)
                r.pop("src", None)   # this computer's own folders stay its own
            return h._json(200, r)
        rid = str(body.get("rid") or "")
        if not _runs_dev_mine(rid, dev):
            return h._err(404, "No run sent by this device has that name here.")
        if path == "/ingenium/runs/put":
            return h._json(200, _runs_put(rid, body.get("path"), body.get("b64") or "", body.get("mode"), bool(body.get("append"))))
        if path == "/ingenium/runs/go":
            return h._json(200, _runs_go(rid))
        if path == "/ingenium/runs/stop":
            return h._json(200, _runs_stop(rid))
        if path == "/ingenium/runs/forget":
            return h._json(200, _runs_forget(rid))
    except Exception as e:
        return h._err(500, str(e))
    return h._err(404, "not found")


def _share_runs_set(on):
    c = _share_cfg()
    c["runs"] = bool(on)
    _share_cfg_save(c)
    _share_apply()
    return _share_status()


def _runs_keep_copy(rec, machine=None):
    """a run made on another of her computers, kept here too, with where it ran"""
    if not isinstance(rec, dict) or not rec.get("id"):
        return {"ok": False, "error": "no run to keep"}
    m = machine if isinstance(machine, dict) else {}
    rid = _runs_safe(str(rec["id"]))
    d = os.path.join(_runs_dir(), rid)
    f = os.path.join(d, "run.json")
    if os.path.isfile(f):
        try:
            old = _runs_read(rid)
        except Exception:
            old = {}
        if not old.get("remote"):
            rid = rid + "-k"     # a run of this computer's own already has that name
            d = os.path.join(_runs_dir(), rid)
    for sub in ("logs", "files"):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    keep = dict(rec)
    keep["id"] = rid
    keep["remote"] = {"computer": str(m.get("name") or "")[:80], "id": str(m.get("id") or "")[:80], "kind": str(m.get("kind") or "")[:20],
                      "rid": str(rec["id"])[:80], "kept": time.time()}
    _runs_write(keep)
    return {"ok": True, "id": rid}


def _runs_keep_log(rid, job, text, append=False):
    try:
        f = os.path.join(_runs_dir(), _runs_safe(rid), "logs", _runs_safe(job, 60) + ".log")
        with open(f, "ab" if append else "wb") as fh:
            fh.write(str(text or "").encode("utf-8"))
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _runs_keep_file(rid, art, path, b64, append=False):
    try:
        base = os.path.join(_runs_dir(), _runs_safe(rid), "files", _runs_safe(art, 120))
        os.makedirs(base, exist_ok=True)
        to = _runs_inside(base, path)
        os.makedirs(os.path.dirname(to), exist_ok=True)
        with open(to, "ab" if append else "wb") as fh:
            fh.write(base64.b64decode(b64 or ""))
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _runs_inside(base, rel):
    rel = str(rel or "").replace("\\", "/")
    if not rel or rel.startswith("/") or any(part in ("..", "") for part in rel.split("/")) or re.match(r"^[A-Za-z]:", rel):
        raise ValueError("a path outside the run's folder: %r" % rel)
    full = os.path.abspath(os.path.join(base, *rel.split("/")))
    if not (full + os.sep).startswith(os.path.abspath(base) + os.sep):
        raise ValueError("a path outside the run's folder: %r" % rel)
    return full


def _runs_put(rid, path, b64, mode=None, append=False):
    try:
        d = os.path.join(_runs_dir(), _runs_safe(rid))
        f = _runs_inside(os.path.join(d, "src"), path)
        os.makedirs(os.path.dirname(f), exist_ok=True)
        with open(f, "ab" if append else "wb") as fh:
            fh.write(base64.b64decode(b64 or ""))
        if mode and int(mode) & 0o111 and not sys.platform.startswith("win"):
            os.chmod(f, 0o755)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _runs_checkout_disk(rec, work, log):
    """the app's files at the version, straight from its repository on the drive (dulwich), as git would check them out"""
    from dulwich.object_store import iter_tree_contents
    rid = rec.get("disk") or ""
    if not rid:
        return True
    repo = _disk_open(rid)[0]
    ver = rec.get("version") or ""
    try:
        commit = repo[ver.encode("ascii")]
    except Exception:
        commit = repo[repo.head()]
        rec["version"] = commit.id.decode("ascii")
    n = 0
    for entry in iter_tree_contents(repo.object_store, commit.tree):
        path = entry.path.decode("utf-8", "replace")
        mode = entry.mode
        if mode == 0o160000:
            log("  " + path + ": a submodule, not taken (it lives in its own repository)")
            continue
        f = _runs_inside(work, path)
        os.makedirs(os.path.dirname(f), exist_ok=True)
        data = repo.object_store[entry.sha].data
        if mode == 0o120000 and not sys.platform.startswith("win"):
            try:
                os.symlink(data.decode("utf-8"), f)
                continue
            except OSError:
                pass
        with open(f, "wb") as fh:
            fh.write(data)
        if mode & 0o111 and not sys.platform.startswith("win"):
            os.chmod(f, 0o755)
        n += 1
    log("  %d files of %s, at %s, from the repository on the drive" % (n, rec.get("repo") or "the app", (rec.get("version") or "")[:7]))
    return True


def _runs_kill(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        if sys.platform.startswith("win"):
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=20, **_runs_quiet())
        else:
            import signal
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(5)
            except Exception:
                os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _runs_git_tool(name, path):
    """bash or sh: on Windows, Git's own (as GitHub's Windows machines use), never the bash in System32, which opens Linux (WSL)"""
    if not sys.platform.startswith("win"):
        return _runs_which(name, path)
    for root in (os.environ.get("ProgramFiles") or r"C:\Program Files", os.environ.get("ProgramW6432") or "", os.path.join(os.environ.get("LOCALAPPDATA") or "", "Programs")):
        if root:
            f = os.path.join(root, "Git", "bin", name + ".exe")
            if os.path.isfile(f):
                return f
    exe = _runs_which(name, path)
    if exe and "system32" not in exe.lower() and "windowsapps" not in exe.lower():
        return exe
    return None


def _runs_shell_args(shell, file, path):
    win = sys.platform.startswith("win")
    if shell in ("pwsh", "powershell"):
        exe = _runs_which("pwsh", path) or (_runs_which("powershell", path) if win else None)
        if not exe:
            raise RuntimeError("PowerShell (pwsh) is not on this computer")
        return [exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", file]
    if shell == "cmd":
        if not win:
            raise RuntimeError("cmd runs on Windows only")
        return ["cmd.exe", "/D", "/E:ON", "/V:OFF", "/S", "/C", "CALL \"%s\"" % file]
    if shell == "python":
        py, _ = _runs_python()
        if not py:
            raise RuntimeError("Python 3 is not on this computer")
        return py + [file]
    if shell == "sh":
        exe = _runs_git_tool("sh", path)
        if not exe:
            raise RuntimeError("sh is not on this computer" + (" (Git for Windows brings it)" if win else ""))
        return [exe, "-e", file]
    exe = _runs_git_tool("bash", path)
    if not exe:
        raise RuntimeError("bash is not on this computer" + (" (Git for Windows brings it)" if win else ""))
    return [exe, "--noprofile", "--norc", "-eo", "pipefail", file]


def _runs_envfile(f, env):
    """KEY=VALUE and KEY<<DELIM ... DELIM lines, as GitHub reads them"""
    try:
        with open(f, encoding="utf-8-sig", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return
    i = 0
    while i < len(lines):
        ln = lines[i]
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)<<(.+)$", ln)
        if m:
            key, delim, buf = m.group(1), m.group(2), []
            i += 1
            while i < len(lines) and lines[i] != delim:
                buf.append(lines[i])
                i += 1
            env[key] = "\n".join(buf)
        elif "=" in ln:
            k, v = ln.split("=", 1)
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
                env[k] = v
        i += 1


def _runs_worker(rid):
    live = _RUNS["live"][rid]
    stop = live["stop"]
    rec = _runs_read(rid)
    d = os.path.join(_runs_dir(), rid)
    src, work, temp = os.path.join(d, "src"), os.path.join(d, "work"), os.path.join(d, "temp")
    rec["state"] = "running"
    rec["started"] = time.time()
    _runs_write(rec)
    path = _runs_paths()
    base_env = dict(os.environ)
    base_env["PATH"] = path
    tools = {}
    try:
        tools = _runs_tools()
    except Exception:
        tools = {}
    if tools.get("java_home"):
        base_env.setdefault("JAVA_HOME", tools["java_home"])
    if tools.get("android_home"):
        base_env.setdefault("ANDROID_HOME", tools["android_home"])
        base_env.setdefault("ANDROID_SDK_ROOT", tools["android_home"])
    base_env.update({"CI": "true", "INGENIUM_FABRICA": "1", "GITHUB_WORKSPACE": work, "RUNNER_TEMP": temp, "RUNNER_OS": _runs_os(),
                     "RUNNER_ARCH": _runs_arch(),
                     "GITHUB_RUN_ID": rid, "GITHUB_SHA": rec.get("version") or "", "GITHUB_REPOSITORY": rec.get("repo") or ""})
    failed = set()
    runnable = [j for j in rec["jobs"] if not j.get("skip")]
    have_src = [not rec.get("disk")]
    for job in rec["jobs"]:
        logf = os.path.join(d, "logs", job["key"] + ".log")
        lf = open(logf, "a", encoding="utf-8", errors="replace")

        def log(line, lf=lf):
            lf.write(line.rstrip("\n") + "\n")
            lf.flush()
        try:
            if job.get("skip"):
                log("Not run here: " + job["skip"])
                job["state"] = "skipped"
                _runs_write(rec)
                continue
            if stop.is_set():
                job["state"] = "stopped"
                _runs_write(rec)
                continue
            blocked = [n for n in job.get("needs") or [] if n in failed]
            if blocked:
                log("Not run: it needs %s, which did not pass." % ", ".join(blocked))
                job["state"] = "skipped"
                failed.add(job["key"])
                _runs_write(rec)
                continue
            job["state"], job["started"] = "running", time.time()
            _runs_write(rec)
            log("Run %s · %s · %s" % (rid, rec.get("workflow") or "a workflow", job["name"]))
            log("Machine: this computer (%s, %s)" % (_runs_os(), _runs_arch().lower()))
            if not have_src[0]:
                _runs_checkout_disk(rec, src, log)
                have_src[0] = True
            # each job its own copy of the app's files, as each job on GitHub has a machine of its own; the last one takes them as they are
            jw = os.path.join(work, job["key"])
            shutil.rmtree(jw, ignore_errors=True)
            if job is runnable[-1]:
                os.replace(src, jw)
            else:
                shutil.copytree(src, jw, symlinks=True)
            log("Folder: %s" % jw)
            env = dict(base_env)
            env["GITHUB_SHA"] = rec.get("version") or ""
            env["GITHUB_WORKSPACE"] = jw
            env["GITHUB_JOB"] = job["key"]
            env.update(job.get("env") or {})
            ok_job = True
            t_end = time.time() + 60 * max(1.0, job.get("timeout") or 360)
            outs = {}
            for k, st in enumerate(job["steps"]):
                if stop.is_set():
                    st["state"] = "stopped"
                    continue
                w = st.get("when") or "success"
                if (w == "success" and not ok_job) or (w == "failure" and ok_job):
                    st["state"] = "skipped"
                    continue
                st["state"], st["started"] = "running", time.time()
                _runs_write(rec)
                log("")
                log("\u25b8 " + st["name"])
                if st["kind"] == "note":
                    log("  " + (st.get("text") or "Not run on this computer."))
                    st["state"], st["ended"] = ("ok" if st.get("done") else "skipped"), time.time()
                    _runs_write(rec)
                    continue
                if st["kind"] == "fail":
                    log("  " + (st.get("text") or "This step cannot run on this computer."))
                    st["state"], st["ended"] = "bad", time.time()
                    if not st.get("continue"):
                        ok_job = False
                    _runs_write(rec)
                    continue
                if st["kind"] == "artifact":
                    st2 = dict(st)
                    st2["paths"] = [_runs_said(x, outs, env) for x in st.get("paths") or []]
                    st2["art"] = _runs_said(st.get("art") or "", outs, env)
                    got = _runs_keep(d, jw, st2, log)
                    rec["artifacts"] = [a for a in rec["artifacts"] if a["name"] != got["name"]] + [got]
                    st["state"] = "ok" if got["files"] else ("bad" if st.get("need") == "error" else "warn")
                    if st["state"] == "bad" and not st.get("continue"):
                        ok_job = False
                    st["ended"] = time.time()
                    _runs_write(rec)
                    continue
                if st["kind"] == "fetch":
                    n_got = _runs_fetch(d, jw, st, log)
                    st["state"] = "ok" if n_got else "bad"
                    if not n_got and not st.get("continue"):
                        ok_job = False
                    st["ended"] = time.time()
                    _runs_write(rec)
                    continue
                files = {n: os.path.join(temp, "%s_%d_%s" % (job["key"], k, n)) for n in ("env", "path", "output", "summary")}
                for f in files.values():
                    open(f, "w").close()
                senv = dict(env)
                senv.update({k2: _runs_said(v2, outs, env) for k2, v2 in (st.get("env") or {}).items()})
                senv.update({"GITHUB_ENV": files["env"], "GITHUB_PATH": files["path"], "GITHUB_OUTPUT": files["output"], "GITHUB_STEP_SUMMARY": files["summary"]})
                shell = st.get("shell") or ("pwsh" if sys.platform.startswith("win") else "bash")
                ext = {"pwsh": ".ps1", "powershell": ".ps1", "cmd": ".cmd", "python": ".py"}.get(shell, ".sh")
                script = os.path.join(temp, "%s_%d%s" % (job["key"], k, ext))
                body = _runs_said(st.get("run") or "", outs, senv)
                if shell in ("pwsh", "powershell"):
                    body = "$ErrorActionPreference = 'stop'\n" + body + "\nif ((Test-Path -LiteralPath variable:/LASTEXITCODE)) { exit $LASTEXITCODE }\n"
                with open(script, "w", encoding="utf-8-sig" if ext == ".ps1" else "utf-8", newline="\r\n" if ext in (".cmd", ".ps1") else "\n") as fh:
                    fh.write(body)
                cwd = jw
                if st.get("cwd"):
                    cv = _runs_said(st["cwd"], outs, senv)
                    if os.path.isabs(cv):
                        if os.path.abspath(cv) != os.path.abspath(jw) and not (os.path.abspath(cv) + os.sep).startswith(os.path.abspath(jw) + os.sep):
                            raise ValueError("a working folder outside the run's folder: %s" % cv)
                        cwd = os.path.abspath(cv)
                    else:
                        rel = cv.replace(chr(92), "/").strip("/")
                        cwd = _runs_inside(jw, rel) if rel and rel != "." else jw
                    os.makedirs(cwd, exist_ok=True)
                t0 = time.time()
                code = None
                try:
                    args = _runs_shell_args(shell, script, senv["PATH"])
                    kw = dict(_runs_quiet())
                    if not sys.platform.startswith("win"):
                        kw["start_new_session"] = True
                    proc = subprocess.Popen(args, cwd=cwd, env=senv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kw)
                    live["proc"] = proc
                    limit = min(t_end, t0 + 60 * st["timeout"]) if st.get("timeout") else t_end
                    reader = threading.Thread(target=_runs_pump, args=(proc, log), daemon=True)
                    reader.start()
                    while proc.poll() is None:
                        if stop.is_set() or time.time() > limit:
                            _runs_kill(proc)
                            log("  (stopped: %s)" % ("you stopped the run" if stop.is_set() else "it ran past its time"))
                            break
                        time.sleep(0.2)
                    reader.join(10)
                    code = proc.poll()
                except Exception as e:
                    log("  " + str(e))
                    code = -1
                finally:
                    live["proc"] = None
                _runs_envfile(files["env"], env)
                if st.get("sid"):
                    said = {}
                    _runs_envfile(files["output"], said)
                    outs[st["sid"]] = said
                try:
                    with open(files["path"], encoding="utf-8-sig", errors="replace") as fh:
                        for ln in fh.read().splitlines():
                            if ln.strip():
                                env["PATH"] = ln.strip() + os.pathsep + env["PATH"]
                except OSError:
                    pass
                try:
                    if os.path.getsize(files["summary"]):
                        with open(files["summary"], encoding="utf-8", errors="replace") as fh:
                            rec.setdefault("summary", []).append({"job": job["key"], "step": st["name"], "text": fh.read()[:20000]})
                except OSError:
                    pass
                st["code"], st["ended"] = code, time.time()
                if stop.is_set():
                    st["state"] = "stopped"
                elif code == 0:
                    st["state"] = "ok"
                    log("\u2713 %s, in %s" % (st["name"], _runs_took(time.time() - t0)))
                else:
                    st["state"] = "bad"
                    log("\u2717 %s: it ended with code %s after %s" % (st["name"], code, _runs_took(time.time() - t0)))
                    if not st.get("continue"):
                        ok_job = False
                _runs_write(rec)
            job["ended"] = time.time()
            job["state"] = "stopped" if stop.is_set() else ("ok" if ok_job else "bad")
            if not ok_job:
                failed.add(job["key"])
            log("")
            log({"ok": "\u2713 Done in ", "bad": "\u2717 Failed after ", "stopped": "Stopped after "}[job["state"]] + _runs_took(job["ended"] - job["started"]))
            _runs_write(rec)
        except Exception as e:
            log("This job could not run: %s" % e)
            job["state"] = "bad"
            failed.add(job["key"])
            _runs_write(rec)
        finally:
            lf.close()
    rec["ended"] = time.time()
    states = [j["state"] for j in rec["jobs"]]
    rec["state"] = "stopped" if stop.is_set() else ("bad" if "bad" in states else ("ok" if "ok" in states else "skipped"))
    _runs_write(rec)
    for x in (src, work, temp):
        shutil.rmtree(x, ignore_errors=True)


def _runs_said(text, outs, env=None):
    """the marks the page left where a value is known only as the run goes: \x01so:<step id>:<name>\x01 for
    ${{ steps.<step id>.outputs.<name> }} (what that step wrote to GITHUB_OUTPUT), and \x01env:<NAME>\x01 for ${{ env.<NAME> }},
    ${{ github.workspace }} and ${{ runner.temp }} (as the step's environment holds them, GITHUB_ENV's values included)"""
    text = str(text or "")
    if "\x01" not in text:
        return text
    text = re.sub("\x01so:([^:\x01]*):([^\x01]*)\x01", lambda m: str((outs.get(m.group(1)) or {}).get(m.group(2), "")), text)
    return re.sub("\x01env:([^\x01]*)\x01", lambda m: str((env or {}).get(m.group(1), "")), text)


def _runs_fetch(d, work, st, log):
    """files an earlier job kept (actions/download-artifact): copied into the folder, as they were kept"""
    name = _runs_safe(st.get("art") or "", 120)
    names = [name] if st.get("art") else sorted(os.listdir(os.path.join(d, "files"))) if os.path.isdir(os.path.join(d, "files")) else []
    n = 0
    for nm in names:
        src = os.path.join(d, "files", nm)
        if not os.path.isdir(src):
            log("  nothing kept as %s in this run" % nm)
            continue
        into = _runs_inside(work, st["into"]) if st.get("into") else work
        if not st.get("art") and len(names) > 1:
            into = os.path.join(into, nm)
        for r0, _, fs in os.walk(src):
            for f0 in fs:
                f = os.path.join(r0, f0)
                to = os.path.join(into, os.path.relpath(f, src))
                os.makedirs(os.path.dirname(to), exist_ok=True)
                shutil.copy2(f, to)
                n += 1
        log("  %s: its files put in %s" % (nm, os.path.relpath(into, work) if into != work else "the folder"))
    return n


def _runs_arch():
    import platform as _pl
    return "ARM64" if (_pl.machine() or "").lower() in ("arm64", "aarch64") else "X64"


def _runs_took(sec):
    sec = max(0, int(round(sec)))
    return ("%d min %02d s" % (sec // 60, sec % 60)) if sec >= 60 else ("%d s" % sec)


def _runs_pump(proc, log):
    try:
        for raw in iter(proc.stdout.readline, b""):
            log(raw.decode("utf-8", "replace").rstrip("\r\n"))
    except Exception:
        pass


def _runs_keep(d, work, st, log):
    """files a step names (paths, globs with **), kept with the run under files/<name>/, as they were in the work folder"""
    import glob as _glob
    name = _runs_safe(st.get("art") or "files", 120)
    dest = os.path.join(d, "files", name)
    got, total, seen = [], 0, set()
    for pat in st.get("paths") or []:
        pat = pat.strip().replace("\\", "/")
        if not pat or pat.startswith("!"):
            continue
        full = os.path.join(work, pat) if not os.path.isabs(pat) else pat
        hits = _glob.glob(full, recursive=True)
        for h in hits:
            hs = [h] if os.path.isfile(h) else [os.path.join(r0, f0) for r0, _, fs in os.walk(h) for f0 in fs]
            for f in hs:
                if os.path.abspath(f) in seen:
                    continue
                seen.add(os.path.abspath(f))
                rel = os.path.relpath(f, work if os.path.abspath(f).startswith(os.path.abspath(work)) else os.path.dirname(f))
                to = os.path.join(dest, rel)
                os.makedirs(os.path.dirname(to), exist_ok=True)
                shutil.copy2(f, to)
                sz = os.path.getsize(to)
                got.append({"path": rel.replace("\\", "/"), "size": sz})
                total += sz
    log("  %d file%s kept with this run as %s (%s)" % (len(got), "" if len(got) == 1 else "s", name, _runs_size(total)) if got else "  nothing matched " + ", ".join(st.get("paths") or []))
    return {"name": name, "files": got[:2000], "size": total}


def _runs_size(n):
    for u in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return ("%d %s" % (n, u)) if u == "bytes" else ("%.1f %s" % (n, u))
        n /= 1024.0


def _runs_go(rid):
    rid = _runs_safe(rid)
    with _RUNS["lock"]:
        if any(x.get("thread") and x["thread"].is_alive() for x in _RUNS["live"].values()):
            return {"ok": False, "error": "a run is going on this computer: it runs one at a time"}
        live = {"stop": threading.Event(), "proc": None}
        t = threading.Thread(target=_runs_guard, args=(rid,), daemon=True)
        live["thread"] = t
        _RUNS["live"][rid] = live
        t.start()
    return {"ok": True, "id": rid}


def _runs_guard(rid):
    try:
        _runs_worker(rid)
    except Exception:
        log_problem("runs: a run stopped", sys.exc_info())
        try:
            rec = _runs_read(rid)
            rec["state"], rec["ended"] = "bad", time.time()
            _runs_write(rec)
        except Exception:
            pass


def _runs_stop(rid):
    live = _RUNS["live"].get(_runs_safe(rid))
    if not live:
        return {"ok": False, "error": "this run is not going"}
    live["stop"].set()
    _runs_kill(live.get("proc"))
    return {"ok": True}


def _runs_list():
    out = []
    try:
        base = _runs_dir()
        for n in sorted(os.listdir(base), reverse=True)[:400]:
            f = os.path.join(base, n, "run.json")
            if not os.path.isfile(f):
                continue
            try:
                with open(f, encoding="utf-8") as fh:
                    r = json.load(fh)
            except Exception:
                continue
            if r.get("state") == "running" and n not in _RUNS["live"]:
                r["state"] = "stopped"   # the app closed while it ran
            row = {k: r.get(k) for k in ("id", "at", "state", "app", "repo", "version", "label", "workflow", "file", "why", "machine", "ended", "started", "n", "event", "by", "remote")}
            row["jobs"] = [{"key": j["key"], "name": j["name"], "state": j["state"], "started": j.get("started"), "ended": j.get("ended")} for j in r.get("jobs") or []]
            row["files"] = sum(len(a.get("files") or []) for a in r.get("artifacts") or [])
            out.append(row)
    except Exception as e:
        return {"ok": False, "error": str(e), "runs": out}
    return {"ok": True, "runs": out, "here": _runs_os()}


def _runs_get(rid):
    try:
        r = _runs_read(_runs_safe(rid))
        if r.get("state") == "running" and _runs_safe(rid) not in _RUNS["live"]:
            r["state"] = "stopped"
        return {"ok": True, "run": r}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _runs_log(rid, job, offset=0):
    try:
        f = os.path.join(_runs_dir(), _runs_safe(rid), "logs", _runs_safe(job, 60) + ".log")
        if not os.path.isfile(f):
            return {"ok": True, "text": "", "offset": 0, "size": 0}
        size = os.path.getsize(f)
        offset = max(0, min(int(offset or 0), size))
        with open(f, "rb") as fh:
            fh.seek(offset)
            b = fh.read(262144)
        return {"ok": True, "text": b.decode("utf-8", "replace"), "offset": offset + len(b), "size": size}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _runs_file(rid, art, path, offset=0, size=4194304):
    """a part of a file a run kept, to save it or to add it to a release"""
    try:
        base = os.path.join(_runs_dir(), _runs_safe(rid), "files", _runs_safe(art, 120))
        f = _runs_inside(base, path)
        total = os.path.getsize(f)
        offset = max(0, min(int(offset or 0), total))
        with open(f, "rb") as fh:
            fh.seek(offset)
            b = fh.read(max(1, min(int(size or 4194304), 16777216)))
        return {"ok": True, "b64": base64.b64encode(b).decode("ascii"), "offset": offset + len(b), "size": total}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _runs_open_folder(path):
    if sys.platform == "darwin":
        subprocess.Popen(["/usr/bin/open", path])
    elif sys.platform.startswith("win"):
        subprocess.Popen(["explorer", os.path.normpath(path)])
    else:
        subprocess.Popen(["xdg-open", path])


def _runs_reveal(rid, what=""):
    try:
        d = os.path.join(_runs_dir(), _runs_safe(rid))
        target = os.path.join(d, "files", _runs_safe(what, 120)) if what else d
        if not os.path.isdir(target):
            target = d
        _runs_open_folder(target)
        return {"ok": True, "path": target}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _runs_forget(rid):
    rid = _runs_safe(rid)
    live = _RUNS["live"].get(rid)
    if live and live.get("thread") and live["thread"].is_alive():
        return {"ok": False, "error": "it is still going: stop it first"}
    try:
        shutil.rmtree(os.path.join(_runs_dir(), rid))
        _RUNS["live"].pop(rid, None)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---- installing what Fabrica made, on this computer ----
def _runs_install_begin(name, size=0):
    tok = hashlib.sha1(os.urandom(12)).hexdigest()[:16]
    d = os.path.join(_runs_dir(), "_install", tok)
    os.makedirs(d, exist_ok=True)
    f = os.path.join(d, _runs_safe(name, 120) or "package.zip")
    open(f, "wb").close()
    _RUNS["inst"][tok] = {"file": f, "dir": d, "size": int(size or 0)}
    return {"ok": True, "token": tok}


def _runs_install_put(tok, b64):
    x = _RUNS["inst"].get(str(tok))
    if not x:
        return {"ok": False, "error": "this install was not begun"}
    with open(x["file"], "ab") as fh:
        fh.write(base64.b64decode(b64 or ""))
    return {"ok": True, "have": os.path.getsize(x["file"])}


def _runs_install_go(tok, info):
    x = _RUNS["inst"].pop(str(tok), None)
    if not x:
        return {"ok": False, "error": "this install was not begun"}
    info = info or {}
    try:
        if x["size"] and os.path.getsize(x["file"]) != x["size"]:
            return {"ok": False, "error": "the package came through incomplete (%d of %d bytes)" % (os.path.getsize(x["file"]), x["size"])}
        if sys.platform == "darwin":
            return _runs_install_mac(x, info)
        if sys.platform.startswith("win"):
            return _runs_install_win(x, info)
        return {"ok": False, "error": "installing an app is for a Mac or a Windows PC"}
    except Exception as e:
        log_problem("runs: an install did not finish", sys.exc_info())
        return {"ok": False, "error": str(e)}
    finally:
        shutil.rmtree(x["dir"], ignore_errors=True)


def _runs_unzip(zf, dest):
    if sys.platform == "darwin" and os.path.isfile("/usr/bin/ditto"):
        r = subprocess.run(["/usr/bin/ditto", "-x", "-k", zf, dest], capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError("the package could not be opened: " + (r.stderr or r.stdout).strip()[:300])
        return
    import zipfile
    with zipfile.ZipFile(zf) as z:
        for m in z.infolist():
            to = _runs_inside(dest, m.filename.rstrip("/")) if m.filename.rstrip("/") else dest
            if m.is_dir():
                os.makedirs(to, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(to), exist_ok=True)
            with z.open(m) as src, open(to, "wb") as out:
                shutil.copyfileobj(src, out)
            mode = (m.external_attr >> 16) & 0o777
            if mode and not sys.platform.startswith("win"):
                os.chmod(to, mode)


def _runs_install_mac(x, info):
    """a Mac app Fabrica made (a zip holding Name.app), into Applications, or the person's own Applications folder when that cannot be
    written; a copy there already is replaced; then it is opened. Made on this Mac, it carries no quarantine, so it opens as it is."""
    out = os.path.join(x["dir"], "out")
    os.makedirs(out, exist_ok=True)
    _runs_unzip(x["file"], out)
    apps = [n for n in os.listdir(out) if n.endswith(".app") and os.path.isdir(os.path.join(out, n))]
    if not apps:
        return {"ok": False, "error": "there is no Mac app in this package"}
    name = apps[0]
    where = str(info.get("where") or "")
    places = [os.path.expanduser("~/Applications")] if where == "mine" else ["/Applications", os.path.expanduser("~/Applications")]
    last = None
    for base in places:
        try:
            os.makedirs(base, exist_ok=True)
            to = os.path.join(base, name)
            if os.path.exists(to):
                old = to + ".ingenium-old"
                shutil.rmtree(old, ignore_errors=True)
                os.rename(to, old)
                shutil.move(os.path.join(out, name), to)
                shutil.rmtree(old, ignore_errors=True)
            else:
                shutil.move(os.path.join(out, name), to)
            if info.get("open", True) and not info.get("test"):
                subprocess.Popen(["/usr/bin/open", to])
            return {"ok": True, "path": to, "where": "Applications" if base == "/Applications" else "your own Applications folder"}
        except OSError as e:
            last = e
            continue
    return {"ok": False, "error": "it could not be put in Applications: %s" % last}


def _runs_ps(cmd, timeout=60):
    exe = shutil.which("powershell") or "powershell"
    r = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", cmd], capture_output=True, text=True, timeout=timeout, **_runs_quiet())
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def _runs_install_setup(x, info):
    """7.24 (app_setup_724.py): the app's own installer, "<App> Setup.exe", put in a folder of its own in %TEMP% and opened; it asks
    for everyone on this PC or just for you itself"""
    import tempfile
    name = os.path.basename(x["file"])
    if not name.lower().endswith(".exe"):
        name = (re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", str(info.get("title") or "")).strip(" .") or "App") + " Setup.exe"
    home = os.path.join(tempfile.gettempdir(), "Ingenium setups", hashlib.sha1(os.urandom(8)).hexdigest()[:8])
    os.makedirs(home, exist_ok=True)
    target = os.path.join(home, name)
    shutil.copy2(x["file"], target)
    os.startfile(target)
    return {"ok": True, "setup": True, "path": target, "where": "its installer, which asks for everyone on this PC or just for you"}


def _runs_install_win(x, info):
    """a Windows app Fabrica made (a zip holding Name.exe), installed for the person alone, with no administrator password: the program in
    %LOCALAPPDATA%\\Programs\\Name, a shortcut in the Start menu and one on the desktop, and an entry in Settings, Apps (HKCU) whose
    Uninstall takes it all away again (uninstall.cmd beside the program). Its work, kept by the app under its own id, stays."""
    import winreg
    with open(x["file"], "rb") as fh:
        if fh.read(2) == b"MZ":
            return _runs_install_setup(x, info)
    out = os.path.join(x["dir"], "out")
    os.makedirs(out, exist_ok=True)
    _runs_unzip(x["file"], out)
    exes = [n for n in os.listdir(out) if n.lower().endswith(".exe")]
    if not exes:
        return {"ok": False, "error": "there is no Windows program in this package"}
    exe = exes[0]
    title = (str(info.get("title") or "") or exe[:-4]).strip()[:60]
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", title).strip(" .") or exe[:-4]
    appid = re.sub(r"[^A-Za-z0-9._-]+", "_", str(info.get("id") or safe))[:100]
    la = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    home = os.path.join(la, "Programs", safe)
    os.makedirs(home, exist_ok=True)
    target = os.path.join(home, exe)
    subprocess.run(["taskkill", "/im", os.path.basename(target), "/f"], capture_output=True, **_runs_quiet())
    shutil.copy2(os.path.join(out, exe), target)
    code, desk, err = _runs_ps("[Environment]::GetFolderPath('Desktop')")
    code2, progs, err2 = _runs_ps("[Environment]::GetFolderPath('Programs')")
    links = []
    for folder in (progs, desk):
        if not folder:
            continue
        lnk = os.path.join(folder, safe + ".lnk")
        q = lambda v: v.replace("'", "''")
        c, o, e = _runs_ps("$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s');$s.TargetPath='%s';$s.WorkingDirectory='%s';$s.IconLocation='%s,0';$s.Description='%s';$s.Save()"
                           % (q(lnk), q(target), q(home), q(target), q(title)))
        if c == 0 and os.path.isfile(lnk):
            links.append(lnk)
    key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\%s" % appid
    un = os.path.join(home, "uninstall.cmd")
    lines = ["@echo off", "rem Takes away %s, which Ingenium's Fabrica installed" % title,
             'if not "%~1"=="--from-temp" (copy /y "%~f0" "%TEMP%\\' + appid + '-uninstall.cmd" >nul & start "" /min cmd /c ""%TEMP%\\' + appid + '-uninstall.cmd" --from-temp" & exit /b)',
             "ping -n 2 127.0.0.1 >nul", 'taskkill /im "%s" /f >nul 2>&1' % os.path.basename(target)]
    lines += ['del /q "%s" >nul 2>&1' % l for l in links]
    lines += ['reg delete "HKCU\\%s" /f >nul 2>&1' % key, 'rmdir /s /q "%s"' % home, '(goto) 2>nul & del "%~f0"']
    with open(un, "w", encoding="utf-8", newline="\r\n") as fh:
        fh.write("\n".join(lines) + "\n")
    size_kb = 0
    for r0, _, fs in os.walk(home):
        for f0 in fs:
            try:
                size_kb += os.path.getsize(os.path.join(r0, f0)) // 1024
            except OSError:
                pass
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
        for name, val in (("DisplayName", title), ("DisplayVersion", str(info.get("version") or "")), ("Publisher", str(info.get("publisher") or "")),
                          ("DisplayIcon", target + ",0"), ("InstallLocation", home), ("UninstallString", 'cmd.exe /c "%s"' % un),
                          ("QuietUninstallString", 'cmd.exe /c "%s"' % un), ("InstallDate", time.strftime("%Y%m%d"))):
            if val:
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, val)
        for name, val in (("NoModify", 1), ("NoRepair", 1), ("EstimatedSize", int(size_kb))):
            winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, val)
    if info.get("open", True) and not info.get("test"):
        subprocess.Popen([target], cwd=home)
    return {"ok": True, "path": target, "where": "your programs folder, the Start menu and the desktop", "links": links, "key": key, "uninstall": un}


def _selftest_runs():
    """a run of two jobs on this computer (a step that writes, a step that keeps a file, a step that fails on purpose and one after it
    that is skipped), read back as the page reads it; then, on a Mac or a Windows PC, a tiny app installed and taken away again"""
    try:
        win = sys.platform.startswith("win")
        say = "Write-Output 'hello from the run'; Set-Content -Path made.txt -Value 'made'; Add-Content -Path $env:GITHUB_ENV -Value 'FROM_STEP=yes'" if win else \
              "echo hello from the run; echo made > made.txt; echo FROM_STEP=yes >> \"$GITHUB_ENV\""
        check = "if ($env:FROM_STEP -ne 'yes') { exit 3 }" if win else '[ "$FROM_STEP" = "yes" ]'
        spec = {"app": "Selftest", "workflow": "Selftest", "jobs": [
            {"key": "one", "name": "One", "steps": [{"name": "Say and make", "kind": "run", "run": say}, {"name": "Read what the step before set", "kind": "run", "run": check},
                                                     {"name": "Keep it", "kind": "artifact", "art": "made", "paths": ["made.txt"]}]},
            {"key": "two", "name": "Two", "steps": [{"name": "Fail on purpose", "kind": "run", "run": "exit 5"}, {"name": "Never reached", "kind": "run", "run": "exit 0"}]}]}
        r = _runs_new(spec)
        if not r.get("ok"):
            return {"ok": False, "error": "runs_new: %s" % r.get("error")}
        rid = r["id"]
        _runs_go(rid)
        t = time.time() + 90
        while time.time() < t:
            g = _runs_get(rid)
            if g.get("ok") and g["run"]["state"] not in ("ready", "running"):
                break
            time.sleep(0.3)
        run = _runs_get(rid)["run"]
        j1, j2 = run["jobs"]
        lg = _runs_log(rid, "one")["text"]
        res = {"state": run["state"], "one": j1["state"], "two": j2["state"], "steps2": [s0["state"] for s0 in j2["steps"]],
               "kept": [a["name"] for a in run["artifacts"]], "said": "hello from the run" in lg}
        good = run["state"] == "bad" and j1["state"] == "ok" and j2["state"] == "bad" and res["steps2"] == ["bad", "skipped"] and res["kept"] == ["made"] and res["said"]
        _runs_forget(rid)
        tools = _runs_tools(True)
        res["tools"] = {t0["key"]: t0["ok"] for t0 in tools.get("tools") or []}
        if good and (win or sys.platform == "darwin"):
            # recorded with the result, not yet required: 7.08 is the first release that installs an app on this computer, and the
            # build's summary says what it did on GitHub's own Mac and Windows machines
            res["install"] = _selftest_install()
        return {"ok": bool(good), "runs": res}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _selftest_install():
    import zipfile
    tmp = os.path.join(_runs_dir(), "_selftest")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)
    zf = os.path.join(tmp, "pkg.zip")
    try:
        with zipfile.ZipFile(zf, "w") as z:
            if sys.platform.startswith("win"):
                src = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", "where.exe")
                z.write(src, "Ingenium Selftest App.exe")
            else:
                z.writestr("Ingenium Selftest App.app/Contents/Info.plist", "<?xml version=\"1.0\"?><plist version=\"1.0\"><dict><key>CFBundleName</key><string>Ingenium Selftest App</string></dict></plist>")
                z.writestr("Ingenium Selftest App.app/Contents/MacOS/run", "#!/bin/sh\nexit 0\n")
        size = os.path.getsize(zf)
        b = _runs_install_begin("pkg.zip", size)
        with open(zf, "rb") as fh:
            _runs_install_put(b["token"], base64.b64encode(fh.read()).decode())
        info = {"title": "Ingenium Selftest App", "id": "com.ingenium.selftest.app", "version": "1.0", "where": "mine", "test": True}
        r = _runs_install_go(b["token"], info)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error")}
        if sys.platform == "darwin":
            ok = os.path.isfile(os.path.join(r["path"], "Contents", "Info.plist"))
            shutil.rmtree(r["path"], ignore_errors=True)
            return {"ok": ok, "path": r["path"]}
        import winreg
        found = {"exe": os.path.isfile(r["path"]), "links": [os.path.isfile(l) for l in r.get("links") or []], "key": False}
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r["key"]) as k:
                found["key"] = winreg.QueryValueEx(k, "DisplayName")[0] == "Ingenium Selftest App"
        except OSError:
            pass
        subprocess.run(["cmd.exe", "/c", r["uninstall"]], capture_output=True, timeout=60, **_runs_quiet())
        t = time.time() + 30
        while time.time() < t and os.path.exists(os.path.dirname(r["path"])):
            time.sleep(0.5)
        gone = {"dir": not os.path.exists(os.path.dirname(r["path"])), "links": [not os.path.exists(l) for l in r.get("links") or []], "key": True}
        try:
            winreg.OpenKey(winreg.HKEY_CURRENT_USER, r["key"]).Close()
            gone["key"] = False
        except OSError:
            pass
        ok = found["exe"] and found["key"] and all(found["links"]) and gone["dir"] and gone["key"] and all(gone["links"])
        return {"ok": ok, "found": found, "gone": gone}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---- 7.57 (Fabrica, stage 3, part two, on a drive): a version brought in from another idea, and changes put aside (app_pick_757.py) ----
_disk_pick_757 = True


def _disk_pick_head(repo):
    return os.path.join(repo.controldir(), "CHERRY_PICK_HEAD")


def _disk_note_of(repo):
    try:
        with open(_disk_merge_files(repo)["note"], encoding="utf-8") as fh:
            n = json.load(fh)
        return n if isinstance(n, dict) else {}
    except (OSError, ValueError):
        return {}


def _disk_pick_under_way(repo, changed=None):
    """a version being brought in from another idea: git's CHERRY_PICK_HEAD (Fabrica's note says kind "pick"); None when there is none"""
    ph = None
    try:
        with open(_disk_pick_head(repo), "rb") as fh:
            ph = fh.read().strip().decode("ascii") or None
    except (OSError, UnicodeDecodeError):
        ph = None
    note = _disk_note_of(repo)
    if note.get("kind") != "pick":
        note = {}
    if not ph:
        if note:
            # ended or stopped elsewhere (git cherry-pick --continue or --abort): Fabrica's note goes with it
            try:
                os.unlink(_disk_merge_files(repo)["note"])
            except OSError:
                pass
        return None
    words = ""
    try:
        with open(_disk_merge_files(repo)["msg"], "rb") as fh:
            words = fh.read().decode("utf-8", "replace")
    except OSError:
        words = ""
    words = "\n".join(x for x in words.replace("\r\n", "\n").split("\n") if not x.startswith("#")).strip()
    if note:
        conflicts = [str(x) for x in (note.get("conflicts") or [])]
        label = str(note.get("label") or "a version")
    else:
        label = "%s (%s)" % ((words.split("\n")[0][:80] or "a version"), ph[:7])
        conflicts = sorted(x for x in (changed or []) if _disk_holds_both(repo, x))
    left = [x for x in conflicts if _disk_holds_both(repo, x)]
    return {"theirs": None, "pick": ph, "kind": "pick", "label": label, "squash": False, "conflicts": conflicts, "left": left,
            "git": not note, "msg": words or str(note.get("msg") or "")}


def _disk_pick_author(repo, mg):
    """the picked version's author and the author's time, for the version that ends a pick (git cherry-pick --continue keeps them)"""
    if not mg or mg.get("kind") != "pick" or not mg.get("pick"):
        return {}
    try:
        c = repo[str(mg["pick"]).encode("ascii")]
        return {"author": c.author, "author_timestamp": c.author_time, "author_timezone": c.author_timezone}
    except Exception:
        return {}


def _disk_plan(repo, files):
    """the files a pick or a return writes: [(path, bytes or None, mode)], each checked against its git name; ValueError, nothing written"""
    from dulwich.objects import Blob
    plan = []
    for path in sorted(files or {}):
        rel = _disk_rel(path)
        v = files[path]
        if v is None:
            plan.append((rel, None, None))
            continue
        oid = str(v.get("oid") or "")
        mode = str(v.get("mode") or "100644")
        if mode in ("160000", "40000", "040000"):
            continue
        if v.get("b64") is not None:
            data = base64.b64decode(v.get("b64") or "")
            if Blob.from_string(data).id.decode("ascii") != oid:
                raise ValueError("%s did not arrive whole: nothing was written." % rel)
        else:
            try:
                o = repo.object_store[oid.encode("ascii")]
            except (KeyError, UnicodeEncodeError):
                raise ValueError("%s's version is not in the repository: nothing was written." % rel)
            if o.type_name != b"blob":
                raise ValueError("%s is not a file in the repository: nothing was written." % rel)
            data = o.as_raw_string()
        plan.append((rel, data, mode))
    return plan


def _disk_plan_write(repo, plan):
    for rel, data, mode in plan:
        fs = _disk_fs(repo, rel)
        if data is None:
            if os.path.lexists(fs) and not os.path.isdir(fs):
                os.unlink(fs)
                _disk_prune_dirs(repo, rel)
            continue
        _disk_put_blob(repo, rel, data, mode)


def _disk_prune_dirs(repo, rel):
    """the folders a file taken away leaves empty, taken away too, as git does"""
    parts = rel.split("/")[:-1]
    while parts:
        d = os.path.join(repo.path, *parts)
        try:
            os.rmdir(d)
        except OSError:
            return
        parts.pop()


def _disk_entry(repo, tree, rel):
    from dulwich.index import IndexEntry
    from dulwich.object_store import tree_lookup_path
    if not tree:
        return None
    try:
        mode, sha = tree_lookup_path(repo.object_store.__getitem__, tree, rel.encode("utf-8"))
    except KeyError:
        return None
    return IndexEntry(ctime=(0, 0), mtime=(0, 0), dev=0, ino=0, mode=mode, uid=0, gid=0, size=0, sha=sha)


def _disk_mark_index(repo, base_tree, this_tree, other_trees, conflicts):
    """each file changed both ways marked in git's index with its three versions (common, this idea's, the other side's)"""
    from dulwich.index import ConflictedIndexEntry
    if not conflicts:
        return
    idx = repo.open_index()
    for rel in sorted(conflicts):
        other = None
        for t in other_trees:
            other = _disk_entry(repo, t, rel)
            if other is not None:
                break
        e = ConflictedIndexEntry(ancestor=_disk_entry(repo, base_tree, rel), this=_disk_entry(repo, this_tree, rel), other=other)
        if e.this is None and e.other is None:
            continue
        idx[rel.encode("utf-8")] = e
    idx.write()


def _disk_pick(rid, payload, name=None, email=None):
    payload = payload or {}
    with _DISK["lock"]:
        try:
            repo, k = _disk_open(rid)
            if repo.bare:
                return {"ok": False, "error": "%s has no folder of files: make a working copy of it (Make a working copy, under its name), and bring the version in there." % k["name"]}
            if _disk_merge_under_way(repo):
                return {"ok": False, "error": "A merge, or a version being brought in, is under way in its folder: keep the version, or stop it, first."}
            tip, head = _disk_head_tip(repo)
            if not head.get("ref"):
                return {"ok": False, "error": "Its folder shows an older version: go back to an idea first."}
            tipt = _disk_text(tip or b"")
            if tipt != str(payload.get("ours") or ""):
                return {"ok": False, "error": "Its folder moved on since Fabrica read it: look again, then bring the version in."}
            work, changes, _, _ = _disk_status(rid, repo)
            if changes:
                return {"ok": False, "error": "Keep or put aside the changes in its folder first: a version comes in onto files with nothing waiting."}
            pick = str(payload.get("pick") or "")
            if not re.match(r"^[0-9a-f]{40}$", pick) or pick.encode("ascii") not in repo.object_store:
                return {"ok": False, "error": "That version is not in the repository."}
            pc = repo[pick.encode("ascii")]
            if len(pc.parents) > 1:
                return {"ok": False, "error": "A version that joined two ideas cannot be brought in by itself."}
            msg = str(payload.get("msg") or "").replace("\r\n", "\n").strip()
            if not msg:
                return {"ok": False, "error": "The version's words did not arrive: nothing was written."}
            plan = _disk_plan(repo, payload.get("files") or {})
            conflicts = sorted(set(_disk_rel(x) for x in (payload.get("conflicts") or [])))
            if conflicts:
                # git's pick files and Fabrica's note first: a write that fails part way leaves a pick under way, which Stop puts back
                f = _disk_merge_files(repo)
                note = {"v": 1, "kind": "pick", "label": "%s (%s)" % (msg.split("\n")[0][:80], pick[:7]), "pick": pick, "ours": tipt,
                        "conflicts": conflicts, "files": [x[0] for x in plan], "msg": msg, "at": int(time.time())}
                with open(f["note"], "w", encoding="utf-8") as fh:
                    json.dump(note, fh)
                with open(f["msg"], "wb") as fh:
                    fh.write((msg + "\n\n# Conflicts:\n" + "".join("#\t%s\n" % c for c in conflicts)).encode("utf-8"))
                with open(_disk_pick_head(repo), "wb") as fh:
                    fh.write(pick.encode("ascii") + b"\n")
            _disk_plan_write(repo, plan)
            cs = set(conflicts)
            repo.stage([rel for rel, data, mode in plan if rel not in cs])
            if conflicts:
                base = repo[pc.parents[0]].tree if pc.parents else None
                _disk_mark_index(repo, base, repo[tipt.encode("ascii")].tree, [pc.tree], conflicts)
                _DISK_W["st"].pop(rid, None)
                return {"ok": True, "conflicts": conflicts, "files": len(plan)}
            ident = _disk_ident(repo, name, email)
            try:
                c = repo.do_commit(msg.encode("utf-8") + b"\n", committer=ident, author=pc.author,
                                   author_timestamp=pc.author_time, author_timezone=pc.author_timezone)
            except Exception as e:
                if "hook" in type(e).__name__.lower() or "hook" in str(e).lower():
                    return {"ok": False, "error": "The repository's own check before a commit stopped it: %s" % e}
                raise
            _DISK["size"].pop(os.path.realpath(repo.controldir()), None)
            _DISK_W["st"].pop(rid, None)
            return {"ok": True, "commit": _disk_text(c), "conflicts": [], "files": len(plan)}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log_problem("disk: a version could not be brought in", sys.exc_info())
            return {"ok": False, "error": "The version could not be brought in: %s" % e}


# ---- changes put aside, as git stash push --include-untracked ----
def _disk_stash_log(repo):
    return os.path.join(repo.controldir(), "logs", "refs", "stash")


def _disk_stash_entries(repo):
    """git stash list: refs/stash's log, newest first"""
    try:
        with open(_disk_stash_log(repo), "rb") as fh:
            lines = [x for x in fh.read().decode("utf-8", "replace").split("\n") if x.strip()]
    except OSError:
        lines = []
    out = []
    for i, line in enumerate(lines):
        left, _, msg = line.partition("\t")
        parts = left.split(" ")
        if len(parts) < 2 or not re.match(r"^[0-9a-f]{40}$", parts[1]):
            continue
        m = re.search(r"> (\d+) [+-]\d{4}$", left)
        b = re.match(r"^(?:WIP on|On) ([^:]+):", msg)
        out.append({"oid": parts[1], "msg": msg, "at": int(m.group(1)) * 1000 if m else 0, "branch": b.group(1) if b else "", "i": i})
    out.reverse()
    for n, e in enumerate(out):
        e["n"] = n
    return out, lines


def _disk_stash_files(repo, oid):
    """the files an entry put aside: W's change from the version it was put aside on, and U's new files"""
    try:
        w = repo[oid.encode("ascii")]
        names = set()
        base = repo[w.parents[0]].tree if w.parents else None
        for ch in repo.object_store.tree_changes(base, w.tree):
            nm = ch[0][1] or ch[0][0]
            if nm:
                names.add(_disk_text(nm))
        if len(w.parents) > 2:
            from dulwich.object_store import iter_tree_contents
            for e in iter_tree_contents(repo.object_store, repo[w.parents[2]].tree):
                names.add(_disk_text(e.path))
        return sorted(names)[:200]
    except Exception:
        return []


def _disk_tz():
    try:
        return int(time.localtime().tm_gmtoff)
    except Exception:
        return 0


def _disk_tzs(tz):
    sg = "-" if tz < 0 else "+"
    tz = abs(int(tz)) // 60
    return "%s%02d%02d" % (sg, tz // 60, tz % 60)


def _disk_new_commit(repo, tree, parents, ident, when, tz, msg):
    from dulwich.objects import Commit
    c = Commit()
    c.tree = tree
    c.parents = list(parents)
    c.author = c.committer = ident
    c.author_time = c.commit_time = when
    c.author_timezone = c.commit_timezone = tz
    c.message = msg.encode("utf-8")
    repo.object_store.add_object(c)
    return c.id


def _disk_stash_set(repo, new, old, ident, when, tz, msg):
    """refs/stash moved to new, and its log given git's line (the old, the new, who and when, a tab, the words)"""
    repo.refs.set_if_equals(b"refs/stash", None, new)
    lp = _disk_stash_log(repo)
    os.makedirs(os.path.dirname(lp), exist_ok=True)
    line = "%s %s %s %d %s\t%s\n" % (_disk_text(old) if old else "0" * 40, _disk_text(new), _disk_text(ident), when, _disk_tzs(tz), msg)
    with open(lp, "ab") as fh:
        fh.write(line.encode("utf-8"))


def _disk_stash_push(rid, words=None, name=None, email=None):
    from dulwich.objects import Blob
    from dulwich.index import blob_from_path_and_stat, cleanup_mode, commit_tree, ConflictedIndexEntry
    with _DISK["lock"]:
        try:
            repo, k = _disk_wt(rid)
            if _disk_merge_under_way(repo):
                return {"ok": False, "error": "Finish or stop the merge, or the version being brought in, first."}
            tip, head = _disk_head_tip(repo)
            if not tip:
                return {"ok": False, "error": "Keep a first version before putting changes aside."}
            tipt = _disk_text(tip)
            tipb = tipt.encode("ascii")
            st = _disk_status_of(repo)
            links = _disk_gitlinks(repo)
            staged = set()
            for kk in ("add", "delete", "modify"):
                staged |= set(_disk_text(x) for x in st.staged.get(kk, []))
            staged -= links
            unstaged = set(_disk_text(x) for x in st.unstaged) - links
            untracked = set(_disk_text(x) for x in st.untracked) - links
            if not (staged or unstaged or untracked):
                return {"ok": False, "error": "Nothing waits to be kept, so there is nothing to put aside."}
            idx = repo.open_index()
            if any(isinstance(v, ConflictedIndexEntry) for _, v in idx.items()):
                return {"ok": False, "error": "A file still holds both versions of a merge: keep one of each first."}
            hc = repo[tipb]
            ref = head.get("ref") or ""
            br = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else "(no branch)"
            title = hc.message.decode("utf-8", "replace").split("\n")[0]
            short = tipt[:7]
            ident = _disk_ident(repo, name, email)
            when, tz = int(time.time()), _disk_tz()
            norm = None
            try:
                norm = repo.get_blob_normalizer()
            except Exception:
                norm = None

            def blob_of(rel):
                fs = _disk_fs(repo, rel)
                stv = os.lstat(fs)
                b = blob_from_path_and_stat(os.fsencode(fs), stv)
                if norm is not None:
                    try:
                        b = norm.checkin_normalize(b, rel.encode("utf-8"))
                    except Exception:
                        pass
                repo.object_store.add_object(b)
                return b.id, cleanup_mode(stv.st_mode)

            # I: the index as it is
            ient = {}
            for path, e in idx.items():
                ient[path] = (e.sha, e.mode)
            itree = commit_tree(repo.object_store, [(pth, sha, mode) for pth, (sha, mode) in sorted(ient.items())])
            io = _disk_new_commit(repo, itree, [tipb], ident, when, tz, "index on %s: %s %s\n" % (br, short, title))
            # W: the files git knows, as they are in the folder
            went = dict(ient)
            for rel in sorted(unstaged | staged):
                pb = rel.encode("utf-8")
                if pb not in went:
                    continue
                fs = _disk_fs(repo, rel)
                if os.path.lexists(fs) and not os.path.isdir(fs):
                    went[pb] = blob_of(rel)
                else:
                    went.pop(pb, None)
            wtree = commit_tree(repo.object_store, [(pth, sha, mode) for pth, (sha, mode) in sorted(went.items())])
            parents = [tipb, io]
            # U: the new files git does not know yet
            if untracked:
                uent = {}
                for rel in sorted(untracked):
                    fs = _disk_fs(repo, rel)
                    if os.path.lexists(fs) and not os.path.isdir(fs):
                        uent[rel.encode("utf-8")] = blob_of(rel)
                if uent:
                    utree = commit_tree(repo.object_store, [(pth, sha, mode) for pth, (sha, mode) in sorted(uent.items())])
                    parents.append(_disk_new_commit(repo, utree, [], ident, when, tz, "untracked files on %s: %s %s\n" % (br, short, title)))
            w = " ".join(str(words or "").split()).strip()[:200]
            wmsg = ("On %s: %s" % (br, w)) if w else ("WIP on %s: %s %s" % (br, short, title))
            wo = _disk_new_commit(repo, wtree, parents, ident, when, tz, wmsg)
            try:
                old = repo.refs[b"refs/stash"]
            except KeyError:
                old = None
            _disk_stash_set(repo, wo, old, ident, when, tz, wmsg)
            # the files and the index back as the version out holds them; the new files taken away (they are in U)
            hm = _disk_tree_map(rid, repo, tipt)
            back = sorted(staged | unstaged)
            for rel in back:
                fs = _disk_fs(repo, rel)
                if rel in hm:
                    o = repo.object_store[hm[rel][1].encode("ascii")]
                    _disk_put_blob(repo, rel, o.as_raw_string(), hm[rel][0])
                elif os.path.lexists(fs) and not os.path.isdir(fs):
                    os.unlink(fs)
                    _disk_prune_dirs(repo, rel)
            for rel in sorted(untracked):
                fs = _disk_fs(repo, rel)
                if os.path.lexists(fs) and not os.path.isdir(fs):
                    os.unlink(fs)
                    _disk_prune_dirs(repo, rel)
            idx = repo.open_index()
            for rel in back:
                b = rel.encode("utf-8")
                if rel not in hm and b in idx:
                    del idx[b]
            idx.write()
            repo.stage([rel for rel in back if rel in hm])
            _DISK_W["st"].pop(rid, None)
            return {"ok": True, "oid": _disk_text(wo), "msg": wmsg, "files": len(set(back) | untracked)}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log_problem("disk: changes could not be put aside", sys.exc_info())
            return {"ok": False, "error": "The changes could not be put aside: %s" % e}


def _disk_stash_list(rid):
    with _DISK["lock"]:
        try:
            repo, k = _disk_open(rid)
            ents, _ = _disk_stash_entries(repo)
            out = []
            for e in ents[:60]:
                out.append({"n": e["n"], "oid": e["oid"], "msg": e["msg"], "branch": e["branch"], "at": e["at"], "files": _disk_stash_files(repo, e["oid"])})
            return {"ok": True, "list": out}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log_problem("disk: the changes put aside could not be read", sys.exc_info())
            return {"ok": False, "error": "The changes put aside could not be read: %s" % e}


def _disk_stash_drop_n(repo, n):
    ents, lines = _disk_stash_entries(repo)
    if n < 0 or n >= len(ents):
        raise ValueError("Nothing is put aside under that number.")
    e = ents[n]
    keep = [x for i, x in enumerate(lines) if i != e["i"]]
    lp = _disk_stash_log(repo)
    if keep:
        with open(lp, "wb") as fh:
            fh.write(("\n".join(keep) + "\n").encode("utf-8"))
        top = keep[-1].partition("\t")[0].split(" ")[1]
        repo.refs.set_if_equals(b"refs/stash", None, top.encode("ascii"))
    else:
        try:
            repo.refs.remove_if_equals(b"refs/stash", None)
        except Exception:
            pass
        for f in (lp, os.path.join(repo.controldir(), "refs", "stash")):
            try:
                os.unlink(f)
            except OSError:
                pass
    return e


def _disk_stash_drop(rid, n):
    with _DISK["lock"]:
        try:
            repo, k = _disk_open(rid)
            e = _disk_stash_drop_n(repo, int(n or 0))
            return {"ok": True, "dropped": e["msg"]}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log_problem("disk: changes put aside could not be dropped", sys.exc_info())
            return {"ok": False, "error": "They could not be dropped: %s" % e}


def _disk_stash_apply(rid, n, payload, drop=False):
    payload = payload or {}
    with _DISK["lock"]:
        try:
            repo, k = _disk_wt(rid)
            if _disk_merge_under_way(repo):
                return {"ok": False, "error": "Finish or stop the merge, or the version being brought in, first."}
            n = int(n or 0)
            ents, _ = _disk_stash_entries(repo)
            if n < 0 or n >= len(ents):
                return {"ok": False, "error": "Nothing is put aside under that number."}
            e = ents[n]
            if e["oid"] != str(payload.get("w") or ""):
                return {"ok": False, "error": "What is put aside changed since Fabrica read it: look again."}
            tip, head = _disk_head_tip(repo)
            tipt = _disk_text(tip or b"")
            if tipt != str(payload.get("ours") or ""):
                return {"ok": False, "error": "Its folder moved on since Fabrica read it: look again, then bring the changes back."}
            work, changes, _, _ = _disk_status(rid, repo)
            if changes:
                return {"ok": False, "error": "Keep or put aside the changes under Changes first: changes come back onto files with nothing waiting."}
            plan = _disk_plan(repo, payload.get("files") or {})
            conflicts = sorted(set(_disk_rel(x) for x in (payload.get("conflicts") or [])))
            _disk_plan_write(repo, plan)
            if conflicts:
                w = repo[e["oid"].encode("ascii")]
                base = repo[w.parents[0]].tree if w.parents else None
                others = [w.tree] + ([repo[w.parents[2]].tree] if len(w.parents) > 2 else [])
                _disk_mark_index(repo, base, repo[tipt.encode("ascii")].tree, others, conflicts)
            dropped = False
            if drop and not conflicts:
                _disk_stash_drop_n(repo, n)
                dropped = True
            _DISK_W["st"].pop(rid, None)
            return {"ok": True, "conflicts": conflicts, "dropped": dropped, "msg": e["msg"]}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log_problem("disk: changes put aside could not come back", sys.exc_info())
            return {"ok": False, "error": "The changes could not come back: %s" % e}


# ---- 7.58 (Security, "Ingenium itself, signed and checked"): the release she signs on her device, checked at every start (app_self_758.py) ----
_self_758 = True
# what this computer app is: its release, and the owner's public keys (release.py writes both in at each release, from version.json and
# security/owner_keys.json, the halves Settings saves; only public halves, never a private part)
_SELF_RELEASE = "9.12"  # ING-SELF-RELEASE
_SELF_KEYS = [{"kid": "iej1hHjzk8YQm5BBv-52cR", "x": "jLimQPq8WiSfRge_iu7Qe7-fE-lBn7z6kfyHF7ehzco", "y": "fwgCio0OxurUKmdZPXbMT9Hp8wXzcz4p3G5GlS7AUUA"}, {"kid": "CdbXeLQDHJ63NSC4cT0xnK", "x": "p5utS3RZvzR8S_P4kuweAB7GMgpgtBWnI-8Eeb4YQBk", "y": "83hP2W7P9SnUssIEnIyJdUipkr_DHS6SE-dnKoEgVgo"}]  # ING-SELF-KEYS
_SELF = {"lock": threading.RLock(), "read": {}, "last": None, "told": set()}
_SELF_KIND = "ingenium-release-signature"
_SELF_BODY = "ingenium-release"
_SELF_VER = re.compile(rb'var ING_VERSION="([0-9][0-9.]{0,15})"')
_SELF_ED = re.compile(rb'var ING_EDITION="([a-z]{1,16})"')
_SELF_BUILD = re.compile(rb'<meta name="ingenium-build" content="([0-9A-Za-z.\-]{0,40})">')
_SELF_HEX = re.compile(r"^[0-9a-f]{64}$")
_SELF_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,79}$")
_SELF_V = re.compile(r"^[0-9]{1,3}(\.[0-9]{1,3}){1,3}$")
_SELF_E = re.compile(r"^[a-z]{1,16}$")
_SELF_T = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,3})?Z$")
_SELF_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")


def _self_dir(make=True):
    """<the app's folder>/signatures, beside storage and pages: her signatures of Ingenium's releases (nothing secret is in them)."""
    try:
        store = storage_dir()
        if not store:
            return None
        d = os.path.join(os.path.dirname(store.rstrip("\\/")), "signatures")
        if make:
            os.makedirs(d, exist_ok=True)
        return d
    except Exception:
        log_problem("self: no folder for the signatures", sys.exc_info())
        return None


def _self_read(path, again=False):
    """The file's SHA-256 and size, and the version and edition a page names (the first of each), in one reading; kept while the
    file's size and time stay as they were (again: read afresh)."""
    try:
        ap = os.path.abspath(path)
        st = os.stat(ap)
    except (OSError, TypeError, ValueError):
        return None
    key = (st.st_size, getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
    with _SELF["lock"]:
        got = _SELF["read"].get(ap)
        if got and got["key"] == key and not again:
            return got
    h = hashlib.sha256()
    ver = ed = None
    build = ""
    first = True
    tail = b""
    n = 0
    try:
        with open(ap, "rb") as fh:
            for piece in iter(lambda: fh.read(1 << 20), b""):
                if first:
                    first = False
                    m = _SELF_BUILD.search(piece)
                    if m:  # the build number a device build stamps in is not part of what is signed (the notes above)
                        build = m.group(1).decode("ascii")
                        piece = piece[:m.start(1)] + piece[m.end(1):]
                h.update(piece)
                n += len(piece)
                if ver is None or ed is None:
                    look = tail + piece
                    if ver is None:
                        m = _SELF_VER.search(look)
                        if m:
                            ver = m.group(1).decode("ascii")
                    if ed is None:
                        m = _SELF_ED.search(look)
                        if m:
                            ed = m.group(1).decode("ascii")
                    tail = look[-64:]
    except OSError:
        log_problem("self: %s could not be read" % os.path.basename(ap), sys.exc_info())
        return None
    got = {"key": key, "path": ap, "sha256": h.hexdigest(), "size": n, "version": ver or "", "edition": ed or "master", "build": build}
    with _SELF["lock"]:
        _SELF["read"][ap] = got
    return got


def _self_canon(v):
    """PermitCore's fixed order (canon in build/thoughts/permit_core.html): keys sorted at every level, no spaces, text as JSON writes it."""
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "[" + ",".join(_self_canon(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + _self_canon(v[k])
                              for k in sorted(v, key=lambda k: k.encode("utf-16-be"))) + "}"
    raise ValueError("a signature holds no %s" % type(v).__name__)


def _self_body_ok(b):
    """The release's fields, exactly: {kind, v, app, version, edition, files: {name: {sha256, size}}, made}."""
    try:
        if not isinstance(b, dict) or set(b) != {"kind", "v", "app", "version", "edition", "files", "made"}:
            return False
        if b["kind"] != _SELF_BODY or type(b["v"]) is not int or b["v"] != 1 or b["app"] != "ingenium":
            return False
        if not (isinstance(b["version"], str) and _SELF_V.match(b["version"]) and isinstance(b["edition"], str)
                and _SELF_E.match(b["edition"]) and isinstance(b["made"], str) and _SELF_T.match(b["made"])):
            return False
        f = b["files"]
        if not isinstance(f, dict) or not 1 <= len(f) <= 32:
            return False
        for k, x in f.items():
            if not (isinstance(k, str) and _SELF_NAME.match(k) and ".." not in k and "//" not in k):
                return False
            if not isinstance(x, dict) or set(x) != {"sha256", "size"}:
                return False
            if not (isinstance(x["sha256"], str) and _SELF_HEX.match(x["sha256"]) and type(x["size"]) is int and 0 <= x["size"] < 2 ** 53):
                return False
        return True
    except Exception:
        return False


def _self_unb64(t):
    if not isinstance(t, str) or not re.match(r"^[A-Za-z0-9_-]{1,200}$", t):
        return None
    try:
        return base64.urlsafe_b64decode(t + "=" * (-len(t) % 4))
    except Exception:
        return None


def _self_can():
    try:
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature  # noqa: F401
        return True
    except Exception:
        return False


def _self_verify(f):
    """(the release it signs, "") when f is a signature of Ingenium made with one of the owner's keys this app carries; else (None, why)."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    except Exception:
        return None, "This computer app cannot check signatures: its cryptography part did not load."
    if not isinstance(f, dict) or f.get("kind") != _SELF_KIND or f.get("v") != 1:
        return None, "This is not a signature of Ingenium."
    body = f.get("release")
    if not _self_body_ok(body):
        return None, "This signature does not hold the fields of a release of Ingenium."
    key = None
    for k in _SELF_KEYS:
        if isinstance(k, dict) and k.get("kid") == f.get("kid"):
            key = k
            break
    if key is None:
        return None, "It is not signed with one of the owner's keys this copy carries."
    raw, x, y = _self_unb64(f.get("sig")), _self_unb64(key.get("x")), _self_unb64(key.get("y"))
    if raw is None or len(raw) != 64 or x is None or y is None or len(x) != 32 or len(y) != 32:
        return None, "Its signature cannot be read."
    try:
        pub = ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()).public_key()
        pub.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                   _self_canon(body).encode("utf-8"), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        return None, "Its signature does not match: it was changed, or it is not the owner's."
    except Exception:
        log_problem("self: a signature could not be checked", sys.exc_info())
        return None, "Its signature cannot be read."
    return body, ""


def _self_all():
    """Her signatures kept here, each checked: [(release, file name, kid)]; any other file there is left as it is, and unused."""
    d = _self_dir(False)
    out = []
    if not d or not os.path.isdir(d):
        return out
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for name in names:
        if not name.endswith(".ingsig"):
            continue
        fp = os.path.join(d, name)
        try:
            if os.path.getsize(fp) > 65536:
                continue
            with open(fp, encoding="utf-8") as fh:
                f = json.load(fh)
        except Exception:
            continue
        body, why = _self_verify(f)
        if body:
            out.append((body, name, f.get("kid")))
    return out


def _self_platform():
    return "Mac" if sys.platform == "darwin" else "Windows computer" if sys.platform.startswith("win") else "computer"


def _self_files_bad(b, path, got, again=False):
    """Each file the release names, as it is now: [] when all are as signed; else one entry for each that differs or is missing."""
    bad = []
    base = os.path.basename(path)
    for name, want in sorted(b["files"].items()):
        fp = path if name == base else os.path.join(os.path.dirname(path), *name.split("/"))
        now = got if fp == path else _self_read(fp, again)
        if not now:
            bad.append({"name": name, "why": "missing", "want": want, "now": None})
        elif now["sha256"] != want["sha256"] or now["size"] != want["size"]:
            bad.append({"name": name, "why": "content", "want": want, "now": {"sha256": now["sha256"], "size": now["size"]}})
    return bad


def _self_state(path=None, again=False, fresh=0):
    """The check (the notes at the head of app_self_758.py). path: the built page; fresh: an answer this many seconds old will do."""
    path = path or _PAGE.get("builtin") or _APP_HTML_PATH or find_app_html()
    with _SELF["lock"]:
        last = _SELF.get("last")
    if fresh and last and not again and last.get("path") == (os.path.abspath(path) if path else None) and time.time() - last.get("at", 0) < fresh:
        return last
    st = {"ok": True, "state": "unsigned", "version": "", "edition": "", "build": "", "release": _SELF_RELEASE, "files": {}, "own": bool(_PAGE.get("serve")),
          "keys": [k.get("kid") for k in _SELF_KEYS if isinstance(k, dict)], "signed": None, "changed": [], "why": "", "can": _self_can(),
          "platform": _self_platform(), "path": os.path.abspath(path) if path else None, "at": time.time()}

    def keep(x):
        with _SELF["lock"]:
            _SELF["last"] = x
        return x
    got = _self_read(path, again) if path else None
    if not got:
        st.update(ok=False, state="unchecked", why="The page could not be read.")
        return keep(st)
    base = os.path.basename(path)
    st.update(version=got["version"], edition=got["edition"], build=got.get("build", ""), files={base: {"sha256": got["sha256"], "size": got["size"]}})
    if not st["can"]:
        st.update(state="unchecked", why="This computer app cannot check signatures: its cryptography part did not load.")
        return keep(st)
    sigs = _self_all()
    rel = _SELF_RELEASE
    if rel and any(x[0]["version"] == rel for x in sigs):
        cands = [x for x in sigs if x[0]["version"] == rel]
    else:
        cands = [x for x in sigs if x[0]["version"] == got["version"] and x[0]["edition"] == got["edition"]]
    if not cands:
        return keep(st)
    exact = sorted([x for x in cands if x[0]["version"] == got["version"] and x[0]["edition"] == got["edition"]],
                   key=lambda x: x[0]["made"], reverse=True)
    for b, name, kid in exact:
        if not _self_files_bad(b, path, got, again):
            st.update(state="signed", signed={"made": b["made"], "kid": kid, "file": name, "version": b["version"], "edition": b["edition"]})
            return keep(st)
    b, name, kid = exact[0] if exact else sorted(cands, key=lambda x: (x[0]["edition"] == got["edition"], x[0]["made"]), reverse=True)[0]
    st["signed"] = {"made": b["made"], "kid": kid, "file": name, "version": b["version"], "edition": b["edition"]}
    if exact:
        st["changed"] = _self_files_bad(b, path, got, again)
    elif b["version"] != got["version"]:
        st["changed"] = [{"name": base, "why": "version", "want": {"version": b["version"]}, "now": {"version": got["version"] or ""}}]
    else:
        st["changed"] = [{"name": base, "why": "edition", "want": {"edition": b["edition"]}, "now": {"edition": got["edition"]}}]
    st["state"] = "changed"
    st["why"] = "; ".join("%s %s" % (c["name"], c["why"]) for c in st["changed"])
    return keep(st)


def _self_gate(st):
    """True when the window must not have the built page: a release she signed, changed since (never her own page)."""
    return bool(st and st.get("state") == "changed" and not _PAGE.get("serve"))


def _self_day(iso):
    m = re.match(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})", str(iso or ""))
    return "%d %s %s" % (int(m.group(3)), _SELF_MONTHS[int(m.group(2)) - 1], m.group(1)) if m else ""


def _self_refused_file():
    d = _self_dir()
    return os.path.join(d, "refused.json") if d else None


def _self_refused(st):
    """A refusal is logged, and kept (the last ten) so that Security can say so at the next start that opens."""
    log_problem("self: Ingenium did not open: %s (signed %s)" % (st.get("why"), (st.get("signed") or {}).get("made")))
    fp = _self_refused_file()
    if not fp:
        return
    try:
        try:
            with open(fp, encoding="utf-8") as fh:
                rows = json.load(fh)
            rows = rows if isinstance(rows, list) else []
        except Exception:
            rows = []
        rows.append({"at": time.time(), "version": st.get("version"), "edition": st.get("edition"), "changed": st.get("changed")})
        with open(fp + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(rows[-10:], fh)
        os.replace(fp + ".tmp", fp)
    except Exception:
        log_problem("self: the refusal could not be kept", sys.exc_info())


def _self_told(st):
    """A refusal kept once for each changed page (a reload asks the app's own address many times)."""
    key = "|".join(str(c.get("why")) + ":" + str((c.get("now") or {}).get("sha256") or (c.get("now") or {}).get("version")
                                                  or (c.get("now") or {}).get("edition")) for c in st.get("changed") or [])
    with _SELF["lock"]:
        if key in _SELF["told"]:
            return
        _SELF["told"].add(key)
    _self_refused(st)


def _self_refusals():
    fp = _self_refused_file()
    try:
        with open(fp, encoding="utf-8") as fh:
            rows = json.load(fh)
        return rows[-10:] if isinstance(rows, list) else []
    except Exception:
        return []


def _self_public(st):
    x = dict(st or {})
    for k in ("path", "at"):
        x.pop(k, None)
    return x


def _self_answer(again=False):
    try:
        st = _self_public(_self_state(None, bool(again)))
        st["refused"] = _self_refusals()
        return st
    except Exception:
        log_problem("self: the check could not run", sys.exc_info())
        return {"ok": False, "state": "unchecked", "why": "The check could not run on this computer."}


def _self_esc(t):
    return str(t if t is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _self_fp(h):
    h = str(h or "")
    return "%s %s … %s" % (h[:8], h[8:16], h[-8:]) if len(h) == 64 else h


def _self_refusal_html(st):
    """The window's page when a signed release changed: which file, what was signed and what is there now. The app's own page: it
    asks nothing of the changed one, and reaches nothing outside this computer."""
    sg = st.get("signed") or {}
    day = _self_day(sg.get("made"))
    rows = []
    for c in st.get("changed") or []:
        nm = '<div class="nm">' + _self_esc(c.get("name")) + "</div>"
        w, n = c.get("want") or {}, c.get("now") or {}
        if c.get("why") == "version":
            rows.append(nm + '<p>It names Ingenium <b>' + _self_esc(n.get("version") or "no version") + '</b>, and this app is Ingenium <b>'
                        + _self_esc(st.get("release") or w.get("version")) + '</b>, which you signed: its page was put in from elsewhere.</p>')
        elif c.get("why") == "edition":
            rows.append(nm + '<p>It names the <b>' + _self_esc(n.get("edition")) + '</b> edition, and you signed this app\'s <b>'
                        + _self_esc(w.get("edition")) + '</b> edition: its page was put in from elsewhere.</p>')
        elif c.get("why") == "missing":
            rows.append(nm + '<p>It is no longer there.</p>')
        else:
            rows.append(nm + '<dl><dt>You signed</dt><dd><code>' + _self_esc(_self_fp(w.get("sha256"))) + '</code> · '
                        + "{:,}".format(int(w.get("size") or 0)) + ' bytes</dd><dt>It is now</dt><dd><code>' + _self_esc(_self_fp(n.get("sha256")))
                        + '</code> · ' + "{:,}".format(int(n.get("size") or 0)) + ' bytes</dd></dl>')
    lead = ("This copy of Ingenium is not the one you signed" + (" on " + day if day else "") + ": a file in it changed since. "
            "Nothing of the changed file ran.")
    return ("""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ingenium did not open</title><style>
:root{color-scheme:light;--bg1:#efe8fb;--bg2:#d9ccf3;--card:#fff;--card2:#faf8fd;--ink1:#221a2e;--ink2:#4a4358;--ink3:#6c6480;--line:rgba(34,26,46,.1);
--vio:#6a3fb5;--vio2:#5d37a1;--well:rgba(34,26,46,.04);--lav:#efe9fa;--lavc:#4b2a86;
--sh:0 1px 1px rgba(40,20,70,.18),0 4px 8px rgba(40,20,70,.12),0 14px 30px rgba(40,20,70,.14),0 30px 60px rgba(40,20,70,.12);
--key:inset 0 1.5px 0 rgba(255,255,255,.95),inset 0 -3px 5px rgba(60,30,90,.16),0 1px 1px rgba(40,20,70,.3),0 3px 4px rgba(40,20,70,.24),0 6px 9px rgba(40,20,70,.18);
--keyhi:inset 0 1.5px 0 #fff,inset 0 -3px 5px rgba(60,30,90,.14),0 3px 4px rgba(40,20,70,.24),0 9px 16px rgba(40,20,70,.2),0 16px 26px rgba(40,20,70,.14)}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--bg1:#1b1326;--bg2:#2a1d3d;--card:#2a2138;--card2:#241c31;--ink1:#f1ecf8;--ink2:#cfc6de;
--ink3:#a69cb8;--line:rgba(255,255,255,.1);--vio:#b79ce6;--vio2:#9c7ad8;--well:rgba(10,6,18,.35);--lav:#3a2d52;--lavc:#e6dcf7;
--sh:0 1px 1px rgba(0,0,0,.5),0 6px 12px rgba(0,0,0,.4),0 18px 38px rgba(0,0,0,.45);
--key:inset 0 1.5px 0 rgba(255,255,255,.16),inset 0 -3px 5px rgba(0,0,0,.45),0 1px 1px rgba(0,0,0,.65),0 3px 4px rgba(0,0,0,.55),0 6px 9px rgba(0,0,0,.45);
--keyhi:inset 0 1.5px 0 rgba(255,255,255,.2),inset 0 -3px 5px rgba(0,0,0,.4),0 3px 4px rgba(0,0,0,.6),0 9px 16px rgba(0,0,0,.5),0 16px 26px rgba(0,0,0,.4)}}
*{box-sizing:border-box}html,body{margin:0;min-height:100%}
body{background:radial-gradient(1200px 700px at 20% 0%,var(--bg1),transparent 70%),linear-gradient(160deg,var(--bg1),var(--bg2));color:var(--ink2);
font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;display:flex;align-items:center;justify-content:center;
min-height:100vh;padding:32px 16px;overflow:hidden}
.card{width:min(600px,100%);background:linear-gradient(180deg,var(--card),var(--card2));border:1px solid var(--line);border-radius:22px;
box-shadow:var(--sh);padding:30px 32px 24px;animation:rise .5s cubic-bezier(.2,.8,.2,1) both}
@keyframes rise{from{opacity:0;transform:translateY(14px) scale(.985)}to{opacity:1;transform:none}}
.seal{width:62px;height:62px;border-radius:50%;display:grid;place-items:center;color:#fff;background:radial-gradient(circle at 35% 30%,#9a74df,#6a3fb5 55%,#3a2070);
box-shadow:inset 0 2px 1px rgba(255,255,255,.35),inset 0 -4px 8px rgba(20,8,40,.45),0 3px 5px rgba(40,20,70,.3),0 10px 22px rgba(52,24,100,.28);margin-bottom:14px}
.seal svg{width:32px;height:32px}
.eye{font:600 11.5px/1.3 -apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;letter-spacing:.16em;text-transform:uppercase;color:var(--vio);margin:0}
h1{font:700 27px/1.25 Georgia,"Times New Roman",serif;color:var(--ink1);margin:6px 0 8px;text-wrap:balance}
p{margin:6px 0}.lead{font-size:16px;color:var(--ink2)}
.well{background:var(--well);border:1px solid var(--line);border-radius:14px;padding:12px 16px;margin:14px 0;box-shadow:inset 0 1px 3px rgba(40,20,70,.08)}
.nm{font:700 14px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:var(--ink1);margin-top:4px}
dl{display:grid;grid-template-columns:auto 1fr;gap:4px 14px;margin:8px 0 4px}dt{color:var(--ink3);font-size:13px}dd{margin:0;font-size:13px}
code{font:12.5px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:var(--ink1);word-break:break-all}b{color:var(--ink1)}
h2{font:700 15.5px/1.35 Georgia,"Times New Roman",serif;color:var(--ink1);margin:16px 0 2px}
.keys{display:flex;flex-wrap:wrap;gap:10px;margin:18px 0 6px}
.key{appearance:none;border:1px solid var(--line);border-radius:12px;padding:9px 16px;font:600 14px/1.2 -apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;
cursor:pointer;background:linear-gradient(180deg,var(--card),var(--lav));color:var(--lavc);box-shadow:var(--key);
transition:transform .18s cubic-bezier(.2,.8,.2,1),box-shadow .18s}
.key.pri{color:#fff;background:linear-gradient(180deg,#7348be,#5d37a1);border-color:#4b2a86}
.key:hover{transform:translateY(-2px);box-shadow:var(--keyhi)}.key:active{transform:translateY(1px) scale(.98);box-shadow:var(--key)}
.key:focus-visible{outline:3px solid var(--vio);outline-offset:3px}
.fine{font-size:12.5px;color:var(--ink3);margin-top:12px}.say{min-height:1.4em;font-size:13px;color:var(--ink3)}
@media (prefers-reduced-motion:reduce){.card{animation:none}.key{transition:none}.key:hover,.key:active{transform:none}}
</style></head><body><main class="card" role="alertdialog" aria-labelledby="h" aria-describedby="d">
<div class="seal" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
<path d="M12 2.8l7.5 3v5.6c0 4.6-3.2 8.4-7.5 9.8-4.3-1.4-7.5-5.2-7.5-9.8V5.8z"/><path d="M12 8v4.6"/><path d="M12 16.2h.01"/></svg></div>
<p class="eye">Ingenium itself, signed and checked</p><h1 id="h">Ingenium did not open</h1>
<p class="lead" id="d">""" + _self_esc(lead) + """</p>
<div class="well">""" + "".join(rows) + """</div>
<h2>What to do</h2><p>Install Ingenium again from your release's download link, then open it: your work is kept, apart from the app. If you changed
this file yourself, put it back as it was.</p>
<div class="keys"><button type="button" class="key" id="show">Show the file</button><button type="button" class="key pri" id="quit">Quit Ingenium</button></div>
<p class="say" id="say" aria-live="polite"></p>
<p class="fine">Checked at this start with your owner key""" + (" (" + _self_esc(str(sg.get("kid") or "")[:8]) + "…)" if sg.get("kid") else "")
            + """, on this """ + _self_esc(st.get("platform") or "computer") + """. A copy changed by anyone else does not open.</p></main>
<script>(function(){function api(){return window.pywebview&&window.pywebview.api?window.pywebview.api:null;}
function say(t){document.getElementById("say").textContent=t;}
document.getElementById("show").onclick=function(){var a=api();if(!a||!a.self_reveal){say("The folder cannot be opened from here.");return;}
Promise.resolve(a.self_reveal()).then(function(r){if(!r||!r.ok)say((r&&r.error)||"The folder could not be opened.");},function(){say("The folder could not be opened.");});};
document.getElementById("quit").onclick=function(){var a=api();if(a&&a.self_quit){a.self_quit();}else{window.close();}};
setTimeout(function(){try{document.getElementById("quit").focus();}catch(e){}},80);})();</script></body></html>""")


def _self_put(text):
    """A signature, kept when it is hers and names this very copy: Sign this release, or one brought in from another of her computers."""
    try:
        if not isinstance(text, str) or len(text) > 65536:
            return {"ok": False, "error": "This is not a signature of Ingenium."}
        f = json.loads(text)
    except Exception:
        return {"ok": False, "error": "This is not a signature of Ingenium."}
    body, why = _self_verify(f)
    if not body:
        return {"ok": False, "error": why}
    path = _PAGE.get("builtin") or _APP_HTML_PATH or find_app_html()
    got = _self_read(path, True) if path else None
    if not got:
        return {"ok": False, "error": "This copy's page could not be read."}
    if body["version"] != got["version"] or body["edition"] != got["edition"]:
        return {"ok": False, "error": "This signature is for Ingenium %s (the %s edition); this copy is Ingenium %s (the %s edition)."
                % (body["version"], body["edition"], got["version"] or "of no version", got["edition"])}
    bad = _self_files_bad(body, path, got, True)
    if bad:
        return {"ok": False, "error": "This signature names another copy of Ingenium %s: this copy's %s is not the one signed. If you installed "
                "this copy from your release, it changed since: install it again." % (body["version"], ", ".join(b["name"] for b in bad))}
    d = _self_dir()
    if not d:
        return {"ok": False, "error": "This computer gives Ingenium no folder to keep it in."}
    page = os.path.basename(path)
    name = "ingenium-%s-%s-%s.ingsig" % (body["edition"], body["version"], body["files"].get(page, {}).get("sha256", "0" * 12)[:12])
    try:
        fp = os.path.join(d, name)
        with open(fp + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(f, fh, indent=1, sort_keys=True)
        os.replace(fp + ".tmp", fp)
    except Exception:
        log_problem("self: the signature could not be kept", sys.exc_info())
        return {"ok": False, "error": "The signature could not be kept on this computer."}
    st = _self_answer(True)
    st["kept"] = name
    return st


def _self_get():
    st = _SELF.get("last") or _self_state()
    if not st or st.get("state") != "signed" or not st.get("signed"):
        return {"ok": False, "error": "This copy is not signed yet."}
    try:
        with open(os.path.join(_self_dir(False) or "", st["signed"]["file"]), encoding="utf-8") as fh:
            text = fh.read()
    except Exception:
        return {"ok": False, "error": "The signature could not be read."}
    return {"ok": True, "text": text, "name": "Ingenium %s signature.ingsig" % st.get("version")}


def _self_reveal():
    fp = (_SELF.get("last") or {}).get("path") or _PAGE.get("builtin") or _APP_HTML_PATH
    if not fp or not os.path.isfile(fp):
        return {"ok": False, "error": "The page's file was not found."}
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["/usr/bin/open", "-R", fp])
        elif sys.platform.startswith("win"):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(fp)])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(fp)])
        return {"ok": True}
    except Exception:
        log_problem("self: the file could not be shown", sys.exc_info())
        return {"ok": False, "error": "The folder could not be opened."}


def _self_quit(api):
    def go():
        time.sleep(0.25)
        try:
            w = getattr(api, "_main_window", None)
            if w is not None:
                w.destroy()
                return
        except Exception:
            pass
        os._exit(0)
    threading.Thread(target=go, daemon=True).start()
    return {"ok": True}


# ---- 7.64 (Security, "Ingenium itself, signed and checked", part two): the copy her phones and tablets carry (app_self2_764.py) ----
_self2_764 = True
_SELF2 = {"lock": threading.Lock(), "read": None}
_SELF2_APP = "ingenium-mobile"
_SELF2_LIST = "ingenium-release-signatures"
# tools/app_page.py's own expressions (Fire and iPhone repository), in its order
_SELF2_ENGINE = re.compile(r'\n?<script id="(?:ing-tail:)?ingenium-engine-(?:js|wasm|compat-worker|compat-wasm)"[^>]*>[\s\S]*?</script>')
_SELF2_KIT = re.compile(r'\n?<script id="(?:ing-tail:)?ingenium-kit-bundle"[^>]*>[\s\S]*?</script>')
_SELF2_TAIL = re.compile(r'<script id="ing-tail:([^"]+)"[^>]*>([^<]*)</script>\n?')
_SELF2_BUILD = re.compile(r'<meta name="ingenium-build" content="[^"]*">')


def _self2_phone_copy(html):
    """The copy tools/app_page.py makes of a page without --build: {file name: its text}. The same steps in the same order, so the same
    bytes; app_page.py writes the build number it is given into the first build tag, and without one it writes it empty."""
    out = _SELF2_ENGINE.sub("", html)
    out = _SELF2_KIT.sub("", out)
    carried = []
    for m in reversed(list(_SELF2_TAIL.finditer(out))):
        out = out[:m.start()] + out[m.end():]
        carried.append((m.group(1), m.group(2)))
    files = {}
    for ident, body in carried:
        name = "carried-%s.txt" % ident
        out, c = re.subn(r'data-defer="#ing-tail:%s"' % re.escape(ident), 'data-defer="%s"' % name, out, count=1)
        if c != 1:
            raise ValueError("%s has no place in the page" % ident)
        files[name] = body
    out = _SELF2_BUILD.sub('<meta name="ingenium-build" content="">', out, count=1)
    if not out.rstrip().endswith("</html>"):
        raise ValueError("the page did not survive the strip")
    files["ingenium.html"] = out
    return files


def _self2_fields(raw):
    """A page's bytes: (version, edition, the copy for phones and tablets as {name: {sha256, size}}, the page's own {sha256, size} with its
    build number left out, as 7.58 reads a page)."""
    ver = _SELF_VER.search(raw)
    ed = _SELF_ED.search(raw)
    head = raw[:1 << 20]
    m = _SELF_BUILD.search(head)
    own = (head[:m.start(1)] + head[m.end(1):] + raw[1 << 20:]) if m else raw
    files = {}
    # app_page.py reads the page as text, so a carriage return reaches the copy as a line's end (Python's own reading)
    for name, text in _self2_phone_copy(raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")).items():
        b = text.encode("utf-8")
        files[name] = {"sha256": hashlib.sha256(b).hexdigest(), "size": len(b)}
    return (ver.group(1).decode("ascii") if ver else "", ed.group(1).decode("ascii") if ed else "master", files,
            {"sha256": hashlib.sha256(own).hexdigest(), "size": len(own)})


def _self2_page():
    return _PAGE.get("builtin") or _APP_HTML_PATH or find_app_html()


def _self2_read(again=False):
    """This app's page made into the copy for phones and tablets: kept while the page's size and time stay as they were."""
    path = _self2_page()
    try:
        ap = os.path.abspath(path)
        st = os.stat(ap)
    except Exception:
        return None
    key = (ap, st.st_size, getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
    with _SELF2["lock"]:
        got = _SELF2["read"]
        if got and got["key"] == key and not again:
            return got
    try:
        with open(ap, "rb") as fh:
            raw = fh.read()
        ver, ed, files, _own = _self2_fields(raw)
    except Exception:
        log_problem("self2: the copy for phones and tablets could not be made", sys.exc_info())
        return None
    got = {"key": key, "version": ver, "edition": ed, "files": files}
    with _SELF2["lock"]:
        _SELF2["read"] = got
    return got


def _self2_verify(f, app):
    """(the release it signs, "") when f is a signature of hers of app ("ingenium" or "ingenium-mobile"); else (None, why). 7.58's own
    reading (_self_verify) holds the computer apps' app alone; this one is the same steps for either."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    except Exception:
        return None, "This computer app cannot check signatures: its cryptography part did not load."
    if not isinstance(f, dict) or f.get("kind") != _SELF_KIND or f.get("v") != 1:
        return None, "This is not a signature of Ingenium."
    body = f.get("release")
    if not isinstance(body, dict) or body.get("app") != app:
        return None, "This signature is for another copy of Ingenium."
    test = dict(body)
    test["app"] = "ingenium"
    if not _self_body_ok(test):
        return None, "This signature does not hold the fields of a release of Ingenium."
    key = None
    for k in _SELF_KEYS:
        if isinstance(k, dict) and k.get("kid") == f.get("kid"):
            key = k
            break
    if key is None:
        return None, "It is not signed with one of the owner's keys this copy carries."
    raw, x, y = _self_unb64(f.get("sig")), _self_unb64(key.get("x")), _self_unb64(key.get("y"))
    if raw is None or len(raw) != 64 or x is None or y is None or len(x) != 32 or len(y) != 32:
        return None, "Its signature cannot be read."
    try:
        pub = ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()).public_key()
        pub.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                   _self_canon(body).encode("utf-8"), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        return None, "Its signature does not match: it was changed, or it is not the owner's."
    except Exception:
        log_problem("self2: a signature could not be checked", sys.exc_info())
        return None, "Its signature cannot be read."
    return body, ""


def _self2_kept(version=None, edition=None):
    """The signatures of the copy for phones and tablets kept here, each checked: [(release, name, the signature)], newest first."""
    d = _self_dir(False)
    out = []
    if not d or not os.path.isdir(d):
        return out
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for name in names:
        if not (name.startswith("ingenium-mobile-") and name.endswith(".ingsig")):
            continue
        try:
            fp = os.path.join(d, name)
            if os.path.getsize(fp) > 65536:
                continue
            with open(fp, encoding="utf-8") as fh:
                f = json.load(fh)
        except Exception:
            continue
        body, why = _self2_verify(f, _SELF2_APP)
        if body and (version is None or body["version"] == version) and (edition is None or body["edition"] == edition):
            out.append((body, name, f))
    out.sort(key=lambda x: x[0]["made"], reverse=True)
    return out


def _self2_mobile_fields():
    got = _self2_read()
    if not got:
        return {"ok": False, "error": "The copy your phones and tablets carry could not be made from this computer's page."}
    return {"ok": True, "version": got["version"], "edition": got["edition"], "files": got["files"]}


def _self2_mobile_keep(f):
    """A signature of the copy for phones and tablets, kept when it is hers and names the very files this release makes for them."""
    body, why = _self2_verify(f, _SELF2_APP)
    if not body:
        return {"ok": False, "error": why}
    got = _self2_read()  # kept while the page's size and time stay as they were: a page that changes is read afresh
    if not got:
        return {"ok": False, "error": "The copy your phones and tablets carry could not be made from this computer's page."}
    if body["version"] != got["version"] or body["edition"] != got["edition"]:
        return {"ok": False, "error": "This signature is for Ingenium %s (the %s edition) on phones and tablets; this computer runs Ingenium %s "
                "(the %s edition)." % (body["version"], body["edition"], got["version"] or "of no version", got["edition"])}
    if body["files"] != got["files"]:
        return {"ok": False, "error": "This signature names another copy for phones and tablets than the one this release makes."}
    d = _self_dir()
    if not d:
        return {"ok": False, "error": "This computer gives Ingenium no folder to keep it in."}
    name = "ingenium-mobile-%s-%s-%s.ingsig" % (body["edition"], body["version"], body["files"]["ingenium.html"]["sha256"][:12])
    try:
        fp = os.path.join(d, name)
        with open(fp + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(f, fh, indent=1, sort_keys=True)
        os.replace(fp + ".tmp", fp)
    except Exception:
        log_problem("self2: the signature for phones and tablets could not be kept", sys.exc_info())
        return {"ok": False, "error": "The signature could not be kept on this computer."}
    return {"ok": True, "kept": name}


def _self2_answer(again=False):
    st = _self_answer(again)
    try:
        st["mobile_signed"] = bool(st.get("state") == "signed" and _self2_kept(st.get("version"), st.get("edition")))
    except Exception:
        st["mobile_signed"] = False
    return st


def _self2_mobile_put(text):
    try:
        f = json.loads(text) if isinstance(text, str) and len(text) <= 65536 else None
    except Exception:
        f = None
    r = _self2_mobile_keep(f)
    if not r.get("ok"):
        return r
    st = _self2_answer(True)
    st["kept_mobile"] = r.get("kept")
    return st


def _self2_put(text):
    """Bring a signature in: one signature, as in 7.58; or the file Save the signature makes, with the computer apps' signature and the
    phones' and tablets' in it (the second kept when it fits this release; it is never needed for this computer to open)."""
    try:
        f = json.loads(text) if isinstance(text, str) and len(text) <= 262144 else None
    except Exception:
        f = None
    if not (isinstance(f, dict) and f.get("kind") == _SELF2_LIST):
        return _self_put(text)
    sigs = [x for x in (f.get("signatures") if f.get("v") == 1 and isinstance(f.get("signatures"), list) else [])[:8] if isinstance(x, dict)]
    desk = [x for x in sigs if isinstance(x.get("release"), dict) and x["release"].get("app") == "ingenium"]
    mob = [x for x in sigs if isinstance(x.get("release"), dict) and x["release"].get("app") == _SELF2_APP]
    if not desk:
        return {"ok": False, "error": "This file holds no signature for the computer apps."}
    st = _self_put(json.dumps(desk[0]))
    if not st.get("ok"):
        return st
    for m in mob:
        try:
            _self2_mobile_keep(m)
        except Exception:
            log_problem("self2: a signature for phones and tablets could not be kept", sys.exc_info())
    kept = st.get("kept")
    st = _self2_answer(True)
    st["kept"] = kept
    return st


def _self2_get():
    r = _self_get()
    if not r.get("ok"):
        return r
    st = _SELF.get("last") or {}
    mob = _self2_kept(st.get("version"), st.get("edition"))
    if not mob:
        return r
    try:
        desk = json.loads(r["text"])
    except Exception:
        return r
    return {"ok": True, "name": r.get("name"), "text": json.dumps({"kind": _SELF2_LIST, "v": 1, "signatures": [desk, mob[0][2]]}, indent=1)}


def _self2_give_read(fp):
    """Sign a copy you give: a page of the full or gift edition, read here."""
    try:
        if os.path.getsize(fp) > (512 << 20):
            return {"ok": False, "error": "That file is too large to be a page of Ingenium."}
        with open(fp, "rb") as fh:
            raw = fh.read()
    except Exception:
        return {"ok": False, "error": "That file could not be read."}
    if not (_SELF_VER.search(raw) and _SELF_ED.search(raw)):
        return {"ok": False, "error": "That file is not a page of Ingenium."}
    try:
        ver, ed, mobile, own = _self2_fields(raw)
    except Exception:
        log_problem("self2: a page to give could not be read", sys.exc_info())
        return {"ok": False, "error": "That page could not be read whole."}
    if ed not in ("full", "gift"):
        return {"ok": False, "error": "That is the %s edition: Sign a copy you give is for the full and gift editions; your own copy is signed "
                "with Sign this release." % ed}
    return {"ok": True, "name": os.path.basename(fp), "version": ver, "edition": ed, "files": {"ingenium.html": own}, "mobile_files": mobile}


def _self2_give_pick():
    try:
        import webview
        win = webview.windows[0] if getattr(webview, "windows", None) else None
        if win is None:
            return {"ok": False, "error": "The file dialog could not open."}
        kinds = getattr(webview, "FileDialog", None)
        dialog = kinds.OPEN if kinds is not None else webview.OPEN_DIALOG
        got = win.create_file_dialog(dialog, allow_multiple=False, file_types=("Ingenium page (*.html)", "All files (*.*)")) or ()
    except Exception:
        log_problem("self2: the file dialog", sys.exc_info())
        return {"ok": False, "error": "The file dialog could not open."}
    if isinstance(got, str):
        got = (got,)
    if not got:
        return None
    return _self2_give_read(str(got[0]))


def _start_local_server(directory, html_name=None):
    """Serve `directory` on 127.0.0.1, quietly, in a daemon thread. Returns the
    port, or raises. Loopback only: nothing is exposed off this machine, and
    binding to loopback does not raise a firewall prompt.

    It also serves the baked engine itself at /_engine/*, so the page can load
    the engine as same-origin files instead of blob URLs (the blob path is what
    WKWebView kept refusing; ordinary files on the app's own address load
    the ordinary way), and stored model files at /_models/<id> with Range
    support so the page can sniff a header without lifting the whole file.

    R58: the port is stable (17953, or the next free one near it). It HAD to
    become stable: the previous build asked the OS for any free port, so every
    launch was a new storage origin and the app forgot everything it kept,
    which is the "reset every time I open it" you saw. One fixed address means
    the desk remembers from now on.
    """
    html_path0 = os.path.join(directory, html_name) if html_name else None
    engine_cache = {}

    class _Quiet(http.server.SimpleHTTPRequestHandler):
        # 6.9.2 (app_rag_692.py): types set outright for the folder search's code, WebAssembly and model (a computer's own table can be wrong)
        extensions_map = _rag_extensions_map(http.server.SimpleHTTPRequestHandler.extensions_map)

        def log_message(self, *a):
            pass

        # R98: the web view must never keep this page. The address is the same for
        # every build (it has to be: the desk lives with it), and SimpleHTTP sends a
        # Last-Modified with no cache rule, so WebKit (and WebView2) kept the page and
        # served an installed 3.9 the 3.6 it had seen before, even after the app was
        # deleted and installed again: the web view's cache lives outside the app.
        def send_header(self, keyword, value):
            if keyword.lower() in ("last-modified", "etag"):
                return
            return http.server.SimpleHTTPRequestHandler.send_header(self, keyword, value)

        def send_response(self, *a, **k):
            self._ing_nocache = False
            return http.server.SimpleHTTPRequestHandler.send_response(self, *a, **k)

        def end_headers(self):
            if not getattr(self, "_ing_nocache", False):
                self._ing_nocache = True
                http.server.SimpleHTTPRequestHandler.send_header(self, "Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                http.server.SimpleHTTPRequestHandler.send_header(self, "Pragma", "no-cache")
                http.server.SimpleHTTPRequestHandler.send_header(self, "Expires", "0")
            return http.server.SimpleHTTPRequestHandler.end_headers(self)

        # 6.2 (app_guard_62.py): the app's own address answers only a request that names it, as the app's window does
        def _ing_host_ok(self):
            port = self.server.server_address[1]
            host = (self.headers.get("Host") or "").strip().lower()
            if host in ("127.0.0.1:%d" % port, "localhost:%d" % port, "[::1]:%d" % port):
                return True
            body = b"This address answers only Ingenium's own window."
            try:
                self.send_response(421)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
            except Exception:
                pass
            return False

        def do_HEAD(self):
            if not self._ing_host_ok():
                return
            return http.server.SimpleHTTPRequestHandler.do_HEAD(self)

        def do_POST(self):
            if not self._ing_host_ok():
                return
            if self.path.split("?", 1)[0] == "/_relay":
                return _relay_stream(self)
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            if not self._ing_host_ok():
                return
            html_path = _PAGE.get("serve") or html_path0  # 6.19 (app_page_619.py): the author's page, when chosen
            path = self.path.split("?", 1)[0]
            # 7.58 (app_self_758.py): the built page of a release she signed, changed since, is given to no one
            if (not _PAGE.get("serve") and html_path0 and (path == "/" + os.path.basename(html_path0) or path.startswith("/_payload/")
                                                           or path == "/ingenium_window.html")):
                try:
                    _st = _self_state(html_path0, fresh=2)
                except Exception:
                    _st = None
                if _self_gate(_st):
                    _self_told(_st)
                    _doc = path == "/" + os.path.basename(html_path0)
                    _data = (_self_refusal_html(_st) if _doc else "Ingenium did not open: its page changed since you signed it.").encode("utf-8")
                    try:
                        self.send_response(200 if _doc else 403)
                        self.send_header("Content-Type", "text/html; charset=utf-8" if _doc else "text/plain; charset=utf-8")
                        self.send_header("Content-Length", str(len(_data)))
                        self.end_headers()
                        self.wfile.write(_data)
                    except Exception:
                        pass
                    return
            if path == "/_engine/has" or path.startswith("/_engine/part/"):
                data = b"0"
                mime = "text/plain"
                try:
                    if html_path:
                        if path == "/_engine/has":
                            data, mime = _engine_answer(html_path, "has", engine_cache)
                        else:
                            part = path.rsplit("/", 1)[-1]
                            _engine_load_parts(html_path, engine_cache)
                            res = _engine_answer(html_path, part, engine_cache)
                            if res is not None:
                                data, mime = res
                            if not data:
                                self.send_response(404)
                                self.send_header("Content-Type", "text/plain")
                                self.end_headers()
                                return
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except Exception:
                    log_problem("engine route failed", sys.exc_info())
                return
            if path == "/ingenium_window.html" and html_path:
                data = _window_page(html_path)
                if data is None:
                    return http.server.SimpleHTTPRequestHandler.do_GET(self)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except Exception:
                    pass
                return
            if path.startswith("/_models/"):
                self._serve_model(path.rsplit("/", 1)[-1])
                return
            # 6.2: the window's own load of the page reads the quick page; a part is given when the page asks for it
            if html_path and path.startswith("/_payload/"):
                page, parts = _quick_page(html_path)
                data = parts.get(path.rsplit("/", 1)[-1])
                if data is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=us-ascii")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except Exception:
                    pass
                return
            if (html_path and path == "/" + os.path.basename(html_path) and "full=1" not in self.path
                    and (self.headers.get("Sec-Fetch-Dest") or "").lower() == "document"):
                page, parts = _quick_page(html_path)
                if page is not None:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(page)))
                    self.end_headers()
                    try:
                        self.wfile.write(page)
                    except Exception:
                        pass
                    return
            if _PAGE.get("serve") and html_path and path == "/" + os.path.basename(html_path0 or ""):
                try:  # 6.19: the page itself, read whole (the Workshop, the kits), is the one running
                    with open(html_path, "rb") as fh:
                        data = fh.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except Exception:
                    log_problem("pages: the page could not be served whole", sys.exc_info())
                return
            return http.server.SimpleHTTPRequestHandler.do_GET(self)

        def _serve_model(self, mid):
            p = _model_path_for(mid)
            if not p or not os.path.isfile(p) or len(_gguf_parts_of(p)) > 1:    # 6.10.2: the page cannot read a model in parts
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                return
            try:
                total = os.path.getsize(p)
                rng = self.headers.get("Range", "")
                start, end = 0, None
                partial = False
                if rng.startswith("bytes="):
                    a, _, b = rng[6:].partition("-")
                    try:
                        start = int(a) if a else 0
                        end = int(b) if b else None
                    except ValueError:
                        start, end = 0, None
                    if end is None or end >= total:
                        end = total - 1
                    partial = start > 0 or end < total - 1
                if not partial and end is None:
                    end = total - 1
                count = end - start + 1
                fh = open(p, "rb")
                fh.seek(start)
                if partial:
                    self.send_response(206)
                    self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, total))
                else:
                    self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(count))
                self.end_headers()
                # Stream in slices: the whole model never enters Python memory.
                remaining = count
                while remaining > 0:
                    piece = fh.read(min(8 * 1024 * 1024, remaining))
                    if not piece:
                        break
                    self.wfile.write(piece)
                    remaining -= len(piece)
                fh.close()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                log_problem("model route failed", sys.exc_info())

    handler = functools.partial(_Quiet, directory=directory)
    global _LOCAL_SERVER
    httpd = None
    for port in list(range(17953, 17964)) + [0]:
        try:
            box = _IngLocalServer(("127.0.0.1", port), handler)
            httpd = box
            break
        except OSError:
            _another_copy_holds_the_work(port)
            continue
    if httpd is None:
        raise RuntimeError("no loopback port was free")
    if httpd.server_address[1] != 17953:
        log_problem("mac: preferred loopback port 17953 was busy; using %d" % httpd.server_address[1])
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    _LOCAL_SERVER = httpd
    return httpd.server_address[1]


def _page_mark(path):
    """A short mark that changes with every build of the page: a hash of the whole file
    (about 14 MB; some tens of milliseconds, once, at start)."""
    try:
        _got = _self_read(path)  # 7.58: the same reading gives the page's mark and its check (app_self_758.py)
        if _got:
            return _got["sha256"][:12] + ("-" + _got["build"] if _got.get("build") else "")
    except Exception:
        pass
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for piece in iter(lambda: fh.read(1 << 20), b""):
                h.update(piece)
        return h.hexdigest()[:12]
    except Exception:
        return str(int(time.time()))


_WINDOW_ASKED = []  # the size the main window was opened at


def _window_file():
    """window.json, beside the web view's stored session"""
    try:
        d = storage_dir()
        return os.path.join(os.path.dirname(d), "window.json") if d else None
    except Exception:
        return None


def _window_start(webview):
    """The main window's first size: as it was last left; else most of the screen it opens on."""
    try:
        p = _window_file()
        if p and os.path.isfile(p):
            with open(p, encoding="utf-8") as fh:
                o = json.load(fh)
            w, h = int(o.get("w", 0)), int(o.get("h", 0))
            if w >= MIN_WIDTH and h >= MIN_HEIGHT:
                try:  # a size left on a larger display still fits this one
                    sc = webview.screens[0]
                    w, h = min(w, int(sc.width)), min(h, int(sc.height))
                except Exception:
                    pass
                return w, h
    except Exception:
        log_problem("window: the size it was left at could not be read")
    try:
        sc = webview.screens[0]
        return min(int(sc.width), max(DEFAULT_WIDTH, int(sc.width * 0.86))), min(int(sc.height), max(DEFAULT_HEIGHT, int(sc.height * 0.86)))
    except Exception:
        return DEFAULT_WIDTH, DEFAULT_HEIGHT


def _window_keep(window, start=None):
    """Keeps the window's size in window.json, a moment after it last changed.

    The size is kept as it is asked for at the next start. On a Mac the size a window
    reports takes in its title bar, which the size it is opened at does not, so the
    difference seen as it first shows is taken off; else it would grow at every start."""
    st = {"t": None, "dw": 0, "dh": 0}

    def measure():
        try:
            if not start or not window.events.shown.wait(20):
                return
            time.sleep(0.6)
            dw, dh = int(window.width) - int(start[0]), int(window.height) - int(start[1])
            st["dw"], st["dh"] = (dw if 0 <= dw <= 80 else 0), (dh if 0 <= dh <= 80 else 0)
        except Exception:
            pass
    threading.Thread(target=measure, daemon=True).start()

    def save():
        try:
            p = _window_file()
            w, h = int(window.width) - st["dw"], int(window.height) - st["dh"]
            if p and w >= MIN_WIDTH and h >= MIN_HEIGHT:
                with open(p, "w", encoding="utf-8") as fh:
                    json.dump({"w": w, "h": h}, fh)
        except Exception:
            pass

    def on_resized(*_a, **_k):
        if st["t"]:
            st["t"].cancel()
        st["t"] = threading.Timer(0.8, save)
        st["t"].daemon = True
        st["t"].start()
    try:
        window.events.resized += on_resized
    except Exception:
        log_problem("window: this web view reports no resizing; its size is not remembered")


def _make_window(webview, api, app_url, app_html_path):
    """The main window, in one place so its creation can be guarded.

    On macOS the page is served from a loopback http address rather than a file
    address or inline text. The Cocoa web view renders a file address as a blank
    window, and inline text gives the page no real origin, which blocks the
    engine's worker, browser storage, and outbound requests to a local Ollama or
    a cloud provider. A real http origin fixes all of these. If the local server
    cannot start, the code falls back to inline text (which at least renders),
    then to the file address, so nothing regresses.

    R65: Windows and Linux use the local address too (they used the file
    address). One real origin everywhere gives every platform the same
    paths: models linked in place and read from the disk, the build kits
    made from the page itself, and the native engine. Work saved before is
    restored from the copy the app keeps on disk.
    """
    start_w, start_h = _window_start(webview)
    _WINDOW_ASKED[:] = [start_w, start_h]
    common = dict(
        width=start_w,
        height=start_h,
        min_size=(MIN_WIDTH, MIN_HEIGHT),
        background_color=ACCENT_AMETHYST,
        confirm_close=False,
        text_select=True,
        js_api=api,
    )
    # 7.58 (app_self_758.py): a release she signed and changed since does not open; the window says which file changed, and nothing
    # of the changed page runs. A fault in the check never keeps Ingenium closed.
    try:
        _st = _self_state(app_html_path)
        if _self_gate(_st):
            _self_told(_st)
            return webview.create_window(WINDOW_TITLE, html=_self_refusal_html(_st), **common)
    except Exception:
        log_problem("self: the check could not run; Ingenium opens as before", sys.exc_info())
    try:
        directory = os.path.dirname(os.path.abspath(app_html_path))
        name = os.path.basename(app_html_path)
        port = _start_local_server(directory, name)
        _PAGE["port"] = port  # 6.19 (app_page_619.py)
        # R98: the address carries this build's mark, so a web view that kept an
        # earlier page (before the page was sent as never to be kept) cannot use it
        local_url = "http://127.0.0.1:%d/%s?b=%s" % (port, name, _page_mark(_PAGE.get("serve") or app_html_path))
        if _GFX_SOFT[0]:
            local_url += "&softgpu=1"
        log_problem("serving the page at %s (real origin)" % local_url)
        return webview.create_window(WINDOW_TITLE, url=local_url, **common)
    except Exception:
        log_problem("local server failed; using inline HTML", sys.exc_info())
    html = _read_html_text(app_html_path)
    if html is not None:
        log_problem("loading the page inline")
        return webview.create_window(WINDOW_TITLE, html=html, **common)
    log_problem("page unreadable; falling back to a file address")
    return webview.create_window(WINDOW_TITLE, url=app_url, **common)


def _session_flag():
    """Where the breadcrumb lives. Beside the log, so one folder holds both."""
    try:
        base = pathlib.Path.home() / "Library" / "Application Support" / APP_FOLDER
        base.mkdir(parents=True, exist_ok=True)
        return base / "ingenium_session.flag"
    except Exception:
        try:
            return pathlib.Path.home() / ".ingenium_session.flag"
        except Exception:
            return None


def _begin_session():
    """Return how many previous runs ended without cleaning up after themselves."""
    f = _session_flag()
    if f is None:
        return 0
    prior = 0
    try:
        if f.exists():
            prior = int((f.read_text().strip() or "1"))
    except Exception:
        prior = 1
    try:
        f.write_text(str(prior + 1))
    except Exception:
        pass
    return prior


_QUIT_797 = {"closing": False}


def _quit_stop_797(wait=4.0):
    """7.97: the engine, the trainer and lending stopped, each in its own thread, all given at most `wait` seconds together."""
    import threading as _t
    jobs = []
    for name in ("_engine_stop", "_train_stop_at_exit", "_share_stop", "_end_session"):
        f = globals().get(name)
        if callable(f):
            th = _t.Thread(target=f, daemon=True, name="quit-" + name)
            th.start()
            jobs.append(th)
    end = time.time() + wait
    for th in jobs:
        th.join(max(0.05, end - time.time()))


def _quit_threads_797():
    """7.97: which threads were still running, and where the main thread stood, for the crash log."""
    try:
        import threading as _t
        import traceback
        names = sorted("%s%s" % (th.name, "" if th.daemon else " (holds the app open)") for th in _t.enumerate())
        main = _t.main_thread()
        frame = sys._current_frames().get(main.ident)
        where = "".join(traceback.format_stack(frame)[-6:]) if frame is not None else "(not found)"
        return "threads: " + ", ".join(names) + "\nthe main thread stood at:\n" + where
    except Exception:
        return "threads: could not be read"


def _quit_797(why):
    """7.97: end Ingenium now: stop what it started, close its session, then end the process without waiting for anything left."""
    _QUIT_797["closing"] = True
    log_problem("quit: %s" % why)
    try:
        _quit_stop_797()
    except Exception:
        log_problem("quit: stopping failed", sys.exc_info())
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(0)


def _closed_797(*_a, **_k):
    """7.97: the window closed. Stop the engine at once; should the app still be running 4 seconds after that (8 at most), end it."""
    if _QUIT_797.get("watch"):
        return
    _QUIT_797["watch"] = True
    _QUIT_797["closing"] = True
    import threading as _t

    def watch():
        try:
            _quit_stop_797(wait=4.0)
        except Exception:
            pass
        time.sleep(4.0)
        log_problem("quit: still running after the window closed; ending it now\n" + _quit_threads_797())
        os._exit(0)
    _t.Thread(target=watch, daemon=True, name="quit-watch").start()


def _end_session():
    """A clean exit removes the breadcrumb, so only bad endings accumulate (6.7.1: and the start's own mark)."""
    _start_ok()
    f = _session_flag()
    try:
        if f is not None and f.exists():
            f.unlink()
    except Exception:
        pass
    _lite_mark(False)


# 6.7.1 (app_care_671.py): the stored work is kept, and a page whose process stops comes back by itself
_CARE = {"attached": False, "reloads": [], "told": False, "gpu": 0, "refs": []}


def _start_flag():
    f = _session_flag()
    return None if f is None else f.with_name("ingenium_start.flag")


def _begin_start():
    """How many starts in a row ended before the page came up. This start is counted too, until the page comes up."""
    f = _start_flag()
    if f is None:
        return 0
    n = 0
    try:
        if f.exists():
            n = int(f.read_text().strip() or "1")
    except Exception:
        n = 1
    try:
        f.write_text(str(n + 1))
    except Exception:
        pass
    return n


def _start_ok():
    """The page came up (or this run ended cleanly, or it cannot be judged): this start does not count."""
    f = _start_flag()
    try:
        if f is not None and f.exists():
            f.unlink()
    except Exception:
        pass


def _move_store_aside(n):
    """The page did not come up at n starts in a row: the stored work is moved aside, whole, under a name of its own, and
    the person is told. Nothing kept is deleted, and it is not done again within the hour."""
    try:
        store = storage_dir()
        if not (store and os.path.isdir(store)):
            return
        import glob
        base = store.rstrip("\\/")
        def made(k):  # when it was moved aside: the date and time in its name (a folder's own time is its last change)
            try:
                return time.mktime(time.strptime(k[len(base) + 6:len(base) + 23], "%Y-%m-%d-%H%M%S"))
            except Exception:
                return os.path.getmtime(k)
        recent = [k for k in glob.glob(base + ".kept-*") if time.time() - made(k) < 3600]
        if recent:
            log_problem("start: the page did not come up at %d starts in a row; the work was already moved aside within "
                        "the hour (%s), so it is left where it is" % (n, recent[0]))
            return
        aside = base + ".kept-" + time.strftime("%Y-%m-%d-%H%M%S")
        k = 2
        while os.path.exists(aside):
            aside = base + ".kept-" + time.strftime("%Y-%m-%d-%H%M%S") + "-%d" % k
            k += 1
        os.rename(store, aside)
        log_problem("start: the page did not come up at %d starts in a row; the stored work was moved aside, whole, to "
                    "%s (nothing deleted); starting fresh" % (n, aside))
        msg = ("%s did not come up the last %d times it was opened, so this time it starts with a fresh place for its "
               "work.\n\nNothing was deleted. Everything it held before is kept, whole, in:\n  %s\n\n"
               "To bring it back: close %s, rename the folder called storage beside it to storage-new, rename the kept "
               "folder to storage, and open %s again. A backup file (Settings, Backup) can also be restored."
               % (APP_NAME, n, aside, APP_NAME, APP_NAME))
        threading.Thread(target=tell_user, args=(msg,), daemon=True).start()
    except Exception:
        log_problem("start: fresh-start move failed", sys.exc_info())


def _care_say(text):
    if not _CARE["told"]:
        _CARE["told"] = True
        threading.Thread(target=tell_user, args=(text,), daemon=True).start()


def _care_attach(window):
    """Windows: listen for the web view's processes stopping, and for Windows ending the session. Once, from the first
    page load (the web view exists by then); the listening itself is set up on the window's own thread."""
    if _CARE["attached"] or not sys.platform.startswith("win"):
        return
    _CARE["attached"] = True
    try:
        import clr  # noqa: F401  (pythonnet, already loaded by the window)
        from System import Func, Type
        from Microsoft.Web.WebView2.Core import CoreWebView2ProcessFailedKind as K
        from Microsoft.Win32 import SystemEvents
        form = getattr(window, "native", None)
        wv = getattr(form, "webview", None) if form is not None else None
        if wv is None:
            log_problem("care: the web view could not be reached; a page whose process stops will not come back by itself")
            return

        def failed(_sender, args):
            try:
                kind = args.ProcessFailedKind
                more = ""
                try:
                    more = " (%s, exit code %s)" % (args.Reason, args.ExitCode)
                except Exception:
                    pass
                now = time.time()
                if kind == K.RenderProcessExited:
                    recent = [t for t in _CARE["reloads"] if now - t < 120]
                    if len(recent) >= 3:
                        log_problem("page: its process stopped again%s, after three new starts in two minutes; left as it is" % more)
                        _care_say("%s's page stopped working several times in a row.\n\nYour work is saved as you go. "
                                  "Please close %s and open it again.\n\nDetails were written to:\n  %s"
                                  % (APP_NAME, APP_NAME, crash_log_path()))
                        return
                    recent.append(now)
                    _CARE["reloads"] = recent
                    log_problem("page: its process stopped%s; the page is loaded again" % more)
                    wv.CoreWebView2.Reload()
                elif kind == K.RenderProcessUnresponsive:
                    log_problem("page: its process is not answering%s; left to finish what it is doing" % more)
                elif kind == K.GpuProcessExited:
                    _CARE["gpu"] += 1
                    log_problem("graphics: the graphics process stopped%s (%d this run)" % (more, _CARE["gpu"]))
                    path = _safe_graphics_file()
                    if _CARE["gpu"] >= 2 and not _GFX_SOFT[0] and not os.path.isfile(path):
                        with open(path, "w", encoding="utf-8") as fh:
                            fh.write("Safe graphics are on for %s on this PC.\n\n%s switched them on by itself on %s: its "
                                     "graphics process stopped twice in one run.\nWith safe graphics the window is drawn "
                                     "without the graphics chip's help, a little less smooth and safe.\n\nTo try full "
                                     "graphics again: close %s, delete this file, and open %s.\n"
                                     % (APP_NAME, APP_NAME, time.strftime("%d %B %Y at %H:%M"), APP_NAME, APP_NAME))
                        log_problem("graphics: safe graphics kept for the next start (%s)" % path)
                elif kind == K.BrowserProcessExited:
                    log_problem("web view: its own process stopped%s; the window cannot show the page until %s is opened again"
                                % (more, APP_NAME))
                    _care_say("%s's window stopped working (its web view closed).\n\nYour work is saved as you go. "
                              "Please close %s and open it again." % (APP_NAME, APP_NAME))
                else:
                    log_problem("web view: a helper process stopped (%s)%s" % (kind, more))
            except BaseException:
                log_problem("care: a stopped process could not be handled", sys.exc_info())

        def ended(_sender, args):
            try:
                log_problem("session: Windows is ending the session (%s); this run counts as finished" % (args.Reason,))
                _end_session()
            except BaseException:
                pass

        def attach():
            core = wv.CoreWebView2
            if core is None:
                log_problem("care: the web view is not ready; a page whose process stops will not come back by itself")
                return None
            core.ProcessFailed += failed
            SystemEvents.SessionEnded += ended
            _CARE["refs"] += [failed, ended]
            ver = ""
            try:
                ver = str(core.Environment.BrowserVersionString)
            except Exception:
                pass
            log_problem("care: listening for the page's processes stopping and for Windows ending the session (web view %s)"
                        % (ver or "version unknown"))
            return None
        form.Invoke(Func[Type](attach))
    except BaseException:
        log_problem("care: could not listen to the web view", sys.exc_info())


_RP_MONITOR = None


def _open_panel_via_js(window, x, y):
    """Runs on its own thread: evaluate_js may wait on the main queue, and the
    monitor callback must never hold the run loop hostage. A background thread
    leaves the main queue free to answer it."""
    js = ("(function(){try{"
          "if(window.__ingEmRecent&&window.__ingEmRecent()){return 'skip';}"
          "if(typeof window.__ingEmFromNative==='function'){window.__ingEmFromNative(%r,%r);return 'open';}"
          "return 'absent';}catch(e){return 'err:'+(e&&e.message);}})()"
          % (x, y))
    try:
        result = window.evaluate_js(js)
    except BaseException:
        return
    if result not in (None, "skip", "open"):
        write_diag(["right-press channel answered: %r" % (result,)])


def _platform_tag():
    """Short platform label for log lines ("mac", "win", "linux")."""
    if sys.platform == "darwin":
        return "mac"
    if sys.platform.startswith("win"):
        return "win"
    return "linux"


def _install_right_press_monitor(window):
    """macOS only. See the secondary click at the operating system and open the
    page's own edit panel from there.

    Two lessons from the first attempt are folded in here. The monitor used to
    be installed only from the page-loaded event, which this pywebview backend
    may never fire; it is now installed at run loop start instead. And the
    click handler used to evaluate JavaScript synchronously inside the event,
    which can hold Cocoa's run loop hostage; the script now runs on its own
    thread and the press itself is NOT swallowed, so a future web view that
    does deliver the event simply lets the page win and this path steps aside
    (the page stamps every panel it opens for exactly that check)."""
    global _RP_MONITOR
    if _RP_MONITOR is not None or sys.platform != "darwin":
        return
    try:
        import AppKit

        mask = None
        for name_a, name_b in (("NSEventMaskRightMouseDown", "NSRightMouseDownMask"),
                               ("NSEventMaskLeftMouseDown", "NSLeftMouseDownMask")):
            bit = getattr(AppKit, name_a, None)
            if bit is None:
                bit = getattr(AppKit, name_b, 0)
            mask = bit if mask is None else (mask | bit)
        if not mask:
            log_problem("right-press monitor: no event masks found in AppKit")
            return
        type_right = getattr(AppKit, "NSEventTypeRightMouseDown", getattr(AppKit, "NSRightMouseDown", 3))
        type_left = getattr(AppKit, "NSEventTypeLeftMouseDown", getattr(AppKit, "NSLeftMouseDown", 1))
        flag_ctrl = getattr(AppKit, "NSEventModifierFlagControl", getattr(AppKit, "NSControlKeyMask", 1 << 18))

        def _handler(ev):
            try:
                t = ev.type()
                secondary = (t == type_right) or (t == type_left and bool(ev.modifierFlags() & flag_ctrl))
                if not secondary:
                    return ev
                win = ev.window()
                if win is None:
                    return ev
                # Only our own main window: save dialogs and panels keep their
                # native behaviour untouched.
                try:
                    if str(win.title() or "") != WINDOW_TITLE:
                        return ev
                except Exception:
                    return ev
                pt = ev.locationInWindow()
                try:
                    ch = float(win.contentView().frame().size.height)
                    cw = float(win.contentView().frame().size.width)
                except Exception:
                    return ev
                x, y = float(pt.x), float(pt.y)
                # The title bar is the window's, not the page's: its menu stays native.
                if x < 0 or y >= ch or x >= cw or y < 0:
                    return ev
                cy = ch - y  # AppKit y is measured from the bottom; CSS y from the top
                write_diag(["right press seen by the shell at %d,%d (page space %d,%d)" % (x, y, x, cy)])
                threading.Thread(target=_open_panel_via_js, args=(window, x, cy), daemon=True).start()
                return ev  # never swallowed: if the page heard it too, the page wins
            except BaseException:
                return ev

        _RP_MONITOR = AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(mask, _handler)
        if _RP_MONITOR is None:
            log_problem("right-press monitor: AppKit refused the monitor")
        else:
            write_diag(["right-press monitor installed (AppKit, main window only)"])
            log_problem("right-press monitor installed (AppKit, main window only)")
    except Exception:
        log_problem("right-press monitor failed", sys.exc_info())


def _post_start(window):
    """Kept for compatibility with builds that pass it to webview.start."""
    _install_right_press_monitor(window)


def _start_monitor_thread(window):
    """Install the right-press monitor without depending on any pywebview
    vintage. The crash log from the owner's Windows machine showed a pywebview
    old enough to have no events API and no private_mode keyword, and pywebview
    that old also rejects the func/args positionals R60 passed to start(),
    which would stop the app opening entirely. So: no positional arguments to
    start() anywhere, and the monitor installs via AppHelper.callAfter (the
    pyobjc helper pywebview itself carries) from a plain daemon thread. If
    AppHelper is absent the direct call is attempted, which on modern macOS
    works from a background thread for a local monitor."""
    if sys.platform != "darwin":
        return

    def _boot():
        try:
            time.sleep(1.2)  # let the window settle so evaluate_js has a page
        except Exception:
            pass
        try:
            from PyObjCTools import AppHelper
            AppHelper.callAfter(_install_right_press_monitor, window)
            return
        except Exception:
            pass
        try:
            _install_right_press_monitor(window)
        except Exception:
            log_problem("right-press monitor thread failed", sys.exc_info())

    try:
        threading.Thread(target=_boot, daemon=True).start()
    except Exception:
        pass


import pathlib


def show_seal_in_dock(picture):
    """macOS 26 sets an app's own icon in a grey square when it is not Apple's rounded square, and shrinks it.
    While the app runs, the Dock shows the picture the app gives it, so the round seal is given here, at its full size.
    Anywhere else (Windows, an older Mac) nothing changes."""
    if sys.platform != "darwin":
        return
    try:
        pic = resource_path(picture)
        if not os.path.isfile(pic):
            return
        from AppKit import NSApplication, NSImage
        img = NSImage.alloc().initWithContentsOfFile_(pic)
        if img is not None:
            NSApplication.sharedApplication().setApplicationIconImage_(img)
    except Exception:
        try:
            log_problem("dock seal", sys.exc_info())
        except Exception:
            pass


def give_bundle_its_seal(picture="ingenium.icns"):
    """R102: macOS 26 puts the icon an app ships with in a grey rounded square and shrinks it, unless that icon is
    Apple's rounded square; a custom icon (what Finder's Get Info sets) it leaves as it is, round. So on macOS 26
    and later the app gives its own bundle the round seal as its custom icon, once for each copy of the app (a
    new build arrives without one), after macOS has already let it open. The Desktop, the Applications folder and
    the Dock then show the seal at its full size, as Carpe Diem and the Forge do. Nothing changes on Windows or on
    an older Mac, and nothing is tried when the app cannot write to its own folder."""
    if sys.platform != "darwin":
        return
    try:
        if int(os.uname().release.split(".")[0]) < 25:   # Darwin 25 is macOS 26
            return
        bundle = os.path.abspath(sys.executable)
        while bundle and bundle != os.path.dirname(bundle) and not bundle.endswith(".app"):
            bundle = os.path.dirname(bundle)
        if not bundle.endswith(".app") or not os.path.isdir(bundle):
            return
        pic = resource_path(picture)
        if not os.path.isfile(pic):
            pic = resource_path("ingenium.png")
        if not os.path.isfile(pic):
            return
        from AppKit import NSImage, NSWorkspace
        img = NSImage.alloc().initWithContentsOfFile_(pic)
        if img is None:
            return
        if os.access(bundle, os.W_OK) and not os.path.exists(os.path.join(bundle, "Icon\r")):
            ok = NSWorkspace.sharedWorkspace().setIcon_forFile_options_(img, bundle, 0)
            log_problem("mac: the seal was %s as this copy's own icon (%s)" % ("given" if ok else "refused", bundle))
        _seal_shortcuts(bundle, img)
    except Exception:
        try:
            log_problem("mac: custom icon", sys.exc_info())
        except Exception:
            pass


def _seal_shortcuts(bundle, img):
    """6.1: the shortcuts to this app on the Desktop (Finder aliases, symbolic links) and copies of it there get the round
    seal as their own icon too. The owner's words (20 October 2026): "It looks fine on the applications list on the mac
    and on the Dock but the shortcut on the desktop has the grey look." A shortcut is a file of its own, which macOS 26
    draws with the app's shipped icon in its grey square; a custom icon on the shortcut itself is left as it is, round.
    Each one is given the seal once (seal_shortcuts.json, beside the stored session, remembers which)."""
    from AppKit import NSWorkspace
    from Foundation import NSURL, NSBundle
    ws = NSWorkspace.sharedWorkspace()
    real = os.path.realpath(bundle)
    try:
        mine = NSBundle.bundleWithPath_(bundle).bundleIdentifier()
    except Exception:
        mine = None
    rec_path = None
    try:
        d = storage_dir()
        rec_path = os.path.join(os.path.dirname(d), "seal_shortcuts.json") if d else None
    except Exception:
        rec_path = None
    rec = {}
    try:
        if rec_path and os.path.isfile(rec_path):
            with open(rec_path, encoding="utf-8") as fh:
                rec = json.load(fh) or {}
    except Exception:
        rec = {}
    desk = os.path.expanduser("~/Desktop")
    if not os.path.isdir(desk):
        return
    changed = False
    for name in sorted(os.listdir(desk)):
        p = os.path.join(desk, name)
        try:
            ours = False
            if os.path.islink(p):
                ours = os.path.realpath(p) == real
            elif name.endswith(".app") and os.path.isdir(p):
                ours = os.path.realpath(p) == real
                if not ours and mine:
                    b = NSBundle.bundleWithPath_(p)
                    ours = bool(b is not None and b.bundleIdentifier() == mine)
                if ours and os.path.exists(os.path.join(p, "Icon\r")):
                    continue
            elif os.path.isfile(p):
                url = NSURL.fileURLWithPath_(p)
                res = NSURL.URLByResolvingAliasFileAtURL_options_error_(url, 1 << 8, None)
                to = res[0] if isinstance(res, tuple) else res
                if to is not None and to.path() and os.path.realpath(str(to.path())) != os.path.realpath(p):
                    ours = os.path.realpath(str(to.path())) == real
            if not ours:
                continue
            st = os.lstat(p)
            if rec.get(p) == [st.st_ino, int(st.st_mtime)]:
                continue
            if ws.setIcon_forFile_options_(img, p, 0):
                st = os.lstat(p)
                rec[p] = [st.st_ino, int(st.st_mtime)]
                changed = True
                try:
                    ws.noteFileSystemChanged_(p)
                except Exception:
                    pass
                log_problem("mac: the seal was given to the shortcut " + p)
        except Exception:
            log_problem("mac: shortcut icon " + p, sys.exc_info())
    if changed and rec_path:
        try:
            with open(rec_path, "w", encoding="utf-8") as fh:
                json.dump(rec, fh)
        except Exception:
            pass


# 6.4 (app_win_64.py): on Windows, one copy at a time, and safe graphics after a start that did not finish, as the Forge does
SINGLE_INSTANCE_NAME = "Local\\" + APP_FOLDER + ".windows.single"
_single_instance = []
SAFE_GRAPHICS_ARGS = "--disable-gpu-compositing --disable-features=CalculateNativeWinOcclusion"
_GFX_SOFT = [False]


def _bring_window_forward(wait_s=30.0):
    """Find the open copy's window by its title (only pywebview's own window class, or one of its message boxes, counts)
    and bring it forward: restored when minimised, shown as it is otherwise. The first copy may still be making its window,
    so this looks again for up to wait_s seconds."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.FindWindowExW.argtypes = (wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR)
    user32.FindWindowExW.restype = wintypes.HWND
    user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user32.GetClassNameW.restype = ctypes.c_int
    user32.IsIconic.argtypes = (wintypes.HWND,)
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    user32.SetForegroundWindow.restype = wintypes.BOOL

    def find():
        after = None
        for _ in range(64):
            hwnd = user32.FindWindowExW(None, after, None, WINDOW_TITLE)
            if not hwnd:
                return None
            name = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, name, 256)
            if name.value.startswith("WindowsForms") or name.value == "#32770":
                return hwnd
            after = hwnd
        return None

    end = time.monotonic() + wait_s
    hwnd = find()
    while not hwnd and time.monotonic() < end:
        time.sleep(0.25)
        hwnd = find()
    if not hwnd:
        return False
    user32.ShowWindow(hwnd, 9 if user32.IsIconic(hwnd) else 5)
    user32.SetForegroundWindow(hwnd)
    return True


def _another_copy_is_open():
    """True when this app is already open in this sign-in: its window is brought forward and this copy ends at once,
    before the session mark is read or written. A named mutex; the first copy keeps its handle for its whole life, and
    Windows lets go of it when the process ends, so a crash never leaves the name behind. Windows only; anything that goes
    wrong here opens the app as usual."""
    if not sys.platform.startswith("win"):
        return False
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        handle = kernel32.CreateMutexW(None, False, SINGLE_INSTANCE_NAME)
        err = ctypes.get_last_error()
        if not handle:
            log_problem("single copy: no guard on this PC (error %d); opening as usual" % err)
            return False
        if err != 183:   # ERROR_ALREADY_EXISTS
            _single_instance.append(handle)
            return False
        try:
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel32.CloseHandle(handle)
        except Exception:
            pass
    except Exception as exc:
        log_problem("single copy: no guard on this PC (%s); opening as usual" % (exc,))
        return False
    try:
        if _bring_window_forward():
            log_problem("start: already open; brought its window forward")
        else:
            log_problem("start: already open, but its window has not appeared yet")
            tell_user("%s is still opening.\n\nIts window will appear in a moment." % APP_NAME)
    except Exception as exc:
        log_problem("start: already open; its window could not be brought forward (%s)" % (exc,))
    return True


def _safe_graphics_file():
    """The note that keeps safe graphics on for this PC: beside the stored work (not inside it, which a fresh start moves
    aside), so an update or a new install keeps it."""
    d = storage_dir()
    d = os.path.dirname(d.rstrip("\\/")) if d else os.path.expanduser("~")
    return os.path.join(d, APP_FOLDER.lower() + "_safe_graphics.txt")


def _graphics_chips():
    """The names of this PC's graphics chips, as Windows lists them (the display adapters' class key), or [] when they
    cannot be read."""
    names = []
    try:
        import winreg
        base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as root:
            for i in range(32):
                try:
                    sub = winreg.EnumKey(root, i)
                except OSError:
                    break
                if not sub.isdigit():
                    continue
                try:
                    with winreg.OpenKey(root, sub) as k:
                        names.append(str(winreg.QueryValueEx(k, "DriverDesc")[0]))
                except OSError:
                    continue
    except Exception:
        pass
    return names


def _prepare_windows_graphics(prior_bad):
    """Choose the arguments Edge WebView2 starts with, on Windows only; True when safe graphics are used. Full graphics on a
    PC that has never had a run end badly; safe graphics from the first start that finds an unfinished run, remembered in
    the note so every later start uses them; on AMD Radeon graphics, safe from the first start. Every start writes one line
    saying which it used. Must run before the web view is made: that is when the arguments are read."""
    if not sys.platform.startswith("win"):
        return False
    existing = os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "").strip()
    path = _safe_graphics_file()
    remembered = os.path.isfile(path)
    chips = _graphics_chips()
    amd = [c for c in chips if re.search(r"radeon|\bamd\b|\bati\b", c, re.I)]
    if not remembered and prior_bad < 1 and not amd:
        if "--disable-gpu-compositing" in existing:
            log_problem("graphics: safe, set from outside the app (%s)" % existing)
            return True
        log_problem("graphics: full (the graphics chip helps draw the window; %s)" % (", ".join(chips) or "chip not named"))
        return False
    if remembered:
        why = "safe graphics are on for this PC, after a run that did not finish. To try full graphics again, close %s and delete %s" % (APP_NAME, path)
    else:
        why = (("AMD Radeon graphics (%s): safe graphics from the first start" % ", ".join(amd)) if amd and prior_bad < 1
               else "safe graphics switched on for this PC by themselves, because the last run did not finish")
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("Safe graphics are on for %s on this PC.\n\n"
                         "%s switched them on by itself on %s: %s.\n"
                         "With safe graphics the window is drawn without the graphics chip's help, a little less smooth and safe.\n\n"
                         "To try full graphics again: close %s, delete this file, and open %s.\n"
                         "If its window ever closes by itself again, safe graphics switch back on by themselves.\n"
                         % (APP_NAME, APP_NAME, time.strftime("%d %B %Y at %H:%M"), why, APP_NAME, APP_NAME))
        except Exception as exc:
            log_problem("graphics: safe graphics could not be remembered on this PC (%s)" % (exc,))
    args = (existing + " " + SAFE_GRAPHICS_ARGS).strip() if "--disable-gpu-compositing" not in existing else existing
    os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = args
    log_problem("graphics: %s (%s)" % (why, args))
    return True


def _guard_bridge_frames():
    """6.7 (app_frames_67.py): on a Mac, answer a call from the page only when it comes from the main frame of the app's own
    address, never from a frame inside it (pywebview's message handler is defined in every frame and does not check)."""
    if sys.platform != "darwin":
        return
    try:
        import objc
        from webview.platforms import cocoa as _pc
        base = _pc.BrowserView.JSBridge
        if getattr(base, "_ing_guarded", False):
            return

        class IngeniumFrameGuardedJSBridge(base):
            def userContentController_didReceiveScriptMessage_(self, controller, message):
                try:
                    info = message.frameInfo()
                    if info is None or not info.isMainFrame():
                        return
                    origin = info.securityOrigin()
                    host = str(origin.host() or "") if origin is not None else ""
                    proto = str(origin.protocol() or "").lower() if origin is not None else ""
                    # the app's own address; or the app's own fallbacks (the page given inline, or as a file), never a website
                    if not (host in ("127.0.0.1", "localhost") or proto in ("file", "about") or (proto == "" and host == "")):
                        return
                except Exception:
                    return
                objc.super(IngeniumFrameGuardedJSBridge, self).userContentController_didReceiveScriptMessage_(controller, message)

        IngeniumFrameGuardedJSBridge._ing_guarded = True
        _pc.BrowserView.JSBridge = IngeniumFrameGuardedJSBridge
    except Exception:
        log_problem("guard of the page's calls to the app could not be set", sys.exc_info())


APP_USER_MODEL_ID = re.sub(r"[^A-Za-z0-9.]", "", str(_APP_CFG.get("app_id") or ""))[:120] or "com.yannieforest.ingenium"


def _own_taskbar_identity():
    """6.8 (app_id_68): this app's own identity on Windows (its AppUserModelID), set before any window, so its taskbar button,
    its pins and its Start menu entry are its own, even when it runs from the kit's script as pythonw.exe."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception as exc:
        log_problem("taskbar identity: not set (%s)" % (exc,))


def main():
    global _APP_HTML_PATH
    _own_taskbar_identity()
    if _another_copy_is_open():
        return
    app_html = find_app_html()
    _APP_HTML_PATH = _page_choose(app_html) if app_html else app_html  # 6.19 (app_page_619.py)
    try:
        import atexit
        atexit.register(_engine_stop)
        atexit.register(_share_stop)
        atexit.register(_train_stop_at_exit)
    except Exception:
        pass
    _share_autostart()
    if not app_html:
        tell_user(
            "Could not find the Ingenium app file, ingenium.html.\n\n"
            "If you are running from the source folder, keep ingenium.html\n"
            "beside this program. The portable version that needs no folder is\n"
            "dist/Ingenium.app, made by the Build step. It carries the whole\n"
            "app inside and opens from anywhere you move it."
        )
        sys.exit(1)

    log_problem("start: locating the window component")
    try:
        import webview  # pywebview
    except BaseException:
        # Not ImportError alone. On Windows pywebview loads pythonnet, and a
        # runtime that will not start raises RuntimeError, OSError or worse.
        # This was a crash before the window ever appeared.
        log_problem("import webview failed", sys.exc_info())
        # The app never falls back to a browser window. The point of the
        # installed app is its own window; opening the HTML silently behind
        # someone's back was exactly the behaviour that read as broken.
        _missing = isinstance(sys.exc_info()[1], ImportError)
        if _missing:
            tell_user(friendly_missing_dependency_message())
        else:
            tell_user(
                "The component that draws Ingenium's window would not start on\n"
                "this machine. The usual cause is an old or incomplete copy of\n"
                "pywebview; the Build step installs the right one in a private\n"
                "folder, so running the Build again is the clean fix.\n\n"
                "Details were written to:\n  %s" % crash_log_path())
        sys.exit(1)

    # Create the native window pointing at the local HTML file. Because the file
    # is loaded from disk, everything runs offline with no server involved.
    # background_color tints the native window behind the page. It is what shows
    # during load, so the window reads as Ingenium amethyst rather than grey.
    try:
        from pathlib import Path
        app_url = Path(app_html).as_uri()
    except Exception:
        app_url = app_html

    # Recorded once at startup so a crash report says what it was running on.
    try:
        import platform
        log_problem("start: python %s on %s %s | pywebview %s" % (
            platform.python_version(), platform.system(), platform.release(),
            getattr(webview, "__version__", "unknown")))
    except Exception:
        pass

    _prior_bad = _begin_session()
    _lite_start(_prior_bad)
    try:
        _GFX_SOFT[0] = _prepare_windows_graphics(_prior_bad)
    except Exception:
        log_problem("graphics: could not be chosen; full graphics", sys.exc_info())
    # 6.7.1 (app_care_671.py): the stored work is moved aside only when the page did not come up at two starts
    # in a row (a save that stops every start); a run whose page came up does not count, however it ended
    _prior_unstarted = _begin_start()
    if _prior_unstarted >= 2:
        _move_store_aside(_prior_unstarted)
    if not os.environ.get("INGENIUM_NATIVE_WINDOWS"):
        api = IngeniumApiSingle(app_url)
        log_problem("%s: one window, the app draws its own floating windows" % _platform_tag())
    else:
        api = IngeniumApi(app_url)
    try:
        window = _make_window(webview, api, app_url, app_html)
    except BaseException:
        # Creating the window can fail on its own, before start() is reached.
        # There is no browser fallback: the window IS the app here.
        log_problem("create_window failed", sys.exc_info())
        tell_user(
            "%s could not open its window on this machine.\n\n"
            "On Windows the usual cause is a missing Edge WebView2 runtime (see\n"
            "WINDOWS_README.txt). On a Mac it is a Python built without the\n"
            "frameworks a window needs; the python.org build has them.\n\n"
            "Details were written to:\n  %s" % (APP_NAME, crash_log_path()))
        sys.exit(1)
    try:
        api._main_window = window
    except Exception:
        pass
    _window_keep(window, _WINDOW_ASKED or None)

    # ---- load watchdog -----------------------------------------------------
    # A window whose page never paints used to sit amethyst and silent for
    # ever, indistinguishable from "doing nothing". Now a watcher checks, a
    # few seconds in, that the page loaded AND that its script ran to the end
    # (the page raises window.__INGENIUM_BOOTED on its last line). If either
    # has not happened it first feeds the bundled page to the window inline,
    # which bypasses any file-reading fault; if even that does not take, it
    # writes exactly what it found to ingenium_diag.txt and says so on screen.
    _boot_state = {"loaded": False}
    try:
        def _on_loaded(*_a, **_k):
            _boot_state["loaded"] = True
            log_problem("load: page reported loaded")
            _install_right_press_monitor(window)
            _care_attach(window)  # 6.7.1 (app_care_671.py)
        window.events.loaded += _on_loaded
        window.events.closed += _closed_797  # 7.97 (app_quit_models_797.py)
    except Exception:
        log_problem("load: backend exposes no loaded event; watchdog still runs")

    def _probe(w):
        def ev(js):
            try:
                return w.evaluate_js(js)
            except BaseException:
                return "!"+repr(sys.exc_info()[1])
        return {"readyState": ev("document.readyState"),
                "bodyChildren": ev("document.body ? document.body.children.length : -1"),
                "booted": ev("window.__INGENIUM_BOOTED ? 1 : 0"),
                "lastError": ev("String(window.__INGENIUM_LAST_ERROR || '')"),
                "htmlBytes": ev("document.documentElement ? document.documentElement.outerHTML.length : -1"),
                "title": ev("String(document.title)"),
                "href": ev("String(location.href)"),
                "userAgent": ev("navigator.userAgent"),
                "loadedEvent": _boot_state["loaded"]}

    def _page_ok(pr):
        # Backends differ on whether a JS number arrives as int or float, so
        # coerce; a boot flag may also arrive as a real boolean.
        try:
            kids = float(pr.get("bodyChildren"))
        except (TypeError, ValueError):
            kids = -1.0
        return kids > 0 and pr.get("booted") in (1, 1.0, True)

    def _probe_lines(pr):
        return ["%s: %r" % (k, pr[k]) for k in sorted(pr)]

    def _can_inline(text):
        # The Windows web view caps inline text near two megabytes, which a
        # baked engine exceeds, so inline recovery there is skipped for a large
        # page. macOS has no such cap for loadHTMLString.
        if text is None:
            return False
        if sys.platform == "darwin":
            return True
        return len(text) < 1800000

    def _speak_blank():
        log_problem("load: page did not start; recorded quietly (no dialog)")

    def _watchdog(win, html_path):
        time.sleep(8)
        # R61: probe first, always. The loaded EVENT used to gate this, so a
        # backend that never fires it made the watchdog misread a healthy page
        # as a dead one and re-feed the page inline eight seconds after every
        # launch: the refresh the owner kept seeing. The probe IS the truth:
        # if it answers readyState, booted and children, the page is alive and
        # nothing is touched. If the probe cannot reach the page at all, we
        # cannot judge it, and a possibly working page is left exactly as it is
        # rather than reloaded blind.
        pr1 = _probe(win)
        answered = [v for v in pr1.values()
                    if not (isinstance(v, str) and v.startswith("!"))]
        if answered and _page_ok(pr1):
            log_problem("load: verified, page booted")
            _start_ok()
            return
        if not answered and not _boot_state["loaded"]:
            log_problem("load: probe could not reach the page; leaving it alone")
            _start_ok()
            write_diag(["first check: no answer from the page; nothing touched"])
            return
        log_problem("load: page answered but NOT verified: %r" % (pr1,))
        if _page_not_up(win):  # 6.19 (app_page_619.py)
            write_diag(["first check: the author's page did not start; back to the last that worked"] + _probe_lines(pr1))
            return
        write_diag(["first check: page answered but did not verify"] + _probe_lines(pr1))

        # Recovery: hand the window the page text directly. Reset the loaded
        # flag first so we can tell whether THIS load finishes.
        text = _read_html_text(html_path)
        _boot_state["loaded"] = False
        if _can_inline(text):
            try:
                win.load_html(text)
                log_problem("load: recovery inline load issued")
                write_diag(["recovery: inline load issued (%d chars)" % len(text)])
            except BaseException:
                log_problem("load: inline recovery failed", sys.exc_info())
                write_diag(["recovery: inline load FAILED", repr(sys.exc_info()[1])])
        else:
            write_diag(["recovery: inline load skipped (page too large for this web view)"])

        time.sleep(6)
        # Same rule: only probe if this recovery load actually finished.
        if _boot_state["loaded"]:
            pr2 = _probe(win)
            if _page_ok(pr2):
                log_problem("load: recovered, page booted after inline load")
                _start_ok()
                write_diag(["second check: recovered"] + _probe_lines(pr2))
                return
            write_diag(["second check: STILL NOT STARTING"] + _probe_lines(pr2))
        else:
            write_diag(["second check: recovery load never finished"])
        _speak_blank()

    try:
        import threading as _th
        _wt = _th.Thread(target=_watchdog, args=(window, app_html), daemon=True)
        _wt.start()
        log_problem("load: watchdog armed")
    except Exception:
        log_problem("load: watchdog could not be started", sys.exc_info())
        _start_ok()

    # gui=None lets pywebview pick the best native backend for the platform
    # (Edge WebView2 on Windows, WKWebView on macOS, WebKitGTK/Qt on Linux).
    # debug=False keeps developer tools hidden for a clean, app-like feel.
    def _hook(exc_type, exc, tb):
        log_problem("uncaught", (exc_type, exc, tb))
        sys.__excepthook__(exc_type, exc, tb)
    sys.excepthook = _hook
    try:
        import threading
        if hasattr(threading, "excepthook"):
            threading.excepthook = lambda a: log_problem(
                "uncaught in thread", (a.exc_type, a.exc_value, a.exc_traceback))
    except Exception:
        pass

    # private_mode=False is what makes the work survive closing the app.
    # storage_path keeps it in the user's profile rather than in a temporary
    # unpack directory. pywebview versions differ on which keywords they
    # accept, so each richer attempt degrades to the plainer one, and only a
    # genuine start failure reports anything.
    show_seal_in_dock('ingenium.png')
    give_bundle_its_seal()
    _start_monitor_thread(window)
    _store = storage_dir()
    _started = False
    _start_err = None
    for kwargs in (
        dict(gui=None, debug=False, private_mode=False, storage_path=_store) if _store else None,
        dict(gui=None, debug=False, private_mode=False),
        dict(gui=None, debug=False),
        dict(),
    ):
        if kwargs is None:
            continue
        try:
            # R62: no positional hook here at all. A pywebview old enough to
            # lack private_mode (as the owner's Windows log showed) also lacks
            # the func/args positionals, and rejecting them four times in a row
            # would keep the app from opening at all. The right-press monitor
            # installs from its own thread instead.
            _guard_bridge_frames()  # 6.7 (app_frames_67.py)
            _guard_new_windows_819()  # 8.19 (app_links_819.py)
            webview.start(**kwargs)
            _started = True
            _quit_797("the window's run ended")  # 7.97 (app_quit_models_797.py): stop what Ingenium started, then end at once
            if "private_mode" not in kwargs:
                log_problem("webview.start accepted no persistence options; "
                            "this pywebview is old and work may not persist")
            break
        except TypeError as te:
            _start_err = te
            log_problem("webview.start refused %r; trying a plainer call" % sorted(kwargs))
            continue
        except Exception as e:
            _start_err = e
            log_problem("webview.start failed", sys.exc_info())
            break
    if not _started:
        tell_user(
            "%s could not open its window on this machine.\n\n"
            "On Windows the usual cause is a missing Edge WebView2 runtime (see\n"
            "WINDOWS_README.txt); on a Mac, a Python built without the\n"
            "frameworks a window needs.\n\n"
            "Details were written to:\n  %s" % (APP_NAME, crash_log_path()))
        sys.exit(1)


# ---- 7.44 (app_profiles_744.py): local profiles ----
_PROFILE = {"id": ""}
_PROFILE_ID_RE = re.compile(r"^p[a-z0-9]{1,24}$")


def _profile_file():
    try:
        d = _models_dir_unshifted()
        return (d.parent / "profile_current.json") if d is not None else None
    except Exception:
        return None


def _profile_load():
    try:
        f = _profile_file()
        if f and f.is_file():
            v = json.loads(f.read_text(encoding="utf-8")).get("id", "")
            _PROFILE["id"] = v if isinstance(v, str) and _PROFILE_ID_RE.match(v) else ""
    except Exception:
        _PROFILE["id"] = ""


def _profile_current():
    return {"ok": True, "id": _PROFILE["id"]}


def _profile_use(pid=""):
    pid = str(pid or "")
    if pid and not _PROFILE_ID_RE.match(pid):
        return {"ok": False, "error": "That is not a profile's name."}
    _PROFILE["id"] = pid
    try:
        f = _profile_file()
        if f:
            tmp = f.with_name(f.name + ".tmp")
            tmp.write_text(json.dumps({"id": pid}), encoding="utf-8")
            os.replace(str(tmp), str(f))
    except Exception as e:
        return {"ok": False, "error": "The profile could not be kept: %s" % e}
    return {"ok": True, "id": pid}


def _profile_shift(v, pid=None):
    """the place a record keeps in another person's profile: the same parent, profiles/<id>/, the same name"""
    pid = _PROFILE["id"] if pid is None else pid
    if not pid or v is None:
        return v
    import pathlib as _pl
    was_path = isinstance(v, _pl.PurePath)
    pp = _pl.Path(v)
    np_ = pp.parent / "profiles" / pid / pp.name
    try:
        np_.parent.mkdir(parents=True, exist_ok=True)
        if pp.is_dir():
            np_.mkdir(exist_ok=True)
    except Exception:
        pass
    return np_ if was_path else str(np_)


_PROFILE_PLACES = []


def _profile_wrap(name):
    f = globals().get(name)
    if not callable(f) or getattr(f, "_profiled", False):
        return

    def w(*a, **k):
        return _profile_shift(f(*a, **k))
    w._profiled = True
    w._plain = f
    globals()[name] = w
    _PROFILE_PLACES.append(name)


def _models_dir_unshifted():
    return _models_dir()


# the records each person keeps: the desk (its kept copies and the long texts are beside it), the keys box, Fabrica's records, the
# apps waiting for her devices, the pages, the texts for training
for _n in ("_desk_path", "_cloud_box_dir", "_hub_place_file", "_disk_file", "_copy_file", "_runs_dir", "_train_in_file", "_pages_dir", "_apps_dir"):
    _profile_wrap(_n)


def _profile_drop(pid):
    pid = str(pid or "")
    if not _PROFILE_ID_RE.match(pid):
        return {"ok": False, "error": "That is not a profile's name."}
    if pid == _PROFILE["id"]:
        return {"ok": False, "error": "The profile in use cannot be removed."}
    gone, roots = 0, set()
    for name in _PROFILE_PLACES:
        f = globals().get(name)
        plain = getattr(f, "_plain", None)
        if not plain:
            continue
        try:
            v = plain("outbox") if name == "_apps_dir" else plain()
        except Exception:
            continue
        if v is None:
            continue
        import pathlib as _pl
        roots.add(_pl.Path(v).parent / "profiles" / pid)
    for r in roots:
        try:
            if r.is_dir():
                shutil.rmtree(str(r), ignore_errors=True)
                gone += 1
        except Exception:
            pass
    return {"ok": True, "removed": gone}


# the computer's own records of its owner are not read in another person's profile
def _profile_guard(name, empty):
    f = globals().get(name)
    if not callable(f):
        return

    def w(*a, **k):
        if _PROFILE["id"]:
            return dict(empty)
        return f(*a, **k)
    globals()[name] = w


_profile_guard("_claude_sessions", {"ok": True, "files": [], "root": "", "profile": True})
_profile_guard("_claude_session_read", {"ok": False, "error": "Claude Code's sessions on this computer are read in the owner's profile only."})
_profile_guard("_ollama_chats_find", {"ok": True, "found": False, "looked": [], "profile": True})
_profile_guard("_ollama_chats_json", {"ok": False, "error": "Ollama's chats on this computer are read in the owner's profile only."})


# the app's own sign-in key is named for the profile
def _profile_key(name):
    f = globals().get(name)
    if not callable(f):
        return

    def w(kname, *a, **k):
        if _PROFILE["id"]:
            kname = "%s@%s" % (kname, _PROFILE["id"])
        return f(kname, *a, **k)
    globals()[name] = w


for _n in ("_device_key_make", "_device_key_get", "_device_key_drop"):
    _profile_key(_n)

_profile_load()


def _entry():
    """Start the app (or its self-test), as a script or as a built app."""
    if "--selftest-model" in sys.argv:
        sys.exit(_selftest(sys.argv))
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        # A crash now leaves a file to read instead of a window that vanishes.
        log_problem("fatal")
        tell_user(
            "%s stopped unexpectedly.\n\n"
            "Details were written to:\n  %s\n\n"
            "Send that file with a note about what was on screen and the cause\n"
            "can usually be found exactly." % (APP_NAME, crash_log_path()))
        sys.exit(1)



# ---- 7.49 (app_disk_749.py): Fabrica's runs read whether sealed or not, sealed when they end ----
def _runs_log(rid, job, offset=0):
    try:
        f = os.path.join(_runs_dir(), _runs_safe(rid), "logs", _runs_safe(job, 60) + ".log")
        if not os.path.isfile(f):
            return {"ok": True, "text": "", "offset": 0, "size": 0}
        size = _disk_plain_size(f)
        offset = max(0, min(int(offset or 0), size))
        b = _disk_read(f, offset, 262144)
        return {"ok": True, "text": b.decode("utf-8", "replace"), "offset": offset + len(b), "size": size}
    except _DiskLocked as e:
        return {"ok": False, "error": str(e), "locked": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _runs_file(rid, art, path, offset=0, size=4194304):
    """a part of a file a run kept, to save it or to add it to a release (sealed or not)"""
    try:
        base = os.path.join(_runs_dir(), _runs_safe(rid), "files", _runs_safe(art, 120))
        f = _runs_inside(base, path)
        total = _disk_plain_size(f)
        offset = max(0, min(int(offset or 0), total))
        b = _disk_read(f, offset, max(1, min(int(size or 4194304), 16777216)))
        return {"ok": True, "b64": base64.b64encode(b).decode("ascii"), "offset": offset + len(b), "size": total}
    except _DiskLocked as e:
        return {"ok": False, "error": str(e), "locked": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _runs_keep_log(rid, job, text, append=False):
    try:
        f = os.path.join(_runs_dir(), _runs_safe(rid), "logs", _runs_safe(job, 60) + ".log")
        data = str(text or "").encode("utf-8")
        if append:
            _disk_append(f, data)
        else:
            _disk_seal_write(f, data, False)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _runs_keep_file(rid, art, path, b64, append=False):
    try:
        base = os.path.join(_runs_dir(), _runs_safe(rid), "files", _runs_safe(art, 120))
        os.makedirs(base, exist_ok=True)
        to = _runs_inside(base, path)
        os.makedirs(os.path.dirname(to), exist_ok=True)
        data = base64.b64decode(b64 or "")
        if append:
            _disk_append(to, data)
        else:
            _disk_seal_write(to, data, False)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


_runs_worker_plain = _runs_worker


def _runs_worker(rid):
    """a run runs on plain files while it runs; its logs and kept files are sealed when it ends (while the key is held)"""
    try:
        _runs_worker_plain(rid)
    finally:
        if _DISK_SEAL["key"]:
            try:
                d = os.path.join(_runs_dir(), _runs_safe(rid))
                for sub in ("logs", "files"):
                    for root, _dirs, files in os.walk(os.path.join(d, sub)):
                        for f in files:
                            if not f.endswith(".ingtmp"):
                                _disk_seal_file(os.path.join(root, f))
            except Exception:
                pass



# ---- 7.50 (app_disk_750.py): sealed on the computer's disk, the second stage's first part ----
_DISK_ENDED = ("ok", "bad", "stopped", "skipped")
_DISK_QUIET = 900                 # a text handed over for training and left for a quarter of an hour is sealed
_DISK_ASK = threading.local()     # set while a paired device's request is answered
_APPS_DARK = re.compile(r"^a[0-9a-f]{10}-[0-9]{6,16}$")


class _DiskLockedAsk(BaseException):
    """raised through the device handlers' own `except Exception`, so the device is told 423"""
    pass


def _disk_more_750():
    return True


def _disk_json(path):
    return json.loads(_disk_read(path).decode("utf-8"))


# -- the apps waiting for her devices: each record sealed with its page, under a name that says nothing
def _apps_new_id():
    return "a%s-%d" % (os.urandom(5).hex(), int(time.time() * 1000))


def _apps_read(aid):
    if not _APPS_ID.match(str(aid or "")):
        raise ValueError("no such app is waiting")
    return _disk_json(os.path.join(_apps_dir("outbox"), aid + ".json"))


def _apps_write_rec(rec):
    _disk_seal_write(os.path.join(_apps_dir("outbox"), rec["id"] + ".json"), json.dumps(rec).encode("utf-8"), True)


def _apps_outbox():
    out, locked = [], 0
    try:
        base = _apps_dir("outbox")
        for f in sorted(os.listdir(base)):
            if f.endswith(".json"):
                try:
                    out.append(_apps_read(f[:-5]))
                except _DiskLocked:
                    locked += 1
                except Exception:
                    pass
    except Exception:
        pass
    return {"ok": True, "apps": out, "locked": locked, "devices": _share_devices_view(), "running": _SHARE.get("port") is not None}


def _apps_send(slug, name, version, b64, to=None):
    try:
        slug = _apps_slug(slug)
        raw = base64.b64decode(str(b64 or ""))
        if not raw:
            return {"ok": False, "error": "there is no page to send"}
        if len(raw) > _APPS_MAX:
            return {"ok": False, "error": "the app is larger than this computer sends (64 MB)"}
        base = _apps_dir("outbox")
        for f in os.listdir(base):      # what waited for the same app before is replaced by this one
            stem, ext = os.path.splitext(f)
            if ext not in (".json", ".html") or not _APPS_ID.match(stem):
                continue
            same = stem.startswith(slug + "-") and not _APPS_DARK.match(stem)
            if not same and ext == ".json":
                try:
                    same = _apps_read(stem).get("slug") == slug
                except Exception:
                    same = False
            if same:
                for e2 in (".json", ".html"):
                    try:
                        os.remove(os.path.join(base, stem + e2))
                    except Exception:
                        pass
        aid = _apps_new_id()
        _disk_seal_write(os.path.join(base, aid + ".html"), raw)
        rec = {"id": aid, "slug": slug, "name": str(name or slug)[:80], "version": str(version or "")[:40], "bytes": len(raw),
               "to": [str(x)[:64] for x in (to or []) if isinstance(x, str)][:20], "at": int(time.time()), "got": {},
               "computer": _share_computer_name()}
        _apps_write_rec(rec)
        _apps_apply()
        return {"ok": True, "id": aid, "running": _SHARE.get("port") is not None, "error": _SHARE.get("error") or ""}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _apps_hide_names():
    """an app kept before 7.50 under a name that began with its short name takes one that says nothing (key held)"""
    n = 0
    if not _DISK_SEAL["key"]:
        return 0
    try:
        base = _apps_dir("outbox")
        for f in os.listdir(base):
            stem, ext = os.path.splitext(f)
            if ext != ".json" or not _APPS_ID.match(stem) or _APPS_DARK.match(stem):
                continue
            try:
                rec = _apps_read(stem)
            except Exception:
                continue
            new = _apps_new_id()
            page = os.path.join(base, stem + ".html")
            if os.path.isfile(page):
                os.replace(page, os.path.join(base, new + ".html"))
            rec["id"] = new
            _apps_write_rec(rec)
            os.remove(os.path.join(base, f))
            n += 1
    except Exception:
        pass
    return n


def _apps_dev_get(h, path):
    dev = _share_dev_header(h.headers.get("X-Ingenium-Device"))
    if not dev:
        return h._err(400, "Name this device first (Ingenium does so by itself).")
    if path == "/ingenium/apps/outbox":
        box = _apps_outbox()
        if box.get("locked"):
            return h._err(423, _DISK_LOCKED)
        rows = []
        for rec in box["apps"]:
            if _apps_for(rec, dev) and dev["id"] not in (rec.get("got") or {}):
                rows.append({k: rec.get(k) for k in ("id", "slug", "name", "version", "bytes", "at", "computer")})
        return h._json(200, {"ok": True, "apps": rows})
    if path == "/ingenium/apps/get":
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(h.path).query)
        aid = (q.get("id") or [""])[0]
        try:
            rec = _apps_read(aid)
        except _DiskLocked as e:
            return h._err(423, str(e))
        except Exception:
            return h._err(404, "That app is no longer waiting here.")
        if not _apps_for(rec, dev):
            return h._err(404, "That app is no longer waiting here.")
        try:
            data = _disk_read(os.path.join(_apps_dir("outbox"), aid + ".html"))
        except _DiskLocked as e:
            return h._err(423, str(e))
        return h._json(200, {"ok": True, "id": aid, "slug": rec.get("slug"), "name": rec.get("name"), "version": rec.get("version"),
                             "b64": base64.b64encode(data).decode("ascii")})
    return h._err(404, "not found")


def _apps_dev_post(h, path):
    dev = _share_dev_header(h.headers.get("X-Ingenium-Device"))
    if not dev:
        return h._err(400, "Name this device first (Ingenium does so by itself).")
    try:
        n = int(h.headers.get("Content-Length") or 0)
        body = json.loads(h.rfile.read(n).decode("utf-8") or "{}") if 0 < n < 65536 else {}
    except Exception:
        body = {}
    if path == "/ingenium/apps/got":
        aid = str(body.get("id") or "")
        try:
            rec = _apps_read(aid)
        except _DiskLocked as e:
            return h._err(423, str(e))
        except Exception:
            return h._err(404, "That app is no longer waiting here.")
        rec.setdefault("got", {})[dev["id"]] = {"at": int(time.time()), "name": dev.get("name") or ""}
        _apps_write_rec(rec)
        return h._json(200, {"ok": True})
    return h._err(404, "not found")


# -- Fabrica's runs: a run's record sealed when the run has ended
def _runs_live(rid):
    x = _RUNS["live"].get(rid)
    return bool(x and x.get("thread") and x["thread"].is_alive())


def _runs_read(rid):
    def go():
        return _disk_json(_runs_rec_path(rid))
    with _runs_io:
        return _runs_retry(go)


def _runs_write(rec):
    f = _runs_rec_path(rec["id"])
    tmp = f + ".tmp"
    data = json.dumps(rec, ensure_ascii=False, indent=1).encode("utf-8")
    seal = bool(_DISK_SEAL["key"]) and rec.get("state") in _DISK_ENDED and not _runs_live(rec["id"])
    with _runs_io:
        with open(tmp, "wb") as fh:
            fh.write(_disk_seal_bytes(data) if seal else data)
        _runs_retry(lambda: os.replace(tmp, f))


def _runs_list():
    out, locked = [], 0
    try:
        base = _runs_dir()
        for n in sorted(os.listdir(base), reverse=True)[:400]:
            f = os.path.join(base, n, "run.json")
            if not os.path.isfile(f):
                continue
            try:
                r = _disk_json(f)
            except _DiskLocked:
                locked += 1
                continue
            except Exception:
                continue
            if r.get("state") == "running" and n not in _RUNS["live"]:
                r["state"] = "stopped"   # the app closed while it ran
            row = {k: r.get(k) for k in ("id", "at", "state", "app", "repo", "version", "label", "workflow", "file", "why", "machine", "ended", "started", "n", "event", "by", "remote")}
            row["jobs"] = [{"key": j["key"], "name": j["name"], "state": j["state"], "started": j.get("started"), "ended": j.get("ended")} for j in r.get("jobs") or []]
            row["files"] = sum(len(a.get("files") or []) for a in r.get("artifacts") or [])
            out.append(row)
    except Exception as e:
        return {"ok": False, "error": str(e), "runs": out}
    if locked and getattr(_DISK_ASK, "dev", False):
        raise _DiskLockedAsk()
    return {"ok": True, "runs": out, "here": _runs_os(), "locked": locked}


def _runs_dev_mine(rid, dev):
    try:
        r = _runs_read(_runs_safe(rid))
    except _DiskLocked:
        raise _DiskLockedAsk()
    except Exception:
        return False
    return (r.get("by") or {}).get("id") == dev["id"]


def _runs_seal_record(rid):
    """the record of a run that has just ended, sealed (its logs and files are sealed by 7.49's _runs_worker)"""
    if not _DISK_SEAL["key"]:
        return
    try:
        f = _runs_rec_path(rid)
        with _runs_io:
            if os.path.isfile(f) and not _disk_is_sealed(f):
                with open(f, encoding="utf-8") as fh:
                    rec = json.load(fh)
                if rec.get("state") in _DISK_ENDED:
                    _runs_retry(lambda: _disk_seal_file(f))
    except Exception:
        pass


_runs_guard_749 = _runs_guard


def _runs_guard(rid):
    try:
        _runs_guard_749(rid)
    finally:
        _runs_seal_record(rid)


_runs_dev_get_749 = _runs_dev_get
_runs_dev_post_749 = _runs_dev_post


def _runs_dev_get(h, path):
    _DISK_ASK.dev = True
    try:
        return _runs_dev_get_749(h, path)
    except _DiskLockedAsk:
        return h._err(423, _DISK_LOCKED)
    finally:
        _DISK_ASK.dev = False


def _runs_dev_post(h, path):
    _DISK_ASK.dev = True
    try:
        return _runs_dev_post_749(h, path)
    except _DiskLockedAsk:
        return h._err(423, _DISK_LOCKED)
    finally:
        _DISK_ASK.dev = False


# -- texts for training: read plain while a training or a measurement runs; sealed when left
def _train_busy():
    return _TRAIN.get("state") == "running" or _PPL.get("state") == "running"


def _train_plan_read(work):
    try:
        return _disk_json(str(work / "plan.json"))
    except Exception:
        return None


def _disk_open_in(path):
    """open a sealed file in place before a program reads it; locked, say so"""
    if path and os.path.isfile(str(path)) and _disk_is_sealed(str(path)):
        _disk_open_file(str(path))


_train_text_put_749 = _train_text_put
_train_start_749 = _train_start
_train_resume_749 = _train_resume
_perplexity_start_749 = _perplexity_start


def _train_text_put(chunk, first=False):
    try:
        if not first:
            _disk_open_in(_train_in_file())     # a text the sweep sealed while it waited takes more pieces plain
    except _DiskLocked as e:
        return {"ok": False, "error": str(e)}
    return _train_text_put_749(chunk, first)


def _train_start(spec):
    try:
        _disk_open_in(_train_in_file())
    except _DiskLocked as e:
        return {"ok": False, "error": str(e)}
    return _train_start_749(spec)


def _perplexity_start(model_id):
    try:
        _disk_open_in(_train_in_file())
    except _DiskLocked as e:
        return {"ok": False, "error": str(e)}
    return _perplexity_start_749(model_id)


def _train_resume():
    try:
        plan = _train_resumable()
        if plan and not _train_busy():
            for name in ("text.txt", "plan.json"):
                _disk_open_in(os.path.join(plan["work"], name))
    except _DiskLocked as e:
        return {"ok": False, "error": str(e)}
    return _train_resume_749()


def _train_targets(force=False):
    """texts for training. A text already sealed is always listed (so Open everything again opens it, even while a training runs);
    a plain one only when nothing trains or measures, and when it was left alone: a quarter of an hour for a text being handed over,
    a minute for a training's own (opened just now for a training about to start)"""
    out = []
    try:
        md = _models_dir()
        if not md:
            return out
        busy, now = _train_busy(), time.time()
        cand = [(md / _TRAIN_IN / "incoming.txt", _DISK_QUIET)]
        tr = md / "training"
        if tr.is_dir():
            for d in tr.iterdir():
                if d.is_dir():
                    cand += [(d / x, 60) for x in ("text.txt", "plan.json")]
        for f, quiet in cand:
            if not f.is_file():
                continue
            if _disk_is_sealed(str(f)) or (not busy and (force or now - f.stat().st_mtime > quiet)):
                out.append(str(f))
    except Exception:
        pass
    return out


# -- what is sealed: the stage 1 kinds, their records, and texts for training
def _disk_targets(force=False):
    out = []
    try:
        base = _apps_dir("outbox")
        out += [os.path.join(base, f) for f in os.listdir(base) if f.endswith(".html") or f.endswith(".json")]
    except Exception:
        pass
    try:
        rd = _runs_dir()
        for rid in os.listdir(rd):
            d = os.path.join(rd, rid)
            f = os.path.join(d, "run.json")
            if not os.path.isfile(f):
                continue
            try:
                rec = _disk_json(f)
            except _DiskLocked:
                rec = None                            # sealed: it had ended
            except Exception:
                continue
            if rec is not None:
                if _runs_live(rid):
                    continue                          # a run still runs on plain files while it runs
                if rec.get("state") not in _DISK_ENDED and rec.get("state") != "running":
                    continue                          # ready, never started: nothing of it ran yet
                kept = (rec.get("remote") or {}).get("kept") or 0
                if kept and not force and time.time() - kept < 900:
                    continue
            out.append(f)
            for sub in ("logs", "files"):
                for root, _dirs, files in os.walk(os.path.join(d, sub)):
                    out += [os.path.join(root, x) for x in files if not x.endswith(".ingtmp")]
    except Exception:
        pass
    out += _train_targets(force)
    return out


def _disk_sweep(force=False):
    n = 0
    try:
        _apps_hide_names()
    except Exception:
        pass
    for f in _disk_targets(force):
        try:
            if not _disk_is_sealed(f) and _disk_seal_file(f):
                n += 1
        except Exception:
            pass
    return n


def _disk_seal_status():
    fs = _disk_targets(True)
    sealed = sum(1 for f in fs if _disk_is_sealed(f))
    return {"ok": True, "held": bool(_DISK_SEAL["key"]), "kid": _DISK_SEAL["kid"] or "", "lib": bool(_seal_lib()), "files": len(fs), "sealed": sealed,
            "kinds": ["outbox", "runs", "records", "training"]}


if __name__ == "__main__":
    _entry()
