"""Mods: an optional mod loader (XXMI libs + GIMI package + a small helper), the user's mod
folders, archive installs, and a GameBanana client to find and install mods.

Everything lives under <data_dir>/mods/ — nothing is written into the game folder or the Wine
prefix:
    mods/gimi/     the importer folder: d3d11.dll + d3dcompiler_47.dll (XXMI) and the GIMI
                   package (d3dx.ini, Core/, ShaderFixes/, Mods/)
    mods/loader/   3dmloader.dll (XXMI) and gipsl-modloader.exe (the helper, source in
                   tools/mod-loader-helper/)
    mods/trash/    removed mods (moved here, never deleted)
    mods/mods.json where each installed mod came from (GameBanana id, file, version, date)
A mod is a folder in gimi/Mods/; a folder whose name starts with DISABLED is ignored by the
loader, which is how mods are switched off.

No Tk in here: the GUI runs these functions as background jobs."""
from datetime import datetime, timedelta, timezone

import ast, collections, hashlib, html, io, json, math, os, re, shutil, stat, subprocess, tempfile, threading
import time, urllib.error, urllib.parse, urllib.request, zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed

from .common import (archive_problems, check_cancel, confirm, die, download, extract_archive, http_open,
                     http_request, log, md5_file, popen_hidden, progress, rmtree)

XXMI_URL = ("https://github.com/SpectrumQT/XXMI-Libs-Package/releases/download/v1.4.4/"
            "XXMI-PACKAGE-v1.4.4.zip")
XXMI_SHA256 = "c71edc12547bdeff5f1a5fd2e73e0797d8016f5bc7f9f286f1d58c04dabc5d3d"
GIMI_URL = ("https://github.com/SilentNightSound/GIMI-Package/releases/download/v8.9.4/"
            "GIMI-PACKAGE-v8.9.4.zip")
GIMI_SHA256 = "e78089067e4852ee672f0062e41a1c1d0351ecc421c1fc7cdb90832b0f3f6da8"
HELPER_URL = ("https://github.com/Oroborius/GI-PS-Launcher/releases/download/"
              "mod-loader-helper-1/gipsl-modloader.exe")
HELPER_SHA256 = "94bc840682329f8cb67b44d4eb825b50bf007326cdf9f153f8ef4aea1e40d296"
HELPER_NAME = "gipsl-modloader.exe"
GAME_EXE = "GenshinImpact.exe"
# The helper starts as soon as the game process exists: its hook has to be set before the game
# opens its first window, because the importer must be there before the Direct3D device is made
# (later and no mod applies). Not before the launch: under Wine the game fails to start when
# something else started the prefix first.
HELPER_DELAY = 0                  # extra seconds after the game process appeared (see helper_delay)
DETECT_TIMEOUT = 5                # start the helper anyway when the game process is not seen
DISABLED = "DISABLED"
MAX_UNPACKED = 4 << 30            # refuse archives that unpack to more than this
MAX_FILES = 50000

# [Loader] keys of the package's d3dx.ini that point the importer at our helper
LOADER_INI = (("loader", HELPER_NAME), ("target", GAME_EXE), ("require_admin", "false"))
# ... and the keys taken out of it: the launcher starts the game itself, and the importer reports
# a blank "launch =" as a parse error
LOADER_DROP = ("launch",)


# ================================================================= layout
def mods_root(data_dir):
    return os.path.join(data_dir, "mods")


def importer_dir(data_dir):
    return os.path.join(mods_root(data_dir), "gimi")


def loader_dir(data_dir):
    return os.path.join(mods_root(data_dir), "loader")


def mods_folder(data_dir):
    return os.path.join(importer_dir(data_dir), "Mods")


def trash_dir(data_dir):
    return os.path.join(mods_root(data_dir), "trash")


def meta_path(data_dir):
    return os.path.join(mods_root(data_dir), "mods.json")


def loader_paths(data_dir):
    return {"loader": os.path.join(loader_dir(data_dir), "3dmloader.dll"),
            "helper": os.path.join(loader_dir(data_dir), HELPER_NAME),
            "importer": os.path.join(importer_dir(data_dir), "d3d11.dll"),
            "compiler": os.path.join(importer_dir(data_dir), "d3dcompiler_47.dll"),
            "ini": os.path.join(importer_dir(data_dir), "d3dx.ini")}


def _marker(data_dir):
    return os.path.join(mods_root(data_dir), "loader.json")


def _wanted():
    return {"xxmi": XXMI_SHA256, "gimi": GIMI_SHA256, "helper": HELPER_SHA256}


# ================================================================= d3dx.ini
SECTION_RE = re.compile(r'^\s*\[([^\]]*)\]\s*(?:[;#].*)?$')


def patch_d3dx_ini(text):
    """Point the package's [Loader] section at our helper (LOADER_INI) and remove LOADER_DROP,
    keeping everything else (line endings included). Idempotent: patching patched text returns
    it unchanged."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += nl
    start = end = None
    for i, ln in enumerate(lines):
        m = SECTION_RE.match(ln.rstrip("\r\n"))
        if m is None:
            continue
        if start is not None:
            end = i
            break
        if m.group(1).strip().lower() == "loader":
            start = i
    if start is None:
        lines[0:0] = [f"[Loader]{nl}", nl]
        start, end = 0, 1
    elif end is None:
        end = len(lines)
    for key in LOADER_DROP:
        pat = re.compile(r'^\s*' + re.escape(key) + r'\s*=', re.I)
        for i in reversed(range(start + 1, end)):
            if pat.match(lines[i]):
                del lines[i]
                end -= 1
    for key, val in LOADER_INI:
        new = f"{key} = {val}{nl}"
        pat = re.compile(r'^\s*' + re.escape(key) + r'\s*=', re.I)
        hits = [i for i in range(start + 1, end) if pat.match(lines[i])]
        if hits:
            for i in reversed(hits[1:]):         # a duplicate would make the result ambiguous
                del lines[i]
                end -= 1
            lines[hits[0]] = new
        else:
            at = end
            while at > start + 1 and not lines[at - 1].strip():
                at -= 1                          # before the section's trailing blank lines
            lines.insert(at, new)
            end += 1
    return "".join(lines)


def patch_ini_file(path):
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as fh:
        old = fh.read()
    new = patch_d3dx_ini(old)
    if new != old:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(new)
        return True
    return False


# ================================================================= safe extraction
def _zip_entries(zf):
    """The zip's members as 7-Zip-style listing dicts, so common.archive_problems judges them.
    Windows archivers write '\\' separators: those are normalised first."""
    out = []
    for zi in zf.infolist():
        mode = zi.external_attr >> 16
        attrs = "lrwxrwxrwx" if stat.S_ISLNK(mode) else (
            "-rw-r--r--" if stat.S_IFMT(mode) in (0, stat.S_IFREG, stat.S_IFDIR) else "crw-------")
        out.append({"Path": zi.filename.replace("\\", "/"), "Attributes": attrs,
                    "Folder": "+" if zi.is_dir() else "-", "Size": str(zi.file_size)})
    return out


def extract_zip(path, dest, only=None):
    """Extract a zip into dest (made if needed) after refusing unsafe names (absolute paths,
    '..', links), too many files or an absurd unpacked size. only: a set of member names to
    extract (others are skipped). Returns the extracted file count."""
    os.makedirs(dest, exist_ok=True)
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as e:
        die(f"{os.path.basename(path)}: not a readable zip archive ({e})")
    with zf:
        entries = _zip_entries(zf)
        bad = archive_problems(entries, windows=False)
        if bad:
            die(f"{os.path.basename(path)}: refusing to extract unsafe entries: "
                + ", ".join(f"{n!r} ({w})" for n, w in bad[:5]))
        if len(entries) > MAX_FILES or sum(zi.file_size for zi in zf.infolist()) > MAX_UNPACKED:
            die(f"{os.path.basename(path)}: too large to be a mod archive — refusing to unpack it")
        rd = os.path.realpath(dest)
        n = 0
        for zi, e in zip(zf.infolist(), entries):
            if only is not None and e["Path"] not in only:
                continue
            target = os.path.realpath(os.path.join(rd, *e["Path"].split("/")))
            if target != rd and not target.startswith(rd + os.sep):
                die(f"{os.path.basename(path)}: {zi.filename!r} would leave the target folder")
            if e["Folder"] == "+":
                os.makedirs(target, exist_ok=True)
                continue
            check_cancel()
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(zi) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            n += 1
    return n


def _no_links(root):
    for base, dirs, files in os.walk(root):
        for n in dirs + files:
            if os.path.islink(os.path.join(base, n)):
                die(f"the archive unpacked a symlink ({os.path.join(base, n)}) — refusing it")


def _archive_kind(path):
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
    except OSError as e:
        die(f"cannot read {path}: {e}")
    return "zip" if head[:2] == b"PK" else "7z"      # 7z, rar and the rest: through 7-Zip


# ================================================================= the loader
def loader_status(data_dir):
    """{ok, missing: [...], update: bool}: whether the loader is installed and current."""
    p = loader_paths(data_dir)
    missing = [k for k, v in p.items() if not os.path.isfile(v)]
    if not os.path.isdir(os.path.join(importer_dir(data_dir), "Core")):
        missing.append("Core")
    try:
        with open(_marker(data_dir), encoding="utf-8") as fh:
            have = json.load(fh)
    except (OSError, ValueError):
        have = {}
    stale = have != _wanted()
    return {"ok": not missing and not stale, "missing": missing, "update": stale and not missing}


def _fetch(url, sha, what, data_dir):
    from .runtime_linux import fetch_verified
    return fetch_verified(url, sha, os.path.join(data_dir, "downloads", "mods"), what)


def ensure_loader(data_dir, force=False):
    """Download (sha256-checked), unpack and configure the mod loader; a no-op when it is
    already installed and current. Never touches the Mods folder. Returns the loader paths."""
    if not force and loader_status(data_dir)["ok"]:
        patch_ini_file(loader_paths(data_dir)["ini"])        # cheap; keeps old installs right
        return loader_paths(data_dir)
    log("mod loader: installing")
    xxmi = _fetch(XXMI_URL, XXMI_SHA256, "mod loader (XXMI libs)", data_dir)
    gimi = _fetch(GIMI_URL, GIMI_SHA256, "mod loader (GIMI package)", data_dir)
    helper = _fetch(HELPER_URL, HELPER_SHA256, "mod loader helper", data_dir)
    ld, imp = loader_dir(data_dir), importer_dir(data_dir)
    os.makedirs(ld, exist_ok=True)
    os.makedirs(imp, exist_ok=True)
    tmp = os.path.join(mods_root(data_dir), "tmp-loader")
    rmtree(tmp)
    try:
        extract_zip(xxmi, tmp, only={"3dmloader.dll", "d3d11.dll", "d3dcompiler_47.dll"})
        for name, to in (("3dmloader.dll", ld), ("d3d11.dll", imp), ("d3dcompiler_47.dll", imp)):
            if not os.path.isfile(os.path.join(tmp, name)):
                die(f"the XXMI package has no {name}")
            os.replace(os.path.join(tmp, name), os.path.join(to, name))
        shutil.copyfile(helper, os.path.join(ld, HELPER_NAME) + ".tmp")
        os.replace(os.path.join(ld, HELPER_NAME) + ".tmp", os.path.join(ld, HELPER_NAME))
        rmtree(tmp)
        extract_zip(gimi, tmp)
        for item in os.listdir(tmp):
            dst = os.path.join(imp, item)
            if item == "Mods" and os.path.isdir(dst):
                continue                                   # the user's mods stay as they are
            if os.path.isdir(dst) and not os.path.islink(dst):
                rmtree(dst)
            elif os.path.lexists(dst):
                os.remove(dst)
            os.replace(os.path.join(tmp, item), dst)
    finally:
        rmtree(tmp)
    os.makedirs(mods_folder(data_dir), exist_ok=True)
    patch_ini_file(loader_paths(data_dir)["ini"])
    with open(_marker(data_dir), "w", encoding="utf-8") as fh:
        json.dump(_wanted(), fh)
    log(f"mod loader: installed in {mods_root(data_dir)}")
    return loader_paths(data_dir)


def launch_info(data_dir):
    """What a launch needs to start the loader, or None (a warning is logged) when it can't be
    prepared — the game is started anyway."""
    try:
        p = ensure_loader(data_dir)
    except (Exception, SystemExit) as e:        # die() raises SystemExit: never block the launch
        log(f"mods: could not prepare the mod loader ({e}) — starting the game without mods")
        return None
    return {"helper": p["helper"], "loader": p["loader"], "importer": p["importer"],
            "game_exe": GAME_EXE}


def helper_env(env, info, to_native=lambda p: p):
    """Environment of the helper process (to_native: host path -> path the helper sees)."""
    return dict(env, GIPSL_LOADER_DLL=to_native(info["loader"]),
                GIPSL_IMPORTER_DLL=to_native(info["importer"]),
                GIPSL_GAME_EXE=info.get("game_exe") or GAME_EXE)


def helper_delay(conf=None, environ=None):
    """Extra seconds between the game process appearing and the helper starting: the
    GIPSL_MOD_DELAY environment variable, else the "delay" key of the "mods" settings, else
    HELPER_DELAY. A value that is not a number from 0 to 600 is ignored with a warning."""
    environ = os.environ if environ is None else environ
    for name, val in (("GIPSL_MOD_DELAY", environ.get("GIPSL_MOD_DELAY")),
                      ('the "delay" mods setting', (conf or {}).get("delay"))):
        if val is None or val == "":
            continue
        try:
            n = float(val)
        except (TypeError, ValueError):
            n = -1
        if 0 <= n <= 600:
            return n
        log(f"mods: ignoring {name} = {val!r} (seconds from 0 to 600)")
    return HELPER_DELAY


ACTIVE_LINE = "mod loader: active in the game"          # printed by the helper (helper.c)


def start_helper(cmd, env, game_proc, procs, cwd=None, delay=HELPER_DELAY, game_seen=None,
                 detect_timeout=DETECT_TIMEOUT):
    """Call right after the game was launched. Starts the helper once game_seen() says the game
    process exists (None: it already does), plus `delay` seconds, and keeps it running for the
    session; its output goes to the launcher log. The caller stops everything in procs when
    the game exits.

    The helper prints ACTIVE_LINE only after it found the importer loaded in the game. After a
    late start (an extra delay, or the game process never seen) that does not mean mods apply,
    so the log does not call it active."""
    def gone():
        return game_proc is not None and game_proc.poll() is not None

    def wait(seconds, until=lambda: False):
        end = time.time() + seconds
        while not gone():
            if until():
                return True
            if time.time() >= end:
                break
            time.sleep(0.05)
        return False

    def run():
        late = f'{delay:g} s late (GIPSL_MOD_DELAY / the "delay" mods setting)' if delay else ""
        if game_seen is not None and not wait(detect_timeout, game_seen) and not gone():
            log("mods: the game process was not seen — starting the mod loader helper now")
            late = late or "possibly late (the game process was not seen)"
        wait(delay)
        if gone():
            return
        try:
            p = popen_hidden(cmd, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as e:
            log(f"mods: could not start the mod loader helper ({e})")
            return
        procs.append(p)
        log("mods: mod loader helper started")
        for line in iter(p.stdout.readline, b""):
            line = line.decode("utf-8", "replace").strip()
            if line == ACTIVE_LINE and late:
                log(f"mods: mod loader loaded into the game, {late}: mods apply only if F12 "
                    f"shows the mod guide there")
            elif line:
                log(line)
        log(f"mods: mod loader helper exited (code {p.wait()})")
    threading.Thread(target=run, daemon=True, name="modloader").start()


# ================================================================= installed mods + metadata
def base_name(folder):
    """A mod folder's name without the disabling prefix."""
    if folder.upper().startswith(DISABLED):
        folder = folder[len(DISABLED):].lstrip("_- ")
    return folder or "mod"


def is_enabled(folder):
    return not folder.upper().startswith(DISABLED)


def folder_name(base, enabled):
    return base if enabled else f"{DISABLED}_{base}"


def sanitize_name(name):
    name = re.sub(r"[^\w .()+\-\[\]&'!,]+", "_", str(name or ""))
    name = re.sub(r"\s+", " ", name).strip(" ._")[:80].strip(" .")
    return name or "mod"


def load_meta(data_dir):
    try:
        with open(meta_path(data_dir), encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        d = {}
    mods = d.get("mods") if isinstance(d, dict) else None
    return {"version": 1, "mods": {k: v for k, v in (mods or {}).items() if isinstance(v, dict)}}


def save_meta(data_dir, meta):
    os.makedirs(mods_root(data_dir), exist_ok=True)
    tmp = meta_path(data_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=1, sort_keys=True)
    os.replace(tmp, meta_path(data_dir))


def _tree_size(path):
    n = 0
    for base, _, files in os.walk(path):
        for f in files:
            try:
                n += os.path.getsize(os.path.join(base, f))
            except OSError:
                pass
    return n


def list_mods(data_dir, sizes=True):
    """Folders in Mods/ as [{folder, name, enabled, size, meta}] sorted by name."""
    root, meta = mods_folder(data_dir), load_meta(data_dir)["mods"]
    out = []
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for n in names:
        p = os.path.join(root, n)
        if not os.path.isdir(p) or os.path.islink(p):
            continue
        b = base_name(n)
        out.append({"folder": n, "name": b, "enabled": is_enabled(n),
                    "size": _tree_size(p) if sizes else 0, "meta": meta.get(b) or {}})
    return sorted(out, key=lambda m: m["name"].lower())


def _mod_path(data_dir, folder):
    if not folder or folder != os.path.basename(folder) or folder in (".", ".."):
        die(f"not a mod folder name: {folder!r}")
    p = os.path.join(mods_folder(data_dir), folder)
    if not os.path.isdir(p) or os.path.islink(p):
        die(f"no such mod folder: {folder}")
    return p


def set_enabled(data_dir, folder, enabled):
    """Rename the folder with/without the DISABLED prefix. Returns the new folder name."""
    p = _mod_path(data_dir, folder)
    new = folder_name(base_name(folder), enabled)
    if new == folder:
        return folder
    dst = os.path.join(mods_folder(data_dir), new)
    if os.path.lexists(dst):
        die(f"cannot rename {folder} to {new}: that folder already exists")
    os.rename(p, dst)
    return new


def remove_mod(data_dir, folder):
    """Move a mod to <data>/mods/trash/ (never deleted) and forget its metadata."""
    p = _mod_path(data_dir, folder)
    td = trash_dir(data_dir)
    os.makedirs(td, exist_ok=True)
    dst = os.path.join(td, f"{time.strftime('%Y%m%d-%H%M%S')}-{folder}")
    n = 1
    while os.path.lexists(dst):
        n += 1
        dst = os.path.join(td, f"{time.strftime('%Y%m%d-%H%M%S')}-{n}-{folder}")
    shutil.move(p, dst)
    meta = load_meta(data_dir)
    if meta["mods"].pop(base_name(folder), None) is not None:
        save_meta(data_dir, meta)
    log(f"mods: moved {folder} to {dst}")
    return dst


def install_archive(data_dir, path, name, meta=None, replace=None):
    """Install a mod archive (zip, or 7z/rar through 7-Zip) into Mods/. A single top-level
    folder in the archive becomes the mod folder, otherwise the contents are wrapped in a
    folder named after the mod. replace: the folder name of an installed mod this one
    updates (the old copy goes to the trash; its enabled/disabled state is kept). meta: the
    record kept in mods.json. Returns the new folder name."""
    os.makedirs(mods_folder(data_dir), exist_ok=True)
    tmp = os.path.join(mods_root(data_dir), "tmp-install")
    rmtree(tmp)
    try:
        if _archive_kind(path) == "zip":
            extract_zip(path, tmp)
        else:
            from .deps import ensure
            ensure(["7z"], data_dir, what="unpacking this mod archive")
            extract_archive(path, tmp)
        _no_links(tmp)
        items = [i for i in os.listdir(tmp) if i not in ("__MACOSX", ".DS_Store")]
        if not items:
            die(f"{os.path.basename(path)} is empty")
        if len(items) == 1 and os.path.isdir(os.path.join(tmp, items[0])):
            src, base = os.path.join(tmp, items[0]), base_name(sanitize_name(items[0]))
        else:
            src, base = tmp, base_name(sanitize_name(name))
        was_on = True
        if replace:
            was_on = is_enabled(replace)
            base = base_name(replace)
        elif any(os.path.lexists(os.path.join(mods_folder(data_dir), f))
                 for f in (base, folder_name(base, False))):
            die(f"a mod named {base!r} is already installed — remove it first")
        folder = folder_name(base, was_on)
        if replace:
            remove_mod(data_dir, replace)
        shutil.move(src, os.path.join(mods_folder(data_dir), folder))
    finally:
        rmtree(tmp)
    if meta:
        m = load_meta(data_dir)
        m["mods"][base] = dict(meta, installed=int(time.time()))
        save_meta(data_dir, m)
    log(f"mods: installed {folder}")
    return folder


# ================================================================= GameBanana
GB_API = "https://gamebanana.com/apiv11"
GB_GAME = 8552                    # Genshin Impact
GB_SORTS = (("newest", "Newest", "Generic_Newest"), ("liked", "Most liked", "Generic_MostLiked"),
            ("updated", "Recently updated", "Generic_LatestModified"))
GB_TTL = 600                      # seconds a list/search response is reused
GB_GAP = 1.0                      # minimum seconds between requests that hit the network
GB_TIMEOUT = 12                   # socket timeout; bounded reads also have a deadline
_gb_cache, _gb_lock, _gb_last = {}, threading.Lock(), [0.0]
_gb_images = collections.OrderedDict()
GB_IMAGE_LIMIT = 1 << 20
GB_IMAGE_CACHE_LIMIT = 12 << 20


def _clean(v, limit=200):
    """API text is data: no control characters, bounded length."""
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(v if v is not None else "")).strip()
    return s[:limit]


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _gb_url_ok(u):
    h = (urllib.parse.urlsplit(str(u or "")).hostname or "").lower()
    return str(u).startswith("https://") and (h == "gamebanana.com" or h.endswith(".gamebanana.com"))


def _gb_get(url, ttl=GB_TTL):
    # Recheck after each wait: cached requests never wait behind the throttle, and
    # cancelled/superseded jobs leave the queue without reserving a network slot.
    while True:
        check_cancel()
        with _gb_lock:
            now = time.monotonic()
            hit = _gb_cache.get(url)
            if hit and ttl and now - hit[0] < ttl:
                return hit[1]
            wait = _gb_last[0] + GB_GAP - now
            if wait <= 0:
                _gb_last[0] = now
                break
        time.sleep(min(wait, 0.1))
    try:
        with http_open(url, timeout=GB_TIMEOUT) as r:
            raw = _gb_read(r, 8 << 20, 20)
        check_cancel()
        data = json.loads(raw.decode("utf-8", "replace"))
    except TimeoutError:
        die(f"GameBanana: request timed out (socket timeout {GB_TIMEOUT}s); try again")
    except urllib.error.HTTPError as e:
        die(f"GameBanana: HTTP {e.code}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        die(f"GameBanana: {e}")
    if not isinstance(data, dict):
        die("GameBanana: unexpected response")
    with _gb_lock:
        _gb_cache[url] = (time.monotonic(), data)
    return data


def _gb_read(response, limit, seconds):
    """Bound memory and elapsed read time, including servers that drip-feed bytes."""
    end, raw = time.monotonic() + seconds, bytearray()
    read = getattr(response, "read1", response.read)
    while True:
        check_cancel()
        if time.monotonic() >= end:
            raise TimeoutError("GameBanana response deadline exceeded")
        chunk = read(min(65536, limit + 1 - len(raw)))
        if not chunk:
            return bytes(raw)
        raw.extend(chunk)
        if len(raw) > limit:
            raise ValueError("GameBanana response exceeds the size limit")


def gb_image_url_ok(url):
    """Preview images use only these two HTTPS hosts, including across redirects."""
    try:
        p = urllib.parse.urlsplit(url or "")
        return (p.scheme == "https" and p.hostname in ("gamebanana.com", "images.gamebanana.com")
                and p.port in (None, 443) and not p.username and not p.password)
    except (ValueError, TypeError):
        return False


def _preview_urls(record):
    media = record.get("_aPreviewMedia") or {}
    images = media.get("_aImages") if isinstance(media, dict) else None
    image = images[0] if isinstance(images, list) and images else {}
    if not isinstance(image, dict):
        return {"thumbnail": "", "preview": ""}
    urls = {}
    for key, fields in (("thumbnail", ("_sFile100", "_sFile220")),
                        ("preview", ("_sFile220", "_sFile100"))):
        base = image.get("_sBaseUrl")
        file = next((image.get(f) for f in fields if image.get(f)), "")
        url = base.rstrip("/") + "/" + file if isinstance(base, str) and isinstance(file, str) and file else ""
        urls[key] = url if gb_image_url_ok(url) else ""
    return urls


class _ImageRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not gb_image_url_ok(newurl):
            raise ValueError("GameBanana image redirected to an untrusted host")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def gb_image(url):
    """Size-capped preview bytes; bounded in-memory LRU, no files or Tk objects."""
    if not gb_image_url_ok(url):
        raise ValueError("Untrusted GameBanana image URL")
    with _gb_lock:
        if url in _gb_images:
            _gb_images.move_to_end(url)
            return _gb_images[url]
    opener = urllib.request.build_opener(_ImageRedirect())
    with opener.open(http_request(url), timeout=6) as response:
        if not gb_image_url_ok(response.geturl()):
            raise ValueError("Untrusted GameBanana image URL")
        raw = _gb_read(response, GB_IMAGE_LIMIT, 10)
    with _gb_lock:
        _gb_images[url] = raw
        _gb_images.move_to_end(url)
        while len(_gb_images) > 96 or sum(map(len, _gb_images.values())) > GB_IMAGE_CACHE_LIMIT:
            _gb_images.popitem(last=False)
    return raw


# Official global update days (UTC+8), not a projected six-week schedule.
# 2.7 was delayed; 3.0–3.2 lasted five weeks; Luna I–VIII are 6.0–6.7.
# Sources: https://www.hoyolab.com/article/6947169 (3.0–3.3),
# https://www.hoyolab.com/article/40794982 (Luna I),
# https://www.hoyolab.com/article/46078812 (7.0), and official update notices.
GENSHIN_RELEASES = {
    "1.0": "2020-09-28", "1.1": "2020-11-11", "1.2": "2020-12-23",
    "1.3": "2021-02-03", "1.4": "2021-03-17", "1.5": "2021-04-28", "1.6": "2021-06-09",
    "2.0": "2021-07-21", "2.1": "2021-09-01", "2.2": "2021-10-13",
    "2.3": "2021-11-24", "2.4": "2022-01-05", "2.5": "2022-02-16",
    "2.6": "2022-03-30", "2.7": "2022-05-31", "2.8": "2022-07-13",
    "3.0": "2022-08-24", "3.1": "2022-09-28", "3.2": "2022-11-02",
    "3.3": "2022-12-07", "3.4": "2023-01-18", "3.5": "2023-03-01",
    "3.6": "2023-04-12", "3.7": "2023-05-24", "3.8": "2023-07-05",
    "4.0": "2023-08-16", "4.1": "2023-09-27", "4.2": "2023-11-08",
    "4.3": "2023-12-20", "4.4": "2024-01-31", "4.5": "2024-03-13",
    "4.6": "2024-04-24", "4.7": "2024-06-05", "4.8": "2024-07-17",
    "5.0": "2024-08-28", "5.1": "2024-10-09", "5.2": "2024-11-20",
    "5.3": "2025-01-01", "5.4": "2025-02-12", "5.5": "2025-03-26",
    "5.6": "2025-05-07", "5.7": "2025-06-18", "5.8": "2025-07-30",
    "6.0": "2025-09-10", "6.1": "2025-10-22", "6.2": "2025-12-03",
    "6.3": "2026-01-14", "6.4": "2026-02-25", "6.5": "2026-04-08",
    "6.6": "2026-05-20", "6.7": "2026-07-01",
    "7.0": "2026-08-12", "7.1": "2026-09-23", "7.2": "2026-11-04",
}
_GAME_VERSION = re.compile(r"(?<![\d.])([1-9])\.([0-9x])(?!\d|\.\d|[a-z])", re.I)
TARGET_TEXT_LIMIT = 64 << 10      # characters of a page text that version detection reads


def _stated_version(texts, titled=False):
    """The game version the texts state, or ''. titled: texts[0] is the mod's title."""
    explicit, contextual = [], []
    for i, value in enumerate(texts):
        # the whole text, not the shortened one that is shown
        text = _plain(str(value or '')[:TARGET_TEXT_LIMIT], TARGET_TEXT_LIMIT).lower().replace("_", " ")
        for m in _GAME_VERSION.finditer(text):
            v = (int(m[1]), 0 if m[2] == 'x' else int(m[2]))
            before, after = text[max(0, m.start() - 200):m.start()], text[m.end():m.end() + 200]
            if (re.search(r"\b(?:for|compatible with|works with)\s+v?$", before)
                    or re.match(r"\s*(?:data|compatibility)\b", after)):
                explicit.append(v)
            elif (re.search(r"\b(?:genshin(?: impact)?|gi|update|patch|fix)\s*[-: ]*v?$", before)
                  or re.match(r"\s*[-: ]*(?:update|patch|fix)\b", after)
                  or (titled and i == 0 and before.rfind('(') > before.rfind(')')
                      and ')' in after)):
                contextual.append(v)
    hits = explicit or contextual
    return '.'.join(map(str, max(hits))) if hits else ''


def mod_target_version(record_or_details, file_name=None):
    """Return (X.Y, text/date) or ('', ''). Accept raw API or parsed records.

    file_name: the one download being installed. Its name wins, then the page's own text,
    then the date; the names of other downloads are ignored. Without it (browsing), all
    file names count together with the page text.

    Explicit 'for X.Y' / 'X.Y data' compatibility beats other contextual numbers:
    Adventure Map+ '7.2 (7.0 data)' targets 7.0, not its own 7.2 release.
    Otherwise choose the highest contextual version, ignoring bare mod versions and
    three-component numbers. 'for 4.x' means the family's minimum, 4.0.
    Date fallback is an estimate using the official update day in UTC+8.
    """
    r = record_or_details
    if (file_name is None and r.get('target_source') in ('text', 'date')
            and _GAME_VERSION.fullmatch(str(r.get('target_version', '')))):
        return r['target_version'], r['target_source']
    name = r.get('_sName') or r.get('name') or r.get('title') or ''
    # Index/Search/ProfilePage expose _sVersion (the mod's release), but no
    # separate game-version/compatibility field in the live API (2026-12-07).
    # _sDescription is the short subtitle, _sText the page body.
    texts = [name, r.get('_sVersion') or r.get('version') or '',
             r.get('_sDescription') or r.get('description') or '', r.get('_sText') or '']
    if file_name is None:
        files = r.get('_aFiles') or r.get('files') or []
        texts += [f.get('_sFile') or f.get('name') or '' for f in files if isinstance(f, dict)]
        stated = _stated_version(texts, titled=True)
    else:
        stated = _stated_version([file_name]) or _stated_version(texts, titled=True)
    if stated:
        return stated, 'text'
    ts =(r.get('_tsDateUpdated') or r.get('_tsDateModified') or r.get('updated')
          or r.get('_tsDateAdded') or r.get('added'))
    try:
        day = datetime.fromtimestamp(float(ts), timezone(timedelta(hours=8))).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return '', ''
    live = [v for v, date in GENSHIN_RELEASES.items() if date <= day]
    return (live[-1], 'date') if live else ('', '')


def _target_fields(record, file_name=None):
    version, source = mod_target_version(record, file_name)
    return {"target_version": version, "target_source": source}


def _version_pair(value):
    m = re.fullmatch(r"([1-9])\.(\d+)(?:\.\d+)?", str(value or ''))
    return (int(m[1]), int(m[2])) if m else None


def target_is_newer(target, game_version, source="text"):
    """Unknown game versions never warn; compare major/minor numerically. Only a version the
    mod states itself warns: a date estimate is shown but never warns (new outfits for old
    characters usually work on older game versions)."""
    if source != "text":
        return False
    a, b = _version_pair(target), _version_pair(game_version)
    return a is not None and b is not None and a > b


def parse_listing(data):
    """{records: [{id, name, author, likes, views, updated, added, url, category,
    thumbnail, preview, mature}], total, perpage} from a Mod/Index or Search response."""
    meta = data.get("_aMetadata") or {}
    out = []
    for r in data.get("_aRecords") or []:
        if not isinstance(r, dict) or not _int(r.get("_idRow")):
            continue
        url = r.get("_sProfileUrl")
        out.append({"id": _int(r["_idRow"]), "name": _clean(r.get("_sName")),
                    "author": _clean((r.get("_aSubmitter") or {}).get("_sName")),
                    "likes": _int(r.get("_nLikeCount")), "views": _int(r.get("_nViewCount")),
                    "updated": _int(r.get("_tsDateUpdated") or r.get("_tsDateModified") or r.get("_tsDateAdded")),
                    **_target_fields(r),
                    "added": _int(r.get("_tsDateAdded")),
                    "category": _clean((r.get("_aRootCategory") or {}).get("_sName"), 60),
                    # GameBanana's own adult/mature flag (hidden or warned on the site by default)
                    "mature": bool(r.get("_bHasContentRatings"))
                              or r.get("_sInitialVisibility", "show") not in ("show", None),
                    **_preview_urls(r),
                    "url": url if _gb_url_ok(url) else f"https://gamebanana.com/mods/{_int(r['_idRow'])}"})
    return {"records": out, "total": _int(meta.get("_nRecordCount")),
            "perpage": _int(meta.get("_nPerpage")) or len(out) or 1}


def gb_list(page=1, sort="newest", query=""):
    """One page of Genshin mods: a name search (relevance order) when query is given, otherwise
    the index in the chosen sort (newest / liked / updated)."""
    page = max(1, int(page))
    if query.strip():
        url = (f"{GB_API}/Util/Search/Results?_sSearchString={urllib.parse.quote(query.strip())}"
               f"&_idGameRow={GB_GAME}&_sModelName=Mod&_nPage={page}")
    else:
        key = {k: v for k, _, v in GB_SORTS}.get(sort, GB_SORTS[0][2])
        url = (f"{GB_API}/Mod/Index?_nPerpage=20&_nPage={page}"
               f"&_aFilters[Generic_Game]={GB_GAME}&_sSort={key}")
    res = parse_listing(_gb_get(url))
    res["pages"] = max(1, math.ceil(res["total"] / res["perpage"])) if res["total"] else 1
    res["page"] = page
    return res


def _plain(htmltext, limit=400):
    t = html.unescape(re.sub(r"<[^<>]*>", " ", str(htmltext or "")))   # linear on stray '<'
    return _clean(re.sub(r"\s+([.,;:])", r"\1", re.sub(r"\s+", " ", t)), limit)


def parse_details(data, mod_id=0):
    """{id, name, version, updated, license, author, url, files: [{id, name, url, size, md5,
    av, clean}]} from a ProfilePage response."""
    files = []
    for f in data.get("_aFiles") or []:
        if not isinstance(f, dict) or not _int(f.get("_idRow")):
            continue
        av = _clean(f.get("_sAvResult"), 40)
        url = f.get("_sDownloadUrl")
        files.append({"id": _int(f["_idRow"]), "name": os.path.basename(_clean(f.get("_sFile"), 120)),
                      "url": url if _gb_url_ok(url) else "", "size": _int(f.get("_nFilesize")),
                      "md5": _clean(f.get("_sMd5Checksum"), 32).lower(),
                      "av": av or "not scanned", "clean": av == "clean",
                      "added": _int(f.get("_tsDateAdded")),
                      **_target_fields(data, _clean(f.get("_sFile"), 300))})
    mid = _int(data.get("_idRow")) or mod_id
    url = data.get("_sProfileUrl")
    return {"id": mid, "name": _clean(data.get("_sName")), "version": _clean(data.get("_sVersion"), 40),
            "updated": _int(data.get("_tsDateUpdated") or data.get("_tsDateModified") or data.get("_tsDateAdded")),
            **_target_fields(data), "license": _plain(data.get("_sLicense")),
            "author": _clean((data.get("_aSubmitter") or {}).get("_sName")),
            "url": url if _gb_url_ok(url) else f"https://gamebanana.com/mods/{mid}",
            "files": files}


def gb_details(mod_id, fresh=False):
    return parse_details(_gb_get(f"{GB_API}/Mod/{int(mod_id)}/ProfilePage", 0 if fresh else GB_TTL),
                         int(mod_id))


def gb_install(data_dir, mod_id, file_id, allow_unclean=False, replace=None, game_version=""):
    """Download one file of a GameBanana mod, check its md5 (when given) and install it.
    A file whose scan result is not 'clean' needs allow_unclean (the GUI asks first)."""
    d = gb_details(mod_id, fresh=True)
    f = next((x for x in d["files"] if x["id"] == int(file_id)), None)
    if f is None or not f["url"]:
        die("GameBanana: that file is not available any more")
    if not f["clean"] and not allow_unclean:
        die(f"{f['name']}: GameBanana's scan result is '{f['av']}' — not installing without confirmation")
    # the chosen file's own target: another download of the page may be for another version
    if target_is_newer(f.get("target_version"), game_version, f.get("target_source")):
        game = '.'.join(game_version.split('.')[:2])
        if not confirm(f"Made for {f['target_version']}, your game is {game}; install anyway?", False):
            die("Mod installation cancelled")
    if f["size"] > 2 << 30:
        die(f"{f['name']} is {f['size'] >> 20} MiB — too large for a mod")
    dl = os.path.join(data_dir, "downloads", "mods")
    os.makedirs(dl, exist_ok=True)
    dest = os.path.join(dl, f"{d['id']}-{f['id']}-{sanitize_name(f['name'])}")
    log(f"mods: downloading {f['name']} from GameBanana")
    try:
        download(f["url"], dest)
    except (urllib.error.URLError, OSError) as e:
        die(f"download failed: {e}")
    try:
        if f["md5"] and md5_file(dest) != f["md5"]:
            die(f"{f['name']}: md5 mismatch — refusing to install it")
        return install_archive(data_dir, dest, d["name"] or f"gamebanana-{d['id']}", replace=replace,
                               meta={"gamebanana": d["id"], "file": f["id"], "file_name": f["name"],
                                     "title": d["name"], "version": d["version"],
                                     "updated": d["updated"], "url": d["url"],
                                     "target_version": f.get("target_version", ""),
                                     "target_source": f.get("target_source", "")})
    finally:
        try:
            os.remove(dest)
        except OSError:
            pass


def check_updates(data_dir):
    """{base name: details} for tracked GameBanana mods whose page has a newer update than the
    installed one. One request per tracked mod, so this runs only when asked."""
    out = {}
    for base, m in load_meta(data_dir)["mods"].items():
        if not m.get("gamebanana"):
            continue
        check_cancel()
        d = gb_details(m["gamebanana"], fresh=True)
        if d["updated"] > _int(m.get("updated")) and d["files"]:
            out[base] = d
    return out


def gb_update(data_dir, folder, allow_unclean=False, game_version=""):
    """Install the newest upload of a tracked GameBanana mod over its folder (the old copy goes
    to the trash). Picks the file with the same name as before, else the first one."""
    m = load_meta(data_dir)["mods"].get(base_name(folder)) or {}
    if not m.get("gamebanana"):
        die(f"{folder} was not installed from GameBanana — nothing to update from")
    d = gb_details(m["gamebanana"], fresh=True)
    f = next((x for x in d["files"] if x["name"] == m.get("file_name")), None) or \
        (d["files"][0] if d["files"] else None)
    if f is None:
        die("GameBanana: this mod has no files")
    return gb_install(data_dir, m["gamebanana"], f["id"], allow_unclean, replace=folder, game_version=game_version)


# ================================================================= compatibility
# A mod applies only where its [TextureOverride] hashes exist in the game. Two public sources,
# downloaded at run time (neither is shipped with the launcher, nothing downloaded is run):
#   GI-Model-Importer-Assets (GPL-3.0), hash.json files: hashes the game uses
#     https://github.com/SilentNightSound/GI-Model-Importer-Assets
#   SilentNightSound's "Fix All Character Mods" script (CC BY-NC-ND 4.0): old -> new hash maps
#     per game update  https://gamebanana.com/tools/16433
# Neither is a snapshot of one game version: a hash in neither is unknown, not broken.
ASSETS_TREE_URL = ("https://api.github.com/repos/SilentNightSound/GI-Model-Importer-Assets/"
                   "git/trees/main?recursive=1")
ASSETS_RAW_URL = "https://raw.githubusercontent.com/SilentNightSound/GI-Model-Importer-Assets/main/"
FIX_TOOL_ID = 16433
INDEX_TTL = 7 * 86400
INI_LIMIT = 8 << 20
_HASH_LINE = re.compile(r"\s*hash\s*=\s*(?:0x)?([0-9a-f]{8})\s*(?:[;#].*)?", re.I)


def mod_hashes(folder, incomplete=None):
    """The hashes of every [TextureOverride...] section in the folder's .ini files, lowercase.
    DISABLED files and subfolders are skipped, as the loader skips them. incomplete: a list
    that gets every path that could not be read to its end."""
    found = set()
    missed = [] if incomplete is None else incomplete
    for base, dirs, files in os.walk(folder, onerror=lambda e: missed.append(e.filename)):
        dirs[:] = [d for d in dirs if is_enabled(d)]
        for name in files:
            low = name.lower()
            if not low.endswith(".ini") or low == "desktop.ini" or not is_enabled(name):
                continue
            check_cancel()
            path = os.path.join(base, name)
            try:
                with open(path, "rb") as fh:
                    raw = fh.read(INI_LIMIT + 1)
            except OSError:
                missed.append(path)
                continue
            if len(raw) > INI_LIMIT:
                missed.append(path)
                continue
            utf16 = raw[:2] in (b"\xff\xfe", b"\xfe\xff")
            wanted = False
            for line in raw.decode("utf-16" if utf16 else "utf-8-sig", "replace").splitlines():
                section = SECTION_RE.match(line)
                if section:
                    wanted = section[1].strip().lower().startswith("textureoverride")
                elif wanted:
                    m = _HASH_LINE.fullmatch(line)
                    if m:
                        found.add(m[1].lower())
    return found


def _index_url_ok(url):
    try:
        p = urllib.parse.urlsplit(url or "")
        host = p.hostname or ""
        return (p.scheme == "https" and p.port in (None, 443) and not p.username and not p.password
                and (host in ("api.github.com", "raw.githubusercontent.com", "gamebanana.com")
                     or host.endswith(".gamebanana.com")))
    except (ValueError, TypeError):
        return False


class _IndexRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _index_url_ok(newurl):
            raise ValueError("hash data redirected to an untrusted address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _index_get(url, limit):
    if not _index_url_ok(url):
        raise ValueError(f"refusing to fetch {url!r}")
    opener = urllib.request.build_opener(_IndexRedirect())
    with opener.open(http_request(url), timeout=GB_TIMEOUT) as response:
        return _gb_read(response, limit, 30)


def _is_hash(s):
    return isinstance(s, str) and re.fullmatch(r"[0-9a-f]{8}", s) is not None


def parse_fix_script(text):
    """[[first version, last version, {old: new}]] from the fix script's hash tables. The
    script is only parsed (literal values), never run."""
    out = []
    for node in ast.parse(text).body:
        if not (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)):
            continue
        m = re.fullmatch(r"alljson_(\d)(\d)|old_vs_new(?:_(\d)(\d))?", node.targets[0].id)
        if not m:
            continue
        major, minor = m[1] or m[3], m[2] or m[4]
        # the table without a version number collects the fixes of 3.4 to 4.7
        span = [f"{major}.{minor}"] * 2 if major else ["3.4", "4.7"]
        try:
            pairs, todo = {}, [ast.literal_eval(node.value)]
        except (ValueError, TypeError):      # built by code: skip it, keep the other tables
            continue
        while todo:
            x = todo.pop()
            if isinstance(x, list):
                todo.extend(x)
            elif isinstance(x, dict):
                for k, v in x.items():
                    if isinstance(k, str) and k.startswith("old_"):      # {old_ib: .., new_ib: ..}
                        k, v = v, x.get("new_" + k[4:])
                    if isinstance(v, (dict, list)):
                        todo.append(v)
                    elif _is_hash(k) and _is_hash(v) and k != v:
                        pairs[k] = v
        if pairs:
            out.append(span + [pairs])
    return out


def _fetch_maps(old):
    d = parse_details(json.loads(_index_get(f"{GB_API}/Tool/{FIX_TOOL_ID}/ProfilePage", 1 << 20)))
    zips = [f for f in d["files"] if f["name"].lower().endswith(".zip") and f["url"]
            and 0 < f["size"] <= 2 << 20]
    if not zips:
        raise ValueError("the fix tool has no source download")
    f = max(zips, key=lambda f: f["added"])
    if f["id"] == old.get("maps_file") and old.get("maps"):
        return {}
    raw = _index_get(f["url"], 2 << 20)
    if f["md5"] and hashlib.md5(raw).hexdigest() != f["md5"]:
        raise ValueError("fix script: md5 mismatch")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        scripts = [i for i in z.infolist() if i.filename.lower().endswith(".py")]
        if len(scripts) != 1 or scripts[0].file_size > 4 << 20:
            raise ValueError("fix script: unexpected archive")
        maps = parse_fix_script(z.read(scripts[0]).decode("utf-8-sig", "replace"))
    if not maps:
        raise ValueError("fix script: no hash tables found")
    return {"maps_file": f["id"], "maps": maps}


def _fetch_asset(path):
    for attempt in (1, 2):
        try:
            raw = _index_get(ASSETS_RAW_URL + urllib.parse.quote(path), 256 << 10)
            return re.findall(r'"([0-9a-f]{8})"', raw.decode("utf-8", "replace").lower())
        except (OSError, ValueError):
            if attempt == 2:
                raise


def _fetch_assets(old):
    tree = json.loads(_index_get(ASSETS_TREE_URL, 8 << 20))
    sha = str(tree["sha"])
    if sha == old.get("assets_sha") and old.get("assets"):
        return {}
    paths = [e["path"] for e in tree["tree"]
             if e.get("type") == "blob" and str(e.get("path")).endswith("/hash.json")]
    if tree.get("truncated") or not 0 < len(paths) <= 3000:
        raise ValueError("unexpected asset list")
    log(f"mods: downloading hash data ({len(paths)} small files)")
    found = set()
    with ThreadPoolExecutor(8) as pool:
        jobs = [pool.submit(_fetch_asset, p) for p in paths]
        try:
            for n, job in enumerate(as_completed(jobs), 1):
                check_cancel()
                found.update(job.result())
                progress(n, len(jobs), "hash data")
        finally:
            for job in jobs:
                job.cancel()
    return {"assets_sha": sha, "assets": sorted(found)}


def hash_index_path(data_dir):
    return os.path.join(mods_root(data_dir), "hash-index.json")


_index_locks, _index_locks_guard = {}, threading.Lock()      # one refresh per data folder


def hash_index(data_dir, ttl=INDEX_TTL):
    """{assets: [hash], maps: [[first, last, {old: new}]], ...}: cached in the data folder and
    refreshed after ttl seconds. A source that can't be fetched keeps its cached copy, so this
    works offline; without any copy the entries are simply missing."""
    with _index_locks_guard:
        lock = _index_locks.setdefault(os.path.realpath(data_dir), threading.Lock())
    while not lock.acquire(timeout=0.1):     # a waiting job can still be cancelled
        check_cancel()
    try:
        return _hash_index_locked(data_dir, ttl)
    finally:
        lock.release()


def _save_index(data_dir, index):
    """Atomic, through a temp file of its own: another launcher process may be writing too."""
    tmp = None
    try:
        os.makedirs(mods_root(data_dir), exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="hash-index-", suffix=".tmp", dir=mods_root(data_dir))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(index, fh)
        os.replace(tmp, hash_index_path(data_dir))
    except OSError as e:                     # the check works without the cache
        log(f"mods: could not save the hash data ({e})")
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)


def _hash_index_locked(data_dir, ttl):
    try:
        with open(hash_index_path(data_dir), encoding="utf-8") as fh:
            index = json.load(fh)
        if not isinstance(index, dict):
            index = {}
    except (OSError, ValueError):
        index = {}
    if (index.get("assets") and index.get("maps")
            and 0 <= time.time() - index.get("checked", 0) < ttl):
        return index
    fresh = True
    for fetch in (_fetch_maps, _fetch_assets):
        check_cancel()
        try:
            index.update(fetch(index))
        except Exception as e:          # cancellation is a SystemExit and passes through
            fresh = False
            log(f"mods: could not refresh the hash data ({e})")
    if fresh:
        index["checked"] = int(time.time())
    _save_index(data_dir, index)
    return index


def game_hashes(index, game):
    """For a game version (major, minor): (hashes known to exist, {hash known not to: its
    replacement}, the subset of those that only exist in a newer game)."""
    current, old, newer = set(index.get("assets") or ()), {}, {}
    for first, last, pairs in sorted(index.get("maps") or (), key=lambda m: _version_pair(m[1])):
        if _version_pair(last) <= game:         # that update already happened
            for new in pairs.values():
                old.pop(new, None)
            current.update(pairs.values())
            old.update(pairs)
        elif game < _version_pair(first):       # still to come for this player
            newer.update({new: was for was, new in pairs.items()})
    outdated = {**newer, **old}
    return current - outdated.keys(), outdated, set(newer) - set(old)


def _latest(h, replacements):
    seen = {h}
    while replacements.get(h) and replacements[h] not in seen:
        h = replacements[h]
        seen.add(h)
    return h


def check_mod(folder, game_version, index):
    """{status: ok|partial|outdated|unknown, matched, total, outdated_hashes, newer, fixable,
    reason} for one mod folder. Only a hash listed in an update map counts against a mod, and
    only when all of the mod's .ini files were read: the rest could hold the replacement."""
    incomplete = []
    hashes = mod_hashes(folder, incomplete)
    r = {"status": "unknown", "matched": 0, "total": len(hashes), "outdated_hashes": [],
         "newer": 0, "fixable": False, "reason": ""}
    game = _version_pair(game_version)
    if game is None or incomplete or not hashes:
        r["reason"] = "version" if game is None else "incomplete" if incomplete else "empty"
        return r
    current, outdated, newer = game_hashes(index, game)
    stale = hashes & outdated.keys()
    # a mod that also carries the replacement already handles both versions
    covered = {h for h in stale if _latest(h, outdated) in hashes}
    bad = sorted(stale - covered)
    matched, total = len(hashes & current), len(hashes) - len(covered)
    n_newer = len(newer.intersection(bad))
    # fixable: a map holds the replacement of every outdated hash. Not offered for a mod made
    # for a newer game: the fix script only updates forwards.
    r.update(matched=matched, total=total, outdated_hashes=bad, newer=n_newer,
             fixable=bool(bad) and not n_newer)
    if bad:
        r["status"] = "partial" if matched else "outdated"
    elif matched and matched * 2 >= total:
        r["status"] = "ok"
    else:
        r["reason"] = "uncovered" if index.get("assets") and index.get("maps") else "nodata"
    return r


def check_mods(data_dir, game_version):
    """{mod base name: check_mod result} for every installed mod."""
    index = hash_index(data_dir) if _version_pair(game_version) else {}
    out = {}
    for m in list_mods(data_dir, sizes=False):
        check_cancel()
        out[m["name"]] = check_mod(os.path.join(mods_folder(data_dir), m["folder"]), game_version, index)
    return out


def compat_label(r):
    return {"ok": "✓", "partial": f"⚠ partial {r['matched']}/{r['total']}",
            "outdated": "✗ outdated", "unknown": "? unknown"}[r["status"]]


def compat_text(r, game_version):
    """One line saying why a check_mod result is what it is."""
    game = ".".join(str(game_version).split(".")[:2])
    matched, total, bad = r["matched"], r["total"], len(r["outdated_hashes"])
    if r["status"] == "unknown":
        return {"version": "Can't tell: the game version is not known (pick one on the Play tab).",
                "empty": "Can't tell: this mod has no TextureOverride hashes.",
                "incomplete": "Can't tell: a .ini file is too large or unreadable to check completely.",
                "nodata": "Can't tell: the hash data could not be downloaded — check again when online.",
                }.get(r["reason"], f"Can't tell: only {matched} of {total} hashes are in the "
                                   f"public data for {game}.")
    if r["status"] == "ok":
        rest = "" if matched == total else " The rest are not in the public data."
        return f"Should apply on {game}: {matched} of {total} hashes recognised.{rest}"
    what = "Partly outdated for" if r["status"] == "partial" else "Won't apply on"
    why = " It was made or updated for a newer game version." if r["newer"] else ""
    fix = " Fixable with the community fix script (gamebanana.com/tools/16433)." if r["fixable"] else ""
    return f"{what} {game}: {bad} of {total} hashes are outdated, {matched} match.{why}{fix}"
