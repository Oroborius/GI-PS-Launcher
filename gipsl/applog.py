"""launcher.log (for bug reports) and the diagnostics zip.

setup() installs a rotating log (<data>/logs/launcher.log, 2 MB x 5) that receives every
common.log() line, job start/end/errors with full tracebacks, and the output of child processes
the GUI runs through stream_run (downloads, builds). Detached children (run-server, run) write
their own server.log / launch.log instead (marked GIPSL_CHILD=1) so two processes never rotate
the same file. Secrets are stripped (URL credentials, token/password/key query values, the
console token); the environment is never dumped.

diagnostics() writes a zip to send with a bug report: launcher.log*, a redacted settings dump,
dependency report, system info, the cached version list and the tails of the launch, server,
MongoDB and client logs."""
import json, logging, logging.handlers, os, platform, re, sys, time, traceback, zipfile

from . import __version__
from . import common

LOG_NAME = "launcher.log"
MAX_BYTES = 2 << 20
BACKUPS = 5
TAIL = 2 << 20                    # bytes kept from each other log in the zip

_SECRET_KEYS = r'(?:token|access_token|auth|authorization|password|passwd|pass|pwd|secret|key|apikey|api_key|sig|signature|session|cookie)'
_RX = [
    (re.compile(r'(\b[a-z][a-z0-9+.\-]*://)[^/@\s:]+:[^/@\s]*@', re.I), r'\1***:***@'),
    (re.compile(r'(\b[a-z][a-z0-9+.\-]*://)[^/@\s:]+@', re.I), r'\1***@'),
    (re.compile(r'([?&]' + _SECRET_KEYS + r'=)[^&\s"\']+', re.I), r'\1***'),
    (re.compile(r'("' + _SECRET_KEYS + r'"\s*:\s*")[^"]*(")', re.I), r'\1***\2'),
    (re.compile(r'(?<![?&\w])(' + _SECRET_KEYS + r'\s*[=:]\s*)(?!\*\*\*)[^\s&"\',]+', re.I), r'\1***'),
]

_logger = None


def redact(text):
    s = str(text)
    for rx, rep in _RX:
        s = rx.sub(rep, s)
    return s


class _Handler(logging.handlers.RotatingFileHandler):
    """Never prints tracebacks of its own failures (windowed exe: no stderr) and survives a
    rollover that fails because another process has the file open (Windows)."""
    def handleError(self, record):
        pass

    def doRollover(self):
        try:
            super().doRollover()
        except OSError:
            pass


def log_dir(data_dir):
    return os.path.join(data_dir, "logs")


def system_info():
    return {
        "app": f"{common.APP_NAME} {__version__}",
        "platform": platform.platform(),
        "os": f"{os.name} / {sys.platform}",
        "python": sys.version.split()[0] + f" ({platform.python_implementation()})",
        "frozen": bool(common.frozen()),
        "appimage": bool(os.environ.get("APPIMAGE")),
        "machine": platform.machine(),
    }


def setup(data_dir, argv=None, force=False):
    """Install the file log (idempotent). Skipped in detached children (GIPSL_CHILD=1) unless
    force. Returns the log path or None."""
    global _logger
    if _logger is not None:
        return _logger.handlers[0].baseFilename if _logger.handlers else None
    if os.environ.get("GIPSL_CHILD") == "1" and not force:
        return None
    path = os.path.join(log_dir(data_dir), LOG_NAME)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        h = _Handler(path, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8", delay=True)
    except OSError:
        return None
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s [%(process)d %(threadName)s] "
                                     "%(message)s"))
    lg = logging.getLogger("gipsl")
    lg.setLevel(logging.DEBUG)
    lg.propagate = False
    for old in list(lg.handlers):
        lg.removeHandler(old)
    lg.addHandler(h)
    _logger = lg
    common.file_log = lambda level, msg: lg.log(level, redact(msg))
    info = system_info()
    lg.info("==== start " + ", ".join(f"{k}={v}" for k, v in info.items()))
    if argv is not None:
        lg.info("argv: " + redact(" ".join(str(a) for a in argv)))

    prev = sys.excepthook

    def hook(t, v, tb):
        exception("uncaught exception", (t, v, tb))
        prev(t, v, tb)
    sys.excepthook = hook
    return path


def shutdown():
    """Detach (tests)."""
    global _logger
    if _logger is not None:
        for h in list(_logger.handlers):
            h.close()
            _logger.removeHandler(h)
    _logger = None
    common.file_log = None


def exception(what, exc_info=None):
    """Full traceback into launcher.log."""
    if _logger is None:
        return
    exc_info = exc_info or sys.exc_info()
    text = "".join(traceback.format_exception(*exc_info))
    _logger.error(redact(f"{what}\n{text}"))


def info(msg):
    common.flog(msg)


# ================================================================= diagnostics zip
def _tail(path, limit=TAIL):
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > limit:
                fh.seek(size - limit)
                data = b"[... truncated ...]\n" + fh.read()
            else:
                data = fh.read()
        return redact(data.decode("utf-8", "replace"))
    except OSError as e:
        return f"(unreadable: {e})"


def _redact_tree(v, key=""):
    if isinstance(v, dict):
        return {k: _redact_tree(x, k) for k, x in v.items()}
    if isinstance(v, list):
        return [_redact_tree(x, key) for x in v]
    if isinstance(v, str):
        return "***" if re.fullmatch(_SECRET_KEYS, key or "", re.I) and v else redact(v)
    return v


def redacted_settings(settings):
    """settings.json with secrets removed (paths are kept: they help with bug reports)."""
    with settings.lock:
        d = json.loads(json.dumps(settings.data))
    return _redact_tree(d)


def diagnostics(settings, out=None):
    """Write the diagnostics zip; returns its path."""
    out = os.path.abspath(os.path.expanduser(out or os.path.join(
        os.getcwd(), f"gi-ps-launcher-diagnostics-{time.strftime('%Y%m%d-%H%M%S')}.zip")))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    ldir = log_dir(settings.data_dir)
    with zipfile.ZipFile(out + ".part", "w", zipfile.ZIP_DEFLATED) as z:
        info_ = dict(system_info(), settings_file=settings.path, data_dir=settings.data_dir,
                     created=time.strftime("%Y-%m-%d %H:%M:%S %z"))
        z.writestr("system.json", json.dumps(info_, indent=2))
        z.writestr("settings.json", json.dumps(redacted_settings(settings), indent=2, sort_keys=True))
        try:
            from . import deps
            rows = deps.report(java=None)
            z.writestr("deps.txt", "\n".join(f"{'OK     ' if ok else 'MISSING'} {n:8} {det if ok else hint}"
                                             for n, ok, det, hint in rows) + "\n")
        except Exception as e:                   # a report must never fail on this
            z.writestr("deps.txt", f"(deps report failed: {e!r})\n")
        for f in sorted(os.listdir(ldir)) if os.path.isdir(ldir) else []:
            p = os.path.join(ldir, f)
            if os.path.isfile(p) and (f.startswith(LOG_NAME) or f.endswith(".log")):
                z.writestr(f"logs/{f}", _tail(p, MAX_BYTES * 2))
        vc = settings.cache_file("official-versions.json")
        if os.path.isfile(vc):
            z.writestr("cache/official-versions.json", _tail(vc))
        for sid in sorted(settings.servers()):
            sl = os.path.join(settings.server_home(sid), "logs")
            for f in ("server.log", "server.log.1", "mongod.log"):
                if os.path.isfile(os.path.join(sl, f)):
                    z.writestr(f"servers/{sid}/{f}", _tail(os.path.join(sl, f)))
        for pid in sorted(settings.patch_sources()):
            cl = os.path.join(settings.patch_dir(pid), "client-logs")
            if os.path.isdir(cl):
                for f in sorted(os.listdir(cl)):
                    if f.endswith((".log", ".out")):
                        z.writestr(f"patches/{pid}/{f}", _tail(os.path.join(cl, f)))
            sec = os.path.join(settings.patch_dir(pid), "tools", "logs", "secsrv.out")
            if os.path.isfile(sec):
                z.writestr(f"patches/{pid}/secsrv.out", _tail(sec))
    os.replace(out + ".part", out)
    common.log(f"diagnostics written to {out} — attach it to your bug report")
    return out


def open_folder(path):
    """Show a folder in the desktop's file manager."""
    os.makedirs(path, exist_ok=True)
    if os.name == "nt":
        os.startfile(path)                       # explorer: a GUI app, no console
    elif sys.platform == "darwin":
        common.popen_hidden(["open", path])
    else:
        common.popen_hidden(["xdg-open", path], stdout=open(os.devnull, "wb"),
                            stderr=open(os.devnull, "wb"))
