"""Linux runtime: Wine runner + prefix setup (shared between profiles that use the same
runner), the security-file stand-in, the LD_PRELOAD host-redirect shim and the steam.exe launch
chain (what Game.sh does)."""
import datetime, http.client, os, re, shutil, stat, subprocess, tempfile, threading, time, urllib.error
from .common import run_hidden, popen_hidden

from .common import (PACKER_ID, python_cmd, contained, die, download, log, port_up, rmtree,
                     sha256_file, wait_port)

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


PREFIX_MARKER = ".gi-ps-launcher-prefix"
LEGACY_PREFIX_MARKERS = (".genshin-patcher-prefix",)    # prefixes made by genshin-patcher 2.x


def setup_prefix(runner, prefix, lx, dldir, own):
    """Port of bin/prefix-setup.sh: fresh win64 prefix, then (if the cfg lists them) Wine
    Mono and DXVK. Each step is skipped when already done."""
    wine, ws = os.path.join(runner, "bin", "wine"), os.path.join(runner, "bin", "wineserver")
    env = wine_env(runner, prefix)
    q = dict(env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.path.exists(ws):
        run_hidden([ws, "-k"], **q)
    marker = os.path.join(prefix, PREFIX_MARKER)
    ours = any(os.path.isfile(os.path.join(prefix, m)) for m in (PREFIX_MARKER,) + LEGACY_PREFIX_MARKERS)
    if not os.path.isfile(os.path.join(prefix, "system.reg")):
        if os.path.exists(prefix) and os.listdir(prefix):
            # a half-made prefix is only wiped if this tool created it (marker file)
            if not own or not ours or os.path.islink(prefix):
                die(f"{prefix} exists but is not a Wine prefix (no system.reg) and was not "
                    f"created by this launcher — refusing to touch it; remove it yourself")
            log(f"prefix: removing the incomplete prefix {prefix} (created by this tool)")
            rmtree(prefix)
        os.makedirs(prefix, exist_ok=True)
        with open(marker, "w") as fh:
            fh.write(f"created by {PACKER_ID} {datetime.datetime.now().isoformat()}\n")
        log(f"prefix: creating win64 prefix at {prefix}")
        from .common import stream_run
        if stream_run([wine, "wineboot", "-u"], env=env):
            die("wineboot failed")
        if os.path.exists(ws):
            run_hidden([ws, "-w"], **q)
        if not os.path.isfile(os.path.join(prefix, "system.reg")):
            die(f"wineboot did not create {prefix}/system.reg")
    else:
        log(f"prefix: {prefix} exists")
    if lx.get("mono_url"):
        r = run_hidden([wine, "uninstaller", "--list"], env=env, capture_output=True, text=True)
        if "mono" not in r.stdout.lower():
            msi = fetch_verified(lx["mono_url"], lx["mono_sha256"], dldir, "Wine Mono")
            log("prefix: installing Wine Mono")
            if run_hidden([wine, "msiexec", "/i", msi, "/qn", "/norestart"], env=env).returncode:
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
                run_hidden([wine, "reg", "add", r"HKCU\Software\Wine\DllOverrides", "/v", dll,
                                "/d", "native", "/f"], **q)
            log(f"prefix: DXVK installed ({n} DLLs, native overrides set)")
        else:
            log("prefix: DXVK overrides present")
    if os.path.exists(ws):
        run_hidden([ws, "-w"], **q)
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
    r = run_hidden([ossl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                        "-keyout", os.path.join(secdir, "key.pem"),
                        "-out", os.path.join(secdir, "cert.pem"),
                        "-subj", "/CN=dispatchosglobal.yuanshen.com", "-addext",
                        "subjectAltName=DNS:dispatchosglobal.yuanshen.com,DNS:*.yuanshen.com"],
                       capture_output=True, text=True)
    if r.returncode:
        log(f"WARNING: openssl failed: {r.stderr.strip()[:200]}")
    else:
        log(f"generated self-signed cert/key in {secdir}")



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
    r = run_hidden(["gcc", "-shared", "-fPIC", "-O2", "-o", so + ".tmp", src, "-ldl"])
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



FPSUNLOCK_URL = "https://codeberg.org/NelloKudo/fpsunlock/releases/download/1.2.1-test/fpsunlock.exe"
FPSUNLOCK_SHA256 = "5ca0072194ff3f65610984a6ee0bce4a324624983c6deba330913e14e2093b32"


def ensure_fpsunlock(data_dir):
    """The fpsunlock tool (MIT, by NelloKudo), downloaded once and checked by sha256.
    Returns its path, or "" (with a logged reason) when it can't be had."""
    d = os.path.join(data_dir, "tools", "fpsunlock")
    exe = os.path.join(d, "fpsunlock.exe")
    if os.path.isfile(exe) and sha256_file(exe) == FPSUNLOCK_SHA256:
        return exe
    os.makedirs(d, exist_ok=True)
    try:
        download(FPSUNLOCK_URL, exe + ".dl")
    except BaseException as e:          # die() raises SystemExit: never block the launch
        log(f"FPS unlock: download failed ({e}) — starting the game without it")
        return ""
    if sha256_file(exe + ".dl") != FPSUNLOCK_SHA256:
        os.remove(exe + ".dl")
        log("FPS unlock: the downloaded file does not match the expected checksum — not used")
        return ""
    os.replace(exe + ".dl", exe)
    return exe


def start_fpsunlock(wine, env, tool, fps, game_proc, procs, delay=20):
    """Starts the tool once the game has had time to come up; it keeps the cap applied until
    the game exits (the caller's wineserver -k ends it with the game)."""
    def run():
        t = time.time() + delay
        while time.time() < t:
            if game_proc.poll() is not None:
                return
            time.sleep(0.5)
        try:
            p = popen_hidden([wine, tool, str(int(fps))], env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            log(f"FPS unlock: could not start ({e})")
            return
        procs.append(p)
        log(f"FPS unlock: cap set to {int(fps)}")
    threading.Thread(target=run, daemon=True, name="fpsunlock").start()


def _has_process(argv0, proc="/proc"):
    """Whether a process runs under this name (Wine names a process by its Windows path)."""
    want = os.fsencode(argv0).lower()
    for pid in os.listdir(proc):
        if not pid.isdigit():
            continue
        try:
            with open(os.path.join(proc, pid, "cmdline"), "rb") as fh:
                if fh.read(4096).split(b"\0")[0].lower() == want:
                    return True
        except OSError:
            pass
    return False


def start_modloader(wine, env, mods, exe, game_proc, procs):
    """Starts the mod loader helper in the game's prefix as soon as the game process (exe, its
    Windows path) exists (see mods.start_helper); it stays up for the session."""
    from . import mods as mods_mod
    win = lambda p: "Z:" + p.replace("/", "\\")
    mods_mod.start_helper([wine, mods["helper"]], mods_mod.helper_env(env, mods, win), game_proc,
                          procs, cwd=os.path.dirname(mods["helper"]),
                          delay=mods.get("delay", 0), game_seen=lambda: _has_process(exe))


def launch_linux(game, rt, procs, logs, dry_run=False):
    """rt: {runner, prefix, tools, sec_payload, secsrv_port}. Starts the security-file
    stand-in (kept in procs, stopped by the caller), then the game through steam.exe."""
    tools, runner, prefix = rt["tools"], rt.get("runner") or "", rt.get("prefix") or ""
    wine = os.path.join(runner, "bin", "wine") if runner else ""
    if not runner or not os.access(wine, os.X_OK):
        die(f"no Wine runner ({wine or 'unset'}) — install the profile again (its cfg needs "
            f"[linux] runner_url) or set a runner in Settings")
    if not os.path.isfile(os.path.join(prefix, "system.reg")):
        die(f"Wine prefix {prefix} is not set up — install the profile again")
    env = wine_env(runner, prefix, os.environ.get("WINEDEBUG", "fixme-all"))
    env.update(WINE_ENABLE_TIMEOUT_FIX="1", WINELOADERNOEXEC="1", DXVK_STATE_CACHE_PATH=game,
               DISPLAY=os.environ.get("DISPLAY", ":0"))
    ws = os.path.join(runner, "bin", "wineserver")
    if os.path.exists(ws):
        run_hidden([ws, "-k"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1)
    strip_hoyoprotect(prefix)
    mb = os.path.join(game, "mhypbase.dll")
    if not os.path.exists(mb) and os.path.exists(mb + ".bak"):
        os.rename(mb + ".bak", mb)
    # security-file stand-in (dispatchosglobal.yuanshen.com -> 127.0.0.1:443 via the shim)
    secport = int(rt.get("secsrv_port") or 443)
    sechp = f"127.0.0.1:{secport}"
    if port_up(sechp):
        log(f"security-file stand-in already listening on {sechp}")
    else:
        secsrv = os.path.join(tools, "bin", "secsrv.py")
        secdir = os.path.join(tools, "secfile")
        payload = rt.get("sec_payload") or "OSRELWin7.1.0.bin"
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
            p = popen_hidden(python_cmd() + ["-I", secsrv], stdin=subprocess.DEVNULL,
                                 stdout=lf, stderr=subprocess.STDOUT,
                                 env=dict(os.environ, SEC_PAYLOAD=payload, SECSRV_PORT=str(secport)))
        procs.append(p)
        if not wait_port(sechp, 10, p):
            die(f"security-file stand-in failed to bind {sechp} — see {tools}/logs/secsrv.out")
        log(f"security-file stand-in on {sechp} (payload {payload})")
    so = preload_path(ensure_shim(tools))
    if dry_run:
        log("dry run: not starting the game")
        return 0
    env["LD_PRELOAD"] = so + (":" + os.environ["LD_PRELOAD"] if os.environ.get("LD_PRELOAD") else "")
    exe = "Z:" + os.path.join(game, "GenshinImpact.exe").replace("/", "\\")
    cmd = [wine, r"c:\windows\system32\steam.exe", exe]
    os.makedirs(logs, exist_ok=True)
    glog = os.path.join(logs, "game.log")
    log(f"game$ {' '.join(cmd)}   (log: {glog}; force-kill: WINEPREFIX={prefix} {ws} -k)")
    try:
        os.remove(os.path.join(game, "driverError.log"))
    except OSError:
        pass
    with open(glog, "wb") as lf:
        p = popen_hidden(cmd, cwd=game, env=env, stdout=lf, stderr=subprocess.STDOUT)
        if rt.get("fps_unlock") and rt.get("fpsunlock_exe"):
            start_fpsunlock(wine, env, rt["fpsunlock_exe"], rt["fps_unlock"], p, procs)
        if rt.get("mods"):
            start_modloader(wine, env, rt["mods"], exe, p, procs)
        try:
            while p.poll() is None:
                time.sleep(0.5)
        except KeyboardInterrupt:
            log("interrupted — killing the game (wineserver -k)")
            run_hidden([ws, "-k"], env=env)
        rc = p.wait()
    if rt.get("mods"):
        # the helper never exits on its own and would keep the prefix's wineserver alive
        for q in list(procs):
            if q.poll() is None and q.args and q.args[-1] == rt["mods"]["helper"]:
                q.terminate()
        run_hidden([ws, "-k"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log(f"game exited (code {rc})")
    de = os.path.join(game, "driverError.log")
    if os.path.isfile(de):
        with open(de, errors="replace") as fh:
            log("anticheat driver error: " + (fh.read().strip().splitlines() or [""])[-1])
    return rc


def runner_key(lx):
    """Profiles whose cfg names the same runner archive (sha256) share one runner + prefix."""
    return (lx.get("runner_sha256") or "")[:16]


def ensure_runtime(lx, data_dir, override_runner="", override_prefix=""):
    """Runner (downloaded once per archive sha256 into <data>/runners/<key>/) and prefix
    (<data>/prefixes/<key>/, created/updated by setup_prefix). User overrides from Settings
    win: an existing runner dir, an existing prefix (used as-is if it already has system.reg).
    Returns {runner, prefix}."""
    lx = lx or {}
    dl = os.path.join(data_dir, "downloads")
    if override_runner:
        runner = os.path.abspath(override_runner)
        if not os.access(os.path.join(runner, "bin", "wine"), os.X_OK):
            die(f"runner {runner}: no executable bin/wine in it")
        key = "custom-" + re.sub(r'[^\w.-]', '_', os.path.basename(runner.rstrip("/")))[:40]
    elif lx.get("runner_url"):
        key = runner_key(lx)
        base = os.path.join(data_dir, "runners", key)
        runner = contained(base, lx["runner_dir"], "runner_dir")
        if not os.access(os.path.join(runner, "bin", "wine"), os.X_OK):
            arc = fetch_verified(lx["runner_url"], lx["runner_sha256"], dl, "runner")
            extract_tar(arc, base)
            if not os.access(os.path.join(runner, "bin", "wine"), os.X_OK):
                die(f"runner archive has no executable {lx['runner_dir']}/bin/wine")
        else:
            log(f"runner: shared {runner}")
    else:
        die("the profile's patcher.cfg has no [linux] runner_url — set an existing Wine/Proton "
            "runner in Settings (Linux runner)")
    if override_prefix:
        prefix = os.path.abspath(override_prefix)
        if os.path.isfile(os.path.join(prefix, "system.reg")):
            log(f"prefix: using your existing prefix {prefix} unchanged")
            return {"runner": runner, "prefix": prefix}
        setup_prefix(runner, prefix, lx, dl, False)
    else:
        prefix = os.path.join(data_dir, "prefixes", key)
        setup_prefix(runner, prefix, lx, dl, True)
    return {"runner": runner, "prefix": prefix}


# ================================================================= existing runners / prefixes
ELF_MACHINES = {"x86_64": 0x3E, "amd64": 0x3E, "aarch64": 0xB7, "arm64": 0xB7, "i686": 0x03,
                "i386": 0x03}


def runner_dir(d):
    """The runner root (holds bin/wine) of a candidate dir: the dir itself, or <dir>/files (the
    Proton layout); None if neither has an executable wine for this machine."""
    for r in (d, os.path.join(d, "files")):
        w = os.path.join(r, "bin", "wine")
        if os.path.isfile(w) and os.access(w, os.X_OK):
            return r if _runs_here(w) else None
    return None


def _runs_here(wine):
    """False for an ELF built for another CPU (e.g. an arm64 Proton on x86_64)."""
    import platform
    want = ELF_MACHINES.get(platform.machine().lower())
    try:
        with open(wine, "rb") as fh:
            head = fh.read(20)
    except OSError:
        return False
    if head[:4] != b"\x7fELF" or want is None:
        return True                              # a script wrapper, or an unknown machine
    got = int.from_bytes(head[18:20], "little")
    return got == want or (want == 0x3E and got == 0x03)


def is_prefix(d):
    return os.path.isfile(os.path.join(d, "system.reg"))


def search_home():
    """Home dir searched for other launchers' runners/prefixes (tests point it elsewhere)."""
    return os.environ.get("GIPSL_RUNTIME_SEARCH_HOME") or os.path.expanduser("~")


def find_runtimes(settings=None, skip_pid=None, home=None):
    """Existing Wine runners and prefixes on this machine, most suitable first:
    ([(runner_root, where)], [(prefix, where)]). Looks at: other installed patch sources,
    the Settings overrides, An Anime Game Launcher (~/.local/share/anime-game-launcher: its
    configured runner + prefix, runners/*, game_prefix, prefix), Lutris wine runners and Steam
    compatibility tools (Proton). Prefixes that already have system32/steam.exe (the launch
    chain needs it) and Proton-style runners rank first. Read-only."""
    home = home or search_home()
    runners, prefixes, seen_r, seen_p = [], [], set(), set()

    def add_r(d, why, rank):
        r = runner_dir(d) if d else None
        if r and os.path.realpath(r) not in seen_r:
            seen_r.add(os.path.realpath(r))
            proton = os.path.basename(r) == "files" or "proton" in r.lower()
            # Proton builds ship the steam.exe the launch chain needs: prefer them over a
            # plain wine, also over another launcher's selected plain wine
            runners.append((rank - (1.5 if proton else 0), r, why))

    def add_p(d, why, rank):
        if d and is_prefix(d) and os.path.realpath(d) not in seen_p:
            seen_p.add(os.path.realpath(d))
            steam = os.path.isfile(os.path.join(d, "drive_c", "windows", "system32", "steam.exe"))
            prefixes.append((rank - (0.5 if steam else 0), d, why))

    if settings is not None:
        for pid, rec in sorted(settings.patch_sources().items()):
            lx = rec.get("linux") or {}
            if pid != skip_pid and lx:
                add_r(lx.get("runner"), f"patch source {pid}", 0)
                add_p(lx.get("prefix"), f"patch source {pid}", 0)
        ov = settings["linux"] or {}
        add_r(ov.get("runner"), "Settings", 0)
        add_p(ov.get("prefix"), "Settings", 0)
    aagl = os.path.join(home, ".local", "share", "anime-game-launcher")
    try:
        import json
        with open(os.path.join(aagl, "config.json"), encoding="utf-8") as fh:
            w = (json.load(fh).get("game") or {}).get("wine") or {}
        if w.get("builds") and w.get("selected"):
            add_r(os.path.join(w["builds"], w["selected"]), "An Anime Game Launcher (selected)", 1)
        add_p(w.get("prefix"), "An Anime Game Launcher (configured)", 1)
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    for base, why in ((os.path.join(aagl, "runners"), "An Anime Game Launcher"),
                      (os.path.join(home, ".local", "share", "lutris", "runners", "wine"), "Lutris"),
                      (os.path.join(home, ".steam", "root", "compatibilitytools.d"), "Steam"),
                      (os.path.join(home, ".local", "share", "Steam", "compatibilitytools.d"),
                       "Steam")):
        try:
            for n in sorted(os.listdir(base)):
                add_r(os.path.join(base, n), why, 2)
        except OSError:
            pass
    for n in ("game_prefix", "prefix"):
        add_p(os.path.join(aagl, n), "An Anime Game Launcher", 1)
    runners.sort(key=lambda x: x[0])
    prefixes.sort(key=lambda x: x[0])
    return [(r, w) for _, r, w in runners], [(p, w) for _, p, w in prefixes]


def runtime_needs_download(lx, data_dir):
    """(runner download needed, new prefix needed) for the default shared runtime of a cfg."""
    lx = lx or {}
    if not lx.get("runner_url"):
        return False, False
    key = runner_key(lx)
    runner = contained(os.path.join(data_dir, "runners", key), lx["runner_dir"], "runner_dir")
    return (not os.access(os.path.join(runner, "bin", "wine"), os.X_OK),
            not is_prefix(os.path.join(data_dir, "prefixes", key)))
