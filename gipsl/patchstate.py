"""Patch on launch ("ensure state"). The game dir stays a stock install; right before a launch
the selected profile's prepared patch files are compared by sha256 with what is in the game and
copied in only where they differ. The first time a stock file is replaced it is backed up once
to <game>/.gipsl/stock/<path>, after checking its md5 against pkg_version. Files the previous
launch patched that the new profile doesn't patch are put back from that backup (or removed, if
the patch had added them). Everything is decided from file contents; .gipsl/state.json only
remembers which files were added and which profile was applied last (informational)."""
import json, os, shutil, time

from .common import (PATCH_MARKER, STATE_DIR, contained, die, log, md5_file, sha256_file)
from .verify import VerifyError, stock_table

STOCK_DIR = "stock"


def _sd(game, *p):
    return os.path.join(game, STATE_DIR, *p)


def stock_path(game, dest):
    return contained(_sd(game, STOCK_DIR), dest, f"stock backup {dest}")


def load_state(game):
    try:
        with open(_sd(game, "state.json"), encoding="utf-8") as fh:
            st = json.load(fh)
        if isinstance(st.get("files"), dict):
            return st
    except (OSError, ValueError):
        pass
    return {"profile": None, "files": {}}


def save_state(game, st):
    os.makedirs(_sd(game), exist_ok=True)
    p = _sd(game, "state.json")
    with open(p + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(st, fh, indent=1, sort_keys=True)
    os.replace(p + ".tmp", p)


class GameLock:
    """One launcher at a time changes a game dir (<game>/.gipsl/lock/, with the owner pid)."""
    def __init__(self, game):
        self.d = _sd(game, "lock")

    def __enter__(self):
        os.makedirs(os.path.dirname(self.d), exist_ok=True)
        for _ in range(2):
            try:
                os.mkdir(self.d)
                with open(os.path.join(self.d, "pid"), "w") as fh:
                    fh.write(str(os.getpid()))
                return self
            except FileExistsError:
                try:
                    with open(os.path.join(self.d, "pid")) as fh:
                        pid = int(fh.read().strip())
                except (OSError, ValueError):
                    pid = 0
                from .server import pid_alive
                if pid and pid != os.getpid() and pid_alive(pid):
                    die(f"another launcher (pid {pid}) is changing {os.path.dirname(os.path.dirname(self.d))}")
                shutil.rmtree(self.d, ignore_errors=True)       # stale lock
        die(f"cannot take the lock {self.d}")

    def __exit__(self, *a):
        shutil.rmtree(self.d, ignore_errors=True)


def _stock(game):
    try:
        return stock_table(game)
    except VerifyError as e:
        log(f"WARNING: {e} — stock backups can't be verified")
        return {}


def _matches(path, ref):
    return ref is not None and os.path.getsize(path) == ref[1] and md5_file(path) == ref[0]


def _copy_atomic(src, dst, what):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.lexists(dst) and (os.path.islink(dst) or not os.path.isfile(dst)):
        die(f"refusing to replace non-regular file {dst}")
    tmp = dst + ".gipsl-tmp"
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except PermissionError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        die(f"cannot write {dst} ({e}) — is the game still running? ({what})")


def ensure_backup(game, dest, stock):
    """A verified stock copy of dest in .gipsl/stock. Returns 'added' when the patch adds a
    file the stock game doesn't have, else 'backed-up'."""
    bk = stock_path(game, dest)
    ref = stock.get(dest)
    dst = contained(game, dest, dest)
    if os.path.isfile(bk):
        if ref is None or _matches(bk, ref):
            return "backed-up"
        log(f"WARNING: stock backup of {dest} does not match pkg_version — discarding it")
        os.remove(bk)
    if os.path.isfile(dst):
        if ref is None:
            if not stock:
                log(f"NOTE: no pkg_version: backing up {dest} unverified")
            else:
                log(f"NOTE: {dest} is not a pkg_version file; backing up the current one")
            _copy_atomic(dst, bk, "stock backup")
            return "backed-up"
        if _matches(dst, ref):
            _copy_atomic(dst, bk, "stock backup")
            log(f"backed up stock {dest} (md5 verified)")
            return "backed-up"
        orig = dst + ".orig"                       # genshin-patcher 2.x backup
        if os.path.isfile(orig) and _matches(orig, ref):
            _copy_atomic(orig, bk, "stock backup")
            log(f"adopted {os.path.basename(orig)} as the verified stock backup of {dest}")
            return "backed-up"
        die(f"{dest} is modified (md5 differs from pkg_version) and there is no verified stock "
            f"copy — repair the game first (Game library: download the version again, or "
            f"`gi-ps-launcher.py download` into the same library), then launch again")
    if ref is not None:
        die(f"{dest} is missing from {game} — repair the game first (download again)")
    return "added"


def _revert(game, dest, rec, stock):
    dst = contained(game, dest, dest)
    bk = stock_path(game, dest)
    ref = stock.get(dest)
    if os.path.isfile(bk):
        if ref is not None and not _matches(bk, ref):
            log(f"WARNING: stock backup of {dest} is damaged; leaving {dest} as it is")
            return None
        if os.path.isfile(dst) and sha256_file(dst) == sha256_file(bk):
            return None
        _copy_atomic(bk, dst, "restore stock")
        return f"restored stock {dest}"
    if rec and rec.get("added") and os.path.isfile(dst):
        if sha256_file(dst) == rec.get("sha256"):
            os.remove(dst)
            return f"removed {dest} (added by profile {rec.get('profile') or '?'})"
        log(f"WARNING: {dest} was added by a patch but changed since; left in place")
    return None


def _backed_up(game):
    root = _sd(game, STOCK_DIR)
    out = []
    for r, _, fs in os.walk(root):
        for f in fs:
            out.append(os.path.relpath(os.path.join(r, f), root).replace(os.sep, "/"))
    return out


def ensure_state(game, profile_id, files):
    """files: [{'dest', 'src', 'sha256'}] (src = the profile's prepared copy). profile_id None
    with files [] = back to stock. Idempotent. Returns a list of actions taken."""
    actions = []
    with GameLock(game):
        st = load_state(game)
        stock = _stock(game)
        want = {f["dest"]: f for f in files}
        for dest in sorted((set(st["files"]) | set(_backed_up(game))) - set(want)):
            a = _revert(game, dest, st["files"].get(dest), stock)
            if a:
                actions.append(a)
            st["files"].pop(dest, None)
        for dest, f in sorted(want.items()):
            if not os.path.isfile(f["src"]) or sha256_file(f["src"]) != f["sha256"]:
                die(f"the profile's prepared {dest} is missing or changed ({f['src']}) — "
                    f"install/update the profile again")
            dst = contained(game, dest, dest)
            if os.path.isfile(dst) and sha256_file(dst) == f["sha256"]:
                prev = st["files"].get(dest) or {}
                st["files"][dest] = {"sha256": f["sha256"], "added": prev.get("added", False),
                                     "profile": profile_id}
                continue
            prev = st["files"].get(dest) or {}
            if prev.get("added") and not os.path.isfile(stock_path(game, dest)):
                kind = "added"                 # another profile's added file: no stock copy
            else:
                kind = ensure_backup(game, dest, stock)
            _copy_atomic(f["src"], dst, "patch")
            st["files"][dest] = {"sha256": f["sha256"], "added": kind == "added",
                                 "profile": profile_id}
            actions.append(f"patched {dest}" + (" (new file)" if kind == "added" else ""))
        st["profile"] = profile_id if files else None
        st["ts"] = time.time()
        save_state(game, st)
    for a in actions:
        log(a)
    if not actions:
        log("game files already in the wanted state" + (f" (profile {profile_id})" if profile_id else " (stock)"))
    return actions


def restore_stock(game):
    return ensure_state(game, None, [])


def current_profile(game):
    return load_state(game).get("profile")


# ---------------------------------------------------------------- legacy (.orig) helper
def files_equal(a, b):
    return os.path.getsize(a) == os.path.getsize(b) and sha256_file(a) == sha256_file(b)


def backup_original(dst, version, prev_version=""):
    """genshin-patcher 2.x backup rule, kept for installs patched in place by 2.x (v3 itself
    keeps verified stock copies in .gipsl/stock and only reads .orig files):
    - dst contains the patch marker: never back it up as .orig;
    - .orig exists and equals dst: nothing to do;
    - .orig exists and differs: rotate it to .orig.<previous version> (or .orig.<timestamp>);
    - otherwise copy dst to .orig."""
    if not os.path.isfile(dst):
        return
    orig = dst + ".orig"
    with open(dst, "rb") as fh:
        patched = PATCH_MARKER in fh.read()
    if patched:
        log(f"NOTE: {dst} already contains the patch marker — not saving it as .orig")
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
