"""Text wizard (used when the GUI is not available): download -> patch source -> (optional
local server) -> game.
Every step asks first; Enter takes the [default]; end of input stops (never a yes)."""
import os

from .common import LauncherError, log, parse_audio


class WizardEOF(Exception):
    pass


def ask(q, default=""):
    try:
        r = input(f"[gipsl] {q}" + (f" [{default}]" if default else "") + ": ").strip()
    except EOFError:
        print()
        raise WizardEOF
    return r or default


def ask_yn(q, default):
    while True:
        r = ask(f"{q} ({'Y/n' if default else 'y/N'})").lower()
        if not r:
            return default
        if r in ("y", "yes"):
            return True
        if r in ("n", "no"):
            return False


def step(fn, *a, **kw):
    try:
        fn(*a, **kw)
        return True
    except LauncherError:
        log("step failed — fix the error above, then re-run the wizard or the subcommand")
        return False


def run_wizard(st):
    try:
        _wizard(st)
    except WizardEOF:
        log("input ended — wizard stopped; nothing further was run")


def _wizard(st):
    from . import library, localservers, profiles
    from .launch import launch
    print("GI-PS-Launcher guided setup: download -> patch -> (optional local server) -> game.\n")
    lib = os.path.abspath(os.path.expanduser(ask("Game library folder", st.library)))
    if lib != st.library:
        st.update(library=lib)
    inst = library.scan(st)
    log("installed: " + (", ".join(e["version"] for e in inst) or "none"))
    if ask_yn("Step 1/4: download a game version?", not inst):
        src = ask("Source: 'official' or a mirror URL", "official")
        if src == "official":
            from .sources.official import download_official, list_versions
            try:
                vs, _, _ = list_versions(st.cache_file("official-versions.json"))
                log("official versions: " + ", ".join(vs))
            except LauncherError:
                vs = []
            ver = ask("Version", vs[-1] if vs else "")
            audio = ask("Voice-over(s) (English, Japanese, Chinese, Korean, comma list, none)", "English")
            step(download_official, ver, parse_audio(audio) or [], st.library)
        else:
            from .sources.mirror import download_custom, list_mirror_versions
            try:
                vs = [e["version"] for e in list_mirror_versions(src)]
                log("mirror versions: " + ", ".join(vs))
                st.add_mirror(src)
            except LauncherError:
                vs = []
            ver = ask("Version", vs[-1] if vs else "")
            audio = ask("Voice-over(s)", "English")
            step(download_custom, src, ver or None, audio, st.library)
        inst = library.scan(st)
    if not inst:
        log("no game installed — nothing more to do")
        return
    version = ask("Game version to play", inst[0]["version"])
    game = library.game_dir(st, version)
    from .cfg import detect_installed
    ps = st.patch_sources()
    pid = st["last"].get("patch") if st["last"].get("patch") in ps else (next(iter(ps)) if ps else "")
    if ask_yn("Step 2/4: add a patch source (repo with patcher.cfg)?", not ps):
        url = ask("Patch repo (https git URL)", "https://git.wyrd.games/oroborius/LunaGC-Renewed-ProLinux")
        ref = ask("Branch/tag/commit (empty = default)", "")
        try:
            pid = profiles.add_source(st, url, ref or None, None, game, detect_installed(game)[0])
        except LauncherError:
            log("patch source not added")
    ps = st.patch_sources()
    if not ps:
        log("no patch source — nothing to run")
        return
    pid = ask(f"Patch source ({', '.join(ps)})", pid or next(iter(ps)))
    if pid not in ps:
        log(f"no patch source {pid}")
        return
    if ps[pid]["status"] != "installed" or ask_yn("Re-install/update the patch?", False):
        if not step(profiles.install_source, st, pid, game, detect_installed(game)[0]):
            return
    rec = st.get_patch(pid)
    if not st.servers() and ask_yn("Step 3/4 (optional): host a server on this computer?", False):
        how = ask("'existing' server folder or 'build' the one the patch describes", "existing")
        if how == "build":
            step(localservers.build_server, st, pid)
        else:
            path = ask("Server folder (holds the server .jar)", "")
            if path:
                step(localservers.add_existing, st, path, None, None, None, pid)
    st["last"].update(version=version, patch=pid)
    st.save()
    if ask_yn("Step 4/4: start the game now?", True):
        disp = ask("Server address ([http(s)://]HOST:PORT)", rec.get("dispatch_default") or st["listen"])
        step(launch, st, version, pid, disp)
