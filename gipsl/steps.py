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


# git/git-lfs progress lines, e.g. "remote: Counting objects:  12% (3/25)",
# "Receiving objects:  45% (4510/10022), 12.30 MiB | 4.50 MiB/s", "Resolving deltas:  60% (6/10)",
# "Updating files:  37% (120/324)", "Downloading LFS objects:  37% (123/330), 1.2 GB | 5 MB/s"
GIT_PCT_RE = re.compile(r'^(?:remote:\s*)?(Receiving objects|Resolving deltas|Counting objects|'
                        r'Compressing objects|Enumerating objects|Downloading LFS objects|'
                        r'Filtering content|Updating files|Checking out files):\s+(\d+)%'
                        r'(?:\s*\((\d+)/(\d+)\))?(?:,\s*(.*?))?\s*$')
# where each git phase sits inside a fetch stage (fraction of the stage: from, to). A repo
# without Git LFS jumps from the checkout to the end of the stage.
GIT_PHASE_SPAN = {
    "enumerating objects": (0.0, 0.01), "counting objects": (0.0, 0.02),
    "compressing objects": (0.02, 0.05), "receiving objects": (0.05, 0.60),
    "resolving deltas": (0.60, 0.66), "updating files": (0.66, 0.72),
    "checking out files": (0.66, 0.72), "filtering content": (0.66, 0.72),
    "downloading lfs objects": (0.72, 0.99)}


def parse_git_progress(line):
    """A git/git-lfs progress line -> {"phase", "pct", "done", "total", "rest", "final"} (phase
    lower case; rest e.g. "12.30 MiB | 4.50 MiB/s"; final: the phase's "done." line), or None."""
    m = GIT_PCT_RE.match(line.strip())
    if not m:
        return None
    rest = (m.group(5) or "").strip()
    final = rest.endswith("done.") or rest == "done"
    rest = re.sub(r',?\s*done\.?$', "", rest).strip()
    return {"phase": m.group(1).lower(), "pct": int(m.group(2)),
            "done": int(m.group(3)) if m.group(3) else None,
            "total": int(m.group(4)) if m.group(4) else None, "rest": rest, "final": final}


def git_stage_frac(phase, pct):
    a, b = GIT_PHASE_SPAN.get(phase, (0.0, 0.0))
    return a + (b - a) * min(max(pct, 0), 100) / 100.0


def git_progress(dest, args, label, env=None):
    """A long git transfer (fetch/clone/checkout/lfs pull) with --progress: its "Receiving
    objects: 42%" lines move the job progress (a running server build: its staged progress);
    everything else is logged. The \r progress spam is collapsed: only the last line of each
    phase goes to the job log/launcher.log. Cancel kills it. Returns (exit code, last lines)."""
    from .common import current_build
    c = ctx()
    bp = current_build()
    cmd = ["git", "-C", dest] + GIT_CFG + args
    flog("run: " + " ".join(cmd))
    p = popen_hidden(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, env=env or git_env(), **popen_flags())
    if c is not None:
        with c.lock:
            c.procs.add(p)
    tail = collections.deque(maxlen=30)
    buf, pending = b"", {}                      # phase -> its latest progress line (not logged yet)

    def flush(keep=None):
        for ph in [k for k in pending if k != keep]:
            log(f"{label}: {pending.pop(ph)}")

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
                g = parse_git_progress(line)
                if g:
                    flush(keep=g["phase"])
                    pending[g["phase"]] = line
                    if bp is not None:
                        bp.set(git_stage_frac(g["phase"], g["pct"]), f"{label}: {line}")
                    else:
                        progress(g["pct"], 100, f"{label}: {g['phase']}")
                    continue
                tail.append(line)
                log(f"{label}: {line}")
        rc = p.wait()
    except KeyboardInterrupt:
        terminate_tree(p)
        raise
    finally:
        flush()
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


# forgejo -> GitHub mirror fallback (module constants so tests can point them at local repos)
PRIMARY_HOST = "git.wyrd.games"
MIRROR_BASE = "https://github.com/Oroborius"
SHA40 = re.compile(r'[0-9a-fA-F]{40}')
_CONN_RE = re.compile(
    r'could not resolve host|unable to access|connection (refused|timed out|reset)|timed out|'
    r'failed to connect|couldn.t connect|network is unreachable|no route to host|'
    r'ssl|tls|gnutls|returned error: 5\d\d|http[^\n]{0,12} 5\d\d|unexpected disconnect|'
    r'early eof|temporary failure in name resolution|name or service not known', re.I)


def is_conn_error(text):
    """True for a connection-level git failure (DNS, refused, timeout, TLS, HTTP 5xx); a
    reachable server saying 4xx / not found / missing ref is a real error."""
    t = text or ""
    if re.search(r'returned error: 4\d\d|not found|couldn.t find remote ref|does not exist', t, re.I):
        return False
    return bool(_CONN_RE.search(t))


def candidate_urls(url):
    """[(url, is_mirror)] in the order to try. A forgejo oroborius repo is fetched from its GitHub
    mirror FIRST (GitHub is the primary home); forgejo is only the fallback."""
    m = re.fullmatch(r'https://' + re.escape(PRIMARY_HOST) + r'/oroborius/([^/\s]+?)(?:\.git)?/?',
                     url or "", re.I)
    if m:
        gh = f"{MIRROR_BASE}/{m.group(1)}"
        # GitHub is the primary home now: its own commit ids first, then (for installs pinned to an
        # old forgejo commit) its fj/<sha> tags, and forgejo itself only as the last resort.
        return [(gh, False), (gh, True), (url, False)]
    return [(url, False)]


def mirror_ref(ref, mirror):
    """The ref to fetch: a forgejo commit SHA lives on the mirror as tag fj/<sha>."""
    if mirror and ref and SHA40.fullmatch(ref):
        return f"refs/tags/fj/{ref.lower()}"
    return ref


def fj_sha(url, commit, mirror):
    """The forgejo SHA of a mirror commit (via its fj/<sha> tag); the commit itself otherwise."""
    if mirror:
        r = run_hidden(["git"] + GIT_CFG + ["ls-remote", "--tags", "--", url, "refs/tags/fj/*"],
                       env=git_env(), capture_output=True, text=True)
        for ln in (r.stdout or "").splitlines():
            h, _, name = ln.partition("\t")
            if h == commit and name.startswith("refs/tags/fj/") and not name.endswith("^{}"):
                return name[len("refs/tags/fj/"):]
    return commit


def remote_commits(url, ref):
    """Commit SHAs `ref` currently points at on the first reachable candidate host: the commit
    itself plus (mirror) its forgejo SHA, so it compares equal to a stored built commit from
    either host. A 40-hex pin is returned as is. Empty set when it cannot be resolved."""
    if ref and SHA40.fullmatch(ref):
        return {ref.lower()}
    for u, mir in candidate_urls(url):
        pats = [ref or "HEAD"] + ([f"{ref}^{{}}"] if ref else [])
        r = run_hidden(["git"] + GIT_CFG + ["ls-remote", "--", u] + pats,
                       env=git_env(), capture_output=True, text=True)
        hs = {ln.split("\t")[0] for ln in (r.stdout or "").splitlines() if "\t" in ln}
        if r.returncode == 0 and hs:
            return hs | {fj_sha(u, h, mir) for h in hs} if mir else hs
    return set()


def commit_subjects(repo, old, limit=30):
    """['<abbrev> <subject>', ...] for the commits in old..HEAD of a (shallow) checkout, newest
    first, capped at `limit` (a final '... and N more' line when cut). None when the range can
    not be known (no old sha, old not fetchable, not an ancestor): callers just skip the list."""
    if not old or not SHA40.fullmatch(old):
        return None
    old = old.lower()
    _git(repo, ["fetch", "-q", "--no-tags", "--depth", "200", "origin", "HEAD"])
    ref = None
    for cand, spec in ((old, old), (f"refs/tags/fj/{old}", f"+refs/tags/fj/{old}:refs/tags/fj/{old}")):
        if _git(repo, ["rev-parse", "-q", "--verify", f"{cand}^{{commit}}"]).returncode:
            _git(repo, ["fetch", "-q", "--no-tags", "--depth", "200", "origin", spec])
        if not _git(repo, ["rev-parse", "-q", "--verify", f"{cand}^{{commit}}"]).returncode:
            ref = cand
            break
    if ref is None or _git(repo, ["merge-base", "--is-ancestor", ref, "HEAD"]).returncode:
        return None
    r = _git(repo, ["log", "--format=%h %s", f"{ref}..HEAD"])
    if r.returncode:
        return None
    lines = [x for x in r.stdout.splitlines() if x.strip()]
    if len(lines) > limit:
        lines = lines[:limit] + [f"... and {len(lines) - limit} more"]
    return lines


def _fallback_log(url, next_url, why=""):
    first = next((ln.strip() for ln in (why or "").splitlines() if ln.strip()), "")
    if next_url == url:
        log(f"{url}: commit not found by its own id ({first or 'missing'}) — trying the old forgejo id")
    else:
        log(f"fetching {url} failed{f' ({first})' if first else ''} — trying {next_url}")


def _has_commit(repo, sha):
    return not _git(repo, ["rev-parse", "-q", "--verify", f"{sha}^{{commit}}"]).returncode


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
    cands = candidate_urls(url)
    last_err = ""
    for i, (u, mir) in enumerate(cands):
        if mir and not (ref and SHA40.fullmatch(ref)):
            continue                     # the fj/<sha> attempt only differs for a pinned commit
        if i:
            _fallback_log(cands[i - 1][0], u, last_err)
        run(["remote", "set-url", "origin", u])
        want = mirror_ref(ref, mir) or "HEAD"
        rc, tail = git_progress(tmp, ["fetch", "--progress", "--depth", "1", "--no-tags", "origin",
                                      want], label)
        r = _R(rc, "\n".join(tail[-5:]))
        target = "FETCH_HEAD"
        if (r.returncode and ref and not mir and not is_conn_error(r.stderr)
                and re.fullmatch(r'[0-9a-fA-F]{7,40}', ref)):
            # a commit the server won't serve by id: fetch everything, then check it out
            rc2, tail2 = git_progress(tmp, ["fetch", "--progress", "--no-tags", "origin",
                                            "+refs/heads/*:refs/remotes/origin/*",
                                            "+refs/tags/*:refs/tags/*"], label)
            if rc2 == 0 and _has_commit(tmp, ref):
                r, target = _R(0), ref
        if not r.returncode:
            break
        last_err = r.stderr
        if i == len(cands) - 1:
            die(f"git fetch {u} {want} failed: {r.stderr.strip()}")
    rc, tail = git_progress(tmp, ["-c", "advice.detachedHead=false", "checkout", "--progress",
                                  "--detach", target], label)
    if rc:
        die("git checkout failed: " + "\n".join(tail[-5:]))
    commit = run(["rev-parse", "HEAD"]).stdout.strip()
    if mir:
        commit = ref.lower() if ref and SHA40.fullmatch(ref) else fj_sha(u, commit, mir)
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
    # git-lfs prints its "Downloading LFS objects: 37% (123/330), 1.2 GB | 5 MB/s" meter only
    # to a terminal unless forced
    rc, tail = git_progress(repo, ["lfs", "pull", "origin"], label + " lfs",
                            env=dict(git_env(), GIT_LFS_FORCE_PROGRESS="1"))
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
    cands = candidate_urls(url)
    last_err = ""
    for i, (u, mir) in enumerate(cands):
        if mir and not (ref and SHA40.fullmatch(ref)):
            continue
        if i:
            _fallback_log(cands[i - 1][0], u, last_err)
        want = mirror_ref(ref, mir) or "HEAD"
        r = run(["fetch", "-q", "--depth", "1", "--filter=blob:none", "--no-tags", "--", u, want])
        if r.returncode and ref and not mir and not is_conn_error(r.stderr) \
                and re.fullmatch(r'[0-9a-fA-F]{7,40}', ref):
            r = run(["fetch", "-q", "--filter=blob:none", "--no-tags", "--", u,
                     "+refs/heads/*:refs/remotes/o/*"])
            commit = ref
            if not r.returncode and not _has_commit(workdir, ref):
                r = _R(1, f"{ref} is not on {u}")
        else:
            commit = "FETCH_HEAD"
        if not r.returncode:
            break
        last_err = r.stderr
        if i == len(cands) - 1:
            die(f"git fetch {u} {want} failed: {r.stderr.strip()}")
    c = run(["rev-parse", "--verify", commit + "^{commit}"])
    if c.returncode:
        die(f"{u}: {want} is not a commit")
    commit = c.stdout.strip()
    t = run_hidden(["git", "-C", workdir, "show", f"{commit}:{relpath}"], env=git_env(),
                       capture_output=True)
    if mir:
        commit = ref.lower() if ref and SHA40.fullmatch(ref) else fj_sha(u, commit, mir)
    if t.returncode:
        return None, commit
    return t.stdout.decode("utf-8", "replace"), commit


def git_clone_full(url, dest, ref, commit=None):
    """Full clone (all history) for a profile's repo; then check out `commit` (pinned by the
    validation step) or ref. An existing clone is updated with fetch. Returns HEAD."""
    cands = candidate_urls(url)
    last_err = ""
    for i, (u, mir) in enumerate(cands):
        if mir and not (commit and SHA40.fullmatch(commit)):
            continue
        if i:
            _fallback_log(cands[i - 1][0], u, last_err)
        if os.path.isdir(os.path.join(dest, ".git")):
            r = _git(dest, ["fetch", "-q", "--tags", "--force", "--", u,
                            "+refs/heads/*:refs/remotes/origin/*"])
        else:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if os.path.lexists(dest):           # a half-made earlier clone (no .git)
                remove_or_die(dest, f"{dest} (an interrupted earlier clone)")
            r = run_hidden(["git"] + GIT_CFG + ["clone", "-q", "--no-checkout", "-c",
                                                "core.autocrlf=false", "--", u, dest],
                           env=git_env(), capture_output=True, text=True)
        if not r.returncode and mir and commit and SHA40.fullmatch(commit) and _git(
                dest, ["rev-parse", "-q", "--verify", f"refs/tags/fj/{commit.lower()}^{{commit}}"]).returncode:
            r = _R(1, f"{u}: pinned commit {commit} is not on the mirror")   # older pin: try forgejo
        elif not r.returncode and not mir and commit and SHA40.fullmatch(commit) \
                and not _has_commit(dest, commit):
            r = _R(1, f"pinned commit {commit} is not on {u}")      # an old forgejo id: try its fj tag
        if not r.returncode:
            break
        last_err = r.stderr
        if i == len(cands) - 1:
            die(f"git {'fetch' if os.path.isdir(os.path.join(dest, '.git')) else 'clone'} "
                f"{u} failed: {r.stderr.strip()}")
    target = commit or (f"origin/{ref}" if ref else "origin/HEAD")
    if mir and commit and SHA40.fullmatch(commit):
        target = f"refs/tags/fj/{commit.lower()}"
    r = _git(dest, ["checkout", "-q", "--force", "--detach", target])
    if r.returncode and ref and not commit:
        r = _git(dest, ["checkout", "-q", "--force", "--detach", ref])     # tag or sha
    if r.returncode:
        die(f"git checkout {target} failed: {r.stderr.strip()}")
    _git(dest, ["clean", "-q", "-fdx"])
    lfs_pull(dest)
    head = _git(dest, ["rev-parse", "HEAD"]).stdout.strip()
    return commit.lower() if mir and commit and SHA40.fullmatch(commit) else head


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
    if GRADLE_RE.search(out) and "--console" not in out:
        out += " --console=plain"               # one "> Task :name" line per task (progress)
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


# gradle (--console=plain): "> Task :compileJava", "> Task :lunagc:jar UP-TO-DATE"
GRADLE_TASK_RE = re.compile(r'^> Task (:\S+)(?:\s+([A-Z][A-Z-]*(?:\s[A-Z-]+)*))?\s*$')


def parse_gradle_line(line):
    """A gradle output line -> ("task", name, outcome) / ("configure", project) /
    ("download", url) (the wrapper fetching its distribution) / ("result", text) / None."""
    line = line.split("\r")[-1].strip()
    m = GRADLE_TASK_RE.match(line)
    if m:
        return ("task", m.group(1), m.group(2) or "")
    m = re.match(r'^> Configure project (\S+)', line)
    if m:
        return ("configure", m.group(1))
    m = re.match(r'^Downloading (https?://\S+)', line)
    if m:
        return ("download", m.group(1))
    if re.match(r'^BUILD (SUCCESSFUL|FAILED)\b', line):
        return ("result", line)
    return None


def run_steps(cmds, cwd, values, osname, label):
    """Run cfg build steps (shell). All output goes to the job log + launcher.log; a failed
    step ends with its last 30 lines in the error. Inside a server build (BuildProgress) the
    gradle steps form its "gradle build" stage (progress by `> Task` lines against the
    expected count) and the other steps its "build steps" stage."""
    from .common import current_build
    bp = current_build()
    other = [c for c in cmds if not GRADLE_RE.search(fill(c, values, osname))]
    n_other = 0
    for c in cmds:
        line = fill(c, values, osname)
        gradle = bool(GRADLE_RE.search(line))
        log(f"{label}$ {line}")
        if bp is not None:
            if gradle:
                bp.start("gradle", line[:120])
            else:
                bp.start("steps", line[:120])
                if bp.current() == "steps":
                    bp.set(n_other / max(len(other), 1), line[:120])
                n_other += 1
        tail = collections.deque(maxlen=30)

        def on_line(l, gradle=gradle):
            l = l.split("\r")[-1]
            tail.append(l)
            if bp is None or not l.strip():
                return False
            g = parse_gradle_line(l) if gradle else None
            if g and g[0] == "task":
                bp.task(g[1], g[2])
            elif g and g[0] == "download":
                bp.set_detail("downloading Gradle: " + g[1].rsplit("/", 1)[-1])
            elif g and g[0] == "configure":
                bp.set_detail(f"configuring project {g[1]}")
            elif not gradle or not bp.tasks:
                bp.set_detail(l.strip()[:160])
            return False                        # always logged as well
        try:
            rc = stream_run(line, label=f"[{label}]", shell=True, cwd=cwd, env=step_env(),
                            on_line=on_line)
        except BaseException:
            if gradle:
                stop_gradle(cwd, osname)
            raise
        if rc:
            if gradle:
                stop_gradle(cwd, osname)
            die(f"{label} step failed (exit {rc}): {line}\n--- last {len(tail)} lines ---\n"
                + "\n".join(tail))
        if bp is not None and not gradle and bp.current() == "steps":
            bp.set(n_other / max(len(other), 1))


def install_file(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.lexists(dst) and (os.path.islink(dst) or not os.path.isfile(dst)):
        die(f"refusing to replace non-regular file {dst}")
    shutil.copy2(src, dst)
