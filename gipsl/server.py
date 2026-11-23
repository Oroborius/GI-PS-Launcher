"""Local server supervision for foreground shell commands and Java jars.

Both use PID and stop files. Java servers also get config.json edits and a console
channel connected to a persistent stdin pipe.
"""
import json, os, platform, re, secrets, shutil, signal, socket, subprocess, sys, threading, time
from .common import (CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW, popen_hidden, run_hidden)

from .common import contained, die, kill_tree_windows, log, popen_flags, port_up, self_cmd, wait_port
from .steps import java_major

CONSOLE_FILE = "console.json"
LOG_ROTATE = 64 << 20

def java_hint(major):
    if platform.system() == "Windows":
        return f"install a Java {major or ''} JRE (e.g. Eclipse Temurin) and make sure java is on PATH"
    return (f"Arch: sudo pacman -S jre-openjdk-headless; Debian/Ubuntu: sudo apt install "
            f"openjdk-{major or 'NN'}-jre-headless (or Temurin {major or ''})")


MONGO_HINT = ("Arch: install mongodb-bin from the AUR; Debian/Ubuntu: the mongodb-org package "
              "from repo.mongodb.org; Windows: MongoDB Community Server (mongod.exe on PATH)")


def proc_is_ours():
    """Does /proc describe this process's PID namespace? Not when the launcher runs in its own
    PID namespace on top of the host's /proc (e.g. `bwrap --unshare-pid` without `--proc`, some
    sandboxes/containers): os.getpid() then names a different (or no) process in /proc, so
    /proc/<pid> must not be trusted for identity checks."""
    try:
        return os.readlink("/proc/self") == str(os.getpid())
    except OSError:
        return False


def pid_alive(pid):
    if pid <= 0:
        return False
    if os.name == "nt":
        r = run_hidden(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return re.search(rf'\b{pid}\b', r.stdout) is not None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if not proc_is_ours():
        return True
    try:                                         # a zombie is not alive
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def proc_identity(pid):
    """(start-time token, command line) of a process, or (None, None) if this OS can't tell.
    Linux: /proc/<pid>/stat field 22 + /proc/<pid>/cmdline (only when /proc belongs to our PID
    namespace, see proc_is_ours); Windows: Win32_Process."""
    if sys.platform.startswith("linux"):
        if not proc_is_ours():
            return None, None
        try:
            with open(f"/proc/{pid}/stat") as fh:
                start = fh.read().rsplit(")", 1)[1].split()[19]
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
            return start, cmd
        except (OSError, IndexError):
            return None, None
    if os.name == "nt":
        ps = (f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}'; "
              f"if ($p) {{ $p.CreationDate.ToUniversalTime().ToString('o'); $p.CommandLine }}")
        try:
            r = run_hidden(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                               capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return None, None
        lines = r.stdout.splitlines()
        if r.returncode == 0 and len(lines) >= 2:
            return lines[0].strip(), lines[1]
    return None, None


SERVER_STOP = "run-server.stop"


def write_server_pidfile(pidf):
    start, _ = proc_identity(os.getpid())
    with open(pidf + ".tmp", "w") as fh:
        fh.write(f"{os.getpid()} {start or '-'}\n")
    os.replace(pidf + ".tmp", pidf)


def read_server_pidfile(pidf):
    try:
        with open(pidf) as fh:
            f = fh.read().split()
        return int(f[0]), (f[1] if len(f) > 1 and f[1] != "-" else None)
    except (OSError, ValueError, IndexError):
        return None, None


def server_pid_ok(pid, token, listen):
    """Is pid really this tool's run-server (and not a recycled pid)? With process
    introspection: same start time as recorded and a `genshin-patcher … run-server` command
    line. Without it: the dispatch port must at least be up."""
    if not pid or not pid_alive(pid):
        return False
    start, cmd = proc_identity(pid)
    if start is None:
        return bool(listen) and port_up(listen)
    if token and start != token:
        return False
    return "run-server" in cmd and ("gi-ps-launcher" in cmd or "gipsl" in cmd)


def wait_exit(pid, secs):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if not pid_alive(pid):
            return True
        time.sleep(0.5)
    return not pid_alive(pid)


def bg_flags():
    """Children of run-server: own process group, no console window (Windows)."""
    if os.name == "nt":
        return {"creationflags": CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW}
    return {}


def read_pidfile(p):
    try:
        with open(p) as fh:
            f = fh.read().split()
        return int(f[0]), (int(f[1]) if len(f) > 1 else None)
    except (OSError, ValueError, IndexError):
        return None, None


def kill_pid(pid):
    """Last-resort stop. Returns True if the signal / taskkill was accepted."""
    if os.name == "nt":
        r = run_hidden(["taskkill", "/PID", str(pid), "/T"], capture_output=True, text=True)
        if r.returncode != 0:                    # windowless processes ignore WM_CLOSE: force
            r = run_hidden(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, text=True)
        if r.returncode != 0:
            log(f"taskkill failed (exit {r.returncode}): {(r.stderr or r.stdout).strip()[:200]}")
            return False
        return True
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return True
    except PermissionError as e:
        log(f"cannot signal pid {pid}: {e}")
        return False


def stop_mongo(p, port):
    """Clean mongod shutdown. POSIX: SIGTERM (mongod shuts down cleanly on it). Windows (no
    `mongod --shutdown` there): mongosh/mongo db.adminCommand({shutdown:1}), then
    CTRL_BREAK_EVENT, then terminate as the last resort. Success = the process exited."""
    if p is None or p.poll() is not None:
        return
    if os.name != "nt":
        stop_proc(p)
        return
    sh = shutil.which("mongosh") or shutil.which("mongo")
    if sh and port:
        try:            # exit code is meaningless here: shutdown drops the connection
            run_hidden([sh, "--quiet", f"mongodb://127.0.0.1:{port}/admin", "--eval",
                            "db.adminCommand({shutdown: 1})"], capture_output=True, timeout=60)
            p.wait(30)
            log("MongoDB shut down cleanly")
            return
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        p.send_signal(signal.CTRL_BREAK_EVENT)
        p.wait(20)
        log("MongoDB stopped (CTRL_BREAK)")
        return
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        pass
    p.terminate()
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()
    log("WARNING: MongoDB had to be terminated (no mongosh/mongo on PATH for a clean "
        "shutdown); it recovers from its journal on the next start")


def stop_proc(p, stdin_cmd=None, grace=15, process_group=False):
    if p is None:
        return
    if process_group and os.name != "nt":
        # The shell can exit before the foreground command it started.
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        end = time.monotonic() + 10
        while True:
            p.poll()
            try:
                os.killpg(p.pid, 0)
            except ProcessLookupError:
                return
            if time.monotonic() >= end:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait()
                return
            time.sleep(0.1)
    if process_group and p.poll() is None:
        kill_tree_windows(p.pid)

    if p.poll() is not None:
        return
    if stdin_cmd and p.stdin:
        try:
            p.stdin.write(stdin_cmd); p.stdin.flush()
            p.wait(grace); return
        except (OSError, subprocess.TimeoutExpired):
            pass
    p.terminate()
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()


def ensure_mongo(spec):
    """Use our own MongoDB (data in the server home). Port: the server's mongo_port (default
    from patcher.cfg, 27017), or the next free one if that is taken by something else; the port
    actually used is reported through spec['on_mongo_port']."""
    base = int(spec.get("mongo_port") or 27017)
    mdir = spec["mongo_dir"]
    logs = spec["logs"]
    if spec.get("external") and port_up(f"127.0.0.1:{base}"):
        log(f"using the MongoDB already listening on 127.0.0.1:{base} (from the server's config.json)")
        return base, None
    if spec.get("external") and spec.get("mongo_dbpath"):
        return _mongo_on_dbpath(spec, base)
    if spec.get("external") and not spec.get("mongo_new_db"):
        die(f"nothing runs on MongoDB port {base} and no database is chosen for this existing "
            f"server — choose its data dir (Local server tab: Database..., or `server set-db ID "
            f"--mongo-dbpath DIR`); the launcher never starts an empty database for it on its own")
    pidf = os.path.join(mdir, "mongod.pid")
    pid, port = read_pidfile(pidf)
    if pid and port and (not spec.get("run") or port == base) \
            and pid_alive(pid) and port_up(f"127.0.0.1:{port}"):
        log(f"MongoDB already running (pid {pid}, port {port})")
        return port, None
    mongod = shutil.which("mongod")
    if not mongod:
        required_by = "the stack" if spec.get("run") else "LunaGC"
        die(f"MongoDB is required by {required_by} but `mongod` was not found — {MONGO_HINT}")
    last = base if spec.get("run") else base + 19
    port = next((p for p in range(base, last + 1) if not port_up(f"127.0.0.1:{p}", 0.3)), None)
    if port is None:
        die(f"no free port for MongoDB in {base}-{last}")
    if port != base:
        log(f"port {base} is busy -> MongoDB on {port}")
    os.makedirs(os.path.join(mdir, "data"), exist_ok=True)
    os.makedirs(logs, exist_ok=True)
    cmd = [mongod, "--dbpath", os.path.join(mdir, "data"), "--port", str(port),
           "--bind_ip", "127.0.0.1", "--logpath", os.path.join(logs, "mongod.log"),
           "--logappend"]
    log("mongo$ " + " ".join(cmd))
    p = popen_hidden(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.STDOUT, **bg_flags())
    if not wait_port(f"127.0.0.1:{port}", 60, p):
        stop_mongo(p, port)
        die(f"mongod did not come up on {port} — see {logs}/mongod.log")
    with open(pidf, "w") as fh:
        fh.write(f"{p.pid} {port}\n")
    if port != base and spec.get("on_mongo_port"):
        spec["on_mongo_port"](port)
    return port, p




def _mongo_on_dbpath(spec, port):
    """mongod on an existing server's own data dir, exactly on its config.json port. The pid
    file and log stay in the launcher's home (nothing is added to the data dir but what mongod
    itself writes)."""
    dbpath = spec["mongo_dbpath"]
    mdir, logs = spec["mongo_dir"], spec["logs"]
    if not os.path.isdir(dbpath):
        die(f"the server's MongoDB data dir {dbpath} is gone — choose it again (Database...)")
    pidf = os.path.join(mdir, "mongod.pid")
    pid, pport = read_pidfile(pidf)
    if pid and pport == port and pid_alive(pid) and port_up(f"127.0.0.1:{port}"):
        log(f"MongoDB already running (pid {pid}, port {port})")
        return port, None
    mongod = shutil.which("mongod")
    if not mongod:
        die(f"MongoDB is required by LunaGC but `mongod` was not found — {MONGO_HINT}")
    if os.path.exists(os.path.join(dbpath, "mongod.lock")) and \
            os.path.getsize(os.path.join(dbpath, "mongod.lock")) > 0:
        log(f"note: {dbpath}/mongod.lock is not empty (another mongod, or an unclean stop) — "
            f"mongod will refuse if it is still in use")
    os.makedirs(mdir, exist_ok=True)
    os.makedirs(logs, exist_ok=True)
    cmd = [mongod, "--dbpath", dbpath, "--port", str(port), "--bind_ip", "127.0.0.1",
           "--logpath", os.path.join(logs, "mongod.log"), "--logappend"]
    log("mongo$ " + " ".join(cmd) + "   (the server's existing database)")
    p = popen_hidden(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.STDOUT, **bg_flags())
    if not wait_port(f"127.0.0.1:{port}", 60, p):
        stop_mongo(p, port)
        die(f"mongod did not come up on {port} with --dbpath {dbpath} — see {logs}/mongod.log")
    with open(pidf, "w") as fh:
        fh.write(f"{p.pid} {port}\n")
    return port, p


def apply_server_config(cfgjson, mport, config_set):
    with open(cfgjson, encoding="utf-8") as fh:
        conf = json.load(fh)
    before = json.dumps(conf, sort_keys=True)
    uri = f"mongodb://127.0.0.1:{mport}"
    db = conf.setdefault("databaseInfo", {})
    for k in ("server", "game"):
        db.setdefault(k, {"collection": "grasscutter"})["connectionUri"] = uri
    for path, val in config_set:
        node = conf
        for i, part in enumerate(path):
            last = i == len(path) - 1
            if isinstance(node, list):
                if not part.isdigit() or int(part) >= len(node):
                    die(f"config_set {'.'.join(path)}: no list index {part} in {cfgjson}")
                if last:
                    node[int(part)] = val
                else:
                    node = node[int(part)]
            elif isinstance(node, dict):
                if last:
                    node[part] = val
                elif part not in node:
                    die(f"config_set {'.'.join(path)}: {part} not found in {cfgjson}")
                else:
                    node = node[part]
            else:
                die(f"config_set {'.'.join(path)}: cannot descend into a value in {cfgjson}")
    if json.dumps(conf, sort_keys=True) != before:
        if not os.path.exists(cfgjson + ".bak"):
            shutil.copy2(cfgjson, cfgjson + ".bak")
        with open(cfgjson + ".tmp", "w", encoding="utf-8", newline="\n") as fh:
            json.dump(conf, fh, indent=2)
        os.replace(cfgjson + ".tmp", cfgjson)
        log(f"updated {cfgjson} (MongoDB {uri}" + (f", {len(config_set)} cfg setting(s)" if config_set else "") + ")")


def _sigterm(*_):
    raise KeyboardInterrupt


def rotate_log(logf):
    try:
        if os.path.getsize(logf) > LOG_ROTATE:
            os.replace(logf, logf + ".1")
    except OSError:
        pass


def spawn_detached(args, logf, env=None):
    """Run `gi-ps-launcher.py <args>` in the background (survives the GUI), output -> logf."""
    kw = {}
    if os.name == "nt":
        # own process group + hidden console (popen_kwargs drops DETACHED_PROCESS: with it, the
        # java/mongod/git/taskkill children of the supervisor would each open a console window)
        kw["creationflags"] = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    else:
        kw["start_new_session"] = True
    os.makedirs(os.path.dirname(logf), exist_ok=True)
    rotate_log(logf)
    with open(logf, "ab") as lf:
        env = dict(os.environ if env is None else env, GIPSL_CHILD="1")
        return popen_hidden(self_cmd(*args), stdin=subprocess.DEVNULL,
                            stdout=lf, stderr=subprocess.STDOUT, env=env, **kw)


def stop_server(logs, pidf, listen, wait):
    """Request a clean shutdown through the stop file, with a verified PID for forced stop."""
    pid, token = read_server_pidfile(pidf)
    stopf = os.path.join(logs, SERVER_STOP)
    verified = server_pid_ok(pid, token, listen)
    # With no process introspection or dispatch probe, the stop file is safe;
    # signalling a PID that we cannot verify is not.
    can_request = verified or (listen is None and pid and pid_alive(pid)
                               and proc_identity(pid)[0] is None)
    if not can_request:
        if pid:
            log(f"{pidf} is stale (pid {pid} is not this server's run-server) — removing it")
            for f in (pidf, stopf):
                try:
                    os.remove(f)
                except OSError:
                    pass
        log("no background server is running")
        return
    with open(stopf, "w") as fh:
        fh.write(f"{pid}\n")
    secs = max(wait, 60) if wait else 90
    log(f"asked the server (pid {pid}) to stop; waiting up to {secs}s ...")
    if wait_exit(pid, secs):
        log("server stopped")
        return
    if verified and server_pid_ok(pid, token, listen):
        log(f"server (pid {pid}) did not stop in {secs}s — terminating it")
        if kill_pid(pid) and wait_exit(pid, 20):
            log("server terminated (forced stop)")
            try:
                os.remove(stopf)
            except OSError:
                pass
            return
    die(f"could not stop pid {pid} — stop it yourself (it is still running)")


# ================================================================= console channel
class ConsoleServer:
    """127.0.0.1 TCP listener owned by the supervisor; clients authenticate with the token in
    <logs>/console.json (mode 0600) and send one command per line; each line goes to the
    server's stdin and is answered with 'ok'."""
    def __init__(self, logs, write):
        self.write = write
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.token = secrets.token_hex(16)
        self.file = os.path.join(logs, CONSOLE_FILE)
        fd = os.open(self.file + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({"port": self.sock.getsockname()[1], "token": self.token,
                       "pid": os.getpid()}, fh)
        os.replace(self.file + ".tmp", self.file)
        self.alive = True
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while self.alive:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(c,), daemon=True).start()

    def _client(self, c):
        try:
            c.settimeout(30)
            f = c.makefile("rwb")
            if f.readline().strip().decode("ascii", "replace") != self.token:
                return
            c.settimeout(None)
            for raw in f:
                cmd = raw.decode("utf-8", "replace").strip()
                if not cmd:
                    continue
                ok = self.write(cmd)
                f.write(b"ok\n" if ok else b"error: server not running\n")
                f.flush()
        except OSError:
            pass
        finally:
            c.close()

    def close(self):
        self.alive = False
        try:
            self.sock.close()
        except OSError:
            pass
        try:
            os.remove(self.file)
        except OSError:
            pass


def send_console(logs, cmd, timeout=5):
    """Send one console command to a running supervisor. Returns its reply ('ok')."""
    try:
        with open(os.path.join(logs, CONSOLE_FILE)) as fh:
            info = json.load(fh)
    except (OSError, ValueError):
        die("the server console is not available (is the local server running?)")
    if "\n" in cmd or "\r" in cmd:
        die("one command per line")
    try:
        with socket.create_connection(("127.0.0.1", int(info["port"])), timeout) as c:
            f = c.makefile("rwb")
            f.write(f"{info['token']}\n{cmd}\n".encode())
            f.flush()
            reply = f.readline().decode("utf-8", "replace").strip()
    except OSError as e:
        die(f"cannot reach the server console: {e}")
    if reply != "ok":
        die(f"console: {reply or 'no reply'}")
    return reply


def server_listen(sdir, default="127.0.0.1:8088"):
    """The dispatch HTTP port the server will open (config.json server.http.bindPort)."""
    try:
        with open(os.path.join(sdir, "config.json"), encoding="utf-8") as fh:
            port = int(json.load(fh)["server"]["http"]["bindPort"])
        return f"127.0.0.1:{port}"
    except (OSError, ValueError, KeyError, TypeError):
        return default


def server_status(logs):
    """{'running', 'pid'} of this local server's supervisor (pid file + identity check)."""
    pid, token = read_server_pidfile(os.path.join(logs, "run-server.pid"))
    running = bool(pid) and pid_alive(pid)
    if running:
        start, cmd = proc_identity(pid)
        if start is not None and ((token and start != token) or "run-server" not in (cmd or "")):
            running = False
    return {"running": running, "pid": pid if running else None}


# ================================================================= supervisor
def _java_command(spec):
    sdir = spec["dir"]
    need = spec.get("java")
    java = shutil.which("java")
    if not java:
        die(f"Java {need or ''} is required to run the server but `java` was not found — "
            f"{java_hint(need)}")
    jm = java_major()
    if need and (jm is None or jm < need):
        die(f"the server needs Java {need}+, found {jm} — {java_hint(need)}")
    jar = contained(sdir, spec["artifact"], "artifact")
    if not os.path.isfile(jar):
        die(f"server jar missing: {jar} — build the server again / check the server directory")
    # SB-20: silence the newer-JDK startup warnings. Each flag is gated by Java version because an
    # unrecognized -XX/-- option makes the JVM refuse to start:
    #   --enable-native-access     (restricted-method / native-access warning)  JDK 16+
    #   --sun-misc-unsafe-memory-access=allow  (netty's sun.misc.Unsafe warning) JDK 23+ only
    jflags = []
    if (jm or 0) >= 16:
        jflags.append("--enable-native-access=ALL-UNNAMED")
    if (jm or 0) >= 23:
        jflags.append("--sun-misc-unsafe-memory-access=allow")
    return [java, *jflags, "-jar", jar]


def _shell_server(commands, cwd):
    command = " && ".join(commands)
    log(f"server$ {command} (in {cwd})")
    return popen_hidden(command, shell=True, cwd=cwd, stdin=subprocess.DEVNULL, **popen_flags())


def _stop_stack(p, spec):
    if p is None:
        return
    try:
        if spec.get("stop"):
            stopper = _shell_server(spec["stop"], spec["dir"])
            try:
                code = stopper.wait(30)
                if code:
                    log(f"server stop command exited (code {code})")
            except subprocess.TimeoutExpired:
                log("server stop command timed out")
                stop_proc(stopper, process_group=True)
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                pass
    except OSError as exc:
        log(f"server stop command failed: {exc}")
    finally:
        stop_proc(p, process_group=True)


def serve(spec, pidf):
    """Supervise a foreground server command or a Java server jar."""
    sdir = spec["dir"]
    run = spec.get("run")
    java_cmd = None if run else _java_command(spec)
    if os.name != "nt" and threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _sigterm)
    logs = spec["logs"]
    os.makedirs(logs, exist_ok=True)
    stopf = os.path.join(logs, SERVER_STOP)
    try:
        os.remove(stopf)                         # a leftover must not stop this run
    except OSError:
        pass
    if not run:
        write_server_pidfile(pidf)
    mongo = mport = console = None
    jp = [None]
    wlock = threading.Lock()

    def write(cmd):
        with wlock:
            p = jp[0]
            if p is None or p.poll() is not None:
                return False
            try:
                p.stdin.write((cmd + "\n").encode("utf-8"))
                p.stdin.flush()
                return True
            except OSError:
                return False
    try:
        if run:
            if spec.get("mongo_port"):
                mport, mongo = ensure_mongo(spec)
            jp[0] = _shell_server(run, sdir)
            write_server_pidfile(pidf)
        else:
            mport, mongo = ensure_mongo(spec)
            cfgjson = os.path.join(sdir, "config.json")
            if not os.path.isfile(cfgjson) and not spec.get("external"):
                log("first start: letting the server write its default config.json")
                gen = popen_hidden(java_cmd, cwd=sdir, stdin=subprocess.PIPE,
                                   **bg_flags())
                end = time.monotonic() + 120
                while time.monotonic() < end and gen.poll() is None and not os.path.isfile(cfgjson) \
                        and not os.path.exists(stopf):
                    time.sleep(0.5)
                time.sleep(2)
                stop_proc(gen, b"stop\n", 10)
                if not os.path.isfile(cfgjson):
                    die(f"the server did not create {cfgjson}")
            if spec.get("external"):
                if mport != spec.get("mongo_port"):
                    die(f"MongoDB came up on {mport}, but {cfgjson} expects {spec.get('mongo_port')} — "
                        f"free that port (an existing server's config.json is never rewritten)")
                log(f"existing server: {cfgjson} used as it is")
            else:
                apply_server_config(cfgjson, mport, spec.get("config_set") or [])
            jargs = ["-debugall"] if os.environ.get("GIPSL_SERVER_DEBUG") else []   # verbose server log
            log(f"server$ {' '.join(java_cmd + jargs)}  "
                f"(in {sdir}; stop: Ctrl+C / run-server --stop)")
            # stdin is a pipe we keep open and never close: the LunaGC console spams "EOF
            # detected" when its stdin hits EOF (e.g. /dev/null or a closed terminal)
            jp[0] = popen_hidden(java_cmd + jargs, cwd=sdir, stdin=subprocess.PIPE,
                                 **bg_flags())
            console = ConsoleServer(logs, write)
            if sys.stdin is not None and sys.stdin.isatty():
                def fwd():                           # foreground: the terminal is the console
                    for line in sys.stdin:
                        if line.strip():
                            write(line.strip())
                threading.Thread(target=fwd, daemon=True).start()
        while jp[0].poll() is None:
            if os.path.exists(stopf):
                log("stop requested (run-server --stop)")
                break
            time.sleep(0.5)
        else:
            log(f"server exited (code {jp[0].returncode})")
    except KeyboardInterrupt:
        log("stopping server ...")
    finally:
        if console:
            console.close()
        if run:
            _stop_stack(jp[0], spec)
        else:
            with wlock:
                stop_proc(jp[0], b"stop\n", grace=50)   # SB-08: let the shutdown hook finish saving
        if mongo is not None:
            stop_mongo(mongo, mport)
            try:
                os.remove(os.path.join(spec["mongo_dir"], "mongod.pid"))
            except OSError:
                pass
        for f in (pidf, stopf):
            try:
                os.remove(f)
            except OSError:
                pass
        log("server stopped")
