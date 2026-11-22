"""Game library: <library>/<version>/ installs plus extra game dirs added by the user."""
import os

from .cfg import detect_installed
from .common import VERSION_RE, LauncherError, die, log, version_key
from .verify import installed_languages


def scan(settings):
    """[{version, path, source, languages}] sorted newest first."""
    out, seen = [], set()
    lib = settings.library
    cands = []
    if os.path.isdir(lib):
        cands += [(os.path.join(lib, d), "library") for d in sorted(os.listdir(lib))]
    over = {}
    for e in settings["extra_games"]:
        p = e if isinstance(e, str) else e["path"]
        cands.append((p, "external"))
        if not isinstance(e, str) and e.get("version"):
            over[os.path.realpath(p)] = e["version"]
    for path, src in cands:
        if not os.path.isfile(os.path.join(path, "GenshinImpact.exe")):
            continue
        rp = os.path.realpath(path)
        if rp in seen:
            continue
        seen.add(rp)
        try:
            v = over.get(rp) or detect_installed(path, quiet=True)[0]
        except SystemExit:
            base = os.path.basename(path)
            v = base if VERSION_RE.match(base) else "?"
        info = (settings["game_info"] or {}).get(rp) or {}
        # A library download writes config.ini only once it has fully finished and verified, so a
        # library dir with GenshinImpact.exe but no config.ini is an interrupted download (resume
        # it) rather than a ready install. User-added ("external") installs are trusted as-is.
        complete = src == "external" or os.path.isfile(os.path.join(path, "config.ini"))
        out.append({"version": v, "path": path, "source": src, "complete": complete,
                    "languages": installed_languages(path),
                    "content_hash": info.get("content_hash"), "modified": info.get("modified")})
    out.sort(key=lambda e: version_key(e["version"]) if e["version"] != "?" else (), reverse=True)
    return out


def game_dir(settings, version):
    """The install for `version` (a version string or a game directory path)."""
    if version and os.path.isdir(version) and os.path.isfile(os.path.join(version, "GenshinImpact.exe")):
        return os.path.abspath(version)
    hits = [e for e in scan(settings) if e["version"] == version]
    if not hits:
        die(f"version {version!r} is not installed (library: {settings.library}) — download it "
            f"first, or add the game dir in Settings")
    return hits[0]["path"]


def require_complete(settings, game):
    """Refuse to launch a library install whose download never finished (no config.ini). The
    files are used to resume, not to play — so the launcher doesn't start a half-downloaded game
    as if it were ready."""
    rp = os.path.realpath(game)
    for e in scan(settings):
        if os.path.realpath(e["path"]) == rp and not e.get("complete", True):
            die(f"{e['version']} at {game} is not fully downloaded — the install did not finish. "
                f"Resume it in the Game library tab (Download again picks up where it left off), "
                f"then launch.")


def detect_version(settings, path):
    """(version, how): config.ini / .GenshinManager.json / ScriptVersion, else a known patch source
    fingerprint (global-metadata md5 etc.), else (None, reason)."""
    try:
        v, how, region = detect_installed(path)
        if region != "global":
            die(f"{path} is a CN (YuanShen) install — only global builds are supported")
        return v, how
    except LauncherError as e:
        reason = str(e)
    from .common import contained, md5_file
    for pid, rec in settings.patch_sources().items():
        for v, fps in (rec.get("fingerprints") or {}).items():
            okk = True
            for rel, _, want in fps:
                p = contained(path, rel, rel)
                if not os.path.isfile(p) or md5_file(p) != want:
                    okk = False
                    break
            if okk and fps:
                return v, f"fingerprint of patch source {pid}"
    return None, reason


def add_existing(settings, path, version=None, verify=False):
    """Register an existing game folder (any location) without moving or rewriting it."""
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(os.path.join(path, "GenshinImpact.exe")):
        die(f"{path} has no GenshinImpact.exe — not a (global) game folder")
    if version:
        if not VERSION_RE.match(version):
            die(f"bad version {version!r}")
        how = "given"
    else:
        version, how = detect_version(settings, path)
        if not version:
            die(f"can't tell the version of {path} ({how}) — pass the version explicitly")
    rp = os.path.realpath(path)
    lib = os.path.realpath(settings.library)
    if rp.startswith(lib + os.sep) and os.path.dirname(rp) == lib:
        log(f"{path} is already in the library folder")
    with settings.lock:
        games = [e for e in settings["extra_games"]
                 if os.path.realpath(e if isinstance(e, str) else e["path"]) != rp]
        games.append({"path": path, "version": version})
        settings["extra_games"] = games
        settings.save()
    log(f"added existing install {path}: {version} (from {how}); files are used in place")
    if verify:
        from .verify import verify_game
        rep = verify_game(path)
        for line in rep.lines():
            log(line)
    return version


def remove_existing(settings, path):
    """Forget an existing install (its files are left alone)."""
    rp = os.path.realpath(path)
    with settings.lock:
        settings["extra_games"] = [e for e in settings["extra_games"]
                                   if os.path.realpath(e if isinstance(e, str) else e["path"]) != rp]
        settings.save()


def version_of(settings, game):
    """The version of a game dir: the registered one for an existing install, else detected."""
    rp = os.path.realpath(game)
    for e in scan(settings):
        if os.path.realpath(e["path"]) == rp and e["version"] != "?":
            return e["version"]
    return detect_installed(game)[0]


def all_game_dirs(settings):
    return [e["path"] for e in scan(settings)]
