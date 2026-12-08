"""Launch flow (CLI `run`, and what the GUI's Launch button runs as a background process):
check compatibility -> ensure patch state -> dispatch -> client.

A launch needs only a game version, a patch source and a dispatch address. It never requires a
local server: a remote address gets the local forwarder; the local default address
(127.0.0.1:8088) is used as it is. Only when that default is targeted, nothing listens there yet
and a local server is configured does the launcher OFFER to start it first
("Start local server first? Yes / No, connect anyway") — the GUI asks in its preflight job, the
CLI on a terminal (or --start-server / --no-start-server)."""
import os, subprocess, sys, time
from .common import popen_hidden

from . import library, localservers, patchstate, profiles
from .cfg import dispatch_is_listen, parse_dispatch
from .common import check_cancel, confirm, ctx, die, internal_cmd, log, port_up, wait_port
from .server import CONSOLE_FILE, read_server_pidfile, server_listen, server_status, spawn_detached

START_LABELS = ("Yes, start it", "No, connect anyway")


def child_env(settings):
    """Children (detached server, launch) must use the same settings/data dirs."""
    return dict(os.environ, GIPSL_CONFIG_DIR=os.path.dirname(settings.path),
                GIPSL_DATA_DIR=settings.data_dir)


def start_local_server(settings, sid, wait=300):
    """Start the local server supervisor in the background and return its dispatch address.

    For generic stacks the address comes from launcher settings.
    """
    localservers.ensure_db_choice(settings, sid)
    spec = localservers.server_spec(settings, sid)
    from .deps import ensure
    generic = bool(spec.get("run"))
    mongo_up = spec.get("external") and port_up(f"127.0.0.1:{spec['mongo_port']}")
    need = [] if generic else ["java"]
    if spec.get("mongo_port") and not mongo_up:
        need.append("mongod")
    ensure(need, settings.data_dir, java=spec.get("java"), what="the local server")
    listen = settings["listen"]
    already_listening = False
    if not generic:
        listen = server_listen(spec["dir"], listen)
        cfgjson = os.path.join(spec["dir"], "config.json")
        already_listening = os.path.isfile(cfgjson) and port_up(listen)
    if server_status(spec["logs"])["running"] or already_listening:
        log(f"local server already running ({listen})")
        return listen
    os.makedirs(spec["logs"], exist_ok=True)
    logf = os.path.join(spec["logs"], "server.log")
    if generic:
        pidf = os.path.join(spec["logs"], "run-server.pid")
        previous = read_server_pidfile(pidf)
    else:
        try:
            os.remove(os.path.join(spec["logs"], CONSOLE_FILE))     # stale: we wait for a new one
        except OSError:
            pass
    p = spawn_detached(["run-server", "--server", sid], logf, env=child_env(settings))
    settings["last"]["server"] = sid
    settings.save()
    log(f"local server {sid} starting in the background (pid {p.pid}, log {logf})")
    if not wait:
        return listen
    end = time.monotonic() + wait
    if generic:
        while time.monotonic() < end:
            # A packaged launcher can start the supervisor in a child of the spawned process.
            current = read_server_pidfile(pidf)
            if current[0] and current != previous and server_status(spec["logs"])["running"]:
                return listen
            if p.poll() is not None:
                break
            check_cancel()
            time.sleep(0.2)
        die(f"the server supervisor stopped or timed out — see {logf}")
    # the port is only known once the supervisor has applied config.json and started the
    # server (it then opens the console channel)
    while not os.path.isfile(os.path.join(spec["logs"], CONSOLE_FILE)):
        if p.poll() is not None or time.monotonic() > end:
            die(f"the server supervisor stopped or timed out — see {logf}")
        check_cancel()
        time.sleep(0.2)
    listen = server_listen(spec["dir"], settings["listen"])
    if not wait_port(listen, max(end - time.monotonic(), 1), p):
        die(f"server did not open {listen} within {wait}s — see {logf}")
    log(f"server up on {listen}")
    return listen


def target(settings, pid, dispatch=None):
    """The parsed dispatch address of a launch (default: the patch source's dispatch_default)."""
    rec = settings.get_patch(pid)
    return parse_dispatch(dispatch or rec.get("dispatch_default") or settings["listen"], "dispatch")


def server_offer(settings, pid, d, server=None):
    """The local server to OFFER starting before a launch to `d`, or None: only for the local
    default address, when nothing listens there yet and a local server is configured but not
    running."""
    listen = settings["listen"]
    if not dispatch_is_listen(d, listen) or port_up(listen):
        return None
    sid = server or localservers.pick_server(settings, pid)
    if not sid:
        return None
    if localservers.status(settings, sid)["running"]:
        return None
    return sid


def offer_start(settings, pid, d, start_server=None, server=None, wait=300):
    """Ask (or follow start_server True/False) whether to start the local server first; start
    it on Yes. Returns the started server id or None. Never required for a launch."""
    sid = server_offer(settings, pid, d, server)
    if sid is None:
        if dispatch_is_listen(d, settings["listen"]) and not port_up(settings["listen"]) \
                and not settings.servers():
            log(f"no local server configured — launching against {d['url']} as it is "
                f"(start your server there, or pick another address)")
        return None
    rec = settings.get_server(sid)
    if start_server is None and ctx() is None and not (sys.stdin is not None and sys.stdin.isatty()):
        log(f"local server {sid} is not running; not starting it (no terminal to ask — pass "
            f"--start-server to start it first)")
        start_server = False
    if start_server is None:
        start_server = confirm(
            "Start local server first?", False,
            f"Nothing listens on {settings['listen']} (the server address you chose).\n"
            f"Local server '{rec.get('name') or sid}' [{sid}] is configured but not running.\n\n"
            f"Yes: start it in the background, then launch the game.\n"
            f"No: launch anyway (e.g. you start a server yourself).", START_LABELS)
    if not start_server:
        log(f"not starting local server {sid} — connecting to {d['url']} anyway")
        return None
    end = time.monotonic() + wait
    listen = start_local_server(settings, sid, wait)
    if rec.get("run") and wait and not wait_port(listen, max(end - time.monotonic(), 1)):
        die(f"server did not open {listen} within {wait}s — see its server log")
    return sid


def preflight(settings, version, pid, dispatch=None, osname=None, start_server=None, server=None,
              wait=300, yes=False):
    """Everything a launch needs that may require the user's consent (the content-hash
    warning, the start-the-local-server offer, dependency installs), run in the foreground job
    before the detached `run` process is started (which then gets --hash-ok). Returns the
    started local server's id (or None)."""
    from .deps import ensure
    osname = osname or profiles.host_os()
    rec = settings.get_patch(pid)
    d = target(settings, pid, dispatch)
    game = library.game_dir(settings, version)
    library.require_complete(settings, game)
    ver = library.version_of(settings, game)
    profiles.confirm_hashes(settings, rec.get("name") or pid, profiles.rec_hashes(rec, ver), game,
                            ver, yes)
    need = []
    if osname == "linux":
        tools = profiles.pdir(settings, pid, "tools")
        if not os.path.isfile(os.path.join(tools, "bin", "hostredirect.so")):
            need.append("gcc")
        # the security-file stand-in runs in the launcher's own Python (python_cmd)
    ensure(need, settings.data_dir, what="this launch")
    return offer_start(settings, pid, d, start_server, server, wait)


def forwarder_cmd(settings, listen, d):
    cmd = internal_cmd("forwarder", "--listen", listen, "--target", d["url"])
    if d["scheme"] == "https":
        if not settings["tls_verify"]:
            cmd.append("--insecure")
        elif settings["tls_cafile"]:
            cmd += ["--cafile", settings["tls_cafile"]]
    return cmd


def launch(settings, version, pid, dispatch=None, dry_run=False, wait=300, osname=None,
           start_server=None, server=None, yes=False, hash_ok=False):
    """start_server: None = offer (terminal only; no terminal = No), True/False = decided (the
    GUI decides in preflight and passes False here). server: which local server to offer.
    yes: continue past a content-hash warning; hash_ok: the check was done already (GUI
    preflight)."""
    osname = osname or profiles.host_os()
    game = library.game_dir(settings, version)
    library.require_complete(settings, game)
    rec = settings.get_patch(pid)
    ver = library.version_of(settings, game)
    ok, why = profiles.rec_compat(rec, game, ver)
    for w in why:
        log(w)
    if not ok:
        die(f"patch source {pid!r} is not compatible with the {ver} install at {game}")
    if not hash_ok:
        profiles.confirm_hashes(settings, rec.get("name") or pid, profiles.rec_hashes(rec, ver),
                                game, ver, yes)
    listen = settings["listen"]
    d = target(settings, pid, dispatch)
    # patch on launch: the source's files in, anything else back to stock
    patchstate.ensure_state(game, pid, profiles.patch_files(settings, pid, osname))
    procs = []
    try:
        if not dispatch_is_listen(d, listen):
            if port_up(listen):
                die(f"{listen} is already in use (local server running? stop it first) — the "
                    f"forwarder to {d['url']} needs it")
            cmd = forwarder_cmd(settings, listen, d)
            log(f"forwarder {listen} -> {d['url']}")
            p = popen_hidden(cmd, stdin=subprocess.DEVNULL)
            procs.append(p)
            if not wait_port(listen, 10, p):
                die("forwarder did not come up")
        else:
            offer_start(settings, pid, d, start_server, server, wait)
            if not port_up(listen):
                log(f"WARNING: nothing listens on {listen} yet — the game will retry; start "
                    f"your server there")
        logs = profiles.client_logs(settings, pid)
        os.makedirs(logs, exist_ok=True)
        mods = None
        if (settings["mods"] or {}).get("enabled") and not dry_run:
            from . import mods as mods_mod
            mods = mods_mod.launch_info(settings.data_dir)      # None (+ a warning) on failure
            if mods:
                mods["delay"] = mods_mod.helper_delay(settings["mods"])
        if osname == "linux":
            from .runtime_linux import launch_linux
            rt = dict(profiles.linux_runtime(settings, pid))
            fps = int(settings["fps_unlock"] or 0)
            if fps > 0 and not dry_run:
                from .runtime_linux import ensure_fpsunlock
                rt.update(fps_unlock=fps, fpsunlock_exe=ensure_fpsunlock(settings.data_dir))
            rt.update(mods=mods)
            rc = launch_linux(game, rt, procs, logs, dry_run)
        else:
            from .runtime_windows import launch_windows
            rc = launch_windows(game, dry_run, mods=mods, procs=procs)
        return rc
    except KeyboardInterrupt:
        return 130
    finally:
        from .server import stop_proc
        for p in procs:
            stop_proc(p)
