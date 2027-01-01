# INGENIUM  |  Copyright (c) 2026 Yannie D. Forest. All rights reserved.
# NO LICENCE IS GRANTED. See LICENCE.txt.
#
# 7.45: the Full and Gift editions' pages for the Windows build, so each can be
# installed as an app of its own (her words, 19 November 2026: "I want to be
# able to download and install the Gift and Full editions of Ingenium on my HP
# Windows computer and other devices"). 9.12: and for the Mac, Fire and iPhone
# builds too (her words, 30 December 2026: "I want Ingenium's Full, Gift adn
# Demo editions to be made for all of my devices and not just the Windows
# laptop"); each device repository keeps its own copy of this file.
#
# The editions are made with each release in the Mac mini repository's
# editions/ (source/build/release.py editions). This reads them from that
# repository at the same branch, and keeps each only when
#   * editions/README.txt names the same version as this repository's page, and
#   * the page's SHA-256 is the one that README lists for it.
# In the Mac mini repository itself, the editions/ of its own checkout are used
# when they are already of that version and fingerprint (9.12).
# The README is pushed with the editions, a moment after this repository's
# page, so it is asked again for up to 15 minutes before the build gives up.
# 9.17 (1 January 2027): each edition is kept in the repositories' form, as the
# master page is (tools/carried.py): its largest blocks (Clavis, the street of
# Babylon, the instruments' pictures, the Quiet Screen's visits) in files beside
# it, carried-<id>.txt, each listed in the README with its fingerprint. Each is
# read too, checked, and put back in its place, so the page written here is the
# whole page, as before (her word of full parity across the editions: every
# edition now carries what the master's heads carry).
#   python tools/get_editions.py <out folder> <branch> [<owner>]
import hashlib
import os
import re
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import carried  # noqa: E402  (8.34: the files kept beside a page, put back in their places)

out, branch = sys.argv[1], sys.argv[2]
owner = sys.argv[3] if len(sys.argv) > 3 else os.environ.get("GITHUB_REPOSITORY_OWNER", "DevGroup2313")
base = "https://raw.githubusercontent.com/%s/Ingenium-Mac-Mini/%s/editions/" % (owner, branch)
EDITIONS = ("full", "gift", "demo")  # 8.11: and the Demo edition

page = open("ingenium.html", encoding="utf-8").read()
m = re.search(r'var ING_VERSION="([0-9.]+)"', page)
if not m:
    sys.exit("::error::this repository's page names no version")
want = m.group(1)


def get(url, binary=False):
    req = urllib.request.Request(url, headers={"Cache-Control": "no-cache", "User-Agent": "ingenium-build"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read()
    return data if binary else data.decode("utf-8")


def local_editions():
    """9.12: this checkout's own editions/ (the Mac mini repository), when its README names this version and every page has the
    fingerprint the README lists for it; otherwise None, and they are read from the Mac mini repository as before."""
    d = "editions"
    try:
        readme = open(os.path.join(d, "README.txt"), encoding="utf-8").read()
    except OSError:
        return None
    if not readme.startswith("Ingenium %s " % want):
        return None
    sums = {n: s for s, n in re.findall(r"^\s*([0-9a-f]{64})\s+(ingenium_\w+\.html)", readme, re.M)}
    sides = {n: s for s, n in re.findall(r"^\s*([0-9a-f]{64})\s+(carried-[\w.-]+\.txt)", readme, re.M)}
    got = {}
    for e in EDITIONS:
        n = "ingenium_%s.html" % e
        p = os.path.join(d, n)
        if n not in sums or not os.path.isfile(p):
            return None
        data = open(p, "rb").read()
        if hashlib.sha256(data).hexdigest() != sums[n]:
            return None
        page = data.decode("utf-8")
        for nm in carried.names(page):   # 9.17: the files beside it, each as the README lists it
            q = os.path.join(d, nm)
            if nm not in sides or not os.path.isfile(q) or hashlib.sha256(open(q, "rb").read()).hexdigest() != sides[nm]:
                return None
        got[n] = carried.whole(page, d).encode("utf-8") if carried.names(page) else data
    return got


mine = local_editions()
if mine:
    os.makedirs(out, exist_ok=True)
    for n, data in mine.items():
        open(os.path.join(out, n), "wb").write(data)
        print("%s: version %s, %d bytes, fingerprint %s (this checkout's editions/, as its README lists)" % (n, want, len(data), hashlib.sha256(data).hexdigest()[:16]))
    sys.exit(0)

sums, sides, readme = {}, {}, ""
for attempt in range(31):
    try:
        readme = get(base + "README.txt?t=%d" % time.time())
        first = readme.splitlines()[0] if readme else ""
        if first.startswith("Ingenium %s " % want):
            sums = {n: s for s, n in re.findall(r"^\s*([0-9a-f]{64})\s+(ingenium_\w+\.html)", readme, re.M)}
            sides = {n: s for s, n in re.findall(r"^\s*([0-9a-f]{64})\s+(carried-[\w.-]+\.txt)", readme, re.M)}
            if all("ingenium_%s.html" % e in sums for e in EDITIONS):
                break
        print("the editions' README names %r, not version %s yet; asking again in 30 s" % (first[:60], want))
    except Exception as e:
        print("the editions' README could not be read (%s); asking again in 30 s" % e)
    time.sleep(30)
else:
    sys.exit("::error::the Mac mini repository has no editions of version %s on %s" % (want, branch))

os.makedirs(out, exist_ok=True)
for e in EDITIONS:
    n = "ingenium_%s.html" % e
    data = b""
    for attempt in range(4):
        try:
            data = get(base + n, binary=True)
            if hashlib.sha256(data).hexdigest() == sums[n]:
                break
        except Exception as ex:
            print("%s could not be read (%s)" % (n, ex))
        time.sleep(20)
    got = hashlib.sha256(data).hexdigest()
    if got != sums[n]:
        sys.exit("::error::%s has the fingerprint %s, not the %s its README lists" % (n, got, sums[n]))
    v = re.search(rb'var ING_VERSION="([0-9.]+)"', data)
    if not v or v.group(1).decode() != want:
        sys.exit("::error::%s is not version %s" % (n, want))
    page = data.decode("utf-8")
    files = {}
    for nm in carried.names(page):   # 9.17: each file beside it, read and checked as the README lists it
        if nm not in sides:
            sys.exit("::error::%s names %s, which its README does not list" % (n, nm))
        blob = b""
        for attempt in range(4):
            try:
                blob = get(base + nm, binary=True)
                if hashlib.sha256(blob).hexdigest() == sides[nm]:
                    break
            except Exception as ex:
                print("%s could not be read (%s)" % (nm, ex))
            time.sleep(20)
        if hashlib.sha256(blob).hexdigest() != sides[nm]:
            sys.exit("::error::%s has the fingerprint %s, not the %s its README lists" % (nm, hashlib.sha256(blob).hexdigest(), sides[nm]))
        files[nm] = blob.decode("ascii")
        print("  %s: %d bytes, fingerprint %s (as its README lists)" % (nm, len(blob), sides[nm][:16]))
    if files:
        data = carried.whole(page, files).encode("utf-8")   # (each text checked again against the length and fingerprint the page names)
    page = files = None
    open(os.path.join(out, n), "wb").write(data)
    print("%s: version %s, %d bytes whole, fingerprint %s as kept (as its README lists)" % (n, want, len(data), got[:16]))
