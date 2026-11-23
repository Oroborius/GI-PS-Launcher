# Integration part of test_v3.py (exec'd inside its namespace: check, T, FIX, put, get, ...).
# Local processes only: forwarder + self-signed TLS server, fake java/mongod server with the
# console channel, file:// git profile repos built from fixtures, fake package managers.

FAKEBIN = os.path.join(FIX, "fakes", "bin")
os.environ["PATH"] = FAKEBIN + os.pathsep + os.environ["PATH"]      # fake java 25 + mongod

# ================================================================= A. forwarder
import http.server


class Echo(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps({"path": self.path, "host": self.headers.get("Host"),
                           "conn": self.headers.get("Connection")}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET


def start_http(tls=None):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    if tls:
        c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        c.load_cert_chain(*tls)
        srv.socket = c.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


plain, pport = start_http()
L1 = f"127.0.0.1:{common.free_port()}"
fw = forwarder.Forwarder(L1, f"127.0.0.1:{pport}", log=lambda m: None).start_thread()
r = json.loads(urllib.request.urlopen(f"http://{L1}/query_region_list?x=1", timeout=5).read())
check("forwarder http: plain relay (bytes unchanged, Host not rewritten)",
      r["path"] == "/query_region_list?x=1" and r["host"] == L1)
fw.stop()
fw = forwarder.Forwarder(L1, f"http://127.0.0.1:{pport}", log=lambda m: None).start_thread()
r = json.loads(urllib.request.urlopen(f"http://{L1}/a", timeout=5).read())
check("forwarder http:// scheme form", r["path"] == "/a")
fw.stop()
cert, key = os.path.join(T, "tls-cert.pem"), os.path.join(T, "tls-key.pem")
subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-keyout",
                key, "-out", cert, "-subj", "/CN=localhost", "-addext",
                "subjectAltName=DNS:localhost,IP:127.0.0.1"], capture_output=True, check=True)
tlss, tport = start_http((cert, key))
L2 = f"127.0.0.1:{common.free_port()}"
fw = forwarder.Forwarder(L2, f"https://localhost:{tport}", cafile=cert, log=lambda m: None).start_thread()
r = json.loads(urllib.request.urlopen(f"http://{L2}/query_cur_region?v=7", timeout=5).read())
check("forwarder https: TLS origination with SNI + CA file, Host rewritten, Connection: close",
      r["path"] == "/query_cur_region?v=7" and r["host"] == f"localhost:{tport}" and r["conn"] == "close")
req = urllib.request.Request(f"http://{L2}/post", data=b"x" * 100000, method="POST")
check("forwarder https: request body relayed", json.loads(urllib.request.urlopen(req, timeout=5).read())["path"] == "/post")
fw.stop()
msgs = []
fw = forwarder.Forwarder(L2, f"https://localhost:{tport}", log=msgs.append).start_thread()
try:
    urllib.request.urlopen(f"http://{L2}/x", timeout=5).read()
    refused = False
except Exception:
    refused = True
check("forwarder https: self-signed cert refused without the CA file (verification on)",
      refused and any("CERTIFICATE_VERIFY_FAILED" in m or "certificate" in m.lower() for m in msgs))
fw.stop()
fw = forwarder.Forwarder(L2, f"https://localhost:{tport}", verify=False, log=lambda m: None).start_thread()
check("forwarder https: --insecure works", json.loads(urllib.request.urlopen(f"http://{L2}/i", timeout=5).read())["path"] == "/i")
fw.stop()
try:
    forwarder.Forwarder(L1, f"http://{L1}")
    loopok = False
except ValueError:
    loopok = True
check("forwarder: target == listen refused (loop)", loopok)
fport = common.free_port()
fp = subprocess.Popen(common.internal_cmd("forwarder", "--listen", f"127.0.0.1:{fport}", "--target",
                                          f"https://localhost:{tport}", "--cafile", cert),
                      stderr=subprocess.DEVNULL)
common.wait_port(f"127.0.0.1:{fport}", 10)
r = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{fport}/sub", timeout=5).read())
check("forwarder as `--internal forwarder` child process (https)", r["host"] == f"localhost:{tport}")
fp.terminate(); fp.wait(10)
plain.shutdown(); tlss.shutdown()

# ================================================================= B. git profile repos
GITROOT = os.path.join(T, "git")


def git(*a, cwd=None):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                   env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))


def make_repo(name, src, edits=None, branch="main"):
    wd = os.path.join(GITROOT, name + "-wd")
    shutil.copytree(src, wd)
    for rel, text in (edits or {}).items():
        put(os.path.join(wd, rel), text)
    git("init", "-q", "-b", branch, cwd=wd)
    git("add", "-A", cwd=wd)
    git("commit", "-q", "-m", "init", cwd=wd)
    bare = os.path.join(GITROOT, name + ".git")
    git("clone", "-q", "--bare", wd, bare)
    return "file://" + bare, wd


www, wport = http_serve(os.path.join(FIX, "www"))
import atexit
atexit.register(www.terminate)
srv_url, _ = make_repo("srv", os.path.join(FIX, "repo-srv"), branch="7.0")
os.makedirs(os.path.join(T, "res-src"))
put(os.path.join(T, "res-src", "ExcelBinOutput.txt"), "resources")
res_url, _ = make_repo("res", os.path.join(T, "res-src"))
PCFG = get(os.path.join(FIX, "repo-patcher.cfg")).decode()
PCFG = PCFG.replace("schema = 1", "schema = 2")
import re as _re
PCFG = _re.sub(r'^repo = .*$', f"repo = {srv_url}", PCFG, flags=_re.M)
PCFG = _re.sub(r'^resources_repo = .*$', f"resources_repo = {res_url}", PCFG, flags=_re.M)
PCFG = PCFG.replace("http://127.0.0.1:18733/", f"http://127.0.0.1:{wport}/")
PCFG = PCFG.replace("server.http.bindPort = 18088", f"server.http.bindPort = {common.free_port()}")
PCFG += ("\n[client:7.0.0]\nfingerprint = GenshinImpact_Data/Managed/Metadata/global-metadata.dat:md5:"
         + md5(META) + "\n")
pr_url, _ = make_repo("pr", os.path.join(FIX, "repo-pr"), {"patcher.cfg": PCFG})
pr2_url, _ = make_repo("pr2", os.path.join(FIX, "repo-pr"),
                       {"patcher.cfg": PCFG.replace("(test)", "(second)").replace("[server]", "[server]\nmongo_port = 1", 0)})
nocfg_url, _ = make_repo("nocfg", os.path.join(FIX, "repo-srv"))

st = settings.Settings()
LIB = os.path.join(T, "library")
LISTEN = f"127.0.0.1:{common.free_port()}"     # stands in for the DLL's fixed 127.0.0.1:8088
st.update(library=LIB, listen=LISTEN)
GAME = make_game(os.path.join(LIB, "7.0.0"))
OTHER = make_game(os.path.join(LIB, "6.8.0"), version="6.8.0")
stock = get(os.path.join(GAME, DLL))
check("library scan: both installs found, newest first",
      [e["version"] for e in library.scan(st)] == ["7.0.0", "6.8.0"])
check("patch-source add: repo without patcher.cfg refused", "no patcher.cfg" in err_of(profiles.add_source, st, nocfg_url))
check("patch-source add: incompatible installed version refused before any clone",
      "not compatible" in err_of(profiles.add_source, st, pr_url, None, None, OTHER, "6.8.0")
      and not os.path.exists(os.path.join(st.data_dir, "patches")))
check("patch-source add: http:// (non-https) repo refused", dies(profiles.add_source, st, "http://example.org/x.git"))
pid = profiles.add_source(st, pr_url, None, None, GAME, "7.0.0")
rec = st.get_patch(pid)
pd = st.patch_dir(pid)
check("patch-source add: validated + recorded (server section kept for later), nothing cloned",
      rec["status"] == "added" and len(rec["commit"]) == 40 and rec["has_server"]
      and rec["server_cfg"]["artifact"] == "LunaGC-7.0.jar"
      and rec["fingerprints"]["7.0.0"][0][2] == md5(META) and not os.path.exists(os.path.join(pd, "repo")))
check("patch-source add: same repo twice refused", "already patch source" in err_of(profiles.add_source, st, pr_url))
seen = {}
common.set_ctx(common.JobContext(log=lambda m: None,
                                 confirm=lambda t, d: seen.setdefault("plan", d) is not None and False))
r_ = err_of(profiles.install_source, st, pid, GAME, "7.0.0", "linux")
common.set_ctx(None)
check("patch install: plan shown verbatim, has no server build, declining builds nothing",
      "make-wine-patch.py" in seen.get("plan", "") and "echo built" not in seen["plan"]
      and "temporary shallow checkout" in seen["plan"] and not os.path.exists(os.path.join(pd, "patch")))
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    okk = profiles.install_source(st, pid, GAME, "7.0.0", "linux", yes=True)
rec = st.get_patch(pid)
check("patch install WITHOUT a server build: patch file prepared from a temp server checkout",
      okk and rec["status"] == "installed"
      and get(os.path.join(pd, "patch", "linux", DLL)).endswith(b"WINE\n")
      and os.path.isdir(os.path.join(pd, "repo", ".git")) and not os.path.isfile(os.path.join(pd, "repo", ".git", "shallow"))
      and not os.path.exists(os.path.join(pd, "stage")) and not os.path.exists(os.path.join(pd, "server"))
      and st.servers() == {} and rec["server_id"] is None and "fetching server sources" in buf.getvalue()
      and "echo built" not in buf.getvalue())
check("patch install: game dir untouched during install", get(os.path.join(GAME, DLL)) == stock)
rt = rec["linux"]
check("patch install: shared runner + prefix created, secfile fetched, cert made",
      os.path.isfile(os.path.join(rt["runner"], "bin", "wine")) and "/runners/" in rt["runner"]
      and os.path.isfile(os.path.join(rt["prefix"], "system.reg"))
      and os.path.isfile(os.path.join(pd, "tools", "secfile", "OSRELWin7.1.0.bin"))
      and os.path.isfile(os.path.join(pd, "tools", "secfile", "cert.pem")))
r_ = st.get_patch(pid)
r_["linux"]["secsrv_port"] = common.free_port()
st.put_patch(pid, r_)
from gipsl import launch as L, localservers as LS

# ---- launch with a patch source and NO local server (local default + remote), dry run
asked = []
common.set_ctx(common.JobContext(log=lambda m: None, confirm=lambda t, d: asked.append(t) or False))
try:
    L.preflight(st, "7.0.0", pid, LISTEN, "linux")
    pf_ok = True
except SystemExit:
    pf_ok = False
common.set_ctx(None)
check("preflight with no local server: no questions, no java/mongod needed", pf_ok and asked == [])
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = L.launch(st, "7.0.0", pid, LISTEN, dry_run=True, wait=60, osname="linux")
check("run --dry-run with a patch source and no server: game patched, launched anyway",
      rc == 0 and get(os.path.join(GAME, DLL)) == get(os.path.join(pd, "patch", "linux", DLL))
      and "dry run" in buf.getvalue() and "no local server configured" in buf.getvalue())
check("run: stock copy kept in .gipsl/stock (verified)", get(os.path.join(GAME, ".gipsl", "stock", DLL)) == stock)
rc, o = cli_run("run", "-v", "7.0.0", "--patch", pid, "--dispatch", f"http://127.0.0.1:{common.free_port()}",
                "--dry-run")
check("CLI run --patch with a remote address (forwarder), no server anywhere", rc == 0 and "forwarder" in o, )

# ---- build the paired server: a separate, optional action
sid = None
with contextlib.redirect_stdout(io.StringIO()):
    sid = LS.build_server(st, pid, yes=True)
srec = st.get_server(sid)
sdir_ = LS.server_dir(st, sid)
check("server build --from: built into servers/<id>, resources fetched, linked to the source",
      srec["kind"] == "built" and srec["status"] == "ready" and srec["source"] == pid
      and os.path.isfile(os.path.join(sdir_, "LunaGC-7.0.jar"))
      and os.path.isfile(os.path.join(sdir_, "resources", "ExcelBinOutput.txt"))
      and os.path.join("servers", sid) in sdir_ and st.get_patch(pid)["server_id"] == sid)

# ---- local default + stopped local server: offered, not forced
spec = LS.server_spec(st, sid)
asked = []
common.set_ctx(common.JobContext(log=lambda m: None, confirm=lambda t, d: asked.append((t, d)) or False))
try:
    with contextlib.redirect_stdout(io.StringIO()):
        got = L.preflight(st, "7.0.0", pid, LISTEN, "linux")
finally:
    common.set_ctx(None)
check("preflight offers 'Start local server first?' for the local default address",
      len(asked) == 1 and asked[0][0] == "Start local server first?" and sid in asked[0][1])
check("answer No -> server not started", got is None and not server.server_status(spec["logs"])["running"])
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = L.launch(st, "7.0.0", pid, LISTEN, dry_run=True, wait=60, osname="linux", start_server=False)
check("No -> launches anyway (connect to whatever is there)", rc == 0 and "dry run" in buf.getvalue()
      and not server.server_status(spec["logs"])["running"])
labels = []
common.set_ctx(common.JobContext(log=lambda m: None,
                                 confirm=lambda t, d, lb=None: labels.append(lb) or True))
try:
    with contextlib.redirect_stdout(io.StringIO()):
        got = L.preflight(st, "7.0.0", pid, LISTEN, "linux", wait=60)
finally:
    common.set_ctx(None)
check("answer Yes -> local server started before the launch (dialog: Yes / No, connect anyway)",
      got == sid and server.server_status(spec["logs"])["running"]
      and common.port_up(server.server_listen(spec["dir"])) and labels == [L.START_LABELS])
with contextlib.redirect_stdout(io.StringIO()):
    rc = L.launch(st, "7.0.0", pid, LISTEN, dry_run=True, wait=60, osname="linux", start_server=False)
check("running local server: launch connects, no offer", rc == 0 and L.server_offer(st, pid, L.target(st, pid, LISTEN)) is None)
cfgj = json.load(open(os.path.join(spec["dir"], "config.json")))
check("server: config_set + project MongoDB applied to the built server's config.json",
      cfgj["server"]["dispatch"]["regions"][0]["Name"] == "os_usa"
      and cfgj["databaseInfo"]["server"]["connectionUri"].startswith("mongodb://127.0.0.1:"))

# ---- console channel to the running fake server
for _ in range(100):
    if os.path.isfile(os.path.join(spec["logs"], "console.json")):
        break
    time.sleep(0.1)
check("console: token file is private (0600)", os.stat(os.path.join(spec["logs"], "console.json")).st_mode & 0o077 == 0)
rc, o = cli_run("server", "cmd", sid, "give", "@1", "201", "x1000")
rc_old, _ = cli_run("server-cmd", "-p", sid, "list")
time.sleep(1.0)
slog = get(os.path.join(spec["logs"], "server.log")).decode(errors="replace")
check("console: `server cmd ID ...` (and the old `server-cmd -p`) reach the server's stdin",
      rc == 0 and rc_old == 0 and "[fakejava] console: give @1 201 x1000" in slog and "console: list" in slog)
info = json.load(open(os.path.join(spec["logs"], "console.json")))
with socket.create_connection(("127.0.0.1", info["port"]), 5) as cs:
    cs.sendall(b"wrong-token\nstop\n")
    rep = cs.recv(100)
time.sleep(0.5)
check("console: wrong token rejected (server keeps running)", rep == b"" and server.server_status(spec["logs"])["running"])
check("server build refuses to rebuild a running server", "stop it before rebuilding" in err_of(LS.build_server, st, pid, None, True))
check("server remove refuses a running server", "stop it first" in err_of(LS.remove_server, st, sid))
rc, o = cli_run("server", "stop", sid, "--wait", "60")
check("server stop: graceful stop (console 'stop', MongoDB down, files cleaned)",
      rc == 0 and not server.server_status(spec["logs"])["running"]
      and not os.path.exists(os.path.join(spec["logs"], "console.json")))

# ---- second patch source, remote dispatch, removal
pid2 = profiles.add_source(st, pr2_url)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    profiles.install_source(st, pid2, GAME, "7.0.0", "linux", yes=True)
rec2 = st.get_patch(pid2)
check("second source with the same runner shares runner + prefix (no re-download)",
      rec2["linux"]["runner"] == rt["runner"] and rec2["linux"]["prefix"] == rt["prefix"]
      and "runner: shared" in buf.getvalue())
check("verify: every installed source's patch hashes known", set(profiles.all_patch_hashes(st, "linux")) == {DLL})
r_ = st.get_patch(pid2)
r_["linux"]["secsrv_port"] = common.free_port()
st.put_patch(pid2, r_)
with contextlib.redirect_stdout(io.StringIO()):
    rc = L.launch(st, "7.0.0", pid2, f"http://127.0.0.1:{common.free_port()}", dry_run=True, osname="linux")
check("launch with source 2 + remote http dispatch (forwarder): same file -> no swap needed, ok",
      rc == 0 and patchstate.current_profile(GAME) == pid2)
with contextlib.redirect_stdout(io.StringIO()):
    profiles.remove_source(st, pid2, library.all_game_dirs(st))
    profiles.remove_source(st, pid, library.all_game_dirs(st))
check("patch-source remove: game back to stock, source files gone, local server + runner kept",
      get(os.path.join(GAME, DLL)) == stock and not os.path.exists(pd) and os.path.isdir(rt["runner"])
      and st.patch_sources() == {} and os.path.isfile(os.path.join(sdir_, "LunaGC-7.0.jar"))
      and st.get_server(sid)["status"] == "ready")
with contextlib.redirect_stdout(io.StringIO()):
    LS.remove_server(st, sid)
check("server remove (built): its build, logs and data deleted", st.servers() == {}
      and not os.path.exists(st.server_home(sid)))

# ================================================================= C. existing installs
EXT = make_game(os.path.join(T, "elsewhere", "My Genshin"))
os.remove(os.path.join(EXT, "config.ini"))


def tree_hash(root):
    h = {}
    for r, _, fs in os.walk(root):
        for f in fs:
            p = os.path.join(r, f)
            h[os.path.relpath(p, root)] = (os.path.getmtime(p), sha(get(p)))
    return h


before = tree_hash(EXT)
check("add-existing: undetectable version without a hint refused", "can't tell the version" in
      err_of(library.add_existing, st, EXT))
pid = profiles.add_source(st, pr_url)
v_ = library.add_existing(st, EXT)
check("add-existing: version found through a patch source fingerprint", v_ == "7.0.0")
check("add-existing: files neither moved nor rewritten", tree_hash(EXT) == before)
check("add-existing: listed in the library (external), version from the registration",
      any(e["path"] == EXT and e["source"] == "external" and e["version"] == "7.0.0" for e in library.scan(st)))
FRESH = make_game(os.path.join(T, "fresh", "7.0.0"))
rc, o = cli_run("library", "add-existing", FRESH, "--verify")
check("CLI library add-existing --verify", rc == 0 and "0 missing, 0 bad" in o)
library.remove_existing(st, EXT)
check("remove existing: forgotten, files kept", os.path.isfile(os.path.join(EXT, "GenshinImpact.exe"))
      and not any(e["path"] == EXT for e in library.scan(st)))

# existing local server dir (never rewritten), no repo URL anywhere
SRV = os.path.join(T, "my-server")
put(os.path.join(SRV, "LunaGC-7.0.jar"), "jar")
put(os.path.join(SRV, "resources", "ExcelBinOutput", "x.json"), "{}")
put(os.path.join(SRV, "patch", "Astrolabe.dll"), get(os.path.join(FIX, "repo-srv", "patch", "Astrolabe.dll")))
MP = common.free_port()
HPORT = common.free_port()
cfgtext = json.dumps({"databaseInfo": {"server": {"connectionUri": f"mongodb://127.0.0.1:{MP}", "collection": "g"},
                                       "game": {"connectionUri": f"mongodb://127.0.0.1:{MP}", "collection": "g"}},
                      "server": {"http": {"bindPort": HPORT}, "dispatch": {"regions": [{"Name": "os_usa"}]}}}, indent=2)
put(os.path.join(SRV, "config.json"), cfgtext)
srv_before = tree_hash(SRV)
check("server add-existing: dir without a jar refused", "no .jar" in err_of(LS.add_existing, st, os.path.join(T, "vg")))
rc, o = cli_run("server", "add-existing", SRV, "--name", "nodb", "--java", "25")
check("3.2 server add-existing: no database found + nothing on its port -> refused, asks "
      "(never a silent new empty DB)", rc != 0 and "--mongo-dbpath" in o and "--mongo-new-db" in o
      and "nodb" not in st.servers())
MDATA = os.path.join(T, "mongodb-data")                 # <server>/../mongodb-data, like GCLinux/
put(os.path.join(MDATA, "WiredTiger"), "WiredTiger\nWiredTiger 11.2.0\n")
put(os.path.join(MDATA, "WiredTiger.wt"), "x")
rc, o = cli_run("server", "add-existing", SRV, "--name", "mine", "--java", "25")
st.load()
lp = "mine"
lrec = st.get_server(lp)
check("CLI server add-existing: READY right away without any repo URL; jar + MongoDB port from config.json",
      rc == 0 and lrec["status"] == "ready" and lrec["problems"] == [] and lrec["dir"] == SRV
      and lrec["artifact"] == "LunaGC-7.0.jar" and lrec["mongo_port"] == MP and lrec["kind"] == "existing"
      and "url" not in lrec and st.get_patch(pid)["server_id"] is None and "ready" in o)
check("3.2 server add-existing: the server's own MongoDB data dir (<server>/../mongodb-data) is "
      "detected and stored", lrec["mongo_dbpath"] == MDATA and lrec["mongo_new_db"] is False
      and "found next to the server" in o)
check("server add-existing: the same dir twice refused", "already local server" in err_of(LS.add_existing, st, SRV))
rc, o = cli_run("server", "list")
check("CLI server list shows it ready + stopped", rc == 0 and "mine\tready\tstopped\texisting" in o)
INC = os.path.join(T, "half-server")
put(os.path.join(INC, "grasscutter.jar"), "jar")
inc = LS.add_existing(st, INC)
check("server add-existing: missing config.json/resources -> 'incomplete' with the reasons (not 'not installed')",
      st.get_server(inc)["status"] == "incomplete"
      and any("config.json" in p for p in st.get_server(inc)["problems"])
      and any("resources" in p for p in st.get_server(inc)["problems"]))
with contextlib.redirect_stdout(io.StringIO()):
    LS.remove_server(st, inc)
rc, o = cli_run("server", "start", lp, "--wait", "60")
lspec = LS.server_spec(st, lp)
for _ in range(100):
    if os.path.isfile(os.path.join(lspec["logs"], "console.json")):
        break
    time.sleep(0.1)
rc2, o2 = cli_run("server", "cmd", lp, "list")
time.sleep(1)
lslog = get(os.path.join(lspec["logs"], "server.log")).decode(errors="replace")
check("existing server: runs from its own dir, console works",
      rc == 0 and common.port_up(f"127.0.0.1:{HPORT}") and rc2 == 0 and "console: list" in lslog)
check("3.2 existing server: mongod runs on ITS data dir and config port (no new DB in the "
      "launcher's data)", f"--dbpath {MDATA} --port {MP}" in lslog
      and not os.path.exists(os.path.join(lspec["mongo_dir"], "data")))
cli_run("server", "stop", lp, "--wait", "60")
check("existing server: config.json (and every other file) untouched",
      get(os.path.join(SRV, "config.json")).decode() == cfgtext
      and {k: v for k, v in tree_hash(SRV).items() if k in srv_before} == srv_before)
# user-linked: a patch source + an existing server, each usable alone
profiles.link_server(st, pid, lp)
check("link: patch source -> existing server; pick_server prefers it", LS.pick_server(st, pid) == lp)
with contextlib.redirect_stdout(io.StringIO()):
    profiles.install_source(st, pid, GAME, "7.0.0", "linux", yes=True)
r2_ = st.get_patch(pid)
check("linked existing server: patch install still never builds or touches the server",
      r2_["status"] == "installed" and r2_["patchset"]["linux"]
      and get(os.path.join(SRV, "config.json")).decode() == cfgtext and not os.path.exists(os.path.join(st.patch_dir(pid), "server")))
with contextlib.redirect_stdout(io.StringIO()):
    LS.remove_server(st, lp)
check("removing an existing server keeps its dir, unlinks the patch source",
      os.path.isfile(os.path.join(SRV, "LunaGC-7.0.jar")) and st.get_patch(pid)["server_id"] is None)
www.terminate(); www.wait(10)

# ================================================================= D. dependency installer
from gipsl import deps
PM = os.path.join(T, "pm-bin")
os.makedirs(PM)
LOGF = os.path.join(T, "pm.log")
put(os.path.join(PM, "apt-get"), f"""#!/bin/sh
PATH=/usr/bin:/bin
echo "apt-get $*" >> {LOGF}
for p in "$@"; do case "$p" in -*|install) ;; *) printf '#!/bin/sh\\necho fake\\n' > {PM}/$p; chmod +x {PM}/$p ;; esac; done
""")
put(os.path.join(PM, "sudo"), f"""#!/bin/sh
echo "sudo $*" >> {LOGF}
exec "$@"
""")
put(os.path.join(PM, "pkexec"), f"""#!/bin/sh
echo "pkexec $*" >> {LOGF}
exec "$@"
""")
for f in os.listdir(PM):
    os.chmod(os.path.join(PM, f), 0o755)
savedpath = os.environ["PATH"]
os.environ["PATH"] = PM + os.pathsep + "/usr/bin/nonexistent"
try:
    shutil_which = shutil.which
    check("deps: package manager detected (apt-get)", deps.package_manager() == "apt-get")
    check("deps: git missing on this PATH", deps.missing(["git"]) == ["git"])
    check("deps: java on apt maps to openjdk-N-jre-headless",
          deps.pm_command("java", "apt-get", 25) == ["apt-get", "install", "-y", "openjdk-25-jre-headless"])
    check("deps: 7z on dnf maps to p7zip + plugins", deps.pm_command("7z", "dnf")[-2:] == ["p7zip", "p7zip-plugins"])
    check("deps: pacman java", deps.pm_command("java", "pacman", 25)[-1] == "jre-openjdk-headless")
    check("deps: building needs a JDK (javac), mapped per distro",
          deps.pm_command("jdk", "apt-get", 25)[-1] == "openjdk-25-jdk-headless"
          and deps.pm_command("jdk", "pacman", 25)[-1] == "jdk-openjdk" and deps.missing(["jdk"], 25) == ["jdk"])
    check("deps: mongod has no distro package (portable is the offer)",
          [k for _, k, _ in deps.options("mongod")] == ["portable"] and "repo" in deps.hint("mongod"))
    msg = err_of(deps.ensure, ["git"], st.data_dir, None, False, "a test")
    check("deps: no consent (no terminal, no --yes) -> nothing run, clear hint",
          "apt-get install -y git" in msg and not os.path.exists(LOGF))
    asked = []
    common.set_ctx(common.JobContext(log=lambda m: None, confirm=lambda t, d: asked.append(d) or True))
    try:
        deps.ensure(["git"], st.data_dir, what="a test")
    finally:
        common.set_ctx(None)
    check("deps: with consent (GUI job: pkexec) the exact command is shown, then run -> git found",
          "pkexec apt-get install -y git" in asked[0] and "pkexec apt-get install -y git" in get(LOGF).decode()
          and deps.is_ok("git")[0])
    # portable MongoDB from a local 'official' server (fake resolver)
    import tarfile as _tf
    PD = os.path.join(T, "portable-src")
    put(os.path.join(PD, "mongodb-linux-x86_64-9.9", "bin", "mongod"), "#!/bin/sh\necho portable mongod\n")
    os.chmod(os.path.join(PD, "mongodb-linux-x86_64-9.9", "bin", "mongod"), 0o755)
    arc = os.path.join(T, "pserve", "mongodb-test.tgz")
    os.makedirs(os.path.dirname(arc))
    with _tf.open(arc, "w:gz") as tf:
        tf.add(os.path.join(PD, "mongodb-linux-x86_64-9.9"), "mongodb-linux-x86_64-9.9")
    ps_, psport = http_serve(os.path.dirname(arc))
    real_res = deps.RESOLVERS["mongodb"]
    deps.RESOLVERS["mongodb"] = lambda j: (f"http://127.0.0.1:{psport}/mongodb-test.tgz", "0" * 64, "mongodb-test.tgz")
    check("deps portable: sha256 mismatch refused", "sha256 mismatch" in err_of(deps.ensure, ["mongod"], st.data_dir, None, True))
    deps.RESOLVERS["mongodb"] = lambda j: (f"http://127.0.0.1:{psport}/mongodb-test.tgz", sha(get(arc)), "mongodb-test.tgz")
    with contextlib.redirect_stdout(io.StringIO()):
        deps.ensure(["mongod"], st.data_dir, yes=True)
    check("deps portable: MongoDB unpacked into <data>/deps and put on PATH",
          deps.is_ok("mongod")[0] and os.path.join(st.data_dir, "deps") in shutil.which("mongod"))
    deps.RESOLVERS["mongodb"] = real_res
    ps_.terminate(); ps_.wait(10)
finally:
    os.environ["PATH"] = savedpath

# ================================================================= generic server stack
generic_src = os.path.join(T, "generic-src")
generic_port = common.free_port()
put(os.path.join(generic_src, "patch", "Astrolabe.dll"),
    get(os.path.join(FIX, "repo-srv", "patch", "Astrolabe.dll")))
put(os.path.join(generic_src, "stack.py"), """
from pathlib import Path
import socket, sys, time

if sys.argv[1] == "build":
    Path("built.txt").write_text("built")
elif sys.argv[1] == "stop":
    Path("stop.txt").write_text("requested")
else:
    assert Path("built.txt").read_text() == "built"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", int(sys.argv[2])))
        listener.listen()
        print("generic server ready", flush=True)
        deadline = time.monotonic() + 20
        while not Path("stop.txt").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        if Path("stop.txt").exists():
            Path("exited.txt").write_text("clean")
""")
generic_url, _ = make_repo("generic-server", generic_src)
python = f'"{sys.executable}"'
generic_cfg = _re.sub(r"(?ms)^\[server\]\n.*?(?=^\[|\Z)", f"""[server]
repo = {generic_url}
ref = main
build = {python} stack.py build
run =
    {python} -c "from pathlib import Path; assert Path('built.txt').is_file()"
    {python} stack.py run {generic_port}
stop = {python} stack.py stop

""", PCFG)
generic_patch, _ = make_repo("generic-source", os.path.join(FIX, "repo-pr"),
                             {"patcher.cfg": generic_cfg})
generic_settings = settings.Settings()
generic_id = profiles.add_source(generic_settings, generic_patch, name="Generic stack")
with contextlib.redirect_stdout(io.StringIO()):
    assert profiles.install_source(generic_settings, generic_id, GAME, "7.0.0", "windows", yes=True)
rc, out = cli_run("server", "build", "--from", generic_id, "-y")
if rc:
    print(out)
generic_settings = settings.Settings()
generic_sid = generic_settings.get_patch(generic_id).get("server_id")
check("generic build: CLI executes build and links a ready server", rc == 0 and generic_sid)
if generic_sid:
    generic_spec = LS.server_spec(generic_settings, generic_sid)
    generic_dir, generic_logs = generic_spec["dir"], generic_spec["logs"]
    check("generic record: ready without a jar, Java or a MongoDB port",
          LS.refresh(generic_settings, generic_sid)["status"] == "ready"
          and generic_spec["mongo_port"] is None
          and get(os.path.join(generic_dir, "built.txt")) == b"built")
    try:
        rc, out = cli_run("server", "start", generic_sid, "--wait", "8")
        address = f"127.0.0.1:{generic_port}"
        if rc:
            print(out)
        check("generic start: CLI launches cfg run without the Java console",
              rc == 0 and common.wait_port(address, 5)
              and not os.path.exists(os.path.join(generic_logs, "console.json"))
              and not os.path.exists(generic_spec["mongo_dir"])
              and not os.path.exists(os.path.join(generic_dir, "config.json")))
    finally:
        stop_rc, _ = cli_run("server", "stop", generic_sid, "--wait", "8")
    exited = os.path.join(generic_dir, "exited.txt")
    check("generic log: foreground stack output is captured in the background server log",
          b"generic server ready" in get(os.path.join(generic_logs, "server.log")))
    check("generic stop: CLI executes cfg stop, waits for exit and clears supervisor status",
          stop_rc == 0 and os.path.isfile(exited) and get(exited) == b"clean"
          and not common.port_up(address) and not LS.status(generic_settings, generic_sid)["running"])
