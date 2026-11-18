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
MongoDB the launcher starts when none is running on the server's port)."""
import json, os, re, time, zipfile

from .common import PATCH_CFG, confirm, contained, die, log, rmtree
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


def refresh(settings, sid):
    """Re-check the server's directory; updates and returns the record (status ready /
    incomplete / not built)."""
    rec = settings.get_server(sid)
    d = server_dir(settings, sid)
    if rec.get("kind") == "built" and not os.path.isfile(os.path.join(d, rec.get("artifact") or "-")):
        status, problems = "not built", ["not built yet (Build)"]
    else:
        problems, _ = check_dir(d, rec.get("artifact"), check_java=False)
        if rec.get("kind") == "built":       # writes its config.json on first start
            problems = [p for p in problems if not p.startswith("no config.json")]
        status = "ready" if not problems else "incomplete"
    if (status, problems) != (rec.get("status"), rec.get("problems")):
        rec.update(status=status, problems=problems)
        settings.put_server(sid, rec)
    return rec


def add_existing(settings, path, name=None, jar=None, java=None, link=None):
    """Add an existing server directory (used in place). No repo URL is involved. Returns the
    id; the server is 'ready' right away when its jar, config.json and resources are there."""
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
    sid = make_id(name or os.path.basename(sdir.rstrip(os.sep)) or "server", settings.servers())
    rec = {"id": sid, "name": name or os.path.basename(sdir.rstrip(os.sep)) or sid,
           "kind": "existing", "home": os.path.join("servers", sid), "dir": sdir,
           "artifact": art, "java": java, "mongo_port": mongo_port_of(sdir),
           "config_set": [], "commit": None, "source": link or None, "added": time.time(),
           "status": "ready" if not problems else "incomplete", "problems": problems}
    settings.put_server(sid, rec)
    if link:
        profiles.link_server(settings, link, sid)
    log(f"added local server {sid!r}: {sdir} ({art}"
        + (f", Java {java}+" + (" detected from the jar" if java == detected and detected else "")
           if java else "") + f", MongoDB port {rec['mongo_port']} from its config.json) — "
        + ("ready" if not problems else "incomplete: " + "; ".join(problems)))
    for n in notes:
        log("note: " + n)
    return sid


def build_plan(srv, values, osname, keep):
    L = [f"server    : {srv['repo']} @ {srv['ref']} -> {values['server']}"]
    if srv.get("resources_repo"):
        L.append(f"resources : {srv['resources_repo']} @ {srv.get('resources_ref') or 'HEAD'}")
    if srv.get("java"):
        L.append(f"java      : {srv['java']}+")
    for c in srv.get("build") or []:
        L.append(f"  server build (in {values['server']}):  {fill(c, values, osname)}")
    L.append(f"  expects  : {srv['artifact']}")
    for path, val in srv.get("config_set") or []:
        L.append(f"  config.json: {'.'.join(path)} = {json.dumps(val)} (applied at server start)")
    if keep:
        L.append("  the server's existing config.json is kept")
    return "\n".join(L)


def build_server(settings, source, name=None, yes=False, sid=None, osname=None):
    """Build (or rebuild) the server described by patch source `source`'s [server] section.
    A server previously built from the same source is rebuilt in place (config.json kept)."""
    need_git()
    osname = osname or host_os()
    prec = settings.get_patch(source)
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
                                  "commit": None, "source": source, "added": time.time(),
                                  "status": "not built", "problems": ["not built yet (Build)"]})
    home = settings.server_home(sid)
    target = server_dir(settings, sid)
    prepo = profiles.pdir(settings, source, "repo")
    values = {"server": target, "install": home, "stage": os.path.join(home, "stage"),
              "repo": prepo, "game": "", "tools": profiles.pdir(settings, source, "tools")}
    keep = os.path.isfile(os.path.join(target, "config.json"))
    from .deps import ensure
    need = []
    if srv.get("java") and srv.get("build"):
        need.append("jdk")                     # gradle needs javac, not just a JRE
    if any(c.lstrip().startswith(("python ", "python3 ")) for c in srv.get("build") or []):
        need.append("python")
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
    keep_cfg = None
    os.makedirs(home, exist_ok=True)
    if keep:
        keep_cfg = os.path.join(home, "config.json.keep")
        import shutil
        shutil.copy2(os.path.join(target, "config.json"), keep_cfg)
    rmtree(target)
    log(f"fetching server {srv['repo']} @ {srv['ref']}")
    scommit = git_fetch(srv["repo"], srv["ref"], target)
    if srv.get("resources_repo"):
        rdir = contained(target, srv.get("resources_dir") or "resources", "resources_dir")
        if os.path.exists(rdir):
            if os.listdir(rdir):
                die(f"{rdir} already exists in the server checkout")
            os.rmdir(rdir)
        log(f"fetching resources {srv['resources_repo']}")
        git_fetch(srv["resources_repo"], srv.get("resources_ref"), rdir)
    os.makedirs(values["stage"], exist_ok=True)
    run_steps(srv.get("build") or [], target, values, osname, "server")
    rmtree(values["stage"])
    art = contained(target, srv["artifact"], "artifact")
    if not os.path.isfile(art):
        die(f"server build did not produce {art}")
    if keep_cfg:
        import shutil
        shutil.copy2(keep_cfg, os.path.join(target, "config.json"))
        os.remove(keep_cfg)
        log("kept the server's existing config.json")
    rec = settings.get_server(sid)
    rec.update(artifact=srv["artifact"], java=srv.get("java"), commit=scommit,
               mongo_port=rec.get("mongo_port") or srv.get("mongo_port"),
               config_set=[[list(p), v] for p, v in srv.get("config_set") or []],
               source=source, status="ready", problems=[], built=time.time())
    settings.put_server(sid, rec)
    if not settings.get_patch(source).get("server_id"):
        profiles.link_server(settings, source, sid)
    log(f"local server {sid!r} built at {scommit[:12]} ({target})")
    return sid


def remove_server(settings, sid):
    """Forget a local server. Built: its checkout, logs and MongoDB data are deleted. Existing:
    the server directory is never touched; the launcher's logs go, and MongoDB data the
    launcher kept for it (if any) is left in place and reported."""
    rec = settings.get_server(sid)
    from .server import server_status
    if server_status(server_logs(settings, sid))["running"]:
        die(f"local server {sid!r} is running — stop it first")
    home = settings.server_home(sid)
    rmtree(os.path.join(home, "logs"))
    mdir = os.path.join(home, "mongodb")
    if rec.get("kind") == "built":
        rmtree(os.path.join(home, "server"))
        rmtree(os.path.join(home, "stage"))
        rmtree(mdir)
    elif os.path.isdir(mdir):
        log(f"kept the MongoDB data the launcher ran for this server: {mdir}")
    try:
        os.rmdir(home)
    except OSError:
        pass
    settings.del_server(sid)
    log(f"removed local server {sid!r}" + (f" ({rec['dir']} itself is untouched)"
                                           if rec.get("kind") == "existing" else ""))


def server_spec(settings, sid):
    """What server.serve() needs."""
    rec = settings.get_server(sid)
    home = settings.server_home(sid)
    logs, mongo_dir = os.path.join(home, "logs"), os.path.join(home, "mongodb")
    if rec.get("kind") == "built" and rec.get("status") == "not built":
        die(f"local server {sid!r} is not built yet (Local server tab: Build, or "
            f"`server build --from {rec.get('source') or 'SOURCE'}`)")
    if rec.get("kind") == "existing":
        return {"dir": rec["dir"], "artifact": rec["artifact"], "java": rec.get("java"),
                "mongo_port": mongo_port_of(rec["dir"], rec.get("mongo_port") or 27017),
                "config_set": [], "external": True, "logs": logs, "mongo_dir": mongo_dir,
                "on_mongo_port": None}

    def on_port(port):
        r = settings.get_server(sid)
        r["mongo_port"] = port
        settings.put_server(sid, r)
        log(f"MongoDB port {port} saved to local server {sid}")
    return {"dir": server_dir(settings, sid), "artifact": rec["artifact"], "java": rec.get("java"),
            "mongo_port": rec.get("mongo_port") or 27017,
            "config_set": [(p, v) for p, v in rec.get("config_set") or []],
            "logs": logs, "mongo_dir": mongo_dir, "on_mongo_port": on_port}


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
