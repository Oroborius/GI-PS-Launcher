#!/usr/bin/env python3
"""
genshin-patcher — all-in-one Genshin Impact (global PC) private-server installer/launcher for
Windows and Linux: download a clean game, patch it from a patch repo (which also sets up the
paired server next to it), run the server, run the client.

  (no arguments) | wizard
      Guided mode: asks each step in order (download -> patch -> server -> game); every step
      can be skipped and nothing runs without a yes.

  download OUTDIR [-v VER] [-a LANGS] [--url URL]
      Official HoYo source (default, via ../GenshinManager) or --url: a custom mirror folder
      that carries a valid gameassets.cfg. Writes <OUTDIR>/<ver>/ + an official-launcher style
      config.ini (game_version=...). Never patches.

  pack SRC_DIR OUT_DIR [-v VER] [--chunk 2G] [--level 9] [--min-free 5G] [--delete-source]
  pack --cfg-only OUT_DIR [-v VER]
      Build a chunked mirror (game/ + audio-<Lang>/ sets of standalone .cNNN.7z chunks + INDEX)
      and its gameassets.cfg. --cfg-only writes the cfg from an already-packed folder.

  repack OUT_DIR [-v VER] [--level 9] [--min-free 5G] [--threads N] [--force]
      Recompress an existing chunked mirror in place, one chunk at a time (resumable), then
      rewrite INDEX, SHA256SUMS and gameassets.cfg. Chunk names do not change.

  patch GAME_DIR --repo GIT_URL [--ref REF] [--platform auto|windows|linux]
        [--dispatch HOST:PORT] [--install-dir DIR] [--server-dir DIR] [--no-server]
        [--runner DIR] [--wine-prefix DIR] [--yes]
      Clone the patch repo, validate its patcher.cfg against the installed game, show what will
      run, ask, then fetch/build the paired server, apply the patch files, and (Linux) fetch the
      Wine runner + create the prefix. Writes INSTALL/launcher.cfg.

  run-server [INSTALL] [--detach | --stop]      MongoDB + LunaGC from launcher.cfg
  run [INSTALL] [--dispatch HOST:PORT]          the patched client (+ forwarder / stand-ins)

download, pack and patch never trigger each other. Run `genshin-patcher.py <subcommand> -h`
for details. Requires Python 3.13+ (stdlib only) and, depending on the subcommand, the external
`7z`, `git`, `rsync`/`ssh`, `java`, `mongod`, `gcc`, `openssl` tools.
"""
import argparse, configparser, datetime, hashlib, http.client, json, os, platform, re, shlex
import shutil, signal, socket, stat, subprocess, sys, tempfile, time, urllib.error
import urllib.request, zlib

PATCHER_VERSION = "2.1"
PACKER_ID = f"genshin-patcher {PATCHER_VERSION}"
SCHEMA = 1                                         # highest cfg schema this patcher understands

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)                       # the GCLinux project root
GM   = os.path.join(ROOT, "GenshinManager", "GenshinManager")

ASSET_CFG = "gameassets.cfg"
PATCH_CFG = "patcher.cfg"
LAUNCH_CFG = "lunagc-launch.cfg"
DEFAULT_PATCH_REPO = "https://git.wyrd.games/oroborius/LunaGC-Renewed-ProLinux"   # wizard default
GAME_ID = "GenshinImpact"
ARCHIVE_EXTS = (".zip", ".7z", ".tar", ".tar.gz", ".tgz", ".tar.zst", ".tar.xz")
VERSION_RE = re.compile(r'^\d+\.\d+(\.\d+)?$')

# Voice-over packs: mirror set name suffix -> AudioAssets/ subfolder. Names match
# GenshinManager's -a values (aliases accepted, see parse_audio).
AUDIO_PACKS = {"English": "English(US)", "Chinese": "Chinese",
               "Japanese": "Japanese", "Korean": "Korean"}
AUDIO_ALIASES = {
    "english": "English", "en": "English", "en-us": "English", "enus": "English",
    "chinese": "Chinese", "zh": "Chinese", "zh-cn": "Chinese", "cn": "Chinese",
    "japanese": "Japanese", "ja": "Japanese", "jp": "Japanese", "ja-jp": "Japanese",
    "korean": "Korean", "ko": "Korean", "kr": "Korean", "ko-kr": "Korean",
}


def log(*a): print("[patcher]", *a, flush=True)
def die(msg, code=1): print("[patcher] ERROR:", msg, file=sys.stderr, flush=True); sys.exit(code)


def ini_parser():
    """INI reader for all cfgs: no % interpolation (URLs), ';' inline comments."""
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=(";",),
                                   strict=True, default_section="\0no-defaults")
    return cp


def ini_read(text, where):
    cp = ini_parser()
    try:
        cp.read_string(text, source=where)
    except configparser.Error as e:
        die(f"{where}: not a valid INI file: {e}")
    return cp


def check_schema(cp, section, where):
    if not cp.has_section(section):
        die(f"{where}: missing [{section}] section")
    s = cp[section].get("schema", "").strip()
    if not s.isdigit():
        die(f"{where}: [{section}] schema must be an integer, got {s!r}")
    n = int(s)
    if n > SCHEMA:
        die(f"{where} uses schema {n}; this patcher only understands schema {SCHEMA} — "
            f"update the patcher")
    if n < 1:
        die(f"{where}: bad schema {n}")


def check_keys(sec, allowed, required, where):
    unknown = sorted(set(sec.keys()) - set(allowed))
    if unknown:
        die(f"{where}: [{sec.name}] has unknown key(s): {', '.join(unknown)}")
    missing = [k for k in required if not sec.get(k, "").strip()]
    if missing:
        die(f"{where}: [{sec.name}] is missing: {', '.join(missing)}")


def split_list(v):
    return [x.strip() for x in re.split(r'[,\n]', v or "") if x.strip()]


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def human(n):
    for u in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or u == "TiB":
            return f"{n:.1f} {u}" if u != "B" else f"{n} B"
        n /= 1024


def parse_audio(spec):
    """Parse -a like GenshinManager: comma list, case-insensitive, aliases, 'none', 'all'.
    Returns a list of AUDIO_PACKS keys, or None for 'all' (= whatever the mirror has)."""
    want = []
    for a in (spec or "").split(","):
        a = a.strip().lower()
        if a in ("none", "no", ""):
            continue
        if a == "all":
            return None
        lang = AUDIO_ALIASES.get(a)
        if not lang:
            die(f"unknown audio '{a}' — use English/Chinese/Japanese/Korean/none/all")
        if lang not in want:
            want.append(lang)
    return want


def set_names():
    return ["game"] + [f"audio-{l}" for l in AUDIO_PACKS]


def write_config_ini(game_dir, version):
    """Official-launcher style config.ini so the installed version is known later."""
    p = os.path.join(game_dir, "config.ini")
    with open(p + ".tmp", "w", newline="\n") as fh:
        fh.write(f"[general]\ngame_version={version}\nchannel=1\nsub_channel=0\ncps=mihoyo\n")
    os.replace(p + ".tmp", p)
    log(f"wrote {p} (game_version={version})")


# ================================================================= transport (HTTP / SSH)
def http_read(url, limit=16 << 20):
    """GET a small file; None on 404."""
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            data = r.read(limit + 1)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        die(f"GET {url}: HTTP {e.code}")
    except (urllib.error.URLError, OSError) as e:
        die(f"GET {url}: {e}")
    if len(data) > limit:
        die(f"{url} is larger than {human(limit)} — not a cfg/INDEX file")
    return data.decode("utf-8", "replace")


def download(url, dest):
    """Stream a URL to a file with a simple progress line. Resumes from dest.part (HTTP
    Range) if one exists. A connection that ends before Content-Length raises and keeps
    the .part, so the next call continues where this one stopped."""
    tmp = dest + ".part"
    have = os.path.getsize(tmp) if os.path.exists(tmp) else 0
    req = urllib.request.Request(url)
    if have:
        req.add_header("Range", f"bytes={have}-")
    try:
        r = urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as e:
        if e.code == 416 and have:            # already complete (verified by the caller)
            os.replace(tmp, dest); return
        raise
    with r:
        resumed = bool(have) and r.status == 206
        if resumed:
            m = re.match(r'bytes (\d+)-', r.headers.get("Content-Range", ""))
            if not m or int(m.group(1)) != have:
                resumed = False               # unexpected range: start over
        clen = int(r.headers.get("Content-Length", 0) or 0)
        total = clen + (have if resumed else 0)
        mode = "ab" if resumed else "wb"
        done = have if resumed else 0
        with open(tmp, mode) as fh:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk); done += len(chunk)
                if total:
                    print(f"\r[patcher]   {os.path.basename(dest)}: {done * 100 // total}% "
                          f"({done>>20}/{total>>20} MiB)", end="", flush=True)
    print()
    if clen and done != total:                # http.client returns b"" on an early close
        raise OSError(f"connection closed after {done} of {total} bytes of "
                      f"{os.path.basename(dest)} (partial kept; re-run to resume)")
    os.replace(tmp, dest)


def is_ssh_url(u):
    """ssh://host/path, sftp://host/path, or scp-style [user@]host:path — where host may
    be a bare ~/.ssh/config alias (no user@ needed). Excludes http(s):// and Windows C:\\ ."""
    if u.startswith(("ssh://", "sftp://")):
        return True
    if "://" in u:
        return False
    if re.match(r'^[A-Za-z]:[\\/]', u):          # Windows drive path, not a host
        return False
    return bool(re.match(r'^([\w.\-]+@)?[\w.\-]+:', u))


def ssh_split(url):
    """Return (host_spec, remote_path, port) for ssh://, sftp:// or [user@]host:path."""
    if url.startswith(("ssh://", "sftp://")):
        from urllib.parse import urlsplit
        p = urlsplit(url)
        user = (p.username + "@") if p.username else ""
        path = p.path
        if path.startswith("/~"):                 # ssh://host/~/x -> ~/x (home-relative)
            path = path[1:]
        return f"{user}{p.hostname}", path, p.port
    host, path = url.split(":", 1)
    return host, path, None


def _remote_quote(path):
    """Quote a remote path for the remote shell, keeping a leading ~ expandable."""
    if path == "~" or path.startswith("~/"):
        rest = path[2:]
        return "~/" + (shlex.quote(rest) if rest else "")
    return shlex.quote(path)


def ssh_read(host, path, port):
    """cat a small remote file over ssh; None if it does not exist."""
    script = f"f={_remote_quote(path)}; [ -f \"$f\" ] || exit 3; cat -- \"$f\""
    cmd = ["ssh"] + (["-p", str(port)] if port else []) + [host, script]
    try:
        r = subprocess.run(cmd, capture_output=True)
    except OSError as e:
        die(f"cannot run ssh: {e}")
    if r.returncode == 3:
        return None
    if r.returncode != 0:
        die(f"ssh to {host} failed reading {path}: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout.decode("utf-8", "replace")


def need_rsync():
    rsync = shutil.which("rsync")
    if not rsync:
        die("rsync is required (locally and on the remote) for ssh:// / scp-style URLs — "
            "install the rsync package")
    return rsync


def sevenzip(required=True):
    """The 7-Zip binary: 7z / 7za / 7zr on PATH, or the default Windows install."""
    for n in ("7z", "7za", "7zr"):
        p = shutil.which(n)
        if p:
            return p
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            p = os.path.join(base or "", "7-Zip", "7z.exe")
            if base and os.path.isfile(p):
                return p
    if required:
        die("need the `7z` binary (p7zip / 7-Zip) for 7z archives")
    return None


def _7z_env():
    env = dict(os.environ)
    env["LC_ALL"] = "C.UTF-8"                    # p7zip mangles non-ASCII names under C
    return env


def slt_entries(text):
    """Parse `7z l -slt` output into a list of {key: value} dicts, one per archive entry."""
    out, seen, cur = [], False, {}
    for line in text.splitlines() + [""]:
        if not seen:
            seen = line.strip() == "----------"
            continue
        if not line.strip():
            if "Path" in cur:
                out.append(cur)
            cur = {}
        elif " = " in line:
            k, v = line.split(" = ", 1)
            cur[k.strip()] = v
        elif line.endswith(" ="):
            cur[line[:-2].strip()] = ""
    return out


def slt_path(e, windows=None):
    """Entry path with '/' separators. 7-Zip on Windows prints '\\' as the separator."""
    windows = (os.name == "nt") if windows is None else windows
    return e["Path"].replace("\\", "/") if windows else e["Path"]


def slt_is_dir(e):
    return e.get("Folder") == "+" or e.get("Attributes", "").split(" ")[0].find("D") >= 0


def slt_is_link(e):
    """Symlink / hard link / reparse point / device entry. The Attributes value is the
    Windows letters (RHSDA…, 'L' = reparse point) and, for archives made on Unix, the
    mode string (lrwxrwxrwx, crw-…)."""
    for k in ("Symbolic Link", "Hard Link", "Link"):
        if e.get(k, "").strip():
            return True
    parts = e.get("Attributes", "").split()
    if parts and not re.fullmatch(r'[-dlcbps][-rwxsStT]{9}', parts[0]) and "L" in parts[0]:
        return True
    return any(re.fullmatch(r'[lcbps][-rwxsStT]{9}', x) for x in parts)


def slt_listing(text, windows=None, crc=False):
    """{path: size | 'D'} (or {path: (size | 'D', crc int | None)} with crc=True)."""
    out = {}
    for e in slt_entries(text):
        size = "D" if slt_is_dir(e) else int(e.get("Size") or 0)
        c = e.get("CRC", "").strip()
        out[slt_path(e, windows)] = (size, int(c, 16) if c else None) if crc else size
    return out


def archive_problems(entries, windows=None):
    """Names in an untrusted archive listing that could write outside the target dir:
    absolute paths, drive letters, '..', backslashes in a name (non-Windows), links."""
    windows = (os.name == "nt") if windows is None else windows
    bad = []
    for e in entries:
        raw = e["Path"]
        p = slt_path(e, windows)
        parts = p.split("/")
        why = None
        if not raw or "\0" in raw:
            why = "empty/NUL name"
        elif not windows and "\\" in raw:
            why = "backslash in name"
        elif p.startswith("/") or re.match(r'^[A-Za-z]:', p) or os.path.isabs(p):
            why = "absolute path"
        elif ".." in parts:
            why = "'..' component"
        elif windows and any(":" in x for x in parts):
            why = "':' in name"
        elif slt_is_link(e):
            why = "symlink/reparse/special entry"
        if why:
            bad.append((raw, why))
    return bad


def list_archive(path):
    r = subprocess.run([sevenzip(), "l", "-slt", path], capture_output=True, env=_7z_env())
    if r.returncode != 0:
        raise OSError(f"7z l failed for {path}: "
                      f"{r.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return r.stdout.decode("utf-8", "surrogateescape")


def extract_archive(path, dest):
    """Extract a 7z (or .7z.001 multi-volume) archive into dest with the `7z` binary, after
    checking its listing (untrusted mirror data) for names that could escape dest and for
    free space. Returns the uncompressed size."""
    os.makedirs(dest, exist_ok=True)
    entries = slt_entries(list_archive(path))
    bad = archive_problems(entries)
    if bad:
        die(f"{os.path.basename(path)}: refusing to extract unsafe entries: "
            + ", ".join(f"{n!r} ({w})" for n, w in bad[:5]))
    rd = os.path.realpath(dest)
    for d in sorted({os.path.dirname(slt_path(e)) for e in entries} - {""}):
        cur = dest
        for part in d.split("/"):               # an existing symlinked dir in dest
            cur = os.path.join(cur, part)
            if os.path.islink(cur):
                die(f"{cur} is a symlink — refusing to extract through it")
    usize = sum(int(e.get("Size") or 0) for e in entries if not slt_is_dir(e))
    need_free(rd, usize, f"extracting {os.path.basename(path)}")
    log(f"extracting {os.path.basename(path)} ({human(usize)}) -> {dest}")
    subprocess.run([sevenzip(), "x", "-y", f"-o{dest}", path], check=True,
                   stdout=subprocess.DEVNULL, env=_7z_env())
    return usize


def need_free(path, need, what):
    while not os.path.exists(path):
        path = os.path.dirname(path)
    free = shutil.disk_usage(path).free
    if free < need:
        die(f"{what}: not enough free space on {path}: {human(free)} free, need {human(need)}. "
            f"Free some space and re-run (finished parts are kept).")


def _flatten_single_subdir(verdir):
    """If an archive extracted into verdir/<one subdir>/..., move its contents up."""
    entries = [e for e in os.listdir(verdir)]
    if len(entries) == 1:
        sub = os.path.join(verdir, entries[0])
        if os.path.isdir(sub) and not os.path.exists(os.path.join(verdir, "GenshinImpact.exe")):
            if os.path.exists(os.path.join(sub, "GenshinImpact.exe")) or \
               any(x.endswith("_Data") for x in os.listdir(sub)):
                for item in os.listdir(sub):
                    shutil.move(os.path.join(sub, item), os.path.join(verdir, item))
                os.rmdir(sub)


# ================================================================= asset cfg (gameassets.cfg)
LAYOUTS = ("chunked-7z", "multivolume-7z")
CHUNK_NAME_RE = re.compile(r'^[\w.\-]+\.c\d+\.7z$')


def parse_index(text, setname):
    """Parse a set INDEX ('<name> <size> <sha256>' per line). The INDEX comes from the
    mirror, so names are validated before they are used in a URL or a local path."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        f = line.split()
        if len(f) != 3 or not CHUNK_NAME_RE.match(f[0]) or ".." in f[0] or \
           not f[1].isdigit() or not re.fullmatch(r'[0-9a-fA-F]{64}', f[2]):
            die(f"bad INDEX line {n} in set '{setname}': {line!r}")
        out.append((f[0], int(f[1]), f[2].lower()))
    if not out:
        die(f"empty INDEX for set '{setname}'")
    return out


def parse_asset_cfg(text, where):
    """Validate a gameassets.cfg (untrusted: it comes from the mirror). Returns a dict."""
    cp = ini_read(text, where)
    check_schema(cp, "gameassets", where)
    g = cp["gameassets"]
    check_keys(g, ("schema", "game", "region", "version", "layout", "unpatched", "languages",
                   "sets", "total_size", "created", "packer"),
               ("game", "region", "version", "layout", "unpatched", "sets"), where)
    if g["game"].strip() != GAME_ID:
        die(f"{where}: game = {g['game']!r}, this tool handles {GAME_ID}")
    region = g["region"].strip()
    if region not in ("global", "cn"):
        die(f"{where}: region must be global or cn, got {region!r}")
    if region != "global":
        die(f"{where}: region {region} is not supported yet (only global PC builds)")
    version = g["version"].strip()
    if not VERSION_RE.match(version):
        die(f"{where}: bad version {version!r}")
    layout = g["layout"].strip()
    if layout not in LAYOUTS:
        die(f"{where}: layout {layout!r} not supported (known: {', '.join(LAYOUTS)})")
    if g["unpatched"].strip().lower() != "true":
        die(f"{where}: unpatched = {g['unpatched'].strip()!r} — only unpatched mirrors are "
            f"accepted (the patch is applied separately with `patch`)")
    langs = split_list(g.get("languages", ""))
    for l in langs:
        if l not in AUDIO_PACKS:
            die(f"{where}: unknown language {l!r} (known: {', '.join(AUDIO_PACKS)})")
    sets = split_list(g["sets"])
    if "game" not in sets:
        die(f"{where}: sets must include 'game'")
    if len(set(sets)) != len(sets):
        die(f"{where}: duplicate set names")
    for s in sets:
        if s not in set_names():
            die(f"{where}: bad set name {s!r}")
    if sorted(s[6:] for s in sets if s != "game") != sorted(langs):
        die(f"{where}: languages ({', '.join(langs) or 'none'}) do not match the audio sets "
            f"({', '.join(s for s in sets if s != 'game') or 'none'})")
    sections = [s for s in cp.sections() if s != "gameassets"]
    for s in sections:
        if not s.startswith("set:") or s[4:] not in sets:
            die(f"{where}: unexpected section [{s}]")
    out_sets = []
    for s in sets:
        sec_name = f"set:{s}"
        if not cp.has_section(sec_name):
            die(f"{where}: missing [{sec_name}]")
        sec = cp[sec_name]
        if layout == "chunked-7z":
            check_keys(sec, ("index", "chunks", "size"), ("index", "chunks", "size"), where)
            if sec["index"].strip() != f"{s}/INDEX":
                die(f"{where}: [{sec_name}] index must be {s}/INDEX")
        else:
            check_keys(sec, ("chunks", "size"), ("chunks", "size"), where)
        for k in ("chunks", "size"):
            if not sec[k].strip().isdigit():
                die(f"{where}: [{sec_name}] {k} must be a number")
        if int(sec["chunks"]) < 1:
            die(f"{where}: [{sec_name}] chunks must be >= 1")
        out_sets.append({"name": s, "chunks": int(sec["chunks"]), "size": int(sec["size"])})
    ts = g.get("total_size", "").strip()
    if ts:
        if not ts.isdigit() or int(ts) != sum(x["size"] for x in out_sets):
            die(f"{where}: total_size {ts} != sum of set sizes")
    return {"version": version, "region": region, "layout": layout, "languages": langs,
            "sets": out_sets, "created": g.get("created", "").strip(),
            "packer": g.get("packer", "").strip()}


def render_asset_cfg(version, region, layout, sets, created):
    """sets: [(name, chunks, size)] with 'game' first. Deterministic output."""
    langs = [s[6:] for s, _, _ in sets if s != "game"]
    lines = ["[gameassets]", f"schema = {SCHEMA}", f"game = {GAME_ID}", f"region = {region}",
             f"version = {version}", f"layout = {layout}", "unpatched = true",
             f"languages = {', '.join(langs)}", f"sets = {', '.join(s for s, _, _ in sets)}",
             f"total_size = {sum(sz for _, _, sz in sets)}", f"created = {created}",
             f"packer = {PACKER_ID}", ""]
    for s, n, sz in sets:
        lines.append(f"[set:{s}]")
        if layout == "chunked-7z":
            lines.append(f"index = {s}/INDEX")
        lines += [f"chunks = {n}", f"size = {sz}", ""]
    return "\n".join(lines)


def describe_mirror(out, version, region):
    """Build the asset cfg text for a packed version folder from its INDEX files (chunked)
    or its .7z.NNN volumes (multivolume). Only stats the chunk files; never reads them."""
    found = {}
    for s in set_names():
        d = os.path.join(out, s)
        if not os.path.isdir(d):
            continue
        idx = os.path.join(d, "INDEX")
        vols = sorted(f for f in os.listdir(d)
                      if re.fullmatch(re.escape(f"Genshin-{version}-{s}.7z.") + r'\d{3}', f))
        if os.path.isfile(idx):
            with open(idx) as fh:
                index = parse_index(fh.read(), s)
            for name, size, _ in index:
                p = os.path.join(d, name)
                if not os.path.isfile(p) or os.path.getsize(p) != size:
                    raise PackError(f"{s}/{name}: missing or size differs from INDEX")
            found[s] = ("chunked-7z", len(index), sum(sz for _, sz, _ in index),
                        os.path.getmtime(idx))
        elif vols:
            want = [f"Genshin-{version}-{s}.7z.{i:03d}" for i in range(1, len(vols) + 1)]
            if vols != want:
                raise PackError(f"{s}: volumes are not contiguous from .001: {vols[:5]}")
            paths = [os.path.join(d, v) for v in vols]
            found[s] = ("multivolume-7z", len(vols), sum(os.path.getsize(p) for p in paths),
                        max(os.path.getmtime(p) for p in paths))
        elif any(re.search(r'\.c\d+\.7z(\.tmp)?$', f) for f in os.listdir(d)):
            raise PackError(f"{s}: has chunks but no INDEX — still being packed?")
    if "game" not in found:
        raise PackError(f"no game/ set (with INDEX or Genshin-{version}-game.7z.001) in {out}")
    layouts = {v[0] for v in found.values()}
    if len(layouts) != 1:
        raise PackError(f"mixed layouts in {out}: {', '.join(sorted(layouts))}")
    order = [s for s in set_names() if s in found]
    created = datetime.datetime.fromtimestamp(max(v[3] for v in found.values()),
                                              datetime.timezone.utc)
    return render_asset_cfg(version, region, layouts.pop(),
                            [(s, found[s][1], found[s][2]) for s in order],
                            created.strftime("%Y-%m-%dT%H:%M:%SZ"))


def write_asset_cfg(out, version, region):
    text = describe_mirror(out, version, region)
    parse_asset_cfg(text, "generated " + ASSET_CFG)          # self-check
    p = os.path.join(out, ASSET_CFG)
    with open(p + ".tmp", "w", newline="\n") as fh:
        fh.write(text)
    os.replace(p + ".tmp", p)
    log(f"wrote {p}")
    return p


# ================================================================= download
def source_official(version, audio, with_videos, verdir, yes):
    """Reuse GenshinManager to pull from the sophon CDN straight into verdir."""
    if not os.path.exists(GM):
        die(f"GenshinManager not found at {GM}")
    cmd = [sys.executable, GM, f"-v={version}", f"-a={audio}"]
    if with_videos:
        cmd.append("--with-videos")
    if yes:
        cmd.append("--yes")
    cmd.append(verdir)
    log("official source -> " + " ".join(cmd[1:]))
    subprocess.run(cmd, check=True)


class Mirror:
    """A custom mirror version folder over HTTP(S) or SSH."""
    def __init__(self, url):
        self.ssh = is_ssh_url(url)
        if not self.ssh and not url.startswith(("http://", "https://")):
            die(f"--url must be http(s)://…, ssh://…, sftp://… or [user@]host:path — got {url!r}")
        self.url = url if url.endswith("/") else url + "/"
        if self.ssh:
            self.host, self.path, self.port = ssh_split(self.url)

    def child(self, rel):
        m = Mirror.__new__(Mirror)
        m.__dict__.update(self.__dict__)
        m.url = self.url + rel.strip("/") + "/"
        if self.ssh:
            m.path = self.path.rstrip("/") + "/" + rel.strip("/") + "/"
        return m

    def where(self, rel=""):
        return (f"{self.host}:{self.path}" if self.ssh else self.url) + rel

    def read(self, rel):
        if self.ssh:
            return ssh_read(self.host, self.path.rstrip("/") + "/" + rel, self.port)
        return http_read(self.url + rel)

    def fetch(self, rel, dest):
        if self.ssh:
            cmd = [need_rsync(), "-aP", "--partial"] + \
                  (["-e", f"ssh -p {self.port}"] if self.port else []) + \
                  [f"{self.host}:{self.path.rstrip('/')}/{rel}", dest]
            subprocess.run(cmd, check=True)
        else:
            download(self.url + rel, dest)


def locate_asset_cfg(url, want_version):
    """The URL is the version folder (holds gameassets.cfg) or, with -v, its parent."""
    m = Mirror(url)
    text = m.read(ASSET_CFG)
    if text is None and want_version:
        if not VERSION_RE.match(want_version):
            die(f"bad version {want_version!r}")
        m = m.child(want_version)
        text = m.read(ASSET_CFG)
    if text is None:
        die(f"no {ASSET_CFG} at {Mirror(url).where()}"
            + (f" (nor {want_version}/{ASSET_CFG})" if want_version else "")
            + " — custom URLs must point at a mirror folder with a valid asset cfg "
              "(the mirror owner can create one with `genshin-patcher.py pack --cfg-only`)")
    return m, parse_asset_cfg(text, m.where(ASSET_CFG))


def _partial_size(dest):
    p = dest + ".part"
    return os.path.getsize(p) if os.path.isfile(p) else 0


def _read_marker(p):
    try:
        with open(p) as fh:
            return fh.read().strip()
    except OSError:
        return None


def _write_marker(p, text):
    with open(p + ".tmp", "w") as fh:
        fh.write(text + "\n")
    os.replace(p + ".tmp", p)


def rmtree(path):
    """shutil.rmtree that clears read-only bits (Windows files, POSIX dirs) and retries,
    but never changes anything outside the tree being removed."""
    if not os.path.lexists(path):
        return
    root = os.path.realpath(path)

    def inside(q):
        rq = os.path.realpath(q)
        return rq == root or rq.startswith(root.rstrip(os.sep) + os.sep)

    def onexc(func, p, exc):
        try:
            for q in (os.path.dirname(p), p):  # read-only file (Windows) or parent (POSIX)
                if inside(q) and os.path.exists(q) and not os.path.islink(q):
                    m = os.lstat(q).st_mode
                    os.chmod(q, m | (stat.S_IRWXU if stat.S_ISDIR(m) else stat.S_IRUSR | stat.S_IWUSR))
            if func in (os.unlink, os.remove, os.rmdir):
                func(p)
            else:                               # os.open / scandir: retry the whole subtree
                shutil.rmtree(p)
        except Exception as e:
            log(f"WARNING: could not remove {p}: {e}")

    shutil.rmtree(path, onexc=onexc)


def download_custom(url, want_version, audio, outdir):
    m, cfg = locate_asset_cfg(url, want_version)
    version = cfg["version"]
    if want_version and want_version != version:
        die(f"mirror {m.where()} holds version {version}, you asked for {want_version}")
    want = parse_audio(audio)
    langs = cfg["languages"] if want is None else want
    missing = [l for l in langs if l not in cfg["languages"]]
    if missing:
        die(f"voice-over(s) not on the mirror: {', '.join(missing)} — available: "
            f"{', '.join(cfg['languages']) or 'none'}")
    log(f"mirror {m.where()}: {GAME_ID} {version} ({cfg['region']}), layout {cfg['layout']}, "
        f"languages {', '.join(cfg['languages']) or 'none'}"
        + (f", packed {cfg['created']}" if cfg["created"] else ""))
    sets = [s for s in cfg["sets"] if s["name"] == "game" or s["name"][6:] in langs]
    # read and cross-check every INDEX before downloading anything
    plans = []
    for s in sets:
        if cfg["layout"] == "chunked-7z":
            text = m.read(f"{s['name']}/INDEX")
            if text is None:
                die(f"{m.where(s['name'] + '/INDEX')} is missing")
            index = parse_index(text, s["name"])
            if len(index) != s["chunks"] or sum(sz for _, sz, _ in index) != s["size"]:
                die(f"{s['name']}/INDEX disagrees with {ASSET_CFG} (chunks/size) — mirror "
                    f"inconsistent; re-run `pack --cfg-only` on it")
            plans.append((s, index))
        else:
            plans.append((s, None))
    total = sum(s["size"] for s in sets)
    log(f"sets: {', '.join(s['name'] for s in sets)}  ({human(total)} to download)")
    outdir = os.path.abspath(outdir)
    verdir = os.path.join(outdir, version)
    os.makedirs(verdir, exist_ok=True)
    # deterministic staging, kept on failure: a re-run reuses .part files and skips every
    # chunk whose .done marker (= its INDEX sha256) says it was already extracted
    stage = os.path.join(outdir, f".gi-dl-{version}")
    try:
        for s, index in plans:
            name = s["name"]
            sd = os.path.join(stage, name)
            os.makedirs(sd, exist_ok=True)
            if index is not None:                # standalone chunks: one at a time
                for i, (cn, size, sha) in enumerate(index, 1):
                    dest = os.path.join(sd, cn)
                    mark = dest + ".done"
                    if _read_marker(mark) == sha:
                        log(f"{name}: chunk {i}/{len(index)} {cn} already extracted, skipping")
                        continue
                    if os.path.isfile(dest) and os.path.getsize(dest) == size and \
                       sha256_file(dest) == sha:
                        log(f"{name}: chunk {i}/{len(index)} {cn} already downloaded")
                    else:
                        part = _partial_size(dest)
                        # the chunk (minus what is already here) + its extracted size
                        # (unknown until it is listed; ~ the chunk for -mx=0 mirrors, more for
                        # compressed ones — extract_archive re-checks with the real size)
                        need_free(sd, max(size - part, 0) + size, f"{name}/{cn}")
                        log(f"{name}: chunk {i}/{len(index)} {cn} ({human(size)})"
                            + (f", resuming at {human(part)}" if part else ""))
                        m.fetch(f"{name}/{cn}", dest)
                        got = os.path.getsize(dest)
                        if got != size:
                            os.remove(dest)
                            die(f"{cn}: size {got} != INDEX {size} — mirror out of date or "
                                f"download broken")
                        if sha256_file(dest) != sha:
                            os.remove(dest)
                            die(f"{cn}: sha256 mismatch — corrupt download (re-run to retry)")
                    extract_archive(dest, verdir)
                    _write_marker(mark, sha)
                    os.remove(dest)
            else:                                # one multi-volume archive, N volumes
                vols = [f"Genshin-{version}-{name}.7z.{i:03d}"
                        for i in range(1, s["chunks"] + 1)]
                mark = os.path.join(sd, ".done")
                if _read_marker(mark) == f"{s['chunks']} {s['size']}":
                    log(f"{name}: already extracted, skipping")
                    continue
                have = sum(os.path.getsize(os.path.join(sd, v)) if
                           os.path.isfile(os.path.join(sd, v)) else
                           _partial_size(os.path.join(sd, v)) for v in vols)
                log(f"{name}: multi-volume set — all {len(vols)} volumes ({human(s['size'])}) "
                    f"must be on disk at once, plus about as much again while extracting")
                need_free(sd, max(s["size"] - have, 0) + s["size"], name)
                for i, v in enumerate(vols, 1):
                    if os.path.isfile(os.path.join(sd, v)) and not m.ssh:
                        continue                 # complete (http renames only when whole)
                    log(f"{name}: volume {i}/{len(vols)} {v}")
                    m.fetch(f"{name}/{v}", os.path.join(sd, v))
                got = sum(os.path.getsize(os.path.join(sd, v)) for v in vols)
                if got != s["size"]:
                    for v in vols:
                        os.remove(os.path.join(sd, v))
                    die(f"{name}: volumes total {got} bytes, {ASSET_CFG} says {s['size']}")
                extract_archive(os.path.join(sd, vols[0]), verdir)
                _write_marker(mark, f"{s['chunks']} {s['size']}")
                for v in vols:
                    os.remove(os.path.join(sd, v))
    except (urllib.error.URLError, http.client.HTTPException, OSError,
            subprocess.CalledProcessError) as e:
        die(f"download/extract failed from {m.where()}: {e}\n[patcher] partial data is kept in "
            f"{stage}; re-run the same command to resume")
    rmtree(stage)
    _flatten_single_subdir(verdir)
    for l in langs:
        d = os.path.join(verdir, "GenshinImpact_Data", "StreamingAssets", "AudioAssets",
                         AUDIO_PACKS[l])
        if not os.path.isdir(d):
            log(f"WARNING: audio-{l} extracted but {d} is missing — check the packaging")
    log("voice-over(s): " + (", ".join(langs) or "none"))
    return verdir, version


def cmd_download(a):
    if a.url:
        if a.with_videos:
            die("--with-videos applies to the official source only")
        verdir, version = download_custom(a.url, a.version, a.audio, a.outdir)
    else:
        version = a.version or "latest"
        if version != "latest" and not VERSION_RE.match(version):
            die(f"bad version {version!r}")
        outdir = os.path.abspath(a.outdir)
        verdir = os.path.join(outdir, version)
        os.makedirs(verdir, exist_ok=True)
        try:
            source_official(version, a.audio, a.with_videos, verdir, a.yes)
        except (OSError, subprocess.CalledProcessError) as e:
            die(f"official download failed: {e}")
        receipt = os.path.join(verdir, ".GenshinManager.json")
        try:
            with open(receipt) as fh:
                real = str(json.load(fh).get("version", ""))
        except (OSError, ValueError):
            real = ""
        if not VERSION_RE.match(real):
            die(f"download finished but {receipt} has no usable version — not writing config.ini")
        if version == "latest":
            target = os.path.join(outdir, real)
            if not os.path.exists(target):
                os.rename(verdir, target)
                verdir = target
                log(f"'latest' resolved to {real}: moved to {verdir}")
            else:
                log(f"'latest' resolved to {real}; {target} exists, leaving files in {verdir}")
        version = real
    if not os.path.exists(os.path.join(verdir, "GenshinImpact.exe")):
        die(f"GenshinImpact.exe not found in {verdir} — download incomplete or bad packaging; "
            f"not writing config.ini")
    write_config_ini(verdir, version)
    log(f"done: clean {version} install at {verdir} (unpatched — use `patch` to patch it)")


# ================================================================= pack (mirror builder)
LANG_DIRS = list(AUDIO_PACKS.items())            # (set suffix, AudioAssets/ folder)
AUDIO_REL = "GenshinImpact_Data/StreamingAssets/AudioAssets"
PACK_EXCLUDE = {".GenshinManager.json", "config.ini", LAUNCH_CFG}
PATCH_MARKER = b"127.0.0.1:8088"                 # the LunaGC Astrolabe patch's dispatch URL


class PackError(Exception):
    pass


def parse_size(txt):
    """'2G', '500M', '1.5GiB', '1048576' -> bytes (IEC, 1K = 1024)."""
    m = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*([KMGTP]?)(?:i?B)?\s*', str(txt), re.I)
    if not m:
        raise argparse.ArgumentTypeError(f"bad size '{txt}' (use e.g. 2G, 500M)")
    mult = 1024 ** " KMGTP".index((m.group(2) or " ").upper())
    return int(float(m.group(1)) * mult)


def parse_level(txt):
    if not re.fullmatch(r'[0-9]', str(txt).strip()):
        raise argparse.ArgumentTypeError(f"bad level '{txt}' (0-9)")
    return int(txt)


def pack_set_of(rel):
    """Game-root-relative path -> set name ('game', 'audio-<Lang>') or None (excluded)."""
    if rel in PACK_EXCLUDE:
        return None
    for lang, folder in LANG_DIRS:
        if rel == f"{AUDIO_REL}/{folder}" or rel.startswith(f"{AUDIO_REL}/{folder}/") or \
           rel == f"Audio_{folder}_pkg_version":
            return f"audio-{lang}"
    return "game"


def pack_check_source(src, exe_packed=False):
    """Region + unpatched check, done on every run before anything can be deleted.
    exe_packed: GenshinImpact.exe is in a finished chunk (may already be deleted)."""
    if os.path.exists(os.path.join(src, "YuanShen.exe")):
        raise PackError("this is a CN (YuanShen) install — only global builds are supported")
    if not exe_packed and not os.path.exists(os.path.join(src, "GenshinImpact.exe")):
        raise PackError(f"{src} has no GenshinImpact.exe — not a game root")
    dll = os.path.join(src, "GenshinImpact_Data", "Plugins", "Astrolabe.dll")
    if os.path.isfile(dll):
        with open(dll, "rb") as fh:
            if PATCH_MARKER in fh.read():
                raise PackError(f"{dll} is the LunaGC patch DLL — mirrors must be unpatched "
                                f"(restore Astrolabe.dll.orig first)")
    return "global"


def pack_make_plan(src, plan, version, chunk, level):
    """Walk src once and cut each set into chunks by cumulative size. Written to
    plan.tmp then renamed, so a half-written plan is never reused."""
    region = pack_check_source(src)
    tmp = plan + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    entries, odd = [], []                        # (rel, size | "D")
    for root, dirs, files in os.walk(src):
        for name in dirs + files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, src).replace(os.sep, "/")
            if os.path.islink(full):
                odd.append(rel); continue
            if name in files:
                if not os.path.isfile(full):
                    odd.append(rel); continue
                entries.append((rel, os.path.getsize(full)))
            elif not os.listdir(full):
                entries.append((rel, "D"))       # empty dir: archive it explicitly
    if odd:
        raise PackError("source has symlinks/special files, refusing: " + ", ".join(odd[:5]))
    if any(c in rel for rel, _ in entries for c in "*?\r\n"):
        raise PackError("paths containing * ? CR or LF are not supported by 7z list files")
    sets = {}
    for rel, size in sorted(entries):
        s = pack_set_of(rel)
        if s:
            sets.setdefault(s, []).append([rel, size])
    if not sets:
        raise PackError(f"nothing to pack in {src}")
    for s, items in sets.items():
        chunks, cur, cur_b = [], [], 0
        for rel, size in items:
            b = 0 if size == "D" else size
            if cur and cur_b + b > chunk:
                chunks.append(cur); cur, cur_b = [], 0
            cur.append([rel, size]); cur_b += b
        if cur:
            chunks.append(cur)
        os.makedirs(os.path.join(tmp, s))
        for i, c in enumerate(chunks, 1):
            with open(os.path.join(tmp, s, f"c{i:03d}.json"), "w") as fh:
                json.dump(c, fh)
    with open(os.path.join(tmp, "META.json"), "w") as fh:
        json.dump({"version": version, "chunk": chunk, "src": src, "region": region,
                   "unpatched": True, "level": level}, fh)
    os.rename(tmp, plan)


def pack_archive_listing(arc, crc=False):
    """7z l -slt -> {path: size | 'D'} ('/' separators on every OS); crc=True gives
    {path: (size | 'D', crc | None)}."""
    try:
        text = list_archive(arc)
    except OSError as e:
        raise PackError(str(e))
    return slt_listing(text, crc=crc)


def crc32_file(p):
    c = 0
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            c = zlib.crc32(b, c)
    return c


def pack_check_against_archive(src, items, arc, tag):
    """Before deleting sources: every planned file still present in src must be in the
    archive with the same size (and CRC, when 7z lists one). Raises on any mismatch, so a
    chunk's sources are deleted all-or-nothing."""
    got = pack_archive_listing(arc, crc=True)
    bad = []
    for rel, size in items:
        full = os.path.join(src, rel)
        if size == "D" or not os.path.lexists(full):
            continue
        a = got.get(rel)
        if os.path.islink(full) or not os.path.isfile(full) or a is None or a[0] != size \
           or os.path.getsize(full) != size:
            bad.append(rel)
        elif a[1] is not None and crc32_file(full) != a[1]:
            bad.append(rel)
    if bad:
        raise PackError(f"{tag}: source files differ from {os.path.basename(arc)} (not in it, "
                        f"other size or CRC): {', '.join(bad[:5])} — refusing to delete any "
                        f"source of this chunk")


def pack_delete_verified(src, items, arc, tag):
    pack_check_against_archive(src, items, arc, tag)
    pack_delete_sources(src, items)


def pack_verify(arc, items, logf):
    """7z t (CRCs) + the listing must equal the chunk's plan exactly."""
    with open(logf, "ab") as lf:
        if subprocess.run([sevenzip(), "t", "-bd", arc], stdout=lf, stderr=lf,
                          env=_7z_env()).returncode != 0:
            raise PackError(f"7z t failed for {os.path.basename(arc)} (see {logf})")
    want = {rel: size for rel, size in items}
    got = pack_archive_listing(arc)
    if got != want:
        miss = sorted(set(want) - set(got))[:5]
        extra = sorted(set(got) - set(want))[:5]
        diff = sorted(k for k in set(want) & set(got) if want[k] != got[k])[:5]
        with open(logf, "a") as lf:
            lf.write(f"listing mismatch: missing={miss} extra={extra} size-differs={diff}\n")
        raise PackError(f"listing of {os.path.basename(arc)} does not match the plan "
                        f"(missing {miss}, extra {extra}, size differs {diff})")


def pack_delete_sources(src, items):
    for rel, size in items:
        if size != "D":
            try:
                os.remove(os.path.join(src, rel))
            except FileNotFoundError:
                pass
    for rel, size in items:
        if size == "D":
            try:
                os.rmdir(os.path.join(src, rel))
            except OSError:
                pass


def sevenzip_add_args(level, threads=None):
    """`7z a` compression switches. Level 0 = store (Copy); 1-9 = 7z's default method for
    that level (LZMA2, plus BCJ2 for executables). -mmt stays 7z's default unless threads."""
    return [f"-mx={level}"] + ([f"-mmt={threads}"] if threads else [])


def pack(src, out, version, chunk, min_free, delete_source, level=9):
    """Pack an install into OUT/<set>/Genshin-<ver>-<set>.cNNN.7z + INDEX + SHA256SUMS
    + gameassets.cfg. Resumable: the plan is made once; finished chunks are skipped."""
    if not sevenzip(required=False):
        raise PackError("`7z` not found (install p7zip-full / 7zip)")
    if not os.path.isdir(src):
        raise PackError(f"not a directory: {src}")
    if not VERSION_RE.match(version):
        raise PackError(f"bad version '{version}' (pass -v X.Y.Z)")
    src = os.path.realpath(src)
    out = os.path.realpath(out)
    if (out + os.sep).startswith(src + os.sep) or (src + os.sep).startswith(out + os.sep):
        raise PackError("SRC_DIR and OUT_DIR must not contain each other")
    if not os.path.exists(os.path.join(out, ".plan")):
        pack_check_source(src)                   # refuse early, before OUT_DIR is created
    os.makedirs(out, exist_ok=True)
    plan = os.path.join(out, ".plan")
    lock = os.path.join(out, ".lock")
    try:
        os.mkdir(lock)
    except FileExistsError:
        raise PackError(f"another pack run holds {lock} (remove it if none is running)")
    try:
        _pack_locked(src, out, plan, version, chunk, min_free, delete_source, level)
    finally:
        os.rmdir(lock)


def _pack_locked(src, out, plan, version, chunk, min_free, delete_source, level):
    meta_f = os.path.join(plan, "META.json")
    if os.path.exists(meta_f):
        with open(meta_f) as fh:
            meta = json.load(fh)
        if meta["version"] != version:
            raise PackError(f"existing plan in {plan} is for version {meta['version']}, not {version}")
        if os.path.realpath(meta.get("src") or "") != src:
            raise PackError(f"existing plan in {plan} was made for SRC_DIR {meta.get('src')!r}, "
                            f"not {src} — use the same SRC_DIR or a new OUT_DIR")
        if meta["chunk"] != chunk:
            log(f"note: reusing the existing plan (chunk {human(meta['chunk'])}); --chunk ignored")
        # plans from patcher 2.0 have no level: their chunks were stored (-mx=0)
        if meta.get("level", 0) != level:
            log(f"note: the existing plan was started with --level {meta.get('level', 0)}; "
                f"keeping it so the chunks don't mix levels (--level {level} ignored — use "
                f"`repack` afterwards to change it)")
        log(f"resuming with existing plan {plan}")
    else:
        if os.path.exists(plan):
            raise PackError(f"{plan} exists without META.json — inspect/remove it")
        log(f"planning {src} (chunk {human(chunk)}) ...")
        pack_make_plan(src, plan, version, chunk, level)
        log(f"plan written to {plan}")
        with open(meta_f) as fh:
            meta = json.load(fh)
    region = meta.get("region", "global")        # plans from patcher < 2.0 have no region
    level = meta.get("level", 0)

    sets = sorted(d for d in os.listdir(plan) if os.path.isdir(os.path.join(plan, d)))
    sets.sort(key=lambda s: s != "game")         # game first, then audio-* alphabetically
    chunks = {}
    for s in sets:
        chunks[s] = []
        for f in sorted(x for x in os.listdir(os.path.join(plan, s)) if x.endswith(".json")):
            with open(os.path.join(plan, s, f)) as fh:
                chunks[s].append((f[:-5], json.load(fh)))
    size_of = lambda items: sum(sz for _, sz in items if sz != "D")
    total = sum(size_of(i) for s in sets for _, i in chunks[s])
    done_b = sum(size_of(i) for s in sets for c, i in chunks[s]
                 if os.path.exists(os.path.join(plan, s, c + ".done")))
    exe_packed = any(r == "GenshinImpact.exe" for s in sets for c, i in chunks[s]
                     if os.path.exists(os.path.join(plan, s, c + ".done")) for r, _ in i)
    pack_check_source(src, exe_packed)           # every run, also when resuming
    log(f"sets: {' '.join(sets)}   total {human(total)}, already done {human(done_b)}"
        f"   level={level}   delete-source={'yes' if delete_source else 'no'}")

    for s in sets:
        os.makedirs(os.path.join(out, s), exist_ok=True)
        n = len(chunks[s])
        for c, items in chunks[s]:
            pdir = os.path.join(plan, s)
            done_f, logf = os.path.join(pdir, c + ".done"), os.path.join(pdir, c + ".log")
            name = f"Genshin-{version}-{s}.{c}.7z"
            arc = os.path.join(out, s, name)
            tmp = arc + ".tmp"
            b = size_of(items)
            nfiles = sum(1 for _, sz in items if sz != "D")
            tag = f"{s} {c[1:]}/{n:03d} ({nfiles} files, {human(b)})"
            if os.path.exists(done_f):
                # packed earlier (perhaps without --delete-source): free its sources now
                if delete_source and any(os.path.lexists(os.path.join(src, r))
                                         for r, _ in items):
                    with open(done_f) as fh:
                        dsize = int(fh.read().split()[1])
                    if not os.path.isfile(arc) or os.path.getsize(arc) != dsize:
                        raise PackError(f"{tag}: marked done but {name} is missing or its "
                                        f"size changed; not deleting its sources")
                    log(f"{tag}: done earlier; checking its sources against {name}")
                    pack_delete_verified(src, items, arc, tag)
                    log(f"{tag}: deleted its sources")
                else:
                    log(f"{tag}: done, skipping")
                continue
            open(logf, "w").close()
            if os.path.exists(arc):
                # finalised archive, but the run stopped before the marker: re-verify
                log(f"{tag}: finished archive without marker, re-verifying")
                pack_verify(arc, items, logf)
            else:
                for rel, sz in items:            # every planned source, planned size
                    full = os.path.join(src, rel)
                    if sz == "D":
                        if not os.path.isdir(full):
                            raise PackError(f"{tag}: planned dir missing: {rel}")
                    elif not os.path.isfile(full):
                        raise PackError(f"{tag}: planned file missing: {rel}")
                    elif os.path.getsize(full) != sz:
                        raise PackError(f"{tag}: size changed since planning: {rel}")
                free = shutil.disk_usage(out).free
                if free < min_free + b:
                    raise PackError(
                        f"{tag}: not enough space on {out}: {human(free)} free, need "
                        f"{human(min_free + b)} (min-free {human(min_free)} + chunk). Free "
                        f"space or lower --min-free, then re-run.")
                if os.path.exists(tmp):
                    os.remove(tmp)               # never let `7z a` update a stale archive
                listf = os.path.join(pdir, c + ".list")
                with open(listf, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write("".join(rel + "\n" for rel, _ in items))
                log(f"{tag}: archiving -> {s}/{name}")
                with open(logf, "ab") as lf:
                    rc = subprocess.run([sevenzip(), "a", "-t7z", *sevenzip_add_args(level),
                                         "-scsUTF-8", "-bd", "-y", tmp, "@" + listf], cwd=src,
                                        stdout=lf, stderr=lf, env=_7z_env()).returncode
                if rc != 0:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                    raise PackError(f"{tag}: 7z a failed (exit {rc}, see {logf}); sources untouched")
                log(f"{tag}: testing")
                try:
                    pack_verify(tmp, items, logf)
                except PackError:
                    os.remove(tmp)
                    raise
                os.replace(tmp, arc)
            sha = sha256_file(arc)
            if delete_source:
                log(f"{tag}: verified, checking sources against it and deleting them")
                pack_delete_verified(src, items, arc, tag)
            with open(done_f + ".tmp", "w") as fh:
                fh.write(f"{name} {os.path.getsize(arc)} {sha}\n")
            os.replace(done_f + ".tmp", done_f)
            done_b += b
            log(f"{tag}: done   [overall {human(done_b)} / {human(total)}]")
        idx = os.path.join(out, s, "INDEX")
        with open(idx + ".tmp", "w") as fh:
            for c, _ in chunks[s]:
                with open(os.path.join(plan, s, c + ".done")) as d:
                    fh.write(d.read())
        os.replace(idx + ".tmp", idx)
        log(f"{s}: complete, {n} chunk(s), INDEX written")

    write_sha256sums(out, sets)
    write_asset_cfg(out, version, region)
    if delete_source:
        for root, dirs, files in os.walk(src, topdown=False):
            if root != src and not os.listdir(root):
                os.rmdir(root)
        left = [x for x in os.listdir(src) if x not in PACK_EXCLUDE]
        if left:
            log(f"WARNING: unexpected leftovers in {src}: {', '.join(left[:5])}")
    log(f"all sets complete: {out}  (SHA256SUMS + {ASSET_CFG} written). Remove {plan} before "
        f"publishing — it holds file lists, logs and the source path.")


def write_sha256sums(out, sets):
    """OUT/SHA256SUMS from the sets' INDEX files (sets in pack order: game, audio-* a-z)."""
    sums = os.path.join(out, "SHA256SUMS")
    with open(sums + ".tmp", "w") as fh:
        for s in sets:
            with open(os.path.join(out, s, "INDEX")) as ix:
                for line in ix:
                    if line.strip():
                        nm, _, h = line.split()
                        fh.write(f"{h}  {s}/{nm}\n")
    os.replace(sums + ".tmp", sums)


# ---------------------------------------------------------------- repack (recompress in place)
REPACK_DIR = ".repack"


def chunk_methods(entries):
    """'stored' (every non-empty file is Copy), 'compressed' (every one uses LZMA/LZMA2/…,
    no Copy), 'mixed', or 'empty'. The dictionary size in Method depends on the data size and
    the 7z version, so the exact level can't be read back from an archive."""
    kinds = set()
    for e in entries:
        m = e.get("Method", "").strip()
        if slt_is_dir(e) or not m:
            continue
        kinds.add("stored" if m.split() == ["Copy"] else
                  "compressed" if "Copy" not in m.split() else "mixed")
    if not kinds:
        return "empty"
    return kinds.pop() if len(kinds) == 1 else "mixed"


def mirror_sets(out):
    """Chunked sets of a packed folder in pack order (game, then audio-* a-z), each with its
    parsed INDEX. Refuses sets that have chunks but no INDEX (pack still running)."""
    sets = []
    for s in set_names():
        d = os.path.join(out, s)
        if not os.path.isdir(d):
            continue
        idx = os.path.join(d, "INDEX")
        if os.path.isfile(idx):
            with open(idx) as fh:
                text = fh.read()
            try:
                sets.append((s, parse_index(text, s)))
            except SystemExit:
                raise PackError(f"{s}/INDEX is malformed")
        elif any(re.search(r'\.c\d+\.7z(\.tmp)?$', f) for f in os.listdir(d)):
            raise PackError(f"{s}: has chunks but no INDEX — still being packed?")
        elif any(re.search(r'\.7z\.\d{3}$', f) for f in os.listdir(d)):
            raise PackError(f"{s}: multi-volume layout — repack handles chunked-7z mirrors only")
    if not any(s == "game" for s, _ in sets):
        raise PackError(f"no game/INDEX in {out} — not a chunked mirror made by `pack`")
    sets.sort(key=lambda x: (x[0] != "game", x[0]))
    return sets


def write_index(out, s, index):
    idx = os.path.join(out, s, "INDEX")
    text = "".join(f"{name} {size} {sha}\n" for name, size, sha in index)
    with open(idx) as fh:
        if fh.read() == text:
            return                               # unchanged: keep its mtime (cfg 'created')
    with open(idx + ".tmp", "w") as fh:
        fh.write(text)
    os.replace(idx + ".tmp", idx)


def repack_version(out, version):
    if version:
        return version
    try:
        with open(os.path.join(out, ASSET_CFG)) as fh:
            m = re.search(r'^\s*version\s*=\s*(\S+)\s*$', fh.read(), re.M)
        if m and VERSION_RE.match(m.group(1)):
            return m.group(1)
    except OSError:
        pass
    return os.path.basename(out)


def repack(out, version, level=9, min_free=5 << 30, threads=None, force=False):
    """Recompress every chunk of a chunked mirror at `level`, in place, one at a time.
    Resumable (state in OUT/.repack/); a failure leaves the current chunk untouched."""
    if not sevenzip(required=False):
        raise PackError("`7z` not found (install p7zip-full / 7zip)")
    out = os.path.realpath(out)
    if not os.path.isdir(out):
        raise PackError(f"not a directory: {out}")
    version = repack_version(out, version)
    if not VERSION_RE.match(version):
        raise PackError(f"can't tell the version of {out} — pass -v X.Y.Z")
    if not 0 <= level <= 9:
        raise PackError("--level must be 0-9")
    lock = os.path.join(out, ".lock")
    try:
        os.mkdir(lock)
    except FileExistsError:
        raise PackError(f"another pack/repack run holds {lock} (remove it if none is running)")
    try:
        _repack_locked(out, version, level, min_free, threads, force)
    finally:
        os.rmdir(lock)


def _repack_locked(out, version, level, min_free, threads, force):
    if os.path.exists(os.path.join(out, ".plan")):
        raise PackError(f"{out}/.plan exists. If that pack finished, delete .plan (it is only "
                        f"a resume aid and must not be published); a later `pack` resume would "
                        f"rewrite INDEX from its pre-repack hashes. If it did not finish, "
                        f"finish it first.")
    sets = mirror_sets(out)
    state = os.path.join(out, REPACK_DIR)
    os.makedirs(state, exist_ok=True)
    meta_f = os.path.join(state, "META.json")
    if os.path.exists(meta_f):
        with open(meta_f) as fh:
            meta = json.load(fh)
        if meta.get("level") != level:
            log(f"note: this repack was started with --level {meta.get('level')}; keeping it "
                f"so the chunks don't mix levels (--level {level} ignored)")
            level = meta.get("level")
        log(f"resuming repack (state in {state})")
    else:
        with open(meta_f + ".tmp", "w") as fh:
            json.dump({"version": version, "level": level}, fh)
        os.replace(meta_f + ".tmp", meta_f)
    region = "global"
    work = os.path.join(state, "work")
    nall = sum(len(ix) for _, ix in sets)
    before = sum(sz for _, ix in sets for _, sz, _ in ix)
    log(f"repacking {out} ({GAME_ID} {version}): {nall} chunk(s), {human(before)}, "
        f"target level {level}" + (f", {threads} thread(s)" if threads else ""))
    k = 0
    for si, (s, index) in enumerate(sets):
        sdir = os.path.join(state, s)
        os.makedirs(sdir, exist_ok=True)
        for i, (name, isize, isha) in enumerate(index):
            k += 1
            tag = f"{s}/{name} [{k}/{nall}]"
            arc = os.path.join(out, s, name)
            done_f = os.path.join(sdir, name + ".done")
            pend_f = os.path.join(sdir, name + ".pending")
            new = repack_chunk(arc, tag, isize, isha, level, min_free, threads, force,
                               done_f, pend_f, work, os.path.join(sdir, name + ".log"))
            if new != (isize, isha):
                index[i] = (name, *new)
                # keep the mirror self-consistent after every replaced chunk
                write_index(out, s, index)
                write_sha256sums(out, [x for x, _ in sets])
                write_asset_cfg(out, version, region)
    for s, index in sets:
        write_index(out, s, index)
    write_sha256sums(out, [x for x, _ in sets])
    cfg = write_asset_cfg(out, version, region)
    with open(cfg) as fh:
        parse_asset_cfg(fh.read(), cfg)
    rmtree(state)
    after = sum(sz for _, ix in sets for _, sz, _ in ix)
    log(f"repack complete: {human(before)} -> {human(after)} (level {level}); INDEX, "
        f"SHA256SUMS and {ASSET_CFG} rewritten, {REPACK_DIR}/ removed")


def repack_chunk(arc, tag, isize, isha, level, min_free, threads, force, done_f, pend_f,
                 work, logf):
    """One chunk. Returns its (size, sha256) afterwards (unchanged when skipped)."""
    name = os.path.basename(arc)
    if not os.path.isfile(arc):
        raise PackError(f"{tag}: missing")
    cur = os.path.getsize(arc)
    d = (_read_marker(done_f) or "").split()
    if len(d) == 3 and d[0] == str(level) and int(d[1]) == cur:
        log(f"{tag}: already at level {level}, skipping")
        return int(d[1]), d[2]
    p = (_read_marker(pend_f) or "").split()
    if len(p) == 3 and p[0] == str(level) and int(p[1]) == cur \
       and sha256_file(arc) == p[2]:
        _write_marker(done_f, " ".join(p))       # replaced, but stopped before the marker
        os.remove(pend_f)
        log(f"{tag}: replaced in an earlier run, marking done")
        return int(p[1]), p[2]
    if os.path.exists(pend_f):
        os.remove(pend_f)
    if cur != isize or sha256_file(arc) != isha:
        raise PackError(f"{tag}: does not match its INDEX entry (size/sha256) — mirror "
                        f"inconsistent; not touching it")
    try:
        text = list_archive(arc)
    except OSError as e:
        raise PackError(str(e))
    entries = slt_entries(text)
    bad = archive_problems(entries)
    if bad:
        raise PackError(f"{tag}: unsafe entries in the archive: "
                        + ", ".join(f"{n!r} ({w})" for n, w in bad[:5]))
    kind = chunk_methods(entries)
    if not force and (kind == "empty" or (kind == "stored" and level == 0)
                      or (kind == "compressed" and level > 0)):
        log(f"{tag}: already {kind}" + (" (exact level unknown; --force recompresses)"
                                        if kind == "compressed" else "") + ", skipping")
        _write_marker(done_f, f"{level} {isize} {isha}")
        return isize, isha
    old = slt_listing(text, crc=True)
    paths = sorted(old)
    if any(c in x for x in paths for c in "*?\r\n"):
        raise PackError(f"{tag}: entry names with * ? CR or LF can't go through a 7z list file")
    usize = sum(sz for sz, _ in old.values() if sz != "D")
    need = max(2 * isize, isize + usize) + min_free
    free = shutil.disk_usage(os.path.dirname(arc)).free
    if free < need:
        raise PackError(f"{tag}: not enough space: {human(free)} free, need {human(need)} "
                        f"(extracted copy + new archive + min-free {human(min_free)}). Free "
                        f"space or lower --min-free, then re-run.")
    tmp = arc + ".tmp"
    ok = False
    try:
        rmtree(work)
        os.makedirs(work)
        if os.path.exists(tmp):
            os.remove(tmp)                       # never let `7z a` update a stale archive
        open(logf, "w").close()
        log(f"{tag}: extracting ({human(usize)})")
        with open(logf, "ab") as lf:
            rc = subprocess.run([sevenzip(), "x", "-y", "-bd", f"-o{work}", arc], stdout=lf,
                                stderr=lf, env=_7z_env()).returncode
        if rc != 0:
            raise PackError(f"{tag}: 7z x failed (exit {rc}, see {logf})")
        listf = work + ".list"
        with open(listf, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("".join(x + "\n" for x in paths))
        log(f"{tag}: compressing at level {level}")
        with open(logf, "ab") as lf:
            rc = subprocess.run([sevenzip(), "a", "-t7z", *sevenzip_add_args(level, threads),
                                 "-scsUTF-8", "-bd", "-y", tmp, "@" + listf], cwd=work,
                                stdout=lf, stderr=lf, env=_7z_env()).returncode
        if rc != 0:
            raise PackError(f"{tag}: 7z a failed (exit {rc}, see {logf})")
        with open(logf, "ab") as lf:
            rc = subprocess.run([sevenzip(), "t", "-bd", tmp], stdout=lf, stderr=lf,
                                env=_7z_env()).returncode
        if rc != 0:
            raise PackError(f"{tag}: 7z t failed for the new archive (see {logf})")
        got = pack_archive_listing(tmp, crc=True)
        if got != old:
            miss = sorted(set(old) - set(got))[:5]
            extra = sorted(set(got) - set(old))[:5]
            diff = sorted(x for x in set(old) & set(got) if old[x] != got[x])[:5]
            raise PackError(f"{tag}: new listing differs from the old one (missing {miss}, "
                            f"extra {extra}, size/CRC differs {diff}) — not replacing")
        nsize, nsha = os.path.getsize(tmp), sha256_file(tmp)
        _write_marker(pend_f, f"{level} {nsize} {nsha}")
        os.replace(tmp, arc)
        _write_marker(done_f, f"{level} {nsize} {nsha}")
        os.remove(pend_f)
        ok = True
        log(f"{tag}: {human(isize)} -> {human(nsize)}")
        return nsize, nsha
    finally:
        if not ok and os.path.exists(tmp):
            os.remove(tmp)
        rmtree(work)
        if os.path.exists(work + ".list"):
            os.remove(work + ".list")


def cmd_repack(a):
    if a.threads is not None and a.threads < 1:
        die("--threads must be >= 1")
    try:
        repack(a.out_dir, a.version, a.level, a.min_free, a.threads, a.force)
    except (PackError, OSError, subprocess.SubprocessError) as e:
        die(f"{e}\n[patcher] stopped; the chunk being worked on is untouched. Fix the cause "
            f"and re-run the same command to resume.")


def cmd_pack(a):
    if a.cfg_only:
        if len(a.dirs) != 1:
            die("usage: pack --cfg-only OUT_DIR [-v VER]")
        out = os.path.realpath(a.dirs[0])
        if not os.path.isdir(out):
            die(f"not a directory: {out}")
        version = a.version or os.path.basename(out)
        if not VERSION_RE.match(version):
            die(f"can't tell the version from {out} — pass -v X.Y.Z")
        log(f"describing {out} as {GAME_ID} {version} (asserting unpatched = true: the "
            f"chunks are not inspected)")
        try:
            write_asset_cfg(out, version, "global")
        except (PackError, OSError) as e:
            die(str(e))
        return
    if len(a.dirs) != 2:
        die("usage: pack SRC_DIR OUT_DIR [options]   or   pack --cfg-only OUT_DIR")
    src, out = a.dirs
    version = a.version or os.path.basename(os.path.realpath(src).rstrip(os.sep))
    if a.chunk <= 0:
        die("--chunk must be > 0")
    try:
        pack(src, out, version, a.chunk, a.min_free, a.delete_source, a.level)
    except (PackError, OSError, subprocess.SubprocessError) as e:
        die(f"{e}\n[patcher] stopped; fix the cause and re-run the same command to resume.")


# ================================================================= patch
DISPATCH_LISTEN = "127.0.0.1:8088"   # hardcoded in the astrolabe-dll patch (http://127.0.0.1:8088)
PATCH_TYPES = {"astrolabe-dll"}
PLACEHOLDERS = ("repo", "server", "stage", "game", "install", "tools")
SRC_PREFIXES = ("repo", "server", "stage")
# HoYo binaries a patch repo must never ship (checked on every destination name)
HOYO_BINARIES = {"genshinimpact.exe", "yuanshen.exe", "unityplayer.dll", "mhypbase.dll",
                 "hoyokprotect.sys", "mhyprot2.sys", "mhyprot3.sys", "rtlbase.dll"}


def hoyo_file(rel):
    """HoYo files a patch repo must never ship: game binaries and the security payload."""
    parts = rel.lower().split("/")
    return parts[-1] in HOYO_BINARIES or "secfile" in parts or \
        bool(re.fullmatch(r'osrel.*\.bin', parts[-1]))


def check_rel(rel, what):
    """A cfg path must be relative and stay inside its base: no absolute paths, drive
    letters, backslashes, '..' components or NULs."""
    if not rel or "\0" in rel or "\\" in rel or rel.startswith(("/", "~")) or \
       re.match(r'^[A-Za-z]:', rel) or os.path.isabs(rel) or \
       any(p in ("..", "") for p in rel.split("/")[:-1]) or rel.split("/")[-1] in ("..", "."):
        die(f"{what}: path {rel!r} must be relative and stay inside its directory")
    return rel


def contained(base, rel, what):
    """Join and verify with realpath that the result (incl. symlinks) stays under base."""
    check_rel(rel, what)
    p = os.path.join(base, *rel.split("/"))
    rb, rp = os.path.realpath(base), os.path.realpath(p)
    if rp != rb and not rp.startswith(rb.rstrip(os.sep) + os.sep):
        die(f"{what}: {rel!r} resolves outside {base} (symlink?) — refusing")
    return p


def parse_src(spec, what):
    m = re.fullmatch(r'(\w+):(.+)', spec.strip())
    if not m or m.group(1) not in SRC_PREFIXES:
        die(f"{what}: source {spec!r} must start with repo:, server: or stage: "
            f"(nothing is ever downloaded from a cfg URL)")
    check_rel(m.group(2), what)
    return m.group(1), m.group(2)


def check_commands(text, what):
    cmds = [l.strip() for l in (text or "").splitlines() if l.strip()]
    for c in cmds:
        for name in re.findall(r'\{([^{}]*)\}', c):
            if name not in PLACEHOLDERS:
                die(f"{what}: unknown placeholder {{{name}}} in {c!r} "
                    f"(allowed: {', '.join('{' + p + '}' for p in PLACEHOLDERS)})")
        if re.sub(r'\{(?:' + "|".join(PLACEHOLDERS) + r')\}', "", c).count("{") or \
           re.sub(r'\{(?:' + "|".join(PLACEHOLDERS) + r')\}', "", c).count("}"):
            die(f"{what}: stray brace in {c!r}")
    return cmds


def check_git_url(url, what):
    u = url.strip()
    if u.startswith("-") or "::" in u:
        die(f"{what}: refusing git URL {u!r}")
    if u.startswith(("https://", "file://")):
        return u
    if "://" in u or is_ssh_url(u):
        die(f"{what}: only https://, file:// or a local path are allowed, got {u!r}")
    if os.path.isdir(u):
        return os.path.abspath(u)
    die(f"{what}: {u!r} is not an https:// URL, file:// URL or existing local directory")


def check_ref(ref, what):
    if ref is None:
        return None
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._/\-]*', ref) or ".." in ref or \
       ref.endswith((".", "/", ".lock")):
        die(f"{what}: bad git ref {ref!r}")
    return ref


def parse_hostport(s, what):
    m = re.fullmatch(r'\[([0-9A-Fa-f:.]+)\]:(\d{1,5})|([A-Za-z0-9.\-]+):(\d{1,5})', (s or "").strip())
    if not m:
        die(f"{what}: expected HOST:PORT (or [IPv6]:PORT), got {s!r}")
    host = m.group(1) or m.group(3)
    port = int(m.group(2) or m.group(4))
    if not 0 < port < 65536 or host.startswith("-"):
        die(f"{what}: bad HOST:PORT {s!r}")
    return (f"[{host}]" if m.group(1) else host) + f":{port}"


def load_patch_cfg(path):
    where = PATCH_CFG
    with open(path, encoding="utf-8") as fh:
        cp = ini_read(fh.read(), where)
    check_schema(cp, "patcher", where)
    for s in cp.sections():
        if s not in ("patcher", "server", "patch:windows", "patch:linux", "linux"):
            die(f"{where}: unknown section [{s}]")
    p = cp["patcher"]
    check_keys(p, ("schema", "name", "game", "region", "client_versions", "patch_type",
                   "dispatch_default"),
               ("name", "game", "region", "client_versions", "patch_type"), where)
    cfg = {"name": p["name"].strip(), "game": p["game"].strip(), "region": p["region"].strip(),
           "client_versions": split_list(p["client_versions"]),
           "patch_type": p["patch_type"].strip(),
           "dispatch_default": parse_hostport(p.get("dispatch_default", DISPATCH_LISTEN),
                                              f"{where} dispatch_default"),
           "server": None, "platforms": {}}
    for v in cfg["client_versions"]:
        if not VERSION_RE.match(v):
            die(f"{where}: bad client version {v!r}")
    if cfg["patch_type"] not in PATCH_TYPES:
        die(f"{where}: patch_type {cfg['patch_type']!r} not supported "
            f"(known: {', '.join(sorted(PATCH_TYPES))}) — update the patcher?")
    if cp.has_section("server"):
        s = cp["server"]
        check_keys(s, ("repo", "ref", "resources_repo", "resources_ref", "resources_dir",
                       "java", "build", "artifact", "mongo_port", "config_set"),
                   ("repo", "ref", "artifact"), where)   # artifact: what run-server starts
        srv = {"repo": check_git_url(s["repo"], f"{where} [server] repo"),
               "ref": check_ref(s["ref"].strip(), f"{where} [server] ref"),
               "resources_repo": None, "resources_ref": None, "resources_dir": None,
               "java": None, "build": check_commands(s.get("build"), f"{where} [server] build"),
               "artifact": None, "mongo_port": 27017,
               "config_set": parse_config_set(s.get("config_set", ""), f"{where} [server]")}
        if s.get("mongo_port", "").strip():
            mp = s["mongo_port"].strip()
            if not mp.isdigit() or not 0 < int(mp) < 65536:
                die(f"{where}: [server] mongo_port must be a port number")
            srv["mongo_port"] = int(mp)
        if s.get("resources_repo", "").strip():
            srv["resources_repo"] = check_git_url(s["resources_repo"],
                                                  f"{where} [server] resources_repo")
            srv["resources_ref"] = check_ref(s.get("resources_ref", "").strip() or None,
                                             f"{where} [server] resources_ref")
            srv["resources_dir"] = check_rel(s.get("resources_dir", "resources").strip(),
                                             f"{where} [server] resources_dir")
        elif s.get("resources_ref", "").strip() or s.get("resources_dir", "").strip():
            die(f"{where}: resources_ref/resources_dir need resources_repo")
        if s.get("java", "").strip():
            if not s["java"].strip().isdigit():
                die(f"{where}: [server] java must be a major version number")
            srv["java"] = int(s["java"])
        if s.get("artifact", "").strip():
            srv["artifact"] = check_rel(s["artifact"].strip(), f"{where} [server] artifact")
        cfg["server"] = srv
    for plat in ("windows", "linux"):
        sec = f"patch:{plat}"
        if not cp.has_section(sec):
            continue
        s = cp[sec]
        w = f"{where} [{sec}]"
        check_keys(s, ("build", "files", "sha256", "tools"), ("files",), where)
        files = []
        for ent in split_list(s["files"]):
            if "->" not in ent:
                die(f"{w}: files entry {ent!r} must be '<prefix>:<src> -> <dest>'")
            src, dest = (x.strip() for x in ent.split("->", 1))
            kind, rel = parse_src(src, w)
            check_rel(dest, w)
            if hoyo_file(dest) or hoyo_file(rel):
                die(f"{w}: refusing HoYo file {rel!r} -> {dest!r} (never shipped by a patch repo)")
            files.append({"kind": kind, "rel": rel, "dest": dest, "sha256": None})
        shas = [x.strip() for x in (s.get("sha256") or "").split(",")] \
            if s.get("sha256", "").strip() else []
        if shas:
            if len(shas) != len(files):
                die(f"{w}: sha256 has {len(shas)} entries for {len(files)} files "
                    f"(use '-' to skip one)")
            for f, h in zip(files, shas):
                if h != "-":
                    if not re.fullmatch(r'[0-9a-fA-F]{64}', h):
                        die(f"{w}: bad sha256 {h!r}")
                    f["sha256"] = h.lower()
        tools = []
        for t in split_list(s.get("tools", "")):
            kind, rel = parse_src(t, w)
            if hoyo_file(rel):
                die(f"{w}: refusing HoYo file {rel!r} as a tool (never shipped by a patch repo)")
            tools.append((kind, rel))
        cfg["platforms"][plat] = {"build": check_commands(s.get("build"), f"{w} build"),
                                  "files": files, "tools": tools}
    cfg["linux"] = parse_linux_section(cp, where) if cp.has_section("linux") else None
    uses_server = any(f["kind"] == "server" for pl in cfg["platforms"].values() for f in pl["files"]) \
        or any(k == "server" for pl in cfg["platforms"].values() for k, _ in pl["tools"]) \
        or any("{server}" in c for pl in cfg["platforms"].values() for c in pl["build"])
    if uses_server and not cfg["server"]:
        die(f"{where}: server:/{{server}} used but there is no [server] section")
    cfg["uses_server"] = uses_server
    return cfg


def check_dl_url(url, what):
    """cfg downloads (runner, Mono, DXVK only — never game files): https, or plain http to
    this machine (local test mirrors)."""
    u = (url or "").strip()
    if u.startswith("https://") or re.match(r'http://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?/', u):
        return u
    die(f"{what}: download URL must be https:// (got {u!r})")


def parse_config_set(text, where):
    """'json.path = <JSON value>' per line, e.g. server.dispatch.regions.0.Name = "os_usa"."""
    out = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        if "=" not in line:
            die(f"{where} config_set: expected 'path = json-value', got {line.strip()!r}")
        path, val = (x.strip() for x in line.split("=", 1))
        if not re.fullmatch(r'\w+(\.\w+)*', path):
            die(f"{where} config_set: bad JSON path {path!r}")
        try:
            out.append((path.split("."), json.loads(val)))
        except ValueError:
            die(f"{where} config_set: value for {path} is not JSON: {val!r}")
    return out


def parse_linux_section(cp, where):
    s = cp["linux"]
    w = f"{where} [linux]"
    check_keys(s, ("runner_url", "runner_sha256", "runner_dir", "mono_url", "mono_sha256",
                   "dxvk_url", "dxvk_sha256", "dxvk_dir", "sec_payload", "secfile_fetch"),
               (), where)
    lx = {"runner_url": None, "runner_sha256": None, "runner_dir": None, "mono_url": None,
          "mono_sha256": None, "dxvk_url": None, "dxvk_sha256": None, "dxvk_dir": None,
          "sec_payload": s.get("sec_payload", "").strip() or "OSRELWin7.1.0.bin",
          "secfile_fetch": check_commands(s.get("secfile_fetch"), f"{w} secfile_fetch")}
    if not re.fullmatch(r'[\w.\-]+', lx["sec_payload"]):
        die(f"{w}: bad sec_payload file name {lx['sec_payload']!r}")
    for k in ("runner", "mono", "dxvk"):
        url = s.get(f"{k}_url", "").strip()
        if not url:
            if s.get(f"{k}_sha256", "").strip():
                die(f"{w}: {k}_sha256 without {k}_url")
            continue
        lx[f"{k}_url"] = check_dl_url(url, f"{w} {k}_url")
        h = s.get(f"{k}_sha256", "").strip().lower()
        if not re.fullmatch(r'[0-9a-f]{64}', h):
            die(f"{w}: {k}_url needs a valid {k}_sha256 (downloads are always verified)")
        lx[f"{k}_sha256"] = h
    if lx["runner_url"]:
        if not s.get("runner_dir", "").strip():
            die(f"{w}: runner_dir (the folder inside the archive that holds bin/wine) is required")
        lx["runner_dir"] = check_rel(s["runner_dir"].strip(), f"{w} runner_dir")
    if lx["dxvk_url"]:
        d = s.get("dxvk_dir", "").strip()
        lx["dxvk_dir"] = check_rel(d, f"{w} dxvk_dir") if d else None
    return lx


def detect_installed(game, override):
    """(version, where-from, region)."""
    if os.path.isfile(os.path.join(game, "GenshinImpact.exe")):
        region, data = "global", "GenshinImpact_Data"
    elif os.path.isfile(os.path.join(game, "YuanShen.exe")):
        region, data = "cn", "YuanShen_Data"
    else:
        die(f"{game} has neither GenshinImpact.exe nor YuanShen.exe — not a game directory")
    if override:
        if not VERSION_RE.match(override):
            die(f"bad --game-version {override!r}")
        return override, "--game-version", region
    ini = os.path.join(game, "config.ini")
    if os.path.isfile(ini):
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            cp.read(ini, encoding="utf-8")
            v = cp.get("general", "game_version", fallback="").strip()
        except configparser.Error:
            v = ""
        if VERSION_RE.match(v):
            return v, "config.ini", region
    rec = os.path.join(game, ".GenshinManager.json")
    if os.path.isfile(rec):
        try:
            with open(rec) as fh:
                v = str(json.load(fh).get("version", "")).strip()
        except (OSError, ValueError):
            v = ""
        if VERSION_RE.match(v):
            return v, ".GenshinManager.json", region
    sv = os.path.join(game, data, "Persistent", "ScriptVersion")
    if os.path.isfile(sv):
        with open(sv, errors="replace") as fh:
            m = re.match(r'\s*(\d+\.\d+(?:\.\d+)?)', fh.read(64))
        if m:
            return m.group(1), f"{data}/Persistent/ScriptVersion", region
    die("can't tell the installed game version (no config.ini game_version, "
        ".GenshinManager.json or Persistent/ScriptVersion) — pass --game-version X.Y.Z")


def git_env():
    # never prompt: no terminal prompt, no askpass, no Git Credential Manager dialog (Windows)
    return dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="echo", GCM_INTERACTIVE="never")


def git_fetch(url, ref, dest):
    """Shallow checkout of url@ref (branch, tag or commit; None = remote HEAD) into dest.
    Returns the checked-out commit."""
    os.makedirs(dest, exist_ok=False)
    git = ["git", "-C", dest]
    env = git_env()
    def run(args, **kw):
        return subprocess.run(git + args, env=env, capture_output=True, text=True, **kw)
    r = run(["init", "-q"])
    if r.returncode:
        die(f"git init failed: {r.stderr.strip()}")
    want = ref or "HEAD"
    r = run(["fetch", "-q", "--depth", "1", "--no-tags", "--", url, want])
    if r.returncode and ref and re.fullmatch(r'[0-9a-fA-F]{7,40}', ref):
        # a commit the server won't serve by id: fetch everything, then check it out
        r2 = run(["fetch", "-q", "--no-tags", "--", url, "+refs/heads/*:refs/remotes/o/*",
                  "+refs/tags/*:refs/tags/*"])
        if r2.returncode == 0:
            r = run(["checkout", "-q", "--detach", ref])
            if r.returncode == 0:
                return run(["rev-parse", "HEAD"]).stdout.strip()
    if r.returncode:
        die(f"git fetch {url} {want} failed: {r.stderr.strip()}")
    r = run(["checkout", "-q", "--detach", "FETCH_HEAD"])
    if r.returncode:
        die(f"git checkout failed: {r.stderr.strip()}")
    return run(["rev-parse", "HEAD"]).stdout.strip()


def java_major():
    j = shutil.which("java")
    if not j:
        return None
    r = subprocess.run([j, "-version"], capture_output=True, text=True)
    m = re.search(r'version "(\d+)(?:\.(\d+))?', r.stderr + r.stdout)
    if not m:
        return None
    major = int(m.group(1))
    return int(m.group(2) or 0) if major == 1 else major


WIN_CMD_UNSAFE = set('%^&|<>"\r\n')


def win_quote(v):
    """Quote a value for a cmd.exe command line: always in double quotes; values with cmd
    metacharacters are refused (they can't be quoted safely for both cmd and MSVCRT)."""
    bad = sorted(set(v) & WIN_CMD_UNSAFE)
    if bad:
        die(f"path {v!r} contains {' '.join(repr(c) for c in bad)} — not usable in a Windows "
            f"build command; move it to a path without % ^ & | < > \"")
    if v.endswith("\\"):
        v += "\\"                                 # D:\ -> "D:\\": keep the closing quote
    return f'"{v}"'


def fill(cmd, values, osname):
    q = win_quote if osname == "windows" else shlex.quote
    out = re.sub(r'\{(' + "|".join(PLACEHOLDERS) + r')\}', lambda m: q(values[m.group(1)]), cmd)
    if osname == "windows" and out.startswith("./"):
        out = out[2:]                           # ./gradlew -> gradlew (gradlew.bat under cmd)
    m = re.match(r'(python3?)(\s|$)', out)
    if m:                                       # run python steps with this interpreter
        out = q(sys.executable) + out[len(m.group(1)):]
    return out


def run_steps(cmds, cwd, values, osname, label):
    for c in cmds:
        line = fill(c, values, osname)
        log(f"{label}$ {line}")
        r = subprocess.run(line, shell=True, cwd=cwd, env=git_env())
        if r.returncode:
            die(f"{label} step failed (exit {r.returncode}): {line}")


def confirm(prompt, yes):
    if yes:
        return True
    if not sys.stdin.isatty():
        log(f"{prompt} [y/N] -> no (stdin is not a terminal; pass --yes)")
        return False
    try:
        return input(f"[patcher] {prompt} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def install_file(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.lexists(dst) and (os.path.islink(dst) or not os.path.isfile(dst)):
        die(f"refusing to replace non-regular file {dst}")
    shutil.copy2(src, dst)


FORWARDER = r'''#!/usr/bin/env python3
"""lunagc-forward — tiny TCP forwarder (installed by genshin-patcher).
The patched client always talks to http://127.0.0.1:8088; this relays that port to the real
dispatch server.   lunagc-forward.py --listen 127.0.0.1:8088 --target HOST:PORT"""
import argparse, asyncio, sys

def hp(s):
    host, _, port = s.rpartition(":")
    return host.strip("[]"), int(port)

async def pump(r, w):
    try:
        while True:
            b = await r.read(65536)
            if not b:
                break
            w.write(b)
            await w.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            if w.can_write_eof():
                w.write_eof()
        except (ConnectionError, OSError):
            pass

async def main(listen, target):
    async def handle(cr, cw):
        try:
            tr, tw = await asyncio.wait_for(asyncio.open_connection(*target), 15)
        except (OSError, asyncio.TimeoutError) as e:
            print(f"[forward] cannot reach {target[0]}:{target[1]}: {e}", file=sys.stderr, flush=True)
            cw.close()
            return
        await asyncio.gather(pump(cr, tw), pump(tr, cw))
        for w in (cw, tw):
            w.close()
    srv = await asyncio.start_server(handle, *listen)
    print(f"[forward] {listen[0]}:{listen[1]} -> {target[0]}:{target[1]}", flush=True)
    async with srv:
        await srv.serve_forever()

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", default="127.0.0.1:8088")
    ap.add_argument("--target", required=True)
    a = ap.parse_args()
    try:
        asyncio.run(main(hp(a.listen), hp(a.target)))
    except KeyboardInterrupt:
        pass
'''

def write_text(path, text, mode=0o755):
    with open(path + ".tmp", "w", newline="\n") as fh:
        fh.write(text)
    os.chmod(path + ".tmp", mode)
    os.replace(path + ".tmp", path)


def port_up(hp, timeout=1.0):
    host, _, port = hp.rpartition(":")
    try:
        socket.create_connection((host.strip("[]"), int(port)), timeout).close()
        return True
    except (OSError, ValueError):
        return False


def wait_port(hp, secs, proc=None):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if port_up(hp, 0.5):
            return True
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(0.2)
    return False


def fetch_verified(url, sha, dldir, what):
    """Download a cfg-listed tool archive (runner / Mono / DXVK) and check its sha256."""
    from urllib.parse import urlsplit
    os.makedirs(dldir, exist_ok=True)
    name = re.sub(r'[^\w.\-]', '_', os.path.basename(urlsplit(url).path)) or what
    dest = os.path.join(dldir, name)
    if os.path.isfile(dest) and sha256_file(dest) == sha:
        log(f"{what}: using cached {dest}")
        return dest
    log(f"{what}: downloading {url}")
    try:
        download(url, dest)
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        die(f"{what}: download failed: {e}")
    got = sha256_file(dest)
    if got != sha:
        os.remove(dest)
        die(f"{what}: sha256 mismatch ({got} != {sha}) — refusing to use it")
    return dest


def extract_tar(path, dest):
    import tarfile
    os.makedirs(dest, exist_ok=True)
    log(f"extracting {os.path.basename(path)} -> {dest}")
    try:
        with tarfile.open(path, "r:*") as t:
            t.extractall(dest, filter="data")     # refuses absolute paths / escapes
    except (tarfile.TarError, OSError) as e:
        die(f"cannot extract {path}: {e}")


def wine_env(runner, prefix, debug="-all"):
    return dict(os.environ, WINEPREFIX=prefix, WINEARCH="win64", WINEDEBUG=debug,
                PATH=os.path.join(runner, "bin") + os.pathsep + os.environ.get("PATH", ""))


PREFIX_MARKER = ".genshin-patcher-prefix"


def setup_prefix(runner, prefix, lx, dldir, own):
    """Port of bin/prefix-setup.sh: fresh win64 prefix, then (if the cfg lists them) Wine
    Mono and DXVK. Each step is skipped when already done."""
    wine, ws = os.path.join(runner, "bin", "wine"), os.path.join(runner, "bin", "wineserver")
    env = wine_env(runner, prefix)
    q = dict(env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.path.exists(ws):
        subprocess.run([ws, "-k"], **q)
    marker = os.path.join(prefix, PREFIX_MARKER)
    if not os.path.isfile(os.path.join(prefix, "system.reg")):
        if os.path.exists(prefix) and os.listdir(prefix):
            # a half-made prefix is only wiped if this tool created it (marker file)
            if not own or not os.path.isfile(marker) or os.path.islink(prefix):
                die(f"{prefix} exists but is not a Wine prefix (no system.reg) and was not "
                    f"created by genshin-patcher — refusing to touch it; remove it yourself")
            log(f"prefix: removing the incomplete prefix {prefix} (created by this tool)")
            rmtree(prefix)
        os.makedirs(prefix, exist_ok=True)
        with open(marker, "w") as fh:
            fh.write(f"created by {PACKER_ID} {datetime.datetime.now().isoformat()}\n")
        log(f"prefix: creating win64 prefix at {prefix}")
        if subprocess.run([wine, "wineboot", "-u"], env=env).returncode:
            die("wineboot failed")
        if os.path.exists(ws):
            subprocess.run([ws, "-w"], **q)
        if not os.path.isfile(os.path.join(prefix, "system.reg")):
            die(f"wineboot did not create {prefix}/system.reg")
    else:
        log(f"prefix: {prefix} exists")
    if lx.get("mono_url"):
        r = subprocess.run([wine, "uninstaller", "--list"], env=env, capture_output=True, text=True)
        if "mono" not in r.stdout.lower():
            msi = fetch_verified(lx["mono_url"], lx["mono_sha256"], dldir, "Wine Mono")
            log("prefix: installing Wine Mono")
            if subprocess.run([wine, "msiexec", "/i", msi, "/qn", "/norestart"], env=env).returncode:
                die("Wine Mono install failed")
        else:
            log("prefix: Wine Mono present")
    if lx.get("dxvk_url"):
        ureg = os.path.join(prefix, "user.reg")
        have = os.path.isfile(ureg) and '"dxgi"="native"' in open(ureg, errors="replace").read()
        if not have:
            arc = fetch_verified(lx["dxvk_url"], lx["dxvk_sha256"], dldir, "DXVK")
            xd = os.path.join(dldir, "dxvk")
            shutil.rmtree(xd, ignore_errors=True)
            extract_tar(arc, xd)
            base = contained(xd, lx["dxvk_dir"], "dxvk_dir") if lx.get("dxvk_dir") else xd
            n = 0
            for arch, sysdir in (("x64", "system32"), ("x32", "syswow64")):
                sd = os.path.join(base, arch)
                dd = os.path.join(prefix, "drive_c", "windows", sysdir)
                if os.path.isdir(sd) and os.path.isdir(dd):
                    for f in os.listdir(sd):
                        if f.lower().endswith(".dll") and os.path.isfile(os.path.join(sd, f)):
                            shutil.copy2(os.path.join(sd, f), os.path.join(dd, f)); n += 1
            if not n:
                die(f"DXVK archive has no x64/ or x32/ DLLs under {base} (check dxvk_dir)")
            for dll in ("d3d9", "d3d10core", "d3d11", "dxgi"):
                subprocess.run([wine, "reg", "add", r"HKCU\Software\Wine\DllOverrides", "/v", dll,
                                "/d", "native", "/f"], **q)
            log(f"prefix: DXVK installed ({n} DLLs, native overrides set)")
        else:
            log("prefix: DXVK overrides present")
    if os.path.exists(ws):
        subprocess.run([ws, "-w"], **q)
    if not os.path.isfile(os.path.join(prefix, "drive_c", "windows", "system32", "steam.exe")):
        log("WARNING: the prefix has no system32/steam.exe — the launch chain needs it "
            "(Proton-based runners such as dwproton provide it)")
    log("prefix: ready")


def make_cert(secdir):
    """Self-signed cert for the security-file stand-in (same subject as the repo's)."""
    ossl = shutil.which("openssl")
    if not ossl:
        log(f"NOTE: openssl not found — put cert.pem/key.pem into {secdir} yourself")
        return
    os.makedirs(secdir, exist_ok=True)
    r = subprocess.run([ossl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                        "-keyout", os.path.join(secdir, "key.pem"),
                        "-out", os.path.join(secdir, "cert.pem"),
                        "-subj", "/CN=dispatchosglobal.yuanshen.com", "-addext",
                        "subjectAltName=DNS:dispatchosglobal.yuanshen.com,DNS:*.yuanshen.com"],
                       capture_output=True, text=True)
    if r.returncode:
        log(f"WARNING: openssl failed: {r.stderr.strip()[:200]}")
    else:
        log(f"generated self-signed cert/key in {secdir}")


MANIFEST = "launcher.cfg"


def write_manifest(install, sections):
    lines = []
    for sec, kv in sections.items():
        lines.append(f"[{sec}]")
        lines += [f"{k} = {'' if v is None else v}" for k, v in kv.items()]
        lines.append("")
    write_text(os.path.join(install, MANIFEST), "\n".join(lines), 0o644)


def find_install(arg):
    """INSTALL (dir with launcher.cfg), or a game dir whose lunagc-launch.cfg points at one.
    Default: the dir this script lives in, then the current dir."""
    for c in ([arg] if arg else [HERE, os.getcwd()]):
        c = os.path.abspath(c)
        if os.path.isfile(os.path.join(c, MANIFEST)):
            return c
        ptr = os.path.join(c, LAUNCH_CFG)
        if os.path.isfile(ptr):
            with open(ptr, encoding="utf-8") as fh:
                cp = ini_read(fh.read(), ptr)
            inst = cp.get("launch", "install", fallback="").strip()
            if inst and os.path.isfile(os.path.join(inst, MANIFEST)):
                return inst
    die(f"no {MANIFEST} found" + (f" in {arg}" if arg else " here") +
        " — pass the install dir created by `patch` (or a patched game dir)")


def load_manifest(install):
    p = os.path.join(install, MANIFEST)
    with open(p, encoding="utf-8") as fh:
        cp = ini_read(fh.read(), p)
    check_schema(cp, "install", p)
    return cp


def save_manifest(install, cp):
    p = os.path.join(install, MANIFEST)
    with open(p + ".tmp", "w", encoding="utf-8", newline="\n") as fh:
        cp.write(fh)
    os.replace(p + ".tmp", p)


def default_install_dir(game):
    """The parent of GAME_DIR — unless that is $HOME, its parent, / or a drive root (a
    shared place where server/, prefix/, logs/ … would be scattered): then a dedicated
    <parent>/<game folder>-launcher next to the game."""
    g = os.path.realpath(game)
    parent = os.path.dirname(g)
    home = os.path.realpath(os.path.expanduser("~"))
    shared = {home, os.path.dirname(home)}
    if parent in shared or os.path.dirname(parent) == parent:    # "/", a drive or share root
        return os.path.join(parent, os.path.basename(g) + "-launcher")
    return parent


def cmd_patch(a):
    game = os.path.abspath(a.game_dir)
    if not os.path.isdir(game):
        die(f"not a directory: {game}")
    osname = a.platform if a.platform != "auto" else \
        ("windows" if platform.system() == "Windows" else "linux")
    version, vsrc, region = detect_installed(game, a.game_version)
    repo_url = check_git_url(a.repo, "--repo")
    ref = check_ref(a.ref, "--ref")
    user_dispatch = parse_hostport(a.dispatch, "--dispatch") if a.dispatch else None
    install = os.path.abspath(a.install_dir or default_install_dir(game))
    ri, rg = os.path.realpath(install), os.path.realpath(game)
    if ri == rg or ri.startswith(rg + os.sep):
        die("--install-dir must not be the game directory or inside it")
    if not shutil.which("git"):
        die("git is required for `patch`")
    os.makedirs(install, exist_ok=True)
    stage = tempfile.mkdtemp(prefix=".lunagc-stage-", dir=install)
    try:
        _patch(a, game, osname, version, vsrc, region, repo_url, ref, user_dispatch, stage, install)
    finally:
        rmtree(stage)               # git objects are read-only on Windows: chmod + retry


def _patch(a, game, osname, version, vsrc, region, repo_url, ref, user_dispatch, stage, install):
    repo = os.path.join(stage, "repo")
    out = os.path.join(stage, "out")
    os.makedirs(out)
    log(f"fetching patch repo {repo_url}" + (f" @ {ref}" if ref else ""))
    commit = git_fetch(repo_url, ref, repo)
    cfgp = os.path.join(repo, PATCH_CFG)
    if not os.path.isfile(cfgp) or os.path.islink(cfgp):
        die(f"{repo_url} has no {PATCH_CFG} at its root — not a genshin-patcher patch repo")
    cfg = load_patch_cfg(cfgp)

    # ---- compatibility with the installed game
    if cfg["game"] != GAME_ID:
        die(f"{PATCH_CFG} is for game {cfg['game']!r}, this tool handles {GAME_ID}")
    if cfg["region"] != region:
        die(f"{PATCH_CFG} is for region {cfg['region']}, the install at {game} is {region}")
    if version not in cfg["client_versions"]:
        die(f"installed version {version} (from {vsrc}) is not supported by "
            f"'{cfg['name']}' (client_versions = {', '.join(cfg['client_versions'])}) — refusing")
    plat = cfg["platforms"].get(osname)
    if not plat:
        die(f"{PATCH_CFG} has no [patch:{osname}] section — '{cfg['name']}' does not support "
            f"{osname}")

    # ---- dispatch / server plan
    dispatch = user_dispatch or cfg["dispatch_default"]
    forward = dispatch != DISPATCH_LISTEN
    srv = cfg["server"]
    local_server = bool(srv) and not a.no_server and not forward
    if forward and srv and not a.no_server:
        log(f"dispatch {dispatch} is remote: the local server is skipped (the forwarder "
            f"takes {DISPATCH_LISTEN})")
    tools_dir = os.path.join(install, "tools")
    prev = None
    if os.path.isfile(os.path.join(install, MANIFEST)):
        try:
            prev = load_manifest(install)
        except SystemExit:
            prev = None
    reuse_server = False
    if local_server:
        server_dir = os.path.abspath(a.server_dir or os.path.join(install, "server"))
        if os.path.realpath(server_dir).startswith(os.path.realpath(game) + os.sep):
            die("--server-dir must not be inside the game directory")
        if os.path.exists(server_dir) and (not os.path.isdir(server_dir) or os.listdir(server_dir)):
            if prev is not None and prev.get("server", "dir", fallback="") == server_dir:
                reuse_server = True
            else:
                die(f"server dir {server_dir} exists and is not empty — remove it, pick another "
                    f"--server-dir, or use --no-server")
    else:
        server_dir = os.path.join(stage, "server") if (srv and cfg["uses_server"]) else None
        if a.server_dir:
            log("note: --server-dir ignored (no local server)")
    if local_server and srv["java"] and srv["build"] and not reuse_server:
        jm = java_major()
        if jm is None:
            die(f"java {srv['java']} is required to build the server, but `java` was not found "
                f"({java_hint(srv['java'])})")
        if jm < srv["java"]:
            die(f"java {srv['java']}+ is required to build the server, found {jm}")

    # ---- linux runner / prefix plan
    lx = cfg["linux"] or {}
    runner = prefix = None
    runner_dl = prefix_own = False
    if osname == "linux":
        if a.runner:
            runner = os.path.abspath(a.runner)
            if not os.access(os.path.join(runner, "bin", "wine"), os.X_OK):
                die(f"--runner {runner}: no executable bin/wine in it")
        elif lx.get("runner_url"):
            runner = contained(os.path.join(install, "runner"), lx["runner_dir"], "runner_dir")
            runner_dl = not os.path.isfile(os.path.join(runner, "bin", "wine"))
        prefix = os.path.abspath(a.wine_prefix or os.path.join(install, "prefix"))
        prefix_own = not a.wine_prefix
    values = {"repo": repo, "server": server_dir or "", "stage": out, "game": game,
              "install": install, "tools": tools_dir}

    # ---- summary
    print()
    log(f"patch repo : {cfg['name']}  {repo_url} @ {commit[:12]}")
    log(f"game       : {game}  ({GAME_ID} {version} {region}, version from {vsrc})")
    log(f"install    : {install}  (manifest {MANIFEST}, tools/, logs/)")
    log(f"platform   : {osname}   patch type: {cfg['patch_type']}")
    log(f"dispatch   : {dispatch}" + (f"  (forwarder {DISPATCH_LISTEN} -> {dispatch}; the game "
                                       f"server's UDP address comes from that server's dispatch "
                                       f"region config)" if forward else "  (local)"))
    if srv:
        if local_server and reuse_server:
            log(f"server     : keeping the existing server in {server_dir} (delete it to rebuild)")
        elif local_server:
            log(f"server     : {srv['repo']} @ {srv['ref']} -> {server_dir}")
            if srv["resources_repo"]:
                log(f"resources  : {srv['resources_repo']} @ {srv['resources_ref'] or 'HEAD'} -> "
                    f"{server_dir}/{srv['resources_dir']}")
            if srv["java"]:
                log(f"java       : {srv['java']}+")
            for c in srv["build"]:
                log(f"  server build (in {server_dir}): {fill(c, values, osname)}")
            if srv["artifact"]:
                log(f"  expects   : {server_dir}/{srv['artifact']}")
        elif server_dir:
            log(f"server     : {srv['repo']} @ {srv['ref']} (temporary checkout for patch "
                f"files only; not built or installed)")
        else:
            log("server     : not set up" + (" (--no-server)" if a.no_server else ""))
        if local_server:
            for path, val in srv["config_set"]:
                log(f"  server config.json: {'.'.join(path)} = {json.dumps(val)} (applied by run-server)")
    for c in plat["build"]:
        log(f"  {osname} build (in patch repo): {fill(c, values, osname)}")
    for f in plat["files"]:
        log(f"  file  {f['kind']}:{f['rel']} -> {game}/{f['dest']}"
            + (f"  [sha256 {f['sha256'][:12]}…]" if f["sha256"] else "  [no sha256 given]"))
    for k, r in plat["tools"]:
        log(f"  tool  {k}:{r} -> {tools_dir}/{r}")
    if osname == "linux":
        if runner_dl:
            log(f"runner     : download {lx['runner_url']}")
            log(f"             sha256 {lx['runner_sha256']} -> {install}/runner/{lx['runner_dir']}")
        log(f"runner     : {runner or 'NONE (pass --runner DIR or add [linux] runner_url to the cfg)'}")
        log(f"prefix     : {prefix}" + ("" if prefix_own else " (yours: used as-is if it exists)"))
        if lx.get("mono_url"):
            log(f"  Wine Mono: {lx['mono_url']} (sha256 {lx['mono_sha256'][:12]}…), if missing")
        if lx.get("dxvk_url"):
            log(f"  DXVK     : {lx['dxvk_url']} (sha256 {lx['dxvk_sha256'][:12]}…), if missing")
        for c in lx.get("secfile_fetch") or []:
            log(f"  security file step (in {tools_dir}): {fill(c, values, osname)}")
        log(f"  security payload: {tools_dir}/secfile/{lx.get('sec_payload', 'OSRELWin7.1.0.bin')}"
            f" (+ cert.pem/key.pem, generated with openssl if missing)")
    print()
    if not confirm("Run these steps?", a.yes):
        log("aborted; nothing was changed")
        return

    # Order: everything that can fail (server build, platform build, verification, tools,
    # runner/prefix, secfile_fetch) runs before the game dir is touched; the game files and
    # the manifest come last and are rolled back together if that last part fails.
    # ---- 1. server (+ resources)
    if srv and server_dir and not reuse_server:
        log(f"fetching server {srv['repo']} @ {srv['ref']}")
        if os.path.isdir(server_dir) and not os.listdir(server_dir):
            os.rmdir(server_dir)
        os.makedirs(os.path.dirname(server_dir), exist_ok=True)
        scommit = git_fetch(srv["repo"], srv["ref"], server_dir)
        log(f"server at {scommit[:12]}")
        if local_server:
            if srv["resources_repo"]:
                rdir = contained(server_dir, srv["resources_dir"], "resources_dir")
                if os.path.exists(rdir):
                    if os.listdir(rdir):
                        die(f"{rdir} already exists in the server checkout")
                    os.rmdir(rdir)
                log(f"fetching resources {srv['resources_repo']}")
                git_fetch(srv["resources_repo"], srv["resources_ref"], rdir)
            run_steps(srv["build"], server_dir, values, osname, "server")
    if local_server:
        art = contained(server_dir, srv["artifact"], "artifact")
        if not os.path.isfile(art):
            die(f"server build did not produce {art}")
        log(f"server artifact: {art}")

    # ---- 2. platform build, 3. verify everything
    run_steps(plat["build"], repo, values, osname, osname)
    roots = {"repo": repo, "server": server_dir, "stage": out}
    resolved = []
    for f in plat["files"]:
        src = contained(roots[f["kind"]], f["rel"], f"{f['kind']}:{f['rel']}")
        if not os.path.isfile(src):
            die(f"patch file {f['kind']}:{f['rel']} not found")
        if f["sha256"]:
            got = sha256_file(src)
            if got != f["sha256"]:
                die(f"sha256 mismatch for {f['kind']}:{f['rel']}: {got} != {f['sha256']} — "
                    f"refusing to apply")
        resolved.append((src, contained(game, f["dest"], f"dest {f['dest']}")))
    for _, dst in resolved:
        if os.path.lexists(dst) and (os.path.islink(dst) or not os.path.isfile(dst)):
            die(f"refusing to replace non-regular file {dst}")
    tools = []
    for k, r in plat["tools"]:
        src = contained(roots[k], r, f"{k}:{r}")
        if not os.path.isfile(src):
            die(f"tool {k}:{r} not found")
        tools.append((src, r))

    # ---- 4. tools + launch tooling (outside the game dir)
    os.makedirs(os.path.join(tools_dir, "logs"), exist_ok=True)
    os.makedirs(os.path.join(install, "logs"), exist_ok=True)
    for src, r in tools:
        install_file(src, contained(tools_dir, r, f"tool {r}"))
        log(f"tool {r} -> {tools_dir}")
    write_text(os.path.join(tools_dir, "lunagc-forward.py"), FORWARDER)
    me = os.path.abspath(__file__)
    mine = os.path.join(install, "genshin-patcher.py")
    if os.path.realpath(me) != os.path.realpath(mine):
        shutil.copy2(me, mine)

    # ---- 5. linux runner, prefix, security file
    if osname == "linux":
        if runner_dl:
            arc = fetch_verified(lx["runner_url"], lx["runner_sha256"],
                                 os.path.join(install, "downloads"), "runner")
            extract_tar(arc, os.path.join(install, "runner"))
            if not os.access(os.path.join(runner, "bin", "wine"), os.X_OK):
                die(f"runner archive has no executable {lx['runner_dir']}/bin/wine")
        if runner:
            if prefix_own or not os.path.isfile(os.path.join(prefix, "system.reg")):
                setup_prefix(runner, prefix, lx, os.path.join(install, "downloads"), prefix_own)
            else:
                log(f"prefix: using your existing prefix {prefix} unchanged")
        else:
            log("WARNING: no Wine runner — `run` will fail until you re-run patch with --runner "
                "DIR or set [linux] runner in launcher.cfg")
        secdir = os.path.join(tools_dir, "secfile")
        os.makedirs(secdir, exist_ok=True)
        run_steps(lx.get("secfile_fetch") or [], tools_dir, values, osname, "secfile")
        if not (os.path.isfile(os.path.join(secdir, "cert.pem")) and
                os.path.isfile(os.path.join(secdir, "key.pem"))):
            make_cert(secdir)
        payload = lx.get("sec_payload", "OSRELWin7.1.0.bin")
        if not os.path.isfile(os.path.join(secdir, payload)):
            log(f"NOTE: {secdir}/{payload} is missing. The security-file stand-in needs HoYo's "
                f"payload there; it is a HoYo file and is never shipped by a patch repo — copy "
                f"it in yourself (or use a repo whose cfg has a secfile_fetch step).")
        link = os.path.join(tools_dir, "game")          # Game.sh-style layout, for repo scripts
        if os.path.islink(link) or not os.path.exists(link):
            if os.path.islink(link):
                os.remove(link)
            os.symlink(game, link)

    sections = {
        "install": {"schema": SCHEMA, "patcher": cfg["name"], "repo": repo_url,
                    "repo_commit": commit, "platform": osname, "game_dir": game,
                    "game_version": version, "tools_dir": tools_dir,
                    "listen": DISPATCH_LISTEN, "dispatch": dispatch},
        "server": {"enabled": "yes" if local_server else "no",
                   "dir": server_dir if local_server else "",
                   "artifact": (srv or {}).get("artifact") or "",
                   "java": (srv or {}).get("java") or "",
                   "mongo_port": (srv or {}).get("mongo_port") or 27017,
                   "config_set": json.dumps([[p, v] for p, v in (srv or {}).get("config_set", [])])},
    }
    if osname == "linux":
        sections["linux"] = {"runner": runner or "", "prefix": prefix,
                             "sec_payload": lx.get("sec_payload", "OSRELWin7.1.0.bin"),
                             "secsrv_port": 443}
    if prev is not None and prev.has_option("server", "mongo_port") and local_server:
        sections["server"]["mongo_port"] = prev.get("server", "mongo_port")   # keep a chosen port

    # ---- 6. game files, 7. manifest — rolled back together on failure
    prev_version = prev.get("install", "game_version", fallback="") if prev is not None else ""
    rb = Rollback(os.path.join(stage, "rollback"))
    try:
        for src, dst in resolved:
            rel = os.path.relpath(dst, game)
            if os.path.isfile(dst) and files_equal(src, dst):
                log(f"{rel}: already the patch file, unchanged")
                continue
            backup_original(dst, version, prev_version)
            rb.save(dst)
            install_file(src, dst)
            log(f"applied {rel}")
        lc = os.path.join(game, LAUNCH_CFG)
        rb.save(lc)
        write_text(lc, f"[launch]\nschema = {SCHEMA}\ninstall = {install}\n"
                   f"dispatch = {dispatch}   ; informational; {install}/{MANIFEST} is authoritative\n",
                   0o644)
        write_manifest(install, sections)
    except BaseException as e:
        if isinstance(e, SystemExit) and e.code in (0, None):
            raise
        log(f"a step after modifying {game} failed ({e!r}) — restoring the game files")
        rb.restore()
        raise
    log(f"wrote {install}/{MANIFEST} (dispatch {dispatch}) and {game}/{LAUNCH_CFG}")
    py = "py" if osname == "windows" else "python3"
    if local_server:
        log(f"start the server:  {py} {mine} run-server {install}")
    log(f"start the game:    {py} {mine} run {install}")
    if forward:
        log(f"remote server {dispatch}: its config must advertise a reachable game address in "
            f"server.dispatch.regions[].Ip/Port — the client takes the UDP endpoint from there.")


def files_equal(a, b):
    return os.path.getsize(a) == os.path.getsize(b) and sha256_file(a) == sha256_file(b)


def backup_original(dst, version, prev_version=""):
    """Keep the unpatched file as <dst>.orig before it is replaced:
    - dst contains the patch marker (an older patch build): never back it up as .orig;
    - .orig exists and equals dst: nothing to do;
    - .orig exists and differs (e.g. the game was updated): rotate it to
      .orig.<previous version> (or .orig.<timestamp>), then back up dst;
    - otherwise copy dst to .orig."""
    if not os.path.isfile(dst):
        return
    orig = dst + ".orig"
    with open(dst, "rb") as fh:
        patched = PATCH_MARKER in fh.read()
    if patched:
        log(f"NOTE: {dst} already contains the patch marker — not saving it as .orig"
            + (f" (keeping the existing {os.path.basename(orig)})" if os.path.exists(orig) else
               " (no unpatched backup exists; restore it from a clean download if needed)"))
        return
    if os.path.exists(orig):
        if files_equal(orig, dst):
            return
        tag = prev_version if prev_version and prev_version != version else ""
        rot = f"{orig}.{tag}" if tag else ""
        if not rot or os.path.exists(rot):
            rot = f"{orig}.{time.strftime('%Y%m%d-%H%M%S')}"
        n = 1
        while os.path.exists(rot):
            rot = f"{rot.rsplit('~', 1)[0]}~{n}"; n += 1
        os.replace(orig, rot)
        log(f"{os.path.basename(orig)} differs from the current file: moved it to "
            f"{os.path.basename(rot)}")
    shutil.copy2(dst, orig + ".tmp")
    os.replace(orig + ".tmp", orig)
    log(f"kept original as {orig}")


class Rollback:
    """Remember files before they are replaced, to put them back if a later step fails."""
    def __init__(self, d):
        self.d, self.saved = d, []

    def save(self, path):
        os.makedirs(self.d, exist_ok=True)
        keep = None
        if os.path.isfile(path):
            keep = os.path.join(self.d, str(len(self.saved)))
            shutil.copy2(path, keep)
        self.saved.append((path, keep))

    def restore(self):
        for path, keep in reversed(self.saved):
            try:
                if keep:
                    shutil.copy2(keep, path)
                elif os.path.lexists(path):
                    os.remove(path)
                log(f"  restored {path}")
            except OSError as e:
                log(f"  WARNING: could not restore {path}: {e}")


# ================================================================= run-server
def java_hint(major):
    if platform.system() == "Windows":
        return f"install a Java {major or ''} JRE (e.g. Eclipse Temurin) and make sure java is on PATH"
    return (f"Arch: sudo pacman -S jre-openjdk-headless; Debian/Ubuntu: sudo apt install "
            f"openjdk-{major or 'NN'}-jre-headless (or Temurin {major or ''})")


MONGO_HINT = ("Arch: install mongodb-bin from the AUR; Debian/Ubuntu: the mongodb-org package "
              "from repo.mongodb.org; Windows: MongoDB Community Server (mongod.exe on PATH)")


def pid_alive(pid):
    if pid <= 0:
        return False
    if os.name == "nt":
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return re.search(rf'\b{pid}\b', r.stdout) is not None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:                                         # a zombie is not alive
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def proc_identity(pid):
    """(start-time token, command line) of a process, or (None, None) if this OS can't tell.
    Linux: /proc/<pid>/stat field 22 + /proc/<pid>/cmdline; Windows: Win32_Process."""
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/stat") as fh:
                start = fh.read().rsplit(")", 1)[1].split()[19]
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
            return start, cmd
        except (OSError, IndexError):
            return None, None
    if os.name == "nt":
        ps = (f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}'; "
              f"if ($p) {{ $p.CreationDate.ToUniversalTime().ToString('o'); $p.CommandLine }}")
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                               capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return None, None
        lines = r.stdout.splitlines()
        if r.returncode == 0 and len(lines) >= 2:
            return lines[0].strip(), lines[1]
    return None, None


SERVER_STOP = "run-server.stop"


def write_server_pidfile(pidf):
    start, _ = proc_identity(os.getpid())
    with open(pidf + ".tmp", "w") as fh:
        fh.write(f"{os.getpid()} {start or '-'}\n")
    os.replace(pidf + ".tmp", pidf)


def read_server_pidfile(pidf):
    try:
        with open(pidf) as fh:
            f = fh.read().split()
        return int(f[0]), (f[1] if len(f) > 1 and f[1] != "-" else None)
    except (OSError, ValueError, IndexError):
        return None, None


def server_pid_ok(pid, token, listen):
    """Is pid really this tool's run-server (and not a recycled pid)? With process
    introspection: same start time as recorded and a `genshin-patcher … run-server` command
    line. Without it: the dispatch port must at least be up."""
    if not pid or not pid_alive(pid):
        return False
    start, cmd = proc_identity(pid)
    if start is None:
        return port_up(listen)
    if token and start != token:
        return False
    me = os.path.splitext(os.path.basename(__file__))[0]
    return "run-server" in cmd and me in cmd


def wait_exit(pid, secs):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if not pid_alive(pid):
            return True
        time.sleep(0.5)
    return not pid_alive(pid)


def bg_flags():
    """Children of run-server: own process group, no console window (Windows)."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {}


def read_pidfile(p):
    try:
        with open(p) as fh:
            f = fh.read().split()
        return int(f[0]), (int(f[1]) if len(f) > 1 else None)
    except (OSError, ValueError, IndexError):
        return None, None


def kill_pid(pid):
    """Last-resort stop. Returns True if the signal / taskkill was accepted."""
    if os.name == "nt":
        r = subprocess.run(["taskkill", "/PID", str(pid), "/T"], capture_output=True, text=True)
        if r.returncode != 0:                    # windowless processes ignore WM_CLOSE: force
            r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, text=True)
        if r.returncode != 0:
            log(f"taskkill failed (exit {r.returncode}): {(r.stderr or r.stdout).strip()[:200]}")
            return False
        return True
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return True
    except PermissionError as e:
        log(f"cannot signal pid {pid}: {e}")
        return False


def stop_mongo(p, port):
    """Clean mongod shutdown. POSIX: SIGTERM (mongod shuts down cleanly on it). Windows (no
    `mongod --shutdown` there): mongosh/mongo db.adminCommand({shutdown:1}), then
    CTRL_BREAK_EVENT, then terminate as the last resort. Success = the process exited."""
    if p is None or p.poll() is not None:
        return
    if os.name != "nt":
        stop_proc(p)
        return
    sh = shutil.which("mongosh") or shutil.which("mongo")
    if sh and port:
        try:            # exit code is meaningless here: shutdown drops the connection
            subprocess.run([sh, "--quiet", f"mongodb://127.0.0.1:{port}/admin", "--eval",
                            "db.adminCommand({shutdown: 1})"], capture_output=True, timeout=60)
            p.wait(30)
            log("MongoDB shut down cleanly")
            return
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        p.send_signal(signal.CTRL_BREAK_EVENT)
        p.wait(20)
        log("MongoDB stopped (CTRL_BREAK)")
        return
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        pass
    p.terminate()
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()
    log("WARNING: MongoDB had to be terminated (no mongosh/mongo on PATH for a clean "
        "shutdown); it recovers from its journal on the next start")


def stop_proc(p, stdin_cmd=None, grace=15):
    if p is None or p.poll() is not None:
        return
    if stdin_cmd and p.stdin:
        try:
            p.stdin.write(stdin_cmd); p.stdin.flush()
            p.wait(grace); return
        except (OSError, subprocess.TimeoutExpired):
            pass
    p.terminate()
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()


def ensure_mongo(install, m):
    """Use our own MongoDB (data inside the install). Port: launcher.cfg mongo_port (default
    27017), or the next free one if that is taken by something else."""
    base = int(m.get("server", "mongo_port", fallback="") or 27017)
    mdir = os.path.join(install, "mongodb")
    pidf = os.path.join(mdir, "mongod.pid")
    pid, port = read_pidfile(pidf)
    if pid and port and pid_alive(pid) and port_up(f"127.0.0.1:{port}"):
        log(f"MongoDB already running (pid {pid}, port {port})")
        return port, None
    mongod = shutil.which("mongod")
    if not mongod:
        die(f"MongoDB is required by LunaGC but `mongod` was not found — {MONGO_HINT}")
    port = next((p for p in range(base, base + 20) if not port_up(f"127.0.0.1:{p}", 0.3)), None)
    if port is None:
        die(f"no free port for MongoDB in {base}-{base + 19}")
    if port != base:
        log(f"port {base} is busy -> MongoDB on {port}")
    os.makedirs(os.path.join(mdir, "data"), exist_ok=True)
    os.makedirs(os.path.join(install, "logs"), exist_ok=True)
    cmd = [mongod, "--dbpath", os.path.join(mdir, "data"), "--port", str(port),
           "--bind_ip", "127.0.0.1", "--logpath", os.path.join(install, "logs", "mongod.log"),
           "--logappend"]
    log("mongo$ " + " ".join(cmd))
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.STDOUT, **bg_flags())
    if not wait_port(f"127.0.0.1:{port}", 60, p):
        stop_mongo(p, port)
        die(f"mongod did not come up on {port} — see {install}/logs/mongod.log")
    with open(pidf, "w") as fh:
        fh.write(f"{p.pid} {port}\n")
    if str(port) != m.get("server", "mongo_port", fallback=""):
        m.set("server", "mongo_port", str(port))
        save_manifest(install, m)
    return port, p


def apply_server_config(cfgjson, mport, config_set):
    with open(cfgjson, encoding="utf-8") as fh:
        conf = json.load(fh)
    before = json.dumps(conf, sort_keys=True)
    uri = f"mongodb://127.0.0.1:{mport}"
    db = conf.setdefault("databaseInfo", {})
    for k in ("server", "game"):
        db.setdefault(k, {"collection": "grasscutter"})["connectionUri"] = uri
    for path, val in config_set:
        node = conf
        for i, part in enumerate(path):
            last = i == len(path) - 1
            if isinstance(node, list):
                if not part.isdigit() or int(part) >= len(node):
                    die(f"config_set {'.'.join(path)}: no list index {part} in {cfgjson}")
                if last:
                    node[int(part)] = val
                else:
                    node = node[int(part)]
            elif isinstance(node, dict):
                if last:
                    node[part] = val
                elif part not in node:
                    die(f"config_set {'.'.join(path)}: {part} not found in {cfgjson}")
                else:
                    node = node[part]
            else:
                die(f"config_set {'.'.join(path)}: cannot descend into a value in {cfgjson}")
    if json.dumps(conf, sort_keys=True) != before:
        if not os.path.exists(cfgjson + ".bak"):
            shutil.copy2(cfgjson, cfgjson + ".bak")
        with open(cfgjson + ".tmp", "w", encoding="utf-8", newline="\n") as fh:
            json.dump(conf, fh, indent=2)
        os.replace(cfgjson + ".tmp", cfgjson)
        log(f"updated {cfgjson} (MongoDB {uri}" + (f", {len(config_set)} cfg setting(s)" if config_set else "") + ")")


def _sigterm(*_):
    raise KeyboardInterrupt


def spawn_detached(args, logf):
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kw["start_new_session"] = True
    with open(logf, "ab") as lf:
        return subprocess.Popen([sys.executable, os.path.abspath(__file__)] + args,
                                stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT, **kw)


def cmd_run_server(a):
    install = find_install(a.install)
    m = load_manifest(install)
    logs = os.path.join(install, "logs")
    os.makedirs(logs, exist_ok=True)
    pidf = os.path.join(logs, "run-server.pid")
    listen = m.get("install", "listen")
    if a.stop:
        stop_server(logs, pidf, listen, a.wait)
        return
    if not m.getboolean("server", "enabled", fallback=False):
        die("this install has no local server (patched with --no-server or a remote dispatch)")
    if port_up(listen):
        log(f"something already listens on {listen} — the server is already running")
        return
    if a.detach:
        p = spawn_detached(["run-server", install], os.path.join(logs, "server.log"))
        log(f"server starting in the background (pid {p.pid}); log: {logs}/server.log; "
            f"stop: run-server --stop")
        if not wait_port(listen, a.wait, p):
            die(f"server did not open {listen} within {a.wait}s — see {logs}/server.log")
        log(f"server is up on {listen}")
        return
    serve(install, m, pidf)


def stop_server(logs, pidf, listen, wait):
    """Graceful on both OSes: drop a stop file that serve() polls (it then sends `stop` to the
    server console and shuts MongoDB down); signal/taskkill only if that times out."""
    pid, token = read_server_pidfile(pidf)
    stopf = os.path.join(logs, SERVER_STOP)
    if not server_pid_ok(pid, token, listen):
        if pid:
            log(f"{pidf} is stale (pid {pid} is not this install's run-server) — removing it")
            for f in (pidf, stopf):
                try:
                    os.remove(f)
                except OSError:
                    pass
        log("no background server is running")
        return
    with open(stopf, "w") as fh:
        fh.write(f"{pid}\n")
    secs = max(wait, 60) if wait else 90
    log(f"asked the server (pid {pid}) to stop; waiting up to {secs}s ...")
    if wait_exit(pid, secs):
        log("server stopped")
        return
    log(f"server (pid {pid}) did not stop in {secs}s — terminating it")
    if kill_pid(pid) and wait_exit(pid, 20):
        log("server terminated (not a clean stop: check MongoDB on the next start)")
        try:
            os.remove(stopf)
        except OSError:
            pass
        return
    die(f"could not stop pid {pid} — stop it yourself (it is still running)")


def serve(install, m, pidf):
    sdir = m.get("server", "dir")
    need = m.get("server", "java", fallback="")
    need = int(need) if need.isdigit() else None
    java = shutil.which("java")
    if not java:
        die(f"Java {need or ''} is required to run the server but `java` was not found — "
            f"{java_hint(need)}")
    jm = java_major()
    if need and (jm is None or jm < need):
        die(f"the server needs Java {need}+, found {jm} — {java_hint(need)}")
    jar = contained(sdir, m.get("server", "artifact"), "artifact")
    if not os.path.isfile(jar):
        die(f"server jar missing: {jar} — re-run patch")
    config_set = [(p, v) for p, v in json.loads(m.get("server", "config_set", fallback="[]") or "[]")]
    if os.name != "nt":
        signal.signal(signal.SIGTERM, _sigterm)
    stopf = os.path.join(os.path.dirname(pidf), SERVER_STOP)
    try:
        os.remove(stopf)                         # a leftover must not stop this run
    except OSError:
        pass
    write_server_pidfile(pidf)
    mongo = java_p = mport = None
    try:
        mport, mongo = ensure_mongo(install, m)
        cfgjson = os.path.join(sdir, "config.json")
        if not os.path.isfile(cfgjson):
            log("first start: letting the server write its default config.json")
            gen = subprocess.Popen([java, "-jar", jar], cwd=sdir, stdin=subprocess.PIPE,
                                   **bg_flags())
            end = time.monotonic() + 120
            while time.monotonic() < end and gen.poll() is None and not os.path.isfile(cfgjson) \
                    and not os.path.exists(stopf):
                time.sleep(0.5)
            time.sleep(2)
            stop_proc(gen, b"stop\n", 10)
            if not os.path.isfile(cfgjson):
                die(f"the server did not create {cfgjson}")
        apply_server_config(cfgjson, mport, config_set)
        log(f"server$ {java} -jar {jar}   (in {sdir}; Ctrl+C or run-server --stop to stop)")
        # stdin is a pipe we keep open and never close: the LunaGC console spams "EOF
        # detected" when its stdin hits EOF (e.g. /dev/null or a closed terminal)
        java_p = subprocess.Popen([java, "-jar", jar], cwd=sdir, stdin=subprocess.PIPE,
                                  **bg_flags())
        while java_p.poll() is None:
            if os.path.exists(stopf):
                log("stop requested (run-server --stop)")
                break
            time.sleep(0.5)
        else:
            log(f"server exited (code {java_p.returncode})")
    except KeyboardInterrupt:
        log("stopping server ...")
    finally:
        stop_proc(java_p, b"stop\n")
        if mongo is not None:
            stop_mongo(mongo, mport)
            try:
                os.remove(os.path.join(install, "mongodb", "mongod.pid"))
            except OSError:
                pass
        for f in (pidf, stopf):
            try:
                os.remove(f)
            except OSError:
                pass
        log("server stopped")


# ================================================================= run (client)
def strip_hoyoprotect(prefix):
    """The anticheat registers a HoYoProtect service each run; remove it (as Game.sh does)."""
    for d in ("system32", os.path.join("system32", "drivers")):
        try:
            os.remove(os.path.join(prefix, "drive_c", "windows", d, "HoYoKProtect.sys"))
        except OSError:
            pass
    reg = os.path.join(prefix, "system.reg")
    with open(reg, encoding="utf-8", errors="replace") as fh:
        lines = fh.read().splitlines(keepends=True)
    out, skip = [], False
    for ln in lines:
        if ln.startswith("["):
            skip = "HoYoProtect" in ln
        if not skip:
            out.append(ln)
    if len(out) != len(lines):
        with open(reg + ".tmp", "w", encoding="utf-8") as fh:
            fh.writelines(out)
        os.replace(reg + ".tmp", reg)
        log("removed the HoYoProtect service from the prefix")


def unpriv_port_start():
    try:
        with open("/proc/sys/net/ipv4/ip_unprivileged_port_start") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return 1024


def ensure_shim(tools):
    """tools/bin/hostredirect.so, (re)built with gcc when missing or older than its .c."""
    so = os.path.join(tools, "bin", "hostredirect.so")
    src = os.path.join(tools, "bin", "hostredirect.c")
    have = os.path.isfile(so)
    if have and not (os.path.isfile(src) and os.path.getmtime(src) > os.path.getmtime(so)):
        return so
    if not os.path.isfile(src):
        die(f"{src} missing — the patch repo's [patch:linux] tools must include bin/hostredirect.c")
    if not shutil.which("gcc"):
        if have:
            log(f"WARNING: {src} is newer than {so} but gcc is missing — using the old build")
            return so
        die("gcc is needed once to build the hostredirect shim (Arch: sudo pacman -S gcc; "
            "Debian/Ubuntu: sudo apt install gcc libc6-dev)")
    r = subprocess.run(["gcc", "-shared", "-fPIC", "-O2", "-o", so + ".tmp", src, "-ldl"])
    if r.returncode:
        try:
            os.remove(so + ".tmp")
        except OSError:
            pass
        die("building hostredirect.so failed")
    os.replace(so + ".tmp", so)
    log(f"{'rebuilt' if have else 'built'} {so}")
    return so


PRELOAD_UNSAFE = re.compile(r'[\s:]')        # ld.so splits LD_PRELOAD on spaces and colons


def preload_path(so):
    """A path usable in LD_PRELOAD. If so's path has a space or colon, copy it (by content
    hash) to $XDG_RUNTIME_DIR/genshin-patcher/ or <tmp>/genshin-patcher-<uid>/."""
    if not PRELOAD_UNSAFE.search(so):
        return so
    h = sha256_file(so)
    cands = [os.path.join(os.environ["XDG_RUNTIME_DIR"], "genshin-patcher")] \
        if os.environ.get("XDG_RUNTIME_DIR") else []
    cands += [os.path.join(tempfile.gettempdir(), f"genshin-patcher-{os.getuid()}"),
              f"/tmp/genshin-patcher-{os.getuid()}"]
    for d in cands:
        if PRELOAD_UNSAFE.search(d):
            continue
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
            st = os.lstat(d)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
            continue                             # not ours / writable by others: skip it
        dst = os.path.join(d, f"hostredirect-{h[:16]}.so")
        if not (os.path.isfile(dst) and not os.path.islink(dst) and sha256_file(dst) == h):
            shutil.copyfile(so, dst + ".tmp")
            os.chmod(dst + ".tmp", 0o700)
            os.replace(dst + ".tmp", dst)
        log(f"{so} has a space or ':' (LD_PRELOAD separators) — preloading the copy {dst}")
        return dst
    die(f"{so} has a space or ':' and there is no safe private dir to copy it to — "
        f"set XDG_RUNTIME_DIR or move the install")


def run_linux(install, m, game, procs):
    tools = m.get("install", "tools_dir")
    runner = m.get("linux", "runner", fallback="")
    prefix = m.get("linux", "prefix", fallback="")
    wine = os.path.join(runner, "bin", "wine") if runner else ""
    if not runner or not os.access(wine, os.X_OK):
        die(f"no Wine runner ({wine or 'unset'}) — re-run patch with --runner DIR, or a patch repo "
            f"whose cfg has [linux] runner_url, or set [linux] runner in {install}/{MANIFEST}")
    if not os.path.isfile(os.path.join(prefix, "system.reg")):
        die(f"Wine prefix {prefix} is not set up — re-run patch")
    env = wine_env(runner, prefix, os.environ.get("WINEDEBUG", "fixme-all"))
    env.update(WINE_ENABLE_TIMEOUT_FIX="1", WINELOADERNOEXEC="1", DXVK_STATE_CACHE_PATH=game,
               DISPLAY=os.environ.get("DISPLAY", ":0"))
    ws = os.path.join(runner, "bin", "wineserver")
    if os.path.exists(ws):
        subprocess.run([ws, "-k"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1)
    strip_hoyoprotect(prefix)
    mb = os.path.join(game, "mhypbase.dll")
    if not os.path.exists(mb) and os.path.exists(mb + ".bak"):
        os.rename(mb + ".bak", mb)
    # security-file stand-in (dispatchosglobal.yuanshen.com -> 127.0.0.1:443 via the shim)
    secport = int(m.get("linux", "secsrv_port", fallback="443") or 443)
    sechp = f"127.0.0.1:{secport}"
    if port_up(sechp):
        log(f"security-file stand-in already listening on {sechp}")
    else:
        secsrv = os.path.join(tools, "bin", "secsrv.py")
        secdir = os.path.join(tools, "secfile")
        payload = m.get("linux", "sec_payload", fallback="OSRELWin7.1.0.bin")
        if not os.path.isfile(secsrv):
            die(f"{secsrv} missing — the patch repo's [patch:linux] tools must include bin/secsrv.py")
        miss = [f for f in (payload, "cert.pem", "key.pem") if not os.path.isfile(os.path.join(secdir, f))]
        if miss:
            die(f"missing in {secdir}: {', '.join(miss)}. The 7.0.0 client needs HoYo's security "
                f"payload ({payload}) served locally under Wine; it is never bundled — copy it there.")
        start = unpriv_port_start()
        if secport < start and os.geteuid() != 0:
            die(f"binding {sechp} needs privileges: net.ipv4.ip_unprivileged_port_start is "
                f"{start}. Allow it once with  sudo sysctl -w net.ipv4.ip_unprivileged_port_start="
                f"{secport}  (persist: echo 'net.ipv4.ip_unprivileged_port_start={secport}' | sudo "
                f"tee /etc/sysctl.d/60-genshin.conf), then run again.")
        os.makedirs(os.path.join(tools, "logs"), exist_ok=True)
        with open(os.path.join(tools, "logs", "secsrv.out"), "ab") as lf:
            p = subprocess.Popen([sys.executable, "-I", secsrv], stdin=subprocess.DEVNULL,
                                 stdout=lf, stderr=subprocess.STDOUT,
                                 env=dict(os.environ, SEC_PAYLOAD=payload, SECSRV_PORT=str(secport)))
        procs.append(p)
        if not wait_port(sechp, 10, p):
            die(f"security-file stand-in failed to bind {sechp} — see {tools}/logs/secsrv.out")
        log(f"security-file stand-in on {sechp} (payload {payload})")
    so = preload_path(ensure_shim(tools))
    env["LD_PRELOAD"] = so + (":" + os.environ["LD_PRELOAD"] if os.environ.get("LD_PRELOAD") else "")
    exe = "Z:" + os.path.join(game, "GenshinImpact.exe").replace("/", "\\")
    cmd = [wine, r"c:\windows\system32\steam.exe", exe]
    glog = os.path.join(install, "logs", "game.log")
    log(f"game$ {' '.join(cmd)}   (log: {glog}; force-kill: WINEPREFIX={prefix} {ws} -k)")
    try:
        os.remove(os.path.join(game, "driverError.log"))
    except OSError:
        pass
    with open(glog, "wb") as lf:
        rc = subprocess.run(cmd, cwd=game, env=env, stdout=lf, stderr=subprocess.STDOUT).returncode
    log(f"game exited (code {rc})")
    de = os.path.join(game, "driverError.log")
    if os.path.isfile(de):
        with open(de, errors="replace") as fh:
            log("anticheat driver error: " + (fh.read().strip().splitlines() or [""])[-1])
    return rc


def run_windows(game):
    exe = os.path.join(game, "GenshinImpact.exe")
    log(f"game$ {exe}")
    try:
        return subprocess.run([exe], cwd=game).returncode
    except OSError as e:
        if getattr(e, "winerror", None) != 740:            # 740: requires elevation
            raise
        os.startfile(exe, "runas")
        input("[patcher] the game was started elevated; press Enter here after it exits ...")
        return 0


def cmd_run(a):
    install = find_install(a.install)
    m = load_manifest(install)
    game = m.get("install", "game_dir")
    osname = m.get("install", "platform")
    listen = m.get("install", "listen")
    dispatch = parse_hostport(a.dispatch, "--dispatch") if a.dispatch else m.get("install", "dispatch")
    forward = dispatch not in (DISPATCH_LISTEN, listen)
    if not os.path.isfile(os.path.join(game, "GenshinImpact.exe")):
        die(f"game missing: {game}/GenshinImpact.exe")
    dll = os.path.join(game, "GenshinImpact_Data", "Plugins", "Astrolabe.dll")
    if os.path.isfile(dll) and PATCH_MARKER not in open(dll, "rb").read():
        log("WARNING: Astrolabe.dll does not look patched — re-run patch")
    procs = []
    try:
        if forward:
            if port_up(listen):
                die(f"{listen} is already in use (local server running? stop it with run-server "
                    f"--stop) — the forwarder to {dispatch} needs it")
            cmd = [sys.executable, "-I", os.path.join(m.get("install", "tools_dir"), "lunagc-forward.py"),
                   "--listen", listen, "--target", dispatch]
            log("forward$ " + " ".join(cmd))
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL)
            procs.append(p)
            if not wait_port(listen, 5, p):
                die("forwarder did not come up")
        elif m.getboolean("server", "enabled", fallback=False):
            if not port_up(listen):
                log("local server not running — starting it in the background")
                logs = os.path.join(install, "logs")
                os.makedirs(logs, exist_ok=True)
                p = spawn_detached(["run-server", install], os.path.join(logs, "server.log"))
                if not wait_port(listen, a.wait, p):
                    die(f"server did not open {listen} within {a.wait}s — see {logs}/server.log")
                log(f"server up on {listen} (leave it running; stop with run-server --stop)")
        elif not port_up(listen):
            log(f"WARNING: nothing listens on {listen} — start your server first")
        if a.dry_run:
            log("dry run: not starting the game")
            return
        rc = run_linux(install, m, game, procs) if osname == "linux" else run_windows(game)
        if rc:
            sys.exit(rc)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            stop_proc(p)


# ================================================================= wizard
DEFAULT_GAME_VERSION = "7.0.0"


class WizardEOF(Exception):
    pass


def ask(q, default=""):
    try:
        r = input(f"[patcher] {q}" + (f" [{default}]" if default else "") + ": ").strip()
    except EOFError:
        print()
        raise WizardEOF        # no answer is never a yes: stop instead of taking defaults
    return r or default


def ask_yn(q, default):
    while True:
        r = ask(f"{q} ({'Y/n' if default else 'y/N'})").lower()
        if not r:
            return default
        if r in ("y", "yes"):
            return True
        if r in ("n", "no"):
            return False


def step(fn, ns):
    try:
        fn(ns)
        return True
    except SystemExit as e:
        if e.code in (0, None):
            return True
        log("step failed — fix the error above, then re-run the wizard or the subcommand")
        return False


def cmd_wizard(_a=None):
    try:
        _wizard()
    except WizardEOF:
        log("input ended — wizard stopped; nothing further was run")


def _wizard():
    print("genshin-patcher guided setup: download -> patch -> server -> game. "
          "Every step asks first; Enter takes the [default].\n")
    install = os.path.abspath(os.path.expanduser(ask("Install directory", os.path.join(os.getcwd(), "Genshin"))))
    game = None
    if os.path.isfile(os.path.join(install, MANIFEST)):
        game = load_manifest(install).get("install", "game_dir")
        log(f"found a patched install for {game}")
    if ask_yn("Step 1/4: download a clean game?", game is None):
        src = ask("Source: 'official' or a custom mirror URL", "official")
        ver = ask("Version", DEFAULT_GAME_VERSION)
        audio = ask("Voice-over(s) (English, Japanese, Chinese, Korean, comma list, none)", "English")
        ns = argparse.Namespace(outdir=install, url=None if src == "official" else src,
                                version=ver, audio=audio, with_videos=False, yes=False)
        if not step(cmd_download, ns):
            return
        game = os.path.join(install, ver)
    elif game is None:
        guess = next((os.path.join(install, d) for d in sorted(os.listdir(install))
                      if os.path.isfile(os.path.join(install, d, "GenshinImpact.exe"))), "") \
            if os.path.isdir(install) else ""
        game = os.path.abspath(os.path.expanduser(ask("Existing game directory", guess)))
    if ask_yn("Step 2/4: patch the game for a private server?", True):
        repo = ask("Patch repo (git URL or local path)", DEFAULT_PATCH_REPO)
        if not repo:
            log("no repo given — skipping the patch step")
        else:
            ref = ask("Branch/tag/commit (empty = repo default)", "")
            disp = ask("Dispatch server HOST:PORT", DISPATCH_LISTEN)
            ns = argparse.Namespace(game_dir=game, repo=repo, ref=ref or None, platform="auto",
                                    dispatch=disp, server_dir=None, install_dir=install,
                                    no_server=False, game_version=None, yes=False, runner=None,
                                    wine_prefix=None)
            if not step(cmd_patch, ns):
                return
    if not os.path.isfile(os.path.join(install, MANIFEST)):
        log("not patched — nothing to run. Done.")
        return
    m = load_manifest(install)
    if m.getboolean("server", "enabled", fallback=False) and \
       ask_yn("Step 3/4: start the local server now (in the background)?", True):
        if not step(cmd_run_server, argparse.Namespace(install=install, detach=True, stop=False,
                                                       wait=300)):
            return
    if ask_yn("Step 4/4: start the game now?", True):
        disp = ask("Dispatch HOST:PORT", m.get("install", "dispatch"))
        step(cmd_run, argparse.Namespace(install=install, dispatch=disp, dry_run=False, wait=300))
    me = os.path.join(install, "genshin-patcher.py")
    log(f"later: python3 {me} run-server   |   python3 {me} run   |   "
        f"python3 {me} run-server --stop")


# ================================================================= CLI
def build_parser():
    ap = argparse.ArgumentParser(
        prog="genshin-patcher",
        description="Get a clean Genshin base game (download), build mirrors (pack), apply a "
                    "private-server patch from a patch repo (patch), then run-server / run. "
                    "download, pack and patch never trigger each other. No arguments = wizard.",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--version", action="version", version=PACKER_ID)
    sub = ap.add_subparsers(dest="cmd", required=True,
                         metavar="{download,pack,repack,patch,run-server,run,wizard}")

    d = sub.add_parser("download", help="download a clean (unpatched) game",
                       description="Download a clean game into OUTDIR/<version>/ from HoYo "
                                   "(default) or a custom mirror (--url) that has a valid "
                                   f"{ASSET_CFG}. Writes config.ini. Never patches.")
    d.add_argument("outdir", metavar="OUTDIR", help="base output dir; files go to OUTDIR/<version>/")
    d.add_argument("--url", help="custom mirror: the version folder holding gameassets.cfg, or "
                                 "its parent with -v (http(s)://, ssh://, sftp://, host:path)")
    d.add_argument("-v", "--version", help="version, e.g. 7.0.0 (official default: latest; "
                                           "custom default: whatever the mirror's cfg says)")
    d.add_argument("-a", "--audio", default="English",
                   help="voice-over(s): English, Chinese, Japanese, Korean, a comma list, all or "
                        "none (default English)")
    d.add_argument("--with-videos", action="store_true", help="include cutscene videos (official)")
    d.add_argument("--yes", "-y", action="store_true", help="don't prompt (official source)")
    d.set_defaults(func=cmd_download)

    p = sub.add_parser("pack", help="build a chunked mirror (+ gameassets.cfg) from an install",
                       usage="%(prog)s SRC_DIR OUT_DIR [-v VER] [--chunk 2G] [--level 9] "
                             "[--min-free 5G] [--delete-source]\n       %(prog)s --cfg-only OUT_DIR [-v VER]",
                       description="Turn an installed, unpatched game into OUT_DIR/<set>/"
                                   "Genshin-<ver>-<set>.cNNN.7z + INDEX per set + SHA256SUMS + "
                                   f"{ASSET_CFG}. Re-run the same command to resume. "
                                   f"--cfg-only only (re)writes {ASSET_CFG} from the INDEX "
                                   "files of an already-packed folder.")
    p.add_argument("dirs", nargs="+", metavar="DIR", help="SRC_DIR OUT_DIR, or OUT_DIR with --cfg-only")
    p.add_argument("-v", "--version", help="version label (default: basename of SRC_DIR / OUT_DIR)")
    p.add_argument("--cfg-only", action="store_true",
                   help=f"write OUT_DIR/{ASSET_CFG} from existing INDEX files; no chunk is read")
    p.add_argument("--chunk", type=parse_size, default=parse_size("2G"),
                   help="target chunk size (default 2G; a bigger file gets its own chunk)")
    p.add_argument("--level", type=parse_level, default=9,
                   help="7z compression level 0-9 (default 9 = LZMA2 ultra; 0 = store, the "
                        "2.0 behaviour). A resumed pack keeps the level it was started with")
    p.add_argument("--min-free", type=parse_size, default=parse_size("5G"),
                   help="free space to keep on OUT_DIR's disk on top of the next chunk (default 5G)")
    p.add_argument("--delete-source", action="store_true",
                   help="delete each chunk's source files once its archive is tested and its "
                        "listing matches (for disks that can't hold both copies)")
    p.set_defaults(func=cmd_pack)

    q = sub.add_parser("repack", help="recompress an existing chunked mirror in place",
                       description="Recompress every chunk listed in OUT_DIR/<set>/INDEX at "
                                   "--level, one chunk at a time: extract to OUT_DIR/.repack/, "
                                   "7z a, 7z t, compare the new listing (path, size, CRC) with "
                                   "the old one, then atomically replace the chunk. INDEX, "
                                   f"SHA256SUMS and {ASSET_CFG} are kept in step after each "
                                   "chunk and rewritten at the end. Resumable: re-run the "
                                   "same command. Chunk names do not change.")
    q.add_argument("out_dir", metavar="OUT_DIR", help="the packed version folder (holds game/INDEX)")
    q.add_argument("-v", "--version", help=f"version label (default: from {ASSET_CFG}, else "
                                           "the folder name)")
    q.add_argument("--level", type=parse_level, default=9,
                   help="target 7z level 0-9 (default 9). A resumed repack keeps its level")
    q.add_argument("--min-free", type=parse_size, default=parse_size("5G"),
                   help="free space to keep on top of 2x the chunk being recompressed (default 5G)")
    q.add_argument("--threads", type=int, metavar="N",
                   help="7z -mmt=N (default: 7z decides, i.e. all cores; LZMA2 -mx=9 needs "
                        "several hundred MB of RAM per 2 threads)")
    q.add_argument("--force", action="store_true",
                   help="also recompress chunks that are already LZMA-compressed (their exact "
                        "level can't be read back from the archive)")
    q.set_defaults(func=cmd_repack)

    t = sub.add_parser("patch", help="apply a private-server patch from a patch repo",
                       description=f"Clone a patch repo, validate its {PATCH_CFG} against the "
                                   "installed game, show the plan, confirm, then fetch/build the "
                                   "paired server, apply the patch files and install launch "
                                   "tooling.")
    t.add_argument("game_dir", metavar="GAME_DIR", help="installed game (contains GenshinImpact.exe)")
    t.add_argument("--repo", required=True, help="patch repo: https:// git URL, file:// URL or local path")
    t.add_argument("--ref", help="branch, tag or commit (default: the repo's HEAD)")
    t.add_argument("--platform", choices=["auto", "windows", "linux"], default="auto")
    t.add_argument("--dispatch", metavar="HOST:PORT",
                   help=f"dispatch server (default: the cfg's dispatch_default, normally "
                        f"{DISPATCH_LISTEN} = the paired local server). Anything else installs a "
                        f"forwarder {DISPATCH_LISTEN} -> HOST:PORT and skips the local server")
    t.add_argument("--install-dir", metavar="DIR",
                   help=f"where {MANIFEST}, tools/, server/, runner/, prefix/, logs/ go "
                        "(default: the parent of GAME_DIR; <parent>/<game>-launcher if that "
                        "parent is $HOME, /home, / or a drive root)")
    t.add_argument("--server-dir", metavar="DIR", help="where to put the local server "
                                                        "(default: <install>/server; must be empty)")
    t.add_argument("--runner", metavar="DIR", help="Linux: use this Wine/Proton build (dir with "
                                                    "bin/wine) instead of the cfg's runner_url")
    t.add_argument("--wine-prefix", metavar="DIR", help="Linux: use this prefix (default "
                                                         "<install>/prefix; an existing one is not modified)")
    t.add_argument("--no-server", action="store_true", help="don't install/build a local server")
    t.add_argument("--game-version", metavar="VER", help="installed version, if it can't be detected")
    t.add_argument("--yes", "-y", action="store_true", help="don't ask for confirmation")
    t.set_defaults(func=cmd_patch)

    r = sub.add_parser("run-server", help="start the paired local server (MongoDB + LunaGC)",
                       description=f"Start MongoDB (own data dir in the install) and the server "
                                   f"recorded in INSTALL/{MANIFEST}. Foreground by default.")
    r.add_argument("install", nargs="?", metavar="INSTALL",
                   help="install dir (default: this script's dir, then the current dir)")
    r.add_argument("--detach", action="store_true", help="run in the background (log: INSTALL/logs/server.log)")
    r.add_argument("--stop", action="store_true", help="stop a background server")
    r.add_argument("--wait", type=int, default=300, help="with --detach: seconds to wait for the "
                   "dispatch port; with --stop: for the server to exit (min 60) before it is killed")
    r.set_defaults(func=cmd_run_server)

    g = sub.add_parser("run", help="start the patched game",
                       description="Start the game recorded in INSTALL/launcher.cfg: forwarder if "
                                   "the dispatch is remote, local server if needed (background), "
                                   "then the client (Linux: security-file stand-in, host shim, "
                                   "Wine steam.exe chain).")
    g.add_argument("install", nargs="?", metavar="INSTALL",
                   help="install dir or patched game dir (default: this script's dir, then cwd)")
    g.add_argument("--dispatch", metavar="HOST:PORT", help="override the dispatch server for this run")
    g.add_argument("--wait", type=int, default=300, help="seconds to wait for a local server to come up")
    g.add_argument("--dry-run", action="store_true", help="start forwarder/server, but not the game")
    g.set_defaults(func=cmd_run)

    w = sub.add_parser("wizard", help="guided setup: download -> patch -> server -> game (default)")
    w.set_defaults(func=cmd_wizard)
    return ap


def main(argv):
    if sys.version_info < (3, 13):
        die("Python 3.13+ is required")
    if not argv:
        return cmd_wizard()
    a = build_parser().parse_args(argv)
    a.func(a)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        print("\n[patcher] interrupted", file=sys.stderr); sys.exit(130)
