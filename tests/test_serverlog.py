"""Server update: commit-subject range log, up-to-date skip. Offline (local git repos).
Run: python3 -I tests/test_serverlog.py"""
import os, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
T = tempfile.mkdtemp(prefix="gipsl-sl-")
os.environ["GIPSL_CONFIG_DIR"] = os.path.join(T, "cfg")
os.environ["GIPSL_DATA_DIR"] = os.path.join(T, "data")

from gipsl import localservers, steps

ok = fail = 0


def check(name, cond):
    global ok, fail
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    ok, fail = ok + bool(cond), fail + (not cond)


def git(d, *a):
    return subprocess.run(["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@t"] + list(a),
                          capture_output=True, text=True, check=True).stdout.strip()


src = os.path.join(T, "src")
os.makedirs(src)
git(src, "init", "-q", "-b", "main")
shas = []
for i in range(40):
    open(os.path.join(src, "f"), "w").write(str(i))
    git(src, "add", "f")
    git(src, "commit", "-q", "-m", f"change {i}")
    shas.append(git(src, "rev-parse", "HEAD"))


def shallow(name):
    d = os.path.join(T, name)
    git(T, "clone", "-q", "--depth", "1", "file://" + src, d)
    return d


d = shallow("a")
r = steps.commit_subjects(d, shas[37])
check("range newest first", r and r[0].endswith("change 39") and r[1].endswith("change 38"))
check("range has 2 commits", r is not None and len(r) == 2)
r = steps.commit_subjects(d, shas[0], limit=30)
check("capped at 30 + more line", r is not None and len(r) == 31 and r[-1] == "... and 9 more")
check("unknown old sha -> None", steps.commit_subjects(d, "0" * 40) is None)
check("no old -> None", steps.commit_subjects(d, None) is None)
check("same commit -> empty list", steps.commit_subjects(d, shas[39]) == [])

# up_to_date: stub the remote resolution and the checkout test
class S:
    def get_patch(self, s):
        return {"commit": "pc"}
srv = {"repo": "x", "ref": "main", "resources_ref": None}
rec = {"status": "ready", "commit": shas[39], "resources_ref": None, "source_commit": "pc"}
localservers._built_checkout_exists = lambda r, d: True
localservers.server_dir = lambda s, sid: "/x"
steps.remote_commits = lambda u, r: {shas[39].upper(), "other"}
check("up to date -> sha", localservers.up_to_date(S(), "p", srv, "sid", rec) == shas[39])
check("new commit -> None", localservers.up_to_date(S(), "p", srv, "sid", dict(rec, commit=shas[1])) is None)
check("patch source changed -> None",
      localservers.up_to_date(S(), "p", srv, "sid", dict(rec, source_commit="zz")) is None)
check("not ready -> None", localservers.up_to_date(S(), "p", srv, "sid", dict(rec, status="build failed")) is None)
check("no old record -> None", localservers.up_to_date(S(), "p", srv, "sid", None) is None)
print(f"{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
