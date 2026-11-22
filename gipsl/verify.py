"""Verify an installed game against HoYo's pkg_version lists (md5 + size per file).

pkg_version (game) and Audio_<Folder>_pkg_version (one per installed voice-over) are JSON lines
{"remoteName", "md5", "fileSize", ...}. Entries for voice-overs that are not installed and for
cutscene videos when none are installed are skipped. Patch targets are judged by the patch
state: stock (md5 matches), "patched by <profile>" (sha256 matches that profile's patch file),
or bad."""
import json, os

from .common import (AUDIO_PACKS, AUDIO_REL, LAUNCH_CFG, STATE_DIR, VIDEO_REL, check_cancel,
                     check_rel, die, human, log, md5_file, progress, sha256_file)

LAUNCHER_FILES = {"config.ini", ".GenshinManager.json", LAUNCH_CFG}


class VerifyError(Exception):
    pass


def read_pkg_version(path):
    """[(rel, md5, size)] from a pkg_version file; VerifyError on malformed content."""
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeDecodeError) as e:
        raise VerifyError(f"{path}: cannot read: {e}")
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            rel, md5, size = d["remoteName"], str(d["md5"]).lower(), int(d["fileSize"])
        except (ValueError, KeyError, TypeError):
            raise VerifyError(f"{os.path.basename(path)} line {n} is not a pkg_version entry")
        rel = rel.replace("\\", "/")
        try:
            check_rel(rel, os.path.basename(path))
        except SystemExit:
            raise VerifyError(f"{os.path.basename(path)} line {n}: unsafe path {rel!r}")
        if len(md5) != 32 or size < 0:
            raise VerifyError(f"{os.path.basename(path)} line {n}: bad md5/size")
        out.append((rel, md5, size))
    return out


def installed_languages(game):
    """Voice-overs installed = Audio_<Folder>_pkg_version files present."""
    return [lang for lang, folder in AUDIO_PACKS.items()
            if os.path.isfile(os.path.join(game, f"Audio_{folder}_pkg_version"))]


def stock_table(game):
    """{rel: (md5, size)} for every file the installed game should have (all pkg_version
    lists that exist). Raises VerifyError if pkg_version is missing or malformed."""
    main = os.path.join(game, "pkg_version")
    if not os.path.isfile(main):
        raise VerifyError(f"{game} has no pkg_version — cannot verify (not a complete official "
                          f"install?)")
    table = {}
    for rel, md5, size in read_pkg_version(main):
        table[rel] = (md5, size)
    for lang in installed_languages(game):
        for rel, md5, size in read_pkg_version(
                os.path.join(game, f"Audio_{AUDIO_PACKS[lang]}_pkg_version")):
            table[rel] = (md5, size)
    return table


class Report:
    def __init__(self):
        self.ok, self.missing, self.bad, self.patched, self.skipped = 0, [], [], [], 0
        self.checked_bytes = 0
        self.error = None

    @property
    def good(self):
        return self.error is None and not self.missing and not self.bad

    def summary(self):
        if self.error:
            return f"verify: {self.error}"
        s = (f"verify: {self.ok} OK, {len(self.missing)} missing, {len(self.bad)} bad, "
             f"{len(self.patched)} patched by a profile, {self.skipped} skipped "
             f"({human(self.checked_bytes)} checked)")
        return s

    def lines(self, limit=50):
        out = [self.summary()]
        for rel in self.missing[:limit]:
            out.append(f"  MISSING {rel}")
        for rel, why in self.bad[:limit]:
            out.append(f"  BAD     {rel} ({why})")
        for rel, who in self.patched:
            out.append(f"  patched {rel} (profile {who})")
        hidden = max(len(self.missing) - limit, 0) + max(len(self.bad) - limit, 0)
        if hidden:
            out.append(f"  ... and {hidden} more")
        return out


def verify_game(game, patch_files=None, quick=False, skip=()):
    """patch_files: {rel: [(profile_name, sha256), ...]} — every profile's patch files, so a
    patch target that holds one of them counts as 'patched by <profile>'. quick: size only."""
    rep = Report()
    try:
        table = stock_table(game)
    except VerifyError as e:
        rep.error = str(e)
        return rep
    langs = installed_languages(game)
    other_audio = [f"{AUDIO_REL}/{folder}/" for lang, folder in AUDIO_PACKS.items()
                   if lang not in langs]
    videos = any(os.path.isfile(os.path.join(game, *rel.split("/")))
                 for rel in table if rel.startswith(VIDEO_REL + "/"))
    patch_files = patch_files or {}
    todo = []
    for rel, (md5, size) in sorted(table.items()):
        if rel in LAUNCHER_FILES or rel in skip or rel.split("/")[0] == STATE_DIR or \
           any(rel.startswith(p) for p in other_audio) or \
           (not videos and rel.startswith(VIDEO_REL + "/")):
            rep.skipped += 1
            continue
        todo.append((rel, md5, size))
    total = sum(sz for _, _, sz in todo)
    done = 0
    for i, (rel, md5, size) in enumerate(todo, 1):
        check_cancel()
        p = os.path.join(game, *rel.split("/"))
        if not os.path.isfile(p):
            rep.missing.append(rel)
            continue
        got_size = os.path.getsize(p)
        done += size
        if rel in patch_files:
            sha = sha256_file(p)
            who = [name for name, h in patch_files[rel] if h == sha]
            if who:
                rep.patched.append((rel, ", ".join(who)))
                continue
        if got_size != size:
            rep.bad.append((rel, f"size {got_size} != {size}"))
        elif not quick:
            got = md5_file(p)
            rep.checked_bytes += size
            if got != md5:
                rep.bad.append((rel, "md5 mismatch"))
            else:
                rep.ok += 1
        else:
            rep.ok += 1
        progress(done, total, f"verify {i}/{len(todo)} files")
    return rep


def verify_or_die(game, patch_files=None, what="download"):
    """Used after a download: log the report and fail if anything is wrong."""
    log(f"verifying {game} against pkg_version (md5 + size of every file) ...")
    rep = verify_game(game, patch_files)
    for line in rep.lines():
        log(line)
    if rep.error:
        die(f"{what}: {rep.error}")
    if not rep.good:
        die(f"{what}: {len(rep.missing)} file(s) missing, {len(rep.bad)} bad — re-run the "
            f"download to repair")
    return rep
