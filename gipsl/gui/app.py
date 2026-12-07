"""Main window: notebook with the tabs, a resizable job-log pane, a status bar with
progress + Cancel, and the job pump (root.after polling — workers never touch Tk). The window
is sized to its content (clamped to the screen), centred, and remembers its size/position."""
import os
import re
import sys
import threading
import tkinter as tk
from tkinter import font as tkfont, messagebox, ttk

from .. import __version__, background as bgm
from ..controller import Controller, Job
from .widgets import LogPane, confirm_dialog, mono_font

POLL_MS = 120
LOG_LINES = 5                  # default height of the job log (text lines)
GEOM_RE = re.compile(r"^(\d+)x(\d+)([+-]-?\d+)([+-]-?\d+)$")


def setup_style(root):
    """ttk theme + scaling. The palette theme (see theme.py) is built on 'clam'; GIPSL_THEME=<a
    ttk theme, e.g. vista/aqua/default> keeps that native theme without the palette.
    GIPSL_UI_SCALE (e.g. 1.5) overrides Tk's scaling."""
    style = ttk.Style(root)
    try:
        scale = os.environ.get("GIPSL_UI_SCALE")
        if scale:
            root.tk.call("tk", "scaling", float(scale) * 96 / 72)
        elif sys.platform.startswith("linux"):
            # X servers without a sane DPI (Xvfb, some VNC) report ~75 dpi -> tiny fonts
            if float(root.tk.call("tk", "scaling")) < 1.2:
                root.tk.call("tk", "scaling", 96 / 72)
    except (tk.TclError, ValueError, TypeError):
        pass
    try:
        names = style.theme_names()
        want = os.environ.get("GIPSL_THEME")
        if want and want in names:
            style.theme_use(want)
        elif not want and style.theme_use() == "default" and "clam" in names:
            style.theme_use("clam")
        if style.theme_use() == "clam":
            style.configure("TNotebook", padding=(8, 6, 8, 0), tabmargins=(0, 0, 0, 0))
            style.configure("TNotebook.Tab", padding=(14, 6), focusthickness=0)
            style.map("TNotebook.Tab", padding=[("selected", (14, 6))])
    except (tk.TclError, TypeError):
        pass
    try:                                 # row height follows the font (HiDPI, big fonts)
        ls = int(tkfont.nametofont("TkDefaultFont").metrics("linespace"))
        style.configure("Treeview", rowheight=ls + 6)
    except (tk.TclError, TypeError, ValueError, RuntimeError):
        pass
    return style


class App:
    def __init__(self, root, settings, controller=None):
        self.root = root
        self.st = settings
        self.c = controller or Controller(settings)
        self.jobs = []                      # [(job, on_done)]
        root.title(f"GI-PS-Launcher {__version__}")
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        def report(*exc):                    # Tk callback errors -> launcher.log, not lost
            from .. import applog
            applog.exception("GUI callback error", exc)
            try:
                self.log.append(f"internal error: {exc[1]!r} (details in launcher.log)")
            except Exception:
                pass
        root.report_callback_exception = report
        self.style = setup_style(root)
        self.themed = not os.environ.get("GIPSL_THEME")
        self.bg_dir = settings.cache_file("background")
        self.bg_state = {"note": "", "official": False, "path": None}
        self._bg_gen = 0
        self._bg_result = None
        self.palette = None
        bgs = self.bg_settings()
        self.set_palette((bgm.cached_palette(self.bg_dir) if bgs["mode"] == "official" else None)
                         or dict(bgm.DEFAULT_PALETTE))
        root.rowconfigure(0, weight=1)
        root.columnconfigure(0, weight=1)

        # notebook above, job log below: the sash between them is user-draggable
        self.paned = ttk.PanedWindow(root, orient="vertical")
        self.paned.grid(row=0, column=0, sticky="nsew")
        self.nb = ttk.Notebook(self.paned)
        self.paned.add(self.nb, weight=1)
        logf = ttk.Frame(self.paned, padding=(8, 4, 8, 0))
        self.paned.add(logf, weight=0)
        self.log = LogPane(logf, height=LOG_LINES, wrap="word")
        self._log_menu = tk.Menu(root, tearoff=0)
        self._log_menu.add_command(label="Open log folder", command=self._open_logs)
        self._log_menu.add_command(label="Save diagnostics...", command=self._save_diag)
        for seq in ("<Button-3>", "<Button-2>"):
            try:
                self.log.text.bind(seq, lambda e: self._log_menu.tk_popup(e.x_root, e.y_root))
            except (tk.TclError, AttributeError):
                pass
        self.log.pack(fill="both", expand=True)

        bar = ttk.Frame(root, padding=(8, 4, 8, 6))
        bar.grid(row=1, column=0, sticky="ew")
        bar.columnconfigure(0, weight=1)
        self.status = tk.StringVar(value="ready")
        ttk.Label(bar, textvariable=self.status, anchor="w", width=20).grid(
            row=0, column=0, sticky="ew")
        self.pbar = ttk.Progressbar(bar, length=200, mode="determinate", maximum=1000)
        self.pbar.grid(row=0, column=1, padx=8)
        self.cancel_btn = ttk.Button(bar, text="Cancel job", command=self.cancel_jobs,
                                     state="disabled")
        self.cancel_btn.grid(row=0, column=2)

        from .tab_play import PlayTab
        from .tab_library import LibraryTab
        from .tab_patches import PatchesTab
        from .tab_localserver import LocalServerTab
        from .tab_coop import CoopTab
        from .tab_mods import ModsTab
        from .tab_settings import SettingsTab
        self.tabs = {}
        for key, cls, title in (("play", PlayTab, "Play"), ("library", LibraryTab, "Game library"),
                                ("patches", PatchesTab, "Patches"),
                                ("local", LocalServerTab, "Local server"),
                                ("coop", CoopTab, "Co-op"),
                                ("mods", ModsTab, "Mods"),
                                ("settings", SettingsTab, "Settings")):
            t = cls(self, self.nb)
            self.nb.add(t.frame, text=title)
            self.tabs[key] = t
        self.nb.bind("<<NotebookTabChanged>>", lambda e: self.refresh_all())
        try:
            self.nb.enable_traversal()          # Ctrl+Tab / Ctrl+Shift+Tab switch tabs
        except (tk.TclError, AttributeError):
            pass
        # Right-aligned "Update" control in the tab strip, inset to match the notebook margins.
        # Pulls the latest patches from the repo and rebuilds hosted servers in place.
        try:
            ttk.Style(root).configure("Tabish.TButton", padding=(12, 2), relief="raised")
            self.update_btn = ttk.Button(self.nb, text="↻ Update", style="Tabish.TButton",
                                         command=self.do_update, takefocus=0)
            self._place_update_btn()
            self.update_btn.lift()                      # above the tab page / background art
            # keep it pinned top-right if the window resizes
            self.nb.bind("<Configure>", lambda e: self._place_update_btn(), add="+")
        except tk.TclError:
            self.update_btn = None
        self.refresh_all()
        self.place_window()
        self.load_background()
        self._after = self.root.after(POLL_MS, self._tick)

    def _place_update_btn(self):
        if getattr(self, "update_btn", None) is not None:
            self.update_btn.place(relx=1.0, x=-8, y=6, anchor="ne")

    # ---- window size / position
    def _screen(self):
        return int(self.root.winfo_screenwidth()), int(self.root.winfo_screenheight())

    def place_window(self):
        """Size to content (clamped to the screen), or the remembered geometry if it still fits;
        centre a fresh window. Sets minsize and, once mapped, the log pane height."""
        root = self.root
        try:
            root.update_idletasks()
            sw, sh = self._screen()
            bodies = [t.frame.body for t in self.tabs.values() if hasattr(t.frame, "body")]
            bw = max([int(b.winfo_reqwidth()) for b in bodies] + [int(self.nb.winfo_reqwidth())])
            bh = max([int(b.winfo_reqheight()) for b in bodies] + [300])
            tabbar = 42
            logh = self._log_height()
            barh = int(root.grid_slaves(row=1, column=0)[0].winfo_reqheight()) if \
                root.grid_slaves(row=1, column=0) else 32
            w = min(max(bw + 24, 900), sw - 40)
            h = min(bh + tabbar + logh + barh + 16, sh - 80)
            root.minsize(min(720, w), min(480, h))
            saved = (self.st["window"] or {}).get("geometry") or ""
            m = GEOM_RE.match(saved)
            if m:
                w, h = min(int(m.group(1)), sw), min(int(m.group(2)), sh)
                x, y = int(m.group(3)), int(m.group(4))
                x = min(max(x, 0), max(sw - w, 0))
                y = min(max(y, 0), max(sh - h, 0))
            else:
                x, y = max((sw - w) // 2, 0), max((sh - h) // 2 - 20, 0)
            root.geometry(f"{w}x{h}+{x}+{y}")
            self._want_log = logh
            root.after(50, self._place_sash)
        except (tk.TclError, TypeError, ValueError, KeyError, AttributeError):
            pass

    def _log_height(self):
        try:
            saved = int((self.st["window"] or {}).get("log_height") or 0)
        except (TypeError, ValueError, KeyError):
            saved = 0
        if saved >= 40:
            return saved
        try:
            mono = mono_font(self.root)
            fn = tkfont.nametofont(mono, root=self.root) if isinstance(mono, str) \
                else tkfont.Font(root=self.root, font=mono)
            ls = int(fn.metrics("linespace"))
            lines = LOG_LINES if self._screen()[1] >= 800 else LOG_LINES - 1   # small screens
        except (tk.TclError, TypeError, ValueError, RuntimeError):
            ls, lines = 15, LOG_LINES
        return ls * lines + 16

    def _place_sash(self, tries=20):
        """ttk.PanedWindow ignores sashpos before it is mapped/laid out: retry briefly."""
        try:
            total = int(self.paned.winfo_height())
            if total <= 1 and tries:
                self.root.after(50, self._place_sash, tries - 1)
                return
            pos = max(total - self._want_log, total // 2)
            self.paned.sashpos(0, pos)
        except (tk.TclError, TypeError, ValueError, AttributeError):
            pass

    def save_window(self):
        try:
            win = dict(self.st["window"] or {})
            normal = self.root.state() == "normal"
            try:
                normal = normal and not int(self.root.attributes("-zoomed"))
            except (tk.TclError, TypeError, ValueError):
                pass
            if normal:
                g = self.root.geometry()
                if GEOM_RE.match(g):
                    win["geometry"] = g
            total = int(self.paned.winfo_height())
            pos = int(self.paned.sashpos(0))
            if total > 1 and 0 < pos < total:
                win["log_height"] = total - pos
            self.st.update(window=win)
        except Exception:                    # never block closing on this
            pass

    # ---- background art + palette
    def bg_settings(self):
        b = self.st["background"] if isinstance(self.st["background"], dict) else {}
        mode = b.get("mode") if b.get("mode") in bgm.MODES else "official"
        return {"mode": mode, "custom": b.get("custom") or ""}

    def set_palette(self, pal):
        self.palette = pal
        if not self.themed:
            return
        try:
            from .theme import apply_palette
            apply_palette(self.root, self.style, pal)
        except (tk.TclError, KeyError, TypeError, ValueError) as e:
            if hasattr(self, "log"):
                self.log.append(f"theme: {e}")

    def load_background(self, force=False):
        """Resolve + decode the background in a worker; _tick applies it (never blocks)."""
        self._bg_gen += 1
        gen, b = self._bg_gen, self.bg_settings()
        self.bg_state = dict(self.bg_state, note="loading ...")

        def work():
            try:
                r = bgm.resolve(b["mode"], b["custom"], self.bg_dir,
                                **({"force": True} if force and b["mode"] == "official" else {}))
                img = bgm.load_image(r["path"], max_w=1920) if r["path"] else None
                if r["path"] and img is None:
                    r["note"] += ("; Pillow is not installed — pip install pillow to show it"
                                  if bgm.pillow() is None else "; the image could not be decoded")
                    r["official"] = False
                self._bg_result = (gen, r, img)
            except Exception as e:                    # never let the art break the launcher
                self._bg_result = (gen, {"path": None, "palette": dict(bgm.DEFAULT_PALETTE),
                                         "official": False, "note": f"error: {e!r}"}, None)
        threading.Thread(target=work, daemon=True, name="background").start()

    def _apply_background(self):
        res, self._bg_result = self._bg_result, None
        gen, r, img = res
        if gen != self._bg_gen:
            return
        self.bg_state = {"note": r["note"], "official": r["official"] and img is not None,
                         "path": r["path"]}
        if r.get("palette") and r["palette"] != self.palette:
            self.set_palette(r["palette"])
        play = self.tabs.get("play")
        if play is not None:
            play.set_background(img, self.bg_state["official"], self.palette)
        st = self.tabs.get("settings")
        if st is not None and hasattr(st, "show_bg_state"):
            st.show_bg_state()

    def _open_logs(self):
        st = self.tabs.get("settings")
        if st is not None:
            st.open_logs()

    def _save_diag(self):
        st = self.tabs.get("settings")
        if st is not None:
            st.save_diagnostics()

    def show_tab(self, key):
        try:
            self.nb.select(self.tabs[key].frame)
        except (tk.TclError, KeyError):
            pass

    # ---- jobs
    def start_job(self, name, fn, *args, on_done=None, locks=(), replace_key=None, **kw):
        """Run fn in a worker; on_done(job) runs on the Tk thread when it finishes. locks:
        resource keys (one job per patch source / server); busy -> message, returns None.
        replace_key retires earlier jobs with that key, including queued UI events."""
        from ..common import LauncherError
        try:
            j = self.c.run_job(name, fn, *args, locks=locks, **kw)
        except LauncherError as e:
            self.error("Busy", str(e))
            return None
        if replace_key is not None:
            for old, _ in self.jobs:
                if getattr(old, "replace_key", None) == replace_key:
                    old.superseded = True
                    old.cancel()
        j.replace_key = replace_key
        self.jobs.append((j, on_done))
        self.status.set(f"{name} ...")
        self.log.append(f"--- {name}")
        self.cancel_btn.configure(state="normal")
        return j

    def busy(self, name_prefix=""):
        return any(j.running and j.name.startswith(name_prefix) for j, _ in self.jobs)

    def do_update(self):
        """Update button: pull the latest patches from the repo and rebuild hosted servers in
        place (the database/save is kept). Runs as a normal job; outcomes stream to the log."""
        if not self.ask("Update",
                        "Pull the latest patches from the repo and rebuild any local server "
                        "you host?\n\nYour save/database is kept - servers are rebuilt in "
                        "place, never recreated."):
            return
        def done(j):
            self.refresh_all()
            if not getattr(j, "ok", True):
                return
            res = getattr(j, "result", None)
            rlist = res.get("results") if isinstance(res, dict) else res
            lu = res.get("launcher") if isinstance(res, dict) else None
            lines = ["\n".join(f"{p}: {o}" for p, o in rlist) if isinstance(rlist, list)
                     else "Update finished - see the job log for details."]
            if lu and lu.get("newer"):
                lines.append(f"\n↻ A newer launcher is available: v{lu['current']} → "
                             f"v{lu['latest']}.\nDownload it from:\n{lu['url']}")
            elif lu and lu.get("latest"):
                lines.append(f"\nLauncher is up to date (v{lu['current']}).")
            self.info("Update", "\n".join(lines))
        self.start_job("update", self.c.gui_update, locks=("update",), on_done=done)

    def cancel_jobs(self):
        for j, _ in self.jobs:
            if j.running:
                j.cancel()
        self.status.set("cancelling ...")

    def pump(self):
        """Drain job events (called from _tick on the Tk thread; tests call it directly)."""
        keep = []
        for j, on_done in self.jobs:
            finished = False
            lines = []
            for ev in j.poll():
                kind = ev[0]
                if getattr(j, "superseded", False):
                    # Drain retired jobs without letting their status, dialogs or
                    # callbacks overwrite the request that replaced them.
                    if kind == "done":
                        finished = True
                    elif kind == "confirm":
                        Job.answer(ev[1], False)
                    continue
                if kind == "log":
                    lines.append(ev[1])
                elif kind == "progress":
                    _, done, total, label = ev
                    if total:
                        self.pbar.configure(value=int(done * 1000 / total))
                        self.status.set(f"{j.name}: {label} {done * 100 // total}%")
                elif kind == "overall":
                    info = ev[1]
                    from ..common import fmt_overall
                    self.pbar.configure(value=int(info["pct"] * 10))
                    self.status.set(f"{j.name}: {fmt_overall(info)}")
                    sink = getattr(j, "overall_sink", None)
                    lib = self.tabs.get("library")
                    if sink is not None:             # e.g. the Pack for mirror dialog
                        try:
                            sink(info)
                        except tk.TclError:
                            pass
                    elif lib is not None and hasattr(lib, "show_overall"):
                        lib.show_overall(info)
                        j.overall_seen = True
                elif kind == "build":                # a server build (any tab may start one)
                    info = ev[1]
                    from ..common import fmt_build
                    self.pbar.configure(value=int(info["pct"] * 10))
                    self.status.set(f"{j.name}: {fmt_build(info, detail=True)}")
                    loc = self.tabs.get("local")
                    if loc is not None and hasattr(loc, "show_build"):
                        loc.show_build(info)
                        j.build_seen = True
                elif kind == "confirm":
                    if lines:
                        self.log.append(lines)
                        lines = []
                    req = ev[1]
                    Job.answer(req, confirm_dialog(self.root, req.title, req.details,
                                                   *([req.labels] if req.labels else [])))
                elif kind == "done":
                    finished = True
                    lines.append(ev[2])
                    self.status.set(ev[2])
                    self.pbar.configure(value=0)
            if lines:
                self.log.append(lines)
            if finished:
                if getattr(j, "superseded", False):
                    continue
                if not j.ok and j.error and "\n" in j.error and j.error != "cancelled":
                    # e.g. a failed build step: its last output lines
                    self.error(j.name, "\n".join(j.error.splitlines()[-40:]))
                lib = self.tabs.get("library")
                if getattr(j, "overall_seen", False) and lib is not None:
                    lib.overall_done(j)
                loc = self.tabs.get("local")
                if getattr(j, "build_seen", False) and loc is not None:
                    loc.build_done(j)
                if on_done:
                    try:
                        on_done(j)
                    except Exception as e:          # a UI callback must not kill the pump
                        self.log.append(f"UI error after {j.name}: {e!r}")
                self.refresh_all()
            else:
                keep.append((j, on_done))
        self.jobs = keep
        if not any(j.running and not getattr(j, "superseded", False) for j, _ in self.jobs):
            self.cancel_btn.configure(state="disabled")

    def _tick(self):
        try:
            self.pump()
            if self._bg_result is not None:
                self._apply_background()
            for t in self.tabs.values():
                if hasattr(t, "tick"):
                    t.tick()
        finally:
            self._after = self.root.after(POLL_MS, self._tick)

    # ---- helpers
    def refresh_all(self):
        for t in self.tabs.values():
            try:
                t.refresh()
            except Exception as e:
                self.log.append(f"refresh {type(t).__name__}: {e}")

    def error(self, title, msg):
        messagebox.showerror(title, msg, parent=self.root)

    def info(self, title, msg):
        messagebox.showinfo(title, msg, parent=self.root)

    def ask(self, title, msg):
        return messagebox.askyesno(title, msg, parent=self.root)

    def on_close(self):
        if any(j.running for j, _ in self.jobs):
            if not self.ask("Quit", "A job is still running. Cancel it and quit? (Background "
                                    "servers and a running game keep running.)"):
                return
            self.cancel_jobs()
        self.save_window()
        try:
            self.root.after_cancel(self._after)
        except (tk.TclError, AttributeError, ValueError):
            pass
        self.root.destroy()


def main(settings):
    root = tk.Tk(className="gi-ps-launcher")
    root.withdraw()                         # no flash of an unsized window
    App(root, settings)
    root.deiconify()
    root.mainloop()
    return 0
