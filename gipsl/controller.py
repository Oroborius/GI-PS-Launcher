"""GUI-independent facade over the core (no tkinter here, so it is fully testable).

The GUI calls Controller methods; anything slow runs as a Job: a worker thread with its own
common.JobContext (log/progress/confirm/cancel). The GUI polls Job.poll() from its mainloop
(root.after) and answers confirmation requests with Job.answer()."""
import collections, os, queue, threading, time

from . import common
from .ansi import AnsiLog
from .common import JobContext, LauncherError, log, set_ctx


# ================================================================= jobs
class ConfirmRequest:
    def __init__(self, title, details, labels=None):
        self.title, self.details, self.labels = title, details, labels
        self.answer = None
        self.event = threading.Event()


class Job:
    """fn(*args, **kw) in a worker thread. Events from poll():
    ("log", line) ("progress", done, total, label) ("overall", info) ("build", info)
    ("confirm", ConfirmRequest) ("done", ok: bool, message: str). "build" = a server build's
    staged progress (common.BuildProgress.info())."""
    def __init__(self, name, fn, *args, **kw):
        self.name, self.fn, self.args, self.kw = name, fn, args, kw
        self.q = queue.Queue()
        self.ctx = JobContext(log=lambda m: self.q.put(("log", m)),
                              progress=lambda d, t, l="": self.q.put(("progress", d, t, l)),
                              confirm=self._confirm,
                              overall=lambda info: self.q.put(("overall", info)),
                              build=lambda info: self.q.put(("build", info)))
        self.done = threading.Event()
        self.ok = None
        self.result = None
        self.error = None
        self.thread = threading.Thread(target=self._run, name=f"job-{name}", daemon=True)

    def start(self):
        self.thread.start()
        return self

    def _run(self):
        set_ctx(self.ctx)
        msg = ""
        common.flog(f"job start: {self.name}")
        try:
            self.result = self.fn(*self.args, **self.kw)
            self.ok = True
            msg = f"{self.name}: done"
        except LauncherError as e:
            self.ok, self.error = False, str(e)
            msg = f"{self.name}: {'cancelled' if str(e) == 'cancelled' else 'failed: ' + str(e)}"
        except SystemExit as e:
            self.ok = e.code in (0, None)
            self.error = None if self.ok else f"exit {e.code}"
            msg = f"{self.name}: " + ("done" if self.ok else f"failed (exit {e.code})")
        except BaseException as e:               # never let a worker die silently
            self.ok, self.error = False, f"{type(e).__name__}: {e}"
            msg = f"{self.name}: failed: {self.error}"
            from . import applog
            applog.exception(f"job {self.name} crashed")
        finally:
            set_ctx(None)
            if self.ok and self.result is False:  # e.g. install declined at the confirm step
                msg = f"{self.name}: not done (declined)"
            common.flog(f"job end: {msg}", 20 if self.ok else 40)
            self.q.put(("done", bool(self.ok), msg))
            self.done.set()

    def _confirm(self, title, details, labels=None):
        req = ConfirmRequest(title, details, labels)
        self.q.put(("confirm", req))
        while not req.event.wait(0.2):
            if self.ctx.cancelled.is_set():
                return False
        return bool(req.answer)

    @staticmethod
    def answer(req, yes):
        req.answer = bool(yes)
        req.event.set()

    def cancel(self):
        self.ctx.cancel()

    @property
    def running(self):
        return self.thread.is_alive()

    def poll(self, limit=500):
        out = []
        while len(out) < limit:
            try:
                out.append(self.q.get_nowait())
            except queue.Empty:
                break
        return out

    def wait(self, timeout=None):
        return self.done.wait(timeout)


# ================================================================= log tail
PACKET_MARKERS = ("SEND:", "RECV:")


class LogTail:
    """Incremental reader of a growing log file (handles truncation and rotation). Keeps the
    last `keep` lines before packet filtering. `ansi=True` returns styled runs per line."""
    def __init__(self, path, hide_packets=True, keep=5000, *, ansi=False):
        self.path = path
        self.hide_packets = hide_packets
        self.raw = collections.deque(maxlen=keep)
        self.offset = 0
        self.ident = None
        self.partial = b""
        self.ansi = AnsiLog() if ansi else None

    def visible(self, line):
        if not self.hide_packets:
            return True
        text = "".join(run[0] for run in line) if self.ansi else line
        return not any(m in text for m in PACKET_MARKERS)

    def read_new(self):
        """New complete lines since the last call, filtered."""
        try:
            st = os.stat(self.path)
        except OSError:
            return []
        ident = (st.st_dev, st.st_ino) if os.name != "nt" else None
        if (self.ident is not None and ident != self.ident) or st.st_size < self.offset:
            self.offset, self.partial = 0, b""      # rotated or truncated: start over
            if self.ansi:
                self.ansi = AnsiLog()
        self.ident = ident
        if st.st_size == self.offset:
            return []
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                data = fh.read(4 << 20)
                self.offset = fh.tell()
        except OSError:
            return []
        data = self.partial + data
        parts = data.split(b"\n")
        self.partial = parts.pop()
        new = [p.decode("utf-8", "replace").rstrip("\r") for p in parts]
        if self.ansi:
            new = [self.ansi.line(line) for line in new]
        self.raw.extend(new)
        return [l for l in new if self.visible(l)]

    def lines(self):
        """All kept lines through the current filter (after toggling it)."""
        return [l for l in self.raw if self.visible(l)]


# ================================================================= controller
LANGUAGES = ("English", "Japanese", "Chinese", "Korean")


class Controller:
    def __init__(self, settings):
        self.st = settings
        self.jobs = []
        self.locks = {}                      # "patch:<id>" / "server:<id>" -> the Job holding it
        self._lk = threading.Lock()

    # ---- jobs
    def busy_with(self, *keys):
        """Name of a running job that holds one of these keys (None: free)."""
        with self._lk:
            for k in keys:
                j = self.locks.get(k)
                if j is not None and j.running:
                    return j.name
        return None

    def run_job(self, name, fn, *args, locks=(), **kw):
        """locks: resource keys ("patch:<id>", "server:<id>") — one job at a time per patch
        source / local server; a second one is refused with LauncherError("busy ...")."""
        with self._lk:
            for k in locks:
                o = self.locks.get(k)
                if o is not None and (o.running or not o.done.is_set()):
                    raise LauncherError(f"busy: '{o.name}' is still running for this "
                                        f"{'patch source' if k.startswith('patch:') else 'server'}"
                                        f" — wait for it to finish (or cancel it)")
            j = Job(name, fn, *args, **kw)
            for k in locks:
                self.locks[k] = j
            j.start()
        self.jobs.append(j)
        self.jobs = [x for x in self.jobs if x.running or x is j or not x.q.empty()]
        return j

    def running_jobs(self):
        return [j for j in self.jobs if j.running]

    def cancel_all(self):
        for j in self.running_jobs():
            j.cancel()

    # ---- versions
    def official_cache_file(self):
        return self.st.cache_file("official-versions.json")

    def cached_official_versions(self):
        """Whatever is cached (even stale) — never touches the network."""
        from .sources import official
        c = official._read_cache(self.official_cache_file()) or official._seed_from_gm()
        return (c["versions"], c["ts"], c.get("source", "cache")) if c else ([], 0, "none")

    def official_versions(self, refresh=False):
        """Network when the cache is stale or refresh — call it inside a Job."""
        from .sources import official
        return official.list_versions(self.official_cache_file(), refresh)

    def refresh_mirrors(self):
        """Re-read every saved mirror's listing (inside a Job). Returns {url: error|None}."""
        from .sources.mirror import list_mirror_versions
        out = {}
        for m in self.st["mirrors"]:
            try:
                self.st.set_mirror_versions(m["url"], list_mirror_versions(m["url"]))
                out[m["url"]] = None
            except LauncherError as e:
                out[m["url"]] = str(e)
                log(f"mirror {m['name']}: {e}")
        return out

    def add_mirror(self, url, name=""):
        """Validate (network — inside a Job) and save a mirror."""
        from .sources.mirror import list_mirror_versions
        got = list_mirror_versions(url.strip())
        self.st.add_mirror(url.strip(), name.strip())
        self.st.set_mirror_versions(url.strip(), got)
        log(f"mirror added: {', '.join(e['version'] for e in got)}")
        return got

    def remove_mirror(self, url):
        return self.st.remove_mirror(url)

    def version_entries(self):
        """Download dropdown: [{label, version, source, url, name, languages}] — official
        (cached list) then each mirror, newest first within a source."""
        out = []
        vs, _, _ = self.cached_official_versions()
        for v in sorted(vs, key=common.version_key, reverse=True):
            out.append({"label": f"{v}  (official)", "version": v, "source": "official",
                        "url": None, "name": "official", "languages": list(LANGUAGES)})
        for m in self.st["mirrors"]:
            for e in sorted(m.get("versions") or [], key=lambda e: common.version_key(e["version"]),
                            reverse=True):
                kind = "" if e.get("modified") is None else \
                    (", modified" if e["modified"] else ", official files")
                out.append({"label": f"{e['version']}  (mirror {m['name']}{kind})",
                            "version": e["version"], "source": "mirror", "url": e["url"],
                            "name": m["name"], "languages": e.get("languages") or [],
                            "content_hash": e.get("content_hash"), "modified": e.get("modified")})
        return out

    # ---- library
    def installed(self):
        from . import library
        return library.scan(self.st)

    def installed_entry(self, version):
        for e in self.installed():
            if e["version"] == version or e["path"] == version:
                return e
        return None

    # ---- patch sources (client side)
    def patch_sources(self):
        return self.st.patch_sources()

    def patches_for(self, version):
        """[{id, name, status, ok, why, rec}] — compatibility with the installed `version`."""
        from . import profiles
        e = self.installed_entry(version) if version else None
        out = []
        for pid, rec in sorted(self.st.patch_sources().items()):
            ok, why = None, []
            if e is not None:
                try:
                    ok, why = profiles.rec_compat(rec, e["path"], e["version"])
                except LauncherError as ex:
                    ok, why = False, [str(ex)]
            out.append({"id": pid, "name": rec.get("name") or pid, "status": rec.get("status"),
                        "ok": ok, "why": why, "rec": rec})
        return out

    def patch_add(self, url, ref=None, name=None, version=None):
        from . import profiles
        game = ver = None
        if version:
            e = self.installed_entry(version)
            if e:
                game, ver = e["path"], e["version"]
        return profiles.add_source(self.st, url.strip(), ref or None, name or None, game, ver)

    def patch_install(self, pid, version, update=False, host_server=False):
        """Install (or update) the client patch; with host_server also build the paired
        server afterwards (a separate step — the patch install never needs it)."""
        from . import localservers, profiles
        e = self.installed_entry(version)
        if e is None:
            common.die(f"version {version!r} is not installed — download it first")
        ok = profiles.install_source(self.st, pid, e["path"], e["version"], update=update)
        if ok and host_server:
            # the hash warning (if any) was answered by the install already
            return bool(localservers.build_server(self.st, pid))
        return ok

    def update_all(self):
        """Pull the latest for every installed patch source and rebuild each paired built
        server IN PLACE (its database/save is kept, never recreated). Logs progress and
        returns [(pid, outcome)]. Backs the launcher's Update button and the CLI `update`."""
        from . import profiles
        games = self.installed()
        built_by_source = {}
        for sid, rec in self.st.servers().items():
            if rec.get("kind") == "built" and rec.get("source"):
                built_by_source.setdefault(rec["source"], sid)
        results = []
        for pid, rec in sorted(self.st.patch_sources().items()):
            if rec.get("status") != "installed":
                continue
            # pick a compatible installed game version (fall back to the first installed)
            ver = None
            for e in games:
                try:
                    ok, _why = profiles.rec_compat(rec, e["path"], e["version"])
                except Exception:
                    ok = True
                if ok:
                    ver = e["version"]
                    break
            if ver is None and games:
                ver = games[0]["version"]
            if ver is None:
                results.append((pid, "skipped - no game version installed"))
                common.log(f"update: {pid}: skipped (no game version installed)")
                continue
            sid = built_by_source.get(pid)
            common.log(f"update: {pid}: pulling latest from repo"
                       + (" + rebuilding server in place (save kept)" if sid is not None else ""))
            try:
                ok = self.patch_install(pid, ver, update=True, host_server=sid is not None)
                outcome = ("updated + server rebuilt in place (save kept)" if sid is not None
                           else "patch updated") if ok else "update failed"
            except common.LauncherError as ex:
                msg = str(ex)
                if sid is not None and "running" in msg.lower():
                    msg = "server is running - stop it first, then Update"
                outcome = f"failed: {msg}"
            results.append((pid, outcome))
            common.log(f"update: {pid}: {outcome}")
        if not results:
            results.append(("(none)", "no patch installed yet - add one in the Patches tab"))
            common.log("update: nothing installed to update yet")
        return results

    def check_launcher_update(self):
        """Check the GI-PS-Launcher GitHub 'latest release' (forgejo as fallback) against this build. Returns
        {current, latest, newer, url, notes}; newer=False with an 'error' on any failure (offline,
        rate-limited, etc.) so the caller can stay quiet."""
        import json

        from . import __version__
        api = "https://api.github.com/repos/Oroborius/GI-PS-Launcher/releases/latest"   # primary
        rels = "https://github.com/Oroborius/GI-PS-Launcher/releases"
        gh = "https://git.wyrd.games/api/v1/repos/oroborius/GI-PS-Launcher/releases/latest"  # fallback
        try:
            try:
                with common.http_open(api, timeout=15) as r:
                    rel = json.load(r)
            except Exception as e:                   # GitHub down: the forgejo copy
                common.log(f"launcher update check: {api} failed ({e}) — trying git.wyrd.games")
                with common.http_open(gh, timeout=15) as r:
                    rel = json.load(r)
        except Exception as e:                       # offline / API down — never fail the update
            return {"current": __version__, "latest": None, "newer": False,
                    "url": rels, "error": str(e)}
        tag = (rel.get("tag_name") or "").lstrip("vV")
        newer = bool(tag) and common.version_key(tag) > common.version_key(__version__)
        return {"current": __version__, "latest": tag or None, "newer": newer,
                "url": rel.get("html_url") or rels, "notes": (rel.get("body") or "").strip()}

    def gui_update(self):
        """Backend for the launcher's Update button: pull the latest patches + rebuild hosted
        servers (update_all), THEN check whether a newer launcher release exists. Returns
        {"results": [(pid, outcome)...], "launcher": {...}}."""
        results = self.update_all()
        return {"results": results, "launcher": self.check_launcher_update()}

    def patch_remove(self, pid):
        from . import library, profiles
        profiles.remove_source(self.st, pid, library.all_game_dirs(self.st))

    def patch_link(self, pid, sid):
        from . import profiles
        profiles.link_server(self.st, pid, sid)

    # ---- local servers (hosting side)
    def servers(self):
        return self.st.servers()

    def server_rows(self):
        """[(id, rec, running)] with each record's status re-checked against its directory."""
        from . import localservers
        out = []
        for sid in sorted(self.st.servers()):
            try:
                rec = localservers.refresh(self.st, sid)
                run = localservers.status(self.st, sid)["running"]
            except LauncherError:
                continue
            out.append((sid, rec, run))
        return out

    def server_add_existing(self, path, name=None, jar=None, java=None, link=None,
                            mongo_dbpath=None, mongo_new_db=False):
        """Existing server directory, used in place — no repo URL. mongo_dbpath: the MongoDB
        data dir it already uses (chosen in the dialog); mongo_new_db: an explicit new DB."""
        from . import localservers
        return localservers.add_existing(self.st, path, name or None, jar or None,
                                         int(java) if java else None, link or None,
                                         mongo_dbpath=mongo_dbpath or None,
                                         mongo_new_db=bool(mongo_new_db))

    def mongo_candidates(self, path):
        """(MongoDB data dirs found next to a server dir, its config.json port)."""
        from . import localservers
        return localservers.find_mongo_dbpaths(path), localservers.mongo_port_of(path)

    def server_set_db(self, sid, mongo_dbpath=None, mongo_new_db=False):
        from . import localservers
        return localservers.set_db(self.st, sid, mongo_dbpath or None, bool(mongo_new_db))

    def server_build(self, source, name=None, version=None):
        """version: the game the server is meant for (content-hash warning), default: the
        last used installed version (no check when nothing is installed)."""
        from . import localservers
        e = self.installed_entry(version or self.st["last"].get("version") or "") or \
            (self.installed() or [None])[0]
        return localservers.build_server(self.st, source, name or None,
                                         game=e["path"] if e else None,
                                         version=e["version"] if e else None, force=True)

    def server_remove(self, sid):
        from . import localservers
        localservers.remove_server(self.st, sid)

    # ---- dispatch
    def dispatch_entries(self, pid=None):
        """Server address choices: the patch source's dispatch_default first, then saved ones."""
        out = []
        if pid:
            try:
                d = self.st.get_patch(pid).get("dispatch_default")
                if d:
                    out.append(d)
            except LauncherError:
                pass
        for e in self.st["dispatch_entries"]:
            if e not in out:
                out.append(e)
        if not out:
            out.append("http://" + self.st["listen"])
        return out

    def add_dispatch(self, entry):
        """Validate and save; returns the normalized URL. Raises LauncherError if invalid."""
        from .cfg import parse_dispatch
        url = parse_dispatch(entry, "dispatch")["url"]
        self.st.add_dispatch(url)
        return url

    def remove_dispatch(self, entry):
        self.st.remove_dispatch(entry)

    # ---- downloads / verify / patch state
    def download(self, entry, langs, with_videos=False):
        if entry["source"] == "official":
            from .sources.official import download_official
            return download_official(entry["version"], list(langs), self.st.library, with_videos)
        from .sources.mirror import download_custom
        return download_custom(entry["url"], entry["version"], ",".join(langs) or "none",
                               self.st.library, settings=self.st)

    def verify(self, version, quick=False):
        from . import library, profiles
        from .verify import verify_game
        rep = verify_game(library.game_dir(self.st, version), profiles.all_patch_hashes(self.st),
                          quick=quick)
        for line in rep.lines():
            log(line)
        if not rep.good:
            common.die(rep.summary())
        return rep

    # ---- content hash / pack for mirror
    def game_hash(self, path, fast=False):
        """Content hash of an install (inside a Job: reads every changed file once)."""
        from . import contenthash as ch
        r = ch.from_pkg_version(path) if fast else ch.compute(self.st, path)
        for line in ch.describe(r):
            log(line)
        if not fast:
            ch.record(self.st, path, r, verified=False, source="computed")
        return r

    def recorded_hash(self, path):
        from . import contenthash as ch
        return ch.recorded(self.st, path)

    def packed_hash(self, out):
        """content_hash read back from a packed version folder's gameassets.cfg."""
        from .cfg import parse_asset_cfg
        p = os.path.join(out, common.ASSET_CFG)
        try:
            with open(p, encoding="utf-8") as fh:
                return parse_asset_cfg(fh.read(), p).get("content_hash")
        except (OSError, LauncherError):
            return None

    def pack_defaults(self, path):
        """{out_root, version, languages, total, estimate, free} for the Pack dialog."""
        from . import pack
        from .common import free_space
        from .verify import installed_languages
        out = pack.default_out_root(path)
        try:
            ver = pack.game_version(path)
        except pack.PackError:
            ver = ""
        free, _ = free_space(out)
        return {"out_root": out, "version": ver, "languages": installed_languages(path),
                "free": free}

    def pack_estimate(self, path, languages, level):
        from . import pack
        return pack.estimate(path, languages, level)

    def pack_game(self, path, out_root, version=None, level=9, chunk=2 << 30, languages=None):
        """Pack for mirror (inside a Job). Never writes into or deletes the game."""
        from . import contenthash as ch, pack
        try:
            res = pack.pack_for_mirror(path, out_root, version or None, int(level), int(chunk),
                                       list(languages) if languages is not None else None,
                                       ch.cache_dir_of(self.st))
        except (pack.PackError, OSError) as e:
            common.die(f"{e}\nstopped; Pack again with the same output folder to resume.")
        ch.record(self.st, path, res["content"], verified=False, source="pack",
                  packed_to=res["out"])
        return res

    def restore_stock(self, version):
        from . import library, patchstate
        return patchstate.restore_stock(library.game_dir(self.st, version))

    # ---- launch
    def launch_log(self):
        return os.path.join(self.st.logs_dir(), "launch.log")

    def launch_offer(self, pid, dispatch):
        """The local server a launch to `dispatch` would offer to start (None: no offer)."""
        from .launch import server_offer, target
        try:
            return server_offer(self.st, pid, target(self.st, pid, dispatch))
        except LauncherError:
            return None

    def launch_preflight(self, version, pid, dispatch, start_server=None):
        """Run as a Job before launch(): the start-the-local-server offer (a confirm dialog,
        only for the local default address with a stopped local server) and dependency checks."""
        from .launch import preflight
        return preflight(self.st, version, pid, dispatch, start_server=start_server)

    def launch(self, version, pid, dispatch):
        """Start `run` as a detached process (patch on launch + dispatch + game); its output
        goes to launch_log(). The server offer was answered in launch_preflight, so the child
        never asks. Returns the Popen."""
        from .cfg import parse_dispatch
        from .launch import child_env
        from .server import spawn_detached
        d = parse_dispatch(dispatch, "dispatch")["url"]
        self.st["last"].update(version=version, patch=pid, dispatch=d)
        self.st.save()
        os.makedirs(self.st.logs_dir(), exist_ok=True)
        with open(self.launch_log(), "a") as fh:
            fh.write(f"\n==== launch {time.strftime('%Y-%m-%d %H:%M:%S')} {version} {pid} {d}\n")
        return spawn_detached(["run", "-v", version, "--patch", pid, "--dispatch", d,
                               "--no-start-server", "--hash-ok"], self.launch_log(),
                              env=child_env(self.st))

    # ---- local server processes
    def server_logs(self, sid):
        from . import localservers
        return localservers.server_logs(self.st, sid)

    def server_log_tail(self, sid, hide_packets=None):
        hp = self.st["server_log_filter"] if hide_packets is None else hide_packets
        return LogTail(os.path.join(self.server_logs(sid), "server.log"), hp, ansi=True)

    def server_status(self, sid):
        from . import localservers
        return localservers.status(self.st, sid)

    def server_version_info(self, sid):
        from . import localservers
        return localservers.version_report(self.st, sid)

    def server_start(self, sid, wait=300):
        from .launch import start_local_server
        return start_local_server(self.st, sid, wait)

    def server_stop(self, sid, wait=90):
        from . import localservers
        from .server import server_listen, stop_server
        spec = localservers.server_spec(self.st, sid)
        logs = spec["logs"]
        stop_server(logs, os.path.join(logs, "run-server.pid"),
                    None if spec.get("run") else server_listen(spec["dir"], self.st["listen"]), wait)

    def send_command(self, sid, cmd):
        from .server import send_console
        cmd = cmd.strip()
        if not cmd:
            return None
        return send_console(self.server_logs(sid), cmd)

    def set_log_filter(self, hide):
        self.st["server_log_filter"] = bool(hide)
        self.st.save()

    def server_questing(self, sid):
        """Current Quest Mode for a local server (default on — the ProLinux patcher.cfg enables it)."""
        if not sid:
            return True
        q = self.st.get_server(sid).get("questing_enabled")
        return True if q is None else bool(q)

    def set_server_questing(self, sid, enabled):
        """Toggle Quest Mode for a local server; applied on next (re)start (saved per server)."""
        rec = self.st.get_server(sid)
        rec["questing_enabled"] = bool(enabled)
        self.st.put_server(sid, rec)
        log(f"local server {sid}: quest mode {'ON' if enabled else 'OFF'} (restart to apply)")

    def server_coop_quests(self, sid):
        """Current Seamless Co-op setting for a local server (default off, as in the official game)."""
        return bool(sid and self.st.get_server(sid).get("coop_quests"))

    def set_server_coop_quests(self, sid, enabled):
        """Toggle Seamless Co-op for a local server; applied on next (re)start (saved per server)."""
        rec = self.st.get_server(sid)
        rec["coop_quests"] = bool(enabled)
        self.st.put_server(sid, rec)
        log(f"local server {sid}: Seamless Co-op {'ON' if enabled else 'OFF'} (restart to apply)")

    def server_shared_loot(self, sid):
        """Current Shared Loot setting for a local server (default on; only used with Seamless Co-op)."""
        v = self.st.get_server(sid).get("shared_loot") if sid else None
        return True if v is None else bool(v)

    def set_server_shared_loot(self, sid, enabled):
        """Toggle Shared Loot for a local server; applied on next (re)start (saved per server)."""
        rec = self.st.get_server(sid)
        rec["shared_loot"] = bool(enabled)
        self.st.put_server(sid, rec)
        log(f"local server {sid}: Shared Loot {'ON' if enabled else 'OFF'} (restart to apply)")

    def server_host_quests(self, sid):
        """Current "Show each other's quests" setting (default off; only used with Seamless Co-op)."""
        return bool(sid and self.st.get_server(sid).get("host_quests"))

    def set_server_host_quests(self, sid, enabled):
        """Toggle "Show each other's quests" for a local server; applied on next (re)start."""
        rec = self.st.get_server(sid)
        rec["host_quests"] = bool(enabled)
        self.st.put_server(sid, rec)
        log(f"local server {sid}: Show each other's quests {'ON' if enabled else 'OFF'} (restart to apply)")

    def server_full_teams(self, sid):
        """Current Full teams setting (default off; only used with Seamless Co-op)."""
        return bool(sid and self.st.get_server(sid).get("full_teams"))

    def set_server_full_teams(self, sid, enabled):
        """Toggle Full teams for a local server; applied on next (re)start."""
        rec = self.st.get_server(sid)
        rec["full_teams"] = bool(enabled)
        self.st.put_server(sid, rec)
        log(f"local server {sid}: Full teams {'ON' if enabled else 'OFF'} (restart to apply)")

    # ---- per-server config editor (gipsl.serverconfig)
    def _server_patch_config_set(self, rec):
        src = rec.get("source")
        if src and src in self.st.patch_sources():
            return (self.st.get_patch(src).get("server_cfg") or {}).get("config_set") or []
        return []

    def server_compat(self, sid):
        """The stamp a config profile must match to be imported onto this server
        (serverKind from its patch source, gameVersion from the build)."""
        from . import serverconfig
        rec = self.st.get_server(sid) if sid else {}
        src = rec.get("source")
        patch = self.st.get_patch(src) if src and src in self.st.patch_sources() else {}
        kind = src or rec.get("kind") or "unknown"
        ver = rec.get("version") or patch.get("version") or patch.get("game") or "unknown"
        return serverconfig.compat_stamp(kind, ver)

    def server_config_values(self, sid):
        """Current effective value of every editor field: the live config.json with the patch
        source's config_set and then this server's overrides layered on (as applied at start)."""
        from . import localservers, serverconfig
        rec = self.st.get_server(sid)
        sdir = localservers.server_dir(self.st, sid)
        return serverconfig.effective_values(sdir, self._server_patch_config_set(rec),
                                              rec.get("config_overrides"))

    def server_config_save(self, sid, edits):
        """Apply a {path: value} edit map as per-server config overrides (win on every restart)."""
        from . import serverconfig
        rec = self.st.get_server(sid)
        rec["config_overrides"] = serverconfig.apply_edits(rec.get("config_overrides"), edits)
        self.st.put_server(sid, rec)
        log(f"local server {sid}: saved {len(rec['config_overrides'])} config override(s) "
            f"(restart to apply)")
        return rec["config_overrides"]

    def server_config_reset(self, sid):
        """Clear all per-server config overrides (back to the patch source / build defaults)."""
        rec = self.st.get_server(sid)
        rec["config_overrides"] = []
        self.st.put_server(sid, rec)
        log(f"local server {sid}: config overrides cleared (restart to apply)")

    def server_config_official_defaults(self, sid):
        """Set this server to the official Genshin 7.0.0 defaults (as per-server overrides)."""
        from . import serverconfig
        rec = self.st.get_server(sid)
        edits = {p: v for p, v in serverconfig.official_defaults().items()}
        rec["config_overrides"] = serverconfig.apply_edits(rec.get("config_overrides"), edits)
        self.st.put_server(sid, rec)
        log(f"local server {sid}: set {len(edits)} setting(s) to official 7.0.0 defaults "
            f"(restart to apply)")
        return rec["config_overrides"]

    def server_config_export(self, sid, path, name=None):
        """Write this server's config overrides to a portable .gipsprofile file."""
        import json

        from . import serverconfig
        rec = self.st.get_server(sid)
        c = self.server_compat(sid)
        prof = serverconfig.export_profile(rec.get("config_overrides"), c["serverKind"],
                                           c["gameVersion"], name, rec.get("banner_edits"))
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(prof, fh, indent=1)
        return prof

    def server_config_import(self, sid, path):
        """Load a .gipsprofile and apply it if compatible with this server: config overrides plus any
        banner edits (re-applied to this build's banner files; a banner id missing on this build is
        skipped, not fatal). Raises on incompatibility. Returns the profile with banner counts."""
        from . import bannerconfig, localservers, serverconfig
        rec = self.st.get_server(sid)
        prof = serverconfig.load_profile(path)
        target = self.server_compat(sid)
        if not serverconfig.compatible(prof.get("compat", {}), target):
            raise LauncherError(f"That profile is for {prof.get('compat')}, which is not "
                                f"compatible with this server ({target}).")
        rec["config_overrides"] = prof["overrides"]
        sdir = localservers.server_dir(self.st, sid)
        applied, skipped, kept = 0, 0, {}
        for bid, fields in (prof.get("bannerEdits") or {}).items():
            try:
                bannerconfig.apply_edit(sdir, bid, fields)
                kept[bid] = fields
                applied += 1
            except (ValueError, OSError):
                skipped += 1
        if kept:
            merged = dict(rec.get("banner_edits") or {})
            merged.update(kept)
            rec["banner_edits"] = merged
        self.st.put_server(sid, rec)
        prof["bannersApplied"], prof["bannersSkipped"] = applied, skipped
        log(f"local server {sid}: imported {len(prof['overrides'])} config override(s)"
            + (f" + {applied} banner edit(s)" + (f" ({skipped} skipped)" if skipped else "")
               if (applied or skipped) else "") + " (restart to apply)")
        return prof

    # ---- gacha banner / rotation editor (gipsl.bannerconfig)
    def server_banners(self, sid):
        """Display-ready summary of every gacha banner on this server's build."""
        from . import bannerconfig, localservers
        sdir = localservers.server_dir(self.st, sid)
        return [bannerconfig.summary(e) for e in bannerconfig.load_banners(sdir)]

    def server_banner_edit(self, sid, banner_id, fields):
        """Edit one banner's name/type/featured items/currency/rotation end in place, and record the
        edit on the server record (banner_edits) so it can travel in an exported config profile."""
        from . import bannerconfig, localservers
        sdir = localservers.server_dir(self.st, sid)
        b = bannerconfig.apply_edit(sdir, banner_id, fields)
        rec = self.st.get_server(sid)
        be = rec.get("banner_edits") or {}
        cur = dict(be.get(banner_id) or {})
        for k, v in fields.items():
            if k in bannerconfig.EDITABLE:
                try:
                    cur[k] = bannerconfig.coerce_field(k, v)
                except (ValueError, TypeError):
                    pass
        be[banner_id] = cur
        rec["banner_edits"] = be
        self.st.put_server(sid, rec)
        log(f"local server {sid}: edited banner {banner_id} (restart to apply)")
        return b

    def server_banner_add(self, sid, template_file=None):
        """Clone an existing banner as a new one; returns its id."""
        from . import bannerconfig, localservers
        sdir = localservers.server_dir(self.st, sid)
        bid = bannerconfig.add_banner(sdir, template_file)
        log(f"local server {sid}: added banner {bid} (restart to apply)")
        return bid

    def server_item_names(self, sid):
        """{characters, weapons, currencies} as [(id, name)...] for the banner item pickers, read from
        the server's GM Handbook so the names are correct for this build's version."""
        from . import itemnames, localservers
        return itemnames.load_names(localservers.server_dir(self.st, sid))

    def server_banner_create(self, sid, gacha_type, fields):
        """Create a new banner of `gacha_type` from an authentic template of that type (real pity /
        weights / pools preserved), with the given name/featured items/currency/end date. Returns id."""
        from . import bannerconfig, localservers
        sdir = localservers.server_dir(self.st, sid)
        bid = bannerconfig.create_banner(sdir, gacha_type, fields)
        log(f"local server {sid}: created {bannerconfig.GACHA_TYPES.get(int(gacha_type), gacha_type)} "
            f"banner {bid} (restart to apply)")
        return bid

    def server_banner_remove(self, sid, banner_id):
        """Delete a banner from its file. Removing shifts later banners' indices in that file, so any
        recorded banner_edits for the SAME file are dropped (conservative — never a stale/misaligned
        profile; re-edit if needed). Edits and appends to other files are unaffected."""
        from . import bannerconfig, localservers
        sdir = localservers.server_dir(self.st, sid)
        bannerconfig.remove_banner(sdir, banner_id)
        rec = self.st.get_server(sid)
        be = rec.get("banner_edits") or {}
        file_pfx = banner_id.rsplit("#", 1)[0] + "#"
        kept = {bid: f for bid, f in be.items() if not bid.startswith(file_pfx)}
        if kept != be:
            rec["banner_edits"] = kept
            self.st.put_server(sid, rec)
        log(f"local server {sid}: removed banner {banner_id} (restart to apply)")

    # ---- settings
    def log_folder(self):
        from . import applog
        return applog.log_dir(self.st.data_dir)

    def open_log_folder(self):
        from . import applog
        applog.open_folder(self.log_folder())

    def diagnostics(self, out):
        from . import applog
        return applog.diagnostics(self.st, out)

    def info(self):
        return {"config": self.st.path, "data_dir": self.st.data_dir, "library": self.st.library,
                "portable": self.st.portable}

    def set_library(self, path):
        self.st.update(library=os.path.abspath(os.path.expanduser(path)) if path else "")

    def extra_games(self):
        """[(path, version or '')] of installs registered in place (outside the library)."""
        return [(e, "") if isinstance(e, str) else (e["path"], e.get("version") or "")
                for e in self.st["extra_games"]]

    def add_extra_game(self, path, version=None, verify=False):
        """Register an existing game folder in place (version detected unless given)."""
        from . import library
        return library.add_existing(self.st, path, version or None, verify)

    def remove_extra_game(self, path):
        from . import library
        library.remove_existing(self.st, path)

    # ---- dependencies
    def needed_java(self):
        """Highest Java major any local server asks for (None if none)."""
        from . import localservers
        return localservers.needed_java(self.st)

    def deps_report(self):
        """[(name, ok, detail, hint)]."""
        from . import deps
        return deps.report(java=self.needed_java())

    def deps_install(self, names=None):
        """Offer installs for missing dependencies (each confirmed; run inside a Job)."""
        from . import deps
        names = list(names) if names else [n for n, okk, _, _ in self.deps_report() if not okk]
        if not names:
            log("all dependencies are present")
            return []
        deps.ensure(names, self.st.data_dir, java=self.needed_java(), what="the launcher")
        return names

    def set_linux(self, runner="", prefix=""):
        self.st.update(linux={"runner": runner.strip(), "prefix": prefix.strip()})

    def set_fps_unlock(self, fps):
        self.st.update(fps_unlock=max(0, min(int(fps or 0), 1000)))

    def set_mods_enabled(self, enabled):
        self.st.update(mods=dict(self.st["mods"] or {}, enabled=bool(enabled)))

    def set_tls(self, verify=True, cafile=""):
        self.st.update(tls_verify=bool(verify), tls_cafile=cafile.strip())

    def set_languages(self, langs, with_videos=False):
        self.st.update(languages=[l for l in langs if l in LANGUAGES], with_videos=bool(with_videos))
