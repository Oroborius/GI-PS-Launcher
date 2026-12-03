"""Dependencies: detect what an action needs, and offer to install what is missing — only after
an explicit yes, showing the exact command first (GUI dialog / y/N on a terminal).

Options per dependency, default first:
- portable (no admin rights; preferred where it exists): Java (Eclipse Temurin JRE from the
  Adoptium API, whose response carries the sha256 of the archive) and MongoDB (official
  fastdl.mongodb.org archive, verified against its published .sha256 file) are unpacked into
  <data>/deps/<name>/ and put on PATH for the launcher and its children;
  On Windows also git (MinGit), Git LFS and 7-Zip, from their official GitHub releases with the
  sha256 pinned here;
- the system package manager: pacman / apt-get / dnf / zypper (Linux, through pkexec when there
  is no terminal, else sudo), winget (Windows), or the download page when none applies.
MongoDB has no official package on Arch (AUR only) and needs MongoDB's own repo on Debian/Fedora/
openSUSE, so there the portable download is the only offered install (with an explanation)."""
import json, os, platform, re, shutil, sys, tarfile, zipfile
from .common import rmtree, run_hidden

from .common import (check_cancel, confirm, ctx, die, download, frozen, log, sha256_file,
                     stream_run)

MONGO_VERSION = "8.0.4"
GIT_LFS_VERSION = "3.8.1"
# sha256 pinned from git-lfs's signed sha256sums.asc for v3.8.1 (verified against the release).
_GIT_LFS_SHA = {"amd64": "5bb771c12b3dacc535e912d0270a010c209d4da2e63819c5918e3547c2defed9",
                "arm64": "7e70990e339efab3e793affb919355b548c9a41c5b6bb52d90267bcb84ba4784"}
# Windows portables of git and 7-Zip: sha256 as published with each release on GitHub.
MINGIT_VERSION = "2.56.1.2"
_MINGIT_TAG = "v2.56.1.windows.2"
_MINGIT = {"x64": ("64-bit", "e9a9cad9be796c049d2bf709aadb728d85615011675b8e0c67548bda66f30d28"),
           "aarch64": ("arm64", "84ae1d8b39131a6ad363004a3681cc9fa7490ce8eb82bc4f956fa047a2701caf")}
SEVENZIP_VERSION = "26.06"
_7Z_EXTRA_SHA = "396c180f12d2247c24b0b1fcd482c6fc2a2700f61211ffede1061dd971f5e104"
_7ZR_SHA = "e80db2dad715a6c5adabe292d31ed54e11f4e9b99ca349827b50573b175891bc"
PM_ORDER = ("pacman", "apt-get", "dnf", "zypper")


def _java_ok(need):
    from .steps import java_major
    jm = java_major()
    return jm is not None and (not need or jm >= need), f"java {jm}" if jm else "no java"


def _jdk_ok(need):
    """A JDK (javac) — building a server (gradle) needs one; running it only needs a JRE."""
    j = shutil.which("javac")
    if not j:
        return False, "no javac (JDK)"
    r = run_hidden([j, "-version"], capture_output=True, text=True)
    m = re.search(r'javac (\d+)(?:\.(\d+))?', r.stdout + r.stderr)
    if not m:
        return False, "javac version unknown"
    major = int(m.group(1)) if m.group(1) != "1" else int(m.group(2) or 0)
    return (not need or major >= need), f"javac {major}"


def _tk_ok():
    try:
        import tkinter
        return True, tkinter.__name__
    except ImportError as e:
        return False, str(e)


def is_store_alias(p):
    """The Microsoft Store 'python3.exe' alias under ...\\WindowsApps\\ only opens the Store."""
    return bool(p) and "\\windowsapps\\" in p.lower().replace("/", "\\")


def real_python(names=None):
    """A system Python that really runs (skips Store aliases; `-c print(1)` with a timeout)."""
    names = names or (("py", "python3", "python") if os.name == "nt" else ("python3", "python"))
    for n in names:
        p = shutil.which(n)
        if not p or is_store_alias(p):
            continue
        try:
            from .common import run_hidden
            r = run_hidden([p, "-c", "print(1)"], capture_output=True, text=True, timeout=15)
            if r.returncode == 0 and r.stdout.strip() == "1":
                return p
        except (OSError, Exception):
            continue
    return None


def _py_ok():
    if not frozen():
        return True, sys.executable
    # build steps and the Linux security-file stand-in run inside the launcher itself
    # (`--internal runpy`): a system Python is optional
    p = real_python()
    return True, p or f"built in ({sys.executable} --internal runpy)"


def _which(*names):
    def check():
        p = next((shutil.which(n) for n in names if shutil.which(n)), None)
        return bool(p), p or f"no {names[0]} on PATH"
    return check


def _7z_ok():
    from .common import sevenzip
    p = sevenzip(required=False)
    return bool(p), p or "no 7z"


# name -> description, package names per manager, winget id, download page, portable kind
DEPS = {
    "python": {"why": "Python 3 (patch build steps, Linux security-file stand-in)",
               "pkgs": {"pacman": ["python"], "apt-get": ["python3"], "dnf": ["python3"],
                        "zypper": ["python3"]},
               "winget": "Python.Python.3.13", "page": "https://www.python.org/downloads/"},
    "java": {"why": "Java (the server; version from the server jar or patcher.cfg)",
             "pkgs": {"pacman": ["jre-openjdk-headless"], "apt-get": ["openjdk-{N}-jre-headless"],
                      "dnf": ["java-latest-openjdk-headless"], "zypper": ["java-{N}-openjdk-headless"]},
             "winget": "EclipseAdoptium.Temurin.{N}.JDK", "page": "https://adoptium.net/",
             "portable": "java"},
    "jdk": {"why": "a Java JDK (building the server with gradle)",
            "pkgs": {"pacman": ["jdk-openjdk"], "apt-get": ["openjdk-{N}-jdk-headless"],
                     "dnf": ["java-latest-openjdk-devel"], "zypper": ["java-{N}-openjdk-devel"]},
            "winget": "EclipseAdoptium.Temurin.{N}.JDK", "page": "https://adoptium.net/",
            "portable": "jdk"},
    "mongod": {"why": "MongoDB (the server's database)",
               "pkgs": {}, "winget": "MongoDB.Server",
               "page": "https://www.mongodb.com/try/download/community", "portable": "mongodb",
               "no_pkg": {"pacman": "MongoDB is only in the AUR on Arch (mongodb-bin); ",
                          "apt-get": "Debian/Ubuntu need MongoDB's own apt repo (mongodb-org); ",
                          "dnf": "Fedora needs MongoDB's own yum repo (mongodb-org); ",
                          "zypper": "openSUSE needs MongoDB's own repo (mongodb-org); "}},
    "git-lfs": {"why": "Git LFS (repos that store large files in LFS, e.g. server resources)",
                "pkgs": {"pacman": ["git-lfs"], "apt-get": ["git-lfs"], "dnf": ["git-lfs"],
                         "zypper": ["git-lfs"]}, "winget": "GitHub.GitLFS",
                "page": "https://git-lfs.com/"},
    "git": {"why": "git (patch sources, server builds)",
            "pkgs": {m: ["git"] for m in PM_ORDER}, "winget": "Git.Git",
            "page": "https://git-scm.com/downloads"},
    "7z": {"why": "7-Zip (mirror downloads, pack)",
           "pkgs": {"pacman": ["7zip"], "apt-get": ["7zip"], "dnf": ["p7zip", "p7zip-plugins"],
                    "zypper": ["7zip"]},
           "winget": "7zip.7zip", "page": "https://www.7-zip.org/"},
    "gcc": {"why": "gcc (builds the Linux host-redirect shim once)",
            "pkgs": {"pacman": ["gcc"], "apt-get": ["gcc", "libc6-dev"], "dnf": ["gcc", "glibc-devel"],
                     "zypper": ["gcc"]}},
    "openssl": {"why": "openssl (self-signed cert for the security-file stand-in)",
                "pkgs": {m: ["openssl"] for m in PM_ORDER}, "winget": "ShiningLight.OpenSSL.Light",
                "page": "https://slproweb.com/products/Win32OpenSSL.html"},
    "curl": {"why": "curl (build steps that fetch files)",
             "pkgs": {m: ["curl"] for m in PM_ORDER}, "winget": "cURL.cURL",
             "page": "https://curl.se/windows/"},
    "rsync": {"why": "rsync + ssh (ssh:// mirrors only)",
              "pkgs": {"pacman": ["rsync", "openssh"], "apt-get": ["rsync", "openssh-client"],
                       "dnf": ["rsync", "openssh-clients"], "zypper": ["rsync", "openssh"]}},
    "tk": {"why": "tk (the GUI; built into the release binaries)",
           "pkgs": {"pacman": ["tk"], "apt-get": ["python3-tk"], "dnf": ["python3-tkinter"],
                    "zypper": ["python3-tk"]}, "info_only_frozen": True},
}
if os.name == "nt":                          # Windows has no package manager we can rely on, so
    for _n in ("git", "git-lfs", "7z"):      # offer a no-admin portable download (winget/page remain)
        DEPS[_n]["portable"] = _n
# Not needed on Windows (the Linux host redirect / security-file stand-in) or only for ssh://
# mirrors, which ask for it themselves: never listed or installed as "missing" there.
NOT_ON_WINDOWS = ("gcc", "openssl", "rsync")


def relevant():
    """The dependencies worth listing on this OS, git before git-lfs (which needs it)."""
    names = [n for n in DEPS if os.name != "nt" or n not in NOT_ON_WINDOWS]
    names.remove("git")
    names.insert(names.index("git-lfs"), "git")
    return names


def _lfs_ok():
    import subprocess
    if not shutil.which("git"):
        return False, "no git"
    try:
        from .common import run_hidden
        r = run_hidden(["git", "lfs", "version"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False, "git lfs not runnable"
    return (r.returncode == 0, (r.stdout.strip() or "git lfs") if r.returncode == 0
            else "git lfs is not installed")


CHECKS = {"python": _py_ok, "git": _which("git"), "git-lfs": _lfs_ok, "7z": _7z_ok, "gcc": _which("gcc"),
          "openssl": _which("openssl"), "curl": _which("curl"), "rsync": _which("rsync"),
          "mongod": _which("mongod"), "tk": _tk_ok}


def is_ok(name, java=None):
    if name == "java":
        return _java_ok(java)
    if name == "jdk":
        return _jdk_ok(java)
    return CHECKS[name]()


def missing(names, java=None):
    _refresh_windows_path()                  # installed by hand while the launcher was open
    return [n for n in names if not is_ok(n, java)[0]]


# ---------------------------------------------------------------- package managers
def package_manager():
    if os.name == "nt":
        return "winget" if shutil.which("winget") else None
    return next((m for m in PM_ORDER if shutil.which(m)), None)


def _priv(cmd):
    """Root for a package-manager command: pkexec when there is no terminal (GUI), else
    sudo; None when neither works (then the user gets the command to run themselves)."""
    if getattr(os, "geteuid", lambda: -1)() == 0:      # (never reached on Windows: winget)
        return cmd
    tty = sys.stdin is not None and sys.stdin.isatty() and ctx() is None
    if not tty and shutil.which("pkexec"):
        return ["pkexec"] + cmd
    if tty and shutil.which("sudo"):
        return ["sudo"] + cmd
    if shutil.which("pkexec"):
        return ["pkexec"] + cmd
    return None


def pm_command(name, pm, java=None):
    d = DEPS[name]
    n = str(java or 21)
    if pm == "winget":
        wid = d.get("winget")
        if not wid:
            return None
        return ["winget", "install", "--id", wid.replace("{N}", n), "-e",
                "--accept-package-agreements", "--accept-source-agreements"]
    pkgs = [p.replace("{N}", n) for p in d["pkgs"].get(pm, [])]
    if not pkgs:
        return None
    base = {"pacman": ["pacman", "-S", "--needed", "--noconfirm"],
            "apt-get": ["apt-get", "install", "-y"], "dnf": ["dnf", "install", "-y"],
            "zypper": ["zypper", "--non-interactive", "install"]}[pm]
    return base + pkgs


# ---------------------------------------------------------------- portable installs
def deps_dir(data_dir):
    return os.path.join(data_dir, "deps")


def activate(data_dir):
    """Put portable deps (<data>/deps/*/…/bin) first on PATH (this process + children)."""
    root = deps_dir(data_dir)
    if not os.path.isdir(root):
        return []
    added = []
    for name in sorted(os.listdir(root)):
        for r, dirs, files in os.walk(os.path.join(root, name)):
            bindir = (os.path.basename(r) == "bin"
                      and any(f.split(".")[0] in ("java", "mongod") for f in files))
            # portable git-lfs / 7-Zip (no bin/ dir); MinGit's cmd/git.exe is the one for PATH
            tooldir = any(f in files for f in ("git-lfs.exe", "git-lfs", "7za.exe"))
            gitdir = os.path.basename(r) == "cmd" and "git.exe" in files
            if bindir or tooldir or gitdir:
                added.append(r)
                dirs[:] = []
    path = os.environ.get("PATH", "").split(os.pathsep)
    new = [a for a in added if a not in path]
    if new:
        os.environ["PATH"] = os.pathsep.join(new + path)
    return added


def _arch():
    m = platform.machine().lower()
    return "aarch64" if m in ("arm64", "aarch64") else "x64"


def resolve_java(major, image="jre"):
    """(url, sha256, filename) of the newest Temurin JRE `major` for this OS, from the official
    Adoptium API (the API response carries the archive's sha256)."""
    from .common import http_read
    osn = "windows" if os.name == "nt" else ("mac" if sys.platform == "darwin" else "linux")
    url = (f"https://api.adoptium.net/v3/assets/latest/{int(major)}/hotspot?architecture={_arch()}"
           f"&image_type={image}&os={osn}&vendor=eclipse")
    text = http_read(url)
    try:
        pkg = json.loads(text or "[]")[0]["binary"]["package"]
        return pkg["link"], pkg["checksum"].lower(), pkg["name"]
    except (ValueError, KeyError, IndexError, TypeError):
        die(f"Adoptium has no Java {major} {image.upper()} for this platform")


def resolve_mongodb():
    """(url, sha256, filename) of MongoDB Community MONGO_VERSION; the sha256 comes from the
    .sha256 file MongoDB publishes next to each archive."""
    from .common import http_read
    if os.name == "nt":
        name = f"mongodb-windows-x86_64-{MONGO_VERSION}.zip"
        url = f"https://fastdl.mongodb.org/windows/{name}"
    else:
        a = "aarch64" if _arch() == "aarch64" else "x86_64"
        name = f"mongodb-linux-{a}-ubuntu2204-{MONGO_VERSION}.tgz"
        url = f"https://fastdl.mongodb.org/linux/{name}"
    text = http_read(url + ".sha256")
    m = re.match(r'\s*([0-9a-fA-F]{64})', text or "")
    if not m:
        die(f"no published sha256 for {url}")
    return url, m.group(1).lower(), name


def resolve_git_lfs():
    """(url, sha256, filename) of the official standalone Git LFS for Windows — a no-admin .zip from
    the git-lfs GitHub release. The sha256 is pinned from that release's signed sha256sums.asc, so no
    GitHub API call (or its rate limit / User-Agent rules) is needed."""
    a = "arm64" if _arch() == "aarch64" else "amd64"
    name = f"git-lfs-windows-{a}-v{GIT_LFS_VERSION}.zip"
    url = f"https://github.com/git-lfs/git-lfs/releases/download/v{GIT_LFS_VERSION}/{name}"
    return url, _GIT_LFS_SHA[a], name


def resolve_git():
    """(url, sha256, filename) of MinGit, Git for Windows' official no-install .zip for other apps."""
    arch, sha = _MINGIT[_arch()]
    name = f"MinGit-{MINGIT_VERSION}-{arch}.zip"
    return (f"https://github.com/git-for-windows/git/releases/download/{_MINGIT_TAG}/{name}", sha, name)


def _7zip_url(name):
    return f"https://github.com/ip7z/7zip/releases/download/{SEVENZIP_VERSION}/{name}"


def resolve_7z():
    """(url, sha256, filename) of the official standalone 7-Zip console (7za.exe, in a .7z)."""
    name = f"7z{SEVENZIP_VERSION.replace('.', '')}-extra.7z"
    return _7zip_url(name), _7Z_EXTRA_SHA, name


def _unpack_7z_extra(arc, tmp, dl):
    """7-Zip's extra package is itself a .7z: unpack it with the official single-file 7zr.exe."""
    zr = _fetch(_7zip_url("7zr.exe"), _7ZR_SHA, os.path.join(dl, f"7zr-{SEVENZIP_VERSION}.exe"))
    sub = "arm64" if _arch() == "aarch64" else "x64"
    r = run_hidden([zr, "e", "-y", "-bd", f"-o{tmp}", arc, f"{sub}/7za.exe", f"{sub}/7za.dll",
                    "License.txt"], capture_output=True, text=True, errors="replace")
    if r.returncode or not os.path.isfile(os.path.join(tmp, "7za.exe")):
        die(f"could not unpack {os.path.basename(arc)}: {(r.stderr or r.stdout).strip()[-300:]}")


RESOLVERS = {"git": lambda java: resolve_git(),
             "7z": lambda java: resolve_7z(),
             "java": lambda java: resolve_java(java or 21),
             "jdk": lambda java: resolve_java(java or 21, "jdk"),
             "mongodb": lambda java: resolve_mongodb(),
             "git-lfs": lambda java: resolve_git_lfs()}


def _fetch(url, sha, path):
    """Download url to path unless it is already there; refuse a wrong sha256. Returns path."""
    if not (os.path.isfile(path) and sha256_file(path) == sha):
        log(f"downloading {url}")
        download(url, path)
    got = sha256_file(path)
    if got != sha:
        os.remove(path)
        die(f"{os.path.basename(path)}: sha256 mismatch ({got} != {sha}) — refusing it")
    return path


def install_portable(kind, data_dir, java=None):
    url, sha, name = RESOLVERS[kind](java)
    dest = os.path.join(deps_dir(data_dir), f"{kind}-{java}" if kind in ("java", "jdk") else kind)
    dl = os.path.join(data_dir, "downloads")
    os.makedirs(dl, exist_ok=True)
    arc = _fetch(url, sha, os.path.join(dl, re.sub(r'[^\w.\-]', '_', name)))
    tmp = dest + ".new"
    rmtree(tmp)                          # clears read-only files (Windows) instead of leaving them
    os.makedirs(tmp)
    log(f"unpacking {name} -> {dest}")
    if name.endswith(".zip"):
        with zipfile.ZipFile(arc) as z:
            for i in z.infolist():
                p = i.filename
                if p.startswith(("/", "\\")) or ".." in p.replace("\\", "/").split("/") or ":" in p:
                    die(f"{name}: unsafe entry {p!r}")
            z.extractall(tmp)
    elif name.endswith(".7z"):
        _unpack_7z_extra(arc, tmp, dl)
    else:
        with tarfile.open(arc, "r:*") as t:
            t.extractall(tmp, filter="data")
    rmtree(dest)                         # os.replace can't replace a non-empty dir (Windows: at all)
    os.replace(tmp, dest)
    activate(data_dir)
    return dest


# ---------------------------------------------------------------- the consent flow
def options(name, java=None):
    """[(label, kind, payload)] in the order they are offered."""
    d = DEPS[name]
    out = []
    if d.get("portable"):
        out.append((f"download a portable {name} into the launcher's data dir (no admin rights)",
                    "portable", d["portable"]))
    pm = package_manager()
    if pm:
        cmd = pm_command(name, pm, java)
        if cmd:
            if pm != "winget":
                pc = _priv(cmd)
                if pc:
                    out.append((f"install with {pm}", "command", pc))
                else:
                    out.append((f"install with {pm} (run it yourself as root)", "manual", cmd))
            else:
                out.append(("install with winget", "command", cmd))
    if d.get("page") and os.name == "nt":
        out.append((f"open the download page {d['page']}", "page", d["page"]))
    return out


def hint(name, java=None):
    pm = package_manager()
    d = DEPS[name]
    note = (d.get("no_pkg") or {}).get(pm or "", "")
    cmd = pm_command(name, pm, java) if pm else None
    return note + (f"install with: {' '.join(cmd)}" if cmd else f"get it from {d.get('page', 'your distribution')}")


def _refresh_windows_path():
    """Pull PATH that a winget/MSI install just wrote to the registry into this running process, so a
    freshly installed tool is found without relaunching the launcher (winget edits HKLM/HKCU, not our
    environment). No-op off Windows and on any error."""
    if os.name != "nt":
        return
    try:
        import winreg
        have = os.environ.get("PATH", "").split(os.pathsep)
        for hive, sub in ((winreg.HKEY_LOCAL_MACHINE,
                           r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                          (winreg.HKEY_CURRENT_USER, "Environment")):
            try:
                with winreg.OpenKey(hive, sub) as k:
                    raw = winreg.QueryValueEx(k, "Path")[0]
            except OSError:
                continue
            for p in os.path.expandvars(raw).split(os.pathsep):
                if p and p not in have:
                    have.append(p)
        os.environ["PATH"] = os.pathsep.join(have)
    except Exception as e:                   # never let a PATH refresh break an install flow
        log(f"(could not refresh PATH from registry: {e})")


def ensure(names, data_dir, java=None, yes=False, what="this step"):
    """Make sure every dependency in `names` is present, offering installs (each only after an
    explicit yes). Dies with a hint for anything still missing."""
    names = list(names)
    if "git-lfs" in names:                   # git-lfs can't work (or be detected) without git
        names = [n for n in names if n != "git"]
        names.insert(names.index("git-lfs"), "git")
    for name in missing(names, java):
        if is_ok(name, java)[0]:             # came with one installed just before (git -> git-lfs)
            continue
        d = DEPS[name]
        if name == "tk" and frozen():
            continue
        label = d["why"] + (f" {java}+" if name in ("java", "jdk") and java else "")
        offered = False
        for text, kind, payload in options(name, java):
            if kind == "manual":
                log(f"{label} is missing; as root run: {' '.join(payload)}")
                continue
            shown = (" ".join(payload) if kind == "command" else
                     payload if kind == "page" else
                     f"portable {payload}: official download, sha256-checked, unpacked into "
                     f"{deps_dir(data_dir)}")
            note = (d.get("no_pkg") or {}).get(package_manager() or "", "")
            offered = True
            if not confirm(f"{label} is needed for {what} but missing. {note}{text}?", yes,
                           f"{label} is missing.\n{note}\nOption: {text}\nCommand:\n  {shown}"):
                continue
            check_cancel()
            if kind == "portable":
                install_portable(payload, data_dir, java)
            elif kind == "page":
                import webbrowser
                webbrowser.open(payload)
                die(f"install {name} from the page that just opened, then try again")
            else:
                log("$ " + " ".join(payload))
                rc = stream_run(payload)
                if rc:
                    log(f"WARNING: the install command failed (exit {rc})")
                _refresh_windows_path()   # winget/MSI write PATH to the registry, not our process
            if is_ok(name, java)[0]:
                log(f"{name}: OK ({is_ok(name, java)[1]})")
                break
        if not is_ok(name, java)[0]:
            die(f"{label} is required for {what} — " + hint(name, java)
                + ("" if offered else " (nothing could be offered automatically)"))


def report(names=None, java=None):
    """[(name, ok, detail, hint)] for the Settings page / `deps` CLI (default: relevant())."""
    _refresh_windows_path()
    names = relevant() if names is None else names
    out = []
    for n in names:
        okk, det = is_ok(n, java)
        out.append((n, okk, det, "" if okk else hint(n, java)))
    return out
