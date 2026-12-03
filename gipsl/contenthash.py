"""Content hash of a game install: one canonical, deterministic fingerprint of the GAME files,
plus one per installed voice-over and one for the cutscene videos.

Definition (identical everywhere it is computed: full scan, pkg_version fast path, packer,
downloader, patch checks):

    content_hash = "sha256:" + sha256( "".join(sorted(f"{rel}\\t{size}\\t{md5}\\n")) )

over every file of the component, `rel` = game-root-relative path with "/" separators, `size` in
bytes, `md5` lower-case hex. Lines are sorted by `rel` (code point order = UTF-8 byte order).

Components (component_of):
  game          everything that is not one of the below (pkg_version itself included)
  audio:<Lang>  GenshinImpact_Data/StreamingAssets/AudioAssets/<Folder>/ + Audio_<Folder>_pkg_version
                (voice-overs are optional downloads, so each one has its own hash)
  videos        GenshinImpact_Data/StreamingAssets/VideoAssets/ (optional cutscene videos: an
                install with or without them has the same game hash)

Never counted (EXCLUDED — launcher state, runtime caches, logs, backups; the same rule decides
what `pack` puts into a mirror, so nothing private or volatile is ever published):
  config.ini, .GenshinManager.json, lunagc-launch.cfg   launcher records (top level)
  .gipsl/                                               this launcher's state + stock backups
  ScreenShot/                                           in-game screenshots (top level)
  GenshinImpact_Data/Persistent/                        written by the game at runtime
  GenshinImpact_Data/webCaches/, GenshinImpact_Data/SDKCaches/   browser / SDK caches (account data)
  *.log, *.dmp, *.mdmp                                  logs, crash dumps (e.g. upload_err.log)
  *.dxvk-cache, vkd3d-proton.cache*                     shader caches written into the game dir
  *.tmp, *.part, *.gipsl-tmp                            half-written files
  *.orig, *.bak, *.old, *.backup (also .orig.<x>, -orig, _bak, ...)   backups made by patch scripts
All rules are anchored to exact top-level names / exact directories / file-name suffixes, so a
file HoYo ships (e.g. StreamingAssets/Persistent/plugindelayed.config, upload_crash.exe) is
never excluded.

Patched files count as STOCK: a patch target the launcher patched (stock copy in
.gipsl/stock/<rel>) or a legacy in-place patch (genshin-patcher 2.x / scripts: <rel>.orig next to
it) is hashed as its verified stock copy, so a patched official install hashes like the
unpatched one. Files a patch ADDED (.gipsl/state.json "added") are not counted.

Fast path: for an unmodified official install the hash is fully determined by pkg_version (+ the
Audio_*_pkg_version lists): their entries (minus excluded/voice/video) plus pkg_version's own
size/md5. compute_full() == from_pkg_version() for such an install (tested).

`modified` (full scan): any file differs from pkg_version (size/md5), is missing, or is extra
(not listed, not excluded). Differing paths are listed (capped).

The per-file md5 cache (size + mtime_ns) lives OUTSIDE the game dir (<data>/cache/contenthash/);
nothing here ever writes into the game directory."""
import hashlib, json, os, re, time

from .common import (AUDIO_PACKS, AUDIO_REL, LAUNCH_CFG, PATCH_MARKER, STATE_DIR, VIDEO_REL,
                     check_cancel, die, human, log, md5_file, sha256_file)

PREFIX = "sha256:"
HASH_RE = re.compile(r'^sha256:[0-9a-f]{64}$')
MAX_PATHS = 200                     # differing paths kept in results / pack metadata

EXCLUDE_TOP_FILES = frozenset({"config.ini", ".GenshinManager.json", LAUNCH_CFG})
EXCLUDE_DIRS = (STATE_DIR, "ScreenShot", "GenshinImpact_Data/Persistent",
                "GenshinImpact_Data/webCaches", "GenshinImpact_Data/SDKCaches")
EXCLUDE_SUFFIXES = (".log", ".dmp", ".mdmp", ".dxvk-cache", ".tmp", ".part", ".gipsl-tmp")
EXCLUDE_PREFIXES = ("vkd3d-proton.cache",)
BACKUP_RE = re.compile(r'[.\-_](orig|bak|old|backup)(\.[^/]*)?$', re.I)
PV_MAIN = "pkg_version"


def short(h, n=12):
    """'sha256:abcdef012345…' for messages."""
    return (h[:len(PREFIX) + n] + "…") if h and h.startswith(PREFIX) else str(h)


def check_hash(h, what):
    h = (h or "").strip().lower()
    if not HASH_RE.match(h):
        die(f"{what}: content hash must be 'sha256:<64 hex>', got {h!r}")
    return h


# ================================================================= classification
def excluded(rel):
    """True for files that never belong to the game's content (see module doc)."""
    if rel in EXCLUDE_TOP_FILES:
        return True
    for d in EXCLUDE_DIRS:
        if rel == d or rel.startswith(d + "/"):
            return True
    name = rel.rsplit("/", 1)[-1]
    low = name.lower()
    return low.endswith(EXCLUDE_SUFFIXES) or low.startswith(EXCLUDE_PREFIXES) or \
        bool(BACKUP_RE.search(name))


def excluded_dir(rel):
    return any(rel == d or rel.startswith(d + "/") for d in EXCLUDE_DIRS)


def component_of(rel):
    """'game', 'audio:<Lang>', 'videos', or None (excluded)."""
    if excluded(rel):
        return None
    for lang, folder in AUDIO_PACKS.items():
        if rel.startswith(f"{AUDIO_REL}/{folder}/") or rel == f"Audio_{folder}_pkg_version":
            return f"audio:{lang}"
    if rel.startswith(VIDEO_REL + "/"):
        return "videos"
    return "game"


def digest(entries):
    """entries: {rel: (size, md5)} -> 'sha256:<hex>'."""
    h = hashlib.sha256()
    for rel in sorted(entries):
        size, md5 = entries[rel]
        h.update(f"{rel}\t{int(size)}\t{md5.lower()}\n".encode("utf-8"))
    return PREFIX + h.hexdigest()


def summarize(table):
    """{rel: (size, md5)} of ALL counted files -> {game:{hash,files,bytes}, audio:{L:{..}},
    videos:{..}|None}."""
    comps = {}
    for rel, v in table.items():
        c = component_of(rel)
        if c:
            comps.setdefault(c, {})[rel] = v
    def one(t):
        return {"hash": digest(t), "files": len(t), "bytes": sum(s for s, _ in t.values())}
    return {"game": one(comps.get("game", {})),
            "audio": {c[6:]: one(t) for c, t in sorted(comps.items()) if c.startswith("audio:")},
            "videos": one(comps["videos"]) if comps.get("videos") else None}


# ================================================================= pkg_version
def read_pv(path):
    """[(rel, md5, size)] of a pkg_version file (lenient wrapper over verify.read_pkg_version)."""
    from .verify import read_pkg_version
    return read_pkg_version(path)


def pv_table(game):
    """{rel: (size, md5)} from every pkg_version list present, or None without pkg_version."""
    main = os.path.join(game, PV_MAIN)
    if not os.path.isfile(main):
        return None
    t = {}
    names = [PV_MAIN] + [f"Audio_{f}_pkg_version" for f in AUDIO_PACKS.values()]
    for n in names:
        p = os.path.join(game, n)
        if os.path.isfile(p):
            for rel, md5, size in read_pv(p):
                t[rel] = (size, md5)
    return t


def pv_lists(game):
    """The pkg_version list files present (game-relative names)."""
    return [n for n in [PV_MAIN] + [f"Audio_{f}_pkg_version" for f in AUDIO_PACKS.values()]
            if os.path.isfile(os.path.join(game, n))]


def from_pkg_version(game):
    """Fast path: the hashes an UNMODIFIED install with these pkg_version lists has, without
    reading any game file (only the lists themselves are hashed). Raises VerifyError without
    pkg_version."""
    from .verify import VerifyError
    t = pv_table(game)
    if t is None:
        raise VerifyError(f"{game} has no pkg_version")
    videos = any(os.path.isfile(os.path.join(game, *rel.split("/"))) for rel in t
                 if component_of(rel) == "videos")
    table = {rel: v for rel, v in t.items()
             if component_of(rel) and (videos or component_of(rel) != "videos")}
    for n in pv_lists(game):
        p = os.path.join(game, n)
        table[n] = (os.path.getsize(p), md5_file(p))
    s = summarize(table)
    return result(s, method="pkg_version", modified=None, paths=[])


def result(s, method, modified, paths, substituted=()):
    g = s["game"]
    return {"content_hash": g["hash"], "content_files": g["files"], "game_bytes": g["bytes"],
            "audio": {l: v["hash"] for l, v in s["audio"].items()},
            "audio_files": {l: v["files"] for l, v in s["audio"].items()},
            "videos": s["videos"]["hash"] if s["videos"] else None,
            "modified": modified, "modified_paths": list(paths)[:MAX_PATHS],
            "modified_count": len(paths), "substituted": list(substituted),
            "method": method, "ts": time.time()}


# ================================================================= md5 cache (outside the game)
class Md5Cache:
    """{key: [size, mtime_ns, md5]} in cache_dir/<sha1(realpath of game)>.json. A file whose
    size and mtime_ns are unchanged is not read again. cache_dir must not be inside the game."""
    def __init__(self, game, cache_dir=None):
        self.path = None
        self.data = {}
        self.dirty = 0
        if not cache_dir:
            return
        rg, rc = os.path.realpath(game), os.path.realpath(cache_dir)
        if rc == rg or rc.startswith(rg.rstrip(os.sep) + os.sep):
            die(f"content-hash cache {cache_dir} is inside the game dir {game} — refusing")
        key = hashlib.sha1(rg.encode("utf-8", "surrogateescape")).hexdigest()[:20]
        self.path = os.path.join(cache_dir, key + ".json")
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
            if d.get("v") == 1 and d.get("root") == rg and isinstance(d.get("files"), dict):
                self.data = d["files"]
        except (OSError, ValueError):
            pass
        self.root = rg

    def md5(self, key, path, st=None):
        st = st or os.stat(path)
        c = self.data.get(key)
        if c and c[0] == st.st_size and c[1] == st.st_mtime_ns:
            return c[2], False
        m = md5_file(path)
        self.data[key] = [st.st_size, st.st_mtime_ns, m]
        self.dirty += 1
        return m, True

    def seed(self, key, path, md5):
        """Record a known md5 (e.g. just verified against pkg_version) for the current stat."""
        st = os.stat(path)
        self.data[key] = [st.st_size, st.st_mtime_ns, md5]
        self.dirty += 1

    def save(self, keep=None):
        if not self.path or not self.dirty:
            return
        if keep is not None:
            self.data = {k: v for k, v in self.data.items() if k in keep}
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"v": 1, "root": self.root, "files": self.data}, fh)
        os.replace(tmp, self.path)
        self.dirty = 0


def cache_dir_of(settings):
    return settings.cache_file("contenthash")


# ================================================================= stock substitution
def _state(game):
    """.gipsl/state.json read-only ({} if absent/broken)."""
    try:
        with open(os.path.join(game, STATE_DIR, "state.json"), encoding="utf-8") as fh:
            st = json.load(fh)
        return st.get("files") if isinstance(st.get("files"), dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _has_marker(path):
    try:
        with open(path, "rb") as fh:
            return PATCH_MARKER in fh.read()
    except OSError:
        return False


def stock_source(game, rel, pv, state, md5_of):
    """The file to count instead of the live `rel` when the live file is a patch (else None),
    as (path, key, why). md5_of(key, path) -> md5. Rules:
      - .gipsl/stock/<rel> exists (the launcher's verified stock copy) and the live file is not
        it: use it (if pkg_version lists rel, only when the copy matches it);
      - legacy <rel>.orig whose md5 matches pkg_version, and the live file is patched (sha256
        recorded in .gipsl/state.json, or it carries the patch marker)."""
    live = os.path.join(game, *rel.split("/"))
    ref = pv.get(rel) if pv else None
    bk_key = f"{STATE_DIR}/stock/{rel}"
    bk = os.path.join(game, *bk_key.split("/"))
    rec = state.get(rel) or {}
    if os.path.isfile(bk) and not os.path.islink(bk):
        m = md5_of(bk_key, bk)
        if ref is None or (os.path.getsize(bk) == ref[0] and m == ref[1]):
            if os.path.isfile(live) and os.path.getsize(live) == os.path.getsize(bk) and \
               md5_of(rel, live) == m:
                return None                       # live file is the stock one already
            return bk, bk_key, "stock backup in .gipsl/stock"
    orig = live + ".orig"
    if os.path.isfile(orig) and not os.path.islink(orig) and os.path.isfile(live):
        patched = (rec.get("sha256") and sha256_file(live) == rec["sha256"]) or _has_marker(live)
        if not patched:
            return None
        if ref is not None:
            if os.path.getsize(orig) == ref[0] and md5_of(rel + ".orig", orig) == ref[1]:
                return orig, rel + ".orig", "legacy .orig backup (matches pkg_version)"
        elif rec:
            return orig, rel + ".orig", "legacy .orig backup (no pkg_version entry)"
    return None


# ================================================================= full scan
def walk(game):
    """[(rel, abspath)] of every regular file of the install that is not excluded (pruned at
    excluded directories). Symlinks to files are followed for hashing."""
    out = []
    for root, dirs, files in os.walk(game):
        rr = os.path.relpath(root, game).replace(os.sep, "/")
        rr = "" if rr == "." else rr + "/"
        dirs[:] = sorted(d for d in dirs if not excluded_dir(rr + d))
        for f in sorted(files):
            rel = rr + f
            p = os.path.join(root, f)
            if excluded(rel) or not os.path.isfile(p):
                continue
            out.append((rel, p))
    return out


def scan(game, cache_dir=None, progress=None):
    """Full scan: {rel: (size, md5)} of every counted file (stock-substituted, patch-added
    files dropped) + notes. progress(done_bytes, total_bytes, files_done, files_total, rel)."""
    cache = Md5Cache(game, cache_dir)
    pv = pv_table(game)
    state = _state(game)
    added = {rel for rel, r in state.items() if isinstance(r, dict) and r.get("added")}
    files = walk(game)
    total = sum(os.path.getsize(p) for _, p in files)
    table, subs, done, keys = {}, [], 0, set()

    def md5_of(key, path):
        keys.add(key)
        return cache.md5(key, path)[0]
    last_save = time.monotonic()
    try:
        for i, (rel, p) in enumerate(files, 1):
            check_cancel()
            if rel in added:
                continue
            src = stock_source(game, rel, pv, state, md5_of) if \
                (rel in state or os.path.isfile(p + ".orig") or
                 os.path.isfile(os.path.join(game, STATE_DIR, "stock", *rel.split("/")))) else None
            if src:
                path, key, why = src
                subs.append(f"{rel} <- {key} ({why})")
            else:
                path, key = p, rel
            st = os.stat(path)
            table[rel] = (st.st_size, md5_of(key, path))
            done += os.path.getsize(p)
            if progress:
                progress(done, total, i, len(files), rel)
            if cache.dirty and time.monotonic() - last_save > 20:
                cache.save()                    # a cancelled first scan keeps what it read
                last_save = time.monotonic()
    finally:
        cache.save()
    cache.save(keep=keys)
    return table, pv, subs


def diff_vs_pv(table, pv, game):
    """Paths that make the install 'modified' vs pkg_version (sorted, prefixed)."""
    if pv is None:
        return ["(no pkg_version — can't tell; treated as modified)"]
    lists = set(pv_lists(game))
    langs = {c for c in (component_of(r) for r in table) if c and c.startswith("audio:")}
    langs |= {f"audio:{l}" for l, f in AUDIO_PACKS.items() if f"Audio_{f}_pkg_version" in lists}
    videos = any(component_of(r) == "videos" for r in table)
    out = []
    for rel, (size, md5) in sorted(pv.items()):
        c = component_of(rel)
        if c is None or (c == "videos" and not videos) or (c.startswith("audio:") and c not in langs):
            continue
        got = table.get(rel)
        if got is None:
            out.append(f"missing  {rel}")
        elif got[0] != size or got[1] != md5:
            out.append(f"changed  {rel}")
    for rel in sorted(set(table) - set(pv) - lists):
        out.append(f"added    {rel}")
    return out


def compute_full(game, cache_dir=None, progress=None):
    """Full scan result (see result())."""
    table, pv, subs = scan(game, cache_dir, progress)
    paths = diff_vs_pv(table, pv, game)
    r = result(summarize(table), "full", bool(paths), paths, subs)
    return r


def seed_cache_from_pv(game, cache_dir):
    """After a successful md5 verify against pkg_version: record those md5s for the files'
    current stat, so the next full scan reads nothing."""
    if not cache_dir:
        return
    pv = pv_table(game)
    if not pv:
        return
    cache = Md5Cache(game, cache_dir)
    for rel, (size, md5) in pv.items():
        p = os.path.join(game, *rel.split("/"))
        if os.path.isfile(p) and os.path.getsize(p) == size:
            cache.seed(rel, p, md5)
    for n in pv_lists(game):                    # the lists themselves (small)
        cache.md5(n, os.path.join(game, n))
    cache.save()


def extra_files(game):
    """Counted files on disk that pkg_version does not list (cheap: a directory walk)."""
    pv = pv_table(game) or {}
    lists = set(pv_lists(game))
    state = _state(game)
    added = {rel for rel, r in state.items() if isinstance(r, dict) and r.get("added")}
    return [rel for rel, _ in walk(game) if rel not in pv and rel not in lists and rel not in added]


# ================================================================= launcher-facing helpers
def progress_logger(what="hashing"):
    """A scan progress callback that feeds the job/terminal progress (throttled)."""
    from .common import progress as _p
    state = {"t": 0}

    def cb(done, total, i, n, rel):
        now = time.monotonic()
        if i == n or now - state["t"] > 0.25:
            state["t"] = now
            _p(done, total, f"{what} {i}/{n} files")
    return cb


def compute(settings_or_cache, game, what="hashing"):
    """Full scan with the launcher's cache (settings) or an explicit cache dir (str)."""
    cdir = settings_or_cache if isinstance(settings_or_cache, str) or settings_or_cache is None \
        else cache_dir_of(settings_or_cache)
    t0 = time.monotonic()
    r = compute_full(game, cdir, progress_logger(what))
    log(f"content hash of {game}: {r['content_hash']} ({r['content_files']} game files, "
        f"{human(r['game_bytes'])}; {'MODIFIED' if r['modified'] else 'official files'}; "
        f"{time.monotonic() - t0:.0f}s)")
    return r


def describe(r):
    """Human-readable lines for a result."""
    L = [f"content_hash = {r['content_hash']}  ({r['content_files']} files, "
         f"{human(r.get('game_bytes') or 0)})"]
    for l, h in sorted((r.get("audio") or {}).items()):
        L.append(f"audio_hash:{l} = {h}")
    if r.get("videos"):
        L.append(f"videos = {r['videos']}")
    if r.get("modified") is None:
        L.append("modified = unknown (pkg_version fast path)")
    else:
        L.append(f"modified = {'true' if r['modified'] else 'false'}"
                 + (f" ({r['modified_count']} path(s) differ from pkg_version)" if r["modified"] else ""))
        for p in r.get("modified_paths") or []:
            L.append(f"  {p}")
        if r.get("modified_count", 0) > len(r.get("modified_paths") or []):
            L.append(f"  ... and {r['modified_count'] - len(r['modified_paths'])} more")
    for s in r.get("substituted") or []:
        L.append(f"counted as stock: {s}")
    return L


def record(settings, game, r, **extra):
    """Remember a computed/verified hash for a game dir (settings 'game_info', keyed by realpath)."""
    rp = os.path.realpath(game)
    with settings.lock:
        info = dict(settings["game_info"] or {})
        keep = {k: r.get(k) for k in ("content_hash", "content_files", "audio", "videos",
                                       "modified", "modified_count", "method")}
        keep.update(extra, ts=time.time())
        info[rp] = keep
        settings["game_info"] = info
        settings.save()


def recorded(settings, game):
    try:
        return (settings["game_info"] or {}).get(os.path.realpath(game))
    except (KeyError, TypeError):
        return None
