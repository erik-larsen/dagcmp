#!/usr/bin/env python3
"""
dupetrees.py - find duplicate subtrees between two file-tree listings.

Input listings are produced by:
    find /some/root -printf "%M %u %g %s %T+ %p\\n" > listing.txt
(plain text or .gz, LF or CRLF line endings). Other timestamp layouts are
detected from the first line: a date and time as two fields ("2021-03-04 05:06",
as from -printf "%M %u %g %s %TY-%Tm-%Td %TH:%TM %p\\n"), with an optional
seconds part and zone ("ls --full-time" style). If the two listings print times
at different precisions, times are compared at the coarser one.

Two regular files are considered duplicates when their *basename*, size and
modification time match (time compared to the second by default; --exact-time
compares fractions too, --ignore-time matches on name and size only).
With --hashes they match on content hash + size instead: run --candidates to
get the size-matched files worth hashing, hash those with b2sum (on the NAS,
nas-hash.sh runs it as a temporary systemd service), then pass the outputs.

Default mode: keep B
--------------------
B is the copy you keep; nothing is ever suggested for deletion from it. The
report lists A folders whose every file exists somewhere in B (safe to delete
as a whole), single A files that exist in B but sit in mixed folders, and A
folders that are mostly in B. --delete-list writes those paths, one per line.
Where in B the copies are does not matter for safety; it is shown for reference.

Two-way mode (--two-way)
------------------------
Both trees are treated alike, and subtrees are paired as described below to
report what could be deleted from either side.

Subtree matching
----------------
Every matched file "votes" for a pairing of directories at each level above
it: if A/x/y/f.txt matches B/p/q/r/f.txt, it votes for
    (A/x/y <-> B/p/q/r), (A/x <-> B/p/q), (A <-> B/p), ...
i.e. directories are paired by aligning relative depth (directory *names* do
not need to match, so renamed directories are found). For each directory the
counterpart with the most votes is chosen, and its coverage is

    coverage(dA) = files under dA that have a match at the aligned place
                   under dB  /  all files under dA

(When dA's tree is deeper than dB's, the ancestors left over pair with dB's
tree root, so the two roots' coverage counts files matched anywhere.)

A directory with 100% coverage can be deleted from its tree without losing
data, because every file in it exists under the paired directory in the other
tree. Coverage is conservative: a file that exists under dB but at a
different relative depth does not count (the "any%" column shows how much of
dA exists *anywhere* in the other tree, as a hint). With --any-depth, a file
counts if it exists anywhere under dB, which finds copies whose folders were
reorganised; dB is still the counterpart chosen by the depth-aligned vote.

Only maximal results are reported: a fully-duplicated directory is not listed
if an ancestor is already fully duplicated. A partially-duplicated directory
(>= --threshold) inside another one is listed only if it is paired with a
different counterpart than its parent implies, or is at least --partial-gain
points more duplicated than its parent (--all-partials lists every one).
"""

import argparse
import gzip
import heapq
import json
import os
import re
import sys
import time
from operator import or_

try:  # C-accelerated counting helper behind collections.Counter
    from collections import _count_elements as count_into
except ImportError:  # pragma: no cover
    def count_into(mapping, iterable):
        get = mapping.get
        for x in iterable:
            mapping[x] = get(x, 0) + 1

SHIFT = 32
MASK = (1 << SHIFT) - 1


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def human(n):
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(n) < 1024 or unit == "PiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def open_listing(path):
    kw = dict(encoding="utf-8", errors="surrogateescape", newline="\n")
    if path.endswith(".gz"):
        return gzip.open(path, "rt", **kw)
    return open(path, "r", buffering=1 << 20, **kw)


TIME_RE = re.compile(r"\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?$")
TZ_RE = re.compile(r"[+-]\d{4}$")
PRECISION_NAMES = {0: "day", 1: "minute", 2: "second"}
PRECISION_LEN = {0: 10, 1: 16, 2: 19}   # length of "YYYY-MM-DD HH:MM:SS" prefix kept


def sniff_format(path):
    """Look at the first entry of a listing and work out how its timestamp is printed.

    Returns (ntok, precision): how many space-separated tokens the timestamp takes
      1: find %T+            2021-03-04+05:06:07.1234567890
         or a date only      2021-03-04
      2: date and time       2021-03-04 05:06  (e.g. %TY-%Tm-%Td %TH:%TM, ls --time-style)
      3: date, time and zone 2021-03-04 05:06:07.123456789 +0000  (ls --full-time)
    and the precision of the time part (0 day, 1 minute, 2 second or finer).
    """
    with open_listing(path) as fh:
        for line in fh:
            t = line.rstrip("\r\n").split(" ")
            if len(t) < 6:
                continue
            date = t[4]
            if "+" in date:
                return 1, min(2, date.partition("+")[2].count(":"))
            if len(t) >= 7 and TIME_RE.match(t[5]):
                ntok = 3 if len(t) >= 8 and TZ_RE.match(t[6]) else 2
                return ntok, min(2, t[5].count(":"))
            return 1, 0
    return 1, 2


def norm_dir(p):
    return p.rstrip("/") or "/" if p else p


class Tree:
    """One file-tree listing held in memory."""

    def __init__(self, label, path, root=None, ntok=1, tlen=19, hashes=None):
        self.label = label
        self.path = path
        self.root_arg = norm_dir(root) if root else None
        self.ntok = ntok      # tokens the timestamp occupies (see sniff_format)
        self.tlen = tlen      # chars of normalised timestamp to compare; None = all, 0 = ignore

        self.dmap = {}        # dir path -> id
        self.dpath = []       # id -> dir path
        self.parent = []      # id -> parent id (-1 for top)
        self.ndirect = []     # id -> number of regular files directly inside

        self.fdir = []        # per file: dir id
        self.fkey = []        # per file: "name/size/mtime" (name can't hold '/')
        self.fsize = []       # per file: size
        self.hashes = hashes  # path -> content hash (hash mode), else None
        self.fname = []       # per file: name (hash mode only; otherwise it is in fkey)
        self.nhashed = 0
        self.first_dir = None
        self.bad_lines = 0
        self.skipped_other = 0

    # -- loading --------------------------------------------------------
    def dir_id(self, path):
        d = self.dmap.get(path)
        if d is not None:
            return d
        missing = []
        p = path
        parent = -1
        while True:
            missing.append(p)
            if p == "/":
                break
            head, sep, _ = p.rpartition("/")
            if not sep:
                break
            head = head or "/"
            pd = self.dmap.get(head)
            if pd is not None:
                parent = pd
                break
            p = head
        # parents are always created before their children -> ids ascend downward
        for p in reversed(missing):
            d = len(self.dpath)
            self.dmap[p] = d
            self.dpath.append(p)
            self.parent.append(parent)
            self.ndirect.append(0)
            parent = d
        return parent

    def load(self):
        t0 = time.time()
        ntok, tlen, hashes = self.ntok, self.tlen, self.hashes
        nsplit = 4 + ntok
        fdir, fkey, fsize = self.fdir, self.fkey, self.fsize
        ndirect = self.ndirect
        dmap = self.dmap
        dir_id = self.dir_id
        last_dir_path = None
        last_dir = -1
        with open_listing(self.path) as fh:
            for line in fh:
                parts = line.rstrip("\r\n").split(" ", nsplit)
                if len(parts) != nsplit + 1:
                    if line.strip():
                        self.bad_lines += 1
                    continue
                mode, size, path = parts[0], parts[3], parts[nsplit]
                t = mode[:1]
                if t == "-":
                    head, sep, name = path.rpartition("/")
                    dpath = (head or "/") if sep else ""
                    if dpath != last_dir_path:  # listings are grouped by dir
                        last_dir = dmap.get(dpath)
                        if last_dir is None:
                            last_dir = dir_id(dpath)
                        last_dir_path = dpath
                    if hashes is not None:
                        pass
                    elif tlen == 0:
                        mtime = ""
                    else:
                        # normalise to "YYYY-MM-DD HH:MM:SS.frac" (zone token dropped)
                        mtime = parts[4] if ntok == 1 else parts[4] + " " + parts[5]
                        if tlen:
                            mtime = mtime[:tlen]
                        mtime = mtime.replace("+", " ")
                    try:
                        s = int(size)
                    except ValueError:
                        self.bad_lines += 1
                        continue
                    if hashes is not None:
                        h = hashes.get(path)
                        if h is not None:
                            key = f"{h}/{s}"
                            self.nhashed += 1
                        elif s == 0:
                            key = "/0"                   # empty files all match each other
                        else:
                            key = f"\0{len(fdir)}"       # not hashed: matches nothing
                        fkey.append(key)
                        self.fname.append(name)
                    else:
                        fkey.append(f"{name}/{size}/{mtime}")
                    fdir.append(last_dir)
                    fsize.append(s)
                    ndirect[last_dir] += 1
                elif t == "d":
                    p = norm_dir(path)
                    if self.first_dir is None and not fdir and not self.dpath:
                        self.first_dir = p
                    dir_id(p)
                else:
                    self.skipped_other += 1  # symlinks, devices, sockets...
        log(f"[{self.label}] loaded {len(fdir):,} files, {len(self.dpath):,} dirs "
            f"from {self.path} in {time.time() - t0:.1f}s"
            + (f" ({self.bad_lines} malformed lines skipped)" if self.bad_lines else "")
            + (f" ({self.skipped_other:,} non-regular entries ignored)" if self.skipped_other else ""))
        self._finish()

    def _finish(self):
        nd = len(self.dpath)
        parent = self.parent

        # root: --root, else the start point find printed first, else auto-descend
        root = None
        if self.root_arg:
            root = self.dmap.get(self.root_arg)
            if root is None:
                sys.exit(f"[{self.label}] --root {self.root_arg!r} not found in listing")
        elif self.first_dir is not None:
            root = self.dmap[self.first_dir]
        else:
            nchild = [0] * nd
            for d in range(nd):
                if parent[d] >= 0:
                    nchild[parent[d]] += 1
            tops = [d for d in range(nd) if parent[d] < 0]
            if len(tops) != 1:
                sys.exit(f"[{self.label}] cannot determine tree root; use --root-{self.label.lower()}")
            root = tops[0]
            child_of = {}
            for d in range(nd):
                if parent[d] >= 0:
                    child_of[parent[d]] = d
            while nchild[root] == 1 and self.ndirect[root] == 0:
                root = child_of[root]
        self.root = root

        # ancestor chains, truncated at root; () for dirs outside the root
        anc = [()] * nd
        for d in range(nd):
            if d == root:
                anc[d] = (d,)
            else:
                p = parent[d]
                if p >= 0 and anc[p]:
                    anc[d] = (d,) + anc[p]
        self.anc = anc
        self.ancS = [tuple(x << SHIFT for x in a) for a in anc]

        # recursive totals (children always have larger ids than parents)
        tot = list(self.ndirect)
        totb = [0] * nd
        for d, s in zip(self.fdir, self.fsize):
            totb[d] += s
        for d in range(nd - 1, -1, -1):
            if d != root and anc[d]:
                p = parent[d]
                tot[p] += tot[d]
                totb[p] += totb[d]
        self.tot, self.totb = tot, totb

    def build_index(self):
        """key -> dir id; keys present more than once also go to self.dup."""
        idx, dup = {}, {}
        anc = self.anc
        for d, k in zip(self.fdir, self.fkey):
            if not anc[d]:
                continue
            e = idx.get(k)
            if e is None:
                idx[k] = d
            else:
                lst = dup.get(k)
                if lst is None:
                    dup[k] = [e, d]
                else:
                    lst.append(d)
        self.idx, self.dup = idx, dup


def file_name(T, i):
    return T.fname[i] if T.fname else T.fkey[i].partition("/")[0]


def file_path(T, i):
    """The file's path exactly as the listing printed it."""
    d, name = T.dpath[T.fdir[i]], file_name(T, i)
    return name if d == "" else ("/" + name if d == "/" else d + "/" + name)


def stem(p):
    name = os.path.basename(p)
    for ext in (".gz", ".txt", ".lst", ".list"):
        if name.lower().endswith(ext):
            name = name[:-len(ext)]
    return name


UNESC_RE = re.compile(r"\\(.)")
UNESC = {"n": "\n", "r": "\r", "\\": "\\"}
TAG_RE = re.compile(r"[A-Za-z][\w-]* \((.*)\) = ([0-9a-fA-F]+)$")


def load_hashes(path):
    """Read b2sum output (also md5sum/sha*sum/xxhsum/b3sum: "<hex>  <path>", or the
    --tag form "ALGO (<path>) = <hex>"). Returns {path: hex}."""
    hashes, bad = {}, 0
    with open_listing(path) as fh:
        for line in fh:
            line = line.rstrip("\r\n")
            if not line:
                continue
            esc = line.startswith("\\")      # coreutils escapes names holding \ or newline
            if esc:
                line = line[1:]
            m = TAG_RE.match(line)
            if m:
                p, h = m.group(1), m.group(2)
            else:
                h, sep, p = line.partition(" ")
                if not sep:
                    bad += 1
                    continue
                if p[:1] in (" ", "*"):       # text / binary mode marker
                    p = p[1:]
            if esc:
                p = UNESC_RE.sub(lambda m: UNESC.get(m.group(1), m.group(0)), p)
            hashes[p] = h.lower()
    log(f"read {len(hashes):,} hashes from {path}" + (f" ({bad} unreadable lines)" if bad else ""))
    return hashes


def sizes_of(T):
    anc = T.anc
    return {s for d, s in zip(T.fdir, T.fsize) if s and anc[d]}


def write_candidates(A, B, outdir):
    """Files whose (non-zero) size also occurs in the other tree: only these can
    have a duplicate there, so only these need hashing."""
    names = []
    for X, other in ((A, B), (B, A)):
        osz, anc = sizes_of(other), X.anc
        fn = stem(X.path) + "-candidates.txt"
        if outdir not in ("", "."):
            fn = os.path.join(outdir, fn)
        n = nbytes = 0
        with open(fn, "w", encoding="utf-8", errors="surrogateescape", newline="\n") as fh:
            for i, (d, s) in enumerate(zip(X.fdir, X.fsize)):
                if s and anc[d] and s in osz:
                    fh.write(file_path(X, i) + "\n")
                    n += 1
                    nbytes += s
        log(f"[{X.label}] wrote {fn}: {n:,} of {len(X.fdir):,} files, {human(nbytes)} to hash "
            f"(of {human(X.totb[X.root])})")
        names.append((X, fn))
    (_, fa), (_, fb) = names
    ha, hb = stem(A.path) + ".b2", stem(B.path) + ".b2"
    print(f"""
Next, hash the candidates. Run each command on the machine where that listing was made,
from the same folder you ran find in (so relative paths resolve the same way):

  xargs -d '\\n' -a {os.path.basename(fa)} b2sum > {ha}
  xargs -d '\\n' -a {os.path.basename(fb)} b2sum > {hb}

Then match on content:

  python dupetrees.py {A.path} {B.path} --hashes {ha} {hb} --html
""")


class Direction:
    """Coverage of tree X's directories by tree Y."""

    def __init__(self, X, Y):
        self.X, self.Y = X, Y

    def run(self, any_depth=False):
        t0 = time.time()
        X, Y = self.X, self.Y
        ancS, ancX, ancY = X.ancS, X.anc, Y.anc
        # Where one chain is deeper than the other, its extra ancestors pair with the
        # other tree's root (which contains the file wherever it is): pad the shorter
        # chain with its root, up to the longer one's length.
        ypad = (Y.root,) * max(map(len, ancX), default=0)
        xpad = (X.root << SHIFT,) * max(map(len, ancY), default=0)
        ancYp = [a + ypad if a else a for a in ancY]
        ancSp = [a + xpad if a else a for a in ancS]
        self.ancYp = ancYp

        def pairs(a, d, e):
            b = ancY[e]
            if len(a) >= len(b):
                return map(or_, a, ancYp[e])
            return map(or_, ancSp[d], b)
        yget, ydup = Y.idx.get, Y.dup
        votes, anyc = {}, {}
        nmatch = mbytes = 0
        fmatch = bytearray(len(X.fdir))   # 1 = file exists somewhere in Y
        for i, (d, k, s) in enumerate(zip(X.fdir, X.fkey, X.fsize)):
            e = yget(k)
            if e is None:
                continue
            a = ancS[d]
            if not a:
                continue
            fmatch[i] = 1
            nmatch += 1
            mbytes += s
            count_into(anyc, ancX[d])
            if k in ydup:
                st = set()
                for e2 in ydup[k]:
                    st.update(pairs(a, d, e2))
                count_into(votes, st)
            else:
                count_into(votes, pairs(a, d, e))
        self.votes, self.anyc, self.fmatch = votes, anyc, fmatch
        self.nmatch, self.mbytes = nmatch, mbytes

        # best counterpart per X dir (ties -> smaller Y subtree)
        nx = len(X.dpath)
        best, bestc = [-1] * nx, [0] * nx
        ytot = Y.tot
        for key, c in votes.items():
            d = key >> SHIFT
            bc = bestc[d]
            if c > bc or (c == bc and ytot[key & MASK] < ytot[best[d]]):
                bestc[d] = c
                best[d] = key & MASK
        self.best, self.bestc = best, bestc
        self.wb = None
        if any_depth:
            self._within()
        log(f"[{X.label}->{Y.label}] {nmatch:,} of {len(X.fdir):,} files exist in {Y.label}; "
            f"{len(votes):,} dir pairings scored in {time.time() - t0:.1f}s")

    def _within(self):
        """--any-depth: recount each X dir's coverage as the files under it that exist
        anywhere under its chosen counterpart (at any depth), not just at the aligned place.
        Never lower than the aligned count, since an aligned match is also under the counterpart."""
        X, Y = self.X, self.Y
        ny = len(Y.dpath)
        kids = [[] for _ in range(ny)]
        for e in range(ny):
            if e != Y.root and Y.anc[e]:
                kids[Y.parent[e]].append(e)
        # pre/post numbering: e is under b  <=>  pre[b] <= pre[e] < post[b]
        pre, post, t, stack = [0] * ny, [0] * ny, 0, [Y.root]
        while stack:
            e = stack.pop()
            if e >= 0:
                pre[e] = t
                t += 1
                stack.append(~e)
                stack.extend(kids[e])
            else:
                post[~e] = t
        nx = len(X.dpath)
        wc, wb = [0] * nx, [0] * nx
        best, ancX, fm = self.best, X.anc, self.fmatch
        yidx, ydup = Y.idx, Y.dup
        for i, (d, k, s) in enumerate(zip(X.fdir, X.fkey, X.fsize)):
            if not fm[i]:
                continue
            es = ydup.get(k)
            pes = [pre[e] for e in es] if es else (pre[yidx[k]],)
            for x in ancX[d]:
                b = best[x]
                if b < 0:
                    continue
                lo, hi = pre[b], post[b]
                for p in pes:
                    if lo <= p < hi:
                        wc[x] += 1
                        wb[x] += s
                        break
        self.bestc, self.wb = wc, wb

    def keep_mode(self):
        """Keep-Y mode: coverage of an X dir = its files that exist ANYWHERE in Y.
        Y is never deleted from, so where in Y the copies are does not matter for safety.
        The depth-aligned pairing is kept (pairc) only to show where most copies live."""
        X = self.X
        nd, anc, parent, root = len(X.dpath), X.anc, X.parent, X.root
        cnt, byt = [0] * nd, [0] * nd
        for d, s, m in zip(X.fdir, X.fsize, self.fmatch):
            if m:
                cnt[d] += 1
                byt[d] += s
        for d in range(nd - 1, -1, -1):
            if d != root and anc[d]:
                cnt[parent[d]] += cnt[d]
                byt[parent[d]] += byt[d]
        self.pairc, self.bestc, self.wb = self.bestc, cnt, byt

    def classify(self, threshold, all_partials, gain):
        X, Y = self.X, self.Y
        nx = len(X.dpath)
        tot, anc, parent, root = X.tot, X.anc, X.parent, X.root
        yparent = Y.parent
        best, bestc = self.best, self.bestc
        full_anc = [False] * nx   # some strict ancestor is fully covered
        inside_full = bytearray(nx)  # dir is fully covered or inside a fully covered dir
        fulls, partials = [], []
        for d in range(nx):       # parents before children
            if not anc[d] or tot[d] == 0:
                continue
            c = bestc[d]
            pct = c / tot[d]
            p = parent[d] if d != root else -1
            if p >= 0:
                ppct = bestc[p] / tot[p]
                full_anc[d] = full_anc[p] or bestc[p] == tot[p]
            if full_anc[d]:
                inside_full[d] = 1
                continue
            if c == tot[d]:
                inside_full[d] = 1
                fulls.append(d)
            elif pct >= threshold and best[d] >= 0:
                # a nested partial is only news if it is paired differently from its
                # parent, or is clearly more duplicated than its parent
                if (all_partials or p < 0 or ppct < threshold
                        or yparent[best[d]] != best[p] or pct >= ppct + gain):
                    partials.append(d)
        self.fulls, self.partials = fulls, partials
        self.inside_full = inside_full
        self._matched_bytes(set(partials))

    def _matched_bytes(self, rep):
        """Bytes matched in the chosen pairing, for the reported partial dirs."""
        X, Y = self.X, self.Y
        if self.wb is not None:  # --any-depth already counted bytes
            self.mb = {d: self.wb[d] for d in rep}
            return
        mb = {d: 0 for d in rep}
        self.mb = mb
        if not rep:
            return
        replev = [None] * len(X.dpath)
        for d, a in enumerate(X.anc):
            lv = [(i, x) for i, x in enumerate(a) if x in rep]
            if lv:
                replev[d] = lv
        yget, ydup, best = Y.idx.get, Y.dup, self.best
        ancY, ancYp, xroot, yroot = Y.anc, self.ancYp, X.root, Y.root
        for d, k, s in zip(X.fdir, X.fkey, X.fsize):
            lv = replev[d]
            if lv is None:
                continue
            e = yget(k)
            if e is None:
                continue
            es = ydup.get(k) or (e,)
            for i, x in lv:
                b = best[x]
                for e2 in es:
                    if (ancYp[e2][i] == b if x != xroot
                            else b == yroot or b in ancY[e2][i:]):
                        mb[x] += s
                        break

    def row(self, d, rev):
        X, Y = self.X, self.Y
        e = self.best[d]
        c, n = self.bestc[d], X.tot[d]
        bt = X.totb[d]
        bm = bt if c == n else self.mb.get(d, 0)
        ny = Y.tot[e]
        rc = rev.votes.get((e << SHIFT) | d, 0)
        if rev.best[e] == d:  # the reverse direction's own count, which --any-depth may raise
            rc = max(rc, rev.bestc[e])
        return dict(
            side=X.label, path=X.dpath[d], other=Y.dpath[e],
            files=n, files_matched=c, bytes=bt, bytes_matched=bm,
            pct=100.0 * c / n, pct_bytes=(100.0 * bm / bt) if bt else 100.0,
            any_pct=100.0 * self.anyc.get(d, 0) / n,
            rev_pct=(100.0 * min(rc, ny) / ny) if ny else 0.0,
            other_files=ny, other_bytes=Y.totb[e],
            main_pct=100.0 * getattr(self, "pairc", self.bestc)[d] / n,
            d=d,
        )


def pct1(x):
    """one decimal, rounded down so that e.g. 99.98% never prints as 100.0"""
    return f"{int(x * 10) / 10:.1f}"


def print_section(out, title, rows, note=None, partial=False):
    if partial:  # nested partials overlap, so a byte total would double count
        out.write(f"\n=== {title}: {len(rows):,} subtrees ===\n")
    else:
        tb = sum(r["bytes_matched"] for r in rows)
        out.write(f"\n=== {title}: {len(rows):,} subtrees, {human(tb)} ===\n")
    if note:
        out.write(f"    {note}\n")
    if not rows:
        out.write("    (none)\n")
        return
    if partial:
        out.write(f"    {'files%':>6} {'bytes%':>6} {'any%':>5} {'matched/files':>17} {'dup size':>10}  path  ->  counterpart (rev% = counterpart covered by this dir)\n")
    else:
        out.write(f"    {'files':>9} {'size':>10} {'rev%':>6}  path  ->  counterpart (rev% = counterpart covered by this dir)\n")
    for r in rows:
        if partial:
            out.write(f"    {pct1(r['pct']):>6} {pct1(r['pct_bytes']):>6} {int(r['any_pct']):>5} "
                      f"{r['files_matched']:>8,}/{r['files']:<8,} {human(r['bytes_matched']):>10}  "
                      f"{r['side']}: {r['path']}\n")
        else:
            out.write(f"    {r['files']:>9,} {human(r['bytes']):>10} {pct1(r['rev_pct']):>6}  "
                      f"{r['side']}: {r['path']}\n")
        pad = 46 if partial else 32
        out.write(f"{'':{pad}}-> {r['other']}  (rev {pct1(r['rev_pct'])}% of {r['other_files']:,} files)\n")


def print_keep_folders(out, title, rows, note, partial):
    tb = sum(r["bytes_matched"] for r in rows)
    out.write(f"\n=== {title}: {len(rows):,} folders" + ("" if partial else f", {human(tb)}") + " ===\n")
    if note:
        out.write(f"    {note}\n")
    if not rows:
        out.write("    (none)\n")
        return
    if partial:
        out.write(f"    {'files%':>6} {'bytes%':>6} {'on B/files':>17} {'missing':>10}  folder  ->  where most copies are\n")
    else:
        out.write(f"    {'files':>9} {'size':>10}  folder  ->  where most copies are\n")
    for r in rows:
        if partial:
            out.write(f"    {pct1(r['pct']):>6} {pct1(r['pct_bytes']):>6} "
                      f"{r['files_matched']:>8,}/{r['files']:<8,} {human(r['bytes'] - r['bytes_matched']):>10}  "
                      f"{r['path']}\n")
            pad = 47
        else:
            out.write(f"    {r['files']:>9,} {human(r['bytes']):>10}  {r['path']}\n")
            pad = 26
        out.write(f"{'':{pad}}-> {r['other']}  (holds {pct1(r['main_pct'])}% of them)\n")


def print_keep_loose(out, title, groups, note):
    nf = sum(g[1] for g in groups)
    nb = sum(g[2] for g in groups)
    out.write(f"\n=== {title}: {nf:,} files, {human(nb)}, in {len(groups):,} folders ===\n")
    if note:
        out.write(f"    {note}\n")
    if not groups:
        out.write("    (none)\n")
        return
    out.write(f"    {'files':>9} {'size':>10}  folder (only these files, not the whole folder)\n")
    for path, n, b in groups:
        out.write(f"    {n:>9,} {human(b):>10}  {path}\n")


TSV_COLS = ["section", "side", "path", "other", "files", "files_matched", "bytes",
            "bytes_matched", "pct", "pct_bytes", "any_pct", "rev_pct", "other_files", "other_bytes"]


# -- HTML treemap ------------------------------------------------------------

def vis_tree(X, D, budget):
    """Nested arrays for the treemap page, keeping about `budget` of X's largest
    files/dirs; anything smaller is merged into a per-dir "smaller items" block.

    dir  = [name, bytes, dup_bytes, flag, children, lump_n, lump_bytes, lump_dup,
            counterpart, files, coverage]   flag: 2 inside fully duplicated subtree,
                                           1 reported partial duplicate, 0 none;
                                           coverage: per mille of files matched
    file = [name, bytes, dup]        dup: 1 = exists in the other tree
    """
    nd, anc, root, parent = len(X.dpath), X.anc, X.root, X.parent
    fm, fsize, fdir = D.fmatch, X.fsize, X.fdir
    dupb = [0] * nd
    for d, s, m in zip(fdir, fsize, fm):
        if m:
            dupb[d] += s
    for d in range(nd - 1, -1, -1):
        if d != root and anc[d]:
            dupb[parent[d]] += dupb[d]

    sizes = [s for d, s in zip(fdir, fsize) if s and anc[d]]
    sizes += [X.totb[d] for d in range(nd) if anc[d] and X.totb[d]]
    thr = heapq.nlargest(budget, sizes)[-1] if len(sizes) > budget else 1
    thr = max(thr, 1)

    keepf, lump, kids = {}, {}, {}
    for i, (d, s) in enumerate(zip(fdir, fsize)):
        if not anc[d]:
            continue
        if s >= thr:
            keepf.setdefault(d, []).append(i)
        else:
            lp = lump.setdefault(d, [0, 0, 0])
            lp[0] += 1
            lp[1] += s
            if fm[i]:
                lp[2] += s
    for d in range(nd):
        if d == root or not anc[d]:
            continue
        p = parent[d]
        if X.totb[d] >= thr:
            kids.setdefault(p, []).append(d)
        elif X.tot[d]:
            lp = lump.setdefault(p, [0, 0, 0])
            lp[0] += X.tot[d]
            lp[1] += X.totb[d]
            lp[2] += dupb[d]

    partial = set(D.partials)
    inside_full, best, bestc, ypath = D.inside_full, D.best, D.bestc, D.Y.dpath

    def emit(d):
        name = X.dpath[d] if d == root else X.dpath[d].rpartition("/")[2]
        if inside_full[d]:
            flag = 2
            cp = ypath[best[d]] if best[d] >= 0 and bestc[d] == X.tot[d] else ""
        elif d in partial:
            flag, cp = 1, ypath[best[d]]
        else:
            flag, cp = 0, ""
        cov = 1000 if inside_full[d] else (1000 * bestc[d] // X.tot[d] if X.tot[d] else 0)
        if not cp and cov >= 600 and best[d] >= 0:
            cp = ypath[best[d]]
        ch = [emit(c) for c in kids.get(d, ())]
        ch += [[file_name(X, i), fsize[i], fm[i]] for i in keepf.get(d, ())]
        lp = lump.get(d, (0, 0, 0))
        return [name, X.totb[d], dupb[d], flag, ch, lp[0], lp[1], lp[2], cp, X.tot[d], cov]

    sys.setrecursionlimit(max(10000, sys.getrecursionlimit()))
    return dict(label=X.label, src=X.path, files=X.tot[root], bytes=X.totb[root],
                dup_files=D.nmatch, dup_bytes=dupb[root], root=emit(root))


def write_html(path, A, B, ab, ba, budget, threshold, match_desc, keep_b=False):
    t0 = time.time()
    data = dict(threshold=threshold, match=match_desc, keep=keep_b,
                trees=[vis_tree(A, ab, budget), vis_tree(B, ba, budget)])
    js = json.dumps(data, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    with open(path, "w", encoding="utf-8", errors="replace", newline="\n") as fh:
        fh.write(HTML_TEMPLATE.replace("__DATA__", js))
    log(f"wrote treemap page {path} in {time.time() - t0:.1f}s")


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>dupetrees treemap</title>
<style>
html,body{margin:0;height:100%;background:#1b1b1b;color:#ddd;font:13px "Segoe UI",system-ui,sans-serif;overflow:hidden}
body{display:flex;flex-direction:column}
#top{padding:5px 10px;display:flex;gap:16px;align-items:center;flex-wrap:wrap;border-bottom:1px solid #333;background:#222}
#top b{color:#fff}
.sw{display:inline-block;width:12px;height:12px;vertical-align:-2px;margin-right:5px;border-radius:2px}
.hint{color:#999}
#panels{flex:1;display:flex;min-height:0}
.panel{flex:1;display:flex;flex-direction:column;min-width:0}
.panel+.panel{border-left:3px solid #333}
.phead{padding:4px 8px;background:#262626;border-bottom:1px solid #333}
.stats{color:#bbb;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.crumb{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.crumb a{color:#8cf;cursor:pointer}
.crumb a:hover{text-decoration:underline}
.wrap{position:relative;flex:1;min-height:0}
.wrap canvas{position:absolute;left:0;top:0;width:100%;height:100%}
#tip{position:fixed;pointer-events:none;background:#101010f0;border:1px solid #555;padding:6px 9px;border-radius:4px;
  max-width:560px;display:none;z-index:9;white-space:pre-wrap;word-break:break-all;line-height:1.4}
.red{color:#ff5252}.orange{color:#ffab40}.yellow{color:#ffe14d}
</style></head><body>
<div id="top">
  <span><b>dupetrees</b> <span id="match" class="hint"></span></span>
  <span><span class="sw" style="background:#d22d2d"></span><span class="red">100% duplicate</span></span>
  <span><span class="sw" style="background:#e07a1e"></span><span class="orange">&ge; 80%</span></span>
  <span><span class="sw" style="background:#d7be28"></span><span class="yellow">&ge; 60%</span></span>
  <span><span class="sw" style="background:#969696"></span>less / not duplicated</span>
  <span class="hint" id="hint2"></span>
  <span class="hint">click: zoom in (on a label: to that folder) &middot; right-click: zoom out &middot; shift-click: zoom both sides to a matching pair (repeat to drill down)</span>
</div>
<div id="panels"></div>
<div id="tip"></div>
<script id="data" type="application/json">__DATA__</script>
<script>
"use strict";
const DATA = JSON.parse(document.getElementById("data").textContent);
document.getElementById("match").textContent = "· match = " + DATA.match;
document.getElementById("hint2").textContent = DATA.keep
  ? "left (A) is deleted from, right (B) is kept \u00b7 rectangles: share of bytes found in the other tree \u00b7 " +
    "folder labels: share of files found anywhere in the other tree (red on the left = safe to delete)"
  : "rectangles: share of bytes found in the other tree \u00b7 folder labels: share of files found in the " +
    "matching folder (red = safe to delete)";
const tip = document.getElementById("tip");
const UNITS = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
function fmt(n) { let i = 0; while (n >= 1024 && i < 5) { n /= 1024; i++; } return (i ? n.toFixed(1) : n) + " " + UNITS[i]; }
const GRAY = [150, 150, 150], YELLOW = [215, 190, 40], ORANGE = [224, 122, 30], RED = [210, 45, 45];
// colour tier for a duplicated fraction 0..1 (1 = completely duplicated)
function tier(f) { return f >= 1 ? 3 : f >= 0.8 ? 2 : f >= 0.6 ? 1 : 0; }
const FILL = [GRAY, YELLOW, ORANGE, RED];
const TEXT = ["#e6e6e6", "#ffe14d", "#ffab40", "#ff5252"];
const HEADBG = ["#3b3b3b", "#45412a", "#4a3626", "#4a2a2a"];
const CLS = ["", "yellow", "orange", "red"];
// folders: by share of files found in the matching folder; files and merged blocks: by bytes
function nodeTier(n) { return n.file ? tier(n.s ? n.d / n.s : 0) : n.f === 2 ? 3 : Math.min(2, tier(n.cov / 100)); }
let RID = 0;

function build(a, parent) {
  if (a.length === 3) return { n: a[0], s: a[1], d: a[2] ? a[1] : 0, file: true, p: parent };
  const o = { n: a[0], s: a[1], d: a[2], f: a[3], p: parent, cp: a[8] || null, cnt: a[9], cov: (a[10] || 0) / 10, c: [] };
  for (const x of a[4]) if (x[1] > 0) o.c.push(build(x, o));
  if (a[5] && a[6] > 0)
    o.c.push({ n: "(" + a[5].toLocaleString() + " smaller files)", s: a[6], d: a[7], file: true, lump: true, cnt: a[5], p: o });
  o.c.sort((x, y) => y.s - x.s);
  return o;
}
function pathOf(n) { const parts = []; for (; n; n = n.p) parts.push(n.n); parts.reverse();
  return parts[0] === "/" ? "/" + parts.slice(1).join("/") : parts.join("/"); }
// outermost fully-duplicated folder containing n (the one that is safe to delete)
function fullTop(n) { let t = null; for (let m = n.file ? n.p : n; m; m = m.p) if (m.f === 2) t = m; return t; }
// most specific folder at or above n that has a matching folder in the other tree
function pairOf(n) { for (let m = n.file ? n.p : n; m; m = m.p) if (m.cp) return m; return null; }
// outermost matched folder strictly inside `view` on the way to n (for drilling down pairs)
function pairBelow(n, view) { let t = null; for (let m = n.file ? n.p : n; m && m !== view; m = m.p) if (m.cp) t = m; return t; }
function partialOf(n) { for (let m = n.file ? n.p : n; m; m = m.p) if (m.f === 1) return m; return null; }

function squarify(items, x, y, w, h, cb) {
  let total = 0; for (const it of items) total += it.s;
  if (total <= 0 || w <= 0 || h <= 0) return;
  const scale = (w * h) / total;
  let i = 0;
  while (i < items.length) {
    const short = Math.min(w, h), sh2 = short * short;
    let sum = 0, mn = Infinity, mx = 0, best = Infinity, j = i;
    while (j < items.length) {
      const a = items[j].s * scale, ns = sum + a, nmn = Math.min(mn, a), nmx = Math.max(mx, a), s2 = ns * ns;
      const worst = Math.max(sh2 * nmx / s2, s2 / (sh2 * nmn));
      if (j > i && worst > best) break;
      best = worst; sum = ns; mn = nmn; mx = nmx; j++;
    }
    if (w >= h) {
      const tw = sum / h; let yy = y;
      for (let k = i; k < j; k++) { const hh = items[k].s * scale / tw; cb(items[k], x, yy, tw, hh); yy += hh; }
      x += tw; w -= tw;
    } else {
      const th = sum / w; let xx = x;
      for (let k = i; k < j; k++) { const ww = items[k].s * scale / th; cb(items[k], xx, y, ww, th); xx += ww; }
      y += th; h -= th;
    }
    i = j;
  }
}

class Panel {
  constructor(tree, host) {
    this.tree = tree; this.root = build(tree.root, null); this.view = this.root;
    const el = document.createElement("div"); el.className = "panel";
    const pct = tree.bytes ? (100 * tree.dup_bytes / tree.bytes).toFixed(1) : "0";
    el.innerHTML = '<div class="phead"><div class="stats"></div><div class="crumb"></div></div>' +
      '<div class="wrap"><canvas></canvas><canvas></canvas></div>';
    const role = DATA.keep ? (tree.label === "A" ? " (delete from)" : " (kept)") : "";
    el.querySelector(".stats").textContent = tree.label + role + ": " + tree.src + " — " + tree.files.toLocaleString() +
      " files, " + fmt(tree.bytes) + "; " + fmt(tree.dup_bytes) + " (" + pct + "%) also in the other tree";
    host.appendChild(el);
    this.crumb = el.querySelector(".crumb"); this.wrap = el.querySelector(".wrap");
    [this.cv, this.ov] = el.querySelectorAll("canvas");
    const ov = this.ov;
    ov.addEventListener("mousemove", e => this.hover(e));
    ov.addEventListener("mouseleave", () => { tip.style.display = "none"; clearOverlays(); });
    ov.addEventListener("click", e => this.click(e));
    ov.addEventListener("contextmenu", e => { e.preventDefault(); if (this.view.p) this.zoom(this.view.p); });
  }
  find(path) {
    if (!this.map) {
      this.map = new Map(); const st = [this.root];
      while (st.length) { const n = st.pop(); if (n.file) continue; this.map.set(pathOf(n), n); for (const k of n.c) if (!k.file) st.push(k); }
    }
    return this.map.get(path) || null;
  }
  zoom(n) { this.view = n; this.render(); }
  render() {
    const dpr = this.dpr = window.devicePixelRatio || 1;
    const W = Math.max(1, Math.round(this.wrap.clientWidth * dpr)), H = Math.max(1, Math.round(this.wrap.clientHeight * dpr));
    this.cv.width = this.ov.width = W; this.cv.height = this.ov.height = H;
    const ctx = this.cv.getContext("2d");
    this.img = ctx.createImageData(W, H);
    const px = this.img.data;
    for (let i = 0; i < px.length; i += 4) { px[i] = px[i + 1] = px[i + 2] = 28; px[i + 3] = 255; }
    this.rid = ++RID; this.headers = [];
    this.lay(this.view, 0, 0, W, H);
    ctx.putImageData(this.img, 0, 0); this.img = null;
    ctx.textBaseline = "middle";
    ctx.font = Math.round(12 * dpr) + 'px "Segoe UI", system-ui, sans-serif';
    for (const [n, x, y, w, h] of this.headers) {
      const tr = nodeTier(n);
      ctx.fillStyle = HEADBG[tr]; ctx.fillRect(x, y, w, h);
      ctx.save(); ctx.beginPath(); ctx.rect(x, y, w, h); ctx.clip();
      ctx.fillStyle = TEXT[tr];
      ctx.fillText((n === this.root ? n.n : n.n + "/") + " (" + fmt(n.s) + ")", x + 4 * dpr, y + h / 2 + 0.5);
      ctx.restore();
    }
    this.drawCrumb();
  }
  lay(n, x, y, w, h) {
    n.r = [x, y, w, h]; n.rid = this.rid; n.open = false;
    if (w < 0.5 || h < 0.5) return;
    const dpr = this.dpr;
    if (n.file || !n.c.length || w < 4 * dpr || h < 4 * dpr) { this.cushion(x, y, w, h, FILL[nodeTier(n)]); return; }
    let cx = x, cy = y, cw = w, ch = h;
    const HH = Math.round(16 * dpr);
    if (w >= 40 * dpr && h >= HH * 2.5) { this.headers.push([n, x, y, w, HH]); cy += HH; ch -= HH; }
    if (cw > 6 * dpr && ch > 6 * dpr) { cx += dpr; cw -= 2 * dpr; ch -= dpr; if (cy === y) { cy += dpr; ch -= dpr; } }
    n.open = true;
    squarify(n.c, cx, cy, cw, ch, (k, a, b, c, d) => this.lay(k, a, b, c, d));
  }
  cushion(x, y, w, h, rgb) {
    const img = this.img, W = img.width, px = img.data;
    const x0 = Math.max(0, Math.round(x)), x1 = Math.min(W, Math.round(x + w));
    const y0 = Math.max(0, Math.round(y)), y1 = Math.min(img.height, Math.round(y + h));
    const rw = x1 - x0, rh = y1 - y0;
    if (rw <= 0 || rh <= 0) return;
    const [r, g, b] = rgb;
    if (rw < 3 || rh < 3) {
      for (let yy = y0; yy < y1; yy++) for (let xx = x0, o = (yy * W + x0) * 4; xx < x1; xx++, o += 4) {
        px[o] = r * 0.8; px[o + 1] = g * 0.8; px[o + 2] = b * 0.8; }
      return;
    }
    // van Wijk style parabolic cushion, light from the top left
    const F = 2.2, Lx = -0.48, Ly = -0.6, Lz = 0.64;
    for (let yy = y0; yy < y1; yy++) {
      const ny = -F * (1 - 2 * (yy - y0 + 0.5) / rh);
      for (let xx = x0, o = (yy * W + x0) * 4; xx < x1; xx++, o += 4) {
        const nx = -F * (1 - 2 * (xx - x0 + 0.5) / rw);
        const dot = (nx * Lx + ny * Ly + Lz) / Math.sqrt(nx * nx + ny * ny + 1);
        const k = 0.3 + 0.85 * (dot > 0 ? dot : 0);
        px[o] = r * k; px[o + 1] = g * k; px[o + 2] = b * k;
      }
    }
  }
  drawCrumb() {
    const c = this.crumb; c.textContent = "";
    const chain = []; for (let n = this.view; n; n = n.p) chain.unshift(n);
    chain.forEach((n, i) => {
      if (i) c.append(" / ");
      const a = document.createElement("a"); a.textContent = n.n;
      a.className = CLS[nodeTier(n)];
      a.onclick = () => this.zoom(n); c.append(a);
    });
    c.append("  (" + fmt(this.view.s) + ")");
  }
  hit(e) {
    const r = this.ov.getBoundingClientRect();
    const x = (e.clientX - r.left) * this.dpr, y = (e.clientY - r.top) * this.dpr;
    let n = this.view;
    while (n.open) {
      let f = null;
      for (const k of n.c) {
        if (k.rid !== this.rid) continue;
        const q = k.r; if (x >= q[0] && x < q[0] + q[2] && y >= q[1] && y < q[1] + q[3]) { f = k; break; }
      }
      if (!f) break; n = f;
    }
    return n;
  }
  outline(n, color, width) {
    if (!n || n.rid !== this.rid) return;
    const c = this.ov.getContext("2d"), [x, y, w, h] = n.r, lw = width * this.dpr;
    c.strokeStyle = color; c.lineWidth = lw;
    c.strokeRect(x + lw / 2, y + lw / 2, Math.max(0, w - lw), Math.max(0, h - lw));
  }
  hover(e) {
    const n = this.hit(e); clearOverlays();
    const other = PANELS[1 - PANELS.indexOf(this)];
    let t = pathOf(n) + "\n" + fmt(n.s);
    if (n.cnt !== undefined) t += "  ·  " + n.cnt.toLocaleString() + " files";
    if (n.file && !n.lump) t += n.d ? "\nthis file exists in the other tree" : "\nnot in the other tree";
    else t += "\n" + (n.s ? (100 * n.d / n.s).toFixed(1) : "0") + "% of bytes exist in the other tree";
    if (!n.file) t += "\n" + (n.f === 2 ? "100" : n.cov.toFixed(1)) + "% of files found " +
      (DATA.keep ? "in the other tree" : "in the matching folder");
    const isB = PANELS.indexOf(this) === 1;
    const ft = fullTop(n), pt = ft ? null : partialOf(n), tgt = ft || pt;
    if (ft) t += "\n\n" + (!DATA.keep ? "FULLY DUPLICATED (safe to delete):" : isB ? "EVERY FILE ALSO IN A (B is kept):"
                                     : "SAFE TO DELETE (every file is in B):") + "\n  " + pathOf(ft) +
                 (ft.cp ? "\n  " + (DATA.keep ? "most copies in: " : "copy in other tree: ") + ft.cp : "");
    else if (pt) t += "\n\nPARTIALLY DUPLICATED (" + (pt.s ? (100 * pt.d / pt.s).toFixed(0) : 0) + "% of bytes):\n  " +
      pathOf(pt) + "\n  best match in other tree: " + pt.cp;
    const pr = pairOf(n);
    if (pr && pr !== tgt) t += "\n\nmatching folder:\n  " + pathOf(pr) + "\n  \u2194 " + pr.cp;
    this.outline(n, "#ffffff", 1.5);
    if (tgt && tgt !== n) this.outline(tgt, ft ? "#ff5252" : "#ffab40", 2);
    if (pr) {
      const o = other.find(pr.cp);
      if (o) { if (o.rid === other.rid) other.outline(o, "#40c4ff", 3); else t += "\n  (not visible on the other side; shift-click to show)"; }
    }
    tip.textContent = t; tip.style.display = "block";
    const tw = tip.offsetWidth, th = tip.offsetHeight;
    tip.style.left = Math.min(e.clientX + 14, innerWidth - tw - 4) + "px";
    tip.style.top = Math.min(e.clientY + 14, innerHeight - th - 4) + "px";
  }
  click(e) {
    const n = this.hit(e);
    if (e.shiftKey) {
      const tgt = pairBelow(n, this.view) || pairOf(n);
      if (tgt) {
        const other = PANELS[1 - PANELS.indexOf(this)], o = other.find(tgt.cp);
        this.zoom(tgt); if (o) other.zoom(o);
        return;
      }
    }
    // on a folder's label: zoom to that folder; on a rectangle: one level deeper
    let d = n;
    if (n.file) { d = n; while (d.p && d.p !== this.view) d = d.p; if (d.file) d = null; }
    if (d && d !== this.view) this.zoom(d);
  }
}
function clearOverlays() { for (const p of PANELS) p.ov.getContext("2d").clearRect(0, 0, p.ov.width, p.ov.height); }
const host = document.getElementById("panels");
const PANELS = DATA.trees.map(t => new Panel(t, host));
function renderAll() { for (const p of PANELS) p.render(); }
let rt = 0; addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(renderAll, 150); });
requestAnimationFrame(renderAll);
</script></body></html>
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("listing_a", help="find -printf listing for tree A (.gz ok)")
    ap.add_argument("listing_b", help="find -printf listing for tree B (.gz ok)")
    ap.add_argument("--threshold", type=float, default=40.0,
                    help="report partial duplicates at or above this %% of files (default 40)")
    ap.add_argument("--all-partials", action="store_true",
                    help="list every partial duplicate, including uninteresting nested ones")
    ap.add_argument("--partial-gain", type=float, default=25.0,
                    help="show a partial nested in a partial with the same pairing only if it is "
                         "at least this many points more duplicated (default 25)")
    ap.add_argument("--any-depth", action="store_true",
                    help="count a file as covered if it exists anywhere under the matched folder, "
                         "not only at the same relative depth (finds copies that were reorganised)")
    tg = ap.add_mutually_exclusive_group()
    tg.add_argument("--exact-time", action="store_true",
                    help="compare mtimes including fractional seconds (default: whole seconds)")
    tg.add_argument("--ignore-time", action="store_true",
                    help="ignore mtimes entirely: match on filename and size only")
    ap.add_argument("--root-a", help="treat this directory as the root of tree A")
    ap.add_argument("--root-b", help="treat this directory as the root of tree B")
    ap.add_argument("--min-files", type=int, default=1,
                    help="hide reported subtrees with fewer files than this (default 1)")
    ap.add_argument("--min-size", type=int, default=0,
                    help="hide reported subtrees whose duplicated bytes are below this (default 0)")
    ap.add_argument("--sort", choices=["size", "path"], default="size", help="row order (default size)")
    ap.add_argument("--tsv", metavar="FILE", help="also write all rows as TSV to FILE")
    ap.add_argument("-o", "--output", metavar="FILE", help="write the report here instead of stdout")
    ap.add_argument("--html", metavar="FILE", nargs="?", const="",
                    help="also write an interactive side-by-side treemap page (WizTree style); "
                         "FILE defaults to <a>-vs-<b>-dupes.html, named after the two listings")
    ap.add_argument("--html-nodes", type=int, default=100000, metavar="N",
                    help="largest files/folders drawn individually per tree in the treemap; "
                         "smaller ones are merged into blocks (default 100000)")
    ap.add_argument("--candidates", nargs="?", const=".", metavar="DIR",
                    help="hash workflow step 1: write <a>-candidates.txt and <b>-candidates.txt "
                         "(files whose size also occurs in the other tree) into DIR (default: "
                         "current folder), print the b2sum commands to run, and stop")
    ap.add_argument("--hashes", nargs=2, metavar=("HASHES_A", "HASHES_B"),
                    help="hash workflow step 2: match on content hash + size instead of name, "
                         "using b2sum output for each tree (filenames and mtimes are ignored)")
    ap.add_argument("--two-way", action="store_true",
                    help="old behaviour: treat both trees alike and report what could be deleted from "
                         "either side. By default B is the copy you keep: only A is reported, and an A "
                         "folder is safe to delete when every file in it exists anywhere in B")
    ap.add_argument("--delete-list", nargs="?", const="", metavar="FILE",
                    help="(default mode) write the paths that are safe to delete from A, one per line: "
                         "whole folders (ending in /) then single files. FILE defaults to "
                         "<a>-vs-<b>-deletable.txt")
    args = ap.parse_args()
    thr = args.threshold / 100.0
    if args.two_way and args.delete_list is not None:
        ap.error("--delete-list is only available in the default (keep B) mode")

    t0 = time.time()
    (ntok_a, prec_a), (ntok_b, prec_b) = sniff_format(args.listing_a), sniff_format(args.listing_b)
    prec = min(prec_a, prec_b)
    if args.ignore_time:
        tlen, time_desc = 0, " (mtime ignored)"
    elif args.exact_time:
        tlen, time_desc = None, " + mtime (exact)"
        if prec_a != prec_b:
            log("warning: the listings print times at different precisions; --exact-time "
                "will find almost no matches")
    else:
        tlen, time_desc = PRECISION_LEN[prec], f" + mtime (to the {PRECISION_NAMES[prec]})"
        if prec_a != prec_b:
            log(f"note: A prints times to the {PRECISION_NAMES[prec_a]}, B to the "
                f"{PRECISION_NAMES[prec_b]}; comparing to the {PRECISION_NAMES[prec]}")
    match_desc = "same filename + size" + time_desc
    ha = hb = None
    if args.hashes:
        ha, hb = load_hashes(args.hashes[0]), load_hashes(args.hashes[1])
        match_desc = "same content hash + size (filenames and mtimes ignored)"
    A = Tree("A", args.listing_a, args.root_a, ntok_a, tlen, ha)
    B = Tree("B", args.listing_b, args.root_b, ntok_b, tlen, hb)
    A.load()
    B.load()
    if args.candidates is not None:
        write_candidates(A, B, args.candidates)
        return
    if args.hashes:
        for X, other in ((A, B), (B, A)):
            osz, anc = sizes_of(other), X.anc
            missing = sum(1 for d, s, k in zip(X.fdir, X.fsize, X.fkey)
                          if s and anc[d] and s in osz and k.startswith("\0"))
            log(f"[{X.label}] {X.nhashed:,} files matched to a hash"
                + (f"; WARNING: {missing:,} candidate files have no hash and count as unique"
                   if missing else ""))
            if X.nhashed == 0:
                log(f"[{X.label}] no hashed path matches the listing: run b2sum from the folder "
                    f"where find was run, on the candidates file dupetrees wrote")
    A.build_index()
    B.build_index()

    ab, ba = Direction(A, B), Direction(B, A)
    ab.run(args.any_depth)
    ba.run(args.any_depth)
    keep_b = not args.two_way
    if keep_b:
        ab.keep_mode()
        ba.keep_mode()
    ab.classify(thr, args.all_partials, args.partial_gain / 100.0)
    ba.classify(thr, args.all_partials, args.partial_gain / 100.0)

    def keep(r):
        return r["files"] >= args.min_files and r["bytes_matched"] >= args.min_size

    def order(rows):
        if args.sort == "size":
            rows.sort(key=lambda r: (-r["bytes_matched"], -r["files_matched"], r["path"]))
        else:
            rows.sort(key=lambda r: r["path"])
        return rows

    out = open(args.output, "w", encoding="utf-8", errors="surrogateescape") if args.output else sys.stdout
    if keep_b:
        sections = keep_report(out, args, A, B, ab, ba, match_desc, keep, order)
    else:
        sections = two_way_report(out, args, A, B, ab, ba, match_desc, keep, order)
    if out is not sys.stdout:
        out.close()

    if args.html is not None:
        if not args.html:
            args.html = f"{stem(args.listing_a)}-vs-{stem(args.listing_b)}-dupes.html"
        write_html(args.html, A, B, ab, ba, max(1, args.html_nodes), args.threshold,
                   match_desc.replace("same ", "", 1), keep_b)
    if args.tsv:
        with open(args.tsv, "w", encoding="utf-8", errors="surrogateescape", newline="\n") as fh:
            fh.write("\t".join(TSV_COLS) + "\n")
            for k, rows in sections:
                for r in rows:
                    vals = [k] + [r.get(c, "") for c in TSV_COLS[1:]]
                    fh.write("\t".join(f"{v:.2f}" if isinstance(v, float) else str(v) for v in vals) + "\n")
    log(f"done in {time.time() - t0:.1f}s")


def keep_report(out, args, A, B, ab, ba, match_desc, keep, order):
    """Default mode: B is kept; list what can go from A."""
    folders = order([r for r in (ab.row(d, ba) for d in ab.fulls) if keep(r)])
    partial = order([r for r in (ab.row(d, ba) for d in ab.partials) if keep(r)])
    kept = {r["d"] for r in folders}

    # files that exist in B but sit in folders that are not deletable as a whole
    nd = len(A.dpath)
    covered = bytearray(nd)  # inside a listed deletable folder
    for d in range(nd):
        if d in kept or (d != A.root and A.anc[d] and covered[A.parent[d]]):
            covered[d] = 1
    loose = {}
    loose_files = []
    for i, (d, s, m) in enumerate(zip(A.fdir, A.fsize, ab.fmatch)):
        if m and not covered[d] and not ab.inside_full[d]:
            g = loose.setdefault(d, [0, 0])
            g[0] += 1
            g[1] += s
            loose_files.append(i)
    groups = [(A.dpath[d], n, b) for d, (n, b) in loose.items()]
    if args.sort == "size":
        groups.sort(key=lambda g: (-g[2], -g[1], g[0]))
    else:
        groups.sort()

    out.write("dupetrees report (keep B: nothing is suggested for deletion from B)\n")
    out.write(f"  A (delete from): {A.path}  root={A.dpath[A.root]}  {len(A.fdir):,} files, "
              f"{human(A.totb[A.root])}; {ab.nmatch:,} files ({human(ab.mbytes)}) also exist in B\n")
    out.write(f"  B (kept):        {B.path}  root={B.dpath[B.root]}  {len(B.fdir):,} files, "
              f"{human(B.totb[B.root])}\n")
    out.write("  match = " + match_desc + "\n")
    out.write("  safe to delete = every file in it exists somewhere in B (location in B does not matter)\n")
    print_keep_folders(out, "A folders safe to delete (every file is in B)", folders,
                       "delete the whole folder", False)
    print_keep_loose(out, "A files safe to delete, in folders that also hold files not in B", groups,
                     "delete only these files; the full list is in --delete-list")
    print_keep_folders(out, f"A folders mostly in B (>= {args.threshold:g}% of files)", partial,
                       "NOT safe to delete as a whole: 'missing' is what B does not have", True)

    if args.delete_list is not None:
        fn = args.delete_list or f"{stem(args.listing_a)}-vs-{stem(args.listing_b)}-deletable.txt"
        with open(fn, "w", encoding="utf-8", errors="surrogateescape", newline="\n") as fh:
            for r in sorted(folders, key=lambda r: r["path"]):
                fh.write(r["path"].rstrip("/") + "/\n")
            for p in sorted(file_path(A, i) for i in loose_files):
                fh.write(p + "\n")
        nb = sum(r["bytes"] for r in folders) + sum(A.fsize[i] for i in loose_files)
        log(f"wrote {fn}: {len(folders):,} folders + {len(loose_files):,} files, {human(nb)}")

    loose_rows = [dict(side="A", path=p, other="", files=n, files_matched=n, bytes=b, bytes_matched=b)
                  for p, n, b in groups]
    return [("delete_folder", folders), ("delete_files", loose_rows), ("mostly_in_b", partial)]


def two_way_report(out, args, A, B, ab, ba, match_desc, keep, order):
    """--two-way: both trees alike."""
    a_full = [ab.row(d, ba) for d in ab.fulls]
    b_full = [ba.row(d, ab) for d in ba.fulls]
    mutual, seen = [], set()
    for r in a_full:
        if r["rev_pct"] >= 100.0:
            seen.add((r["path"], r["other"]))
            mutual.append(r)
    for r in b_full:
        if r["rev_pct"] >= 100.0 and (r["other"], r["path"]) not in seen:
            # present it from A's point of view for consistency
            mutual.append(dict(r, side="A", path=r["other"], other=r["path"],
                               files=r["other_files"], bytes=r["other_bytes"],
                               other_files=r["files"], other_bytes=r["bytes"]))
    mutual_keys = {(r["path"], r["other"]) for r in mutual}
    a_only = [r for r in a_full if (r["path"], r["other"]) not in mutual_keys]
    b_only = [r for r in b_full if (r["other"], r["path"]) not in mutual_keys]
    a_part = [ab.row(d, ba) for d in ab.partials]
    b_part = [ba.row(d, ab) for d in ba.partials]
    sections = [
        ("identical", "Identical subtrees (A <-> B, delete EITHER side, not both)", mutual, False,
         None),
        ("a_in_b", "A subtrees fully contained in B (safe to delete from A)", a_only, False,
         "every file under the A path also exists under the B path"),
        ("b_in_a", "B subtrees fully contained in A (safe to delete from B)", b_only, False,
         "every file under the B path also exists under the A path"),
        ("a_partial", f"A subtrees partially duplicated in B (>= {args.threshold:g}%)", a_part, True,
         "NOT safe to delete as a whole"),
        ("b_partial", f"B subtrees partially duplicated in A (>= {args.threshold:g}%)", b_part, True,
         "NOT safe to delete as a whole"),
    ]
    sections = [(k, t, order([r for r in rows if keep(r)]), p, n) for k, t, rows, p, n in sections]

    out.write("dupetrees report (two-way)\n")
    for T, D in ((A, ab), (B, ba)):
        n = len(T.fdir)
        out.write(f"  {T.label}: {T.path}  root={T.dpath[T.root]}  {n:,} files, {human(T.totb[T.root])}; "
                  f"{D.nmatch:,} files ({human(D.mbytes)}) also exist somewhere in the other tree\n")
    out.write("  match = " + match_desc + "\n")
    out.write("  coverage = files found " + ("anywhere under the matched folder (--any-depth)"
              if args.any_depth else "at the same relative place under the matched folder") + "\n")
    out.write("  WARNING: apply the 'delete from A' and 'delete from B' lists together only after checking that\n"
              "  the subtrees you delete are not the counterparts of one another. Safest: pick ONE side to delete from.\n")
    for _k, title, rows, partial, note in sections:
        print_section(out, title, rows, note, partial)
    return [(k, rows) for k, _t, rows, _p, _n in sections]


if __name__ == "__main__":
    main()
