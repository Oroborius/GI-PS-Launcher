"""git access, build-step execution (placeholder filling + quoting), Java detection."""
import os, re, shlex, shutil
from .common import run_hidden

from .cfg import PLACEHOLDERS
from .common import die, log, stream_run, system_python


def git_env():
    # never prompt: no terminal prompt, no askpass, no Git Credential Manager dialog (Windows)
    return dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="echo", GCM_INTERACTIVE="never")


def _git(dest, args, **kw):
    return run_hidden(["git", "-C", dest] + args, env=git_env(), capture_output=True,
                          text=True, **kw)


def need_git():
    if not shutil.which("git"):
        from .deps import ensure
        from .settings import default_data_dir
        ensure(["git"], default_data_dir(), what="server profiles")


def git_fetch(url, ref, dest):
    """Shallow checkout of url@ref (branch, tag or commit; None = remote HEAD) into dest.
    Returns the checked-out commit."""
    os.makedirs(dest, exist_ok=False)
    run = lambda args: _git(dest, args)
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
        r = run_hidden(["git", "clone", "-q", "--no-checkout", "--", url, dest],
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


def fill(cmd, values, osname):
    q = win_quote if osname == "windows" else shlex.quote
    out = re.sub(r'\{(' + "|".join(PLACEHOLDERS) + r')\}', lambda m: q(values[m.group(1)]), cmd)
    if osname == "windows" and out.startswith("./"):
        out = out[2:]                           # ./gradlew -> gradlew (gradlew.bat under cmd)
    m = re.match(r'(python3?)(\s|$)', out)
    if m:            # python steps: this interpreter (from source) or the system python3 (frozen)
        out = q(system_python()) + out[len(m.group(1)):]
    return out


def run_steps(cmds, cwd, values, osname, label):
    for c in cmds:
        line = fill(c, values, osname)
        log(f"{label}$ {line}")
        rc = stream_run(line, label=f"[{label}]", shell=True, cwd=cwd, env=git_env())
        if rc:
            die(f"{label} step failed (exit {rc}): {line}")


def install_file(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.lexists(dst) and (os.path.islink(dst) or not os.path.isfile(dst)):
        die(f"refusing to replace non-regular file {dst}")
    shutil.copy2(src, dst)
