"""Shared helpers: logging/job context, errors, INI helpers, hashing, HTTP download, 7z
listing/extraction safety checks, markers, rmtree, ports. No imports from the package."""
import configparser, hashlib, os, re, shlex, shutil, socket, stat, subprocess
import sys, threading, time, urllib.error, urllib.request

from . import __version__

APP_NAME = "gi-ps-launcher"
PACKER_ID = f"{APP_NAME} {__version__}"
# every HTTP(S) request the launcher makes sends this (some APIs, e.g. Adoptium, answer 403 to
# urllib's default "Python-urllib/3.x")
USER_AGENT = f"{APP_NAME}/{__version__} (+https://git.wyrd.games/oroborius/GI-PS-Launcher)"

ASSET_CFG = "gameassets.cfg"
INDEX_CFG = "gameassets-index.cfg"
PATCH_CFG = "patcher.cfg"
LAUNCH_CFG = "lunagc-launch.cfg"
GAME_ID = "GenshinImpact"
VERSION_RE = re.compile(r'^\d+\.\d+(\.\d+)?$')
DISPATCH_LISTEN = "127.0.0.1:8088"   # hardcoded in the astrolabe-dll patch (http://127.0.0.1:8088)
PATCH_MARKER = b"127.0.0.1:8088"     # the LunaGC Astrolabe patch's dispatch URL
STATE_DIR = ".gipsl"                 # launcher state inside a game dir (stock backups, state)

# Voice-over packs: mirror set name suffix -> AudioAssets/ subfolder. Names match
# GenshinManager's -a values (aliases accepted, see parse_audio).
AUDIO_PACKS = {"English": "English(US)", "Chinese": "Chinese",
               "Japanese": "Japanese", "Korean": "Korean"}
AUDIO_ALIASES = {
    "english": "English", "en": "English", "en-us": "English", "enus": "English",
    "chinese": "Chinese", "zh": "Chinese", "zh-cn": "Chinese", "cn": "Chinese",
    "japanese": "Japanese", "ja": "Japanese", "jp": "Japanese", "ja-jp": "Japanese",
    "korean": "Korean", "ko": "Korean", "kr": "Korean", "ko-kr": "Korean",
}
AUDIO_REL = "GenshinImpact_Data/StreamingAssets/AudioAssets"
VIDEO_REL = "GenshinImpact_Data/StreamingAssets/VideoAssets"


# ================================================================= errors / job context
class LauncherError(SystemExit):
    """A user-facing failure. Subclasses SystemExit (code 1) so the CLI exits cleanly; the
    GUI's job runner catches it (threads would otherwise swallow SystemExit silently)."""
    def __init__(self, msg, code=1):
        super().__init__(code)
        self.msg = msg

    def __str__(self):
        return self.msg


class JobContext:
    """Per-thread hooks a front end installs for a worker: log lines, progress, confirmation
    dialogs and cancellation (child processes registered here are killed on cancel)."""
    def __init__(self, log=None, progress=None, confirm=None, overall=None, build=None):
        self._log, self._progress, self._confirm = log, progress, confirm
        self._overall, self._build = overall, build
        self.cancelled = threading.Event()
        self.procs = set()
        self.lock = threading.Lock()

    def log(self, msg):
        flog(msg)
        if self._log:
            self._log(msg)
        else:
            _out("[gipsl]", msg, flush=True)

    def progress(self, done, total, label=""):
        if self._progress:
            self._progress(done, total, label)

    def overall(self, info):
        """Overall download progress (Overall.info() dict); False = no front end for it."""
        if self._overall:
            self._overall(info)
            return True
        return False

    def build(self, info):
        """Staged server-build progress (BuildProgress.info() dict); False = no front end."""
        if self._build:
            self._build(info)
            return True
        return False

    def confirm(self, title, details, labels=None):
        """labels: optional (yes text, no text) for the dialog's buttons."""
        if not self._confirm:
            return False
        if labels:
            try:
                return bool(self._confirm(title, details, labels))
            except TypeError:                    # a 2-argument hook (tests, older front ends)
                pass
        return bool(self._confirm(title, details))

    def cancel(self):
        self.cancelled.set()
        with self.lock:
            procs = list(self.procs)
        for p in procs:
            terminate_tree(p)


_tls = threading.local()


def ctx():
    return getattr(_tls, "ctx", None)


def set_ctx(c):
    _tls.ctx = c


# the rotating launcher.log (applog.setup installs it; None = not logging to a file)
file_log = None


def flog(msg, level=20):
    """Write one line to launcher.log (if set up). Never raises."""
    f = file_log
    if f is not None:
        try:
            f(level, msg)
        except Exception:
            pass


# the CLI's updating status line (a server build on a terminal); None = none shown
_status = [None]


def _clear_seq(prev):
    """Erase the status line: an ANSI erase-line, or on Windows (consoles without VT
    processing would print it literally) blanks over it."""
    if os.name == "nt":
        return "\r" + " " * len(prev or "") + "\r"
    return "\r\x1b[K"


def _out(*a, **kw):
    """print() that survives a windowed exe without stdout/stderr. While a CLI status line is
    shown, it is cleared first and drawn again below the printed line."""
    st = _status[0]
    try:
        if st is not None:
            sys.stdout.write(_clear_seq(st))
        print(*a, **kw)
        if st is not None:
            sys.stdout.write(st)
            sys.stdout.flush()
    except (AttributeError, OSError, ValueError):
        pass


def status_line(text):
    """Draw (or with None: clear) the CLI's single updating status line."""
    try:
        prev = _status[0]
        if text is None:
            if prev is not None:
                _status[0] = None
                sys.stdout.write(_clear_seq(prev))
                sys.stdout.flush()
            return
        _status[0] = text
        sys.stdout.write(_clear_seq(prev) + text)
        sys.stdout.flush()
    except (AttributeError, OSError, ValueError):
        pass


def log(*a):
    msg = " ".join(str(x) for x in a)
    c = ctx()
    if c is not None:
        c.log(msg)
    else:
        flog(msg)
        _out("[gipsl]", msg, flush=True)


def die(msg, code=1):
    c = ctx()
    flog(f"ERROR: {msg}", 40)
    if c is None:
        _out("[gipsl] ERROR:", msg, file=sys.stderr, flush=True)
    raise LauncherError(msg, code)


def check_cancel():
    c = ctx()
    if c is not None and c.cancelled.is_set():
        raise LauncherError("cancelled")


def progress(done, total, label=""):
    bp = getattr(_tls, "build", None)
    if bp is not None:                      # a server build: its staged progress owns the bar
        if total:
            bp.set_detail(f"{label} {done * 100 // total}%".strip())
        return
    ov = getattr(_tls, "overall", None)
    if ov is not None:                      # a download with overall progress is running
        if label.startswith("verify"):
            pct = f" ({done * 100 // total}%)" if total else ""
            ov.set_phase(f"verifying {label[7:]}{pct}".rstrip(), done >= total)
        return
    c = ctx()
    if c is not None:
        c.progress(done, total, label)
    elif total and sys.stdout.isatty():
        now = time.monotonic()
        last = getattr(_tls, "last_progress", 0)
        if done < total and now - last < 0.5:
            return
        _tls.last_progress = now
        print(f"\r[gipsl]   {label}: {done * 100 // total}% ({done >> 20}/{total >> 20} MiB)",
              end="\n" if done >= total else "", flush=True)


# ================================================================= overall download progress
def fmt_bytes_pair(done, total):
    """'37.2 / 88.9 GiB' (one unit for both)."""
    for unit, sh in (("GiB", 30), ("MiB", 20), ("KiB", 10)):
        if total >= (1 << sh) or unit == "KiB":
            return f"{done / (1 << sh):.1f} / {total / (1 << sh):.1f} {unit}"


def fmt_eta(secs):
    if secs is None:
        return "--:--"
    secs = int(secs)
    h, r = divmod(secs, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_overall(info):
    """'37.2 / 88.9 GiB — 41.8% · 12.3 MiB/s · ETA 1:02:03 · chunk 12/49: downloading'."""
    parts = [f"{fmt_bytes_pair(info['done'], info['total'])} — {info['pct']:.1f}%"]
    if info.get("speed"):
        parts.append(f"{info['speed'] / (1 << 20):.1f} MiB/s")
        parts.append(f"ETA {fmt_eta(info.get('eta'))}")
    if info.get("step"):
        parts.append(info["step"])
    line = " · ".join(parts)
    return line + (f"  [{info['phase']}]" if info.get("phase") else "")


class Overall:
    """Overall progress of a whole download (all chunks / files): bytes done of the total, a
    smoothed speed (bytes fetched in THIS run only — resumed bytes count as done, not as speed),
    ETA, the current step and a secondary phase (extract/verify). Emits at most every
    `interval` s to the job (GUI) or as one updating terminal line (CLI). Use as a context
    manager: download() and verify progress inside it feed it automatically."""
    ALPHA = 0.3

    def __init__(self, total, done=0, step="", interval=0.25, emit=None, now=time.monotonic):
        self.total, self.done = max(int(total or 0), 0), int(done or 0)
        self.base = self.done                   # resumed / already present (not speed)
        self.step, self.phase = step, ""
        self.interval, self._emit, self._now = interval, emit, now
        self.speed = None
        self._t0 = self._st = now()
        self._d0 = 0                            # fetched bytes at the last speed sample
        self._last_emit = -1e9
        self._lock = threading.Lock()
        self._line = False

    # ---- updates
    def add(self, n):
        with self._lock:
            self.done += int(n)
        self.tick()

    def set_done(self, done, base=None, force=False):
        """Absolute (e.g. from GenshinManager); base = bytes that were already there."""
        with self._lock:
            self.done = int(done)
            if base is not None:
                self.base = int(base)
        self.tick(force)

    def set_total(self, total):
        self.total = max(int(total), 0)
        self.tick(True)

    def set_step(self, text):
        self.step, self.phase = text, ""
        self.tick(True)

    def set_phase(self, text, force=False):
        self.phase = text
        self.tick(force)

    # ---- math
    def fetched(self):
        return max(self.done - self.base, 0)

    def _sample(self, t):
        dt = t - self._st
        if dt >= 0.5:
            inst = (self.fetched() - self._d0) / dt
            self.speed = inst if self.speed is None else self.ALPHA * inst + (1 - self.ALPHA) * self.speed
            self._st, self._d0 = t, self.fetched()

    def info(self):
        total = self.total
        pct = (100.0 * min(self.done, total) / total) if total else 0.0
        eta = None
        if self.speed and self.speed > 0 and total:
            eta = max(total - self.done, 0) / self.speed
        return {"done": self.done, "total": total, "pct": pct, "speed": self.speed or 0.0,
                "eta": eta, "step": self.step, "phase": self.phase, "base": self.base}

    def tick(self, force=False):
        t = self._now()
        with self._lock:
            self._sample(t)
            if not force and t - self._last_emit < self.interval:
                return
            self._last_emit = t
            info = self.info()
        self.emit(info)

    def emit(self, info):
        if self._emit:
            self._emit(info)
            return
        c = ctx()
        if c is not None and c.overall(info):
            return
        if c is None and sys.stdout is not None and sys.stdout.isatty():
            _out("\r[gipsl] " + fmt_overall(info)[:200].ljust(100), end="", flush=True)
            self._line = True

    # ---- context
    def __enter__(self):
        self._prev = getattr(_tls, "overall", None)
        _tls.overall = self
        self.tick(True)
        return self

    def __exit__(self, *exc):
        _tls.overall = self._prev
        self.tick(True)
        if self._line:
            _out("", flush=True)
        return False


def current_overall():
    return getattr(_tls, "overall", None)


# ================================================================= staged build progress
# relative weights of the build stages (used until a server has its own measured durations)
BUILD_WEIGHTS = {"server": 15, "resources": 35, "steps": 5, "gradle": 40, "finish": 5}
BUILD_STAGE_NAMES = {"server": "fetch server repo", "resources": "fetch resources repo",
                     "steps": "apply patches / build steps", "gradle": "gradle build",
                     "finish": "finish (artifact check, config)"}


def fmt_build(info, detail=False):
    """'41.8% · step 2/5: fetch resources repo · 1:02 elapsed · ETA ~3:10' (+ ' — detail')."""
    st = info.get("state")
    head = (f"{info['pct']:.1f}%" if st in ("running", "done") else st or "") + \
        f" · step {info['step']}/{info['steps']}: {info['name']}"
    parts = [head, f"{fmt_eta(info.get('elapsed'))} elapsed"]
    if info.get("eta") is not None and st == "running":
        parts.append(f"ETA ~{fmt_eta(info['eta'])}")
    line = " · ".join(parts)
    if detail and info.get("detail"):
        line += " — " + info["detail"]
    return line


class BuildProgress:
    """Overall progress of a server build, in stages: `stages` = [(key, name)]; each stage's
    weight (BUILD_WEIGHTS, or `weights` such as the durations of the last build) is
    renormalized over the stages present. start(key) moves forward only (never back), set(frac)
    is the fraction of the current stage (never decreases). The overall % is monotonic and is
    exactly 100 only at finish(). Emits at most every `interval` s (stage changes and the end
    always) to the job (GUI) or as one updating terminal line (CLI). Context manager: progress()
    calls, git transfers and build steps inside it feed it."""
    def __init__(self, stages, weights=None, interval=0.25, emit=None, now=time.monotonic):
        self.stages = [(k, n or BUILD_STAGE_NAMES.get(k, k)) for k, n in stages]
        w = dict(BUILD_WEIGHTS)
        w.update(weights or {})
        raw = [max(float(w.get(k, 5) or 0), 0.001) for k, _ in self.stages]
        tot = sum(raw) or 1.0
        self.weights = [x / tot for x in raw]
        self.idx, self.frac, self.detail, self.state = -1, 0.0, "", "running"
        self.interval, self._emit, self._now = interval, emit, now
        self.t0 = self._st0 = now()
        self.durations = {}
        self.tasks = 0                         # gradle `> Task` lines seen
        self.expected_tasks = 10               # estimate (the last build's count)
        self._pct = 0.0
        self._last_emit = -1e9
        self._lock = threading.Lock()

    def keys(self):
        return [k for k, _ in self.stages]

    def current(self):
        return self.stages[self.idx][0] if self.idx >= 0 else None

    # ---- updates
    def _close_stage(self, t):
        if self.idx >= 0:
            k = self.stages[self.idx][0]
            self.durations[k] = round(self.durations.get(k, 0) + t - self._st0, 2)

    def start(self, key, detail=""):
        """Enter stage `key` (forward only: an earlier/unknown key just updates the detail)."""
        keys = self.keys()
        i = keys.index(key) if key in keys else -1
        if i <= self.idx:
            self.set_detail(detail, force=bool(detail))
            return
        t = self._now()
        with self._lock:
            self._close_stage(t)
            self.idx, self.frac, self.detail, self._st0 = i, 0.0, detail, t
        log(f"build step {i + 1}/{len(self.stages)}: {self.stages[i][1]}")
        self.tick(True)

    def set(self, frac, detail=None):
        with self._lock:
            self.frac = max(self.frac, min(max(float(frac), 0.0), 1.0))
            if detail is not None:
                self.detail = detail
        self.tick()

    def set_detail(self, detail, force=False):
        self.detail = detail
        self.tick(force)

    def task(self, name, outcome=""):
        """One gradle task started: the gradle stage moves by tasks seen / expected (never
        past 97% until the step ends)."""
        self.tasks += 1
        exp = max(self.expected_tasks, 1)
        self.set(min(self.tasks / exp, 0.97),
                 f"{name}{' ' + outcome if outcome else ''} (task {self.tasks}/~{max(exp, self.tasks)})")

    def finish(self):
        t = self._now()
        with self._lock:
            self._close_stage(t)
            self.idx = len(self.stages) - 1
            self.frac, self.state, self.detail = 1.0, "done", "finished"
        self.tick(True)

    def fail(self, msg):
        t = self._now()
        with self._lock:
            self._close_stage(t)
            self.state = "cancelled" if msg == "cancelled" else "failed"
            self.detail = (msg or "").splitlines()[0][:200] if msg else self.state
        self.tick(True)

    # ---- math
    def pct(self):
        if self.state == "done":
            return 100.0
        if self.idx < 0:
            return 0.0
        p = 100.0 * (sum(self.weights[:self.idx]) + self.weights[self.idx] * self.frac)
        self._pct = max(self._pct, min(p, 99.9))
        return self._pct

    def info(self):
        t = self._now()
        pct = self.pct()
        el = t - self.t0
        eta = None
        if self.state == "running" and pct >= 3 and el >= 5:
            eta = el * (100 - pct) / pct
        i = max(self.idx, 0)
        return {"kind": "build", "pct": pct, "step": i + 1, "steps": len(self.stages),
                "key": self.stages[i][0] if self.stages else "",
                "name": self.stages[i][1] if self.stages else "", "detail": self.detail,
                "elapsed": el, "eta": eta, "state": self.state, "tasks": self.tasks}

    def tick(self, force=False):
        t = self._now()
        with self._lock:
            if not force and t - self._last_emit < self.interval:
                return
            self._last_emit = t
            info = self.info()
        self.emit(info)

    def emit(self, info):
        if self._emit:
            self._emit(info)
            return
        c = ctx()
        if c is not None and c.build(info):
            return
        if c is None and sys.stdout is not None and sys.stdout.isatty():
            width = shutil.get_terminal_size((100, 20)).columns - 1
            status_line(("[gipsl] " + fmt_build(info, detail=True))[:max(width, 20)])

    # ---- context
    def __enter__(self):
        self._prev = getattr(_tls, "build", None)
        _tls.build = self
        self.tick(True)
        return self

    def __exit__(self, et, ev, tb):
        if et is not None and self.state == "running":
            self.fail("cancelled" if str(ev) == "cancelled" else str(ev) or et.__name__)
        _tls.build = self._prev
        status_line(None)
        return False


def current_build():
    return getattr(_tls, "build", None)


def confirm(prompt, yes=False, details="", labels=None):
    """Ask before doing something. Front ends: a GUI dialog (JobContext.confirm; `labels` =
    (yes text, no text) for its buttons), or y/N on a terminal. No terminal and no --yes = No."""
    if yes:
        return True
    c = ctx()
    if c is not None:
        return c.confirm(prompt, details, labels)
    status_line(None)                # a build's CLI status line must not run into the question
    if details:
        print(details, flush=True)
    if sys.stdin is None or not sys.stdin.isatty():
        log(f"{prompt} [y/N] -> no (stdin is not a terminal; pass --yes)")
        return False
    try:
        return input(f"[gipsl] {prompt} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:                 # e.g. `< NUL` on Windows, which isatty() calls a terminal
        _out("", flush=True)
        log(f"{prompt} [y/N] -> no (no input; pass --yes)")
        return False


# Windows process creation flags (constants, so tests can simulate Windows on Linux)
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008


def popen_kwargs(kw=None):
    """subprocess keyword arguments for EVERY child the launcher starts. On Windows: no console
    window (CREATE_NO_WINDOW; DETACHED_PROCESS is dropped because a detached child's own
    console children would each pop up a new window) and a hidden window for anything that
    still creates one (STARTUPINFO SW_HIDE) — except with show_window=True, for GUI programs
    such as the game, whose first window would otherwise start hidden. Elsewhere unchanged."""
    kw = dict(kw or {})
    show = kw.pop("show_window", False)        # a GUI program (the game): never SW_HIDE it
    if os.name == "nt":
        flags = (kw.get("creationflags") or 0) | CREATE_NO_WINDOW
        kw["creationflags"] = flags & ~DETACHED_PROCESS
        if not show and "startupinfo" not in kw and hasattr(subprocess, "STARTUPINFO"):
            si = subprocess.STARTUPINFO()
            si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
            si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
            kw["startupinfo"] = si
    return kw


def run_hidden(cmd, **kw):
    """subprocess.run with popen_kwargs() (no console window on Windows)."""
    return subprocess.run(cmd, **popen_kwargs(kw))


def popen_hidden(cmd, **kw):
    """subprocess.Popen with popen_kwargs() (no console window on Windows)."""
    return subprocess.Popen(cmd, **popen_kwargs(kw))


def popen_flags(new_group=True):
    """Own process group (so a cancel can signal the whole tree)."""
    if os.name == "nt":
        return {"creationflags": CREATE_NO_WINDOW |
                (CREATE_NEW_PROCESS_GROUP if new_group else 0)}
    return {"start_new_session": True} if new_group else {}


def terminate_tree(p, grace=10):
    """Interrupt a child we started (SIGINT to its group / CTRL_BREAK on Windows, so tools such
    as GenshinManager stop resumably), then terminate, then kill."""
    if p.poll() is not None:
        return
    try:
        if os.name == "nt":
            import signal
            p.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            import signal
            os.killpg(p.pid, signal.SIGINT)
    except (OSError, ValueError, AttributeError):
        pass
    try:
        p.wait(grace)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name != "nt":
            import signal
            os.killpg(p.pid, signal.SIGTERM)
        else:
            kill_tree_windows(p.pid)
            p.terminate()
        p.wait(5)
    except (OSError, subprocess.TimeoutExpired):
        p.kill()


def kill_tree_windows(pid):
    """Windows: kill a process and every child it started (gradle workers, git helpers) —
    they would otherwise keep files of the build/clone open."""
    try:
        run_hidden(["taskkill", "/T", "/F", "/PID", str(pid)], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def stream_run(cmd, label="", on_line=None, **kw):
    """subprocess.run that, under a front-end job, pipes the output into the job log (and is
    killed on cancel); on a plain terminal the output is inherited as before. on_line(line):
    sees every output line first (then always piped); returning True swallows the line (e.g.
    machine-readable progress). Returns the exit code."""
    c = ctx()
    flog(f"run: {cmd if isinstance(cmd, str) else quote_cmd(cmd)}")
    if c is None and on_line is None:
        return run_hidden(cmd, **kw).returncode
    if c is None:
        c = JobContext()                       # terminal + on_line: pipe, print the rest
    check_cancel()
    kw.pop("stdout", None); kw.pop("stderr", None)
    p = popen_hidden(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                     stdin=kw.pop("stdin", subprocess.DEVNULL), **popen_flags(), **kw)
    with c.lock:
        c.procs.add(p)
    try:
        for raw in iter(p.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if on_line is not None:
                try:
                    if on_line(line):
                        continue
                except Exception:
                    pass
            # progress lines from tools that redraw with \r: keep the last segment
            c.log((label + " " if label else "") + line.split("\r")[-1])
        return p.wait()
    except KeyboardInterrupt:                  # the child has its own process group
        terminate_tree(p)
        raise
    finally:
        with c.lock:
            c.procs.discard(p)
        if c.cancelled.is_set():
            raise LauncherError("cancelled")


# ================================================================= INI / misc helpers
def ini_parser():
    """INI reader for all cfgs: no % interpolation (URLs), ';' inline comments."""
    return configparser.ConfigParser(interpolation=None, inline_comment_prefixes=(";",),
                                     strict=True, default_section="\0no-defaults")


def ini_read(text, where):
    cp = ini_parser()
    try:
        cp.read_string(text, source=where)
    except configparser.Error as e:
        die(f"{where}: not a valid INI file: {e}")
    return cp


def check_schema(cp, section, where, maximum=1):
    """Returns the schema number; refuses newer schemas than this launcher understands."""
    if not cp.has_section(section):
        die(f"{where}: missing [{section}] section")
    s = cp[section].get("schema", "").strip()
    if not s.isdigit():
        die(f"{where}: [{section}] schema must be an integer, got {s!r}")
    n = int(s)
    if n > maximum:
        die(f"{where} uses schema {n}; this launcher only understands schema {maximum} — "
            f"update the launcher")
    if n < 1:
        die(f"{where}: bad schema {n}")
    return n


def check_keys(sec, allowed, required, where):
    unknown = sorted(set(sec.keys()) - set(allowed))
    if unknown:
        die(f"{where}: [{sec.name}] has unknown key(s): {', '.join(unknown)}")
    missing = [k for k in required if not sec.get(k, "").strip()]
    if missing:
        die(f"{where}: [{sec.name}] is missing: {', '.join(missing)}")


def split_list(v):
    return [x.strip() for x in re.split(r'[,\n]', v or "") if x.strip()]


def _hash_file(p, h, cancel_every=0):
    with open(p, "rb") as fh:
        n = 0
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
            n += 1
            if cancel_every and n % cancel_every == 0:
                check_cancel()
    return h.hexdigest()


def sha256_file(p):
    return _hash_file(p, hashlib.sha256())


def md5_file(p):
    return _hash_file(p, hashlib.md5(), cancel_every=64)


def human(n):
    for u in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or u == "TiB":
            return f"{n:.1f} {u}" if u != "B" else f"{n} B"
        n /= 1024


def version_key(v):
    return tuple(int(x) for x in re.findall(r'\d+', v))


def parse_audio(spec):
    """Parse -a like GenshinManager: comma list, case-insensitive, aliases, 'none', 'all'.
    Returns a list of AUDIO_PACKS keys, or None for 'all' (= whatever the mirror has)."""
    want = []
    for a in (spec or "").split(","):
        a = a.strip().lower()
        if a in ("none", "no", ""):
            continue
        if a == "all":
            return None
        lang = AUDIO_ALIASES.get(a)
        if not lang:
            die(f"unknown audio '{a}' — use English/Chinese/Japanese/Korean/none/all")
        if lang not in want:
            want.append(lang)
    return want


def set_names():
    return ["game"] + [f"audio-{l}" for l in AUDIO_PACKS]


def write_text(path, text, mode=0o755):
    with open(path + ".tmp", "w", newline="\n", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path + ".tmp", mode)
    os.replace(path + ".tmp", path)


def write_config_ini(game_dir, version):
    """Official-launcher style config.ini so the installed version is known later."""
    p = os.path.join(game_dir, "config.ini")
    with open(p + ".tmp", "w", newline="\n") as fh:
        fh.write(f"[general]\ngame_version={version}\nchannel=1\nsub_channel=0\ncps=mihoyo\n")
    os.replace(p + ".tmp", p)
    log(f"wrote {p} (game_version={version})")


def _partial_size(dest):
    p = dest + ".part"
    return os.path.getsize(p) if os.path.isfile(p) else 0


def _read_marker(p):
    try:
        with open(p) as fh:
            return fh.read().strip()
    except OSError:
        return None


def _write_marker(p, text):
    with open(p + ".tmp", "w") as fh:
        fh.write(text + "\n")
    os.replace(p + ".tmp", p)


def rmtree(path):
    """shutil.rmtree that clears read-only bits (Windows files, POSIX dirs) and retries,
    but never changes anything outside the tree being removed."""
    if not os.path.lexists(path):
        return
    root = os.path.realpath(path)

    def inside(q):
        rq = os.path.realpath(q)
        return rq == root or rq.startswith(root.rstrip(os.sep) + os.sep)

    def onexc(func, p, exc):
        try:
            for q in (os.path.dirname(p), p):  # read-only file (Windows) or parent (POSIX)
                if inside(q) and os.path.exists(q) and not os.path.islink(q):
                    m = os.lstat(q).st_mode
                    os.chmod(q, m | (stat.S_IRWXU if stat.S_ISDIR(m) else stat.S_IRUSR | stat.S_IWUSR))
            if func in (os.unlink, os.remove, os.rmdir):
                func(p)
            else:                               # os.open / scandir: retry the whole subtree
                shutil.rmtree(p)
        except Exception as e:
            log(f"WARNING: could not remove {p}: {e}")

    shutil.rmtree(path, onexc=onexc)


FILE_HOLDERS = ("java.exe", "javaw.exe", "git.exe", "git-remote-https.exe", "git-lfs.exe",
                "gradle.exe", "mongod.exe", "python.exe", "7z.exe")


def file_holders():
    """Best effort (Windows): running processes that typically keep files of a clone/build
    open — 'java.exe (pid 123)'. Empty elsewhere or when tasklist is unavailable."""
    if os.name != "nt":
        return []
    try:
        r = run_hidden(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                       timeout=20)
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in (r.stdout or "").splitlines():
        f = [x.strip('"') for x in line.split('","')]
        if len(f) >= 2 and f[0].lower() in FILE_HOLDERS:
            out.append(f"{f[0]} (pid {f[1]})")
    return out


def remove_or_die(path, what=""):
    """rmtree (read-only files handled) that ABORTS when anything is left — e.g. a file still
    open by git/java/gradle (WinError 32) — instead of carrying on over a half-deleted dir."""
    rmtree(path)
    if not os.path.lexists(path):
        return
    left = []
    for r, ds, fs in os.walk(path):
        left += [os.path.join(r, f) for f in fs][:5]
        if len(left) >= 5:
            break
    holders = file_holders()
    die(f"could not delete {what or path}: files are still in use"
        + (f" ({', '.join(os.path.relpath(x, path) for x in left[:3])})" if left else "")
        + (f" — running: {', '.join(holders[:8])}" if holders else "")
        + ". Close the program that holds them (or wait for the other job to finish), then "
          "try again.")


class ResourceLock:
    """One job at a time per patch source / local server, across processes (GUI + CLI): a
    lock dir <home>/.busy-patch or .busy-server holding the owner's pid and what it does. A stale lock (dead pid)
    is taken over."""
    def __init__(self, home, what, kind="patch source"):
        self.d = os.path.join(home, ".busy-" + ("server" if "server" in kind else "patch"))
        self.what, self.kind = what, kind
        self.home = home

    def owner(self):
        try:
            with open(os.path.join(self.d, "owner"), encoding="utf-8") as fh:
                pid, _, what = fh.read().partition(" ")
            return int(pid), what.strip()
        except (OSError, ValueError):
            return 0, ""

    def __enter__(self):
        os.makedirs(self.home, exist_ok=True)
        for _ in range(3):
            try:
                os.mkdir(self.d)
                with open(os.path.join(self.d, "owner"), "w", encoding="utf-8") as fh:
                    fh.write(f"{os.getpid()} {self.what}")
                return self
            except FileExistsError:
                pid, what = self.owner()
                from .server import pid_alive
                if pid and pid_alive(pid):
                    die(f"{self.kind} {os.path.basename(self.home)} is busy: "
                        f"{what or 'another job'} is running (pid {pid}) — wait for it to finish")
                if not pid:
                    time.sleep(0.2)              # being created right now
                    pid, what = self.owner()
                    if pid:
                        continue
                shutil.rmtree(self.d, ignore_errors=True)     # stale
        die(f"cannot take the lock {self.d}")

    def __exit__(self, *a):
        shutil.rmtree(self.d, ignore_errors=True)


def python_cmd():
    """argv prefix that runs a (stdlib-only) Python script: from source this interpreter;
    frozen (Windows .exe, AppImage) the launcher itself via `--internal runpy` — no system
    Python needed."""
    if not frozen():
        return [sys.executable]
    return internal_cmd("runpy")


def check_rel(rel, what):
    """A cfg path must be relative and stay inside its base: no absolute paths, drive
    letters, backslashes, '..' components or NULs."""
    if not rel or "\0" in rel or "\\" in rel or rel.startswith(("/", "~")) or \
       re.match(r'^[A-Za-z]:', rel) or os.path.isabs(rel) or \
       any(p in ("..", "") for p in rel.split("/")[:-1]) or rel.split("/")[-1] in ("..", "."):
        die(f"{what}: path {rel!r} must be relative and stay inside its directory")
    return rel


def contained(base, rel, what):
    """Join and verify with realpath that the result (incl. symlinks) stays under base."""
    check_rel(rel, what)
    p = os.path.join(base, *rel.split("/"))
    rb, rp = os.path.realpath(base), os.path.realpath(p)
    if rp != rb and not rp.startswith(rb.rstrip(os.sep) + os.sep):
        die(f"{what}: {rel!r} resolves outside {base} (symlink?) — refusing")
    return p


def default_install_dir(game):
    """(v2 helper, kept for the CLI's --data-dir hint.) The parent of GAME_DIR — unless that is
    $HOME, its parent, / or a drive root: then <parent>/<game folder>-launcher."""
    g = os.path.realpath(game)
    parent = os.path.dirname(g)
    home = os.path.realpath(os.path.expanduser("~"))
    shared = {home, os.path.dirname(home)}
    if parent in shared or os.path.dirname(parent) == parent:    # "/", a drive or share root
        return os.path.join(parent, os.path.basename(g) + "-launcher")
    return parent


# ================================================================= ports
def split_hostport(hp):
    host, _, port = hp.rpartition(":")
    return host.strip("[]"), int(port)


def port_up(hp, timeout=1.0):
    try:
        host, port = split_hostport(hp)
        socket.create_connection((host, port), timeout).close()
        return True
    except (OSError, ValueError):
        return False


def wait_port(hp, secs, proc=None):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if port_up(hp, 0.5):
            return True
        if proc is not None and proc.poll() is not None:
            return False
        check_cancel()
        time.sleep(0.2)
    return False


def free_port(host="127.0.0.1"):
    s = socket.socket()
    s.bind((host, 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ================================================================= transport (HTTP)
def http_request(url, headers=None, method=None, data=None):
    """urllib Request with the launcher's User-Agent (every HTTP(S) call goes through here)."""
    h = {"User-Agent": USER_AGENT}
    h.update(headers or {})
    return urllib.request.Request(url, data=data, headers=h, method=method)


def http_open(url, timeout=60, headers=None):
    """urlopen(http_request(...)) — a URL string or a Request made by http_request()."""
    req = url if isinstance(url, urllib.request.Request) else http_request(url, headers)
    if not req.has_header("User-agent"):
        req.add_header("User-Agent", USER_AGENT)
    return urllib.request.urlopen(req, timeout=timeout)


def http_read(url, limit=16 << 20, timeout=60):
    """GET a small file; None on 404."""
    try:
        with http_open(url, timeout=timeout) as r:
            data = r.read(limit + 1)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        die(f"GET {url}: HTTP {e.code}")
    except (urllib.error.URLError, OSError) as e:
        die(f"GET {url}: {e}")
    if len(data) > limit:
        die(f"{url} is larger than {human(limit)} — not a cfg/INDEX file")
    return data.decode("utf-8", "replace")


def download(url, dest):
    """Stream a URL to a file with progress. Resumes from dest.part (HTTP Range) if one
    exists. A connection that ends before Content-Length raises and keeps the .part, so the
    next call continues where this one stopped."""
    tmp = dest + ".part"
    have = os.path.getsize(tmp) if os.path.exists(tmp) else 0
    req = http_request(url)
    if have:
        req.add_header("Range", f"bytes={have}-")
    try:
        r = http_open(req, timeout=60)
    except urllib.error.HTTPError as e:
        if e.code == 416 and have:            # already complete (verified by the caller)
            os.replace(tmp, dest); return
        raise
    ov = current_overall()
    with r:
        resumed = bool(have) and r.status == 206
        if resumed:
            m = re.match(r'bytes (\d+)-', r.headers.get("Content-Range", ""))
            if not m or int(m.group(1)) != have:
                resumed = False               # unexpected range: start over
        clen = int(r.headers.get("Content-Length", 0) or 0)
        total = clen + (have if resumed else 0)
        mode = "ab" if resumed else "wb"
        done = have if resumed else 0
        if ov is not None and have and not resumed:
            ov.add(-have)                         # the server ignored Range: starting over
        with open(tmp, mode) as fh:
            while True:
                check_cancel()
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk); done += len(chunk)
                if ov is not None:
                    ov.add(len(chunk))
                elif total:
                    progress(done, total, os.path.basename(dest))
    if clen and done != total:                # http.client returns b"" on an early close
        raise OSError(f"connection closed after {done} of {total} bytes of "
                      f"{os.path.basename(dest)} (partial kept; re-run to resume)")
    os.replace(tmp, dest)


def is_ssh_url(u):
    """ssh://host/path, sftp://host/path, or scp-style [user@]host:path — where host may
    be a bare ~/.ssh/config alias (no user@ needed). Excludes http(s):// and Windows C:\\ ."""
    if u.startswith(("ssh://", "sftp://")):
        return True
    if "://" in u:
        return False
    if re.match(r'^[A-Za-z]:[\\/]', u):          # Windows drive path, not a host
        return False
    return bool(re.match(r'^([\w.\-]+@)?[\w.\-]+:', u))


# ================================================================= 7z
def sevenzip(required=True):
    """The 7-Zip binary: 7z / 7za / 7zr on PATH, or the default Windows install."""
    for n in ("7z", "7za", "7zr"):
        p = shutil.which(n)
        if p:
            return p
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            p = os.path.join(base or "", "7-Zip", "7z.exe")
            if base and os.path.isfile(p):
                return p
    if required:
        die("need the `7z` binary (p7zip / 7-Zip) for 7z archives")
    return None


def _7z_env():
    env = dict(os.environ)
    env["LC_ALL"] = "C.UTF-8"                    # p7zip mangles non-ASCII names under C
    return env


def slt_entries(text):
    """Parse `7z l -slt` output into a list of {key: value} dicts, one per archive entry."""
    out, seen, cur = [], False, {}
    for line in text.splitlines() + [""]:
        if not seen:
            seen = line.strip() == "----------"
            continue
        if not line.strip():
            if "Path" in cur:
                out.append(cur)
            cur = {}
        elif " = " in line:
            k, v = line.split(" = ", 1)
            cur[k.strip()] = v
        elif line.endswith(" ="):
            cur[line[:-2].strip()] = ""
    return out


def slt_path(e, windows=None):
    """Entry path with '/' separators. 7-Zip on Windows prints '\\' as the separator."""
    windows = (os.name == "nt") if windows is None else windows
    return e["Path"].replace("\\", "/") if windows else e["Path"]


def slt_is_dir(e):
    return e.get("Folder") == "+" or e.get("Attributes", "").split(" ")[0].find("D") >= 0


def slt_is_link(e):
    """Symlink / hard link / reparse point / device entry. The Attributes value is the
    Windows letters (RHSDA…, 'L' = reparse point) and, for archives made on Unix, the
    mode string (lrwxrwxrwx, crw-…)."""
    for k in ("Symbolic Link", "Hard Link", "Link"):
        if e.get(k, "").strip():
            return True
    parts = e.get("Attributes", "").split()
    if parts and not re.fullmatch(r'[-dlcbps][-rwxsStT]{9}', parts[0]) and "L" in parts[0]:
        return True
    return any(re.fullmatch(r'[lcbps][-rwxsStT]{9}', x) for x in parts)


def slt_listing(text, windows=None, crc=False):
    """{path: size | 'D'} (or {path: (size | 'D', crc int | None)} with crc=True)."""
    out = {}
    for e in slt_entries(text):
        size = "D" if slt_is_dir(e) else int(e.get("Size") or 0)
        c = e.get("CRC", "").strip()
        out[slt_path(e, windows)] = (size, int(c, 16) if c else None) if crc else size
    return out


def archive_problems(entries, windows=None):
    """Names in an untrusted archive listing that could write outside the target dir:
    absolute paths, drive letters, '..', backslashes in a name (non-Windows), links."""
    windows = (os.name == "nt") if windows is None else windows
    bad = []
    for e in entries:
        raw = e["Path"]
        p = slt_path(e, windows)
        parts = p.split("/")
        why = None
        if not raw or "\0" in raw:
            why = "empty/NUL name"
        elif not windows and "\\" in raw:
            why = "backslash in name"
        elif p.startswith("/") or re.match(r'^[A-Za-z]:', p) or os.path.isabs(p):
            why = "absolute path"
        elif ".." in parts:
            why = "'..' component"
        elif windows and any(":" in x for x in parts):
            why = "':' in name"
        elif slt_is_link(e):
            why = "symlink/reparse/special entry"
        if why:
            bad.append((raw, why))
    return bad


def list_archive(path):
    r = run_hidden([sevenzip(), "l", "-slt", path], capture_output=True, env=_7z_env())
    if r.returncode != 0:
        raise OSError(f"7z l failed for {path}: "
                      f"{r.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return r.stdout.decode("utf-8", "surrogateescape")


def free_space(path):
    """(free bytes, the existing directory measured) for a path that may not exist yet."""
    path = os.path.abspath(path)
    while not os.path.exists(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    return shutil.disk_usage(path).free, path


def confirm_download(what, dest, total, need, have=0, yes=False, force=False, note=""):
    """Before any game data is fetched: show the size and the free space, refuse when the disk
    is too small (unless force), then ask (GUI dialog / y/N on a terminal) unless yes. A
    non-interactive run without --yes is aborted. total/need: None = not known in advance."""
    free, where = free_space(dest)
    lines = [f"{what}", f"  into:        {dest}"]
    if total is None:
        lines.append("  size:        unknown in advance")
    else:
        lines.append(f"  size:        {human(total)}"
                     + (f" ({human(have)} already here)" if have else ""))
    if need is not None:
        lines.append(f"  disk needed: about {human(need)}")
    lines.append(f"  free space:  {human(free)} on {where}")
    if note:
        lines.append(f"  note:        {note}")
    details = "\n".join(lines)
    short = need is not None and free < need
    if short and not force:
        die(details + f"\nnot enough free space: {human(free)} free, about {human(need)} "
            f"needed — free some space"
            + (" (or pass --force to try anyway)" if ctx() is None else ""))
    if yes:
        for line in lines:
            log(line)
        if short:
            log("WARNING: --force: continuing although the disk looks too small")
        return
    if short:
        details += "\nWARNING: --force: the disk looks too small for this download"
    if not confirm("Continue?", False, details, ("Download", "Cancel")):
        if ctx() is not None:
            die("cancelled")                     # GUI job: shown as "<job>: cancelled"
        die("download cancelled" + ("" if sys.stdin is not None and sys.stdin.isatty() else
                                    " — stdin is not a terminal: pass --yes to download "
                                    "without asking"))


def need_free(path, need, what):
    while not os.path.exists(path):
        path = os.path.dirname(path)
    free = shutil.disk_usage(path).free
    if free < need:
        die(f"{what}: not enough free space on {path}: {human(free)} free, need {human(need)}. "
            f"Free some space and re-run (finished parts are kept).")


def extract_archive(path, dest):
    """Extract a 7z (or .7z.001 multi-volume) archive into dest with the `7z` binary, after
    checking its listing (untrusted mirror data) for names that could escape dest and for
    free space. Returns the uncompressed size."""
    os.makedirs(dest, exist_ok=True)
    entries = slt_entries(list_archive(path))
    bad = archive_problems(entries)
    if bad:
        die(f"{os.path.basename(path)}: refusing to extract unsafe entries: "
            + ", ".join(f"{n!r} ({w})" for n, w in bad[:5]))
    rd = os.path.realpath(dest)
    for d in sorted({os.path.dirname(slt_path(e)) for e in entries} - {""}):
        cur = dest
        for part in d.split("/"):               # an existing symlinked dir in dest
            cur = os.path.join(cur, part)
            if os.path.islink(cur):
                die(f"{cur} is a symlink — refusing to extract through it")
    usize = sum(int(e.get("Size") or 0) for e in entries if not slt_is_dir(e))
    need_free(rd, usize, f"extracting {os.path.basename(path)}")
    log(f"extracting {os.path.basename(path)} ({human(usize)}) -> {dest}")
    run_hidden([sevenzip(), "x", "-y", f"-o{dest}", path], check=True,
                   stdout=subprocess.DEVNULL, env=_7z_env())
    return usize


def quote_cmd(cmd):
    return " ".join(shlex.quote(str(x)) for x in cmd)


# ================================================================= frozen (PyInstaller) support
def frozen():
    return bool(getattr(sys, "frozen", False))


PKG_DIR = os.path.dirname(os.path.abspath(__file__))
ENTRY = os.path.join(os.path.dirname(PKG_DIR), "gi-ps-launcher.py")


def resource_path(*rel):
    """A file shipped with the app: inside the PyInstaller bundle (sys._MEIPASS/gipsl/...) when
    frozen, else in the package dir."""
    base = os.path.join(getattr(sys, "_MEIPASS"), "gipsl") if frozen() and hasattr(sys, "_MEIPASS") \
        else PKG_DIR
    return os.path.join(base, *rel)


def app_dir():
    """Where the app lives (portable mode keeps config/ and data/ here): the .AppImage's dir,
    the binary's dir when frozen, else launcher/."""
    if frozen() and os.environ.get("APPIMAGE"):      # AppImage: next to the .AppImage file
        return os.path.dirname(os.path.abspath(os.environ["APPIMAGE"]))
    return os.path.dirname(os.path.abspath(sys.executable)) if frozen() else os.path.dirname(PKG_DIR)


def self_cmd(*args):
    """Command line that re-invokes this launcher (never `python <script>` when frozen: then
    sys.executable IS the launcher binary)."""
    if not frozen():
        return [sys.executable, ENTRY] + [str(a) for a in args]
    if os.environ.get("APPIMAGE"):
        # the AppImage's mount (where sys.executable lives) vanishes when this process exits;
        # detached children (run-server, run) must outlive it
        return [os.environ["APPIMAGE"]] + [str(a) for a in args]
    exe = sys.executable
    if os.name == "nt":
        # the windowed GUI exe has no stdin/stdout: children use the console build next to it
        cli = os.path.join(os.path.dirname(exe), "gi-ps-launcher-cli.exe")
        if os.path.isfile(cli):
            exe = cli
    return [exe] + [str(a) for a in args]


def internal_cmd(name, *args):
    """Hidden internal subcommand (genshinmanager, forwarder) run as a child process."""
    return self_cmd("--internal", name, *args)


def system_python():
    """An interpreter for things that genuinely need an external Python: a profile repo's build
    steps (`python3 ...`) and the Linux security-file stand-in (secsrv.py from the repo's tools).
    From source that is the running interpreter; frozen, it must be on PATH."""
    if not frozen():
        return sys.executable
    from .deps import real_python
    p = real_python()
    if p:
        return p
    die("this step needs a system Python 3 (the launcher binary does not include one for "
        "external scripts): install python3 and make sure it is on PATH")
