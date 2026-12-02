"""3.2.2 server-build progress: git/git-lfs/gradle output parsing, stage weighting math, the CLI
status line, and a fake build (file:// repos + a fake gradlew printing `> Task` lines) driven to
100% — plus cancel. Local only (temp dirs, file:// repos); never real network or real gradle.
Run: python3 -I tests/test_buildprog.py"""
import io, os, shutil, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
T = tempfile.mkdtemp(prefix="gipsl-buildprog-")
os.environ["GIPSL_RUNTIME_SEARCH_HOME"] = os.path.join(T, "home")   # never the real ~
os.environ["GIPSL_CONFIG_DIR"] = os.path.join(T, "cfg")
os.environ["GIPSL_DATA_DIR"] = os.path.join(T, "data")
os.environ["GIPSL_NO_GM_SEED"] = "1"

from gipsl import common, steps as S, localservers as LS
from gipsl.common import BuildProgress, LauncherError, fmt_build
from gipsl.settings import Settings
from gipsl.controller import Job

ok = fail = 0


def check(name, cond):
    global ok, fail
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    ok, fail = ok + bool(cond), fail + (not cond)


# ================================================================= 1. git / git-lfs parsing
P = S.parse_git_progress
g = P("remote: Counting objects:  12% (246/2051)")
check("git: 'remote: Counting objects:  12% (246/2051)' (remote: prefix, two-space padding)",
      g and g["phase"] == "counting objects" and g["pct"] == 12 and (g["done"], g["total"]) == (246, 2051)
      and not g["final"])
g = P("remote: Compressing objects: 100% (1530/1530), done.")
check("git: 'Compressing objects: 100% (...), done.' -> final", g and g["pct"] == 100 and g["final"]
      and g["rest"] == "")
g = P("Receiving objects:  45% (923/2051), 12.30 MiB | 4.50 MiB/s")
check("git: 'Receiving objects:  45% (923/2051), 12.30 MiB | 4.50 MiB/s' -> 45 + size/speed",
      g and g["phase"] == "receiving objects" and g["pct"] == 45 and g["rest"] == "12.30 MiB | 4.50 MiB/s")
g = P("Receiving objects: 100% (2051/2051), 81.62 MiB | 10.20 MiB/s, done.")
check("git: receiving 100% ..., done. -> final, rest without 'done.'",
      g and g["final"] and g["rest"] == "81.62 MiB | 10.20 MiB/s")
g = P("Resolving deltas:  60% (300/500)")
check("git: 'Resolving deltas:  60% (300/500)'", g and g["phase"] == "resolving deltas" and g["pct"] == 60)
g = P("Updating files:  37% (1200/3243)")
check("git checkout --progress: 'Updating files:  37% (1200/3243)'", g and g["phase"] == "updating files"
      and g["pct"] == 37)
g = P("Downloading LFS objects:  37% (123/330), 1.2 GB | 5 MB/s")
check("git lfs: 'Downloading LFS objects:  37% (123/330), 1.2 GB | 5 MB/s'",
      g and g["phase"] == "downloading lfs objects" and g["pct"] == 37 and g["total"] == 330
      and g["rest"] == "1.2 GB | 5 MB/s")
g = P("Downloading LFS objects: 100% (330/330), 3.3 GB | 9.8 MB/s, done.")
check("git lfs: 100% ..., done. -> final", g and g["final"] and g["pct"] == 100)
check("git: non-progress lines -> None ('remote: Total ...', 'Enumerating objects: 2051, done.', "
      "'From file:///x')", P("remote: Total 2051 (delta 120), reused 0 (delta 0), pack-reused 0") is None
      and P("remote: Enumerating objects: 2051, done.") is None and P("From file:///x") is None)
_order = [("counting objects", 0), ("counting objects", 100), ("compressing objects", 100),
          ("receiving objects", 0), ("receiving objects", 50), ("receiving objects", 100),
          ("resolving deltas", 100), ("updating files", 100), ("downloading lfs objects", 0),
          ("downloading lfs objects", 100)]
_fr = [S.git_stage_frac(p, x) for p, x in _order]
check("git phases map to increasing fractions of the fetch stage (receiving dominates, LFS last, "
      "< 1 until the stage ends)", _fr == sorted(_fr) and _fr[-1] < 1.0
      and S.git_stage_frac("receiving objects", 100) - S.git_stage_frac("receiving objects", 0) > 0.5)

# ================================================================= 2. gradle parsing
G = S.parse_gradle_line
check("gradle: '> Task :compileJava'", G("> Task :compileJava") == ("task", ":compileJava", ""))
check("gradle: '> Task :processResources NO-SOURCE' / ':lunagc:jar UP-TO-DATE' / FROM-CACHE",
      G("> Task :processResources NO-SOURCE") == ("task", ":processResources", "NO-SOURCE")
      and G("> Task :lunagc:jar UP-TO-DATE") == ("task", ":lunagc:jar", "UP-TO-DATE")
      and G("> Task :compileJava FROM-CACHE") == ("task", ":compileJava", "FROM-CACHE"))
check("gradle: a \\r-redrawn line keeps its last segment", G("50%\r> Task :jar") == ("task", ":jar", ""))
check("gradle: '> Configure project :' / wrapper 'Downloading https://services.gradle.org/...' / "
      "'BUILD SUCCESSFUL in 1m 3s'", G("> Configure project :") == ("configure", ":")
      and G("Downloading https://services.gradle.org/distributions/gradle-8.10.2-bin.zip")
      == ("download", "https://services.gradle.org/distributions/gradle-8.10.2-bin.zip")
      and G("BUILD SUCCESSFUL in 1m 3s") == ("result", "BUILD SUCCESSFUL in 1m 3s"))
check("gradle: other output -> None", G("Note: Some input files use unchecked or unsafe operations.") is None
      and G("warning: [removal] Integer(int) in Integer has been deprecated") is None and G("") is None)

# ================================================================= 3. stage weighting math
clock = [100.0]
now = lambda: clock[0]
ems = []
bp = BuildProgress([("server", None), ("gradle", None), ("finish", None)], emit=ems.append, now=now)
check("weights: defaults renormalized over the stages present (15/40/5 -> 25%/66.7%/8.3%)",
      [round(w, 4) for w in bp.weights] == [0.25, 0.6667, 0.0833] and abs(sum(bp.weights) - 1) < 1e-9)
check("stage names: defaults per key", [n for _, n in bp.stages] == ["fetch server repo", "gradle build",
                                                                     "finish (artifact check, config)"])
with bp:
    check("entered: 0%, emitted at once", ems and ems[-1]["pct"] == 0.0)
    bp.start("server", "x")
    check("start(server): forced emit, step 1/3", ems[-1]["step"] == 1 and ems[-1]["steps"] == 3
          and ems[-1]["name"] == "fetch server repo" and ems[-1]["kind"] == "build")
    n0 = len(ems)
    bp.set(0.5, "Receiving objects:  50%")
    check("set() inside the 0.25 s interval: no emit (throttled)", len(ems) == n0)
    clock[0] += 0.3
    bp.set(0.5)
    check("... after the interval: emitted; 50% of a 25% stage = 12.5%", len(ems) == n0 + 1
          and abs(ems[-1]["pct"] - 12.5) < 1e-6 and ems[-1]["detail"] == "Receiving objects:  50%")
    bp.set(0.2)
    check("a stage's fraction never decreases", bp.frac == 0.5)
    common.progress(5, 10, "verify x")
    check("progress() during a build only updates the detail (no raw job progress)",
          bp.detail == "verify x 50%")
    clock[0] += 10
    bp.start("gradle")
    check("start(gradle): 25%, ETA from elapsed (10.3 s at 25% -> ~30.9 s)", abs(ems[-1]["pct"] - 25) < 1e-6
          and abs(ems[-1]["eta"] - 10.3 * 3) < 0.01 and ems[-1]["step"] == 2)
    bp.expected_tasks = 4
    clock[0] += 1
    bp.task(":compileJava")
    clock[0] += 1
    bp.task(":jar", "UP-TO-DATE")
    check("gradle: 2 of ~4 tasks = half the gradle stage (58.3%), detail names the task",
          abs(ems[-1]["pct"] - (25 + 66.6667 / 2)) < 0.01 and ems[-1]["detail"] == ":jar UP-TO-DATE (task 2/~4)"
          and ems[-1]["tasks"] == 2)
    for t in range(6):
        clock[0] += 1
        bp.task(f":t{t}")
    check("more tasks than expected: the stage stops at 97% (no 100% before the end); count grows",
          bp.frac == 0.97 and ems[-1]["detail"].endswith("(task 8/~8)") and ems[-1]["pct"] < 100)
    bp.start("server")
    check("start() of an earlier stage never moves back", bp.current() == "gradle")
    p_before = ems[-1]["pct"]
    bp.start("finish")
    clock[0] += 2
    bp.finish()
check("finish: exactly 100%, state done; the % never decreased",
      ems[-1]["pct"] == 100.0 and ems[-1]["state"] == "done"
      and [e["pct"] for e in ems] == sorted(e["pct"] for e in ems) and p_before < 100)
check("stage durations recorded per stage", set(bp.durations) == {"server", "gradle", "finish"}
      and abs(bp.durations["finish"] - 2) < 1e-6 and abs(bp.durations["server"] - 10.3) < 1e-6)
check("fmt_build: '100.0% · step 3/3: finish ... · 0:18 elapsed'",
      fmt_build(ems[-1]).startswith("100.0% · step 3/3: finish (artifact check, config) · 0:")
      and "ETA" not in fmt_build(ems[-1]))
bp2 = BuildProgress([("server", None), ("resources", None), ("finish", None)],
                    weights={"server": 1, "resources": 3, "finish": 0}, emit=ems.append, now=now)
check("weights: custom (the last build's durations), 0 -> tiny, renormalized",
      abs(bp2.weights[1] - 0.75) < 0.001 and bp2.weights[2] > 0)
ems.clear()
try:
    with bp2:
        bp2.start("resources")
        raise LauncherError("cancelled")
except LauncherError:
    pass
check("an exception inside: final emit says 'cancelled' at the step, never 100%",
      ems[-1]["state"] == "cancelled" and ems[-1]["step"] == 2 and ems[-1]["pct"] < 100
      and fmt_build(ems[-1]).startswith("cancelled · step 2/3"))
check("no tracker left active after the with-block", common.current_build() is None)

# ================================================================= 4. CLI status line
class TTY(io.StringIO):
    def isatty(self):
        return True


_so = sys.stdout
sys.stdout = TTY()
try:
    bp3 = BuildProgress([("server", None), ("finish", None)], interval=0)
    with bp3:
        bp3.start("server", "fetching")
        common.log("a log line")
        bp3.finish()
    out = sys.stdout.getvalue()
finally:
    sys.stdout = _so
check("CLI on a terminal: one updating line ('\\r\\x1b[K[gipsl] <pct>% · step k/N: ...')",
      "\r\x1b[K[gipsl] 0.0% · step 1/2: fetch server repo" in out and "100.0% · step 2/2" in out)
check("CLI: a log line clears the status line first and redraws it below; cleared at the end",
      "\r\x1b[K[gipsl] a log line\n[gipsl] " in out and out.endswith("\r\x1b[K")
      and common._status[0] is None)
sys.stdout = TTY()
try:
    common.status_line("[gipsl] 40.0% · step 2/5: fetch resources repo")
    _si, sys.stdin = sys.stdin, io.StringIO()          # no terminal: answered No, never blocks
    common.confirm("git-lfs is needed. Install?", False, "details")
    out = sys.stdout.getvalue()
finally:
    sys.stdout, sys.stdin = _so, _si
check("CLI: a terminal question during a build clears the status line before printing",
      "fetch resources repo\r\x1b[Kdetails\n" in out and common._status[0] is None)
_real_os = os.name
sys.stdout = TTY()
try:
    os.name = "nt"
    common.status_line("[gipsl] 12.0% · step 1/2")
    common.status_line("[gipsl] 13%")
    common.status_line(None)
finally:
    os.name = _real_os
    out = sys.stdout.getvalue()
    sys.stdout = _so
check("CLI on Windows: no ANSI escapes (blanks over the old line instead)", "\x1b" not in out
      and out == "\r\r[gipsl] 12.0% · step 1/2" + "\r" + " " * 24 + "\r[gipsl] 13%" + "\r" + " " * 11 + "\r")
_so = sys.stdout
sys.stdout = io.StringIO()                       # not a terminal: no \r line at all
try:
    with BuildProgress([("server", None)], interval=0) as bp4:
        bp4.start("server")
    out = sys.stdout.getvalue()
finally:
    sys.stdout = _so
check("CLI not on a terminal: no status line, the stage is a plain log line",
      "\r" not in out and "build step 1/1: fetch server repo" in out)

# ================================================================= 5. fake build end to end
GITROOT = os.path.join(T, "git")


def git(*a, cwd=None):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                   env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))


def make_repo(name, files, branch="main"):
    wd = os.path.join(GITROOT, name + "-wd")
    for rel, (text, mode) in files.items():
        p = os.path.join(wd, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(text)
        os.chmod(p, mode)
    git("init", "-q", "-b", branch, cwd=wd)
    git("add", "-A", cwd=wd)
    git("commit", "-q", "-m", "init", cwd=wd)
    bare = os.path.join(GITROOT, name + ".git")
    git("clone", "-q", "--bare", wd, bare)
    return "file://" + bare


TASKS = ["compileJava", "processResources NO-SOURCE", "classes", "shadowJar", "jar", "assemble",
         "compileTestJava NO-SOURCE", "testClasses UP-TO-DATE", "test SKIPPED", "check", "build",
         "copyJar"]
GRADLEW = """#!/bin/sh
[ "$1" = --stop ] && { echo "stopped"; exit 0; }
echo "$@" > gradlew-args.txt
echo $$ > gradlew.pid
echo "Downloading https://services.gradle.org/distributions/gradle-8.10.2-bin.zip"
echo "> Configure project :"
""" + "".join(f'echo "> Task :{t}"\nsleep "${{FAKE_GRADLE_SLEEP:-0.05}}"\n' for t in TASKS) + """
echo "BUILD SUCCESSFUL in 1s"
echo "12 actionable tasks: 9 executed, 3 up-to-date"
echo built > LunaGC-7.0.jar
"""
srv_url = make_repo("srv", {"gradlew": (GRADLEW, 0o755), "build.gradle": ("// fake\n", 0o644),
                            "patch/Astrolabe.dll": ("dll\n" * 2000, 0o644)}, branch="7.0")
res_url = make_repo("res", {f"ExcelBinOutput/{i}.json": (f"{{\"id\": {i}}}\n" * 50, 0o644)
                            for i in range(200)})
st = Settings()
SRV = {"repo": srv_url, "ref": "7.0", "resources_repo": res_url, "resources_ref": "main",
       "resources_dir": "resources", "java": None, "artifact": "LunaGC-7.0.jar",
       "build": ["echo applying patch one", "sh -c 'echo applying patch two'", "./gradlew jar"],
       "config_set": [], "mongo_port": None}
st.put_patch("fakesrc", {"id": "fakesrc", "name": "Fake source", "url": "file:///x", "status": "installed",
                         "has_server": True, "server_cfg": SRV, "home": os.path.join("patches", "fakesrc")})
os.makedirs(st.patch_dir("fakesrc"), exist_ok=True)


def run_build(**kw):
    logs, infos = [], []
    common.set_ctx(common.JobContext(log=logs.append, build=infos.append,
                                     confirm=lambda t, d, lb=None: True))
    try:
        sid = LS.build_server(st, "fakesrc", yes=True, osname="linux", force=True, **kw)
    finally:
        common.set_ctx(None)
    return sid, logs, infos


sid, logs, infos = run_build()
rec = st.get_server(sid)
sdir = LS.server_dir(st, sid)
keys = []
for i in infos:
    if not keys or keys[-1] != i["key"]:
        keys.append(i["key"])
pcts = [i["pct"] for i in infos]
check("fake build: built and ready (fake gradlew wrote the jar, resources fetched)",
      rec["status"] == "ready" and os.path.isfile(os.path.join(sdir, "LunaGC-7.0.jar"))
      and os.path.isfile(os.path.join(sdir, "resources", "ExcelBinOutput", "7.json")))
check("fake build: stages in order: server, resources, build steps, gradle, finish (5 steps)",
      keys == ["server", "resources", "steps", "gradle", "finish"] and infos[-1]["steps"] == 5)
check("fake build: progress reaches exactly 100% (state done) and never goes back",
      pcts[-1] == 100.0 and infos[-1]["state"] == "done" and pcts == sorted(pcts)
      and all(p < 100 for p in pcts[:-1]))
gi = [i for i in infos if i["key"] == "gradle"]
check("fake build: gradle stage driven by `> Task` lines (task names + count vs the default "
      "estimate of 10)", any(i["tasks"] > 0 and "(task " in i["detail"] and "/~1" in i["detail"] for i in gi)
      and gi[-1]["pct"] > gi[0]["pct"])
check("fake build: gradle got --console=plain (and --no-daemon)",
      open(os.path.join(sdir, "gradlew-args.txt")).read().split() == ["jar", "--no-daemon", "--console=plain"])
check("fake build: stage lines in the job log ('build step 4/5: gradle build')",
      "build step 4/5: gradle build" in logs and "build step 1/5: fetch server repo" in logs)
check("fake build: raw gradle output still goes to the job log", "[server] > Task :copyJar" in logs
      and "[server] BUILD SUCCESSFUL in 1s" in logs and "[server] applying patch two" in logs)
_glines = [m for m in logs if "objects:" in m or "Updating files:" in m]
_phases = [(m.split(":")[0], m.split(":", 2)[1].strip().split("  ")[0]) for m in _glines]
check("fake build: git progress collapsed in the log (at most one line per phase per transfer)",
      len(_glines) <= 3 * 6 and not any("\r" in m for m in logs))
stats = rec.get("build_stats") or {}
check("fake build: gradle task count (12) + per-stage durations stored in the server record",
      stats.get("gradle_tasks") == 12 and set(stats.get("stages") or {}) == set(keys))
w = LS.build_weights(rec, SRV, {"server": sdir, "install": "", "stage": "", "repo": "", "game": "",
                                "tools": ""}, "linux")
check("next build: weights = the last build's stage durations (min 1 s each)",
      w and set(w) == set(keys) and all(v >= 1.0 for v in w.values()))
sid2, logs2, infos2 = run_build(sid=sid)
gi2 = [i for i in infos2 if i["key"] == "gradle" and i["tasks"]]
check("rebuild: expects the stored 12 tasks ('task k/~12'), reaches 100%", sid2 == sid
      and any("/~12)" in i["detail"] for i in gi2) and infos2[-1]["pct"] == 100.0)

# ---- cancel during gradle (the GUI job): process tree killed, state 'cancelled'
os.environ["FAKE_GRADLE_SLEEP"] = "20"
j = Job("build server from fakesrc", LS.build_server, st, "fakesrc", None, True, sid, "linux", None, None, True).start()
seen, t_end, cancelled_at = [], time.time() + 60, None
while j.running and time.time() < t_end:
    for ev in j.poll():
        if ev[0] == "build":
            seen.append(ev[1])
            if cancelled_at is None and ev[1]["key"] == "gradle" and ev[1]["tasks"] >= 1:
                cancelled_at = time.time()
                j.cancel()
    time.sleep(0.05)
j.wait(30)
seen += [ev[1] for ev in j.poll() if ev[0] == "build"]
os.environ.pop("FAKE_GRADLE_SLEEP")
gpid = int(open(os.path.join(sdir, "gradlew.pid")).read())
try:
    os.kill(gpid, 0)
    alive = True
except OSError:
    alive = False
check("cancel during gradle: job ends 'cancelled' quickly, the gradlew process is gone",
      cancelled_at and j.error == "cancelled" and time.time() - cancelled_at < 30 and not alive)
check("cancel: the last progress event says cancelled at step 4/5 (not 100%)",
      seen and seen[-1]["state"] == "cancelled" and seen[-1]["step"] == 4 and seen[-1]["pct"] < 100)
check("cancel: the server is listed as build failed (cancelled); stored stats untouched",
      st.get_server(sid)["status"] == "build failed"
      and (st.get_server(sid).get("build_stats") or {}).get("gradle_tasks") == 12)

shutil.rmtree(T, ignore_errors=True)
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
