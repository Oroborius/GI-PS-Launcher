"""Official source: HoYoverse's sophon chunk CDN through GenshinManager (located next to the app
or vendored). The version list is probed live (anchored on the CDN's current 'latest' tag, then
walking down majors/minors until a whole major is empty) and cached for 24 h."""
import importlib.machinery, importlib.util, json, os, sys, time

from ..common import (VERSION_RE, Overall, check_cancel, confirm_download, die, log, stream_run,
                      version_key, write_config_ini, internal_cmd)

CACHE_TTL = 24 * 3600
_gm_mod = None
_gm_for = None


def gm_path():
    """An external GenshinManager script to use instead of the vendored copy ($GIPSL_GM), or
    None. (The vendored gipsl/vendor/genshinmanager.py is what frozen builds ship.)"""
    return os.environ.get("GIPSL_GM") or None


def load_gm():
    """GenshinManager as a module (its probe_version/get_build/plan/main API is used)."""
    global _gm_mod, _gm_for
    p = gm_path()
    if _gm_mod is None or _gm_for != p:      # $GIPSL_GM may change between calls (tests)
        if p:
            if not os.path.isfile(p):
                die(f"GIPSL_GM={p}: no such file")
            d = os.path.dirname(p)
            if d not in sys.path:
                sys.path.insert(0, d)
            loader = importlib.machinery.SourceFileLoader("gipsl_genshinmanager", p)
            spec = importlib.util.spec_from_loader("gipsl_genshinmanager", loader)
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
            _gm_mod = mod
        else:
            from ..vendor import genshinmanager
            _gm_mod = genshinmanager
        _gm_for = p
    return _gm_mod


def gm_internal_main(argv):
    """`gi-ps-launcher --internal genshinmanager ...` (child process of a download)."""
    try:
        return load_gm().main(argv)
    except SystemExit as e:            # argparse --help / usage errors
        return e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    except KeyboardInterrupt:
        print("\ninterrupted — rerun the same command to resume", flush=True)
        return 130


def latest_tag():
    data, err = load_gm().get_build("latest")
    if err:
        die(f"HoYo version query failed: {err}")
    return data["tag"]


def probe_tag(tag):
    return load_gm().probe_version(tag)


def probe_versions(probe=probe_tag, latest=latest_tag, pause=0.15, max_minor=20):
    """Ask the CDN which versions it carries. Nothing is hardcoded: start at the live
    'latest' tag, probe X.Y.0 downwards within its major, then each lower major from minor 0
    up (stopping after 2 misses that follow a hit), until a whole major has no hit."""
    top = latest()
    if not VERSION_RE.match(top or ""):
        die(f"HoYo returned a strange latest tag {top!r}")
    found = {top}
    tmaj, tmin = version_key(top)[:2]
    for minor in range(tmin, -1, -1):
        check_cancel()
        tag = f"{tmaj}.{minor}.0"
        if tag not in found and probe(tag):
            found.add(tag)
        time.sleep(pause)
    major = tmaj - 1
    while major >= 0:
        hits, misses_after_hit = 0, 0
        for minor in range(0, max_minor + 1):
            check_cancel()
            ok = probe(f"{major}.{minor}.0")
            time.sleep(pause)
            if ok:
                found.add(f"{major}.{minor}.0")
                hits += 1
                misses_after_hit = 0
            elif hits:
                misses_after_hit += 1
                if misses_after_hit >= 2:
                    break
        if not hits:
            break
        major -= 1
    return sorted(found, key=version_key)


def _seed_from_gm():
    """GenshinManager's own cache (version-cache.json), if fresh."""
    from ..common import app_dir
    cands = [os.path.join(os.path.dirname(gm_path()), "version-cache.json")] if gm_path() else []
    cands.append(os.path.join(os.path.dirname(app_dir()), "GenshinManager", "version-cache.json"))
    p = next((c for c in cands if os.path.isfile(c)), cands[-1])
    try:
        with open(p) as fh:
            c = json.load(fh)
        if time.time() - float(c["ts"]) < CACHE_TTL and all(VERSION_RE.match(v) for v in c["versions"]):
            return {"ts": float(c["ts"]), "versions": list(c["versions"]), "source": "GenshinManager cache"}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def list_versions(cache_file, refresh=False, probe=probe_tag, latest=latest_tag, pause=0.15):
    """Official versions, from the 24 h cache unless refresh. Returns (versions, ts, source)."""
    if not refresh:
        for c in (_read_cache(cache_file), None if os.environ.get("GIPSL_NO_GM_SEED") else _seed_from_gm()):
            if c and time.time() - c["ts"] < CACHE_TTL:
                return c["versions"], c["ts"], c.get("source", "cache")
    log("asking HoYo's CDN which versions it carries (metadata only) ...")
    versions = probe_versions(probe, latest, pause)
    c = {"ts": time.time(), "versions": versions, "source": "HoYo CDN"}
    os.makedirs(os.path.dirname(cache_file), exist_ok=True)
    with open(cache_file + ".tmp", "w") as fh:
        json.dump(c, fh)
    os.replace(cache_file + ".tmp", cache_file)
    log(f"{len(versions)} official version(s): {', '.join(versions)}")
    return versions, c["ts"], c["source"]


def _read_cache(p):
    try:
        with open(p) as fh:
            c = json.load(fh)
        if isinstance(c.get("versions"), list) and all(VERSION_RE.match(v) for v in c["versions"]):
            c["ts"] = float(c["ts"])
            return c
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def gm_audio(langs):
    return ",".join(langs) if langs else "none"


def official_plan(version, langs, with_videos=False):
    """What a download would fetch, from HoYo's build metadata only (getBuild + manifests, no
    game data): GenshinManager.plan() -> {version, jobs, total}. None when the GenshinManager
    in use ($GIPSL_GM) predates plan()."""
    gm = load_gm()
    if not callable(getattr(gm, "plan", None)):
        return None
    try:
        want = gm.resolve_audio(gm_audio(langs))
        return gm.plan(version, want, with_videos)
    except (ValueError, RuntimeError, OSError) as e:
        die(f"HoYo build query failed: {e}")


def present_bytes(verdir, jobs):
    """Bytes of planned files already on disk at the right size (a resumed download)."""
    have = 0
    for rel, job in jobs.items():
        try:
            if os.path.getsize(os.path.join(verdir, *rel.split("/"))) == job[0]:
                have += job[0]
        except OSError:
            pass
    return have


def download_official(version, langs, library, with_videos=False, yes=False, verify=True,
                      force=False):
    """GenshinManager -> <library>/<version>/, then config.ini and a full verify. Before any
    game data: size + free space, confirmed (GUI dialog / terminal) unless yes; too little
    space is refused unless force. The GenshinManager child always gets --yes."""
    if version != "latest" and not VERSION_RE.match(version or ""):
        die(f"bad version {version!r}")
    library = os.path.abspath(library)
    verdir = os.path.join(library, version)
    log(f"official source: resolving {version} (build metadata only) ...")
    pl = official_plan(version, langs, with_videos)
    if pl is None:
        confirm_download(f"Download Genshin Impact {version} (official CDN)", verdir, None, None,
                         yes=yes, force=force)
    else:
        have = present_bytes(verdir, pl["jobs"])
        real = pl["version"]
        confirm_download(f"Download Genshin Impact {real} (official CDN): {len(pl['jobs'])} files, "
                         f"voice-over(s): {', '.join(langs) or 'none'}"
                         + ("" if with_videos else ", cutscene videos excluded"),
                         verdir, pl["total"], max(pl["total"] - have, 0), have, yes, force)
    os.makedirs(verdir, exist_ok=True)
    cmd = internal_cmd("genshinmanager", f"-v={version}", f"-a={gm_audio(langs)}")
    if with_videos:
        cmd.append("--with-videos")
    cmd.append("--yes")                         # confirmed above (the child can't ask: piped)
    cmd += ["--machine-progress", verdir]
    log("official source -> GenshinManager " + " ".join(cmd[cmd.index("genshinmanager") + 1:]))
    ov = Overall(0, 0, "resolving the build")
    with ov:
        rc = stream_run(cmd, label="[GM]", on_line=lambda l: gm_progress_line(l, ov))
        if rc:
            die(f"official download failed (GenshinManager exit {rc}); re-run to resume/repair")
        if verify:
            ov.set_step("verifying")
            _verify_and_repair(cmd, verdir, ov)   # auto-repairs bad/missing files (resumes GM)
        ov.set_step("finishing")
        out = _finish_official(version, library, verdir, verify)
        ov.set_step("done")
        return out


def gm_progress_line(line, ov):
    """Feed a GenshinManager `@progress {json}` line into the Overall tracker (swallowed);
    other lines pass through. The first report's `have` (files already there) is the resume
    start."""
    if not line.startswith("@progress "):
        return False
    try:
        d = json.loads(line[len("@progress "):])
        total, done = int(d["total"]), int(d["done"])
        have = int(d.get("have") or 0)
    except (ValueError, KeyError, TypeError):
        return True
    first = total != ov.total               # first report (or a new plan): show it at once
    ov.total = max(total, 0)
    files = d.get("files")
    ov.step = (f"files {d.get('files_done', 0)}/{files}: downloading" if files else "downloading")
    ov.set_done(done, have, force=first)
    return True


def _verify_and_repair(cmd, verdir, ov=None, attempts=2):
    """Verify the install against pkg_version (md5 + size). On missing or bad files, delete the
    corrupt ones and re-run the GenshinManager download — a resume that re-fetches anything whose
    md5 no longer matches (GenshinManager md5-checks each existing file) — then verify again, up
    to `attempts` times. Dies only if files are still wrong after the repair passes, or on a
    structural error (e.g. no pkg_version). This is why a bad download self-heals instead of just
    being listed in the log."""
    from ..verify import verify_game
    for attempt in range(attempts + 1):
        log(f"verifying {verdir} against pkg_version (md5 + size of every file) ...")
        rep = verify_game(verdir)
        for line in rep.lines():
            log(line)
        if rep.error:
            die(f"official download: {rep.error}")
        if rep.good:
            return rep
        if attempt == attempts:
            die(f"official download: {len(rep.missing)} missing, {len(rep.bad)} bad after "
                f"{attempts} repair pass(es) — the CDN may be serving corrupt data; re-run the "
                f"download later to try again")
        removed = 0
        for rel, _why in rep.bad:
            try:
                os.remove(os.path.join(verdir, *rel.split("/")))
                removed += 1
            except OSError:
                pass
        log(f"repairing: {len(rep.missing)} missing + {len(rep.bad)} bad file(s) "
            f"(removed {removed} corrupt) — resuming the download to re-fetch them ...")
        if ov:
            ov.set_step("repairing")
        rc = stream_run(cmd, label="[GM]",
                        on_line=(lambda l: gm_progress_line(l, ov)) if ov else None)
        if rc:
            die(f"official download: repair pass failed (GenshinManager exit {rc}); re-run the "
                f"download to resume")
        if ov:
            ov.set_step("verifying")
    return rep


def _finish_official(version, library, verdir, verify):
    """Receipt -> real version ('latest' renamed), config.ini, full verify."""
    receipt = os.path.join(verdir, ".GenshinManager.json")
    try:
        with open(receipt) as fh:
            real = str(json.load(fh).get("version", ""))
    except (OSError, ValueError):
        real = ""
    if not VERSION_RE.match(real):
        die(f"download finished but {receipt} has no usable version — not writing config.ini")
    if version == "latest":
        target = os.path.join(library, real)
        if not os.path.exists(target):
            os.rename(verdir, target)
            verdir = target
            log(f"'latest' resolved to {real}: moved to {verdir}")
        else:
            log(f"'latest' resolved to {real}; {target} exists, leaving files in {verdir}")
    if not os.path.exists(os.path.join(verdir, "GenshinImpact.exe")):
        die(f"GenshinImpact.exe not found in {verdir} — download incomplete; not writing config.ini")
    write_config_ini(verdir, real)               # written last: marks the install complete
    if verify:
        try:                                     # verified md5s: later hash checks read nothing
            from .. import contenthash as ch
            from ..settings import default_data_dir
            ch.seed_cache_from_pv(verdir, os.path.join(default_data_dir(), "cache", "contenthash"))
        except Exception as e:
            log(f"note: content-hash cache not seeded ({e})")
    log(f"done: clean {real} install at {verdir}")
    return verdir, real
