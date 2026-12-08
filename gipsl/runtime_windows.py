"""Windows runtime: a normal Windows launch (no Wine). The patched Astrolabe.dll is already in
place (patch state), and the dispatch is served on 127.0.0.1:8088 by the local server or the
forwarder."""
import os, time
from .common import run_hidden, popen_hidden

from .common import log


def launch_windows(game, dry_run=False, wait=True, mods=None, procs=None):
    exe = os.path.join(game, "GenshinImpact.exe")
    if dry_run:
        log(f"dry run: would start {exe}")
        return 0
    log(f"game$ {exe}")
    try:
        p = popen_hidden([exe], cwd=game, show_window=True)     # GUI: never SW_HIDE
    except OSError as e:
        if getattr(e, "winerror", None) != 740:            # 740: requires elevation
            raise
        log("the game requires elevation — starting it through the UAC prompt (runas)")
        os.startfile(exe, "runas")
        if mods:
            log("mods: the game runs elevated — the mod loader is not started (run the launcher "
                "as administrator to use mods)")
        if not wait:
            return 0
        # we can't wait on an elevated child: poll for its process instead
        time.sleep(15)
        while _running("GenshinImpact.exe"):
            time.sleep(3)
        log("game exited")
        return 0
    if mods and procs is not None:
        from . import mods as mods_mod
        mods_mod.start_helper([mods["helper"]], mods_mod.helper_env(os.environ, mods), p, procs,
                              cwd=os.path.dirname(mods["helper"]), delay=mods.get("delay", 0))
    if not wait:
        return 0
    rc = p.wait()
    log(f"game exited (code {rc})")
    return rc


def _running(image):
    try:
        r = run_hidden(["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH"],
                           capture_output=True, text=True)
    except OSError:
        return False
    return image.lower() in r.stdout.lower()
