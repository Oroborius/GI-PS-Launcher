"""Local servers (hosting side), independent of patch sources.

A local server is either
  existing : a server directory you already have, added by path (no repo needed). It is used in
             place: never cloned, built, deleted or rewritten — its config.json is left exactly
             as it is. Ready as soon as the jar, config.json and resources are there.
  built    : built from a patch source's [server] section (`server build --from SOURCE`): the
             server repo (+ resources) is fetched and built into <data>/servers/<id>/server.
Launching the game never needs one (connect to any address); for the local default address the
launcher offers to start the linked one. A patch source and a server can be linked (built from
it, or by the user) for that convenience only.

Launcher-side files of a server live in its home (<data>/servers/<id>; servers migrated from
v3.0 keep <data>/profiles/<id>): logs/ (server.log, console channel, pid file) and mongodb/ (the
MongoDB the launcher starts for a BUILT server, or for an existing one only when the user chose
"new empty database").

An existing server keeps its own database: its MongoDB data dir (detected next to the server —
<server>/../mongodb-data, <server>/mongodb-data, <server>/data/db, ... — or chosen by the user)
is stored in the record (mongo_dbpath) and mongod is started on it, on the port from its
config.json. The launcher never silently creates a new, empty database for an existing server."""
import json, os, re, time, zipfile

from .common import (PATCH_CFG, BuildProgress, ResourceLock, confirm, contained, die,
                     fmt_eta, log, remove_or_die, rmtree)
from .steps import fill, git_fetch, java_major, need_git, run_steps
from . import profiles
from .profiles import host_os, make_id


# ================================================================= inspecting a server dir
def find_jar(server_dir, jar=None):
    if jar:
        p = os.path.join(server_dir, jar)
        if not os.path.isfile(p):
            die(f"{p} does not exist")
        return jar
    jars = sorted(f for f in os.listdir(server_dir) if f.lower().endswith(".jar"))
    pref = [j for j in jars if re.search(r'lunagc|grasscutter', j, re.I)]
    pick = pref if len(pref) == 1 else jars
    if len(pick) != 1:
        die(f"{server_dir}: " + ("no .jar found" if not jars else
            f"several jars ({', '.join(jars)}) — say which one") + " (the server artifact)")
    return pick[0]


def jars_in(server_dir):
    try:
        return sorted(f for f in os.listdir(server_dir) if f.lower().endswith(".jar"))
    except OSError:
        return []


def _config(server_dir):
    try:
        with open(os.path.join(server_dir, "config.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def mongo_port_of(server_dir, default=27017):
    """The MongoDB port an existing server's config.json uses (connectionUri)."""
    try:
        uri = _config(server_dir)["databaseInfo"]["server"]["connectionUri"]
        m = re.match(r'mongodb://(?:[^@/]*@)?(127\.0\.0\.1|localhost):(\d+)', uri)
        return int(m.group(2)) if m else default
    except (KeyError, TypeError):
        return default


MONGO_CANDIDATES = ("../mongodb-data", "mongodb-data", "../mongodb", "mongodb", "data/db",
                    "../data/db", "db", "../db", "mongo", "../mongo", "database", "mongodb/data")


def is_mongo_dbpath(d):
    """A MongoDB data dir (WiredTiger files)."""
    return os.path.isfile(os.path.join(d, "WiredTiger")) or \
        os.path.isfile(os.path.join(d, "WiredTiger.wt"))


def find_mongo_dbpaths(server_dir):
    """MongoDB data dirs next to an existing server (most likely first)."""
    out = []
    for rel in MONGO_CANDIDATES:
        d = os.path.normpath(os.path.join(server_dir, rel))
        if os.path.isdir(d) and is_mongo_dbpath(d) and d not in out:
            out.append(d)
    return out


def check_dbpath(d):
    d = os.path.abspath(os.path.expanduser(d))
    if not os.path.isdir(d):
        die(f"MongoDB data dir {d} does not exist")
    if not is_mongo_dbpath(d):
        die(f"{d} is not a MongoDB data dir (no WiredTiger files) — pick the folder mongod "
            f"was started with (--dbpath)")
    return d


def resources_dir_of(server_dir):
    """config.json folderStructure.resources (LunaGC/Grasscutter), default ./resources/."""
    try:
        rel = _config(server_dir)["folderStructure"]["resources"]
    except (KeyError, TypeError):
        rel = "resources"
    rel = str(rel or "resources")
    return rel if os.path.isabs(rel) else os.path.normpath(os.path.join(server_dir, rel))


def jar_java_major(path):
    """Java major version the jar was compiled for (class file version of its Main-Class, else
    the newest class in the first few hundred entries), or None."""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            main = None
            try:
                for line in z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace").splitlines():
                    if line.startswith("Main-Class:"):
                        main = line.split(":", 1)[1].strip().replace(".", "/") + ".class"
            except KeyError:
                pass
            cands = ([main] if main in names else []) or \
                [n for n in names[:400] if n.endswith(".class") and not n.startswith("META-INF/")]
            best = None
            for n in cands[:50]:
                head = z.read(n)[:8]
                if head[:4] == b"\xca\xfe\xba\xbe":
                    major = int.from_bytes(head[6:8], "big") - 44
                    if 8 <= major <= 99:
                        best = max(best or 0, major)
            return best
    except (OSError, zipfile.BadZipFile, ValueError, KeyError):
        return None


def check_dir(server_dir, artifact, java=None, check_java=True):
    """(problems, notes) for a server directory. Problems keep it from being 'ready'.
    check_java=False skips `java -version` (list refreshes on the GUI thread)."""
    problems, notes = [], []
    if not os.path.isdir(server_dir):
        return [f"{server_dir} does not exist"], notes
    if not artifact or not os.path.isfile(os.path.join(server_dir, artifact)):
        problems.append(f"server jar {artifact or '?'} missing")
    if not os.path.isfile(os.path.join(server_dir, "config.json")):
        problems.append("no config.json (start the server once by hand so it writes one)")
    elif _config(server_dir) is None:
        problems.append("config.json is not valid JSON")
    if not os.path.isdir(resources_dir_of(server_dir)):
        problems.append(f"no resources folder ({resources_dir_of(server_dir)})")
    if not check_java:
        return problems, notes
    jm = java_major()
    if java and (jm is None or jm < java):
        notes.append(f"Java {java}+ not found (have {jm or 'none'}) — the launcher offers to "
                     f"install it when you start the server")
    elif not java and jm is None:
        notes.append("Java not found — the launcher offers to install it when you start the server")
    return problems, notes


# ================================================================= records
def server_dir(settings, sid):
    rec = settings.get_server(sid)
    return rec.get("dir") or os.path.join(settings.server_home(sid), "server")


def server_logs(settings, sid):
    return os.path.join(settings.server_home(sid), "logs")


# Addresses that only reach the host machine itself. A region Ip set to one of these is the
# default (local play / passcode tunnel); anything else is a host's deliberate LAN/VPN/NetBird
# co-op advertise address, which we must not revert.
_LOOPBACK_IPS = frozenset(("", "127.0.0.1", "localhost", "::1", "0.0.0.0"))


def regions_customized(sdir):
    """True when the server's live config.json advertises a non-loopback dispatch region Ip.
    That means the host hand-set a reachable address (LAN/VPN/NetBird) so friends can join over
    the network; such an edit is preserved on restart instead of being reverted to 127.0.0.1 by
    the patch source's config_set. A default/missing config (loopback Ip) returns False."""
    try:
        with open(os.path.join(sdir, "config.json"), encoding="utf-8") as fh:
            live = json.load(fh)
    except (OSError, ValueError):
        return False
    regs = (((live.get("server") or {}).get("dispatch") or {}).get("regions")) or []
    return any((r.get("Ip") or "").strip() not in _LOOPBACK_IPS
               for r in regs if isinstance(r, dict))


def _built_checkout_exists(rec, directory):
    if rec.get("run"):
        return os.path.isdir(directory) and rec.get("status") == "ready"
    return os.path.isfile(os.path.join(directory, rec.get("artifact") or "-"))


def refresh(settings, sid):
    """Re-check the server's directory; updates and returns the record (status ready /
    incomplete / not built)."""
    rec = settings.get_server(sid)
    d = server_dir(settings, sid)
    if rec.get("kind") == "built" and not _built_checkout_exists(rec, d):
        if rec.get("status") == "build failed":
            status, problems = "build failed", rec.get("problems") or ["build failed"]
        else:
            status, problems = "not built", ["not built yet (Build)"]
    elif rec.get("run"):
        status, problems = "ready", []
    else:
        problems, _ = check_dir(d, rec.get("artifact"), check_java=False)
        if rec.get("kind") == "built":       # writes its config.json on first start
            problems = [p for p in problems if not p.startswith("no config.json")]
        status = "ready" if not problems else "incomplete"
    if (status, problems) != (rec.get("status"), rec.get("problems")):
        rec.update(status=status, problems=problems)
        settings.put_server(sid, rec)
    return rec


def resolve_db(sdir, port, mongo_dbpath=None, mongo_new_db=False, interactive_hint=""):
    """(dbpath or None, new_db, note) for an existing server: an explicit dbpath, an explicit
    new database, the one data dir found next to the server, or (nothing found) a MongoDB that
    already runs on its port. Dies when it can't tell (the user has to choose)."""
    if mongo_dbpath and mongo_new_db:
        die("--mongo-dbpath and --mongo-new-db exclude each other")
    if mongo_dbpath:
        return check_dbpath(mongo_dbpath), False, "chosen"
    if mongo_new_db:
        return None, True, "new empty database (your choice)"
    found = find_mongo_dbpaths(sdir)
    if len(found) == 1:
        return found[0], False, "found next to the server"
    if len(found) > 1:
        die(f"several MongoDB data dirs next to {sdir}: {', '.join(found)} — choose one "
            f"({interactive_hint or '--mongo-dbpath DIR'})")
    from .common import port_up
    if port_up(f"127.0.0.1:{port}"):
        return None, False, f"no data dir found; the MongoDB running on port {port} is used"
    die(f"no MongoDB data dir found next to {sdir} (looked for "
        f"{', '.join(MONGO_CANDIDATES[:5])}, ...) and nothing runs on port {port}. Choose the "
        f"server's existing database ({interactive_hint or '--mongo-dbpath DIR'}) or "
        f"explicitly start a new empty one (--mongo-new-db) — the launcher never creates an "
        f"empty database for an existing server on its own")


def add_existing(settings, path, name=None, jar=None, java=None, link=None, mongo_dbpath=None,
                 mongo_new_db=False):
    """Add an existing server directory (used in place). No repo URL is involved. Returns the
    id; the server is 'ready' right away when its jar, config.json and resources are there.
    Its database: mongo_dbpath (chosen), detected next to the server, or mongo_new_db=True
    (an explicit new, empty database)."""
    sdir = os.path.abspath(os.path.expanduser(path))
    if not os.path.isdir(sdir):
        die(f"{sdir} is not a directory")
    for sid, r in settings.servers().items():
        if r.get("dir") and os.path.realpath(r["dir"]) == os.path.realpath(sdir):
            die(f"{sdir} is already local server {sid!r}")
    art = find_jar(sdir, jar)
    detected = jar_java_major(os.path.join(sdir, art))
    java = int(java) if java else detected
    if link:
        settings.get_patch(link)
    problems, notes = check_dir(sdir, art, java)
    port = mongo_port_of(sdir)
    dbpath, new_db, dbnote = resolve_db(sdir, port, mongo_dbpath, mongo_new_db)
    sid = make_id(name or os.path.basename(sdir.rstrip(os.sep)) or "server", settings.servers())
    rec = {"id": sid, "name": name or os.path.basename(sdir.rstrip(os.sep)) or sid,
           "kind": "existing", "home": os.path.join("servers", sid), "dir": sdir,
           "artifact": art, "java": java, "mongo_port": port,
           "mongo_dbpath": dbpath, "mongo_new_db": new_db,
           "config_set": [], "commit": None, "source": link or None, "added": time.time(),
           "status": "ready" if not problems else "incomplete", "problems": problems}
    settings.put_server(sid, rec)
    if link:
        profiles.link_server(settings, link, sid)
    log(f"added local server {sid!r}: {sdir} ({art}"
        + (f", Java {java}+" + (" detected from the jar" if java == detected and detected else "")
           if java else "") + f", MongoDB port {rec['mongo_port']} from its config.json) — "
        + ("ready" if not problems else "incomplete: " + "; ".join(problems)))
    log("database: " + (f"MongoDB data dir {dbpath} ({dbnote})" if dbpath else dbnote))
    for n in notes:
        log("note: " + n)
    return sid


def set_db(settings, sid, mongo_dbpath=None, mongo_new_db=False):
    """Choose the database of an existing server (its MongoDB data dir, or a new empty one)."""
    rec = settings.get_server(sid)
    if rec.get("kind") != "existing":
        die(f"local server {sid!r} is built by the launcher — its database is managed for it")
    from .server import server_status
    if server_status(server_logs(settings, sid))["running"]:
        die(f"local server {sid!r} is running — stop it first")
    if mongo_dbpath and mongo_new_db:
        die("--mongo-dbpath and --mongo-new-db exclude each other")
    rec["mongo_dbpath"] = check_dbpath(mongo_dbpath) if mongo_dbpath else None
    rec["mongo_new_db"] = bool(mongo_new_db)
    settings.put_server(sid, rec)
    log(f"local server {sid!r}: database " + (rec["mongo_dbpath"] or "new empty database in "
                                              + os.path.join(settings.server_home(sid), "mongodb")))
    own = os.path.join(settings.server_home(sid), "mongodb", "data")
    if rec["mongo_dbpath"] and os.path.isdir(own):
        log(f"note: the database an earlier launcher started for it is kept untouched: {own}")


def ensure_db_choice(settings, sid):
    """Before starting an existing server: records from 3.1.x have no database choice (3.1.1
    started an empty MongoDB in the launcher's data dir). Detect the server's own data dir and
    store it; when that is not possible, stop and ask (never create an empty one silently)."""
    rec = settings.get_server(sid)
    if rec.get("kind") != "existing" or "mongo_dbpath" in rec:
        return rec
    port = mongo_port_of(rec["dir"], rec.get("mongo_port") or 27017)
    dbpath, new_db, note = resolve_db(
        rec["dir"], port, interactive_hint=f"Local server tab: Database..., or `server set-db "
                                           f"{sid} --mongo-dbpath DIR`")
    rec.update(mongo_dbpath=dbpath, mongo_new_db=new_db)
    settings.put_server(sid, rec)
    log(f"local server {sid}: database " + (f"{dbpath} ({note})" if dbpath else note) + " — saved")
    own = os.path.join(settings.server_home(sid), "mongodb", "data")
    if dbpath and os.path.isdir(own):
        log(f"note: the empty database launcher 3.1.x started for this server is no longer used "
            f"(kept untouched): {own}")
    return rec


def build_plan(srv, values, osname, keep):
    L = [f"server    : {srv['repo']} @ {srv['ref']} -> {values['server']}"]
    if srv.get("resources_repo"):
        L.append(f"resources : {srv['resources_repo']} @ {srv.get('resources_ref') or 'HEAD'}")
    if srv.get("java"):
        L.append(f"java      : {srv['java']}+")
    for c in srv.get("build") or []:
        L.append(f"  server build (in {values['server']}):  {fill(c, values, osname)}")
    if srv.get("run"):
        L.extend(f"  server run:  {command}" for command in srv["run"])
        L.extend(f"  server stop: {command}" for command in srv.get("stop") or [])
    else:
        L.append(f"  expects  : {srv['artifact']}")
    for path, val in srv.get("config_set") or []:
        L.append(f"  config.json: {'.'.join(path)} = {json.dumps(val)} (applied at server start)")
    if keep:
        L.append("  the server's existing config.json is kept")
    return "\n".join(L)


def build_server(settings, source, name=None, yes=False, sid=None, osname=None, game=None,
                 version=None, force=False):
    """Build (or rebuild) the server described by patch source `source`'s [server] section.
    A server previously built from the same source is rebuilt in place (config.json kept).
    game/version: the install it is for — its content hash is checked against the patch
    source's [client:<version>] content_hash (a warning, Continue/Cancel).
    One job at a time: the patch source and the server are locked while it runs; the patch
    source must be installed (its repo cloned) first.
    force=False (the Update flow): a server already built at the commit to build is left alone
    ("already up to date at <sha>"); explicit Build / Rebuild passes force=True."""
    import contextlib
    need_git()
    prec = settings.get_patch(source)
    if prec.get("status") != "installed":
        die(f"patch source {source!r} is not installed yet — install it first (Patches tab: "
            f"Install patch, or `patch-source install {source}`); its repo is cloned then")
    with contextlib.ExitStack() as stack:
        stack.enter_context(ResourceLock(settings.patch_dir(source), "building a server",
                                         "patch source"))
        return _build_server(settings, source, name, yes, sid, osname, game, version, stack, force)


def _build_server(settings, source, name, yes, sid, osname, game, version, stack, force=False):
    osname = osname or host_os()
    prec = settings.get_patch(source)
    if game and version:
        profiles.confirm_hashes(settings, prec.get("name") or source,
                                profiles.rec_hashes(prec, version), game, version, yes)
    srv = profiles.server_cfg_of(prec.get("server_cfg"))
    if srv is None:
        srv = profiles.source_cfg(settings, source)["server"]
    if not srv:
        die(f"patch source {source!r} has no [server] section in its {PATCH_CFG} — nothing to "
            f"build (add an existing server directory instead)")
    servers = settings.servers()
    if sid is None:
        same = [k for k, r in sorted(servers.items())
                if r.get("kind") == "built" and r.get("source") == source]
        sid = same[0] if same else None
    if sid is not None:
        old = settings.get_server(sid)
        if old.get("kind") != "built":
            die(f"local server {sid!r} is an existing directory — it is never rebuilt")
        from .server import server_status
        if server_status(server_logs(settings, sid))["running"]:
            die(f"local server {sid!r} is running — stop it before rebuilding")
    else:
        old = None
        sid = make_id(name or prec.get("name") or source, servers)
        settings.put_server(sid, {"id": sid, "name": name or prec.get("name") or sid,
                                  "kind": "built", "home": os.path.join("servers", sid),
                                  "dir": None, "artifact": srv["artifact"], "java": srv.get("java"),
                                  "mongo_port": srv.get("mongo_port"), "config_set": [],
                                  "run": srv.get("run"), "stop": srv.get("stop"),
                                  "commit": None, "source": source, "added": time.time(),
                                  "status": "not built", "problems": ["not built yet (Build)"]})
    home = settings.server_home(sid)
    stack.enter_context(ResourceLock(home, "build", "local server"))
    try:
        return _build_locked(settings, source, srv, sid, old, home, osname, yes, force)
    except BaseException as e:
        try:
            rec = settings.get_server(sid)
            if rec.get("status") != "ready" or not _built_checkout_exists(
                    rec, server_dir(settings, sid)):
                rec.update(status="build failed",
                           problems=[("cancelled" if str(e) == "cancelled" else
                                      "build failed: " + str(e).splitlines()[0][:200])
                                     + " — Build again, or Remove"],
                           last_error=str(e)[-2000:])
                settings.put_server(sid, rec)
        except (SystemExit, Exception):
            pass
        raise


def up_to_date(settings, source, srv, sid, old):
    """The commit the server is already built at when building again would change nothing
    (same server commit, resources ref and patch-source commit, checkout still there), else None."""
    if not old or old.get("status") != "ready" or not old.get("commit"):
        return None
    if not _built_checkout_exists(old, server_dir(settings, sid)):
        return None
    if old.get("resources_ref") != srv.get("resources_ref") or \
            old.get("source_commit") != settings.get_patch(source).get("commit"):
        return None
    from .steps import remote_commits
    return old["commit"] if old["commit"].lower() in {
        h.lower() for h in remote_commits(srv["repo"], srv["ref"])} else None


def _build_locked(settings, source, srv, sid, old, home, osname, yes, force=False):
    target = server_dir(settings, sid)
    prepo = profiles.pdir(settings, source, "repo")
    values = {"server": target, "install": home, "stage": os.path.join(home, "stage"),
              "repo": prepo, "game": "", "tools": profiles.pdir(settings, source, "tools")}
    keep = not srv.get("run") and os.path.isfile(os.path.join(target, "config.json"))
    if not force:
        same = up_to_date(settings, source, srv, sid, old)
        if same:
            log(f"local server {sid!r} already up to date at {same[:12]}")
            return sid
    from .deps import ensure
    need = []
    if srv.get("java") and srv.get("build"):
        need.append("jdk")                     # gradle needs javac, not just a JRE
    if any(re.match(r'\s*(sh -c .*)?curl\b', c) for c in srv.get("build") or []):
        need.append("curl")
    ensure(need, settings.data_dir, java=srv.get("java"), yes=yes,
           what=f"building local server {sid}")
    if not confirm("Build this server?", yes, build_plan(srv, values, osname, keep)):
        log("aborted; nothing was built")
        if old is None:
            settings.del_server(sid)
        return None
    if srv.get("java") and srv.get("build"):
        jm = java_major()
        if jm is None or jm < srv["java"]:
            from .server import java_hint
            die(f"java {srv['java']}+ is required to build the server, found {jm} "
                f"({java_hint(srv['java'])})")
    rec0 = settings.get_server(sid)
    bp = BuildProgress(build_stages(srv, values, osname), build_weights(rec0, srv, values, osname))
    stats = rec0.get("build_stats") or {}
    bp.expected_tasks = int(stats.get("gradle_tasks") or DEFAULT_GRADLE_TASKS)
    with bp:
        scommit = _build_steps(settings, source, srv, sid, home, target, values, osname, keep,
                               bp)
    stats = {"stages": bp.durations, "gradle_tasks": bp.tasks or stats.get("gradle_tasks"),
             "secs": round(sum(bp.durations.values()), 1)}
    rec = settings.get_server(sid)
    rec["build_stats"] = stats
    settings.put_server(sid, rec)
    log(f"local server {sid!r} built at {scommit[:12]} ({target}) in {fmt_eta(stats['secs'])}"
        + (f", {bp.tasks} gradle tasks" if bp.tasks else ""))
    return sid


DEFAULT_GRADLE_TASKS = 10           # gradle `> Task` lines expected before a server's first build


def build_stages(srv, values, osname):
    """The stages a build of `srv` goes through: [(key, name)] (absent ones left out)."""
    from .steps import GRADLE_RE
    cmds = [fill(c, values, osname) for c in srv.get("build") or []]
    st = [("server", None)]
    if srv.get("resources_repo"):
        st.append(("resources", None))
    if any(not GRADLE_RE.search(c) for c in cmds):
        st.append(("steps", None))
    if any(GRADLE_RE.search(c) for c in cmds):
        st.append(("gradle", None))
    st.append(("finish", None))
    return st


def build_weights(rec, srv, values, osname):
    """Stage weights: the measured stage durations of this server's last build when it had the
    same stages (min 1 s each), else the defaults (common.BUILD_WEIGHTS)."""
    durs = ((rec or {}).get("build_stats") or {}).get("stages") or {}
    keys = [k for k, _ in build_stages(srv, values, osname)]
    if keys and all(isinstance(durs.get(k), (int, float)) for k in keys):
        return {k: max(float(durs[k]), 1.0) for k in keys}
    return None


def log_changes(target, old, new):
    """Log the commit subjects between the previously built commit and the new one."""
    from .steps import _git, commit_subjects
    if not old:                       # first build: keep a little history for the version report
        try:
            _git(target, ["fetch", "-q", "--no-tags", "--depth", "30", "origin", "HEAD"])
        except Exception:
            pass
    if not old or old.lower() == (new or "").lower():
        return
    try:
        lines = commit_subjects(target, old)
    except Exception:
        lines = None
    if lines:
        log(f"changes since {old[:12]} ({len(lines)} shown):")
        for ln in lines:
            log(f"  {ln}")


def _build_steps(settings, source, srv, sid, home, target, values, osname, keep, bp):
    keep_cfg = None
    os.makedirs(home, exist_ok=True)
    if keep:
        keep_cfg = os.path.join(home, "config.json.keep")
        import shutil
        shutil.copy2(os.path.join(target, "config.json"), keep_cfg)
    bp.start("server", f"{srv['repo']} @ {srv['ref']}")
    rec = settings.get_server(sid)
    if rec.get("run") and rec.get("status") == "ready":
        rec.update(status="not built")
        settings.put_server(sid, rec)
    old_commit = rec.get("commit") if _built_checkout_exists(rec, target) else None
    remove_or_die(target, f"the old server checkout {target}")
    log(f"fetching server {srv['repo']} @ {srv['ref']}")
    scommit = git_fetch(srv["repo"], srv["ref"], target, "server")
    log_changes(target, old_commit, scommit)
    if srv.get("resources_repo"):
        bp.start("resources", srv["resources_repo"])
        rdir = contained(target, srv.get("resources_dir") or "resources", "resources_dir")
        if os.path.exists(rdir):
            if os.listdir(rdir):
                die(f"{rdir} already exists in the server checkout")
            os.rmdir(rdir)
        log(f"fetching resources {srv['resources_repo']}")
        git_fetch(srv["resources_repo"], srv.get("resources_ref"), rdir, "resources")
    os.makedirs(values["stage"], exist_ok=True)
    run_steps(srv.get("build") or [], target, values, osname, "server")
    bp.start("finish", "finishing the build" if srv.get("run") else "checking the artifact")
    rmtree(values["stage"])
    if not srv.get("run"):
        art = contained(target, srv["artifact"], "artifact")
        if not os.path.isfile(art):
            die(f"server build did not produce {art}")
    if keep_cfg:
        import shutil
        shutil.copy2(keep_cfg, os.path.join(target, "config.json"))
        os.remove(keep_cfg)
        log("kept the server's existing config.json")
    rec = settings.get_server(sid)
    mongo_port = srv.get("mongo_port")
    if not srv.get("run") and not rec.get("run"):
        mongo_port = rec.get("mongo_port") or mongo_port
    rec.update(artifact=srv["artifact"], java=srv.get("java"), commit=scommit,
               run=srv.get("run"), stop=srv.get("stop"), mongo_port=mongo_port,
               config_set=[[list(p), v] for p, v in srv.get("config_set") or []],
               source=source, resources_ref=srv.get("resources_ref"),
               source_commit=settings.get_patch(source).get("commit"), status="ready", problems=[], built=time.time(), last_error=None)
    settings.put_server(sid, rec)
    if not settings.get_patch(source).get("server_id"):
        profiles.link_server(settings, source, sid)
    bp.finish()
    return scommit


def remove_server(settings, sid):
    """Forget a local server. Built: its checkout, logs and MongoDB data are deleted. Existing:
    the server directory is never touched; the launcher's logs go, and MongoDB data the
    launcher kept for it (if any) is left in place and reported."""
    rec = settings.get_server(sid)
    from .server import server_status
    if server_status(server_logs(settings, sid))["running"]:
        die(f"local server {sid!r} is running — stop it first")
    home = settings.server_home(sid)
    with ResourceLock(home, "remove", "local server"):
        remove_or_die(os.path.join(home, "logs"), "the server's logs")
        mdir = os.path.join(home, "mongodb")
        if rec.get("kind") == "built":
            # also after a failed/cancelled build: whatever is left of the checkout goes
            for d in ("server", "server.gipsl-new", "stage", "mongodb"):
                remove_or_die(os.path.join(home, d), f"{d} of local server {sid}")
            for f in ("config.json.keep",):
                try:
                    os.remove(os.path.join(home, f))
                except OSError:
                    pass
        elif os.path.isdir(mdir):
            log(f"kept the MongoDB data the launcher ran for this server: {mdir}")
    try:
        os.rmdir(home)
    except OSError:
        pass
    settings.del_server(sid)
    log(f"removed local server {sid!r}" + (f" ({rec['dir']} itself is untouched)"
                                           if rec.get("kind") == "existing" else ""))


def config_overrides_pairs(rec):
    """Per-server config edits made in the launcher's config editor (gipsl.serverconfig), stored on
    the server record as config_overrides. Applied LAST in server_spec so they win over the patch
    source's config_set and are never reverted on restart — same idea as the Quest Mode toggle."""
    return [(tuple(p), v) for p, v in (rec.get("config_overrides") or [])]


def server_spec(settings, sid):
    """What server.serve() needs."""
    rec = settings.get_server(sid)
    home = settings.server_home(sid)
    logs, mongo_dir = os.path.join(home, "logs"), os.path.join(home, "mongodb")
    # Per-server Quest Mode override (toggled in the Local server tab). Appended last so it wins over
    # the patch source's patcher.cfg default. None = leave the source/config.json default alone.
    _q = rec.get("questing_enabled")
    quest_cs = ([] if _q is None
                else [(["server", "game", "gameOptions", "questing", "enabled"], bool(_q))])
    # Same for the Seamless Co-op checkbox.
    _cq = rec.get("coop_quests")
    if _cq is not None:
        quest_cs.append((["server", "game", "gameOptions", "questing", "coop"], bool(_cq)))
    _sl = rec.get("shared_loot")
    if _sl is not None:
        quest_cs.append((["server", "game", "gameOptions", "questing", "sharedLoot"], bool(_sl)))
    _hq = rec.get("host_quests")
    if _hq is not None:
        quest_cs.append((["server", "game", "gameOptions", "questing", "hostQuests"], bool(_hq)))
    _ft = rec.get("full_teams")
    if _ft is not None:
        quest_cs.append((["server", "game", "gameOptions", "questing", "fullTeams"], bool(_ft)))
    if rec.get("kind") == "built" and rec.get("status") == "not built":
        die(f"local server {sid!r} is not built yet (Local server tab: Build, or "
            f"`server build --from {rec.get('source') or 'SOURCE'}`)")
    if rec.get("kind") == "existing":
        return {"dir": rec["dir"], "artifact": rec["artifact"], "java": rec.get("java"),
                "mongo_port": mongo_port_of(rec["dir"], rec.get("mongo_port") or 27017),
                "config_set": config_overrides_pairs(rec) + quest_cs, "external": True,
                "logs": logs, "mongo_dir": mongo_dir,
                "mongo_dbpath": rec.get("mongo_dbpath"),
                "mongo_new_db": bool(rec.get("mongo_new_db")),
                "mongo_choice": "mongo_dbpath" in rec, "on_mongo_port": None}

    def on_port(port):
        r = settings.get_server(sid)
        r["mongo_port"] = port
        settings.put_server(sid, r)
        log(f"MongoDB port {port} saved to local server {sid}")
    if rec.get("run"):
        directory = server_dir(settings, sid)
        if not _built_checkout_exists(rec, directory):
            die(f"local server {sid!r} needs a successful build")
        return {"dir": directory, "run": rec["run"], "stop": rec.get("stop"),
                "mongo_port": rec.get("mongo_port"), "logs": logs, "mongo_dir": mongo_dir}

    # Settings from the linked patch source's current patcher.cfg win over the copy taken at build
    # time, so `patch-source update` alone delivers new config_set lines (e.g. account.autoCreate).
    config_set = rec.get("config_set") or []
    src = rec.get("source")
    if src and src in settings.patch_sources():
        latest = (settings.get_patch(src).get("server_cfg") or {}).get("config_set")
        if latest:
            config_set = latest
    # Keep a host's co-op advertise address: if config.json already points the dispatch region
    # at a reachable (non-loopback) address, drop the patch source's `server.dispatch.regions`
    # override so it isn't reverted to 127.0.0.1 every restart. Default installs are unaffected.
    if regions_customized(server_dir(settings, sid)):
        kept = [(p, v) for p, v in config_set if list(p)[:3] != ["server", "dispatch", "regions"]]
        if len(kept) != len(config_set):
            log(f"local server {sid}: keeping your custom dispatch region (co-op advertise "
                f"address) — the patch source's 127.0.0.1 default is not re-applied")
        config_set = kept
    return {"dir": server_dir(settings, sid), "artifact": rec["artifact"], "java": rec.get("java"),
            "mongo_port": rec.get("mongo_port") or 27017,
            "config_set": [(p, v) for p, v in config_set] + config_overrides_pairs(rec) + quest_cs,
            "logs": logs, "mongo_dir": mongo_dir, "on_mongo_port": on_port}


def version_report(settings, sid, limit=8):
    """Lines for the UI/CLI: launcher version, the server commit it was built at, and the most
    recent commit subjects of that checkout (offline; whatever history the clone has)."""
    from . import __version__
    rec = settings.get_server(sid)
    lines = [f"launcher v{__version__}"]
    c = rec.get("commit")
    lines.append(f"server {sid}: " + (f"built at {c[:12]}" if c else "not built from a repo"))
    d = server_dir(settings, sid)
    if c and os.path.isdir(os.path.join(d, ".git")):
        from .steps import _git
        r = _git(d, ["log", "--format=%h %s", "-n", str(limit)])
        if r.returncode == 0 and r.stdout.strip():
            lines.append("recent changes:")
            lines.extend("  " + x for x in r.stdout.splitlines())
    return lines


def status(settings, sid):
    from .server import server_status
    return server_status(server_logs(settings, sid))


def pick_server(settings, patch=None):
    """The local server meant for a launch to the local default address: the one linked to the
    patch source, else the only one, else the last used; None when there is none."""
    servers = settings.servers()
    if not servers:
        return None
    if patch:
        try:
            sid = settings.get_patch(patch).get("server_id")
        except SystemExit:
            sid = None
        if sid in servers:
            return sid
    if len(servers) == 1:
        return next(iter(servers))
    last = settings["last"].get("server")
    if last in servers:
        return last
    return sorted(servers)[0]


def needed_java(settings):
    js = [r.get("java") for r in settings.servers().values()]
    js = [int(j) for j in js if j]
    return max(js) if js else None
