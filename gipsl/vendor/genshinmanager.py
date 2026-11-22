#!/usr/bin/env python3
"""
GenshinManager — download any Genshin Impact (global PC) version from HoYoverse's
sophon chunk CDN, with English (or other) voice-overs, into a directory you choose.

Usage:
  ./GenshinManager -v=7.0.0 -a=English ./Downloads/7.0.0/
  ./GenshinManager -v=7.0.0 -a=English ./Downloads/7.0.0-For-LunaGC/
  ./GenshinManager -v=latest ./Genshin-latest/
  ./GenshinManager -v=7.0.0 -a=none --with-videos ./Genshin-full/
  ./GenshinManager --list-versions

Notes:
  * Versions older than ~5.0.0 predate the sophon chunk system and are not on the
    CDN (the tool will tell you if a version isn't available).
  * Cutscene videos (StreamingAssets/VideoAssets, ~38 GiB) are skipped by default;
    the game runs fine without them. Pass --with-videos to include everything.
  * Downloads are resumable — re-run the same command to continue/repair.
"""
import argparse
import concurrent.futures as cf
import hashlib
import http.client
import json
import os
import random
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import socket


from . import sophon

try:                                     # inside GI-PS-Launcher: its User-Agent
    from ..common import USER_AGENT
except ImportError:                      # standalone copy
    USER_AGENT = "GenshinManager/1.0"

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
LAUNCHER_ID = "VYTpXlbWo8"
GAME_ID = "gopR6Cufr3"
GETBUILD = ("https://sg-public-api.hoyoverse.com/downloader/sophon_chunk/api/getBuild"
            "?branch=main&package_id={package}&password={password}&tag={tag}")
PACKAGE_ID = "ScSYQBFhu9"      # Genshin Impact global PC (sophon package)
PACKAGE_PW = "bDL4JUHL625x"
VERSION_CACHE = os.path.join(TOOL_DIR, "version-cache.json")

AUDIO_LANGS = ("en-us", "zh-cn", "ja-jp", "ko-kr")
AUDIO_ALIASES = {
    "english": "en-us", "en": "en-us", "en-us": "en-us", "enus": "en-us",
    "chinese": "zh-cn", "zh": "zh-cn", "zh-cn": "zh-cn", "cn": "zh-cn",
    "japanese": "ja-jp", "ja": "ja-jp", "jp": "ja-jp", "ja-jp": "ja-jp",
    "korean": "ko-kr", "ko": "ko-kr", "kr": "ko-kr", "ko-kr": "ko-kr",
}

PRINT_LOCK = threading.Lock()

# Open flags for chunk writes: O_BINARY matters on Windows (text mode would turn
# b"\n" into b"\r\n" and break every md5).
_OPEN_FLAGS = os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_BINARY", 0)


def _write_at(fd, data, off):
    """Positional write of all of `data` at `off`. os.pwrite doesn't exist on Windows; there
    lseek + write is used, which is safe because each file has its own fd and its chunks are
    written one after another by the single worker thread that owns that file."""
    view = memoryview(data)
    pwrite = getattr(os, "pwrite", None)
    if pwrite is None:
        os.lseek(fd, off, os.SEEK_SET)
    while view:
        n = pwrite(fd, view, off) if pwrite else os.write(fd, view)
        if n <= 0:
            raise IOError(f"short write at offset {off}")
        view, off = view[n:], off + n


def _long_path(p):
    """Windows: an absolute path near/over MAX_PATH gets the extended-length prefix (\\\\?\\),
    so deep game files under a long library path still open (no-op elsewhere / short paths)."""
    if os.name != "nt" or len(p) < 240 or p.startswith("\\\\?\\"):
        return p
    p = os.path.abspath(p)
    return "\\\\?\\UNC\\" + p[2:] if p.startswith("\\\\") else "\\\\?\\" + p


STOP = threading.Event()
MACHINE_PROGRESS = False          # --machine-progress: `@progress {json}` lines for a front end


def log(msg):
    with PRINT_LOCK:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# --------------------------------------------------------------------------- API
def api_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def getbuild_url(tag):
    """The getBuild API URL for a tag. TESTING ONLY: $GIPSL_SOPHON_API (or
    $GENSHIN_SOPHON_API) = scheme://host[:port][/prefix] replaces HoYo's API host, so a local
    fake sophon CDN can be used (see tests/fixtures/fakes/fake_sophon.py). Read on every call."""
    url = GETBUILD.format(package=PACKAGE_ID, password=PACKAGE_PW, tag=tag)
    base = (os.environ.get("GIPSL_SOPHON_API") or os.environ.get("GENSHIN_SOPHON_API") or "").strip()
    if not base:
        return url
    b, o = urllib.parse.urlsplit(base), urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((b.scheme or o.scheme, b.netloc,
                                    b.path.rstrip("/") + o.path, o.query, ""))


def get_build(tag):
    """Fetch sophon build info. Returns (data, error_message)."""
    tagq = tag if tag and tag != "latest" else ""
    url = getbuild_url(tagq)
    try:
        d = api_json(url)
    except Exception as e:
        return None, f"network error: {e}"
    if d.get("retcode") != 0:
        return None, (f"version {tag} is not available on the CDN "
                      f"(retcode {d.get('retcode')}: {d.get('message')}). "
                      f"The chunk CDN only carries newer builds (~5.0.0+).")
    data = d["data"]
    if tagq and data.get("tag") != tagq:
        return None, f"requested {tagq} but CDN served {data.get('tag')}"
    return data, None


def probe_version(tag):
    try:
        d = api_json(getbuild_url(tag))
        data = d.get("data") or {}
        return d.get("retcode") == 0 and data.get("tag") == tag
    except Exception:
        return False


def list_versions(max_major=8, max_minor=8):
    """Probe the CDN for available X.Y.0 builds (cached for 24h)."""
    if os.path.exists(VERSION_CACHE):
        try:
            with open(VERSION_CACHE) as fh:
                cached = json.load(fh)
            if time.time() - cached["ts"] < 86400:
                return cached["versions"]
        except Exception:
            pass
    versions = []
    for major in range(3, max_major + 1):
        for minor in range(0, max_minor + 1):
            if STOP.is_set():
                break
            tag = f"{major}.{minor}.0"
            if probe_version(tag):
                versions.append(tag)
                print(f"  available: {tag}", flush=True)
            time.sleep(0.15)
    if versions:
        try:
            with open(VERSION_CACHE, "w") as fh:
                json.dump({"ts": time.time(), "versions": versions}, fh)
        except OSError:
            pass
    return versions


def _rebase_cdn(url):
    """If GENSHIN_SOPHON_BASE is set (e.g. https://my-mirror), swap the CDN host on each
    manifest/chunk URL to point at a mirror that clones the sophon path structure."""
    base = os.environ.get("GENSHIN_SOPHON_BASE", "").strip()
    if not base:
        return url
    import urllib.parse as up
    b, o = up.urlsplit(base), up.urlsplit(url)
    return up.urlunsplit((b.scheme or o.scheme, b.netloc, o.path, o.query, ""))


def pick_manifests(data, want_audio):
    """Split build manifests into (game_manifest, {lang: audio_manifest})."""
    game = None
    audio = {}
    for m in data["manifests"]:
        # language codes live in `matching_field` (category_name is localized)
        cat_name = (m.get("matching_field") or m.get("category_name")
                    or "").strip().lower()
        cat_id = str(m.get("category_id") or "")
        entry = {
            "manifest_url": _rebase_cdn(m["manifest_download"]["url_prefix"] + "/" + m["manifest"]["id"]),
            "chunk_prefix": _rebase_cdn(m["chunk_download"]["url_prefix"]),
        }
        if cat_name in AUDIO_LANGS:
            audio[cat_name] = entry
        elif game is None or cat_id == "10016":
            game = entry
    if game is None:
        raise RuntimeError("no game manifest found in build data")
    wanted = {}
    for lang in want_audio:
        if lang in audio:
            wanted[lang] = audio[lang]
        else:
            print(f"[!] audio '{lang}' not present in this build "
                  f"(found: {', '.join(audio) or 'none'})")
    return game, wanted


# ----------------------------------------------------------------------- engine
class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that dials a specific IP but performs TLS validation
    with the real hostname as SNI — required when rotating CDN A-records,
    since presenting SNI=<ip> fails certificate verification immediately."""

    def __init__(self, ip, port, hostname, timeout, context):
        super().__init__(ip, port, timeout=timeout, context=context)
        self._dial_ip = ip
        self._sni_host = hostname

    def connect(self):
        sock = socket.create_connection((self._dial_ip, self.port),
                                        timeout=self.timeout)
        sock.settimeout(self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self._sni_host)


class ChunkFetcher:
    """Fetches zstd chunks over persistent per-thread keep-alive connections.

    The CDN occasionally serves wrong content for a chunk id (observed on a
    shared edge). Defenses: strict per-chunk md5 verification, retry with
    connection rebuild, and rotation across all DNS addresses on failures.
    """

    def __init__(self, url_prefix, workers):
        parsed = urllib.parse.urlsplit(url_prefix)
        self.hostname = parsed.hostname
        self.plain = parsed.scheme == "http"     # an http:// mirror / local test CDN: no TLS
        self.port = parsed.port or (80 if self.plain else 443)
        try:
            self.ips = sorted({ai[4][0] for ai in
                               socket.getaddrinfo(self.hostname, self.port,
                                                  socket.AF_INET)})
        except Exception:
            self.ips = [self.hostname]
        self.path_prefix = (parsed.path or "").rstrip("/")
        self.host_header = parsed.netloc.rsplit("@", 1)[-1]
        self.tls_context = ssl.create_default_context()
        self.workers = workers
        self.local = threading.local()
        self.stats = {"net_bytes": 0, "bad_content": 0, "conn_rotations": 0}
        self.stats_lock = threading.Lock()
        self._logged = set()

    def _conn(self):
        conn = getattr(self.local, "conn", None)
        if conn is None:
            ip = getattr(self.local, "ip", None)
            if ip is None:
                ip = self.local.ip = random.choice(self.ips)
            if self.plain:
                conn = http.client.HTTPConnection(ip, self.port, timeout=45)
            else:
                conn = PinnedHTTPSConnection(ip, self.port, self.hostname,
                                             timeout=45, context=self.tls_context)
            self.local.conn = conn
            self.local.bad = 0
            self.local.reqs = 0
        return conn

    def _drop(self, rotate=False):
        conn = getattr(self.local, "conn", None)
        if conn:
            try: conn.close()
            except Exception: pass
        self.local.conn = None
        if rotate:
            with self.stats_lock:
                self.stats["conn_rotations"] += 1
            cur = getattr(self.local, "ip", None)
            others = [ip for ip in self.ips if ip != cur] or self.ips
            self.local.ip = random.choice(others)

    def fetch(self, chunk_id, expect_size, expect_md5, expect_wire=None, attempts=8):
        """Fetch one chunk.

        Manifest field semantics (verified empirically against 7.0.0):
        the record's `csz` field is the DECOMPRESSED content size, `usz` is
        the COMPRESSED wire size, `md5` is the md5 of the decompressed
        content, and `off` steps by `csz` across the assembled file.
        """
        path = f"{self.path_prefix}/{chunk_id}"
        last = None
        for attempt in range(attempts):
            if STOP.is_set():
                raise IOError("stopped")
            try:
                conn = self._conn()
                conn.request("GET", path,
                             headers={"User-Agent": USER_AGENT,
                                      "Accept-Encoding": "identity",
                                      "Host": self.host_header})
                resp = conn.getresponse()
                comp = resp.read()
                if resp.status != 200:
                    raise IOError(f"HTTP {resp.status}")
                if not comp:
                    raise IOError("empty response body")
                # keep-alive hygiene: retire connections after a while so a
                # silently-dead edge socket can't wedge a worker thread
                self.local.reqs += 1
                if self.local.reqs >= 400:
                    self._drop()
                if expect_wire and len(comp) != expect_wire:
                    raise IOError(f"wire size mismatch: got {len(comp)}B "
                                  f"(want {expect_wire}B)")
                try:
                    import compression.zstd as zstd
                    data = zstd.decompress(comp)
                except ImportError:
                    data = subprocess.run(["zstd", "-dc"], input=comp,
                                          capture_output=True, check=True).stdout
                if len(data) != expect_size or (
                        expect_md5 and hashlib.md5(data).hexdigest() != expect_md5):
                    with self.stats_lock:
                        self.stats["bad_content"] += 1
                    raise IOError(f"content mismatch: got {len(data)}B "
                                  f"(want {expect_size}B)")
                with self.stats_lock:
                    self.stats["net_bytes"] += len(comp)
                self.local.bad = 0
                return data
            except Exception as e:
                last = e
                self._drop(rotate=(attempt >= 2))
                self.local.bad = getattr(self.local, "bad", 0) + 1
                if attempt == 0 and chunk_id not in self._logged:
                    with self.stats_lock:
                        if len(self._logged) < 200:
                            self._logged.add(chunk_id)
                    log(f"retrying {chunk_id[:20]}… ({e})")
                backoff = min(2 ** attempt, 10) + random.uniform(0, 1.0)
                time.sleep(backoff)
        raise IOError(f"chunk {chunk_id} failed {attempts} times: {last}")


class Downloader:
    def __init__(self, out_dir, files, chunk_fetcher, file_workers=5):
        self.out_dir = out_dir
        self.jobs = files          # list of (path, size, md5, chunks)
        self.fetcher = chunk_fetcher
        self.file_workers = file_workers
        self.total_bytes = sum(j[1] for j in files)
        self.done_files = 0
        self.done_bytes = 0
        self.failures = []
        self.lock = threading.Lock()
        self.start = time.time()
        self.last_report = 0.0
        self.have_bytes = 0        # verified files that were already there (resume)
        self.partial = {}          # rel -> bytes written so far for files in flight
        self.last_machine = 0.0

    def machine_progress(self, force=False):
        """`@progress {json}` on stdout (--machine-progress, ~4/s): what a front end needs for
        an overall bar. done includes in-flight bytes; have = already present at start."""
        if not MACHINE_PROGRESS:
            return
        now = time.time()
        with self.lock:
            if not force and now - self.last_machine < 0.25:
                return
            self.last_machine = now
            done = self.done_bytes + sum(self.partial.values())
            msg = {"done": done, "total": self.total_bytes, "have": self.have_bytes,
                   "files_done": self.done_files, "files": len(self.jobs)}
        with PRINT_LOCK:
            print("@progress " + json.dumps(msg), flush=True)

    def _already_ok(self, final, fsize, fmd5):
        try:
            if os.path.getsize(final) != fsize:
                return False
            h = hashlib.md5()
            with open(final, "rb") as f:
                for blk in iter(lambda: f.read(1 << 22), b""):
                    h.update(blk)
            return h.hexdigest() == fmd5
        except OSError:
            return False

    def process(self, job):
        rel, fsize, fmd5, chunks = job
        if STOP.is_set():
            return
        parts = rel.replace("\\", "/").split("/")
        if any(p in ("..", "") for p in parts) or rel.startswith("/"):
            with self.lock: self.failures.append((rel, "bad path"))
            return
        final = _long_path(os.path.join(self.out_dir, *parts))
        os.makedirs(os.path.dirname(final), exist_ok=True)
        if self._already_ok(final, fsize, fmd5):
            with self.lock:
                self.done_files += 1; self.done_bytes += fsize; self.have_bytes += fsize
            self.machine_progress()
            return
        tmp = final + ".part"
        for file_attempt in range(3):
            if STOP.is_set():
                return
            try:
                fd = os.open(tmp, _OPEN_FLAGS, 0o644)
                try:
                    os.ftruncate(fd, fsize)
                    # Window the fetches so a big file streams through memory
                    # instead of buffering every chunk while chunk 0 lands.
                    window = max(32, self.fetcher.workers * 2)
                    for start in range(0, len(chunks), window):
                        wave = chunks[start:start + window]
                        futures = [self.chunk_pool.submit(
                            self.fetcher.fetch, c["id"], c["csz"], c["md5"],
                            c["usz"]) for c in wave]
                        err = None
                        for fut, c in zip(futures, wave):
                            try:
                                data = fut.result()
                                _write_at(fd, data, c["off"])
                                with self.lock:
                                    self.partial[rel] = self.partial.get(rel, 0) + len(data)
                                self.machine_progress()
                            except Exception as e:
                                err = err or e
                                for f2 in futures:
                                    f2.cancel()
                        if err:
                            raise err
                    os.fsync(fd)
                finally:
                    os.close(fd)
                h = hashlib.md5()
                with open(tmp, "rb") as f:
                    for blk in iter(lambda: f.read(1 << 22), b""):
                        h.update(blk)
                if h.hexdigest() != fmd5:
                    os.remove(tmp)
                    raise IOError("file md5 mismatch")
                os.replace(tmp, final)
                with self.lock:
                    self.partial.pop(rel, None)
                    self.done_files += 1; self.done_bytes += fsize
                self._maybe_report(force=False)
                return
            except Exception as e:
                with self.lock:
                    self.partial.pop(rel, None)
                try: os.remove(tmp)
                except OSError: pass
                if file_attempt == 2:
                    with self.lock: self.failures.append((rel, str(e)))
                    log(f"FAIL {rel}: {e}")
                else:
                    time.sleep(2 ** file_attempt + random.uniform(0, 1))

    def _maybe_report(self, force=False):
        now = time.time()
        with self.lock:
            done, files = self.done_bytes, self.done_files
        if force or now - self.last_report >= 60:
            self.last_report = now
            dt = max(now - self.start, 0.1)
            spd = done / dt
            remain = max(self.total_bytes - done, 0)
            eta = remain / spd if spd > 0 else float("inf")
            log(f"progress {files}/{len(self.jobs)} files | "
                f"{done/2**30:.2f}/{self.total_bytes/2**30:.2f} GiB | "
                f"{spd/2**20:.1f} MiB/s | ETA {eta/3600:.1f} h")

    def run(self):
        # order largest-first so the big files start early
        self.jobs.sort(key=lambda j: -j[1])
        log(f"plan: {len(self.jobs)} files, {self.total_bytes/2**30:.2f} GiB")
        file_pool = cf.ThreadPoolExecutor(self.file_workers)
        self.chunk_pool = cf.ThreadPoolExecutor(self.fetcher.workers)
        try:
            list(file_pool.map(self.process, self.jobs))
        except KeyboardInterrupt:
            log("interrupted — stopping workers (resume later with the same command)")
            STOP.set()
            file_pool.shutdown(wait=True, cancel_futures=True)
        finally:
            self.chunk_pool.shutdown(wait=False, cancel_futures=True)
        self._maybe_report(force=True)
        self.machine_progress(force=True)
        if self.failures:
            log(f"FINISHED WITH FAILURES: {len(self.failures)} of {len(self.jobs)}")
            for name, e in self.failures[:20]:
                log(f"  FAILED: {name} ({e})")
            return 1
        log("ALL FILES VERIFIED OK")
        return 0


# -------------------------------------------------------------------------- cli
def normalize_argv(argv):
    """Allow -v=7.0.0 / --audio=English forms for every option."""
    out = []
    for a in argv:
        if a.startswith("-") and "=" in a and not a.startswith("--="):
            flag, _, val = a.partition("=")
            out += [flag, val]
        else:
            out.append(a)
    return out


def resolve_audio(spec):
    """"English,ja" / "none" / "all" -> sophon language codes. ValueError on an unknown name."""
    want = []
    for a in (spec or "").split(","):
        a = a.strip().lower()
        if a in ("none", "no", ""):
            continue
        if a == "all":
            return list(AUDIO_LANGS)
        lang = AUDIO_ALIASES.get(a)
        if not lang:
            raise ValueError(f"unknown audio '{a}' — use English/Chinese/Japanese/Korean/none/all")
        if lang not in want:
            want.append(lang)
    return want


def plan(tag, want_audio, with_videos=False, log=lambda m: None):
    """Resolve a build and list its files WITHOUT downloading game data (getBuild + the
    manifests only). want_audio: sophon codes (see resolve_audio). Returns {version, data,
    audio, jobs: {path: (size, md5, chunks, chunk_prefix)}, total}; RuntimeError on failure.
    A front end uses it to show the download size before starting."""
    data, err = get_build(tag)
    if err:
        raise RuntimeError(err)
    actual = data["tag"]
    if actual != tag:
        log(f"[*] serving latest: {actual}")
    game_m, audio_m = pick_manifests(data, want_audio)
    log(f"[*] build {data['build_id']} (tag {actual})")
    excludes = [] if with_videos else ["GenshinImpact_Data/StreamingAssets/VideoAssets/"]

    def collect(entry):
        files = {}
        try:
            listing = load_manifest_url(entry["manifest_url"])
        except Exception as e:
            raise RuntimeError(f"manifest {entry['manifest_url']}: {e}")
        for f in listing:
            if f["isfolder"] or not f["path"]:
                continue
            p = f["path"].replace("\\", "/")
            if any(p.startswith(x) for x in excludes):
                continue
            files[p] = f
        return files

    jobs = {}   # path -> (size, md5, chunks, chunk_prefix)
    for p, f in collect(game_m).items():
        jobs[p] = (f["size"], f["md5"], f["chunks"], game_m["chunk_prefix"])
    for lang, entry in audio_m.items():
        n_before = len(jobs)
        for p, f in collect(entry).items():
            jobs[p] = (f["size"], f["md5"], f["chunks"], entry["chunk_prefix"])
        log(f"[*] audio {lang}: {len(jobs) - n_before} files")
    return {"version": actual, "data": data, "audio": list(audio_m), "jobs": jobs,
            "total": sum(v[0] for v in jobs.values())}


def main(argv):
    ap = argparse.ArgumentParser(
        prog="GenshinManager",
        description="Download a specific Genshin Impact (global PC) version from the sophon CDN.")
    ap.add_argument("-v", "--ver", dest="ver", default="latest",
                    help="game version tag, e.g. 7.0.0 (default: latest)")
    ap.add_argument("-a", "--audio", dest="audio", default="English",
                    help="voice-over: English, Chinese, Japanese, Korean, none, "
                         "or comma list (default: English)")
    ap.add_argument("out", nargs="?", default=None,
                    help="output directory (default: ./Genshin-<version>)")
    ap.add_argument("--with-videos", action="store_true",
                    help="include cutscene videos (+~38 GiB)")
    ap.add_argument("--chunk-workers", type=int, default=16,
                    help="parallel CDN connections (default 16)")
    ap.add_argument("--file-workers", type=int, default=5,
                    help="files assembled simultaneously (default 5)")
    ap.add_argument("--yes", "-y", action="store_true", help="don't ask for confirmation")
    ap.add_argument("--machine-progress", action="store_true",
                    help="also print `@progress {json}` lines (done/total bytes) for a front end")
    ap.add_argument("--list-versions", action="store_true",
                    help="probe which versions the CDN offers, then exit")
    args = ap.parse_args(normalize_argv(argv))
    global MACHINE_PROGRESS
    MACHINE_PROGRESS = bool(getattr(args, "machine_progress", False))

    if args.list_versions:
        print("Probing CDN for available versions (cached for 24h)...")
        v = list_versions()
        print(f"\n{len(v)} versions available: {', '.join(v)}")
        return 0

    try:
        want = resolve_audio(args.audio)
    except ValueError as e:
        print(f"[!] {e}")
        return 2
    tag = args.ver.strip().lower() or "latest"
    print(f"[*] resolving build for version: {tag}")
    try:
        pl = plan(tag, want, args.with_videos, log=print)
    except RuntimeError as e:
        print(f"[!] {e}")
        print("    Tip: run ./GenshinManager --list-versions to see what's available.")
        return 1
    actual, data, jobs, total = pl["version"], pl["data"], pl["jobs"], pl["total"]
    out = os.path.abspath(args.out or f"./Genshin-{actual}")
    os.makedirs(out, exist_ok=True)
    vid_note = "" if args.with_videos else " (cutscene videos excluded)"
    print(f"[*] {len(jobs)} files, {total/2**30:.2f} GiB -> {out}{vid_note}")

    if not args.yes and sys.stdin is not None and sys.stdin.isatty():
        ans = input("Proceed? [Y/n] ").strip().lower()
        if ans and ans not in ("y", "yes"):
            print("aborted")
            return 1

    # group jobs by chunk prefix (game + each audio category)
    by_prefix = {}
    for p, (sz, md5, chunks, prefix) in jobs.items():
        by_prefix.setdefault(prefix, []).append((p, sz, md5, chunks))

    rc = 0
    for prefix, filelist in by_prefix.items():
        fetcher = ChunkFetcher(prefix, args.chunk_workers)
        dl = Downloader(out, filelist, fetcher, args.file_workers)
        rc = dl.run() or rc

    # receipt
    receipt = os.path.join(out, ".GenshinManager.json")
    with open(receipt, "w") as fh:
        json.dump({"version": actual, "build_id": data["build_id"],
                   "audio": want, "videos": bool(args.with_videos),
                   "files": len(jobs), "bytes": total,
                   "finished": rc == 0, "ts": time.time()}, fh, indent=1)
    if rc == 0:
        print(f"\n[OK] Genshin Impact {actual} is ready in: {out}")
        print("    Voice-over(s): " + (", ".join(want) or "none"))
    return rc


def load_manifest_url(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
    try:
        import compression.zstd as zstd
        return sophon.parse_manifest(zstd.decompress(raw))
    except ImportError:
        raw = subprocess.run(["zstd", "-dc"], input=raw, capture_output=True, check=True).stdout
        return sophon.parse_manifest(raw)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print("\ninterrupted — rerun the same command to resume")
        sys.exit(130)
