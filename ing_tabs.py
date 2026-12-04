"""ING_TABS · the browser's tabs, for any app of the family (written by make_ing_tabs.py from the family's own tab host; do not edit by hand).
Each site opens in a web view of its own inside the app's window, under the page's tab strip and address bar. setup() first."""
import json as _json
import os
import queue as _queue
import re
import sys
import threading as _threading
import time

APP_PORT = 0
WINDOW_TITLE = "App"
APP_NAME = "App"
_HOOKS = {"log": None, "data": None, "open": None}
# 8.23: on a Mac the sites' views lie over the app's page, as on Windows, and the page rests them under a still picture beneath its sheets.
# The app's page clear over them (Clavis's floating page) left them unseen under the apps' own grounds at first.
# Then clear again. Her words (2 December 2026): "I want the side buttons to actually float on top of the webpages", and
# of the notes: "they still everything going on on the website and disrupts the website from running ... fix the issue at the root". With
# the sites over the page, every note and side key set the site aside under its still picture (the site stopped) or kept a column of its
# own. The page's grounds are now made clear over the site (r428.js: ground(), and rig/t_829_live.js proves no pixel of the page is drawn
# there), so the page floats over the live site as Clavis's does; Windows cuts the app's parts out of the site's window (_WinTabs.cut).
CLEAR_PAGE = True


def setup(name, port, log=None, data_dir=None, open_url=None):
    """the app's name (as the tabs' pages and messages say it), its own address (never opened in a tab), its log, its data folder and
    its way of opening a link in the computer's browser"""
    global APP_PORT, WINDOW_TITLE, APP_NAME
    APP_NAME = WINDOW_TITLE = str(name or "App")
    APP_PORT = int(port or 0)
    _HOOKS.update({"log": log, "data": data_dir, "open": open_url})


def log_problem(tag, exc_info=None):
    f = _HOOKS.get("log")
    if f:
        try:
            f(tag, exc_info)
            return
        except Exception:
            pass
    try:
        sys.stderr.write("tabs: %s\n" % tag)
    except Exception:
        pass


def storage_dir():
    f = _HOOKS.get("data")
    d = None
    try:
        d = f() if callable(f) else f
    except Exception:
        d = None
    if not d:
        d = os.path.join(os.path.expanduser("~"), "." + APP_NAME.lower())
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def open_url(url):
    f = _HOOKS.get("open")
    if f:
        try:
            return f(url)
        except Exception:
            log_problem("tabs: a link could not be handed to the computer's browser", sys.exc_info())
    try:
        import webbrowser
        return webbrowser.open(url)
    except Exception:
        return False


_SSL_CONTEXTS = []


def _ssl_contexts():
    """The ways to check a site's certificate, best first, as (kind, context). build 153: GitHub's Mac found that the app as packaged could
    not check any site's certificate ("unable to get local issuer certificate"), so no site's logo could be had on a Mac, which is why her
    tabs showed letters. First the computer's own trust, as Safari and Edge check a site (truststore: the Mac's keychain, Windows's store);
    then certifi's list, then the Mac's own file, then Python's default. Each is made once."""
    import ssl
    if _SSL_CONTEXTS:
        return _SSL_CONTEXTS
    out = []
    try:
        import truststore
        out.append(("system", truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)))
    except Exception:
        pass
    files = []
    try:
        import certifi
        files.append(("certifi", certifi.where()))
    except Exception:
        pass
    files += [("mac file", "/etc/ssl/cert.pem"), ("mac file", "/private/etc/ssl/cert.pem")]
    kinds = set()
    for kind, f in files:
        if kind not in kinds and f and os.path.isfile(f):
            try:
                out.append((kind, ssl.create_default_context(cafile=f)))
                kinds.add(kind)
            except Exception:
                pass
    out.append(("default", ssl.create_default_context()))
    _SSL_CONTEXTS[:] = out
    return _SSL_CONTEXTS


def _cert_refused(e):
    """Whether a fetch failed because the site's certificate could not be checked (so another way of checking may be tried)."""
    import ssl
    return isinstance(e, ssl.SSLCertVerificationError) or isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError)


TAB_MAX_URL = 8192


# build 173: a page saved on this computer that the computer itself asked the app to open (the app is its browser): the files it handed, and
# the pages in their folders (so a saved page's own links work), are the only file:// addresses a tab opens; never one typed or asked by a page
_TAB_FILES = set()


TAB_FILE_EXT = (".html", ".htm", ".xhtml", ".xht", ".shtml", ".svg", ".pdf")


_TAB_PUSH = _queue.Queue()


_TAB_STATE = {"pusher": None, "hosts": [], "next": 1, "lock": _threading.Lock(), "monitor": None, "warned": set()}


def _tab_note(tag, exc=False):
    """A tab's trouble is written to the app's log once per kind, so a busy page cannot fill it."""
    if tag in _TAB_STATE["warned"]:
        return
    _TAB_STATE["warned"].add(tag)
    log_problem("tabs: " + tag, sys.exc_info() if exc else None)


def tab_file_ok(url):
    """build 173: a file:// address a tab may open: one the computer handed, or a page in the folder of one it handed (or below it)"""
    url = str(url or "")
    if url in _TAB_FILES:
        return True
    try:
        import posixpath
        from urllib.parse import urlsplit, unquote
        p = urlsplit(url)
        path = unquote(p.path)
        if p.scheme != "file" or p.netloc not in ("", "localhost") or not path.lower().endswith(TAB_FILE_EXT):
            return False
        # never climbing out of the folder (file:///folder/../elsewhere/page.html), never another separator
        if "/.." in path or "\\" in path or "\x00" in path:
            return False
        d = posixpath.dirname(posixpath.normpath(path)).rstrip("/") + "/"
        return any(d.startswith(posixpath.dirname(posixpath.normpath(unquote(urlsplit(f).path))).rstrip("/") + "/") for f in list(_TAB_FILES))
    except Exception:
        return False


def tab_url_ok(url):
    """A tab opens a page on the web: http or https, of a sane length, never the app's own address; build 173: or a page on this computer
    that the computer handed the app (tab_file_ok)."""
    url = str(url or "")
    if url.startswith("file://"):
        return len(url) <= TAB_MAX_URL and tab_file_ok(url)
    if len(url) > TAB_MAX_URL or not (url.startswith("https://") or url.startswith("http://")):
        return False
    try:
        from urllib.parse import urlsplit
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        if not host or p.username or p.password:
            return False
        if host in ("127.0.0.1", "localhost", "::1", "[::1]") and (p.port or 80) == APP_PORT:
            return False
    except Exception:
        return False
    return True


# the browser's keys, as a page in a tab may press them (Windows: a page's own script tells the app; on the Mac the app hears the keys
# itself). A page can send these words too, so only the harmless ones are taken from it: never a new window, never a closed tab back.
TAB_KEYS_FROM_PAGE = ("close", "next", "prev", "newtab", "addr") + tuple("nth%d" % i for i in range(1, 10))


TAB_KEYS_JS = r"""(function(){if(window.__appKeys)return;window.__appKeys=1;
document.addEventListener("keydown",function(e){var k=(e.key||"").toLowerCase(),c="";
if(e.ctrlKey&&k==="tab")c=e.shiftKey?"prev":"next";
else if(e.ctrlKey&&!e.altKey&&!e.metaKey){if(k==="t"&&!e.shiftKey)c="newtab";else if(k==="w")c="close";else if(k==="l")c="addr";else if(/^[1-9]$/.test(k))c="nth"+k;}
if(!c)return;e.preventDefault();e.stopPropagation();try{window.chrome.webview.postMessage("apptab-key:"+c);}catch(x){}},true);})();"""


# ------------------------------------------------ build 148: what each tab's page is given, and what the app fetches for it
# Her words (29 November 2026): "I don't want to see any scroll bars inside of the app' browser"; "the app' browser does not show the apps
# logo and just gives it its own placeholder ... show the apps logos on the tabs next to the website's name"; "I also want the browser's
# night mode to be applied to the website that I am on"; "I also want to be able to see my browser history and clear my cookies and
# caches. Not to mention that I want top notch security and encryption."
# Every page in a tab gets one small sheet of the app's own: no scroll bar is drawn, and scrolling is kept (the family's rule). Nothing
# else of the app is put in the page.
NOBAR_JS = r"""(function(){try{if(window.__appNobar)return;window.__appNobar=1;
var css="html,body{scrollbar-width:none!important}::-webkit-scrollbar{width:0!important;height:0!important;display:none!important;background:transparent!important}";
function put(){var r=document.documentElement;if(!r)return false;if(document.getElementById("__app_nobar"))return true;var s=document.createElement("style");
s.id="__app_nobar";s.textContent=css;(document.head||r).appendChild(s);return true;}
if(!put()){new MutationObserver(function(m,o){if(put())o.disconnect();}).observe(document,{childList:true,subtree:true});}
document.addEventListener("DOMContentLoaded",put);}catch(e){}})();"""


# Night on a page: a site with a dark look of its own shows it (the web view is told the computer is dark); a page that stays light is
# darkened with care: turned over once, its pictures, videos and drawings turned back, so they keep their own colours. "Darkened" in
# Display; "As each site offers" leaves out the second part; "As they are" neither. build 149: a page with no background of its own
# takes the web view's (example.com: color-scheme light dark), so light words mean it is dark already; and the first look waits a
# moment, for the web view's change of Day and Night to reach the page.
# build 151, her words (29 November 2026): "the app still ignores the Day/Night settings", with Carpe Diem's demo in its own Night inside
# the app by Day. Pages follow the app both ways: by Day a page that stays dark (its site's own dark choice) is lightened with the same
# care, as by Night a light page is darkened. The page is always measured as its site made it (the app's own sheet taken off first).
# mode: "dark" (Night), "light" (Day), anything else leaves the page as its site made it.
DARK_JS = r"""(function(mode){try{var ID="__app_dark",s=document.getElementById(ID);
if(mode!=="dark"&&mode!=="light"){if(s)s.remove();return "off";}
function lum(x){var m=/rgba?\(([^)]+)\)/.exec(x||"");if(!m)return null;var p=m[1].split(",").map(parseFloat);if(p.length>3&&p[3]<0.12)return null;
  return (0.2126*p[0]+0.7152*p[1]+0.0722*p[2])/255;}
function ground(){var d=document.documentElement,b=document.body;if(!d)return null;var l=b?lum(getComputedStyle(b).backgroundColor):null;
  if(l==null)l=lum(getComputedStyle(d).backgroundColor);
  if(l==null){var c=lum(getComputedStyle(b||d).color);l=(c!=null&&c>0.6)?0:1;}
  return l;}
var KEEP="img,video,picture,canvas,iframe,embed,object,svg image,[style*='background-image'],[data-app-keep]{filter:invert(1) hue-rotate(180deg)!important}";
function put(tag){var t=document.createElement("style");t.id=ID;t.setAttribute("data-on",tag);
  if(tag==="1")t.textContent="html{filter:invert(1) hue-rotate(180deg)!important;background:#fff!important}"+KEEP;
  else if(tag==="L")t.textContent="html{filter:invert(1) hue-rotate(180deg)!important;background:#111!important}"+KEEP;
  (document.head||document.documentElement).appendChild(t);s=t;}
function apply(){s=document.getElementById(ID);if(s){s.remove();s=null;}var l=ground();if(l==null)return;
  if(mode==="dark"&&l>0.55)put("1");else if(mode==="light"&&l<0.3)put("L");else put("0");}
if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",apply);else setTimeout(apply,150);setTimeout(apply,1500);return mode;}catch(e){return "error";}})(__MODE__)"""


# build 152, her words (29 November 2026): "I want for the app to show Carpe Diem's night mode seal logo on when the website is on dark mode
# in addition to showing the logo on top near the url area". Whether a page shows a dark look or a light one, as it stands: the app's
# care first (darkened by Night: dark; lightened by Day: light), else the page's own ground.
LOOK_JS = r"""(function(){try{var s=document.getElementById("__app_dark"),on=s?s.getAttribute("data-on"):"";if(on==="1")return "dark";if(on==="L")return "light";
function lum(x){var m=/rgba?\(([^)]+)\)/.exec(x||"");if(!m)return null;var p=m[1].split(",").map(parseFloat);if(p.length>3&&p[3]<0.12)return null;
  return (0.2126*p[0]+0.7152*p[1]+0.0722*p[2])/255;}
var d=document.documentElement,b=document.body;if(!d)return "";var l=b?lum(getComputedStyle(b).backgroundColor):null;if(l==null)l=lum(getComputedStyle(d).backgroundColor);
if(l==null){var c=lum(getComputedStyle(b||d).color);l=(c!=null&&c>0.6)?0:1;}return l<0.4?"dark":"light";}catch(e){return "";}})()"""


def dark_js(mode):
    """the darkening script for a page, by Night ("dark") or by Day ("light"), or to take the app's sheet off ("")"""
    return DARK_JS.replace("__MODE__", _json.dumps(mode or ""))


# The site's own logo: the links the page itself gives (largest first), else /favicon.ico. The app fetches it, without the site's cookies.
# build 150: each link's media too, so a logo the site gives for the night (media="(prefers-color-scheme: dark)") is found.
# build 155, her words (29 November 2026): "the app' web browser still does not recognise the websites logos and does not apply the right logo
# day mode look to Carpe Diem's demo website. It also distorts other apps logos and does not show their Day and Night mode looks." Her demo
# takes its own Day and Night pair apart as it loads and changes one logo in place with its own Night, so the pair the app read (build 150)
# was often the night one by day. Now each link says whether its media holds now ("on"), the page says whether it stands in the Night
# ("dark"), and the tab wears the logo the page itself shows now; "sig" lets the app see when the page changes it.
# the page's logo links as they stand: each with whether its media holds now; the same reading for ICON_JS and LOOKSIG_JS, so their
# signatures can be compared
_LINKS_JS = r"""function __links(){var out=[],seen={};function on(m){if(!m)return true;try{return !!(window.matchMedia&&window.matchMedia(m).matches);}catch(e){return true;}}
function add(h,sz,t,m){if(!h||seen[h])return;seen[h]=1;out.push({href:h,sizes:sz||"",type:t||"",media:m||"",on:on(m)});}
[].forEach.call(document.querySelectorAll("link[rel]"),function(l){var r=(l.getAttribute("rel")||"").toLowerCase();
  if(/(^|\s)(icon|shortcut|apple-touch-icon|apple-touch-icon-precomposed|mask-icon)(\s|$)/.test(r)&&!/mask-icon/.test(r))add(l.href,l.getAttribute("sizes"),l.getAttribute("type"),l.getAttribute("media"));});
add(location.origin+"/favicon.ico","","image/x-icon","");out=out.slice(0,10);
var sig=out.map(function(o){var h=o.href||"";return h.length+":"+h.slice(0,48)+h.slice(-48)+":"+o.media+":"+(o.on?1:0);}).join("|");return {icons:out,sig:sig};}"""


ICON_JS = r"""(function(){try{""" + _LINKS_JS + r"""var L=__links(),dk=false;try{dk=!!(window.matchMedia&&window.matchMedia("(prefers-color-scheme: dark)").matches);}catch(e){}
return JSON.stringify({page:location.href,icons:L.icons,dark:dk,sig:L.sig});}catch(e){return "{}";}})()"""


# build 155: the look of the page and the signature of its logos, in one small script for the 3-second look at the tab on the screen
LOOKSIG_JS = (r"""(function(){var look="",sig="";try{look=__LOOK__;}catch(e){}try{""" + _LINKS_JS + r"""sig=__links().sig;}catch(e){}
return JSON.stringify({look:look,sig:sig});})()""").replace("__LOOK__", LOOK_JS)


# Find on this page: how many times the words stand in it, and the next (or the one before) chosen and shown
FIND_JS = r"""(function(q,back){try{var sel=window.getSelection&&window.getSelection();
if(!q){if(sel)sel.removeAllRanges();return JSON.stringify({count:0});}
var n=0,ql=q.toLowerCase(),w=document.createTreeWalker(document.body||document.documentElement,NodeFilter.SHOW_TEXT,null),t;
while((t=w.nextNode())){var p=t.parentNode;if(!p)continue;var g=p.nodeName;if(g==="SCRIPT"||g==="STYLE"||g==="NOSCRIPT"||g==="TEMPLATE")continue;
  var s=(t.nodeValue||"").toLowerCase(),i=s.indexOf(ql);while(i>=0){n++;i=s.indexOf(ql,i+ql.length);}if(n>9999)break;}
var f=n>0&&typeof window.find==="function"?window.find(q,false,!!back,true,false,false,false):false;
return JSON.stringify({count:n,found:!!f});}catch(e){return JSON.stringify({count:0});}})(__Q__,__B__)"""


def _public_ip(host):
    """True when a name leads only to addresses on the open internet (never this computer, the home network or a private range), so a
    page cannot use the app's logo fetching to reach a machine behind the router."""
    import ipaddress
    import socket
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except Exception:
            return False
        # build 152: a network with IPv6 alone carries a site's IPv4 address inside (NAT64, 64:ff9b::/96), or maps it (::ffff:0:0/96):
        # judged by the IPv4 address it carries, so such a network does not take every site's logo away
        if ip.version == 6:
            if ip in ipaddress.ip_network("64:ff9b::/96"):
                ip = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
            elif ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified
                or getattr(ip, "is_site_local", False)):
            return False
    return True


def _sniff_image(data):
    """What a logo's bytes are, read from the bytes themselves; None when they are not a picture."""
    head = bytes(data[:64])
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:4] == b"\x00\x00\x01\x00":
        return "image/x-icon"
    low = head.lstrip().lower()
    if low.startswith(b"<svg") or (low.startswith(b"<?xml") and b"<svg" in bytes(data[:400]).lower()):
        return "image/svg+xml"
    return None


ICON_CACHE = {}


ICON_MAX = 256 * 1024


def _icon_safe(url):
    """An address a logo may be fetched from: http or https, a name and no password, on the open internet only."""
    from urllib.parse import urlsplit
    try:
        p = urlsplit(str(url or ""))
    except Exception:
        return False
    return (p.scheme in ("http", "https") and bool(p.hostname) and not p.username and not p.password and len(str(url)) <= 2048
            and _public_ip(p.hostname))


def _png_of(w, h, rows):
    """A picture of w by h points (rows of red, green, blue and clearness, top first) written as a PNG, with zlib alone."""
    import struct
    import zlib

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes(r) for r in rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def _dib_png(blob):
    """A bitmap kept inside an .ico (its colours, then the mask of what is clear) written as a PNG; None for a kind it cannot read."""
    import struct
    hs, bw, bh, planes, bpp, comp = struct.unpack_from("<IiiHHI", blob, 0)
    if hs < 40 or comp not in (0, 3) or not 0 < bw <= 512 or bpp not in (1, 4, 8, 24, 32):
        return None
    w, h = bw, abs(bh) // 2
    if not 0 < h <= 512:
        return None
    ncol = struct.unpack_from("<I", blob, 32)[0]
    off = hs + (12 if comp == 3 and hs == 40 else 0)
    pal = []
    if bpp <= 8:
        ncol = ncol or (1 << bpp)
        for i in range(ncol):
            q = off + 4 * i
            pal.append((blob[q + 2], blob[q + 1], blob[q]))
        off += 4 * ncol
    row, mrow = ((w * bpp + 31) // 32) * 4, ((w + 31) // 32) * 4
    moff = off + row * h
    if moff > len(blob):
        return None
    rows, seen_alpha = [], False
    for y in range(h):
        r0 = off + (h - 1 - y if bh > 0 else y) * row
        line = bytearray(w * 4)
        for x in range(w):
            if bpp == 32:
                b, g, r, a = blob[r0 + 4 * x:r0 + 4 * x + 4]
                seen_alpha = seen_alpha or a > 0
            elif bpp == 24:
                b, g, r = blob[r0 + 3 * x:r0 + 3 * x + 3]
                a = 255
            else:
                bit = x * bpp
                idx = (blob[r0 + bit // 8] >> (8 - bpp - bit % 8)) & ((1 << bpp) - 1)
                r, g, b = pal[idx] if idx < len(pal) else (0, 0, 0)
                a = 255
            line[4 * x:4 * x + 4] = bytes((r, g, b, a))
        rows.append(line)
    if bpp == 32 and not seen_alpha:
        for line in rows:
            line[3::4] = b"\xff" * w
    # the mask: what it marks is clear (a picture with its own clearness keeps that)
    if moff + mrow * h <= len(blob) and (bpp != 32 or not seen_alpha):
        for y in range(h):
            m0 = moff + (h - 1 - y if bh > 0 else y) * mrow
            line = rows[y]
            for x in range(w):
                if (blob[m0 + x // 8] >> (7 - x % 8)) & 1:
                    line[4 * x + 3] = 0
    return _png_of(w, h, rows)


def _ico_png(data):
    """The picture an .ico holds nearest the strip's size, as a PNG, which every web view draws (build 151: her site's .ico, seven
    PNGs in one file, drew nothing in her tab, the letter stood in its place): an embedded PNG is taken as it is, a bitmap is written
    out as PNG. None when none can be read."""
    import struct
    try:
        zero, kind, count = struct.unpack_from("<HHH", data, 0)
    except Exception:
        return None
    if zero != 0 or kind != 1 or not 0 < count <= 64:
        return None
    entries = []
    for i in range(count):
        try:
            w, h, _c, _r, _p, bpp, size, pos = struct.unpack_from("<BBBBHHII", data, 6 + 16 * i)
        except Exception:
            break
        if size >= 8 and pos + size <= len(data):
            entries.append((w or 256, bpp, bytes(data[pos:pos + size])))
    entries.sort(key=lambda e: (abs(e[0] - 64), -e[1]))   # nearest 64 points, then the richest colour
    for w, bpp, blob in entries:
        if blob[:8] == b"\x89PNG\r\n\x1a\n":
            return blob
        try:
            png = _dib_png(blob)
        except Exception:
            png = None
        if png:
            return png
    return None


def _icon_bytes(href):
    """One logo as (kind, bytes); None when it cannot be had or is not a picture. A picture written into the page itself (data:image/...)
    is read from the address; another is fetched with no cookies, 256 KB and 6 seconds at most, and a redirect is followed only to an
    address on the open internet (build 150), so a page cannot send the app to a machine behind the router."""
    import base64
    import urllib.request
    from urllib.parse import unquote_to_bytes
    href = str(href or "")
    if href[:11].lower() == "data:image/":
        if len(href) > ICON_MAX * 2:
            return None
        try:
            head, _, body = href.partition(",")
            data = base64.b64decode(body) if ";base64" in head.lower() else unquote_to_bytes(body)
        except Exception:
            return None
    else:
        if not _icon_safe(href):
            return None

        class Redirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                if not _icon_safe(newurl):
                    return None
                return urllib.request.HTTPRedirectHandler.redirect_request(self, req, fp, code, msg, headers, newurl)
        data = None
        ways = _ssl_contexts() if href[:8].lower() == "https://" else [("plain", None)]
        for n, (kind, ctx) in enumerate(ways):
            try:
                handlers = [Redirect()] + ([urllib.request.HTTPSHandler(context=ctx)] if ctx is not None else [])
                opener = urllib.request.build_opener(*handlers)
                req = urllib.request.Request(href, headers={"User-Agent": "Mozilla/5.0 (" + APP_NAME + ")", "Accept": "image/*"})
                with opener.open(req, timeout=6) as r:
                    data = r.read(ICON_MAX + 1)
                if n:
                    _tab_note("a site's certificate was checked by the %s way" % kind)   # build 153: by kind only, never the site
                break
            except Exception as e:
                if _cert_refused(e) and n + 1 < len(ways):
                    continue                    # build 153: the certificate could not be checked this way: the next way
                _tab_note("a site's logo could not be fetched (%s%s)" % (type(e).__name__, ", its certificate unchecked" if _cert_refused(e) else ""))
                return None
    if not data or len(data) > ICON_MAX:
        return None
    mime = _sniff_image(data)
    if mime == "image/x-icon":                      # build 151: an .ico is sent on as the PNG it holds
        png = _ico_png(bytes(data))
        return ("image/png", png) if png else None
    return (mime, bytes(data)) if mime else None


def _svg_held(data, night):
    """An SVG logo that changes itself by Day and Night (@media (prefers-color-scheme: ...) inside it), held to the one asked for, so
    what the computer prefers never chooses for the app; None when the logo does not change itself. A logo is drawn at its own size,
    always wider than 0, so (min-width:0px) always holds and (max-width:0px) never does."""
    import re
    try:
        text = bytes(data).decode("utf-8")
    except Exception:
        return None
    dark = re.compile(r"\(\s*prefers-color-scheme\s*:\s*dark\s*\)", re.I)
    light = re.compile(r"\(\s*prefers-color-scheme\s*:\s*light\s*\)", re.I)
    if not (dark.search(text) or light.search(text)):
        return None
    yes, no = "(min-width:0px)", "(max-width:0px)"
    text = dark.sub(yes if night else no, text)
    text = light.sub(no if night else yes, text)
    return text.encode("utf-8")


def fetch_icon(candidates, page_url, dark=False):
    """The logo a page names for itself, by day and by night, as pictures the strip can show: {"light": data:..., "dark": data:... or ""}.
    build 150: the site's own logo for the night (a link with media="(prefers-color-scheme: dark)"); an SVG logo that changes itself is
    held once to Day and once to Night. A logo with no night look of its own is cared for on the page's side (src/browser.js)."""
    import base64
    import re
    from urllib.parse import urlsplit
    import hashlib
    try:
        origin = "{0.scheme}://{0.netloc}".format(urlsplit(page_url))
    except Exception:
        origin = ""
    # build 153: kept by the site and the very logos its page names (two pages of one site may name different ones: GitHub's Mac and PC
    # showed a page in its own Night given the logo of another page of the same address); a logo that could not be had is never kept
    # build 155: and whether each link holds now, and the page's Day or Night (the logo it shows now depends on both)
    names = sorted("%s|%s|%s" % (str(c.get("href") or ""), str(c.get("media") or ""), "0" if c.get("on") is False else "1")
                   for c in (candidates or []) if isinstance(c, dict))
    names.append("dark" if dark else "light")
    key = origin + "#" + hashlib.sha256("\n".join(names).encode("utf-8", "replace")).hexdigest()[:24] if origin else ""
    if key and key in ICON_CACHE:
        return ICON_CACHE[key]

    def score(c):
        s = str(c.get("sizes") or "").lower()
        t = str(c.get("type") or "").lower()
        n = 0
        for part in s.split():
            try:
                n = max(n, int(part.split("x")[0]))
            except Exception:
                if part == "any":
                    n = max(n, 64)
        if "svg" in t or str(c.get("href", "")).lower().split("?")[0].endswith(".svg"):
            n = max(n, 60)
        # build 151: a PNG or an SVG before an .ico of much the same size (the .ico is the one a web view may not draw)
        ico = "icon" in t or str(c.get("href", "")).lower().split("?")[0].endswith(".ico")
        return (-abs(min(n, 256) - 64) if n else -200) - (30 if ico else 0)

    def scheme(c):
        m = str(c.get("media") or "")
        return "dark" if re.search(r"prefers-color-scheme\s*:\s*dark", m, re.I) else ("light" if re.search(r"prefers-color-scheme\s*:\s*light", m, re.I) else "")

    had = {}   # build 155: each picture fetched once in a call, though the pair and the logo shown now may name the same

    def first(cands):
        for c in sorted(cands, key=score, reverse=True)[:4]:
            h = c.get("href")
            if h not in had:
                had[h] = _icon_bytes(h)
            got = had[h]
            if got:
                return got
        return None

    def addr(mime, data):
        return "data:%s;base64,%s" % (mime, base64.b64encode(data).decode("ascii"))
    cands = [c for c in (candidates or []) if isinstance(c, dict)]
    out = {"light": "", "dark": ""}
    got = first([c for c in cands if scheme(c) != "dark"])
    if got:
        mime, data = got
        if mime == "image/svg+xml":
            day, night = _svg_held(data, False), _svg_held(data, True)
            if day is not None:
                data = day
            if night is not None:
                out["dark"] = addr(mime, night)
        out["light"] = addr(mime, data)
    got = first([c for c in cands if scheme(c) == "dark"])
    if got:
        mime, data = got
        if mime == "image/svg+xml":
            night = _svg_held(data, True)
            if night is not None:
                data = night
        out["dark"] = addr(mime, data)
    # build 155: the logo the page shows now (the links whose media holds now, as a browser chooses), held to the page's Day or Night when
    # it is an SVG that changes itself; never turned or recoloured
    got = first([c for c in cands if c.get("on") is not False])
    if got:
        mime, data = got
        if mime == "image/svg+xml":
            held = _svg_held(data, bool(dark))
            if held is not None:
                data = held
        out["now"] = addr(mime, data)
        out["now_dark"] = bool(dark)
    if key and (out["light"] or out["dark"] or out.get("now")):
        ICON_CACHE[key] = out
    if not (out["light"] or out["dark"] or out.get("now")):
        _tab_note("a site named %d logo links and none could be had" % min(len(cands), 10))   # build 152: by count only, never the site
    return out


def _tab_pusher():
    while True:
        window, ev = _TAB_PUSH.get()
        try:
            window.run_js("window.AppTabs&&AppTabs.native(%s);void 0" % _json.dumps(ev, ensure_ascii=True))
        except Exception:
            _tab_note("the page did not hear what a tab did", True)


def tab_push(window, ev):
    if isinstance(ev, dict) and ev.get("t") == "icon":
        _TAB_STATE.setdefault("icons", set()).add(ev.get("id"))   # build 148: which tabs have had their logo (GitHub's test reads it)
    if _TAB_STATE["pusher"] is None:
        with _TAB_STATE["lock"]:
            if _TAB_STATE["pusher"] is None:
                t = _threading.Thread(target=_tab_pusher, name="app-tabs", daemon=True)
                t.start()
                _TAB_STATE["pusher"] = t
    _TAB_PUSH.put((window, ev))


class TabHost:
    """One the app window's tabs: the page holds their order and their names; this holds their web views."""

    def __init__(self, window, number=1, private=False):
        self.window = window
        self.number = number
        self.private = bool(private)   # build 165: a private window: none of its tabs keeps anything once it closes
        self.private_tabs = set()      # build 165: the tabs that keep nothing (a private window's, or a private tab in this one)
        self.views = {}         # id -> what the platform keeps for the tab
        self.info = {}          # id -> {"url", "title", "loading", "back", "fwd", "progress", "err"}
        self.active = 0         # 0: the app's own page
        self.rect = None        # the hole, in the page's pixels: (x, y, w, h, dpr)
        self.icon_sigs = {}     # build 155: per tab, the signature of the logo links its page named when they were last read
        self.lowered = False
        self.pending = ""       # a page to open once a new window's page says hello
        self.native = None
        self.failed = False
        self.theme = {"night": False, "pages": "auto"}   # build 148: night on the pages too
        self.solid = {"rects": [], "modal": False}       # build 148: where the app has something to press over the page (the Mac)
        self.looks = {}         # build 152: id -> "dark" or "light", the look each page shows, so its logo follows it
        self.watching = False
        _TAB_STATE["hosts"].append(self)
        try:
            window.events.loaded += self.page_loaded
            window.events.closing += self.window_closing
        except Exception:
            _tab_note("the window's events")

    # ---- the platform
    def ensure(self):
        if self.native is not None or self.failed:
            return self.native is not None
        try:
            if sys.platform == "darwin":
                n = _MacTabs(self)
            elif sys.platform == "win32":
                n = _WinTabs(self)
            else:
                self.failed = True
                return False
            if n.setup():
                self.native = n
                return True
        except Exception:
            _tab_note("tabs could not be set up on this computer; pages open in their own window", True)
        self.failed = True
        return False

    # ---- what the page asks
    def hello(self):
        ok = self.ensure()
        out = {"ok": ok, "platform": sys.platform, "win": self.number, "active": 0, "private": self.private,
               "tabs": [dict(self.info[i], id=i) for i in sorted(self.info)],
               "features": (self.native.features() if ok and hasattr(self.native, "features") else {})}
        if ok and self.pending:
            out["open"], self.pending = self.pending, ""
        if ok and self.active and self.active in self.info:
            out["active"] = self.active
        return out

    def open(self, url, active=True, private=None):
        if not tab_url_ok(url) or not self.ensure():
            return 0
        priv = self.private if private is None else bool(private)
        if priv and not (self.native.features() or {}).get("private"):
            return 0                    # build 165: never a private tab that would keep what it is given
        with _TAB_STATE["lock"]:
            tid = _TAB_STATE["next"]
            _TAB_STATE["next"] += 1
        if priv:
            self.private_tabs.add(tid)
        self.info[tid] = {"url": url, "title": "", "loading": True, "back": False, "fwd": False, "progress": 0, "err": "", "private": priv}
        self.native.create(tid, url)
        if active:
            self.show(tid)
        return tid

    def close(self, tid, next_active=0):
        tid = int(tid or 0)
        self.private_tabs.discard(tid)
        if tid in self.info and self.native:
            self.native.destroy(tid)
        self.info.pop(tid, None)
        self.looks.pop(tid, None)
        if self.active == tid or next_active:
            self.show(next_active if next_active in self.info else 0)
        return True

    def show(self, tid):
        tid = int(tid or 0)
        if tid and tid not in self.info:
            tid = 0
        self.active = tid
        if self.native:
            self.native.show(tid, hidden=self.lowered)
            if tid and hasattr(self.native, "look"):
                self.native.look(tid, 0.3)        # build 152: the tab shown is looked at again
                self.watch_looks()
        self.title()
        return True

    def go(self, tid, what):
        tid = int(tid or 0)
        if tid in self.info and what in ("back", "forward", "reload", "stop") and self.native:
            self.native.go(tid, what)
        return True

    def load(self, tid, url):
        tid = int(tid or 0)
        if tid in self.info and tab_url_ok(url) and self.native:
            self.native.load(tid, url)
            return True
        return False

    def layout(self, rect):
        try:
            r = (float(rect.get("x", 0)), float(rect.get("y", 0)), max(0.0, float(rect.get("w", 0))), max(0.0, float(rect.get("h", 0))),
                 max(0.5, min(4.0, float(rect.get("dpr", 1) or 1))))
        except Exception:
            return False
        self.rect = r
        if self.native:
            self.native.place(r)
        return True

    def lower(self, on):
        """the app lays a sheet, a menu or a panel over the page: a still picture of the page first, then its view is set aside."""
        on = bool(on)
        self.lowered = on
        tid = self.active
        if not self.native or not tid or tid not in self.info:
            return True
        if not on:
            self.native.show(tid, hidden=False)
            return True

        def pictured(src):
            if src:
                tab_push(self.window, {"t": "snap", "id": tid, "src": src})

            def aside():
                if self.lowered and self.active == tid and self.native:
                    self.native.show(tid, hidden=True)
            _threading.Timer(0.09 if src else 0.0, lambda: self.native and self.native.on_ui(aside)).start()
        self.native.snapshot(tid, pictured)
        return True

    # ---- build 148: night on the pages, clearing, find, print, zoom, and the app over the page
    def set_theme(self, o):
        try:
            night = bool((o or {}).get("night"))
            pages = str((o or {}).get("pages") or "auto")
            if pages not in ("auto", "site", "off"):
                pages = "auto"
        except Exception:
            return False
        self.theme = {"night": night, "pages": pages}
        if self.native and hasattr(self.native, "theme"):
            self.native.theme(self.theme)
        return True

    def dark_now(self):
        """(the web view dark, what the app does to a page that has no look of its own for the hour): by Night "dark" (a light page
        darkened with care), by Day "light" (build 151: a page that stays dark lightened with care), when Pages follow the app"""
        t = self.theme
        night, pages = bool(t.get("night")), t.get("pages")
        if pages == "off":
            return (False, "")
        if pages == "site":
            return (night, "")
        return (night, "dark" if night else "light")

    def clear(self, o):
        o = o if isinstance(o, dict) else {}
        what = {"cookies": bool(o.get("cookies")), "cache": bool(o.get("cache"))}
        if not (what["cookies"] or what["cache"]) or not self.native or not hasattr(self.native, "clear"):
            return {"ok": False}
        return self.native.clear(what)

    def find(self, tid, text, back=False):
        tid = int(tid or 0)
        text = str(text or "")[:200]
        if tid not in self.info or not self.native or not hasattr(self.native, "find"):
            return None
        return self.native.find(tid, text, bool(back))

    def print_page(self, tid):
        tid = int(tid or 0)
        if tid in self.info and self.native and hasattr(self.native, "print_page"):
            self.native.print_page(tid)
            return True
        return False

    def zoom_page(self, tid, how):
        tid = int(tid or 0)
        if tid in self.info and how in ("zoomin", "zoomout", "zoom0") and self.native:
            return self.native.zoom(tid, how)
        return None

    def set_solid(self, o):
        """Where the app has something to press over the page: the side buttons, the notes, a menu, a sheet (modal: all of it). Build 172:
        each part may give the radius of its corners as a fifth number, so Windows cuts a round button round."""
        rects = []
        try:
            for r in (o or {}).get("rects") or []:
                v = [float(n) for n in list(r)[:5]]
                x, y, w, h = v[:4]
                if w > 0 and h > 0:
                    rects.append((x, y, w, h, max(0.0, v[4]) if len(v) > 4 else 0.0))
        except Exception:
            rects = []
        self.solid = {"rects": rects[:64], "modal": bool((o or {}).get("modal"))}
        if self.solid["modal"] and self.native and hasattr(self.native, "focus_page"):
            self.native.focus_page()
        if self.native and hasattr(self.native, "cut"):
            self.native.cut()          # build 172: Windows cuts them out of the page's view, so they stand over the live page
        return True

    def passes(self, x, y):
        """The Mac's pointer, over the app's clear page: true where the page in the tab should have it (in the hole, and on nothing of
        the app's)."""
        if not self.active or self.active not in self.info or not self.rect or self.solid.get("modal"):
            return False
        hx, hy, hw, hh = self.rect[:4]
        if not (hx <= x < hx + hw and hy <= y < hy + hh):
            return False
        for q in self.solid.get("rects") or ():
            rx, ry, rw, rh = q[:4]
            if rx <= x < rx + rw and ry <= y < ry + rh:
                return False
        return True

    def icon_for(self, tid, candidates, page_url, fallback=None, sig="", dark=False):
        """The site's own logo, by day and by night (build 150), fetched away from the window's thread and sent to the strip; when the
        page names none that can be had, fallback (Windows: the web view's own logo). build 155: with the logo the page shows now
        ("now"), which the tab wears, and the signature of the links read (sig), so a change the page makes is seen."""
        if sig:
            self.icon_sigs[tid] = str(sig)

        def run():
            got = fetch_icon(candidates, page_url, bool(dark)) or {}
            if tid not in self.info:
                return
            if got.get("light") or got.get("dark") or got.get("now"):
                tab_push(self.window, {"t": "icon", "id": tid, "src": got.get("light") or got.get("dark") or got.get("now"), "dark": got.get("dark") or "",
                                       "now": got.get("now") or "", "nowDark": bool(got.get("now_dark")), "url": page_url})
            elif fallback is not None:
                fallback()
        _threading.Thread(target=run, name="app-icon", daemon=True).start()

    # ---- what a tab tells
    def told(self, tid, **state):
        if tid not in self.info:
            return
        i = self.info[tid]
        i.update({k: v for k, v in state.items() if k in ("url", "title", "loading", "back", "fwd", "progress", "err")})
        tab_push(self.window, dict(i, t="tab", id=tid))
        if tid == self.active and ("title" in state or "url" in state):
            self.title()

    def adopted(self, tid, url, active=True, private=False):
        """A page in a tab opened another (a link with a target, or its script): it is a tab of this window too (build 165: a private
        tab's, private too)."""
        if private:
            self.private_tabs.add(tid)
        self.info[tid] = {"url": url or "", "title": "", "loading": True, "back": False, "fwd": False, "progress": 0, "err": "", "private": bool(private)}
        tab_push(self.window, {"t": "new", "id": tid, "url": url or "", "active": bool(active), "loading": True, "private": bool(private)})
        if active:
            self.active = tid
            self.native.show(tid, hidden=self.lowered)

    def closed_by_page(self, tid):
        """A page closed itself (window.close): its tab goes."""
        order = sorted(self.info)
        nxt = 0
        if tid in order:
            i = order.index(tid)
            rest = order[:i] + order[i + 1:]
            nxt = rest[min(i, len(rest) - 1)] if rest else 0
        was = self.active == tid
        if self.native:
            self.native.destroy(tid)
        self.info.pop(tid, None)
        tab_push(self.window, {"t": "close", "id": tid, "active": nxt if was else self.active})
        if was:
            self.show(nxt)

    def key(self, cmd, trusted=False):
        if not trusted and cmd not in TAB_KEYS_FROM_PAGE:
            return
        tab_push(self.window, {"t": "key", "cmd": cmd})

    def title(self):
        try:
            i = self.info.get(self.active) if self.active else None
            t = " ".join(str((i or {}).get("title") or "").split())[:120]
            if i and not t:
                from urllib.parse import urlsplit
                t = urlsplit(i.get("url") or "").hostname or ""
            text = ("%s · %s" % (t, WINDOW_TITLE)) if t else WINDOW_TITLE
            _threading.Thread(target=lambda: self.window.set_title(text), daemon=True).start()
        except Exception:
            _tab_note("the window's title")

    # ---- the window
    def page_loaded(self):
        """the app's page (re)loaded, after a lock or a reload: the app alone shows until the page asks for a tab again."""
        self.lowered = False
        if self.active and self.native:
            self.active = 0
            self.native.on_ui(lambda: self.native and self.native.show(0, hidden=False))

    # ---- build 152: the look each page shows (dark or light), so its tab and its address wear the site's logo for that look
    def look_of(self, tid, value):
        v, sig = value, ""
        if isinstance(v, str) and v.strip().startswith("{"):
            try:
                o = _json.loads(v)
                v, sig = o.get("look") or "", str(o.get("sig") or "")
            except Exception:
                v = ""
        elif isinstance(v, dict):
            v, sig = v.get("look") or "", str(v.get("sig") or "")
        v = str(v or "").strip().strip('"')
        if tid not in self.info:
            return
        # build 155: the page changed the logo it shows (her demo does, with its own Night): read it again
        if sig and tid in self.icon_sigs and sig != self.icon_sigs.get(tid):
            self.icon_sigs[tid] = sig
            try:
                if self.native is not None and hasattr(self.native, "icons_again"):
                    self.native.icons_again(tid)
            except Exception:
                pass
        if v not in ("dark", "light") or self.looks.get(tid) == v:
            return
        self.looks[tid] = v
        tab_push(self.window, {"t": "look", "id": tid, "look": v})

    def watch_looks(self):
        """the tab shown is looked at every 3 seconds (a site may turn to its own Night, as Carpe Diem's demo does): one small script,
        only for the tab on the screen"""
        if self.watching:
            return
        self.watching = True

        def run():
            import time
            while self.watching:
                time.sleep(3.0)
                try:
                    tid = self.active
                    if tid and tid in self.info and not self.lowered and self.native is not None and hasattr(self.native, "look"):
                        self.native.look(tid, 0)
                except Exception:
                    pass
        _threading.Thread(target=run, name="app-look", daemon=True).start()

    def window_closing(self):
        self.watching = False
        try:
            if self.native:
                n = self.native
                for tid in list(self.views):
                    n.on_ui(lambda tid=tid: n.destroy(tid))
        except Exception:
            _tab_note("the tabs were not all put away")
        if self in _TAB_STATE["hosts"]:
            _TAB_STATE["hosts"].remove(self)


# ------------------------------------------------ the Mac: a WKWebView of its own for each tab, in the app's window
_MAC = {}


def _mac_classes():
    if _MAC:
        return _MAC
    import AppKit
    import WebKit
    import objc

    class TabsFrame(AppKit.NSView):
        """The window's content: the app's page fills it; the tabs' views lie over it, where the page leaves its hole."""

        def isFlipped(self):
            return True

    class TabsDelegate(AppKit.NSObject):
        """A tab's navigation, its dialogs and what it becomes (its title, address, loading, back and forward)."""

        def initWithTabs_id_(self, tabs, tid):
            self = objc.super(TabsDelegate, self).init()
            if self is None:
                return None
            self.tabs = tabs
            self.tid = tid
            self.last = 0.0
            return self

        # -- where a tab may go
        def webView_decidePolicyForNavigationAction_decisionHandler_(self, wv, action, handler):
            policy = WebKit.WKNavigationActionPolicyAllow
            try:
                u = action.request().URL()
                s = str(u.absoluteString()) if u is not None else ""
                scheme = (str(u.scheme()) if u is not None and u.scheme() else "").lower()
                frame = action.targetFrame()
                main = frame is None or bool(frame.isMainFrame())
                if scheme in ("http", "https"):
                    try:
                        should_download = bool(action.shouldPerformDownload())
                    except Exception:
                        should_download = False
                    if should_download and hasattr(WebKit, "WKDownload"):
                        policy = 2  # WKNavigationActionPolicyDownload (build 148)
                    elif main and not tab_url_ok(s):
                        policy = WebKit.WKNavigationActionPolicyCancel
                    elif (action.navigationType() == WebKit.WKNavigationTypeLinkActivated and frame is not None
                          and (int(action.modifierFlags()) & int(AppKit.NSEventModifierFlagCommand) or int(action.buttonNumber()) == 2)):
                        policy = WebKit.WKNavigationActionPolicyCancel
                        self.tabs.from_page(s, active=False)
                elif scheme == "file":   # build 173: a page on this computer the computer handed the app, or one beside it
                    if not tab_url_ok(s):
                        policy = WebKit.WKNavigationActionPolicyCancel
                elif scheme in ("about", "blob", "data"):
                    if scheme == "data" and main:
                        policy = WebKit.WKNavigationActionPolicyCancel
                elif scheme in ("mailto", "tel", "facetime", "sms"):
                    policy = WebKit.WKNavigationActionPolicyCancel
                    AppKit.NSWorkspace.sharedWorkspace().openURL_(u)
                else:
                    policy = WebKit.WKNavigationActionPolicyCancel
            except Exception:
                _tab_note("a tab's navigation could not be judged", True)
            handler(policy)

        def webView_decidePolicyForNavigationResponse_decisionHandler_(self, wv, response, handler):
            try:
                if response.canShowMIMEType():
                    handler(WebKit.WKNavigationResponsePolicyAllow)
                    return
                # build 148: a file to keep is downloaded by the app itself into Downloads (macOS 11.3 and later); before, the browser
                if hasattr(WebKit, "WKDownload"):
                    handler(2)  # WKNavigationResponsePolicyDownload
                    return
                u = response.response().URL()
                handler(WebKit.WKNavigationResponsePolicyCancel)
                if u is not None:
                    open_url(str(u.absoluteString()))  # a file to keep: the computer's browser downloads it
            except Exception:
                _tab_note("a tab's answer could not be judged", True)
                handler(WebKit.WKNavigationResponsePolicyAllow)

        # build 148: downloads, kept in the Downloads folder, and named in the app's own words as they go
        def webView_navigationResponse_didBecomeDownload_(self, wv, response, download):
            self.tabs.download(download)

        def webView_navigationAction_didBecomeDownload_(self, wv, action, download):
            self.tabs.download(download)

        # build 148: a page asking for the camera or the microphone is asked about, by name, every time; refused unless she says yes
        def webView_requestMediaCapturePermissionForOrigin_initiatedByFrame_type_decisionHandler_(self, wv, origin, frame, kind, handler):
            ok = False
            try:
                what = {0: "your camera", 1: "your microphone", 2: "your camera and microphone"}.get(int(kind), "your camera or microphone")
                ok = _mac_alert(str(origin.host() or "This page"), "This page asks to use %s. Allow it this time?" % what, "confirm") is True
            except Exception:
                _tab_note("a page's question about the camera", True)
            handler(1 if ok else 2)  # WKPermissionDecisionGrant, WKPermissionDecisionDeny

        def webView_didStartProvisionalNavigation_(self, wv, nav):
            self.tabs.tell(self.tid, wv, err="")

        def webView_didCommitNavigation_(self, wv, nav):
            self.tabs.tell(self.tid, wv)

        def webView_didFinishNavigation_(self, wv, nav):
            self.tabs.tell(self.tid, wv)
            self.tabs.icons(self.tid, wv)   # build 148: the site's own logo for its tab

        def webView_didFailNavigation_withError_(self, wv, nav, error):
            self.tabs.failed(self.tid, wv, error)

        def webView_didFailProvisionalNavigation_withError_(self, wv, nav, error):
            self.tabs.failed(self.tid, wv, error)

        def webViewWebContentProcessDidTerminate_(self, wv):
            try:
                wv.reload()
            except Exception:
                pass

        # -- what a page opens or closes
        def webView_createWebViewWithConfiguration_forNavigationAction_windowFeatures_(self, wv, config, action, features):
            try:
                u = action.request().URL()
                s = str(u.absoluteString()) if u is not None else ""
                if s and not s.startswith("about:") and not tab_url_ok(s):
                    return None
                return self.tabs.adopt(config, s)
            except Exception:
                _tab_note("a page's new window could not become a tab", True)
                return None

        def webViewDidClose_(self, wv):
            self.tabs.host.closed_by_page(self.tid)

        # -- a page's own questions
        def webView_runJavaScriptAlertPanelWithMessage_initiatedByFrame_completionHandler_(self, wv, message, frame, handler):
            try:
                _mac_alert(_mac_who(frame), str(message), None)
            finally:
                handler()

        def webView_runJavaScriptConfirmPanelWithMessage_initiatedByFrame_completionHandler_(self, wv, message, frame, handler):
            ok = False
            try:
                ok = _mac_alert(_mac_who(frame), str(message), "confirm") is True
            finally:
                handler(ok)

        def webView_runJavaScriptTextInputPanelWithPrompt_defaultText_initiatedByFrame_completionHandler_(self, wv, prompt, default, frame, handler):
            out = None
            try:
                out = _mac_alert(_mac_who(frame), str(prompt), "prompt", str(default or ""))
            finally:
                handler(out)

        def webView_runOpenPanelWithParameters_initiatedByFrame_completionHandler_(self, wv, params, frame, handler):
            urls = None
            try:
                panel = AppKit.NSOpenPanel.openPanel()
                panel.setAllowsMultipleSelection_(bool(params.allowsMultipleSelection()))
                try:
                    panel.setCanChooseDirectories_(bool(params.allowsDirectories()))
                except Exception:
                    pass
                panel.setCanChooseFiles_(True)
                if panel.runModal() == AppKit.NSModalResponseOK:
                    urls = panel.URLs()
            except Exception:
                _tab_note("a page's file chooser", True)
            handler(urls)

        # -- what it becomes
        def observeValueForKeyPath_ofObject_change_context_(self, path, obj, change, context):
            import time as _t
            if path == "estimatedProgress":
                now = _t.time()
                if now - self.last < 0.15:
                    return
                self.last = now
            self.tabs.tell(self.tid, obj)

    class TabsDownload(AppKit.NSObject):
        """build 148: one file a page offered, saved in Downloads under a name of its own"""

        def initWithTabs_(self, tabs):
            self = objc.super(TabsDownload, self).init()
            if self is None:
                return None
            self.tabs = tabs
            self.name = ""
            return self

        def download_decideDestinationUsingResponse_suggestedFilename_completionHandler_(self, dl, response, name, handler):
            try:
                import Foundation
                folder = os.path.join(os.path.expanduser("~"), "Downloads")
                os.makedirs(folder, exist_ok=True)
                base = os.path.basename(str(name or "download")).strip() or "download"
                base = "".join(ch for ch in base if ch not in '/\\:*?"<>|')[:180] or "download"
                stem, ext = os.path.splitext(base)
                path, n = os.path.join(folder, base), 1
                while os.path.exists(path):
                    n += 1
                    path = os.path.join(folder, "%s (%d)%s" % (stem, n, ext))
                self.name = os.path.basename(path)
                tab_push(self.tabs.host.window, {"t": "download", "state": "start", "name": self.name})
                handler(Foundation.NSURL.fileURLWithPath_(path))
            except Exception:
                _tab_note("a download's place", True)
                handler(None)

        def downloadDidFinish_(self, dl):
            tab_push(self.tabs.host.window, {"t": "download", "state": "done", "name": self.name, "where": "Downloads"})
            self.tabs.downloads.discard(self)

        def download_didFailWithError_resumeData_(self, dl, error, data):
            tab_push(self.tabs.host.window, {"t": "download", "state": "failed", "name": self.name or "download"})
            self.tabs.downloads.discard(self)

    _MAC.update(Frame=TabsFrame, Delegate=TabsDelegate, Download=TabsDownload)
    return _MAC


def _mac_host_of_page(view):
    for h in list(_TAB_STATE["hosts"]):
        n = h.native
        if n is not None and getattr(n, "page", None) is not None and (n.page is view or n.page == view):
            return h
    return None


def _mac_clear_page(page_cls):
    """build 148: the app's page lies over the tabs' web views and is clear where the page shows. The pointer is passed through to the
    page in the tab wherever the app has nothing to press (TabHost.passes); the app's page does not answer the pointer's moves there, so
    the page's own cursor and hover stay its own. Made once, on pywebview's web view class."""
    if "clear" in _MAC:
        return _MAC["clear"]
    try:
        import objc

        def own(view, point_in_window):
            host = _mac_host_of_page(view)
            if host is None or host.native is None or not getattr(host.native, "floating", False):
                return None, None
            p = view.convertPoint_fromView_(point_in_window, None)
            y = p.y if view.isFlipped() else view.bounds().size.height - p.y
            return host, (p.x, y)

        def hitTest_(self, point):
            try:
                sup = self.superview()
                if sup is not None:
                    host, xy = own(self, sup.convertPoint_toView_(point, None))
                    if host is not None and host.passes(xy[0], xy[1]):
                        return None
            except Exception:
                pass
            return objc.super(page_cls, self).hitTest_(point)

        def mouseMoved_(self, event):
            try:
                host, xy = own(self, event.locationInWindow())
                if host is not None and host.passes(xy[0], xy[1]):
                    return
            except Exception:
                pass
            objc.super(page_cls, self).mouseMoved_(event)

        def cursorUpdate_(self, event):
            try:
                host, xy = own(self, event.locationInWindow())
                if host is not None and host.passes(xy[0], xy[1]):
                    return
            except Exception:
                pass
            objc.super(page_cls, self).cursorUpdate_(event)
        # build 149: PyObjC adds a category's methods only when the category bears the very name of the class it extends
        # (objc/_category.py: "Category name must be same as class name"); build 148 named it otherwise, so on GitHub's Mac the
        # page stayed solid and the side buttons kept their column. The three methods alone are given, under pywebview's own name.
        cat = objc.Category(page_cls)
        type(cat)(page_cls.__name__, (cat,), {"hitTest_": hitTest_, "mouseMoved_": mouseMoved_, "cursorUpdate_": cursorUpdate_})
        _MAC["clear"] = True
    except Exception:
        _tab_note("" + APP_NAME + "'s page could not be made clear over the tabs; the side buttons keep their column", True)
        _MAC["clear"] = False
    return _MAC["clear"]


# build 165: the trackers kept off the pages in tabs. Written for the family by hand: the hosts that follow a person from site to site
# (advertising, measurement, session recording, data brokers), blocked only when another site loads them, so a site of their own still
# opens when it is visited. The Mac lays them on every tab as WebKit's own content rules; Windows's WebView2 has its own Strict
# tracking prevention, set on every tab since build 148.
TRACKER_DOMAINS = (
    "doubleclick.net", "googleadservices.com", "googlesyndication.com", "google-analytics.com", "googletagmanager.com",
    "googletagservices.com", "2mdn.net", "app-measurement.com", "adservice.google.com", "facebook.net", "amazon-adsystem.com",
    "assoc-amazon.com", "demdex.net", "omtrdc.net", "2o7.net", "everesttech.net", "bluekai.com", "addthis.com", "krxd.net",
    "exelator.com", "eyeota.net", "adnxs.com", "criteo.com", "criteo.net", "rubiconproject.com", "pubmatic.com", "openx.net",
    "casalemedia.com", "indexww.com", "sharethrough.com", "triplelift.com", "3lift.com", "smartadserver.com", "adform.net",
    "yieldmo.com", "gumgum.com", "teads.tv", "outbrain.com", "taboola.com", "revcontent.com", "mgid.com", "zemanta.com",
    "media.net", "contextweb.com", "sovrn.com", "lijit.com", "bidswitch.net", "adsrvr.org", "mathtag.com", "rlcdn.com",
    "agkn.com", "tapad.com", "adroll.com", "quantserve.com", "quantcount.com", "scorecardresearch.com", "imrworldwide.com",
    "chartbeat.com", "chartbeat.net", "parsely.com", "hotjar.com", "hotjar.io", "fullstory.com", "mouseflow.com", "crazyegg.com",
    "luckyorange.com", "inspectlet.com", "smartlook.com", "quantummetric.com", "contentsquare.net", "clicktale.net",
    "sessioncam.com", "decibelinsight.net", "segment.com", "segment.io", "mixpanel.com", "amplitude.com", "heapanalytics.com",
    "kissmetrics.com", "woopra.com", "statcounter.com", "nr-data.net", "optimizely.com", "zedo.com", "serving-sys.com",
    "flashtalking.com", "moatads.com", "doubleverify.com", "adsafeprotected.com", "hs-analytics.net", "clarity.ms",
    "sc-static.net", "disqusads.com", "adition.com", "adtech.de", "advertising.com", "bidr.io", "adsymptotic.com", "dotomi.com",
    "emxdgt.com", "33across.com", "yieldlab.net", "smaato.net", "inmobi.com", "mookie1.com",
)


TRACKER_HOSTS = (
    "bat.bing.com", "analytics.twitter.com", "static.ads-twitter.com", "ads-api.twitter.com", "analytics.tiktok.com",
    "mc.yandex.ru", "hm.baidu.com", "ads.yahoo.com", "analytics.yahoo.com", "track.hubspot.com", "munchkin.marketo.net",
    "pi.pardot.com", "tr.snapchat.com", "js-agent.newrelic.com", "snap.licdn.com", "px.ads.linkedin.com", "ct.pinterest.com",
    "q.quora.com", "events.redditmedia.com", "connect.facebook.net",
)


TRACKERS_V = 1


def _tracker_rules():
    out = []
    for d in TRACKER_DOMAINS:
        out.append({"trigger": {"url-filter": "^[^:]+://+([^:/]+\\.)?" + d.replace(".", "\\.") + "[:/]", "load-type": ["third-party"]},
                    "action": {"type": "block"}})
    for h in TRACKER_HOSTS:
        out.append({"trigger": {"url-filter": "^[^:]+://+" + h.replace(".", "\\.") + "[:/]", "load-type": ["third-party"]},
                    "action": {"type": "block"}})
    return _json.dumps(out, separators=(",", ":"))


def _mac_rules(ucc=None):
    """build 165: the trackers' list, compiled once by WebKit (and kept by it between runs), laid on each tab's controller; a tab made
    before it is ready is given it as soon as it is. Called on the main thread."""
    st = _MAC.setdefault("rules", {"list": None, "wait": [], "asked": False, "failed": False})
    if ucc is not None:
        if st["list"] is not None:
            try:
                ucc.addContentRuleList_(st["list"])
            except Exception:
                _tab_note("the trackers' list could not be laid on a tab", True)
        elif not st["failed"]:
            st["wait"].append(ucc)
    if st["asked"]:
        return st["list"] is not None
    st["asked"] = True
    try:
        import WebKit
        store = WebKit.WKContentRuleListStore.defaultStore()
        ident = "apptabs-trackers-%d" % TRACKERS_V

        def done(rl, err):
            if rl is None:
                st["failed"] = True
                st["wait"] = []
                _tab_note("the trackers' list was not compiled: %s" % err)
                return
            st["list"] = rl
            for c in st["wait"]:
                try:
                    c.addContentRuleList_(rl)
                except Exception:
                    _tab_note("the trackers' list could not be laid on a tab", True)
            st["wait"] = []

        def looked(rl, err):
            if rl is not None:
                done(rl, None)
                return
            try:
                store.compileContentRuleListForIdentifier_encodedContentRuleList_completionHandler_(ident, _tracker_rules(), done)
            except Exception:
                st["failed"] = True
                _tab_note("the trackers' list could not be compiled", True)

        store.lookUpContentRuleListForIdentifier_completionHandler_(ident, looked)
    except Exception:
        st["failed"] = True
        _tab_note("the trackers' list (an older macOS)", True)
    return st["list"] is not None


def _mac_store():
    """build 148: the pages in tabs keep their cookies and data in a store of their own (macOS 14 and later), apart from the app's own
    library, so clearing them can never touch the app's; before macOS 14, the computer's store, cleared record by record (never the app's)."""
    if "store" in _MAC:
        return _MAC["store"]
    import WebKit
    store, own = None, False
    try:
        if hasattr(WebKit.WKWebsiteDataStore, "dataStoreForIdentifier_"):
            import Foundation
            path = os.path.join(storage_dir(), "tabs_store_id.txt")
            sid = ""
            try:
                with open(path, encoding="utf-8") as f:
                    sid = f.read().strip()
            except Exception:
                sid = ""
            u = Foundation.NSUUID.alloc().initWithUUIDString_(sid) if sid else None
            if u is None:
                u = Foundation.NSUUID.UUID()
                try:
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(str(u.UUIDString()))
                except Exception:
                    pass
            store = WebKit.WKWebsiteDataStore.dataStoreForIdentifier_(u)
            own = store is not None
    except Exception:
        _tab_note("the tabs' own store (macOS 14 and later)", True)
        store = None
    if store is None:
        store = WebKit.WKWebsiteDataStore.defaultDataStore()
    _MAC["store"], _MAC["store_own"] = store, own
    return store


def _mac_who(frame):
    try:
        o = frame.securityOrigin()
        return str(o.host()) or "This page"
    except Exception:
        return "This page"


def _mac_alert(title, text, kind, default=""):
    import AppKit
    a = AppKit.NSAlert.alloc().init()
    a.setMessageText_(str(title)[:120])
    a.setInformativeText_(str(text)[:4000])
    a.addButtonWithTitle_("OK")
    field = None
    if kind in ("confirm", "prompt"):
        a.addButtonWithTitle_("Cancel")
    if kind == "prompt":
        field = AppKit.NSTextField.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, 320, 24))
        field.setStringValue_(default)
        a.setAccessoryView_(field)
    r = a.runModal()
    ok = r == AppKit.NSAlertFirstButtonReturn
    if kind == "prompt":
        return str(field.stringValue()) if ok else None
    return ok


def _mac_host_of(win):
    """Which the app window a key was pressed in."""
    if win is None:
        return None
    for h in list(_TAB_STATE["hosts"]):
        w = getattr(h.native, "win", None)
        if w is not None and (w is win or w == win):
            return h
    return None


def _mac_key_cmd(event):
    """The browser's keys, read from the key itself (a page cannot make these)."""
    import AppKit
    f = int(event.modifierFlags())
    cmd, ctrl = f & int(AppKit.NSEventModifierFlagCommand), f & int(AppKit.NSEventModifierFlagControl)
    shift, alt = f & int(AppKit.NSEventModifierFlagShift), f & int(AppKit.NSEventModifierFlagOption)
    ch = str(event.charactersIgnoringModifiers() or "").lower()
    code = int(event.keyCode())
    if ctrl and code == 48:  # Tab
        return "prev" if shift else "next"
    if not cmd or ctrl:
        return ""
    if alt and code in (123, 124):  # the arrows, as Chrome has them
        return "prev" if code == 123 else "next"
    if alt:
        return ""
    if ch == "t":
        return "reopen" if shift else "newtab"
    if ch == "w" and not shift:
        return "close"
    if ch == "n":
        return "newpriv" if shift else "newwin"   # build 165: ⇧⌘N, a private window
    if ch == "l":
        return "addr"
    if ch == "r":
        return "reload"
    if ch in ("[", "{"):
        return "prev" if shift else "back"
    if ch in ("]", "}"):
        return "next" if shift else "forward"
    if ch in ("=", "+"):
        return "zoomin"
    if ch == "-":
        return "zoomout"
    if ch == "0":
        return "zoom0"
    if len(ch) == 1 and ch in "123456789":
        return "nth" + ch
    return ""


class _MacTabs:
    """The Mac's tabs: a WKWebView each, laid over the app's page in the window (build 147)."""

    KVO = ("title", "URL", "loading", "canGoBack", "canGoForward", "estimatedProgress")

    def __init__(self, host):
        self.host = host
        self.box = None
        self.page = None
        self.win = None
        self.floating = False       # build 148: the app's page clear over the tabs
        self.downloads = set()      # build 148: the downloads under way (their delegates)
        self.pstore = None          # build 165: the private tabs' store, in memory only, gone with the last of them

    def features(self):
        import WebKit
        return {"icons": True, "dark": True, "find": True, "print": True, "zoom": True, "clear": True,
                "float": bool(self.floating), "downloads": hasattr(WebKit, "WKDownload"),
                "private": hasattr(WebKit.WKWebsiteDataStore, "nonPersistentDataStore"),
                "trackers": "list" if hasattr(WebKit, "WKContentRuleListStore") else ""}

    def _private_store(self):
        """build 165: the private tabs' store: nothing written to the disk, shared by this window's private tabs while one is open"""
        import WebKit
        if self.pstore is None:
            self.pstore = WebKit.WKWebsiteDataStore.nonPersistentDataStore()
        return self.pstore

    def on_ui(self, fn):
        from PyObjCTools import AppHelper
        AppHelper.callAfter(fn)

    def _sync(self, fn, wait=6.0):
        done, out = _threading.Event(), {}

        def run():
            try:
                out["v"] = fn()
            except Exception:
                _tab_note("the Mac's tabs", True)
                out["v"] = None
            finally:
                done.set()
        self.on_ui(run)
        done.wait(wait)
        return out.get("v")

    def setup(self):
        return bool(self._sync(self._setup))

    def _setup(self):
        import AppKit
        from webview.platforms.cocoa import BrowserView
        inst = BrowserView.instances.get(self.host.window.uid)
        if inst is None or inst.webview is None:
            return False
        win, page = inst.window, inst.webview
        content = win.contentView()
        C = _mac_classes()
        if content is not None and content.isKindOfClass_(C["Frame"]):
            box = content
        else:
            box = C["Frame"].alloc().initWithFrame_(content.frame() if content is not None else win.contentRectForFrameRect_(win.frame()))
            box.setAutoresizesSubviews_(True)
            win.setContentView_(box)
            page.removeFromSuperview()
            page.setFrame_(box.bounds())
            page.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable)
            box.addSubview_(page)
            win.makeFirstResponder_(page)
        self.box, self.page, self.win = box, page, win
        self._keys()
        # build 148: the app's page clear over the tabs, so the side buttons, the notes and the sheets stand on the live page
        try:
            if CLEAR_PAGE and _mac_clear_page(page.__class__):
                done = False
                for key, val in (("drawsBackground", False), ("drawsTransparentBackground", True)):
                    try:
                        page.setValue_forKey_(val, key)
                        done = True
                        break
                    except Exception:
                        continue
                self.floating = done
        except Exception:
            _tab_note("" + APP_NAME + "'s clear page", True)
            self.floating = False
        return True

    def _keys(self):
        if _TAB_STATE["monitor"] is not None:
            return
        import AppKit

        def heard(event):
            try:
                cmd = _mac_key_cmd(event)
                if not cmd:
                    return event
                host = _mac_host_of(event.window())
                if host is None or not host.native:
                    return event
                if host.active == 0 and cmd in ("close", "reload", "back", "forward", "zoomin", "zoomout", "zoom0"):
                    return event  # the app's own page: its keys as they were
                if cmd in ("zoomin", "zoomout", "zoom0"):
                    host.native.zoom(host.active, cmd)
                    return None
                host.key(cmd, trusted=True)
                return None
            except Exception:
                _tab_note("a key", True)
                return event
        mask = getattr(AppKit, "NSEventMaskKeyDown", None) or AppKit.NSKeyDownMask
        _TAB_STATE["monitor"] = AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(mask, heard)

    def _view(self, tid, config=None):
        import AppKit
        import WebKit
        C = _mac_classes()
        if config is None:
            config = WebKit.WKWebViewConfiguration.alloc().init()
            config.setWebsiteDataStore_(self._private_store() if tid in self.host.private_tabs else _mac_store())
            config.setUserContentController_(WebKit.WKUserContentController.alloc().init())
        try:
            config.setApplicationNameForUserAgent_("Version/18.0 Safari/605.1.15")
        except Exception:
            pass
        # build 148: safer browsing: known hosts reached over https, the warning before a site known for fraud, no window opened by a script alone
        try:
            config.setUpgradeKnownHostsToHTTPS_(True)
        except Exception:
            pass
        self._scripts(config.userContentController())
        _mac_rules(config.userContentController())   # build 165: the trackers kept off
        prefs = config.preferences()
        for setter, val in (("setFraudulentWebsiteWarningEnabled_", True), ("setJavaScriptCanOpenWindowsAutomatically_", False)):
            try:
                getattr(prefs, setter)(val)
            except Exception:
                pass
        for key, val in (("elementFullscreenEnabled", True), ("fullScreenEnabled", True)):
            try:
                prefs.setValue_forKey_(val, key)
                break
            except Exception:
                continue
        r = self.frame_rect()
        wv = WebKit.WKWebView.alloc().initWithFrame_configuration_(r, config)
        wv.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable)
        try:
            wv.setAllowsBackForwardNavigationGestures_(True)
            wv.setAllowsMagnification_(True)
        except Exception:
            pass
        d = C["Delegate"].alloc().initWithTabs_id_(self, tid)
        wv.setNavigationDelegate_(d)
        wv.setUIDelegate_(d)
        for k in self.KVO:
            wv.addObserver_forKeyPath_options_context_(d, k, 0, None)
        wv.setHidden_(True)
        self._appearance(wv)
        if self.floating and self.page is not None:
            self.box.addSubview_positioned_relativeTo_(wv, AppKit.NSWindowBelow, self.page)   # build 148: under the app's clear page
        else:
            self.box.addSubview_(wv)
        self.host.views[tid] = (wv, d)
        return wv

    # ---- build 148: what each page is given (no scroll bar; by night, darkened with care), the sites' logos, and the rest
    def _scripts(self, ucc):
        import WebKit
        if ucc is None:
            return
        try:
            ucc.removeAllUserScripts()
            start, end = WebKit.WKUserScriptInjectionTimeAtDocumentStart, WebKit.WKUserScriptInjectionTimeAtDocumentEnd
            dark, mode = self.host.dark_now()
            for src, when in ((NOBAR_JS, start), (dark_js(mode), end)):
                ucc.addUserScript_(WebKit.WKUserScript.alloc().initWithSource_injectionTime_forMainFrameOnly_(src, when, False))
        except Exception:
            _tab_note("a tab's own sheet (no scroll bar, night)", True)

    def _appearance(self, wv):
        import AppKit
        try:
            dark, mode = self.host.dark_now()
            name = AppKit.NSAppearanceNameDarkAqua if dark else AppKit.NSAppearanceNameAqua
            wv.setAppearance_(AppKit.NSAppearance.appearanceNamed_(name))
        except Exception:
            _tab_note("a tab's appearance", True)

    def theme(self, t):
        def run():
            dark, mode = self.host.dark_now()
            js = dark_js(mode)
            for i, (wv, d) in list(self.host.views.items()):
                self._appearance(wv)
                try:
                    self._scripts(wv.configuration().userContentController())
                    wv.evaluateJavaScript_completionHandler_(js, None)
                except Exception:
                    _tab_note("night on a page", True)
                self.look(i, 1.8)
        self.on_ui(run)

    def _eval(self, wv, js, wait=6.0):
        """A script run in a tab's page, its answer waited for (never on the window's own thread)."""
        done, out = _threading.Event(), {}

        def answered(value, error):
            out["v"] = value
            done.set()

        def run():
            try:
                wv.evaluateJavaScript_completionHandler_(js, answered)
            except Exception:
                done.set()
        self.on_ui(run)
        done.wait(wait)
        return out.get("v")

    def look(self, tid, delay=0.0):
        """build 152: whether the page in a tab shows a dark look or a light one (LOOK_JS), told to the host"""
        def answered(value, error):
            try:
                self.host.look_of(tid, value)
            except Exception:
                pass

        def run():
            v = self.host.views.get(tid)
            if not v:
                return
            try:
                v[0].evaluateJavaScript_completionHandler_(LOOKSIG_JS, answered)   # build 155: with the logos' signature
            except Exception:
                _tab_note("a page's look", True)
        if delay:
            _threading.Timer(delay, lambda: self.on_ui(run)).start()
        else:
            self.on_ui(run)

    def icons_again(self, tid):
        """build 155: the page changed the logo it shows: read it again"""
        def run():
            v = self.host.views.get(tid)
            if v:
                self.icons(tid, v[0])
        self.on_ui(run)

    def icons(self, tid, wv):
        self.look(tid, 1.8)   # build 152: after the app's care has had its second look (DARK_JS: 1.5 seconds)

        def answered(value, error):
            try:
                o = _json.loads(str(value or "{}"))
                if o.get("icons"):
                    self.host.icon_for(tid, o.get("icons"), str(o.get("page") or ""), sig=str(o.get("sig") or ""), dark=bool(o.get("dark")))
            except Exception:
                _tab_note("a page's logo", True)
        try:
            wv.evaluateJavaScript_completionHandler_(ICON_JS, answered)
        except Exception:
            _tab_note("a page's logo could not be read", True)

    def find(self, tid, text, back):
        v = self.host.views.get(tid)
        if not v:
            return None
        js = FIND_JS.replace("__Q__", _json.dumps(text)).replace("__B__", "true" if back else "false")
        try:
            return _json.loads(str(self._eval(v[0], js) or "{}"))
        except Exception:
            return None

    def print_page(self, tid):
        def run():
            import AppKit
            v = self.host.views.get(tid)
            if not v:
                return
            try:
                op = v[0].printOperationWithPrintInfo_(AppKit.NSPrintInfo.sharedPrintInfo())
                op.setShowsPrintPanel_(True)
                op.setShowsProgressPanel_(True)
                try:
                    op.view().setFrame_(v[0].bounds())
                except Exception:
                    pass
                op.runOperationModalForWindow_delegate_didRunSelector_contextInfo_(self.win, None, None, None)
            except Exception:
                _tab_note("a page could not be printed (macOS 11 and later)", True)
        self.on_ui(run)

    def download(self, dl):
        try:
            C = _mac_classes()
            d = C["Download"].alloc().initWithTabs_(self)
            self.downloads.add(d)
            dl.setDelegate_(d)
        except Exception:
            _tab_note("a download", True)

    def focus_page(self):
        def run():
            if self.page is not None and self.win is not None:
                self.win.makeFirstResponder_(self.page)
        self.on_ui(run)

    def clear(self, what):
        """The sites' cookies and data, or their cache: never the app's own (its library lives in another store, or is passed over)."""
        import WebKit
        done, out = _threading.Event(), {"ok": False}

        def finished():
            out["ok"] = True
            done.set()

        def run():
            try:
                store = _mac_store()
                if what.get("cookies"):
                    types = WebKit.WKWebsiteDataStore.allWebsiteDataTypes()
                else:
                    import Foundation
                    names = [getattr(WebKit, n, None) for n in ("WKWebsiteDataTypeDiskCache", "WKWebsiteDataTypeMemoryCache",
                                                                 "WKWebsiteDataTypeOfflineWebApplicationCache", "WKWebsiteDataTypeFetchCache")]
                    types = Foundation.NSSet.setWithArray_([n for n in names if n])
                if _MAC.get("store_own"):
                    import Foundation
                    store.removeDataOfTypes_modifiedSince_completionHandler_(types, Foundation.NSDate.distantPast(), finished)
                else:
                    def records(recs):
                        try:
                            keep = [r for r in (recs or []) if str(r.displayName() or "").lower() not in ("127.0.0.1", "localhost", "::1")]
                            store.removeDataOfTypes_forDataRecords_completionHandler_(types, keep, finished)
                        except Exception:
                            _tab_note("the sites' data, record by record", True)
                            done.set()
                    store.fetchDataRecordsOfTypes_completionHandler_(types, records)
            except Exception:
                _tab_note("the sites' data could not be cleared", True)
                done.set()
        self.on_ui(run)
        done.wait(20)
        return {"ok": bool(out["ok"])}

    def frame_rect(self):
        import AppKit
        r = self.host.rect
        if not r:
            b = self.box.bounds()
            return AppKit.NSMakeRect(0, 96, max(0, b.size.width - 64), max(0, b.size.height - 96))
        return AppKit.NSMakeRect(r[0], r[1], r[2], r[3])

    @staticmethod
    def _load_into(wv, url):
        """build 173: a page on the web is asked for; a page on this computer (a file the computer handed) is read, its folder with it, so
        its pictures and its own links come too"""
        import Foundation
        u = Foundation.NSURL.URLWithString_(url)
        if url.startswith("file://") and u is not None:
            wv.loadFileURL_allowingReadAccessToURL_(u, u.URLByDeletingLastPathComponent())
        else:
            wv.loadRequest_(Foundation.NSURLRequest.requestWithURL_(u))

    def create(self, tid, url):
        def make():
            wv = self._view(tid)
            self._load_into(wv, url)
        self.on_ui(make)

    def adopt(self, config, url):
        """Called by WebKit on the main thread: the new view must be made with WebKit's own configuration and handed back."""
        with _TAB_STATE["lock"]:
            tid = _TAB_STATE["next"]
            _TAB_STATE["next"] += 1
        priv = False
        try:
            priv = not bool(config.websiteDataStore().isPersistent())   # build 165: a private tab's page opens a private tab
        except Exception:
            priv = False
        if priv:
            self.host.private_tabs.add(tid)
        wv = self._view(tid, config)
        self.host.adopted(tid, url, active=True, private=priv)
        return wv

    def from_page(self, url, active=False):
        tid = self.host.open(url, active=active)
        if tid:
            tab_push(self.host.window, {"t": "new", "id": tid, "url": url, "active": bool(active), "loading": True})

    def destroy(self, tid):
        def put_away():
            v = self.host.views.pop(tid, None)
            if not v:
                return
            wv, d = v
            for k in self.KVO:
                try:
                    wv.removeObserver_forKeyPath_(d, k)
                except Exception:
                    pass
            try:
                wv.stopLoading()
                wv.setNavigationDelegate_(None)
                wv.setUIDelegate_(None)
                wv.loadHTMLString_baseURL_("", None)
                wv.removeFromSuperview()
            except Exception:
                _tab_note("a tab was not put away", True)
            if not self.host.private_tabs:
                self.pstore = None      # build 165: the last private tab gone, what they kept in memory goes with it
        self.on_ui(put_away)

    def show(self, tid, hidden=False):
        def run():
            for i, (wv, d) in list(self.host.views.items()):
                wv.setHidden_(not (i == tid and not hidden))
            if tid and not hidden and tid in self.host.views:
                wv = self.host.views[tid][0]
                wv.setFrame_(self.frame_rect())
                if self.win is not None:
                    self.win.makeFirstResponder_(wv)
            elif self.page is not None and self.win is not None:
                self.win.makeFirstResponder_(self.page)
        self.on_ui(run)

    def place(self, r):
        def run():
            f = self.frame_rect()
            for wv, d in self.host.views.values():
                wv.setFrame_(f)
        self.on_ui(run)

    def go(self, tid, what):
        def run():
            v = self.host.views.get(tid)
            if v:
                getattr(v[0], {"back": "goBack", "forward": "goForward", "reload": "reload", "stop": "stopLoading"}[what])()
        self.on_ui(run)

    def load(self, tid, url):
        def run():
            v = self.host.views.get(tid)
            if v:
                self._load_into(v[0], url)
        self.on_ui(run)

    def zoom(self, tid, how):
        def run():
            v = self.host.views.get(tid)
            if not v:
                return
            try:
                z = float(v[0].pageZoom())
                z = 1.0 if how == "zoom0" else max(0.5, min(3.0, z * (1.1 if how == "zoomin" else 1 / 1.1)))
                v[0].setPageZoom_(z)
                tab_push(self.host.window, {"t": "zoom", "id": tid, "z": round(z, 2)})   # build 148: the zoom shown in the address
            except Exception:
                _tab_note("a page's zoom (macOS 11 and later)")
        self.on_ui(run)
        return None

    def snapshot(self, tid, done):
        def run():
            import base64
            import AppKit
            import WebKit
            v = self.host.views.get(tid)
            if not v:
                done(None)
                return

            def taken(image, error):
                try:
                    if image is None:
                        done(None)
                        return
                    rep = AppKit.NSBitmapImageRep.imageRepWithData_(image.TIFFRepresentation())
                    jpeg = getattr(AppKit, "NSBitmapImageFileTypeJPEG", None)
                    if jpeg is None:
                        jpeg = AppKit.NSJPEGFileType
                    data = rep.representationUsingType_properties_(jpeg, {AppKit.NSImageCompressionFactor: 0.62})
                    done("data:image/jpeg;base64," + base64.b64encode(bytes(data)).decode("ascii"))
                except Exception:
                    _tab_note("a page's picture", True)
                    done(None)
            try:
                v[0].takeSnapshotWithConfiguration_completionHandler_(WebKit.WKSnapshotConfiguration.alloc().init(), taken)
            except Exception:
                _tab_note("a page's picture could not be taken", True)
                done(None)
        self.on_ui(run)

    # what a tab tells, on the main thread
    def tell(self, tid, wv, **more):
        try:
            u = wv.URL()
            self.host.told(tid, url=str(u.absoluteString()) if u is not None else "", title=str(wv.title() or ""),
                           loading=bool(wv.isLoading()), back=bool(wv.canGoBack()), fwd=bool(wv.canGoForward()),
                           progress=round(float(wv.estimatedProgress()), 2), **more)
        except Exception:
            _tab_note("what a tab became", True)

    def failed(self, tid, wv, error):
        try:
            code = int(error.code())
            if code == -999:  # a load replaced by another: not a failure
                return
            msg = str(error.localizedDescription() or "")
        except Exception:
            msg = ""
        self.tell(tid, wv, err=msg[:200] or "failed")
        try:
            if not wv.URL() or str(wv.URL().absoluteString()) in ("", "about:blank"):
                wv.loadHTMLString_baseURL_(_tab_error_page(msg), None)
        except Exception:
            pass


def _tab_error_page(msg):
    import html as _h
    return ("<!doctype html><meta charset=utf-8><title>" + APP_NAME + "</title><body style=\"font:15px -apple-system,'Segoe UI',sans-serif;"
            "color:#45434b;background:#fbfaf5;display:grid;place-items:center;height:90vh;margin:0\"><div style=\"max-width:30rem;"
            "text-align:center\"><p style=\"font:600 1.4rem Georgia,serif;color:#61386a;margin:0 0 .6rem\">This page could not be reached."
            "</p><p>%s</p></div>" % _h.escape(msg or "Check the address and the connection, then reload."))


# ------------------------------------------------ Windows: a WebView2 of its own for each tab, in the app's form
class _WinTabs:
    """Windows's tabs: a WebView2 control each, laid over the app's page in the form (build 147). The page's pixels are scaled by
    its own devicePixelRatio, as the form counts the screen's pixels."""

    def __init__(self, host):
        self.host = host
        self.form = None
        self.page = None
        self.full = None
        self.dark_ids = {}      # build 148: each tab's night script, so it can be taken back
        self.profiled = None    # build 148: whether the tabs keep their data in a profile of their own
        self.private_ok = False  # build 165: whether this WebView2 can open a tab InPrivate
        self.cuts = {}          # build 172: per tab, the parts of the app cut out of its view (as last given to Windows)
        self.rgn = None         # build 172: Windows's own region calls (gdi32, user32), made once

    def features(self):
        # build 172: "cut": the parts of the app over the page are cut out of the page's view (cut), so they stand over the live page
        return {"icons": True, "dark": True, "find": True, "print": True, "zoom": True, "clear": True, "float": False, "cut": True,
                "downloads": True, "private": bool(self.private_ok), "trackers": "strict"}

    # ---- build 172: the app over the live page on Windows. Her words (2 December 2026): "the sticky notes do float on top of the website
    # pages but they still everything going on on the website and disrupts the website from running, please fix this issue on all of
    # my apps web browsers"; and of the side buttons: "I want the side buttons to actually float on top of the webpages". A page's
    # WebView2 is a window of its own laid over the app's page, and a window cannot be clear where the app's page should show (the Mac's
    # web views can: _mac_clear_page). Until now the page was set aside under a still picture whenever a note, a menu or a panel came
    # over it (the page stopped: no video, no typing, nothing moving), and the side buttons kept a column of their own. Now each part
    # of the app over the page is cut out of the page's window (its window region, SetWindowRgn): the app's own page shows through the
    # cut, takes the pointer there, and the page around it stays live. Only a sheet over all of it (modal) still sets the page aside.
    def cut(self):
        self.on_ui(self._cut)

    def _regions(self):
        if self.rgn is None:
            import ctypes
            from ctypes import wintypes as w
            g, u = ctypes.WinDLL("gdi32"), ctypes.WinDLL("user32")   # private handles: the app's other calls keep their own types
            g.CreateRectRgn.restype, g.CreateRectRgn.argtypes = w.HRGN, [ctypes.c_int] * 4
            g.CreateRoundRectRgn.restype, g.CreateRoundRectRgn.argtypes = w.HRGN, [ctypes.c_int] * 6
            g.CombineRgn.restype, g.CombineRgn.argtypes = ctypes.c_int, [w.HRGN, w.HRGN, w.HRGN, ctypes.c_int]
            g.DeleteObject.restype, g.DeleteObject.argtypes = w.BOOL, [w.HGDIOBJ]
            u.SetWindowRgn.restype, u.SetWindowRgn.argtypes = ctypes.c_int, [w.HWND, w.HRGN, w.BOOL]
            self.rgn = (g, u)
        return self.rgn

    def _cut(self):
        import math
        sol = self.host.solid or {}
        k = float((self.host.rect or (0, 0, 0, 0, 1.0))[4] or 1.0)
        for i, (wv, d) in list(self.host.views.items()):
            try:
                if sol.get("modal") and i == self.host.active and self.full != i:
                    continue                               # a sheet over it all: the still picture stands in (lower)
                b = wv.Bounds
                parts = []
                if i == self.host.active and self.full != i:
                    for q in sol.get("rects") or ():
                        x, y = int(math.floor(q[0] * k)) - b.X, int(math.floor(q[1] * k)) - b.Y
                        cw, ch = int(math.ceil(q[2] * k)), int(math.ceil(q[3] * k))
                        if cw <= 0 or ch <= 0 or x >= b.Width or y >= b.Height or x + cw <= 0 or y + ch <= 0:
                            continue
                        r = int(round(min(float(q[4]) * k if len(q) > 4 else 0.0, cw / 2.0, ch / 2.0)))
                        parts.append((x, y, cw, ch, r))
                key = (b.Width, b.Height, tuple(parts))
                if self.cuts.get(i) == key:
                    continue
                g, u = self._regions()
                hwnd = int(wv.Handle.ToInt64())
                if not parts:
                    u.SetWindowRgn(hwnd, None, True)         # the whole view again
                else:
                    whole = g.CreateRectRgn(0, 0, b.Width, b.Height)
                    for (x, y, cw, ch, r) in parts:
                        hole = g.CreateRoundRectRgn(x, y, x + cw, y + ch, 2 * r, 2 * r) if r >= 2 else g.CreateRectRgn(x, y, x + cw, y + ch)
                        g.CombineRgn(whole, whole, hole, 4)    # RGN_DIFF
                        g.DeleteObject(hole)
                    if not u.SetWindowRgn(hwnd, whole, True):  # Windows keeps the region it is given; only a refused one is ours to free
                        g.DeleteObject(whole)
                self.cuts[i] = key
            except Exception:
                _tab_note("a part of " + APP_NAME + " over the page could not be cut out of its view", True)

    def on_ui(self, fn):
        from System import Action
        try:
            self.form.BeginInvoke(Action(fn))
        except Exception:
            _tab_note("Windows's tabs could not reach the window", True)

    def _sync(self, fn):
        from System import Func, Type
        out = {}

        def run():
            try:
                out["v"] = fn()
            except Exception:
                _tab_note("Windows's tabs", True)
                out["v"] = None
        self.form.Invoke(Func[Type](run))
        return out.get("v")

    def setup(self):
        self.form = self.host.window.native
        if self.form is None:
            return False
        return bool(self._sync(self._setup))

    def _setup(self):
        browser = getattr(self.form, "browser", None)
        page = getattr(browser, "webview", None)
        if page is None or page.CoreWebView2 is None:
            return False
        self.page = page
        try:
            self.private_ok = hasattr(page.CoreWebView2.Environment, "CreateCoreWebView2ControllerOptions")
        except Exception:
            self.private_ok = False
        return True

    def px(self):
        import System.Drawing as D
        r, cs = self.host.rect, self.form.ClientSize
        if not r:
            return D.Rectangle(0, 96, max(0, cs.Width - 64), max(0, cs.Height - 96))
        k = r[4]
        return D.Rectangle(int(round(r[0] * k)), int(round(r[1] * k)), int(round(r[2] * k)), int(round(r[3] * k)))

    def create(self, tid, url, args=None, deferral=None):
        def make():
            from Microsoft.Web.WebView2.WinForms import WebView2
            import System.Drawing as D
            wv = WebView2()
            wv.DefaultBackgroundColor = D.Color.White
            wv.Bounds = self.px()
            try:
                import System
                import System.Windows.Forms as WF
                wv.Anchor = System.Enum.ToObject(WF.AnchorStyles, 15)  # top, bottom, left and right
            except Exception:
                pass
            self.form.Controls.Add(wv)
            wv.BringToFront()
            wv.Visible = (tid == self.host.active and not self.host.lowered)
            self.host.views[tid] = (wv, None)
            wv.CoreWebView2InitializationCompleted += lambda s, e: self._ready(tid, wv, url, e, args, deferral)
            env = self.page.CoreWebView2.Environment
            # build 148: the pages in tabs keep their cookies and data in a profile of their own ("the appWeb"), apart from the app's
            # library, so clearing them never touches the app's own; an older WebView2 shares the app's, and only cookies and the cache are cleared
            opts = None
            priv = tid in self.host.private_tabs
            if priv:
                # build 165: a private tab: InPrivate, in a profile of its own, nothing of it written to the disk
                try:
                    opts = env.CreateCoreWebView2ControllerOptions()
                    opts.ProfileName = APP_NAME + "Private"
                    opts.IsInPrivateModeEnabled = True
                except Exception:
                    _tab_note("a private tab could not be opened InPrivate (an older WebView2)", True)
                    self.form.Controls.Remove(wv)
                    self.host.views.pop(tid, None)
                    self.host.told(tid, loading=False, err="private")
                    if deferral is not None:
                        try:
                            deferral.Complete()
                        except Exception:
                            pass
                    return
                wv.EnsureCoreWebView2Async(env, opts)
                return
            if self.profiled is not False:
                try:
                    opts = env.CreateCoreWebView2ControllerOptions()
                    opts.ProfileName = APP_NAME + "Web"
                except Exception:
                    opts = None
            if opts is not None:
                try:
                    wv.EnsureCoreWebView2Async(env, opts)
                    self.profiled = True
                except Exception:
                    _tab_note("the tabs' own profile; " + APP_NAME + "'s is shared", True)
                    self.profiled = False
                    wv.EnsureCoreWebView2Async(env)
            else:
                self.profiled = False
                wv.EnsureCoreWebView2Async(env)
        self.on_ui(make)

    def _ready(self, tid, wv, url, e, args, deferral):
        try:
            if not e.IsSuccess:
                _tab_note("a tab's web view did not start: %s" % e.InitializationException)
                self.host.told(tid, loading=False, err="WebView2")
                return
            core = wv.CoreWebView2
            s = core.Settings
            s.AreDevToolsEnabled = False
            s.IsStatusBarEnabled = True
            s.AreBrowserAcceleratorKeysEnabled = True
            s.AreDefaultContextMenusEnabled = True
            s.IsZoomControlEnabled = True
            core.NavigationStarting += lambda c, a: self._starting(tid, a)
            core.NavigationCompleted += lambda c, a: self._done(tid, wv, a)
            core.SourceChanged += lambda c, a: self.tell(tid, wv)
            core.DocumentTitleChanged += lambda c, a: self.tell(tid, wv)
            core.HistoryChanged += lambda c, a: self.tell(tid, wv)
            core.NewWindowRequested += lambda c, a, opener=tid: self._new(a, opener)
            core.WindowCloseRequested += lambda c, a: self.host.closed_by_page(tid)
            core.ContainsFullScreenElementChanged += lambda c, a: self._fullscreen(tid, wv)
            core.WebMessageReceived += lambda c, a: self._message(a)
            core.AddScriptToExecuteOnDocumentCreatedAsync(TAB_KEYS_JS)
            # build 148: no scroll bar on any page (scrolling kept); safer browsing; night; the site's own logo; the zoom told
            core.AddScriptToExecuteOnDocumentCreatedAsync(NOBAR_JS)
            for name, val in (("IsReputationCheckingRequired", True), ("IsPasswordAutosaveEnabled", False), ("IsGeneralAutofillEnabled", False)):
                try:
                    setattr(s, name, val)
                except Exception:
                    pass
            try:
                from Microsoft.Web.WebView2.Core import CoreWebView2TrackingPreventionLevel as TPL
                core.Profile.PreferredTrackingPreventionLevel = TPL.Strict
            except Exception:
                _tab_note("tracking prevention (an older WebView2)")
            self._dark(tid, wv)
            try:
                core.FaviconChanged += lambda c, a: self._favicon(tid, wv)
            except Exception:
                _tab_note("the sites' logos (an older WebView2)")
            try:
                wv.ZoomFactorChanged += lambda c, a: tab_push(self.host.window, {"t": "zoom", "id": tid, "z": round(float(wv.ZoomFactor), 2)})
            except Exception:
                pass
            try:
                core.DownloadStarting += lambda c, a: self._download(a)
            except Exception:
                _tab_note("the downloads' list (an older WebView2)")
            if args is not None:
                args.NewWindow = core
                args.Handled = True
                deferral.Complete()
            elif url:
                core.Navigate(url)
        except Exception:
            _tab_note("a tab's web view could not be prepared", True)
            try:
                if deferral is not None:
                    deferral.Complete()
            except Exception:
                pass

    def _starting(self, tid, a):
        try:
            u = str(a.Uri or "")
            low = u.lower()
            if low.startswith("http://") or low.startswith("https://") or low.startswith("file:"):   # build 173: a handed page on this computer too
                if not tab_url_ok(u):
                    a.Cancel = True
            elif low.startswith("mailto:"):
                a.Cancel = True
                import webbrowser
                webbrowser.open(u)
            elif not (low.startswith("about:") or low.startswith("blob:") or low.startswith("data:")):
                a.Cancel = True
            elif low.startswith("data:"):
                a.Cancel = True
            if not a.Cancel:
                self.host.told(tid, loading=True, err="")
        except Exception:
            _tab_note("a tab's navigation could not be judged", True)

    def _done(self, tid, wv, a):
        err = ""
        try:
            if not a.IsSuccess:
                err = str(a.WebErrorStatus)
                if err in ("OperationCanceled", "Unknown"):
                    err = ""
        except Exception:
            pass
        self.tell(tid, wv, loading=False, err=err)
        self.look(tid, 1.8)   # build 152

    def look(self, tid, delay=0.0):
        """build 152: whether the page in a tab shows a dark look or a light one (LOOK_JS), told to the host"""
        def run():
            import time
            if delay:
                time.sleep(delay)
            try:
                v = self._script(tid, LOOKSIG_JS)   # build 155: with the logos' signature
                v = _json.loads(v) if v else ""
            except Exception:
                v = ""
            self.host.look_of(tid, v)
        _threading.Thread(target=run, name="app-look-ask", daemon=True).start()

    def _new(self, a, opener=0):
        """A page asks for a window (a link with a target, its script): a tab of this window, still tied to the page that asked (build 165:
        a private tab's page, a private tab)."""
        try:
            u = str(a.Uri or "")
            if u and not u.startswith("about:") and not tab_url_ok(u):
                a.Handled = True
                return
            deferral = a.GetDeferral()
            with _TAB_STATE["lock"]:
                tid = _TAB_STATE["next"]
                _TAB_STATE["next"] += 1
            priv = opener in self.host.private_tabs
            if priv:
                self.host.private_tabs.add(tid)
            self.host.info[tid] = {"url": u, "title": "", "loading": True, "back": False, "fwd": False, "progress": 0, "err": "", "private": priv}
            self.host.active = tid
            self.create(tid, "", a, deferral)
            tab_push(self.host.window, {"t": "new", "id": tid, "url": u, "active": True, "loading": True, "private": priv})
            self.show(tid)
        except Exception:
            _tab_note("a page's new window could not become a tab", True)

    def _message(self, a):
        try:
            m = str(a.TryGetWebMessageAsString() or "")
        except Exception:
            return
        if m.startswith("apptab-key:"):
            self.host.key(m[11:], trusted=False)

    def _fullscreen(self, tid, wv):
        try:
            if wv.CoreWebView2.ContainsFullScreenElement:
                self.full = tid
                wv.Bounds = self.form.ClientRectangle
                wv.BringToFront()
            else:
                self.full = None
                wv.Bounds = self.px()
            self._cut()                 # build 172: no cut while a page is full screen; back once it is not
        except Exception:
            _tab_note("a page's full screen", True)

    def tell(self, tid, wv, **more):
        try:
            core = wv.CoreWebView2
            if core is None:
                return
            self.host.told(tid, url=str(core.Source or ""), title=str(core.DocumentTitle or ""), back=bool(core.CanGoBack),
                           fwd=bool(core.CanGoForward), **more)
        except Exception:
            _tab_note("what a tab became", True)

    def destroy(self, tid):
        def put_away():
            v = self.host.views.pop(tid, None)
            self.cuts.pop(tid, None)
            if not v:
                return
            try:
                self.form.Controls.Remove(v[0])
                v[0].Dispose()
            except Exception:
                _tab_note("a tab was not put away", True)
        self.on_ui(put_away)

    def show(self, tid, hidden=False):
        def run():
            for i, (wv, d) in list(self.host.views.items()):
                on = i == tid and not hidden
                if on:
                    if self.full != i:
                        wv.Bounds = self.px()
                    wv.Visible = True
                    wv.BringToFront()
                else:
                    wv.Visible = False
            if not tid or hidden:
                try:
                    self.page.Focus()
                except Exception:
                    pass
            self._cut()                 # build 172: the parts of the app over the page, cut out of the view shown
        self.on_ui(run)

    def place(self, r):
        def run():
            b = self.px()
            for i, (wv, d) in self.host.views.items():
                if self.full != i:
                    wv.Bounds = b
            self._cut()                 # build 172: the cuts follow the view
        self.on_ui(run)

    def go(self, tid, what):
        def run():
            v = self.host.views.get(tid)
            core = v[0].CoreWebView2 if v else None
            if core is not None:
                {"back": core.GoBack, "forward": core.GoForward, "reload": core.Reload, "stop": core.Stop}[what]()
        self.on_ui(run)

    def load(self, tid, url):
        def run():
            v = self.host.views.get(tid)
            core = v[0].CoreWebView2 if v else None
            if core is not None:
                core.Navigate(url)
        self.on_ui(run)

    def zoom(self, tid, how):
        """build 148: the same three zoom keys as the Mac's, from the bar's ⋯ menu; WebView2's own Ctrl with + and - still work"""
        def run():
            v = self.host.views.get(tid)
            if not v:
                return
            try:
                z = float(v[0].ZoomFactor)
                z = 1.0 if how == "zoom0" else max(0.5, min(3.0, z * (1.1 if how == "zoomin" else 1 / 1.1)))
                v[0].ZoomFactor = z
            except Exception:
                _tab_note("a page's zoom", True)
        self.on_ui(run)
        return None

    # ---- build 148: night, the sites' logos, find, print, clearing
    def _dark(self, tid, wv):
        """The site's own dark look when the computer's night is asked for; by Night a light page darkened with care, by Day a dark
        page lightened with care (build 151)."""
        try:
            from Microsoft.Web.WebView2.Core import CoreWebView2PreferredColorScheme as PCS
            dark, mode = self.host.dark_now()
            core = wv.CoreWebView2
            core.Profile.PreferredColorScheme = PCS.Dark if dark else PCS.Light
            old = self.dark_ids.pop(tid, None)
            if old:
                try:
                    core.RemoveScriptToExecuteOnDocumentCreated(old)
                except Exception:
                    pass
            js = dark_js(mode)
            from System import Action, String
            from System.Threading.Tasks import Task

            def kept(task):
                try:
                    if not task.IsFaulted:
                        self.dark_ids[tid] = str(task.Result)
                except Exception:
                    pass
            core.AddScriptToExecuteOnDocumentCreatedAsync(js).ContinueWith(Action[Task[String]](kept))
            core.ExecuteScriptAsync(js)
        except Exception:
            _tab_note("night on a page", True)

    def theme(self, t):
        def run():
            for i, (wv, d) in list(self.host.views.items()):
                if wv.CoreWebView2 is not None:
                    self._dark(i, wv)
                    self.look(i, 1.8)
        self.on_ui(run)

    def icons_again(self, tid):
        """build 155: the page changed the logo it shows: read it again"""
        def run():
            v = self.host.views.get(tid)
            if v:
                self._favicon(tid, v[0])
        self.on_ui(run)

    def _favicon(self, tid, wv):
        """build 150: the page's own logos, by day and by night, read and fetched as on the Mac; WebView2's own favicon (one picture)
        only when the page names none that can be had."""
        try:
            page = str(wv.CoreWebView2.Source or "")
        except Exception:
            page = ""

        def png():
            self.on_ui(lambda: self._favicon_png(tid, wv))

        def asked():
            o = {}
            try:
                v = self._script(tid, ICON_JS)
                v = _json.loads(v) if v else ""
                o = _json.loads(v) if isinstance(v, str) and v else (v if isinstance(v, dict) else {})
            except Exception:
                o = {}
            if isinstance(o, dict) and o.get("icons"):
                self.host.icon_for(tid, o.get("icons"), str(o.get("page") or page), fallback=png, sig=str(o.get("sig") or ""), dark=bool(o.get("dark")))
            else:
                png()
        _threading.Thread(target=asked, name="app-icon-ask", daemon=True).start()

    def _favicon_png(self, tid, wv):
        try:
            import base64
            from System import Action
            from System.IO import MemoryStream
            from System.Threading.Tasks import Task
            from Microsoft.Web.WebView2.Core import CoreWebView2FaviconImageFormat as Fmt
            core = wv.CoreWebView2
            page = str(core.Source or "")

            def got(task):
                try:
                    if task.IsFaulted or task.Result is None:
                        return
                    ms = MemoryStream()
                    task.Result.CopyTo(ms)
                    data = bytes(ms.ToArray())
                    if data and len(data) <= ICON_MAX and _sniff_image(data) == "image/png":
                        tab_push(self.host.window, {"t": "icon", "id": tid, "src": "data:image/png;base64," + base64.b64encode(data).decode("ascii"), "url": page})
                except Exception:
                    _tab_note("a page's logo", True)
            core.GetFaviconAsync(Fmt.Png).ContinueWith(Action[Task](got))
        except Exception:
            _tab_note("a page's logo could not be read", True)

    def _script(self, tid, js, wait=6.0):
        """A script run in a tab's page, its answer waited for on the bridge's own thread (the window's thread is never held)."""
        done, out = _threading.Event(), {}

        def run():
            try:
                from System import Action, String
                from System.Threading.Tasks import Task
                v = self.host.views.get(tid)
                core = v[0].CoreWebView2 if v else None
                if core is None:
                    done.set()
                    return

                def answered(task):
                    try:
                        if not task.IsFaulted:
                            out["v"] = str(task.Result)
                    finally:
                        done.set()
                core.ExecuteScriptAsync(js).ContinueWith(Action[Task[String]](answered))
            except Exception:
                done.set()
        self.on_ui(run)
        done.wait(wait)
        return out.get("v")

    def find(self, tid, text, back):
        js = FIND_JS.replace("__Q__", _json.dumps(text)).replace("__B__", "true" if back else "false")
        try:
            v = self._script(tid, js)
            v = _json.loads(v) if v else "{}"
            return _json.loads(v) if isinstance(v, str) else v
        except Exception:
            return None

    def print_page(self, tid):
        def run():
            v = self.host.views.get(tid)
            core = v[0].CoreWebView2 if v else None
            if core is None:
                return
            try:
                core.ShowPrintUI()
            except Exception:
                core.ExecuteScriptAsync("window.print()")
        self.on_ui(run)

    def focus_page(self):
        def run():
            try:
                self.page.Focus()
            except Exception:
                pass
        self.on_ui(run)

    def _download(self, a):
        """build 148: a file a page offers, named in the app's list as it starts, ends or stops"""
        try:
            op = a.DownloadOperation
            name = os.path.basename(str(a.ResultFilePath or "")) or "download"
            tab_push(self.host.window, {"t": "download", "state": "start", "name": name})

            def changed(c, e):
                try:
                    st = str(op.State)
                    if st == "Completed":
                        tab_push(self.host.window, {"t": "download", "state": "done", "name": name, "where": "Downloads"})
                    elif st == "Interrupted":
                        tab_push(self.host.window, {"t": "download", "state": "failed", "name": name})
                except Exception:
                    pass
            op.StateChanged += changed
        except Exception:
            _tab_note("a download", True)

    def clear(self, what):
        """The sites' cookies and data, or their cache. In the tabs' own profile: everything they keep there. In the app's own (an older
        WebView2): cookies and the cache alone, never the stored data where the app keeps its library."""
        done, out = _threading.Event(), {"ok": False}

        def run():
            try:
                core = None
                for wv, d in self.host.views.values():
                    if wv.CoreWebView2 is not None:
                        core = wv.CoreWebView2
                        break
                if core is None and self.profiled is False:
                    core = self.page.CoreWebView2
                if core is None:
                    self._hidden_profile(lambda c: clear_in(c))   # no tab open: a hidden page in the tabs' own profile does it
                    return
                clear_in(core)
            except Exception:
                _tab_note("the sites' data could not be cleared", True)
                done.set()

        def clear_in(core):
            try:
                from System import Action
                from System.Threading.Tasks import Task
                from Microsoft.Web.WebView2.Core import CoreWebView2BrowsingDataKinds as K
                kinds = 0
                if what.get("cookies"):
                    kinds |= int(K.Cookies)
                    if self.profiled is True:
                        kinds |= int(K.AllSite)
                if what.get("cache"):
                    kinds |= int(K.DiskCache) | int(K.CacheStorage)
                import System

                def finished(task):
                    out["ok"] = not task.IsFaulted
                    done.set()
                core.Profile.ClearBrowsingDataAsync(System.Enum.ToObject(K, kinds)).ContinueWith(Action[Task](finished))
            except Exception:
                _tab_note("the sites' data could not be cleared", True)
                done.set()
        self.on_ui(run)
        done.wait(30)
        return {"ok": bool(out["ok"])}

    def _hidden_profile(self, fn):
        """A page of no size, never shown, in the tabs' own profile, made only to reach that profile (to clear it), then put away."""
        try:
            from Microsoft.Web.WebView2.WinForms import WebView2
            import System.Drawing as D
            wv = WebView2()
            wv.Visible = False
            wv.Bounds = D.Rectangle(0, 0, 1, 1)
            self.form.Controls.Add(wv)

            def ready(s, e):
                try:
                    if e.IsSuccess:
                        fn(wv.CoreWebView2)
                finally:
                    def gone():
                        try:
                            self.form.Controls.Remove(wv)
                            wv.Dispose()
                        except Exception:
                            pass
                    _threading.Timer(8.0, lambda: self.on_ui(gone)).start()
            wv.CoreWebView2InitializationCompleted += ready
            env = self.page.CoreWebView2.Environment
            opts = env.CreateCoreWebView2ControllerOptions()
            opts.ProfileName = APP_NAME + "Web"
            wv.EnsureCoreWebView2Async(env, opts)
        except Exception:
            _tab_note("the tabs' own profile could not be reached to clear it", True)

    def snapshot(self, tid, done):
        def run():
            try:
                from System import Action, Convert
                from System.IO import MemoryStream
                from System.Threading.Tasks import Task
                from Microsoft.Web.WebView2.Core import CoreWebView2CapturePreviewImageFormat as Fmt
                v = self.host.views.get(tid)
                core = v[0].CoreWebView2 if v else None
                if core is None:
                    done(None)
                    return
                ms = MemoryStream()

                def taken(task):
                    try:
                        done("data:image/jpeg;base64," + str(Convert.ToBase64String(ms.ToArray())) if not task.IsFaulted else None)
                    except Exception:
                        done(None)
                core.CapturePreviewAsync(Fmt.Jpeg, ms).ContinueWith(Action[Task](taken))
            except Exception:
                _tab_note("a page's picture could not be taken", True)
                done(None)
        self.on_ui(run)

