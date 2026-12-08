"""Settings, patch sources and local servers, one JSON file.

Location: $GIPSL_CONFIG_DIR, else portable mode (a file named `portable` next to the app, or
--portable: <app>/config/), else %APPDATA%\\gi-ps-launcher (Windows) or
$XDG_CONFIG_HOME/gi-ps-launcher (default ~/.config/gi-ps-launcher).
Data (library default, patch sources' checkouts, local servers, runners, prefixes, caches): $GIPSL_DATA_DIR, else
<app>/data in portable mode, else %LOCALAPPDATA%\\gi-ps-launcher or
$XDG_DATA_HOME/gi-ps-launcher (~/.local/share/gi-ps-launcher).

Schema 2 (v3.1) keeps two independent lists: `patch_sources` (client side: repos with a
patcher.cfg) and `servers` (hosting side: local servers, built from a patch source or existing
directories added by path). Schema 1 files (a single `profiles` list mixing both) are migrated on
load; the first migration leaves a copy of the old file next to it (settings.json.pre-v3.1)."""
import copy, json, os, re, threading, time

from .common import APP_NAME, app_dir, die, log

SCHEMA = 2
def portable_marker():
    return os.path.join(app_dir(), "portable")

DEFAULTS = {
    "schema": SCHEMA,
    "library": "",               # empty = <data_dir>/library
    "extra_games": [],           # game dirs outside the library [path, ...]
    "game_info": {},             # realpath -> recorded content hash (verified download / pack)
    "mirrors": [],               # [{"name", "url", "versions": [...cached listing], "ts"}]
    "patch_sources": {},         # id -> patch source record (see profiles.py)
    "servers": {},               # id -> local server record (see localservers.py)
    "dispatch_entries": [],      # user-added dispatch addresses
    "languages": ["English"],
    "with_videos": False,
    "last": {"version": "", "patch": "", "server": "", "dispatch": "", "source": "official"},
    "server_log_filter": True,   # hide per-packet SEND:/RECV: lines
    "tls_verify": True,          # forwarder: verify https dispatch certificates
    "tls_cafile": "",            # forwarder: extra CA bundle (self-signed servers)
    "linux": {"runner": "", "prefix": ""},   # optional overrides (existing runner/prefix)
    "listen": "127.0.0.1:8088",  # what the patch DLL talks to (fixed by the DLL)
    "window": {"geometry": "", "log_height": 0},   # GUI: last window size/position, log pane
    "background": {"mode": "official", "custom": ""},   # GUI art: official | custom | none
    "mods": {"enabled": False},  # optional mod loader (see mods.py); mods live in <data>/mods.
                                 # Hand-set "delay": see mods.helper_delay
    "fps_unlock": 0,             # Linux: frame rate cap to set in game (0 = leave the game's cap)
}


def is_portable(force=None):
    if force is not None:
        return force
    return os.path.exists(portable_marker())


def config_dir(portable=None):
    if os.environ.get("GIPSL_CONFIG_DIR"):
        return os.path.abspath(os.environ["GIPSL_CONFIG_DIR"])
    if is_portable(portable):
        return os.path.join(app_dir(), "config")
    if os.name == "nt":
        return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, APP_NAME)


def default_data_dir(portable=None):
    if os.environ.get("GIPSL_DATA_DIR"):
        return os.path.abspath(os.environ["GIPSL_DATA_DIR"])
    if is_portable(portable):
        return os.path.join(app_dir(), "data")
    if os.name == "nt":
        return os.path.join(os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
                            or os.path.expanduser("~"), APP_NAME)
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, APP_NAME)


class Settings:
    """The JSON settings file. Thread-safe load/modify/save (GUI workers update it too)."""
    def __init__(self, path=None, portable=None):
        self.portable = is_portable(portable)
        self.path = path or os.path.join(config_dir(portable), "settings.json")
        self.lock = threading.RLock()
        self.data = copy.deepcopy(DEFAULTS)
        self.load()
        from .deps import activate
        activate(self.data_dir)                  # portable Java/MongoDB first on PATH

    # ---- persistence
    def load(self):
        with self.lock:
            try:
                with open(self.path, encoding="utf-8") as fh:
                    got = json.load(fh)
            except FileNotFoundError:
                return
            except (OSError, ValueError) as e:
                bad = self.path + f".broken-{int(time.time())}"
                try:
                    os.replace(self.path, bad)
                except OSError:
                    pass
                log(f"WARNING: {self.path} was unreadable ({e}); moved to {bad}, using defaults")
                return
            if not isinstance(got, dict) or int(got.get("schema", 1)) > SCHEMA:
                die(f"{self.path} was written by a newer launcher (schema {got.get('schema')})")
            for k, v in got.items():
                if k in DEFAULTS:
                    self.data[k] = v
            self.data["last"] = dict(DEFAULTS["last"], **(self.data.get("last") or {}))
            if got.get("profiles"):
                # schema 1 (or an older launcher still running wrote it back): migrate; files
                # stay where they are, so migrating twice gives the same result
                backup = self.path + ".pre-v3.1"
                if not os.path.exists(backup):
                    try:
                        import shutil
                        shutil.copy2(self.path, backup)
                    except OSError:
                        pass
                migrate_profiles(self.data, got["profiles"], self.data_dir)
                log(f"settings: migrated {len(got['profiles'])} old server profile(s) to patch "
                    f"sources + local servers (old file kept as {backup})")
                self.data["schema"] = SCHEMA
                try:
                    self.save()
                except OSError:
                    pass
            if self.data["last"].get("profile") and not self.data["last"].get("patch"):
                self.data["last"]["patch"] = self.data["last"]["profile"]
            self.data["last"].pop("profile", None)
            self.data["schema"] = SCHEMA

    def save(self):
        with self.lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(self.data, fh, indent=2, sort_keys=True)
            os.replace(tmp, self.path)

    def __getitem__(self, k):
        with self.lock:
            return self.data[k]

    def __setitem__(self, k, v):
        with self.lock:
            self.data[k] = v

    def update(self, **kw):
        with self.lock:
            self.data.update(kw)
            self.save()

    # ---- derived paths
    @property
    def data_dir(self):
        return default_data_dir(self.portable)

    @property
    def library(self):
        return os.path.abspath(os.path.expanduser(self.data["library"])) if self.data["library"] \
            else os.path.join(self.data_dir, "library")

    def cache_file(self, name):
        return os.path.join(self.data_dir, "cache", name)

    # ---- records (patch sources, local servers)
    def _dir_for(self, kind, rid):
        if not re.fullmatch(r'[a-z0-9][a-z0-9\-]{0,63}', rid or ""):
            die(f"bad {kind} id {rid!r}")
        return rid

    def patch_dir(self, pid):
        """Home of a patch source (repo, patch/<os>, tools, stage). Sources migrated from v3.0
        keep their old profiles/<id> directory."""
        self._dir_for("patch source", pid)
        with self.lock:
            rec = self.data["patch_sources"].get(pid) or {}
        return os.path.join(self.data_dir, rec.get("home") or os.path.join("patches", pid))

    def server_home(self, sid):
        """Home of a local server's launcher-side files (logs, own MongoDB data and, for a
        built server, the server checkout)."""
        self._dir_for("server", sid)
        with self.lock:
            rec = self.data["servers"].get(sid) or {}
        return os.path.join(self.data_dir, rec.get("home") or os.path.join("servers", sid))

    def logs_dir(self):
        return os.path.join(self.data_dir, "logs")

    # ---- mirrors
    def add_mirror(self, url, name=""):
        with self.lock:
            url = url.strip()
            if any(m["url"] == url for m in self.data["mirrors"]):
                return False
            self.data["mirrors"].append({"name": name or url, "url": url, "versions": [], "ts": 0})
            self.save()
            return True

    def remove_mirror(self, url):
        with self.lock:
            n = len(self.data["mirrors"])
            self.data["mirrors"] = [m for m in self.data["mirrors"] if m["url"] != url]
            self.save()
            return len(self.data["mirrors"]) != n

    def set_mirror_versions(self, url, versions):
        with self.lock:
            for m in self.data["mirrors"]:
                if m["url"] == url:
                    m["versions"], m["ts"] = versions, time.time()
            self.save()

    # ---- dispatch entries
    def add_dispatch(self, entry):
        with self.lock:
            if entry not in self.data["dispatch_entries"]:
                self.data["dispatch_entries"].append(entry)
                self.save()

    def remove_dispatch(self, entry):
        with self.lock:
            if entry in self.data["dispatch_entries"]:
                self.data["dispatch_entries"].remove(entry)
                self.save()

    # ---- patch sources
    def patch_sources(self):
        with self.lock:
            return copy.deepcopy(self.data["patch_sources"])

    def get_patch(self, pid):
        with self.lock:
            p = self.data["patch_sources"].get(pid)
            if p is None:
                die(f"no patch source {pid!r} (see `patch-source list`)")
            return copy.deepcopy(p)

    def put_patch(self, pid, rec):
        with self.lock:
            self.data["patch_sources"][pid] = rec
            self.save()

    def del_patch(self, pid):
        with self.lock:
            self.data["patch_sources"].pop(pid, None)
            if self.data["last"].get("patch") == pid:
                self.data["last"]["patch"] = ""
            self.save()

    # ---- local servers
    def servers(self):
        with self.lock:
            return copy.deepcopy(self.data["servers"])

    def get_server(self, sid):
        with self.lock:
            p = self.data["servers"].get(sid)
            if p is None:
                die(f"no local server {sid!r} (see `server list`)")
            return copy.deepcopy(p)

    def put_server(self, sid, rec):
        with self.lock:
            self.data["servers"][sid] = rec
            self.save()

    def del_server(self, sid):
        with self.lock:
            self.data["servers"].pop(sid, None)
            for p in self.data["patch_sources"].values():
                if p.get("server_id") == sid:
                    p["server_id"] = None
            if self.data["last"].get("server") == sid:
                self.data["last"]["server"] = ""
            self.save()


# ================================================================= v3.0 -> v3.1 migration
PATCH_KEYS = ("name", "url", "ref", "commit", "status", "added", "installed", "cfg_name",
              "cfg_schema", "client_versions", "fingerprints", "dispatch_default", "platforms",
              "patchset", "linux")


def migrate_profiles(data, profiles, data_dir):
    """Split v3.0 profiles into patch sources and local servers (in place, into `data`).
    profile with a repo        -> patch source (same id: game dirs remember it) + the server it
                                  built, if any (a local server, linked)
    profile from add-local     -> local server (existing dir, ready) + a patch source if it had
                                  a repo (linked)
    Nothing is moved: the old <data>/profiles/<id> directory stays the home of both."""
    home = "profiles"
    for pid, r in (profiles or {}).items():
        if not isinstance(r, dict) or not re.fullmatch(r'[a-z0-9][a-z0-9\-]{0,63}', pid or ""):
            continue
        srv = r.get("server") or None
        sid = None
        if srv:
            sid = pid
            ext = srv.get("external_dir")
            sdir = ext or os.path.join(data_dir, home, pid, "server")
            art = srv.get("artifact") or ""
            built = bool(art) and os.path.isfile(os.path.join(sdir, art))
            data["servers"].setdefault(sid, {
                "id": sid, "name": r.get("name") or pid,
                "kind": "existing" if ext else "built",
                "home": os.path.join(home, pid), "dir": ext or None,
                "artifact": art, "java": srv.get("java"), "mongo_port": srv.get("mongo_port"),
                "config_set": srv.get("config_set") or [], "commit": srv.get("commit"),
                "source": pid if r.get("url") else None, "added": r.get("added") or time.time(),
                "status": "ready" if (ext or built) else "not built", "problems": [],
                "migrated": True})
        if r.get("url"):
            rec = {k: copy.deepcopy(r.get(k)) for k in PATCH_KEYS}
            rec.update(id=pid, home=os.path.join(home, pid), server_id=sid,
                       has_server=bool(r.get("has_server")) or bool(srv and not srv.get("external_dir")),
                       server_cfg=None, migrated=True)
            rec["status"] = rec.get("status") or "added"
            rec["patchset"] = rec.get("patchset") or {}
            data["patch_sources"].setdefault(pid, rec)
    last = data.get("last") or {}
    if last.get("profile"):
        lp = last["profile"]
        if lp in data["patch_sources"]:
            last["patch"] = lp
        if lp in data["servers"]:
            last["server"] = lp
    last.pop("profile", None)
