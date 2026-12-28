"""Ingenium 8.34 (5 December 2026): the apps Ingenium carries, kept beside its page in the repositories.

Her words: "I want more space added to Ingenium's page, there should be no limits."

The limit was never Ingenium's: GitHub keeps no file over 100 MiB, and the master page of 8.33 was one file of 100,869,338 bytes
(96.2 MiB), 48.9 million characters of it her apps and the Offline Project's demonstrations. Now each app of hers that the page carries
(every ing-builtin-<key> block, whatever its key, so a new app needs no change here) and each demonstration (ing-demo-cd,
ing-demo-forge) is kept in the repositories in a file of its own beside the page, carried-<id>.txt, holding the block's text exactly;
a text longer than LIMIT is kept in parts (carried-<id>.1.txt, carried-<id>.2.txt and on).

One page, two forms:
  the repositories' form   the page with each carried block left empty in its place, naming its files (data-side, and data-defer, so
                            the page fetches them the first time the block is wanted), the length of its text (data-defer-bytes) and
                            the SHA-256 of its text (data-side-sha256); the files beside it. A page served as it is (a copy run from
                            the repository's folder, a page served by any web server) uses a fetched text only when its length and
                            fingerprint are the ones it names (ingFill, build_page.py), so the page's own signature covers every file
                            beside it.
  the apps' form           the very page the release built, whole: whole() puts every text back where it was, byte for byte, and
                            checks each against the length and fingerprint the page names. The Mac, Windows, Fire and iPhone apps
                            carry the page exactly as before (their specs and tools/app_page.py make it whole while they build), so
                            what they read, keep and check is unchanged.

data-side-tail says where a block goes back: "inline" (in its place), a number (it was carried at the end of the page, tail.py: an
empty place naming #ing-tail:<id> and the text in a block of that name; the number is its place among the blocks there), or "end" (a
block the page named with nothing in it yet, data-carried-from="<file>.gz" from build_page.py: an app too large ever to ride inside
the page, such as Phaistos, made here from its compressed page in apps/builtin; the apps carry it at the end of the page after the
others, read only when it is wanted).

    split(page, base) -> (page, files)    the repositories' form: the page and its files [(name, text)], in the page's order
    whole(page, files) -> page            the apps' form; files is a folder or {name: text}; each text checked, or nothing is made
    write(folder, files)                  the files into a folder, and any carried file there that is no longer named taken away
    names(page) -> [name]                 the carried files a page names, in order

    python3 carried.py whole <page> <out>    the apps' form of <page> (its files beside it) into <out>; a page naming none is copied
    python3 carried.py sha <page>            the SHA-256 of the apps' form of <page>, as the apps carry it
    python3 carried.py check <page>          every file <page> names: there, whole, and as its fingerprint says
"""
import base64
import hashlib
import os
import re
import sys

LIMIT = 90 * 1000 * 1000      # characters in one file (the texts are ASCII), well under GitHub's 100 MiB for one file
PREFIX = "carried-"
TAIL = "ing-tail:"            # tail.py's blocks at the end of the page
# the demonstrations the master edition carries for the Offline Project (apps/demos); every ing-builtin-<key> block is an app of hers
DEMOS = ("ing-demo-cd", "ing-demo-forge")
ADDED = ("data-defer", "data-side", "data-side-sha256", "data-defer-bytes", "data-side-tail")   # what split() adds to a place
PLACE = re.compile(r'<script\b([^>]*\sdata-side="[^"]+"[^>]*)></script>')
ENDS = re.compile(r'<script id="%s([^"]+)"[^>]*>[^<]*</script>\n' % re.escape(TAIL))


def _attr(attrs, name):
    m = re.search(r'\s%s="([^"]*)"' % re.escape(name), attrs)
    return m.group(1) if m else None


def _strip(attrs, *names):
    for nm in names:
        attrs = re.sub(r'\s+%s="[^"]*"' % re.escape(nm), "", attrs)
    return attrs


def _sha(text):
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _names(ident, n):
    if n == 1:
        return [PREFIX + ident + ".txt"]
    return ["%s%s.%d.txt" % (PREFIX, ident, i + 1) for i in range(n)]


def _carried_ids(page):
    # 8.54: and every ing-scene-<key> block, a place to walk in that the Quiet Screen opens (the street of Babylon, modules/r447.js)
    ids = list(dict.fromkeys(re.findall(r'<script\b[^>]*\sid="(ing-(?:builtin|scene)-[a-z0-9-]+)"', page)))
    return ids + [d for d in DEMOS if re.search(r'<script\b[^>]*\sid="%s"' % re.escape(d), page)]


def _block(page, ident):
    return re.search(r'<script\b([^>]*\sid="%s"[^>]*)>([^<]*)</script>' % re.escape(ident), page)


def library(folder, name):
    """8.77 (23 December 2026): an app's compressed page in Ingenium's library (apps/builtin/<key>.html.gz), as one file or, when it is
    longer than LIMIT, in parts beside each other: <name>.1, <name>.2 and on, joined in order (apps/update_builtin.py writes them so).
    Phaistos 3.69's was one file of 101,314,105 bytes, 96.6 per cent of GitHub's limit for one file, and GitHub warned at the push.
    Returns the bytes, or None when neither form is there. The caller checks them, as before, against builtin.json."""
    path = os.path.join(folder, name)
    if os.path.isfile(path):
        if os.path.isfile(path + ".1"):
            raise SystemExit("carried: %s is in %s both whole and in parts; keep one form" % (name, folder))
        return open(path, "rb").read()
    parts, i = [], 1
    while os.path.isfile("%s.%d" % (path, i)):
        parts.append(open("%s.%d" % (path, i), "rb").read())
        i += 1
    return b"".join(parts) if parts else None


def split(page, base=None, also=()):
    """Every carried block out of the page. Returns the page and the files, in the order of the page's blocks.
    also: the ids of other blocks to carry the same way, after those (Phaistos 3.61, 22 December 2026: its own copy of Clavis,
    wb-clavis-page, which modules/r430.js fetches with ingFill before it reads it; with Clavis 207 inside it, the page alone would be
    101,209,959 bytes, past make_phaistos.py's guard below GitHub's limit for one file)"""
    files = []
    ends = [m.group(1) for m in ENDS.finditer(page)]   # the blocks at the end of the page, in order, before any is taken
    ids = _carried_ids(page)
    for ident in ids + [a for a in also if a not in ids]:
        m = _block(page, ident)
        if not m:
            continue
        attrs, body = m.group(1), m.group(2)
        if _attr(attrs, "data-side") is not None:
            continue   # already in the repositories' form
        src = _attr(attrs, "data-carried-from")
        if src is not None:
            # an app the page names and does not hold: its text is made from its compressed page in apps/builtin
            if body:
                raise SystemExit("carried: %s names the file it is made from and holds a text too; nothing was split" % ident)
            if base is None:
                raise SystemExit("carried: %s is made from %s, and no folder was given to find it" % (ident, src))
            data = library(base, os.path.basename(src))   # 8.77: one file, or its parts
            if data is None:
                raise SystemExit("carried: %s is made from %s, which is not in %s" % (ident, src, base))
            body = base64.b64encode(data).decode("ascii")
            data = None
            attrs, where = _strip(attrs, "data-carried-from"), "end"
        elif _attr(attrs, "data-defer") == "#" + TAIL + ident:
            # carried at the end of the page (tail.py): the place must be exactly as tail.py writes it, so it can be written again
            t = re.search(r'<script id="%s"([^>]*)>([^<]*)</script>\n' % re.escape(TAIL + ident), page)
            if not t:
                raise SystemExit("carried: %s names the end of the page, and its block is not there" % ident)
            rest, body = t.group(1), t.group(2)
            if m.group(0) != '<script id="%s"%s data-defer="#%s" data-defer-bytes="%d"></script>' % (ident, rest, TAIL + ident, len(body)):
                raise SystemExit("carried: %s's place is not as tail.py writes it; nothing was split" % ident)
            if len(body) < 1024:
                continue   # too small to be worth a file of its own: it stays at the end of the page, untouched
            attrs, where = ' id="%s"%s' % (ident, rest), str(ends.index(ident))
        elif _attr(attrs, "data-defer") is not None:
            continue   # a block deferred some other way stays as it is
        else:
            where = "inline"
        if len(body) < 1024 and where != "end":
            continue   # too small to be worth a file of its own
        if not body.isascii():
            raise SystemExit("carried: %s holds more than plain ASCII text, which its file could not keep; nothing was split" % ident)
        if where.isdigit():   # only now, once it is sure to be carried: its block at the end of the page is taken away
            page = page[:t.start()] + page[t.end():]
            m = _block(page, ident)
        n = (len(body) + LIMIT - 1) // LIMIT
        nms = _names(ident, n)
        for i, nm in enumerate(nms):
            files.append((nm, body[i * LIMIT:(i + 1) * LIMIT]))
        place = '<script%s data-defer="%s" data-side="%s" data-side-sha256="%s" data-defer-bytes="%d" data-side-tail="%s"></script>' % (
            attrs, " ".join(nms), " ".join(nms), _sha(body), len(body), where)
        page = page[:m.start()] + place + page[m.end():]
    return page, files


def whole(page, files):
    """The apps' form: each carried text back in its place (or at the end of the page, as it was), each checked first."""
    if isinstance(files, dict):
        def get(nm):
            if nm not in files:
                raise SystemExit("carried: %s is not among the files given; nothing was made" % nm)
            return files[nm]
    else:
        def get(nm):
            p = os.path.join(files, nm)
            if not os.path.isfile(p):
                raise SystemExit("carried: %s is not beside the page (%s); nothing was made" % (nm, files))
            with open(p, encoding="ascii", newline="") as f:
                return f.read()
    ends = []

    def back(m):
        attrs = m.group(1)
        nms = (_attr(attrs, "data-side") or "").split()
        want, size, where = _attr(attrs, "data-side-sha256"), _attr(attrs, "data-defer-bytes"), _attr(attrs, "data-side-tail")
        base = _strip(attrs, *ADDED)
        ident = _attr(base, "id")
        if not nms or not ident or not want or not (size or "").isdigit() or where is None:
            raise SystemExit("carried: a carried block does not name all it should (%s); nothing was made" % (ident or "no id"))
        text = "".join(get(nm) for nm in nms)
        if len(text) != int(size) or _sha(text) != want:
            raise SystemExit("carried: %s is not the text this page names (its %s differs); nothing was made"
                             % (" and ".join(nms), "length" if len(text) != int(size) else "fingerprint"))
        if where == "inline":
            return "<script%s>%s</script>" % (base, text)
        if where != "end" and not where.isdigit():
            raise SystemExit("carried: %s names no place it can go back to; nothing was made" % ident)
        rest = re.sub(r'\s+id="%s"' % re.escape(ident), "", base, count=1)
        ends.append((None if where == "end" else int(where), ident, rest, text))
        return '<script id="%s"%s data-defer="#%s" data-defer-bytes="%d"></script>' % (ident, rest, TAIL + ident, len(text))

    page = PLACE.sub(back, page)
    if not ends:
        return page
    # the blocks at the end of the page: those still there, in their order, and those given back, each in its own place among them
    found = list(ENDS.finditer(page))
    stop = page.rfind("</body>")
    if stop < 0:
        raise SystemExit("carried: the page has no </body>; nothing was made")
    for a, b in zip(found, found[1:]):
        if a.end() != b.start():
            raise SystemExit("carried: the blocks at the end of the page are not together; nothing was made")
    if found and found[-1].end() > stop:
        raise SystemExit("carried: the blocks at the end of the page come after </body>; nothing was made")
    # 8.55 (Phaistos 3.47): a page may keep scripts of its own after these blocks (Phaistos keeps its own after the Gift edition's);
    # they stay where they are, after the blocks, and the blocks given back join the others there. A page whose blocks end at
    # </body>, as every Ingenium page's do, is made exactly as before.
    at = found[0].start() if found else stop
    upto = found[-1].end() if found else stop
    placed = sorted(e for e in ends if e[0] is not None)
    seq = [None] * (len(found) + len(placed))
    for i, ident, rest, text in placed:
        if i >= len(seq) or seq[i] is not None:
            raise SystemExit("carried: %s's place at the end of the page is not free; nothing was made" % ident)
        seq[i] = '<script id="%s"%s>%s</script>\n' % (TAIL + ident, rest, text)
    kept = iter(m.group(0) for m in found)
    seq = [s if s is not None else next(kept) for s in seq]
    seq += ['<script id="%s"%s>%s</script>\n' % (TAIL + ident, rest, text) for i, ident, rest, text in ends if i is None]
    return page[:at] + "".join(seq) + page[upto:]


def names(page):
    """the carried files a page names, in order"""
    out = []
    for m in PLACE.finditer(page):
        out.extend(_attr(m.group(1), "data-side").split())
    return out


def write(folder, files):
    """The carried files into a folder (a repository's root), and any carried file there that is not among them taken away."""
    keep = set(nm for nm, _ in files)
    for f in os.listdir(folder):
        if f.startswith(PREFIX) and f.endswith(".txt") and f not in keep and os.path.isfile(os.path.join(folder, f)):
            os.remove(os.path.join(folder, f))
    for nm, text in files:
        p = os.path.join(folder, nm)
        if os.path.isfile(p) and os.path.getsize(p) == len(text):
            with open(p, encoding="ascii", newline="") as f:
                if f.read() == text:
                    continue   # the same file: left as it is, so git sees no change
        with open(p, "w", encoding="ascii", newline="") as f:
            f.write(text)
    return sorted(keep)


def _read(p):
    with open(p, encoding="utf-8", newline="") as f:
        return f.read()


if __name__ == "__main__":
    a = sys.argv[1:]
    if len(a) == 3 and a[0] == "whole":
        pg = _read(a[1])
        out = whole(pg, os.path.dirname(os.path.abspath(a[1]))) if names(pg) else pg
        with open(a[2], "w", encoding="utf-8", newline="") as f:
            f.write(out)
        print("%s: the page whole, %d bytes, from %d files beside it" % (a[2], len(out.encode("utf-8")), len(names(pg))))
    elif len(a) == 2 and a[0] == "sha":
        pg = _read(a[1])
        out = whole(pg, os.path.dirname(os.path.abspath(a[1]))) if names(pg) else pg
        print(hashlib.sha256(out.encode("utf-8")).hexdigest())
    elif len(a) == 2 and a[0] == "check":
        pg = _read(a[1])
        whole(pg, os.path.dirname(os.path.abspath(a[1])))
        print("%s: %d carried files, each there, whole and as its fingerprint says" % (a[1], len(names(pg))))
    else:
        sys.exit("usage: carried.py whole <page> <out> | sha <page> | check <page>")
