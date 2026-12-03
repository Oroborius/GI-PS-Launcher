"""Command line. No arguments: the GUI (tkinter), or the text wizard when tkinter / a display is
not available. Run `gi-ps-launcher.py <subcommand> -h` for details."""
import argparse, os, subprocess, sys

from .common import (PACKER_ID, VERSION_RE, LauncherError, ResourceLock, die, log, parse_audio)
from .pack import PackError, parse_level, parse_size

EPILOG = """\
typical flow (playing on someone's server):
  versions                                   list official + mirror versions (live, cached 24h)
  download -v 7.0.0 -a English               -> <library>/7.0.0/ (verified against pkg_version)
  patch-source add https://host/owner/repo   validate its patcher.cfg (no clone yet)
  patch-source install <id> -v 7.0.0         clone, confirm, prepare the client patch files
  run -v 7.0.0 --patch <id> --dispatch https://host:443    patch on launch + forwarder + client
hosting a server yourself (optional, independent of the above):
  server add-existing /path/to/server        an existing server dir, used in place (no repo)
  server build --from <patch source id>      or build the one a patcher.cfg describes
  server start|stop|cmd <id>                 background server, console commands
  run -v 7.0.0 --patch <id>                  local default 127.0.0.1:8088: offers to start it
mirrors:
  hash GAME_DIR                              content hash of an install (for patcher.cfg / mirrors)
  pack GAME_DIR OUT_ROOT                     -> OUT_ROOT/<ver>/ + OUT_ROOT/gameassets-index.cfg
  repack <root>/<ver>   index <root>   mirror add <url>
"""


def _settings(a):
    from .settings import Settings
    return Settings(portable=True if getattr(a, "portable", False) else None)


def _pick_patch(st, pid):
    pid = pid or st["last"].get("patch")
    if not pid or pid not in st.patch_sources():
        ps = st.patch_sources()
        if pid:
            st.get_patch(pid)                  # dies with "no patch source"
        if len(ps) == 1:
            return next(iter(ps))
        die("which patch source? pass --patch ID (see `patch-source list`)")
    return pid


def _pick_server(st, sid, patch=None):
    from . import localservers
    if sid:
        st.get_server(sid)
        return sid
    sid = localservers.pick_server(st, patch)
    if not sid:
        die("no local server — add one: `server add-existing PATH` or `server build --from SOURCE`")
    return sid


def _pick_version(st, v):
    v = v or st["last"].get("version")
    if not v:
        from . import library
        inst = library.scan(st)
        if len(inst) == 1:
            return inst[0]["version"]
        die("which game version? pass -v X.Y.Z (installed: "
            + (", ".join(e["version"] for e in inst) or "none") + ")")
    return v


# ---------------------------------------------------------------- subcommands
def cmd_versions(a):
    st = _settings(a)
    from .sources import official, mirror
    if not a.mirrors_only:
        try:
            vs, ts, src = official.list_versions(st.cache_file("official-versions.json"), a.refresh)
            print(f"official ({src}): {', '.join(vs)}")
        except LauncherError as e:
            print(f"official: unavailable ({e})")
    for m in st["mirrors"]:
        try:
            got = mirror.list_mirror_versions(m["url"])
            st.set_mirror_versions(m["url"], got)
            print(f"mirror {m['name']}: " + ", ".join(
                f"{e['version']} [{', '.join(e['languages']) or 'no voice'}]" for e in got))
        except LauncherError as e:
            print(f"mirror {m['name']}: unavailable ({e})")


def cmd_download(a):
    st = _settings(a)
    lib = os.path.abspath(a.outdir) if a.outdir else st.library
    if a.url:
        if a.with_videos:
            die("--with-videos applies to the official source only")
        from .sources.mirror import download_custom
        download_custom(a.url, a.version, a.audio, lib, verify=not a.no_verify, yes=a.yes,
                        force=a.force, settings=st)
    else:
        from .sources.official import download_official
        version = a.version or "latest"
        if version != "latest" and not VERSION_RE.match(version):
            die(f"bad version {version!r}")
        langs = parse_audio(a.audio)
        if langs is None:
            langs = ["English", "Japanese", "Chinese", "Korean"]
        download_official(version, langs, lib, a.with_videos, yes=a.yes, verify=not a.no_verify,
                          force=a.force)


def cmd_verify(a):
    st = _settings(a)
    from . import library, profiles
    from .verify import verify_game
    game = library.game_dir(st, _pick_version(st, a.game))
    rep = verify_game(game, profiles.all_patch_hashes(st), quick=a.quick)
    for line in rep.lines(limit=a.limit):
        print(line)
    if not rep.good:
        sys.exit(1)


def cmd_hash(a):
    st = _settings(a)
    from . import contenthash as ch, library
    game = library.game_dir(st, a.game) if not os.path.isdir(a.game) else os.path.abspath(a.game)
    if a.fast:
        r = ch.from_pkg_version(game)
    else:
        r = ch.compute(None if a.no_cache else ch.cache_dir_of(st), game)
    if a.json:
        import json
        print(json.dumps(r, indent=1, sort_keys=True))
        return
    for line in ch.describe(r):
        print(line)
    if not a.fast:
        print(f"\nfor patcher.cfg:  [client:<version>]  content_hash = {r['content_hash']}")


def cmd_pack(a):
    from .pack import pack, pack_for_mirror, write_asset_cfg, update_parent_index
    if a.cfg_only:
        if len(a.dirs) != 1:
            die("usage: pack --cfg-only OUT_DIR [-v VER]")
        out = os.path.realpath(a.dirs[0])
        if not os.path.isdir(out):
            die(f"not a directory: {out}")
        version = a.version or os.path.basename(out)
        if not VERSION_RE.match(version):
            die(f"can't tell the version from {out} — pass -v X.Y.Z")
        log(f"describing {out} as {version} (asserting unpatched = true: the chunks are not "
            f"inspected)")
        try:
            write_asset_cfg(out, version, "global")
            update_parent_index(out, version)
        except (PackError, OSError) as e:
            die(str(e))
        return
    if len(a.dirs) != 2:
        die("usage: pack GAME_DIR OUT_ROOT [options]   or   pack --cfg-only OUT_DIR")
    src, out = a.dirs
    if a.chunk <= 0:
        die("--chunk must be > 0")
    if a.delete_source and not a.i_understand_this_deletes_the_game:
        die("--delete-source deletes the game being packed (file by file, once each chunk is "
            "verified) — it is for mirror maintenance only. Add "
            "--i-understand-this-deletes-the-game if that is really what you want.")
    from . import contenthash as ch
    st = _settings(a)
    langs = parse_audio(a.languages) if a.languages else None
    cache = ch.cache_dir_of(st)
    base = os.path.basename(os.path.realpath(out).rstrip(os.sep))
    try:
        if VERSION_RE.match(base) or a.delete_source:
            # OUT is the version folder itself (mirror maintenance layout <root>/<X.Y.Z>)
            if not VERSION_RE.match(base):
                die("--delete-source needs OUT_DIR = <root>/<X.Y.Z> (the version folder)")
            version = a.version or base
            if a.delete_source:
                log("WARNING: --delete-source: each chunk's source files are DELETED once the "
                    "chunk is verified")
            pack(src, out, version, a.chunk, a.min_free, a.delete_source, a.level, langs, cache)
        else:
            pack_for_mirror(src, out, a.version, a.level, a.chunk, langs, cache, a.min_free)
    except (PackError, OSError, subprocess.SubprocessError) as e:
        die(f"{e}\nstopped; fix the cause and re-run the same command to resume.")


def cmd_repack(a):
    from .pack import repack
    if a.threads is not None and a.threads < 1:
        die("--threads must be >= 1")
    try:
        repack(a.out_dir, a.version, a.level, a.min_free, a.threads, a.force)
    except (PackError, OSError, subprocess.SubprocessError) as e:
        die(f"{e}\nstopped; the chunk being worked on is untouched. Fix the cause and re-run "
            f"the same command to resume.")


def cmd_index(a):
    from .pack import write_root_index
    write_root_index(a.root)


def cmd_mirror(a):
    st = _settings(a)
    if a.action == "add":
        from .sources.mirror import list_mirror_versions
        got = list_mirror_versions(a.url)              # validate before saving
        if st.add_mirror(a.url, a.name or ""):
            st.set_mirror_versions(a.url, got)
            log(f"added mirror {a.url}: {', '.join(e['version'] for e in got)}")
        else:
            log("mirror already added")
    elif a.action == "remove":
        if not st.remove_mirror(a.url):
            die(f"no mirror {a.url}")
    else:
        for m in st["mirrors"]:
            print(f"{m['name']}\t{m['url']}\t{', '.join(e['version'] for e in m.get('versions') or [])}")


def _game_ver(st, version):
    from . import library
    if not version:
        return None, None
    game = library.game_dir(st, version)
    return game, library.version_of(st, game)


def cmd_patch_source(a):
    st = _settings(a)
    from . import library, localservers, profiles
    if a.action == "add":
        if not a.target:
            die("usage: patch-source add URL [--ref REF] [--name NAME] [-v VER]")
        game, ver = _game_ver(st, a.version)
        profiles.add_source(st, a.target, a.ref, a.name, game, ver)
    elif a.action == "list":
        for pid, r in sorted(st.patch_sources().items()):
            print(f"{pid}\t{r.get('status')}\t{r.get('name')}\tversions "
                  f"{', '.join(r.get('client_versions') or []) or '-'}\t{r.get('url')}"
                  + (f" @ {r['ref']}" if r.get("ref") else "")
                  + f"\t{(r.get('commit') or '-')[:12]}\tdispatch {r.get('dispatch_default')}"
                  + (f"\tlocal server {r['server_id']}" if r.get("server_id") else ""))
    elif a.action in ("install", "update"):
        pid = _pick_patch(st, a.target)
        version = _pick_version(st, a.version)
        game = library.game_dir(st, version)
        ver = library.version_of(st, game)
        ok = profiles.install_source(st, pid, game, ver, a.platform if a.platform != "auto" else None,
                                     a.yes, update=a.action == "update", runner=a.runner,
                                     prefix=a.prefix, fresh_runtime=a.fresh_runtime)
        if not ok:
            sys.exit(1)
        if a.host_server and not localservers.build_server(st, pid, yes=True):
            sys.exit(1)
    elif a.action == "link":
        profiles.link_server(st, _pick_patch(st, a.target), a.server or None)
    elif a.action == "remove":
        pid = _pick_patch(st, a.target)
        profiles.remove_source(st, pid, library.all_game_dirs(st))


def cmd_server(a):
    st = _settings(a)
    from . import localservers
    act = a.action
    if act == "add-existing":
        if not a.target:
            die("usage: server add-existing PATH [--name N] [--jar X.jar] [--java N] [--link SOURCE] "
                "[--mongo-dbpath DIR | --mongo-new-db]")
        localservers.add_existing(st, a.target, a.name, a.jar, a.java, a.link,
                                  mongo_dbpath=a.mongo_dbpath, mongo_new_db=a.mongo_new_db)
    elif act == "set-db":
        if not a.target or not (a.mongo_dbpath or a.mongo_new_db):
            die("usage: server set-db ID --mongo-dbpath DIR | --mongo-new-db")
        localservers.set_db(st, a.target, a.mongo_dbpath, a.mongo_new_db)
    elif act == "build":
        src = a.source or a.target
        if not src:
            die("usage: server build --from PATCH_SOURCE [--name N] [-v VER] [-y]")
        game = ver = None
        from . import library
        v = a.version or st["last"].get("version")
        if v:
            try:
                game = library.game_dir(st, v)
                ver = library.version_of(st, game)
            except SystemExit:
                if a.version:
                    raise
        if not localservers.build_server(st, src, a.name, a.yes, game=game, version=ver,
                                       force=True):
            sys.exit(1)
    elif act == "info":
        for line in localservers.version_report(st, _pick_server(st, a.target)):
            print(line)
    elif act == "list":
        for sid in sorted(st.servers()):
            r = localservers.refresh(st, sid)
            run = localservers.status(st, sid)["running"]
            print(f"{sid}\t{r.get('status')}\t{'running' if run else 'stopped'}\t{r.get('kind')}"
                  f"\t{r.get('name')}\t{localservers.server_dir(st, sid)}"
                  + (f"\tfrom {r['source']}" if r.get("source") else "")
                  + (f"\t({'; '.join(r['problems'])})" if r.get("problems") else ""))
    elif act == "start":
        from .launch import start_local_server
        start_local_server(st, _pick_server(st, a.target), a.wait)
    elif act == "stop":
        from .server import server_listen, stop_server
        spec = localservers.server_spec(st, _pick_server(st, a.target))
        stop_server(spec["logs"], os.path.join(spec["logs"], "run-server.pid"),
                    None if spec.get("run") else server_listen(spec["dir"], st["listen"]), a.wait)
    elif act == "cmd":
        from .server import send_console
        if not a.target or not a.command:
            die("usage: server cmd ID COMMAND...")
        send_console(localservers.server_logs(st, _pick_server(st, a.target)), " ".join(a.command))
        log("sent")
    elif act == "remove":
        localservers.remove_server(st, _pick_server(st, a.target))


def cmd_profile(a):
    """v3.0 `profile ...` (deprecated): mapped onto patch sources + local servers."""
    st = _settings(a)
    from . import library, localservers, profiles
    log("note: `profile` is deprecated — use `patch-source ...` and `server ...`")
    if a.action == "add":
        game, ver = _game_ver(st, a.version)
        profiles.add_source(st, a.target, a.ref, a.name, game, ver)
    elif a.action == "add-local":
        if not a.server_dir:
            die("usage: profile add-local NAME --server-dir PATH [--repo URL] [--jar X.jar] [--java N]")
        link = None
        if a.repo:
            game, ver = _game_ver(st, a.version)
            link = profiles.add_source(st, a.repo, a.ref, a.target, game, ver)
        localservers.add_existing(st, a.server_dir, a.target, a.jar, a.java, link)
    elif a.action == "list":
        a.action = "list"
        cmd_patch_source(a)
        cmd_server(argparse.Namespace(action="list", portable=getattr(a, "portable", False)))
    elif a.action in ("install", "update"):
        pid = _pick_patch(st, a.target)
        version = _pick_version(st, a.version)
        game = library.game_dir(st, version)
        ok = profiles.install_source(st, pid, game, library.version_of(st, game),
                                     a.platform if a.platform != "auto" else None, a.yes,
                                     update=a.action == "update")
        if not ok:
            sys.exit(1)
        rec = st.get_patch(pid)
        if rec.get("has_server") and not a.no_server and not rec.get("server_id"):
            if not localservers.build_server(st, pid, yes=a.yes):
                sys.exit(1)
    elif a.action == "remove":
        profiles.remove_source(st, _pick_patch(st, a.target), library.all_game_dirs(st))


def cmd_library(a):
    st = _settings(a)
    from . import library
    if a.action == "add-existing":
        if not a.path:
            die("usage: library add-existing PATH [-v X.Y.Z] [--verify]")
        library.add_existing(st, a.path, a.version, a.verify)
    elif a.action == "remove":
        library.remove_existing(st, a.path)
    else:
        for e in library.scan(st):
            print(f"{e['version']}\t{e['source']}\t{e['path']}\t{', '.join(e['languages']) or 'no voice'}")


def cmd_deps(a):
    st = _settings(a)
    from . import deps
    if a.action == "install":
        deps.ensure(a.names or deps.relevant(), st.data_dir, java=a.java, yes=a.yes, what="`deps install`")
        return
    for n, okk, det, hint in deps.report(a.names or deps.relevant(), a.java):
        print(f"{'OK     ' if okk else 'MISSING'} {n:8} {det if okk else hint}")


def cmd_patch(a):
    st = _settings(a)
    from . import library, patchstate, profiles
    game = library.game_dir(st, a.game)
    if a.restore:
        patchstate.restore_stock(game)
        return
    pid = _pick_patch(st, a.patch)
    patchstate.ensure_state(game, pid, profiles.patch_files(st, pid))


def cmd_run_server(a):
    """Foreground supervisor of a local server (what `server start` runs in the background)."""
    st = _settings(a)
    from . import localservers
    from .server import serve, stop_server, server_listen, server_status
    sid = _pick_server(st, a.server)
    if not a.stop:
        localservers.ensure_db_choice(st, sid)
    spec = localservers.server_spec(st, sid)
    logs = spec["logs"]
    os.makedirs(logs, exist_ok=True)
    pidf = os.path.join(logs, "run-server.pid")
    if a.stop:
        listen = None if spec.get("run") else server_listen(spec["dir"], st["listen"])
        stop_server(logs, pidf, listen, a.wait)
        return
    if server_status(logs)["running"]:
        log(f"local server {sid} is already running")
        return
    if a.detach:
        from .launch import start_local_server
        start_local_server(st, sid, a.wait)
        return
    if spec.get("run"):
        with ResourceLock(st.server_home(sid), "running a server", "local server"):
            serve(spec, pidf)
    else:
        serve(spec, pidf)


def cmd_server_cmd(a):
    st = _settings(a)
    from . import localservers
    from .server import send_console
    sid = _pick_server(st, a.server)
    send_console(localservers.server_logs(st, sid), " ".join(a.command))
    log("sent")


def cmd_run(a):
    st = _settings(a)
    from .launch import launch
    pid = _pick_patch(st, a.patch)
    version = _pick_version(st, a.version)
    rc = launch(st, version, pid, a.dispatch, a.dry_run, a.wait, start_server=a.start_server,
                server=a.server, yes=a.yes, hash_ok=a.hash_ok)
    if rc:
        sys.exit(rc)


def cmd_forward(a):
    from .forwarder import main
    sys.exit(main(["--listen", a.listen, "--target", a.target]
                  + (["--cafile", a.cafile] if a.cafile else []) + (["--insecure"] if a.insecure else [])))


def cmd_diagnostics(a):
    from .applog import diagnostics
    print(diagnostics(_settings(a), a.out))


def cmd_wizard(a):
    from .wizard import run_wizard
    run_wizard(_settings(a))


def cmd_gui(a):
    from .gui import run_gui
    sys.exit(run_gui(_settings(a)))


# ---------------------------------------------------------------- parser
def build_parser():
    ap = argparse.ArgumentParser(
        prog="gi-ps-launcher", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Genshin Impact private-server launcher: official/mirror download + verify, "
                    "patch sources, patch on launch, dispatch forwarder, optional local servers. "
                    "No arguments = GUI (or the text wizard without tkinter).", epilog=EPILOG)
    ap.add_argument("--version", action="version", version=PACKER_ID)
    ap.add_argument("--portable", action="store_true",
                    help="keep settings/data next to the app (also: a file named 'portable' there)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("versions", help="list downloadable versions (official + mirrors)")
    v.add_argument("--refresh", action="store_true", help="ignore the 24h cache of HoYo's list")
    v.add_argument("--mirrors-only", action="store_true")
    v.set_defaults(func=cmd_versions)

    d = sub.add_parser("download", help="download a clean game (+ verify)",
                       description="Download into <library>/<version>/ (or OUTDIR/<version>/) from "
                                   "HoYo (default) or a mirror (--url: a root with "
                                   "gameassets-index.cfg, or a version folder). Every file is "
                                   "verified against pkg_version afterwards. Before anything is downloaded "
                                   "the size and the free disk space are shown and you are asked "
                                   "to continue (--yes: don't ask); too little space is refused "
                                   "(--force: try anyway).")
    d.add_argument("outdir", nargs="?", metavar="OUTDIR", help="base dir (default: the library)")
    d.add_argument("--url", help="mirror root or version folder (http(s)://, ssh://, sftp://, host:path)")
    d.add_argument("-v", "--version", help="X.Y.Z (official default: latest; mirror version "
                                           "folder default: its version)")
    d.add_argument("-a", "--audio", default="English",
                   help="voice-over(s): English, Chinese, Japanese, Korean, comma list, all, none")
    d.add_argument("--with-videos", action="store_true", help="official: include cutscene videos")
    d.add_argument("--no-verify", action="store_true", help="skip the pkg_version check")
    d.add_argument("--yes", "-y", action="store_true",
                   help="don't ask before downloading (the size and free space are still shown); "
                        "required when stdin is not a terminal")
    d.add_argument("--force", action="store_true",
                   help="download even if the free disk space looks too small")
    d.set_defaults(func=cmd_download)

    f = sub.add_parser("verify", help="check game files against pkg_version (md5 + size)")
    f.add_argument("game", nargs="?", help="installed version or game dir (default: last used)")
    f.add_argument("--quick", action="store_true", help="sizes only (no md5)")
    f.add_argument("--limit", type=int, default=50, help="list at most N problems per kind")
    f.set_defaults(func=cmd_verify)

    h = sub.add_parser("hash", help="content hash of an install (game + per voice-over)",
                       description="The canonical content hash (see README): sha256 over "
                                   "'<path>\\t<size>\\t<md5>' of every game file, voice-overs "
                                   "and videos separate, launcher state/caches/logs/backups "
                                   "excluded, patched files counted as stock. Reads every file "
                                   "once (md5 cache in the launcher data dir; nothing is written "
                                   "into the game). --fast: from pkg_version only (what an "
                                   "unmodified install has).")
    h.add_argument("game", help="game dir or installed version")
    h.add_argument("--fast", action="store_true", help="from pkg_version only (no file is read)")
    h.add_argument("--json", action="store_true")
    h.add_argument("--no-cache", action="store_true", help="read every file (no md5 cache)")
    h.set_defaults(func=cmd_hash)

    p = sub.add_parser("pack", help="pack an install for a mirror (chunked 7z + INDEX + cfg)",
                       usage="%(prog)s GAME_DIR OUT_ROOT [-v VER] [--level 9] [--chunk 2G] "
                             "[--languages English,...]\n       %(prog)s --cfg-only OUT_DIR [-v VER]",
                       description="Pack an installed game (official or modified; patched files "
                                   "are packed as their stock copies) into OUT_ROOT/<ver>/: "
                                   "<set>/Genshin-<ver>-<set>.cNNN.7z + INDEX, SHA256SUMS, "
                                   "gameassets.cfg (schema 3, content hashes), CONTENT.txt, "
                                   "PACKING.txt; and (re)writes OUT_ROOT/gameassets-index.cfg. "
                                   "The game is only read. OUT_ROOT must not be inside the game "
                                   "(or contain it). Re-run the same command to resume. "
                                   "If OUT's last component is a version (OUT = <root>/<X.Y.Z>) "
                                   "it is used as the version folder itself (mirror maintenance).")
    p.add_argument("dirs", nargs="+", metavar="DIR")
    p.add_argument("-v", "--version", help="version (default: detected from the game)")
    p.add_argument("--cfg-only", action="store_true", help="only (re)write gameassets.cfg")
    p.add_argument("--chunk", type=parse_size, default=parse_size("2G"))
    p.add_argument("--level", type=parse_level, default=9, help="7z level 0-9 (default 9)")
    p.add_argument("--languages", help="voice-overs to include (comma list, all, none; "
                                       "default: all installed)")
    p.add_argument("--min-free", type=parse_size, default=parse_size("5G"))
    p.add_argument("--delete-source", action="store_true",
                   help="MIRROR MAINTENANCE ONLY: delete each chunk's source files once its "
                        "archive is verified (needs --i-understand-this-deletes-the-game)")
    p.add_argument("--i-understand-this-deletes-the-game", action="store_true",
                   help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_pack)

    q = sub.add_parser("repack", help="recompress a chunked mirror version folder in place")
    q.add_argument("out_dir", metavar="OUT_DIR")
    q.add_argument("-v", "--version")
    q.add_argument("--level", type=parse_level, default=9)
    q.add_argument("--min-free", type=parse_size, default=parse_size("5G"))
    q.add_argument("--threads", type=int, metavar="N")
    q.add_argument("--force", action="store_true", help="also recompress LZMA chunks")
    q.set_defaults(func=cmd_repack)

    i = sub.add_parser("index", help="(re)write ROOT/gameassets-index.cfg from <ROOT>/<ver>/gameassets.cfg")
    i.add_argument("root", metavar="ROOT")
    i.set_defaults(func=cmd_index)

    m = sub.add_parser("mirror", help="saved mirror sources: add URL | remove URL | list")
    m.add_argument("action", choices=["add", "remove", "list"])
    m.add_argument("url", nargs="?")
    m.add_argument("--name")
    m.set_defaults(func=cmd_mirror)

    ps = sub.add_parser("patch-source", help="patch sources (client patches from a repo with "
                        "patcher.cfg): add URL | list | install ID | update ID | link ID | remove ID",
                        description="A patch source prepares the client patch files from a repo's "
                                    "patcher.cfg. Installing it never builds or starts a server; "
                                    "use `server build --from ID` (or --host-server) to also host "
                                    "the server it describes.")
    ps.add_argument("action", choices=["add", "list", "install", "update", "link", "remove"])
    ps.add_argument("target", nargs="?", help="repo URL (add) or patch source id")
    ps.add_argument("--ref", help="add: branch/tag/commit (default: the repo's HEAD)")
    ps.add_argument("--name", help="add: display name")
    ps.add_argument("-v", "--version", help="installed game version to check compatibility against")
    ps.add_argument("--platform", choices=["auto", "windows", "linux"], default="auto")
    ps.add_argument("--host-server", action="store_true",
                    help="install/update: also build the paired server as a local server")
    ps.add_argument("--server", help="link: the local server id to link (empty = unlink)")
    ps.add_argument("--yes", "-y", action="store_true",
                    help="install: don't ask (also: continue past a content-hash warning)")
    ps.add_argument("--runner", help="install (Linux): use this existing Wine/Proton runner dir")
    ps.add_argument("--prefix", help="install (Linux): use this existing Wine prefix")
    ps.add_argument("--fresh-runtime", action="store_true",
                    help="install (Linux): download the cfg's runner + make a new prefix even if "
                         "existing ones were found")
    ps.set_defaults(func=cmd_patch_source)

    sv = sub.add_parser("server", help="local servers (optional, for hosting): add-existing PATH | "
                        "build --from SOURCE | list | start ID | stop ID | cmd ID COMMAND... | remove ID",
                        description="Local servers are independent of patch sources. add-existing "
                                    "uses a server directory in place (no repo URL); build fetches "
                                    "and builds the server a patch source's patcher.cfg describes.")
    sv.add_argument("action", choices=["add-existing", "set-db", "build", "list", "start", "stop",
                                       "cmd", "remove", "info"])
    sv.add_argument("target", nargs="?", help="server dir (add-existing) or server id")
    sv.add_argument("command", nargs="*", help="cmd: the console command")
    sv.add_argument("--from", dest="source", help="build: the patch source whose [server] to build")
    sv.add_argument("--name", help="add-existing/build: display name")
    sv.add_argument("--jar", help="add-existing: the server jar (if there are several)")
    sv.add_argument("--java", type=int, help="add-existing: Java major version (default: from the jar)")
    sv.add_argument("--link", help="add-existing: link it to this patch source")
    sv.add_argument("--mongo-dbpath", help="add-existing/set-db: the MongoDB data dir the server "
                                           "already uses (default: detected next to the server)")
    sv.add_argument("--mongo-new-db", action="store_true",
                    help="add-existing/set-db: start a NEW, empty database in the launcher's "
                         "data dir instead")
    sv.add_argument("-v", "--version", help="build: the installed game it is for (content-hash "
                                            "check; default: the last used)")
    sv.add_argument("--wait", type=int, default=300)
    sv.add_argument("--yes", "-y", action="store_true", help="build: don't ask")
    sv.set_defaults(func=cmd_server)

    r = sub.add_parser("profile", help="(deprecated v3.0 alias of patch-source / server)")
    r.add_argument("action", choices=["add", "add-local", "list", "install", "update", "remove"])
    r.add_argument("target", nargs="?", help="repo URL (add) or id")
    r.add_argument("--ref")
    r.add_argument("--name")
    r.add_argument("-v", "--version")
    r.add_argument("--platform", choices=["auto", "windows", "linux"], default="auto")
    r.add_argument("--no-server", action="store_true", help="install: don't build the paired server")
    r.add_argument("--yes", "-y", action="store_true")
    r.add_argument("--server-dir", help="add-local: an existing server directory")
    r.add_argument("--repo", help="add-local: also add this patch repo (linked)")
    r.add_argument("--jar")
    r.add_argument("--java", type=int)
    r.set_defaults(func=cmd_profile, host_server=False, server=None)

    lb = sub.add_parser("library", help="installed games: list | add-existing PATH | remove PATH")
    lb.add_argument("action", choices=["list", "add-existing", "remove"])
    lb.add_argument("path", nargs="?")
    lb.add_argument("-v", "--version", help="add-existing: the version, if it can't be detected")
    lb.add_argument("--verify", action="store_true", help="add-existing: verify it against pkg_version")
    lb.set_defaults(func=cmd_library)

    dp = sub.add_parser("deps", help="dependencies: list | install [NAME...] (asks before installing)")
    dp.add_argument("action", choices=["list", "install"])
    dp.add_argument("names", nargs="*", help="python java jdk mongod git git-lfs 7z gcc openssl curl rsync tk")
    dp.add_argument("--java", type=int, default=21, help="Java major version wanted (default 21)")
    dp.add_argument("--yes", "-y", action="store_true", help="don't ask (still shows the commands)")
    dp.set_defaults(func=cmd_deps)

    t = sub.add_parser("patch", help="apply a patch source's files now (normally done at launch) or --restore stock")
    t.add_argument("game", help="installed version or game dir")
    t.add_argument("--patch", "--profile", "-p", dest="patch", help="patch source id")
    t.add_argument("--restore", action="store_true", help="put the stock files back")
    t.set_defaults(func=cmd_patch)

    s = sub.add_parser("run-server", help="a local server in the foreground (MongoDB + server)")
    s.add_argument("--server", "--profile", "-p", "-s", dest="server", help="local server id")
    s.add_argument("--detach", action="store_true", help="in the background (= `server start`)")
    s.add_argument("--stop", action="store_true", help="stop a background server gracefully")
    s.add_argument("--wait", type=int, default=300)
    s.set_defaults(func=cmd_run_server)

    c = sub.add_parser("server-cmd", help="send a console command to a running local server")
    c.add_argument("--server", "--profile", "-p", "-s", dest="server")
    c.add_argument("command", nargs="+")
    c.set_defaults(func=cmd_server_cmd)

    g = sub.add_parser("run", help="patch on launch + dispatch + start the game",
                       description="Needs a game version, a patch source and a server address. No "
                                   "local server is required: remote addresses get a local "
                                   "forwarder. For the local default address the launcher offers "
                                   "to start a configured local server that isn't running.")
    g.add_argument("-v", "--version", help="installed version or game dir")
    g.add_argument("--patch", "--profile", "-p", dest="patch", help="patch source id")
    g.add_argument("--dispatch", help="[http://|https://]HOST:PORT (default: the patch source's "
                                      "dispatch_default)")
    g.add_argument("--server", help="local server to offer for the local default address")
    so = g.add_mutually_exclusive_group()
    so.add_argument("--start-server", dest="start_server", action="store_const", const=True,
                    help="start the local server first without asking")
    so.add_argument("--no-start-server", dest="start_server", action="store_const", const=False,
                    help="never start a local server (connect anyway)")
    g.add_argument("--wait", type=int, default=300)
    g.add_argument("--dry-run", action="store_true", help="everything but the game itself")
    g.add_argument("--yes", "-y", action="store_true",
                   help="continue even if the game's content hash is not one the patch expects")
    g.add_argument("--hash-ok", action="store_true", help=argparse.SUPPRESS)
    g.set_defaults(func=cmd_run, start_server=None)

    fw = sub.add_parser("forward", help="run the dispatch forwarder in the foreground")
    fw.add_argument("--listen", default="127.0.0.1:8088")
    fw.add_argument("--target", required=True)
    fw.add_argument("--cafile")
    fw.add_argument("--insecure", action="store_true")
    fw.set_defaults(func=cmd_forward)

    dg = sub.add_parser("diagnostics", help="write a zip for bug reports (logs, redacted settings, deps)")
    dg.add_argument("out", nargs="?", metavar="OUT.zip",
                    help="default: ./gi-ps-launcher-diagnostics-<time>.zip")
    dg.set_defaults(func=cmd_diagnostics)

    sub.add_parser("wizard", help="guided text mode").set_defaults(func=cmd_wizard)
    sub.add_parser("gui", help="the GUI (default without arguments)").set_defaults(func=cmd_gui)
    return ap


def run_script(argv):
    """`--internal runpy [-I|-u|-B|-E|-s]... SCRIPT ARGS...`: run a stdlib-only Python script in
    this interpreter (the frozen launcher has no `python` next to it). Like `python SCRIPT`:
    sys.argv = [SCRIPT, ARGS...], the script's dir first on sys.path, __name__ == "__main__"."""
    import runpy
    while argv and argv[0] in ("-I", "-u", "-B", "-E", "-s"):
        argv = argv[1:]
    if not argv:
        print("usage: --internal runpy SCRIPT [ARGS...]", file=sys.stderr)
        return 2
    script = os.path.abspath(argv[0])
    sys.argv = [script] + list(argv[1:])
    sys.path.insert(0, os.path.dirname(script))
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as e:
        if e.code is None:
            return 0
        if isinstance(e.code, int):
            return e.code
        print(e.code, file=sys.stderr)
        return 1
    return 0


def internal(argv):
    """Hidden child-process entry points (freeze-friendly: the frozen binary re-invokes itself
    instead of `python <script>`)."""
    if not argv:
        return 2
    name, rest = argv[0], argv[1:]
    if name == "genshinmanager":
        from .sources.official import gm_internal_main
        return gm_internal_main(rest)
    if name == "forwarder":
        from .forwarder import main
        return main(rest)
    if name == "runpy":
        return run_script(rest)
    print(f"unknown internal command {name!r}", file=sys.stderr)
    return 2


def _utf8_stdio():
    """Windows: stdout/stderr redirected to a pipe or file use the ANSI code page (cp1252), so
    printing e.g. a CJK library path or "✓" raised UnicodeEncodeError (a GenshinManager child
    then failed at 100 %). The parent decodes child output as UTF-8: write UTF-8 there."""
    if os.name != "nt":
        return
    for s in (sys.stdout, sys.stderr):
        try:
            if s is not None and hasattr(s, "reconfigure"):
                s.reconfigure(errors="replace") if s.isatty() else \
                    s.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError, AttributeError):
            pass


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    _utf8_stdio()
    if sys.version_info < (3, 13):
        print("Python 3.13+ is required", file=sys.stderr)
        return 1
    if getattr(sys, "frozen", False) and sys.platform.startswith("linux"):
        # the PyInstaller bootloader points LD_LIBRARY_PATH at the bundled libs (already loaded by
        # now — the dynamic loader reads it only at startup); don't leak them into wine/java/git/...
        orig = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
        if orig is not None:
            os.environ["LD_LIBRARY_PATH"] = orig
        else:
            os.environ.pop("LD_LIBRARY_PATH", None)
    if argv[:1] == ["--internal"]:
        return internal(argv[1:])
    try:
        from .applog import setup
        from .settings import default_data_dir
        setup(default_data_dir(True if "--portable" in argv else None), argv)
    except Exception:
        pass
    try:
        if not argv or argv == ["--portable"]:
            from .settings import Settings
            st = Settings(portable=True if argv else None)
            from .gui import gui_available
            ok, why = gui_available()
            if ok:
                from .gui import run_gui
                return run_gui(st)
            print(f"[gipsl] GUI not available ({why}) — using the text wizard. Install tkinter "
                  f"(Arch: sudo pacman -S tk; Debian/Ubuntu: sudo apt install python3-tk) for the GUI.",
                  flush=True)
            from .wizard import run_wizard
            run_wizard(st)
            return 0
        a = build_parser().parse_args(argv)
        a.func(a)
        return 0
    except LauncherError as e:
        return e.code or 1
    except Exception:
        from .applog import exception
        exception("unexpected error")
        raise
    except KeyboardInterrupt:
        print("\n[gipsl] interrupted", file=sys.stderr)
        return 130
