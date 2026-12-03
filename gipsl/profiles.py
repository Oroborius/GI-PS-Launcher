"""Patch sources (client side). A patch source is a git repo with a patcher.cfg at its root.

add      : read patcher.cfg from the repo WITHOUT cloning it (blob-less shallow fetch), validate
           it, record the source (commit pinned).
compat   : installed version listed in client_versions AND (schema 2) every [client:X]
           fingerprint matches the game's file (or its verified stock copy, when that file is a
           patch target). Schema 1 cfgs: version only.
hashes   : (schema 2, optional) [client:X] content_hash = sha256:... (one or more). When listed,
           the game's content hash (contenthash.py, cached) is compared on install, launch and
           server build; no match = a WARNING with Continue/Cancel (GUI) or --yes (CLI) —
           never a hard block. Nothing listed = no check.
install  : full clone at the pinned commit, re-validate, check compat, show + confirm the plan
           (commands verbatim), run the per-OS build, verify and copy the client patch files
           into <source>/patch/<os>/, copy tools; Linux: shared runner + prefix, security
           payload step, cert. The paired server is NOT built here — that is a separate,
           optional action (localservers.build_server). When patch files come from the
           server's repo (`server:` paths) its sources are fetched shallowly into a temporary
           stage (no build, no resources), or taken from a local server built from this source.
The game dir is never touched here — patch files are swapped in at launch (patchstate)."""
import os, re, tempfile, time

from .cfg import check_git_url, check_ref, load_patch_cfg
from .common import (GAME_ID, PATCH_CFG, STATE_DIR, ResourceLock, check_cancel, confirm,
                     contained, ctx, die, human, log, md5_file, remove_or_die, rmtree,
                     sha256_file)
from .steps import (fill, git_clone_full, git_fetch, git_peek_file, install_file, need_git,
                    run_steps)
from . import patchstate

# subdirectories of a patch source's home (a source migrated from v3.0 shares its home with the
# local server it built: those keep `server`, `logs`, `mongodb`)
OWN_DIRS = ("repo", "patch", "tools", "stage", "client-logs")


def host_os():
    return "windows" if os.name == "nt" else "linux"


def make_id(name, existing):
    base = re.sub(r'[^a-z0-9]+', '-', (name or "profile").lower()).strip("-")[:40] or "profile"
    pid, n = base, 2
    while pid in existing:
        pid, n = f"{base}-{n}", n + 1
    return pid


# ================================================================= validation
def probe(url, ref=None):
    """Fetch only patcher.cfg (no checkout) and validate it. Returns (cfg, commit, text)."""
    need_git()
    url = check_git_url(url, "profile repo")
    ref = check_ref(ref or None, "ref")
    with tempfile.TemporaryDirectory(prefix="gipsl-probe-") as tmp:
        log(f"reading {PATCH_CFG} from {url}" + (f" @ {ref}" if ref else "") + " (no clone yet)")
        text, commit = git_peek_file(url, ref, PATCH_CFG, os.path.join(tmp, "g"))
    if text is None:
        die(f"{url} has no {PATCH_CFG} at its root — not a server profile repo")
    cfg = load_patch_cfg(None, text)
    if cfg["game"] != GAME_ID:
        die(f"{PATCH_CFG} is for game {cfg['game']!r}, this launcher handles {GAME_ID}")
    if cfg["region"] != "global":
        die(f"{PATCH_CFG} is for region {cfg['region']} (only global is supported)")
    return cfg, commit, text


def _fp_md5(game, rel):
    """md5 of a fingerprint file; if it is a patch target that is currently patched, the
    verified stock copy counts."""
    p = contained(game, rel, f"fingerprint {rel}")
    bk = patchstate.stock_path(game, rel)
    got = md5_file(p) if os.path.isfile(p) else None
    return got, (md5_file(bk) if os.path.isfile(bk) else None)


def compat(cfg, game, version):
    """(ok, [reasons]) for a game install at `game` with `version`."""
    why = []
    if version not in cfg["client_versions"]:
        why.append(f"version {version} is not supported (client_versions = "
                   f"{', '.join(cfg['client_versions'])})")
        return False, why
    fps = cfg["clients"].get(version)
    if not fps:
        if cfg["schema"] >= 2:
            why.append(f"note: no [client:{version}] fingerprint — version match only")
        return True, why
    ok = True
    for rel, algo, want in fps:
        got, stock = _fp_md5(game, rel)
        if got == want or stock == want:
            continue
        ok = False
        why.append(f"fingerprint mismatch: {rel} md5 is {got or 'missing'}, the profile "
                   f"expects {want} (a different build of {version}?)")
    return ok, why


def hash_mismatch(settings, name, hashes, game, version):
    """None when `hashes` is empty or one matches the game's content hash; else the warning
    text. Computes the hash (full scan, md5 cache in <data>/cache, so only changed files are
    read again)."""
    if not hashes:
        return None
    from . import contenthash as ch
    r = ch.compute(settings, game, "checking game files")
    if r["content_hash"] in hashes:
        log(f"game content hash {ch.short(r['content_hash'])} matches what {name} expects "
            f"for {version}")
        return None
    diff = r.get("modified_paths") or []
    return (f"This game's files ({ch.short(r['content_hash'])}, "
            f"{'modified' if r['modified'] else 'official files'}) don't match what {name} "
            f"expects for {version} ({', '.join(ch.short(h) for h in hashes)}). It may not "
            f"work." + (f" Differs from pkg_version: {'; '.join(p.split(None, 1)[-1] + ' (' + p.split()[0] + ')' for p in diff[:5])}"
                        + (f" and {r['modified_count'] - 5} more" if r.get('modified_count', 0) > 5 else "")
                        if diff else ""))


HASH_LABELS = ("Continue anyway", "Cancel")


def confirm_hashes(settings, name, hashes, game, version, yes=False):
    """Warn (never block on its own) when the game's content hash is not one the patch source
    lists: GUI Continue/Cancel dialog; CLI prints it and needs --yes (or a y on a terminal)."""
    w = hash_mismatch(settings, name, hashes, game, version)
    if not w:
        return True
    log("WARNING: " + w)
    if yes:
        log("--yes: continuing anyway")
        return True
    import textwrap
    details = (textwrap.fill(f"WARNING: {w}", 100) + f"\n\ngame folder : {game}\nexpected    : "
               + "\n              ".join(hashes)
               + "\n\nA different build or modified files can make the patch fail. "
                 "Continue anyway?")
    if not confirm("Game files don't match the patch", False, details, HASH_LABELS):
        die("stopped: the game's files don't match what the patch expects"
            + ("" if ctx() is not None else " (pass --yes to continue anyway)"))
    return True


def rec_hashes(rec, version):
    return list((rec.get("content_hashes") or {}).get(version) or [])


def check_compat(cfg, game, version):
    ok, why = compat(cfg, game, version)
    for w in why:
        log(w)
    if not ok:
        die(f"'{cfg['name']}' is not compatible with the {version} install at {game}: "
            + "; ".join(w for w in why if not w.startswith("note:")))


# ================================================================= records
def server_cfg_json(srv):
    """The [server] section as stored in a patch source record (for building it later)."""
    if not srv:
        return None
    return {k: (v if k != "config_set" else [[list(p), val] for p, val in v])
            for k, v in srv.items()}


def server_cfg_of(srv_json):
    if not srv_json:
        return None
    return dict(srv_json, config_set=[(tuple(p), v) for p, v in srv_json.get("config_set") or []])


def add_source(settings, url, ref=None, name=None, game=None, version=None):
    """Validate a patch repo's patcher.cfg (no clone) and record it. Returns the id."""
    cfg, commit, _ = probe(url, ref)
    if game and version:
        check_compat(cfg, game, version)
    existing = settings.patch_sources()
    for pid, p in existing.items():
        if p.get("url") == url.strip() and (p.get("ref") or None) == (ref or None):
            die(f"this repo is already patch source {pid!r}")
    pid = make_id(name or cfg["name"], existing)
    rec = {"id": pid, "name": name or cfg["name"], "url": url.strip(), "ref": ref or None,
           "commit": commit, "status": "added", "added": time.time(),
           "home": os.path.join("patches", pid),
           "cfg_name": cfg["name"], "cfg_schema": cfg["schema"],
           "client_versions": cfg["client_versions"],
           "fingerprints": {v: [list(x) for x in fps] for v, fps in cfg["clients"].items()},
           "content_hashes": cfg.get("content_hashes") or {},
           "dispatch_default": cfg["dispatch_default"], "has_server": bool(cfg["server"]),
           "server_cfg": server_cfg_json(cfg["server"]),
           "platforms": sorted(cfg["platforms"]), "patchset": {}, "linux": None,
           "server_id": None}
    settings.put_patch(pid, rec)
    log(f"added patch source {pid!r}: {cfg['name']} (versions {', '.join(cfg['client_versions'])}, "
        f"commit {commit[:12]}" + (", its patcher.cfg also describes a server you can host "
                                   "locally" if cfg["server"] else "") + ")")
    return pid


def link_server(settings, pid, sid):
    """Remember `sid` as the local server that goes with patch source `pid` (or unlink: None).
    Convenience only: launch offers to start it for the local default address."""
    rec = settings.get_patch(pid)
    if sid:
        settings.get_server(sid)
    rec["server_id"] = sid or None
    settings.put_patch(pid, rec)
    log(f"patch source {pid!r} " + (f"linked to local server {sid!r}" if sid else "unlinked"))


def pdir(settings, pid, *p):
    return os.path.join(settings.patch_dir(pid), *p)


def rec_compat(rec, game, version):
    """compat() from a stored record (no repo access) — used by the Play page."""
    cfg = {"schema": rec.get("cfg_schema", 1), "client_versions": rec.get("client_versions") or [],
           "clients": {v: [tuple(x) for x in fps] for v, fps in (rec.get("fingerprints") or {}).items()}}
    return compat(cfg, game, version)


def source_cfg(settings, pid):
    """The patch source's full patcher.cfg: from its checkout when installed (pinned commit),
    else read again from the repo (no clone)."""
    rec = settings.get_patch(pid)
    cfgp = pdir(settings, pid, "repo", PATCH_CFG)
    if rec.get("status") == "installed" and os.path.isfile(cfgp) and not os.path.islink(cfgp):
        return load_patch_cfg(cfgp)
    cfg, commit, _ = probe(rec["url"], rec.get("ref"))
    if commit != rec.get("commit"):
        log(f"note: {rec['url']} is now at {commit[:12]} (patch source pinned at "
            f"{(rec.get('commit') or '?')[:12]}); using its current patcher.cfg")
    return cfg


# ================================================================= install / update
def plan_text(cfg, plat, osname, values, srv_plan, lx, runtime_plan):
    L = [f"patch source : {cfg['name']}", f"repo         : {values['repo']}",
         f"platform     : {osname} (patch type {cfg['patch_type']})"]
    srv = cfg["server"]
    if srv_plan == "temp":
        L.append(f"server repo  : {srv['repo']} @ {srv['ref']} (temporary shallow checkout for "
                 f"the patch files only — nothing is built)")
    elif srv_plan == "linked":
        L.append(f"server repo  : the local server built from this source ({values['server']}) "
                 f"supplies the server-side patch files")
    for c in plat["build"]:
        L.append(f"  {osname} build (in the patch repo):  {fill(c, values, osname)}")
    for f in plat["files"]:
        L.append(f"  patch file {f['kind']}:{f['rel']} -> <game>/{f['dest']}"
                 + (f"  [sha256 {f['sha256'][:16]}…]" if f["sha256"] else "  [no sha256 pinned]"))
    for k, r in plat["tools"]:
        L.append(f"  tool {k}:{r}")
    if osname == "linux":
        L += runtime_plan
        for c in (lx or {}).get("secfile_fetch") or []:
            L.append(f"  security file step (in {values['tools']}):  {fill(c, values, osname)}")
    L.append("No server is built or started here (Local server tab / `server build --from` for "
             "that). The game dir is not modified now; the patch files are swapped in at launch.")
    return "\n".join(L)


def _linked_built_server(settings, pid, rec):
    """Dir of a local server built from this patch source (usable instead of a temp checkout
    for `server:` patch files), or None."""
    sid = rec.get("server_id")
    if not sid:
        return None
    srv = settings.servers().get(sid)
    if not srv or srv.get("kind") != "built" or srv.get("source") != pid or srv.get("status") != "ready":
        return None
    from .localservers import server_dir
    d = server_dir(settings, sid)
    return d if os.path.isdir(d) else None


RUNTIME_LABELS = ("Use existing", "Download fresh")


def choose_runtime(settings, pid, lx, runner=None, prefix=None, fresh=False, yes=False):
    """(runner, prefix, [plan lines]) for a Linux install. Explicit --runner/--prefix win, then
    the Settings overrides. Otherwise, when the cfg's runner would have to be downloaded or a
    new prefix made, existing ones on this machine (other patch sources, An Anime Game
    Launcher, Lutris, Steam) are offered — "Use existing" is the default (GUI dialog; CLI:
    used unless --fresh-runtime)."""
    from .runtime_linux import find_runtimes, runtime_needs_download
    ov = settings["linux"] or {}
    runner = runner or ov.get("runner") or ""
    prefix = prefix or ov.get("prefix") or ""
    lines = []
    if runner or prefix:
        src = "given" if (runner and runner != ov.get("runner")) or \
            (prefix and prefix != ov.get("prefix")) else "Settings"
        return runner, prefix, [f"runner/prefix: {runner or '(cfg runner)'} / "
                                f"{prefix or '(shared prefix)'} ({src})"]
    dl, newp = runtime_needs_download(lx, settings.data_dir)
    if fresh or not (dl or newp or not (lx or {}).get("runner_url")):
        return "", "", lines
    rs, ps = find_runtimes(settings, skip_pid=pid)
    if not rs and not ps:
        return "", "", lines
    r = rs[0][0] if rs else ""
    p = ps[0][0] if ps else ""
    det = ["Existing Wine runtime found on this computer:",
           f"  runner : {r or '(none found — the cfg runner is downloaded)'}"
           + (f"   [{rs[0][1]}]" if rs else ""),
           f"  prefix : {p or '(none found — a new prefix is made)'}"
           + (f"   [{ps[0][1]}]" if ps else ""), ""]
    if (lx or {}).get("runner_url"):
        det.append(f"Download fresh: {lx['runner_url']} + a new prefix in "
                   f"{os.path.join(settings.data_dir, 'prefixes')}")
    else:
        det.append("Download fresh: not possible — this patcher.cfg names no runner")
    others = [f"  runner {x} [{w}]" for x, w in rs[1:6]] + [f"  prefix {x} [{w}]" for x, w in ps[1:6]]
    if others:
        det += ["", "Also found (pick one in Settings -> Linux runner/prefix, or --runner/--prefix):"] + others
    det += ["", "An existing prefix is used as it is (nothing in it is changed by the install)."]
    text = "\n".join(det)
    if yes or ctx() is None:
        use = True
        for line in det[:3]:
            log(line)
        log("using the existing runtime (pass --fresh-runtime to download the cfg's runner "
            "instead, or --runner/--prefix to choose)")
    else:
        use = confirm("Use existing runner and prefix?", False, text, RUNTIME_LABELS)
    if not use:
        return "", "", ["runner/prefix: fresh download (your choice)"]
    return r, p, ["runner/prefix: existing ones (your choice)"]


def install_source(settings, pid, game, version, osname=None, yes=False, update=False,
                   runner=None, prefix=None, fresh_runtime=False):
    """Clone the patch repo, run the per-OS build, prepare the client patch files (+ Linux
    runner/prefix/tools). Never builds the paired server. update=True fetches the newest
    commit of the source's ref first. runner/prefix: existing ones to use (Linux).
    One job at a time per patch source (lock). A failed/cancelled first install leaves the
    source 'failed' (Install again retries; Remove deletes what is left)."""
    settings.get_patch(pid)
    with ResourceLock(settings.patch_dir(pid), "update" if update else "install", "patch source"):
        try:
            return _install_source(settings, pid, game, version, osname, yes, update, runner,
                                   prefix, fresh_runtime)
        except BaseException as e:
            try:
                rec = settings.get_patch(pid)
                if rec.get("status") != "installed":
                    rec["status"] = "failed"
                rec["last_error"] = str(e)[-2000:]
                settings.put_patch(pid, rec)
            except (SystemExit, Exception):
                pass
            raise


def _install_source(settings, pid, game, version, osname, yes, update, runner, prefix,
                    fresh_runtime):
    need_git()
    osname = osname or host_os()
    rec = settings.get_patch(pid)
    if update:
        cfg0, commit0, _ = probe(rec["url"], rec.get("ref"))
        if commit0 != rec["commit"]:
            log(f"update: {rec['commit'][:12]} -> {commit0[:12]}")
        rec["commit"] = commit0
    root = settings.patch_dir(pid)
    repo = os.path.join(root, "repo")
    log(f"cloning {rec['url']} (full) -> {repo}")
    commit = git_clone_full(rec["url"], repo, rec.get("ref"), rec["commit"])
    cfgp = os.path.join(repo, PATCH_CFG)
    if not os.path.isfile(cfgp) or os.path.islink(cfgp):
        die(f"{PATCH_CFG} vanished from the repo at {commit[:12]}")
    cfg = load_patch_cfg(cfgp)
    check_compat(cfg, game, version)
    confirm_hashes(settings, cfg["name"], cfg["content_hashes"].get(version), game, version, yes)
    plat = cfg["platforms"].get(osname)
    if not plat:
        die(f"{PATCH_CFG} has no [patch:{osname}] section — '{cfg['name']}' does not support {osname}")
    srv = cfg["server"]
    stage = os.path.join(root, "stage")
    remove_or_die(stage, f"{stage} (left by an earlier run)")
    os.makedirs(stage)
    tmp_server = None
    needs_srv = bool(srv) and (cfg["uses_server"] or any("{server}" in c for c in plat["build"])
                               or any(k == "server" for k, _ in plat["tools"]))
    linked = _linked_built_server(settings, pid, rec) if needs_srv and not update else None
    if linked:
        srv_plan, server_dir = "linked", linked
    elif needs_srv:
        srv_plan, tmp_server = "temp", os.path.join(stage, "server")
        server_dir = tmp_server
    else:
        srv_plan, server_dir = "none", os.path.join(stage, "no-server")
    tools_dir = os.path.join(root, "tools")
    values = {"repo": repo, "server": server_dir, "stage": stage, "game": game,
              "install": root, "tools": tools_dir}
    lx = cfg["linux"] or {}
    runtime_plan = []
    ov = {"runner": "", "prefix": ""}
    if osname == "linux":
        r0, p0, notes = choose_runtime(settings, pid, lx, runner, prefix, fresh_runtime, yes)
        ov = {"runner": r0, "prefix": p0}
        runtime_plan += notes
        if ov.get("runner"):
            runtime_plan.append(f"runner       : {ov['runner']} (existing)")
        elif lx.get("runner_url"):
            runtime_plan.append(f"runner       : {lx['runner_url']}\n               sha256 "
                                f"{lx['runner_sha256']} (shared by sources using the same runner)")
        else:
            runtime_plan.append("runner       : NONE — the cfg has no [linux] runner_url; set one in Settings")
        runtime_plan.append(f"prefix       : {ov.get('prefix') or 'shared, ' + os.path.join(settings.data_dir, 'prefixes')}")
        if lx.get("mono_url"):
            runtime_plan.append(f"  Wine Mono: {lx['mono_url']} (sha256 {lx['mono_sha256'][:16]}…)")
        if lx.get("dxvk_url"):
            runtime_plan.append(f"  DXVK     : {lx['dxvk_url']} (sha256 {lx['dxvk_sha256'][:16]}…)")
    from .deps import ensure
    allcmds = plat["build"] + ((lx.get("secfile_fetch") or []) if osname == "linux" else [])
    need = []
    if any(re.match(r'\s*(sh -c .*)?curl\b', c) for c in allcmds):
        need.append("curl")
    if osname == "linux":
        need += ["gcc", "openssl"]
    ensure(need, settings.data_dir, yes=yes, what=f"installing patch source {pid}")
    text = plan_text(cfg, plat, osname, values, srv_plan, lx, runtime_plan)
    if not confirm("Run these steps?", yes, text):
        log("aborted; nothing was built")
        return False

    # ---- server sources for `server:` patch files (never built here)
    if srv_plan == "temp":
        log(f"fetching server sources {srv['repo']} @ {srv['ref']} (patch files only, no build)")
        git_fetch(srv["repo"], srv["ref"], tmp_server, "server")

    # ---- platform build + verify + prepare
    check_cancel()
    run_steps(plat["build"], repo, values, osname, osname)
    roots = {"repo": repo, "server": server_dir, "stage": stage}
    out = os.path.join(root, "patch", osname + ".new")
    remove_or_die(out)
    patchset = []
    for f in plat["files"]:
        src = contained(roots[f["kind"]], f["rel"], f"{f['kind']}:{f['rel']}")
        if not os.path.isfile(src):
            die(f"patch file {f['kind']}:{f['rel']} not found after the build")
        sha = sha256_file(src)
        if f["sha256"] and sha != f["sha256"]:
            die(f"sha256 mismatch for {f['kind']}:{f['rel']}: {sha} != {f['sha256']} — refusing")
        dst = contained(out, f["dest"], f"dest {f['dest']}")
        install_file(src, dst)
        patchset.append({"dest": f["dest"], "sha256": sha, "size": os.path.getsize(dst)})
        log(f"prepared {f['dest']} ({human(os.path.getsize(dst))}, sha256 {sha[:16]}…)")
    final = os.path.join(root, "patch", osname)
    remove_or_die(final, f"the previous patch files {final}")
    os.replace(out, final)
    os.makedirs(tools_dir, exist_ok=True)
    for k, r in plat["tools"]:
        src = contained(roots[k], r, f"{k}:{r}")
        if not os.path.isfile(src):
            die(f"tool {k}:{r} not found")
        install_file(src, contained(tools_dir, r, f"tool {r}"))
    if plat["tools"]:
        log(f"{len(plat['tools'])} tool(s) -> {tools_dir}")

    # ---- linux runtime (shared runner/prefix), security payload, cert
    lrec = None
    if osname == "linux":
        from .runtime_linux import ensure_runtime, make_cert
        rt = ensure_runtime(lx, settings.data_dir, ov.get("runner", ""), ov.get("prefix", ""))
        secdir = os.path.join(tools_dir, "secfile")
        os.makedirs(secdir, exist_ok=True)
        run_steps(lx.get("secfile_fetch") or [], tools_dir, values, osname, "secfile")
        if not (os.path.isfile(os.path.join(secdir, "cert.pem")) and
                os.path.isfile(os.path.join(secdir, "key.pem"))):
            make_cert(secdir)
        payload = lx.get("sec_payload") or "OSRELWin7.1.0.bin"
        if not os.path.isfile(os.path.join(secdir, payload)):
            log(f"NOTE: {secdir}/{payload} is missing. The security-file stand-in needs HoYo's "
                f"payload there; it is a HoYo file and never shipped by a patch repo — copy it "
                f"in yourself.")
        lrec = {"runner": rt["runner"], "prefix": rt["prefix"], "sec_payload": payload,
                "secsrv_port": 443}
    rmtree(stage)
    rec = settings.get_patch(pid)              # re-read: may have been linked meanwhile
    rec.update(commit=commit, status="installed", installed=time.time(), cfg_name=cfg["name"],
               last_error=None,
               cfg_schema=cfg["schema"], client_versions=cfg["client_versions"],
               fingerprints={v: [list(x) for x in fps] for v, fps in cfg["clients"].items()},
               content_hashes=cfg.get("content_hashes") or {},
               dispatch_default=cfg["dispatch_default"], has_server=bool(srv),
               server_cfg=server_cfg_json(srv), platforms=sorted(cfg["platforms"]), linux=lrec)
    rec.setdefault("patchset", {})[osname] = patchset
    settings.put_patch(pid, rec)
    log(f"patch source {pid!r} installed at {commit[:12]}: {len(patchset)} patch file(s) ready"
        + (" (no local server needed to launch — build one separately to host it yourself)"
           if srv else ""))
    return True


def remove_source(settings, pid, games=()):
    """Put games patched by this source back to stock, then delete the source's own files.
    Local servers (also one built from it or sharing its old v3.0 directory), shared runners
    and prefixes are kept."""
    settings.get_patch(pid)
    for g in games:
        if os.path.isdir(os.path.join(g, STATE_DIR)) and patchstate.current_profile(g) == pid:
            log(f"{g}: was patched by {pid} — restoring stock files")
            patchstate.restore_stock(g)
    root = settings.patch_dir(pid)
    with ResourceLock(root, "remove", "patch source"):
        for d in OWN_DIRS + tuple(x + ".gipsl-new" for x in OWN_DIRS):
            # also after a failed/cancelled install; aborts if something still holds a file
            remove_or_die(os.path.join(root, d), f"{d} of patch source {pid}")
    try:
        os.rmdir(root)                          # only if nothing else (a server) lives there
    except OSError:
        pass
    settings.del_patch(pid)
    log(f"removed patch source {pid!r}")


# ================================================================= launch-time helpers
def patch_files(settings, pid, osname=None):
    """[{dest, src, sha256}] for ensure_state."""
    osname = osname or host_os()
    rec = settings.get_patch(pid)
    ps = (rec.get("patchset") or {}).get(osname)
    if rec.get("status") != "installed" or ps is None:
        die(f"patch source {pid!r} is not installed for {osname} yet (Patches tab: Install, or "
            f"`patch-source install {pid}`)")
    base = pdir(settings, pid, "patch", osname)
    return [{"dest": f["dest"], "src": contained(base, f["dest"], f["dest"]),
             "sha256": f["sha256"]} for f in ps]


def all_patch_hashes(settings, osname=None):
    """{dest: [(source name, sha256)]} over every installed patch source (for verify)."""
    osname = osname or host_os()
    out = {}
    for pid, rec in settings.patch_sources().items():
        for f in (rec.get("patchset") or {}).get(osname) or []:
            out.setdefault(f["dest"], []).append((rec.get("name") or pid, f["sha256"]))
    return out


def linux_runtime(settings, pid):
    rec = settings.get_patch(pid)
    lx = rec.get("linux")
    if not lx:
        die(f"patch source {pid!r} has no Linux runtime yet (install it on Linux)")
    return dict(lx, tools=pdir(settings, pid, "tools"))


def client_logs(settings, pid):
    """Logs of the client side of a launch (security-file stand-in, wine)."""
    return pdir(settings, pid, "client-logs")


# v3.0 names (kept for callers/scripts that import them)
add_profile = add_source
install_profile = lambda settings, pid, game, version, osname=None, yes=False, no_server=True, \
    update=False: install_source(settings, pid, game, version, osname, yes, update)
remove_profile = remove_source
