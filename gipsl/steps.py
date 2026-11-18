"""git access, build-step execution (placeholder filling + quoting), Java detection.

Build steps: `{python}` (and, for older cfgs, a leading `python3`/`python`) runs a stdlib-only
script with this launcher's own interpreter (frozen builds: `--internal runpy`), so no system
Python is needed. gradle never leaves a daemon behind (`--no-daemon`, GRADLE_OPTS); after a
failed or cancelled step the daemon is stopped and the step's process tree killed. Every step's
output goes to the job log and launcher.log; a failure shows its last lines.

git: our clones use core.autocrlf=false (patch files must keep their line endings); a fetch
goes into a fresh temporary dir that is renamed into place; repos that keep files in Git LFS
get `git lfs pull` and are checked for leftover pointer files."""
import collections, os, re, shlex, shutil, subprocess
from .common import run_hidden

from .cfg import PLACEHOLDERS
from .common import (check_cancel, ctx, die, flog, log, popen_flags, popen_hidden, progress,
                     python_cmd, remove_or_die, stream_run, terminate_tree)

GIT_CFG = ["-c", "core.autocrlf=false", "-c", "core.longpaths=true"]
LFS_POINTER = b"version https://git-lfs.github.com/spec/v1"


def git_env():
    # never prompt: no terminal prompt, no askpass, no Git Credential Manager dialog (Windows)
    return dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="echo", GCM_INTERACTIVE="never")


def _git(dest, args, **kw):
    return run_hidden(["git", "-C", dest] + GIT_CFG + args, env=git_env(), capture_output=True,
                          text=True, **kw)


def git_progress(dest, args, label):
    """A long git transfer (fetch/clone/lfs pull) with --progress: its "Receiving objects:
    42%" lines move the job progress; everything else is logged. Cancel kills it. Returns
    (exit code, last lines)."""
    c = ctx()
    cmd = ["git", "-C", dest] + GIT_CFG + args
    flog("run: " + " ".join(cmd))
    p = popen_hidden(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, env=git_env(), **popen_flags())
    if c is not None:
        with c.lock:
            c.procs.add(p)
    tail = collections.deque(maxlen=30)
    buf, last = b"", None
    pct_re = re.compile(r'^(?:remote:\s*)?(Receiving objects|Resolving deltas|Counting objects|'
                        r'Compressing objects|Enumerating objects|Downloading LFS objects|'
                        r'Filtering content|Updating files|Checking out files):\s+(\d+)%')
    try:
        while True:
            b = p.stdout.read1(4096) if hasattr(p.stdout, "read1") else p.stdout.read(4096)
            if not b:
                break
            buf += b
            parts = re.split(rb'[\r\n]', buf)
            buf = parts.pop()
            for raw in parts:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                m = pct_re.match(line)
                if m:
                    progress(int(m.group(2)), 100, f"{label}: {m.group(1).lower()}")
                    if m.group(1) != last or line.endswith("done."):
                        last = m.group(1)
                        flog(f"{label}: {line}")
                    continue
                tail.append(line)
                log(f"{label}: {line}")
        rc = p.wait()
    except KeyboardInterrupt:
        terminate_tree(p)
        raise
    finally:
        if c is not None:
            with c.lock:
                c.procs.discard(p)
    check_cancel()
    return rc, list(tail)


def need_git():
    if not shutil.which("git"):
        from .deps import ensure
        from .settings import default_data_dir
        ensure(["git"], default_data_dir(), what="server profiles")


class _R:
    def __init__(self, rc, err=""):
        self.returncode, self.stderr = rc, err


def git_fetch(url, ref, dest, label="git"):
    """Shallow checkout of url@ref (branch, tag or commit; None = remote HEAD) into dest.
    Fetched into a fresh <dest>.gipsl-new first and renamed into place, so an interrupted
    fetch never leaves a half-made dest. An existing dest is removed first (a removal that
    fails because files are still open ABORTS). Git LFS files are pulled. Returns the commit."""
    if os.path.lexists(dest):
        remove_or_die(dest, f"{dest} (an earlier checkout)")
    tmp = dest.rstrip("/\\") + ".gipsl-new"
    remove_or_die(tmp, f"{tmp} (an interrupted earlier fetch)")
    os.makedirs(tmp)
    run = lambda args: _git(tmp, args)
    r = run(["init", "-q"])
    if r.returncode:
        die(f"git init failed: {r.stderr.strip()}")
    run(["config", "core.autocrlf", "false"])
    run(["remote", "add", "origin", url])
    want = ref or "HEAD"
    rc, tail = git_progress(tmp, ["fetch", "--progress", "--depth", "1", "--no-tags", "origin",
                                  want], label)
    r = _R(rc, "\n".join(tail[-5:]))
    target = "FETCH_HEAD"
    if r.returncode and ref and re.fullmatch(r'[0-9a-fA-F]{7,40}', ref):
        # a commit the server won't serve by id: fetch everything, then check it out
        rc2, tail2 = git_progress(tmp, ["fetch", "--progress", "--no-tags", "origin",
                                        "+refs/heads/*:refs/remotes/origin/*",
                                        "+refs/tags/*:refs/tags/*"], label)
        if rc2 == 0:
            r, target = _R(0), ref
    if r.returncode:
        die(f"git fetch {url} {want} failed: {r.stderr.strip()}")
    r = run(["checkout", "-q", "--detach", target])
    if r.returncode:
        die(f"git checkout failed: {r.stderr.strip()}")
    commit = run(["rev-parse", "HEAD"]).stdout.strip()
    lfs_pull(tmp, label)
    os.replace(tmp, dest)
    return commit


def uses_lfs(repo):
    """True when the checkout's .gitattributes (any level) routes files through Git LFS."""
    for r, ds, fs in os.walk(repo):
        ds[:] = [d for d in ds if d != ".git"]
        if ".gitattributes" in fs:
            try:
                with open(os.path.join(r, ".gitattributes"), encoding="utf-8", errors="replace") as fh:
                    if re.search(r'filter\s*=\s*lfs', fh.read()):
                        return True
            except OSError:
                pass
    return False


def lfs_pointers(repo, limit=20):
    """Files that are still Git LFS pointer files (small text files with the spec header)."""
    out = []
    for r, ds, fs in os.walk(repo):
        ds[:] = [d for d in ds if d != ".git"]
        for f in fs:
            p = os.path.join(r, f)
            try:
                if os.path.getsize(p) > 1024:
                    continue
                with open(p, "rb") as fh:
                    if fh.read(len(LFS_POINTER)) == LFS_POINTER:
                        out.append(os.path.relpath(p, repo).replace(os.sep, "/"))
                        if len(out) >= limit:
                            return out
            except OSError:
                pass
    return out


def lfs_pull(repo, label="git"):
    """Git LFS: download the real files for the checked-out commit; fail clearly when
    git-lfs is missing or pointer files remain (a server built from them would be broken)."""
    if not uses_lfs(repo):
        return False
    from .deps import ensure
    from .settings import default_data_dir
    log(f"{label}: this repo keeps files in Git LFS — downloading them (git lfs pull)")
    ensure(["git-lfs"], default_data_dir(), what=f"{label} (its files are stored in Git LFS)")
    r = _git(repo, ["lfs", "install", "--local"])
    if r.returncode:
        die(f"git lfs install failed: {r.stderr.strip() or r.stdout.strip()}")
    rc, tail = git_progress(repo, ["lfs", "pull", "origin"], label + " lfs")
    if rc:
        die(f"git lfs pull failed (exit {rc}):\n  " + "\n  ".join(tail[-10:]))
    left = lfs_pointers(repo)
    if left:
        die(f"{label}: Git LFS files were not downloaded — still pointer files: "
            + ", ".join(left[:5]) + " (check the LFS quota/URL of the repo, then try again)")
    log(f"{label}: Git LFS files downloaded")
    return True


def git_peek_file(url, ref, relpath, workdir):
    """Read one file of url@ref without checking anything out: a shallow, blob-less fetch
    (only commit + trees; the one blob is fetched on demand where the server supports
    partial clone). Returns (text or None, commit)."""
    os.makedirs(workdir, exist_ok=False)
    run = lambda args: _git(workdir, args)
    if run(["init", "-q"]).returncode:
        die("git init failed")
    want = ref or "HEAD"
    r = run(["fetch", "-q", "--depth", "1", "--filter=blob:none", "--no-tags", "--", url, want])
    if r.returncode and ref and re.fullmatch(r'[0-9a-fA-F]{7,40}', ref):
        r = run(["fetch", "-q", "--filter=blob:none", "--no-tags", "--", url,
                 "+refs/heads/*:refs/remotes/o/*"])
        commit = ref
    else:
        commit = "FETCH_HEAD"
    if r.returncode:
        die(f"git fetch {url} {want} failed: {r.stderr.strip()}")
    c = run(["rev-parse", "--verify", commit + "^{commit}"])
    if c.returncode:
        die(f"{url}: {want} is not a commit")
    commit = c.stdout.strip()
    t = run_hidden(["git", "-C", workdir, "show", f"{commit}:{relpath}"], env=git_env(),
                       capture_output=True)
    if t.returncode:
        return None, commit
    return t.stdout.decode("utf-8", "replace"), commit


def git_clone_full(url, dest, ref, commit=None):
    """Full clone (all history) for a profile's repo; then check out `commit` (pinned by the
    validation step) or ref. An existing clone is updated with fetch. Returns HEAD."""
    if os.path.isdir(os.path.join(dest, ".git")):
        r = _git(dest, ["fetch", "-q", "--tags", "--force", "--", url,
                        "+refs/heads/*:refs/remotes/origin/*"])
        if r.returncode:
            die(f"git fetch {url} failed: {r.stderr.strip()}")
    else:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.lexists(dest):               # a half-made earlier clone (no .git)
            remove_or_die(dest, f"{dest} (an interrupted earlier clone)")
        r = run_hidden(["git"] + GIT_CFG + ["clone", "-q", "--no-checkout", "-c",
                                            "core.autocrlf=false", "--", url, dest],
                           env=git_env(), capture_output=True, text=True)
        if r.returncode:
            die(f"git clone {url} failed: {r.stderr.strip()}")
    target = commit or (f"origin/{ref}" if ref else "origin/HEAD")
    r = _git(dest, ["checkout", "-q", "--force", "--detach", target])
    if r.returncode and ref and not commit:
        r = _git(dest, ["checkout", "-q", "--force", "--detach", ref])     # tag or sha
    if r.returncode:
        die(f"git checkout {target} failed: {r.stderr.strip()}")
    _git(dest, ["clean", "-q", "-fdx"])
    lfs_pull(dest)
    return _git(dest, ["rev-parse", "HEAD"]).stdout.strip()


def java_major():
    j = shutil.which("java")
    if not j:
        return None
    r = run_hidden([j, "-version"], capture_output=True, text=True)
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


GRADLE_RE = re.compile(r'(^|[\s/\\"])(gradlew(\.bat)?|gradle)(?=\s|"|$)')


def fill(cmd, values, osname):
    q = win_quote if osname == "windows" else shlex.quote
    py = " ".join(q(x) if i == 0 else x for i, x in enumerate(python_cmd()))
    m = re.match(r'(python3?|py)(\s|$)', cmd.strip())
    if m:            # older cfgs: a leading python3/python/py runs {python}
        cmd = "{python}" + cmd.strip()[len(m.group(1)):]
        flog(f"build step: leading {m.group(1)!r} -> the launcher's own Python")
    out = re.sub(r'\{(' + "|".join(PLACEHOLDERS) + r')\}',
                 lambda m: py if m.group(1) == "python" else q(values[m.group(1)]), cmd)
    if osname == "windows" and out.startswith("./"):
        out = out[2:]                           # ./gradlew -> gradlew (gradlew.bat under cmd)
    if GRADLE_RE.search(out) and "--no-daemon" not in out:
        out += " --no-daemon"                   # no daemon left holding the build's files
    return out


def step_env():
    env = git_env()
    opts = env.get("GRADLE_OPTS", "")
    if "org.gradle.daemon" not in opts:
        env["GRADLE_OPTS"] = (opts + " -Dorg.gradle.daemon=false").strip()
    env["ORG_GRADLE_DAEMON"] = "false"
    return env


def stop_gradle(cwd, osname):
    """After a failed/cancelled gradle step: stop any daemon it may have started."""
    gw = os.path.join(cwd, "gradlew.bat" if osname == "windows" else "gradlew")
    if not os.path.isfile(gw):
        return
    try:
        run_hidden([gw, "--stop"] if osname != "windows" else ["cmd", "/c", gw, "--stop"],
                   cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        log("stopped the gradle daemon (gradlew --stop)")
    except (OSError, subprocess.SubprocessError):
        pass


def run_steps(cmds, cwd, values, osname, label):
    """Run cfg build steps (shell). All output goes to the job log + launcher.log; a failed
    step ends with its last 30 lines in the error."""
    for c in cmds:
        line = fill(c, values, osname)
        log(f"{label}$ {line}")
        tail = collections.deque(maxlen=30)
        try:
            rc = stream_run(line, label=f"[{label}]", shell=True, cwd=cwd, env=step_env(),
                            on_line=lambda l: tail.append(l.split("\r")[-1]) and False)
        except BaseException:
            if GRADLE_RE.search(line):
                stop_gradle(cwd, osname)
            raise
        if rc:
            if GRADLE_RE.search(line):
                stop_gradle(cwd, osname)
            die(f"{label} step failed (exit {rc}): {line}\n--- last {len(tail)} lines ---\n"
                + "\n".join(tail))


def install_file(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.lexists(dst) and (os.path.islink(dst) or not os.path.isfile(dst)):
        die(f"refusing to replace non-regular file {dst}")
    shutil.copy2(src, dst)
