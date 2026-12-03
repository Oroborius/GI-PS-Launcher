"""tkinter GUI. Nothing here imports tkinter at module import time: gui_available() probes it,
run_gui() imports the app lazily (so the core and the CLI work without tk)."""
import os

_dpi_done = False


def prepare_platform():
    """Windows: declare the process DPI-aware before the first Tk window exists (afterwards it
    has no effect), so Tk sees the real DPI and renders crisp instead of being bitmap-scaled.
    Idempotent; harmless elsewhere."""
    global _dpi_done
    if _dpi_done or os.name != "nt":
        return
    _dpi_done = True
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)     # per-monitor-unaware, system DPI
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()          # Vista/7 fallback
    except Exception:
        pass


def gui_available():
    """(ok, reason). tkinter must import AND a Tk root must open (no DISPLAY -> TclError)."""
    try:
        import tkinter
    except ImportError as e:
        return False, f"tkinter not installed ({e})"
    prepare_platform()
    try:
        r = tkinter.Tk()
        r.withdraw()
        r.destroy()
    except Exception as e:                      # TclError: no display, broken Tk
        return False, f"cannot open a window ({e})"
    return True, ""


def run_gui(settings):
    prepare_platform()
    from .app import main
    return main(settings)
