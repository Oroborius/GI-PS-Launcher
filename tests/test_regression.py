"""Regression suite ported from genshin-patcher 2.1 (113 checks), adapted to the gipsl package.
Run: python3 -I tests/test_regression.py"""
import importlib.util, os, subprocess, sys, tempfile, time, shutil, contextlib, io

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
sys.path.insert(0, APP)
os.environ.setdefault("GIPSL_CONFIG_DIR", tempfile.mkdtemp(prefix="gipsl-cfg-"))
os.environ.setdefault("GIPSL_DATA_DIR", tempfile.mkdtemp(prefix="gipsl-data-"))
os.environ["GIPSL_RUNTIME_SEARCH_HOME"] = tempfile.mkdtemp(prefix="gipsl-home-")   # never the real ~
from gipsl import common, cfg, steps, server, patchstate as ps, runtime_linux as rtl, pack as pk

P = os.path.join(APP, "gi-ps-launcher.py")
FIX = os.path.join(HERE, "fixtures")
REVIEW = os.path.join(FIX, "review")
# the released genshin-patcher 2.0 (optional; used to show it refuses schema-2 cfgs cleanly)
V20 = os.environ.get("GIPSL_V20", "")
T = tempfile.mkdtemp(prefix="unit-")
ok = fail = 0


def check(name, cond):
    global ok, fail
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    ok, fail = ok + bool(cond), fail + (not cond)


def dies(fn, *a, **kw):
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            fn(*a, **kw)
    except SystemExit as e:
        return e.code not in (0, None)
    return False


# ---------- #3 archive listing check (fake listings)
E = lambda path, attrs="A", **k: dict({"Path": path, "Attributes": attrs, "Size": "1"}, **k)
safe = [E("GenshinImpact.exe"), E("GenshinImpact_Data", "D"), E("GenshinImpact_Data/a b/c.bin")]
check("#3 safe entries pass", common.archive_problems(safe, windows=False) == [])
for ent, why in [(E("/etc/passwd"), "absolute"), (E("C:/x"), "drive"), (E("C:x"), "drive-rel"),
                 (E("a/../../x"), ".."), (E(".."), ".. alone"), (E("a\\..\\x"), "backslash"),
                 (E("lnk", "A lrwxrwxrwx"), "unix symlink"), (E("lnk", "AL"), "win reparse"),
                 (E("x", "A", **{"Symbolic Link": "/etc"}), "symlink key"),
                 (E("x", "A", **{"Hard Link": "y"}), "hardlink key"),
                 (E("dev", "A crw-r--r--"), "char device")]:
    check(f"#3 rejects {why}: {ent['Path']!r}", len(common.archive_problems([ent], windows=False)) == 1)
check("#3 windows: backslash separators OK", common.archive_problems(
    [E("GenshinImpact_Data\\Plugins\\x.dll")], windows=True) == [])
check("#3 windows: ..\\ rejected", len(common.archive_problems([E("a\\..\\..\\x")], windows=True)) == 1)
check("#3 windows: C:\\ rejected", len(common.archive_problems([E("C:\\Windows\\x")], windows=True)) == 1)
check("#3 windows: ADS ':' rejected", len(common.archive_problems([E("a.txt:evil")], windows=True)) == 1)
check("#3 normal dir attrs not a link", not common.slt_is_link(E("d", "D drwxr-xr-x")))
check("#3 normal file unix attrs not a link", not common.slt_is_link(E("f", "A -rw-r--r--")))

# real reviewer archives: c1 (symlink lnk), c2 (lnk/evil), c3 (abs symlink)
for c in ("c1", "c3"):
    d = os.path.join(T, "x" + c)
    os.makedirs(d)
    check(f"#3 extract_archive refuses review/{c}.7z", dies(common.extract_archive, f"{REVIEW}/{c}.7z", d))
    check(f"#3 review/{c}.7z: nothing extracted", os.listdir(d) == [])
d = os.path.join(T, "xc2")
os.makedirs(d)
os.symlink(os.path.join(T, "outside"), os.path.join(d, "lnk"))
os.makedirs(os.path.join(T, "outside"))
check("#3 c2.7z through an existing symlinked dir refused", dies(common.extract_archive, f"{REVIEW}/c2.7z", d))
check("#3 c2.7z: nothing written outside", os.listdir(os.path.join(T, "outside")) == [])

# ---------- #5 Windows listing normalisation
SLT = """7-Zip
--
Path = x.7z
Type = 7z

----------
Path = GenshinImpact_Data\\Plugins\\Astrolabe.dll
Size = 10
Attributes = A
CRC = 0000000A

Path = GenshinImpact_Data\\Plugins
Size = 0
Attributes = D

"""
w = common.slt_listing(SLT, windows=True)
check("#5 windows listing uses '/'", w == {"GenshinImpact_Data/Plugins/Astrolabe.dll": 10,
                                           "GenshinImpact_Data/Plugins": "D"})
check("#5 crc listing", common.slt_listing(SLT, windows=True, crc=True)
      ["GenshinImpact_Data/Plugins/Astrolabe.dll"] == (10, 10))
check("#5 linux listing keeps backslash verbatim",
      "GenshinImpact_Data\\Plugins\\Astrolabe.dll" in common.slt_listing(SLT, windows=False))
items = [["GenshinImpact_Data/Plugins/Astrolabe.dll", 10], ["GenshinImpact_Data/Plugins", "D"]]
check("#5 windows listing == pack plan", w == {r: s for r, s in items})

# ---------- #6 LD_PRELOAD path + rebuild
tools = os.path.join(T, "my tools:x")
os.makedirs(os.path.join(tools, "bin"))
csrc = os.path.join(tools, "bin", "hostredirect.c")
with open(csrc, "w") as fh:
    fh.write("int hostredirect_v1(void){return 1;}\n")
so = rtl.ensure_shim(tools)
check("#6 shim built", os.path.isfile(so))
m1 = os.path.getmtime(so)
time.sleep(1.1)
check("#6 not rebuilt when up to date", rtl.ensure_shim(tools) == so and os.path.getmtime(so) == m1)
with open(csrc, "w") as fh:
    fh.write("int hostredirect_v2(void){return 2;}\n")
os.utime(csrc, (time.time() + 5, time.time() + 5))
rtl.ensure_shim(tools)
nm = subprocess.run(["nm", "-D", so], capture_output=True, text=True).stdout
check("#6 rebuilt when .c is newer", "hostredirect_v2" in nm)
os.environ["XDG_RUNTIME_DIR"] = os.path.join(T, "xdg")
os.makedirs(os.environ["XDG_RUNTIME_DIR"], mode=0o700)
pp = rtl.preload_path(so)
check("#6 unsafe path copied", pp != so and not rtl.PRELOAD_UNSAFE.search(pp)
      and pp.startswith(os.environ["XDG_RUNTIME_DIR"]) and common.sha256_file(pp) == common.sha256_file(so))
check("#6 copy named by content hash", common.sha256_file(so)[:16] in os.path.basename(pp))
safe_so = os.path.join(T, "plain.so")
shutil.copy(so, safe_so)
check("#6 safe path unchanged", rtl.preload_path(safe_so) == safe_so)
os.environ["XDG_RUNTIME_DIR"] = os.path.join(T, "bad xdg")
pp2 = rtl.preload_path(so)
check("#6 unsafe XDG dir skipped -> tmp fallback", not rtl.PRELOAD_UNSAFE.search(pp2))
# the preload really loads (ld.so would split the original path)
r = subprocess.run(["/bin/true"], env=dict(os.environ, LD_PRELOAD=pp, LD_DEBUG="files"),
                   capture_output=True, text=True)
check("#6 ld.so loads the copied shim", os.path.basename(pp) in r.stderr)

# ---------- #7 artifact required
REPO_CFG = os.path.join(FIX, "repo-patcher.cfg")
txt = open(REPO_CFG).read()
noart = os.path.join(T, "noart.cfg")
with open(noart, "w") as fh:
    fh.write("\n".join(l for l in txt.splitlines() if not l.startswith("artifact")))
check("#7 cfg with artifact loads", not dies(cfg.load_patch_cfg, REPO_CFG))
check("#7 [server] without artifact refused at load", dies(cfg.load_patch_cfg, noart))

generic = txt.replace("[server]", "[server]\nrun = cargo run\nstop = cleanup")
generic = generic.split("config_set =", 1)[0] + "[patch:windows]" + generic.split("[patch:windows]", 1)[1]
generic = generic.replace("java = 25", "java = unused").replace(
    "artifact = LunaGC-7.0.jar", "artifact = unused")
gs = cfg.load_patch_cfg(REPO_CFG, text=generic)["server"]
check("generic cfg ignores Java-only artifact and Java version and defaults MongoDB off",
      gs["run"] == ["cargo run"] and gs["stop"] == ["cleanup"]
      and gs["java"] is None and gs["artifact"] is None and gs["mongo_port"] is None)
check("generic cfg accepts an explicit MongoDB port",
      cfg.load_patch_cfg(REPO_CFG, text=generic.replace(
          "[server]", "[server]\nmongo_port = 28017"))["server"]["mongo_port"] == 28017)
check("generic cfg rejects blank run and Java-only config_set",
      dies(cfg.load_patch_cfg, REPO_CFG, text=generic.replace("run = cargo run", "run ="))
      and dies(cfg.load_patch_cfg, REPO_CFG, text=txt.replace("[server]", "[server]\nrun = cargo run")))
check("cfg rejects stop without run",
      dies(cfg.load_patch_cfg, REPO_CFG, text=txt.replace("[server]", "[server]\nstop = cleanup")))

# ---------- #8 default install dir + prefix marker
home = os.path.realpath(os.path.expanduser("~"))
check("#8 ~/7.0.0 -> ~/7.0.0-launcher", common.default_install_dir(os.path.join(home, "7.0.0"))
      == os.path.join(home, "7.0.0-launcher"))
check("#8 /7.0.0 -> /7.0.0-launcher", common.default_install_dir("/7.0.0") == "/7.0.0-launcher")
check("#8 /home/Genshin -> /home/Genshin-launcher",
      common.default_install_dir(os.path.join(os.path.dirname(home), "Genshin")) ==
      os.path.join(os.path.dirname(home), "Genshin-launcher"))
check("#8 ./Genshin/7.0.0 -> ./Genshin", common.default_install_dir(os.path.join(T, "Genshin", "7.0.0"))
      == os.path.join(os.path.realpath(T), "Genshin"))
RUN = os.path.join(FIX, "fakes", "runner-src", "fakeproton", "files")
pfx = os.path.join(T, "pfx")
os.makedirs(pfx)
open(os.path.join(pfx, "precious"), "w").close()
check("#8 own=True, non-empty dir without marker: refused",
      dies(rtl.setup_prefix, RUN, pfx, {}, os.path.join(T, "dl"), True))
check("#8 ... and untouched", os.path.exists(os.path.join(pfx, "precious")))
open(os.path.join(pfx, rtl.PREFIX_MARKER), "w").close()
rtl.setup_prefix(RUN, pfx, {}, os.path.join(T, "dl"), True)
check("#8 marker present: incomplete prefix rebuilt", not os.path.exists(os.path.join(pfx, "precious"))
      and os.path.isfile(os.path.join(pfx, "system.reg")) and os.path.isfile(os.path.join(pfx, rtl.PREFIX_MARKER)))
pfx2 = os.path.join(T, "pfx2")
rtl.setup_prefix(RUN, pfx2, {}, os.path.join(T, "dl"), True)
check("#8 new prefix gets the marker", os.path.isfile(os.path.join(pfx2, rtl.PREFIX_MARKER)))
pfx3 = os.path.join(T, "pfx3")
os.makedirs(pfx3); open(os.path.join(pfx3, "x"), "w").close(); open(os.path.join(pfx3, rtl.PREFIX_MARKER), "w").close()
check("#8 own=False never wiped even with marker", dies(rtl.setup_prefix, RUN, pfx3, {}, os.path.join(T, "dl"), False))

# ---------- #9 .orig backups
g = os.path.join(T, "g")
os.makedirs(g)
dst = os.path.join(g, "Astrolabe.dll")
def put(p, b):
    with open(p, "wb") as fh: fh.write(b)
def get(p):
    with open(p, "rb") as fh: return fh.read()
put(dst, b"clean-7.0")
ps.backup_original(dst, "7.0.0")
check("#9 first backup", get(dst + ".orig") == b"clean-7.0")
put(dst, b"PATCH " + common.PATCH_MARKER)
ps.backup_original(dst, "7.0.0")
check("#9 patched file never becomes .orig", get(dst + ".orig") == b"clean-7.0")
os.remove(dst + ".orig")
ps.backup_original(dst, "7.0.0")
check("#9 no .orig created from a patched file", not os.path.exists(dst + ".orig"))
put(dst + ".orig", b"clean-6.9")
put(dst, b"clean-7.0")                                 # game updated, still unpatched
ps.backup_original(dst, "7.0.0", "6.9.0")
check("#9 differing .orig rotated to .orig.<prev version>",
      get(dst + ".orig.6.9.0") == b"clean-6.9" and get(dst + ".orig") == b"clean-7.0")
put(dst, b"clean-7.0b")
ps.backup_original(dst, "7.0.0", "7.0.0")
rot = [f for f in os.listdir(g) if f.startswith("Astrolabe.dll.orig.") and f != "Astrolabe.dll.orig.6.9.0"]
check("#9 same version -> timestamp rotation", len(rot) == 1 and get(os.path.join(g, rot[0])) == b"clean-7.0"
      and get(dst + ".orig") == b"clean-7.0b")
n_before = len(os.listdir(g))
ps.backup_original(dst, "7.0.0")
check("#9 identical .orig: nothing rotated", len(os.listdir(g)) == n_before)

# ---------- #10 Windows quoting in fill()
vals = {"repo": r"C:\Users\me\My Repo", "server": "D:\\", "stage": r"C:\s", "game": r"C:\g",
        "install": r"C:\i", "tools": r"C:\t"}
f = steps.fill("gradlew -p {repo} {server} {stage}", vals, "windows")
check("#10 always double-quoted (3.2: gradle steps get --no-daemon; 3.2.2: --console=plain)",
      f == r'gradlew -p "C:\Users\me\My Repo" "D:\\" "C:\s" --no-daemon --console=plain')
for bad in ("%PATH%", "a^b", "a&b", "a|b", "a<b", "a>b", 'a"b'):
    check(f"#10 refuses {bad!r}", dies(steps.fill, "x {repo}", dict(vals, repo="C:\\" + bad), "windows"))
check("#10 python3 -> quoted interpreter", steps.fill("python3 x.py", vals, "windows").startswith('"'))
check("#10 linux unchanged (shlex)", steps.fill("x {repo}", dict(vals, repo="/a b"), "linux") == "x '/a b'")

# ---------- #11 stale pidfile
# "listen" must be a closed port: without process introspection server_pid_ok falls back to
# "is the dispatch port up?", and a real server may be listening on 8088 on a dev machine.
import socket
_s = socket.socket(); _s.bind(("127.0.0.1", 0)); DEAD = f"127.0.0.1:{_s.getsockname()[1]}"; _s.close()
sl = subprocess.Popen(["sleep", "300"])
pidf = os.path.join(T, "run-server.pid")
with open(pidf, "w") as fh:
    fh.write(f"{sl.pid}\n")
check("#11 foreign live pid (no token) not accepted", not server.server_pid_ok(sl.pid, None, DEAD))
start, _ = server.proc_identity(sl.pid)
check("#11 foreign pid with matching start token still refused (cmdline)",
      not server.server_pid_ok(sl.pid, start, DEAD))
logs = os.path.join(T, "logs"); os.makedirs(logs); shutil.copy(pidf, os.path.join(logs, "run-server.pid"))
with contextlib.redirect_stdout(io.StringIO()):
    server.stop_server(logs, os.path.join(logs, "run-server.pid"), DEAD, 300)
check("#11 stop_server leaves the foreign process alive", sl.poll() is None)
check("#11 stale pidfile removed", not os.path.exists(os.path.join(logs, "run-server.pid")))
me_start, me_cmd = server.proc_identity(os.getpid())
if server.proc_is_ours():
    check("#11 proc_identity reads start/cmdline", me_start and "test_regression.py" in me_cmd)
else:   # own PID namespace over the host's /proc (sandbox): /proc/<our pid> is someone else
    check("#11 proc_identity refuses a foreign /proc", (me_start, me_cmd) == (None, None))
check("#11 start token mismatch refused", not server.server_pid_ok(os.getpid(), "1", "127.0.0.1:1"))
sl.kill(); sl.wait()

# ---------- minor
ro = os.path.join(T, "ro"); os.makedirs(os.path.join(ro, "d"))
put(os.path.join(ro, "d", "f"), b"x"); os.chmod(os.path.join(ro, "d", "f"), 0o444); os.chmod(os.path.join(ro, "d"), 0o555)
common.rmtree(ro)
check("minor: rmtree with read-only dir/file", not os.path.exists(ro))
check("minor: GCM_INTERACTIVE=never", steps.git_env().get("GCM_INTERACTIVE") == "never")
reg = os.path.join(T, "hp"); os.makedirs(reg)
put(os.path.join(reg, "system.reg"), b'WINE\n[A]\n"a"=1\n[System\\\\HoYoProtect]\n"x"=1\n[B]\n')
rtl.strip_hoyoprotect(reg)
check("minor: system.reg stripped atomically", get(os.path.join(reg, "system.reg")) == b'WINE\n[A]\n"a"=1\n[B]\n'
      and not os.path.exists(os.path.join(reg, "system.reg.tmp")))

# ---------- 2.1: pack --level / repack
import random, socket, hashlib
gp20 = None
if os.path.isfile(V20):
    sp20 = importlib.util.spec_from_file_location("gp20", V20)
    gp20 = importlib.util.module_from_spec(sp20); sp20.loader.exec_module(gp20)
RP = os.path.join(T, "rp")
SRC = os.path.join(RP, "src", "7.0.0")
rnd = random.Random(7)


def wtext(p, n, seed):
    words = ["paimon", "teyvat", "mondstadt", "liyue", "inazuma", "sumeru", "fontaine", "natlan",
             "primogem", "resin", "artifact", "constellation", "elemental", "burst", "skill"]
    r = random.Random(seed)
    s = []
    while sum(map(len, s)) < n:
        s.append(" ".join(r.choice(words) for _ in range(12)) + f" {r.randint(0, 999)}\n")
    put(p, "".join(s).encode()[:n])


def wrand(p, n):
    put(p, rnd.randbytes(n))


def mk(p):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    return p


wrand(mk(os.path.join(SRC, "GenshinImpact.exe")), 50_000)
for i in range(6):
    wtext(mk(os.path.join(SRC, "GenshinImpact_Data", "a_text", f"t{i}.txt")), 300_000, i)
wtext(mk(os.path.join(SRC, "GenshinImpact_Data", "a_text", "ünï cödé.txt")), 20_000, 99)
for i in range(4):
    wrand(mk(os.path.join(SRC, "GenshinImpact_Data", "b_rand", f"r{i}.bin")), 400_000)
os.makedirs(os.path.join(SRC, "GenshinImpact_Data", "empty"))
put(mk(os.path.join(SRC, "GenshinImpact_Data", "zero.dat")), b"")
AUD = os.path.join(SRC, "GenshinImpact_Data", "StreamingAssets", "AudioAssets", "English(US)")
wtext(mk(os.path.join(AUD, "v1.txt")), 600_000, 50)
wrand(mk(os.path.join(AUD, "v2.bin")), 300_000)


def write_pkg_versions(root):
    """v3: real-format pkg_version lists (JSON lines) so download + verify run end to end."""
    import json as _j
    game, audio = [], []
    for r, _, fs in os.walk(root):
        for f in fs:
            rel = os.path.relpath(os.path.join(r, f), root).replace(os.sep, "/")
            if rel.endswith("pkg_version"):
                continue
            b = get(os.path.join(r, f))
            ent = _j.dumps({"remoteName": rel, "md5": hashlib.md5(b).hexdigest(), "hash": "0",
                            "fileSize": len(b)})
            (audio if "/AudioAssets/English(US)/" in rel else game).append(ent)
    put(os.path.join(root, "pkg_version"), ("\n".join(sorted(game)) + "\n").encode())
    put(os.path.join(root, "Audio_English(US)_pkg_version"), ("\n".join(sorted(audio)) + "\n").encode())


import hashlib
write_pkg_versions(SRC)


def tree(root, skip=("config.ini",)):
    out = {}
    for r, ds, fs in os.walk(root):
        for d in ds:
            full = os.path.join(r, d)
            if not os.listdir(full):
                out[os.path.relpath(full, root)] = "D"
        for f in fs:
            rel = os.path.relpath(os.path.join(r, f), root)
            if rel not in skip:
                out[rel] = hashlib.sha256(get(os.path.join(r, f))).hexdigest()
    return out


SRC_TREE = tree(SRC)


def cli(*args, mod=P, stdin=None, env=None):
    r = subprocess.run([sys.executable, "-I", mod, *args], capture_output=True, text=True,
                       stdin=stdin, env=env)
    return r.returncode, r.stdout + r.stderr


def index_of(out, s):
    return [l.split() for l in get(os.path.join(out, s, "INDEX")).decode().splitlines()]


def methods(arc):
    return pk.chunk_methods(common.slt_entries(common.list_archive(arc)))


def consistent(out):
    """Every INDEX entry matches its file; sha256sum -c SHA256SUMS passes."""
    good = True
    for s in ("game", "audio-English"):
        for n, sz, h in index_of(out, s):
            f = os.path.join(out, s, n)
            good &= os.path.getsize(f) == int(sz) and common.sha256_file(f) == h
    r = subprocess.run(["sha256sum", "-c", "--quiet", "SHA256SUMS"], cwd=out, capture_output=True)
    return good and r.returncode == 0


def quiet(fn, *a, **k):
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            return fn(*a, **k), buf.getvalue()
    except (Exception, SystemExit) as e:
        return e, buf.getvalue()


M0 = os.path.join(RP, "m0", "7.0.0")
rc, o = cli("pack", SRC, M0, "--chunk", "1M", "--level", "0", "--min-free", "0")
check("2.1 pack --level 0 ok", rc == 0)
G0 = index_of(M0, "game")
A0 = index_of(M0, "audio-English")
check("2.1 level 0: several game chunks", len(G0) >= 4)
check("2.1 level 0: chunks stored (Copy)", all(methods(os.path.join(M0, "game", n)) in ("stored", "empty")
                                               for n, _, _ in G0))
check("2.1 level 0 recorded in .plan META", json_level(M0) == 0 if (json_level := lambda o: __import__("json").load(
    open(os.path.join(o, ".plan", "META.json"))).get("level")) else False)
# repack refuses while .plan exists
rc, o = cli("repack", M0, "--min-free", "0")
check("2.1 repack refused while .plan exists", rc != 0 and ".plan" in o)
shutil.rmtree(os.path.join(M0, ".plan"))
ORIG = {n: (int(sz), h) for n, sz, h in G0 + A0}

# --- fake 7z failure on chunk 2 (game c002)
real_run = subprocess.run
c2 = G0[1][0]


def fail_c002(cmd, *a, **k):
    if isinstance(cmd, list) and len(cmd) > 1 and cmd[1] == "a" and any(str(x).endswith(c2 + ".tmp") for x in cmd):
        return subprocess.CompletedProcess(cmd, 2)
    return real_run(cmd, *a, **k)


pk.subprocess.run = fail_c002
try:
    res, o = quiet(pk.repack, M0, None, 9, 0, None, False)
finally:
    pk.subprocess.run = real_run
check("2.1 repack stops on fake 7z a failure (chunk 2)", isinstance(res, pk.PackError) and "7z a failed" in str(res))
check("2.1 failed chunk 2 intact (sha == original)", common.sha256_file(os.path.join(M0, "game", c2)) == ORIG[c2][1])
check("2.1 no .tmp / work left", not os.path.exists(os.path.join(M0, "game", c2 + ".tmp"))
      and not os.path.exists(os.path.join(M0, ".repack", "work")))
check("2.1 chunk 1 already recompressed", os.path.getsize(os.path.join(M0, "game", G0[0][0])) < ORIG[G0[0][0]][0])
check("2.1 mirror consistent mid-repack (INDEX + sha256sum -c)", consistent(M0))
check("3.0 mid-repack cfg readable (schema 2, pkg_version_md5 kept)",
      isinstance(quiet(cfg.parse_asset_cfg, get(os.path.join(M0, "gameassets.cfg")).decode(), "x")[0], dict)
      and cfg.parse_asset_cfg(get(os.path.join(M0, "gameassets.cfg")).decode(), "x")["pkg_version_md5"]
      == hashlib.md5(get(os.path.join(SRC, "pkg_version"))).hexdigest())

# --- listing mismatch simulation refuses replacement
real_list = pk.pack_archive_listing


def bad_listing(arc, crc=False):
    got = real_list(arc, crc)
    if arc.endswith(".tmp"):
        k = sorted(x for x in got if got[x] != "D" and got[x][0] != "D")[0]
        got[k] = (got[k][0], (got[k][1] or 0) ^ 1)
    return got


pk.pack_archive_listing = bad_listing
try:
    res, o = quiet(pk.repack, M0, None, 9, 0, None, False)
finally:
    pk.pack_archive_listing = real_list
check("2.1 listing mismatch refuses replacement", isinstance(res, pk.PackError) and "differs" in str(res))
check("2.1 after mismatch chunk 2 intact, no .tmp", common.sha256_file(os.path.join(M0, "game", c2)) == ORIG[c2][1]
      and not os.path.exists(os.path.join(M0, "game", c2 + ".tmp")))

# --- rerun completes (with a different --level: the recorded one is kept)
rc, o = cli("repack", M0, "--level", "5", "--min-free", "0", "--threads", "2")
check("2.1 rerun completes", rc == 0)
check("2.1 resume keeps the recorded level and says so", "keeping it" in o and "--level 5 ignored" in o)
check("2.1 .repack removed", not os.path.exists(os.path.join(M0, ".repack")))
G9 = index_of(M0, "game"); A9 = index_of(M0, "audio-English")
check("2.1 chunk names unchanged", [x[0] for x in G9 + A9] == [x[0] for x in G0 + A0])
NEW = {n: int(sz) for n, sz, _ in G9 + A9}
text_chunks = [n for n in NEW if any(r.startswith("GenshinImpact_Data/a_text/") or r.endswith("v1.txt")
               for r in pk.pack_archive_listing(os.path.join(M0, "game" if "-game." in n else "audio-English", n)))]
check("2.1 compressible chunks shrank > 50%", text_chunks and all(NEW[n] < ORIG[n][0] / 2 for n in text_chunks))
check("2.1 no chunk grew by more than 1%", all(NEW[n] <= ORIG[n][0] * 1.01 + 4096 for n in NEW))
check("2.1 all chunks compressed now", all(methods(os.path.join(M0, "game" if "-game." in n else "audio-English", n))
                                           in ("compressed", "empty") for n in NEW))
check("2.1 INDEX/SHA256SUMS correct, sha256sum -c ok", consistent(M0))
cfgb = get(os.path.join(M0, "gameassets.cfg"))
rc, o = cli("pack", "--cfg-only", M0)
check("2.1 --cfg-only == regenerated cfg", rc == 0 and get(os.path.join(M0, "gameassets.cfg")) == cfgb)
p30 = quiet(cfg.parse_asset_cfg, cfgb.decode(), "x")[0]
from gipsl import contenthash as _ch
_src_hash = _ch.compute_full(SRC)
check("3.2 cfg is schema 3: pkg_version_md5, the content hash of SRC (kept through repack and "
      "--cfg-only), right set sizes", isinstance(p30, dict)
      and p30["schema"] == 3 and p30["pkg_version_md5"]
      and p30["content_hash"] == _src_hash["content_hash"] and p30["modified"] is False
      and p30["audio_hash"] == _src_hash["audio"] and p30["content_files"] == _src_hash["content_files"]
      and [s["size"] for s in p30["sets"]] == [sum(NEW[n] for n, _, _ in G9), sum(NEW[n] for n, _, _ in A9)])
if gp20 is not None:
    r20, o20 = quiet(gp20.parse_asset_cfg, cfgb.decode(), "x")
    check("3.0 released v2.0 refuses the schema-2 cfg cleanly (asks to update)",
          isinstance(r20, SystemExit) and "update the patcher" in o20)
rc, o = cli("repack", M0, "--min-free", "0")
check("2.1 second repack is a no-op", rc == 0 and "already compressed" in o and index_of(M0, "game") == G9)
check("2.1 no-op left .repack removed and cfg unchanged", not os.path.exists(os.path.join(M0, ".repack"))
      and get(os.path.join(M0, "gameassets.cfg")) == cfgb)

# --- download of the repacked mirror over http (new and released v2.0 patcher)
s_ = socket.socket(); s_.bind(("127.0.0.1", 0)); port = s_.getsockname()[1]; s_.close()
http = subprocess.Popen([sys.executable, "-I", "-m", "http.server", str(port), "--bind", "127.0.0.1",
                         "--directory", os.path.dirname(M0)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close(); break
        except OSError:
            time.sleep(0.1)
    dl = os.path.join(RP, "dl-3.0")
    rc, o = cli("download", dl, "--url", f"http://127.0.0.1:{port}/7.0.0/", "-a", "English",
                stdin=subprocess.DEVNULL)
    check("3.1.1 mirror download without --yes on a non-terminal: size + free space shown, "
          "aborted, nothing fetched",
          rc != 0 and "Continue? [y/N] -> no" in o and "free space:" in o and "size:" in o
          and "pass --yes" in o and not os.path.exists(os.path.join(dl, ".gi-dl-7.0.0"))
          and not os.path.exists(os.path.join(dl, "7.0.0")))
    from gipsl.sources import mirror as _mirror
    _du = shutil.disk_usage
    shutil.disk_usage = lambda p_: shutil._ntuple_diskusage(10 ** 9, 10 ** 9 - 1000, 1000)
    try:
        r_, o_ = quiet(_mirror.download_custom, f"http://127.0.0.1:{port}/7.0.0/", None, "English",
                       os.path.join(RP, "dl-full"), yes=True)
    finally:
        shutil.disk_usage = _du
    check("3.1.1 mirror download refused up front when the disk is too small (even with --yes), "
          "--force offered, nothing fetched",
          isinstance(r_, common.LauncherError) and "not enough free space" in str(r_)
          and "--force" in str(r_) and "free space:" in str(r_)
          and not os.path.exists(os.path.join(RP, "dl-full")))
    rc, o = cli("download", dl, "--url", f"http://127.0.0.1:{port}/7.0.0/", "-a", "English", "--yes")
    check("3.0 download of repacked mirror == original tree (pkg_version md5 + verify OK)",
          rc == 0 and tree(os.path.join(dl, "7.0.0")) == SRC_TREE and "pkg_version md5 OK" in o
          and "0 missing, 0 bad" in o)
    dl = os.path.join(RP, "dl-root")
    rc, o = cli("download", dl, "--url", f"http://127.0.0.1:{port}/", "-v", "7.0.0", "-a", "English",
                "-y")
    check("3.0 download through the mirror ROOT (gameassets-index.cfg) == original tree",
          rc == 0 and tree(os.path.join(dl, "7.0.0")) == SRC_TREE)
    if gp20 is not None:
        rc, o = cli("download", os.path.join(RP, "dl-v20"), "--url",
                    f"http://127.0.0.1:{port}/7.0.0/", "-a", "English", mod=V20)
        check("3.0 v2.0 patcher refuses the schema-2 mirror cleanly", rc != 0 and "update the patcher" in o)
finally:
    http.terminate(); http.wait(10)
check("2.1 http.server stopped by PID", http.poll() is not None)

# --- pack --level 9 fresh
M9 = os.path.join(RP, "m9", "7.0.0")
rc, o = cli("pack", SRC, M9, "--chunk", "1M", "--min-free", "0")
check("2.1 pack (default --level 9) ok", rc == 0 and "level=9" in o)
P9 = index_of(M9, "game") + index_of(M9, "audio-English")
check("2.1 pack level 9: chunks compressed", all(methods(os.path.join(M9, "game" if "-game." in n else "audio-English", n))
                                                 in ("compressed", "empty") for n, _, _ in P9))
check("2.1 pack level 9 smaller than level 0", sum(int(s) for _, s, _ in P9) < sum(v[0] for v in ORIG.values()) * 0.8)
check("2.1 pack level 9 sha256sum -c ok", consistent(M9))
check("2.1 pack level 9 recorded in .plan META", __import__("json").load(open(os.path.join(M9, ".plan", "META.json")))["level"] == 9)

# --- resuming a 2.0 plan (no level key) with --level 9 keeps level 0
ML = os.path.join(RP, "mleg", "7.0.0")
rc, o = cli("pack", SRC, ML, "--chunk", "1M", "--level", "0", "--min-free", "0")
mf = os.path.join(ML, ".plan", "META.json")
meta = __import__("json").load(open(mf)); del meta["level"]; __import__("json").dump(meta, open(mf, "w"))
lg = index_of(ML, "game")[1][0]
os.remove(os.path.join(ML, "game", lg)); os.remove(os.path.join(ML, ".plan", "game", "c002.done"))
rc, o = cli("pack", SRC, ML, "--chunk", "1M", "--level", "9", "--min-free", "0")
check("2.1 legacy plan resumed with --level 9 keeps 0 and says so", rc == 0 and "--level 9 ignored" in o and "level=0" in o)
check("2.1 legacy plan: re-made chunk is stored", methods(os.path.join(ML, "game", lg)) == "stored")
check("2.1 legacy plan mirror consistent", consistent(ML))

# --- crash after os.replace, before the done marker: rerun promotes the pending marker
MC = os.path.join(RP, "mc", "7.0.0")
rc, o = cli("pack", SRC, MC, "--chunk", "1M", "--level", "0", "--min-free", "0")
shutil.rmtree(os.path.join(MC, ".plan"))
real_wm = pk._write_marker


def crash_done(p, text):
    if p.endswith(".done") and os.sep + ".repack" + os.sep in p:
        raise OSError("simulated crash before the done marker")
    return real_wm(p, text)


pk._write_marker = crash_done
try:
    res, o = quiet(pk.repack, MC, None, 9, 0, None, False)
finally:
    pk._write_marker = real_wm
c1 = index_of(MC, "game")[0]
check("2.1 crash after replace: chunk replaced, INDEX still old", isinstance(res, OSError)
      and os.path.getsize(os.path.join(MC, "game", c1[0])) != int(c1[1]))
res, o = quiet(pk.repack, MC, None, 9, 0, None, False)
check("2.1 rerun promotes the pending marker and completes", res is None and "replaced in an earlier run" in o
      and consistent(MC) and not os.path.exists(os.path.join(MC, ".repack")))

# --- unit: chunk_methods
check("2.1 chunk_methods mixed", pk.chunk_methods([{"Path": "a", "Method": "Copy", "Attributes": "A"},
                                                   {"Path": "b", "Method": "LZMA2:24", "Attributes": "A"}]) == "mixed")
check("2.1 chunk_methods BCJ2 counts as compressed", pk.chunk_methods(
    [{"Path": "a", "Method": "BCJ2 LZMA2:26 LZMA:20", "Attributes": "A"}]) == "compressed")
check("2.1 --level 10 rejected", cli("pack", "--cfg-only", M9, "--level", "10")[0] != 0)

shutil.rmtree(T, onexc=lambda f, p, e: None)
for _d in (os.environ.get("GIPSL_CONFIG_DIR"), os.environ.get("GIPSL_DATA_DIR"),
           os.environ.get("GIPSL_RUNTIME_SEARCH_HOME")):
    if _d and os.path.basename(_d).startswith(("gipsl-cfg-", "gipsl-data-", "gipsl-home-")):
        shutil.rmtree(_d, ignore_errors=True)
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
