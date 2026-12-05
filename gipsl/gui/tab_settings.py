"""Settings: library location, extra game dirs, Linux runner/prefix overrides, TLS options for
https dispatch targets, where config and data live."""
import os
import tkinter as tk
from tkinter import filedialog, ttk

from ..common import LauncherError
from .widgets import ScrollFrame, WrapLabel, path_field, row, scrolled_tree


# the "Linux: Wine runner dir / prefix" rows (a module flag so tests can flip it)
SHOW_LINUX_RUNNER = os.name != "nt"

BG_CHOICES = (("official", "Official launcher art (cached weekly)"),
              ("custom", "Custom image..."), ("none", "None"))


class SettingsTab:
    def __init__(self, app, nb):
        self.app, self.c = app, app.c
        self.frame = ScrollFrame(nb)
        f = self.frame.body
        f.columnconfigure(1, weight=1)
        st = self.c.st
        self.library = tk.StringVar(value=st["library"])
        lib = ttk.Frame(f)
        lib.columnconfigure(0, weight=1)
        ttk.Entry(lib, textvariable=self.library).grid(row=0, column=0, sticky="ew")
        ttk.Button(lib, text="Browse...", command=self.browse_library).grid(row=0, column=1, padx=(6, 0))
        row(f, 0, "Game library folder", lib)
        self.lib_eff = tk.StringVar()
        row(f, 1, "  in use", path_field(f, self.lib_eff))

        ttk.Label(f, text="Extra game dirs").grid(row=2, column=0, sticky="nw", pady=4)
        ex = ttk.Frame(f)
        ex.grid(row=2, column=1, sticky="ew", pady=4)
        ex.columnconfigure(0, weight=1)
        self.extra = tk.Listbox(ex, height=3)
        self.extra.grid(row=0, column=0, rowspan=2, sticky="nsew")
        exs = ttk.Scrollbar(ex, orient="vertical", command=self.extra.yview)
        self.extra.configure(yscrollcommand=exs.set)
        exs.grid(row=0, column=1, rowspan=2, sticky="ns")
        ttk.Button(ex, text="Add...", command=self.add_extra).grid(row=0, column=2, padx=(6, 0), sticky="ew")
        ttk.Button(ex, text="Remove", command=self.remove_extra).grid(row=1, column=2, padx=(6, 0),
                                                                     pady=(4, 0), sticky="new")

        lx = st["linux"] or {}
        self.runner = tk.StringVar(value=lx.get("runner", ""))
        self.prefix = tk.StringVar(value=lx.get("prefix", ""))
        if SHOW_LINUX_RUNNER:               # Windows runs the game natively: no Wine fields
            row(f, 3, "Linux: Wine runner dir", ttk.Entry(f, textvariable=self.runner))
            row(f, 4, "Linux: Wine prefix", ttk.Entry(f, textvariable=self.prefix))
            WrapLabel(f, text="Empty = the runner from the patch source's patcher.cfg and a shared "
                              "prefix managed by the launcher.",
                      style="Hint.TLabel").grid(row=5, column=1, sticky="ew")
        self.tls_verify = tk.BooleanVar(value=bool(st["tls_verify"]))
        self.cafile = tk.StringVar(value=st["tls_cafile"])
        ttk.Checkbutton(f, text="Verify certificates of https:// dispatch servers",
                        variable=self.tls_verify).grid(row=6, column=1, sticky="w", pady=(8, 0))
        ca = ttk.Frame(f)
        ca.columnconfigure(0, weight=1)
        ttk.Entry(ca, textvariable=self.cafile).grid(row=0, column=0, sticky="ew")
        ttk.Button(ca, text="Browse...", command=self.browse_ca).grid(row=0, column=1, padx=(6, 0))
        row(f, 7, "Extra CA file (PEM)", ca)
        self.fps = tk.StringVar(value=str(st["fps_unlock"] or 0))
        if SHOW_LINUX_RUNNER:
            row(f, 8, "Linux: FPS unlock", ttk.Entry(f, width=8, textvariable=self.fps))
            WrapLabel(f, text="0 = off. Otherwise the frame rate cap to set while the game runs "
                              "(e.g. 120). Uses fpsunlock (MIT, codeberg.org/NelloKudo/fpsunlock), "
                              "downloaded on first use.",
                      style="Hint.TLabel").grid(row=9, column=1, sticky="ew")
        ttk.Button(f, text="Save settings", command=self.save).grid(row=10, column=1, sticky="w", pady=8)

        ap = ttk.LabelFrame(f, text="Appearance", padding=8)
        ap.grid(row=11, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        ap.columnconfigure(1, weight=1)
        self.bg_mode = tk.StringVar()
        self.bg_custom = tk.StringVar()
        self.bg_note = tk.StringVar()
        brow = ttk.Frame(ap)
        brow.columnconfigure(1, weight=1)
        self.bg_cb = ttk.Combobox(brow, textvariable=self.bg_mode, state="readonly", width=34,
                                  values=[label for _, label in BG_CHOICES])
        self.bg_cb.grid(row=0, column=0, sticky="w")
        self.bg_cb.bind("<<ComboboxSelected>>", lambda e: self.on_bg_mode())
        ttk.Button(brow, text="Check for new art now",
                   command=lambda: self.app.load_background(force=True)).grid(
            row=0, column=2, padx=(6, 0))
        row(ap, 0, "Background", brow)
        crow = ttk.Frame(ap)
        crow.columnconfigure(0, weight=1)
        path_field(crow, self.bg_custom).grid(row=0, column=0, sticky="ew")
        ttk.Button(crow, text="Choose image...", command=self.choose_bg).grid(row=0, column=1, padx=(6, 0))
        row(ap, 1, "Custom image", crow)
        WrapLabel(ap, textvariable=self.bg_note, style="Hint.TLabel").grid(
            row=2, column=1, sticky="ew")

        where = ttk.LabelFrame(f, text="Where things live", padding=8)
        where.grid(row=12, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        where.columnconfigure(1, weight=1)
        self.cfg_path = tk.StringVar()
        self.data_path = tk.StringVar()
        row(where, 0, "Settings file", path_field(where, self.cfg_path))
        row(where, 1, "Data (patches, servers, runners, prefixes, cache)", path_field(where, self.data_path))
        self.where = tk.StringVar()
        WrapLabel(where, textvariable=self.where, style="Hint.TLabel").grid(
            row=2, column=0, columnspan=2, sticky="ew", pady=(2, 0))
        lrow = ttk.Frame(where)
        lrow.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        lrow.columnconfigure(2, weight=1)
        ttk.Button(lrow, text="Open log folder", command=self.open_logs).grid(row=0, column=0)
        ttk.Button(lrow, text="Save diagnostics...", command=self.save_diagnostics).grid(
            row=0, column=1, padx=6)
        WrapLabel(lrow, text="Reporting a problem? Send us the diagnostics zip (logs, redacted "
                             "settings, versions — no passwords or tokens).",
                  style="Hint.TLabel").grid(row=0, column=2, sticky="ew")

        dp = ttk.LabelFrame(f, text="Dependencies", padding=8)
        dp.grid(row=13, column=0, columnspan=2, sticky="nsew", pady=(8, 0))
        f.rowconfigure(13, weight=1)
        dp.columnconfigure(0, weight=1)
        dp.rowconfigure(0, weight=1)
        tf, self.deps = scrolled_tree(dp, ("name", "status", "detail"), (90, 80, 420), height=6)
        tf.grid(row=0, column=0, sticky="nsew")
        db = ttk.Frame(dp)
        db.grid(row=0, column=1, sticky="n", padx=(6, 0))
        ttk.Button(db, text="Check again", command=self.check_deps).pack(fill="x")
        ttk.Button(db, text="Install missing...", command=self.install_deps).pack(fill="x", pady=4)
        self._deps_checked = False

    def open_logs(self):
        try:
            self.c.open_log_folder()
        except Exception as e:
            self.app.error("Log folder", f"{self.c.log_folder()}\n\n(could not open it: {e})")

    def save_diagnostics(self):
        import time
        from tkinter import filedialog
        p = filedialog.asksaveasfilename(
            parent=self.app.root, title="Save diagnostics", defaultextension=".zip",
            initialfile=f"gi-ps-launcher-diagnostics-{time.strftime('%Y%m%d-%H%M%S')}.zip",
            filetypes=[("Zip archive", "*.zip")])
        if p:
            self.app.start_job("save diagnostics", self.c.diagnostics, p,
                               on_done=lambda j: j.ok and self.app.info(
                                   "Diagnostics", f"Saved {j.result}\n\nAttach it to your bug report."))

    def refresh(self):
        i = self.c.info()
        self.lib_eff.set(i["library"])
        self.cfg_path.set(i["config"])
        self.data_path.set(i["data_dir"])
        self.where.set(f"Portable mode: {'yes' if i['portable'] else 'no'} "
                       f"(create a file named 'portable' next to the launcher to enable)")
        self.show_bg_state()
        self.extra.delete(0, "end")
        if not self._deps_checked:
            self._deps_checked = True
            self.check_deps()
        self._extra = self.c.extra_games()
        for p, v in self._extra:
            self.extra.insert("end", f"{p}   ({v or 'version auto-detected'})")

    # ---- appearance
    def show_bg_state(self):
        b = self.app.bg_settings()
        self.bg_mode.set(dict(BG_CHOICES)[b["mode"]])
        self.bg_custom.set(b["custom"])
        from .. import background as bgm
        note = self.app.bg_state.get("note") or ""
        if b["mode"] == "official":
            m = bgm.Cache(self.app.bg_dir).meta()
            if m.get("fetched_at"):
                import time
                note = (f"{note} — last checked {time.strftime('%Y-%m-%d %H:%M', time.localtime(m['fetched_at']))}"
                        f", re-checked weekly. Shown on the Play tab; the colours follow it.")
        if bgm.pillow() is None and b["mode"] != "none":
            note = ("Pillow is not installed, so images can't be shown (plain theme). "
                    "From source: pip install pillow. ") + note
        self.bg_note.set(note)

    def _save_bg(self, mode, custom):
        self.c.st.update(background={"mode": mode, "custom": custom})
        self.app.load_background()
        self.show_bg_state()

    def on_bg_mode(self):
        mode = {label: k for k, label in BG_CHOICES}.get(self.bg_mode.get(), "official")
        custom = self.app.bg_settings()["custom"]
        if mode == "custom" and not custom:
            self.choose_bg()
            return
        self._save_bg(mode, custom)

    def choose_bg(self):
        p = filedialog.askopenfilename(parent=self.app.root, title="Background image",
                                       filetypes=[("Images", "*.png *.jpg *.jpeg *.webp"),
                                                  ("All files", "*")])
        if p:
            self._save_bg("custom", p)
        else:
            self.show_bg_state()

    def check_deps(self):
        self.app.start_job("check dependencies", self.c.deps_report, on_done=self.show_deps)

    def show_deps(self, job):
        if not job.ok:
            return
        for i in self.deps.get_children():
            self.deps.delete(i)
        for name, okk, detail, hint in job.result or []:
            self.deps.insert("", "end", values=(name, "OK" if okk else "MISSING",
                                                detail if okk else (detail + " — " if detail else "") + hint))

    def install_deps(self):
        self.app.start_job("install dependencies", self.c.deps_install,
                           on_done=lambda j: self.check_deps())

    def browse_library(self):
        d = filedialog.askdirectory(parent=self.app.root, title="Game library folder")
        if d:
            self.library.set(d)

    def browse_ca(self):
        p = filedialog.askopenfilename(parent=self.app.root, title="CA bundle (PEM)")
        if p:
            self.cafile.set(p)

    def add_extra(self):
        d = filedialog.askdirectory(parent=self.app.root, title="Game directory (has GenshinImpact.exe)")
        if not d:
            return
        from tkinter import simpledialog
        v = simpledialog.askstring("Existing game", "Version (empty = detect it):",
                                   parent=self.app.root)
        if v is None:
            return
        try:
            self.c.add_extra_game(d, v.strip() or None)
        except LauncherError as e:
            self.app.error("Existing game", str(e))
        self.app.refresh_all()

    def remove_extra(self):
        sel = self.extra.curselection()
        if sel:
            self.c.remove_extra_game(self._extra[sel[0]][0])
            self.app.refresh_all()

    def save(self):
        self.c.set_library(self.library.get().strip())
        self.c.set_linux(self.runner.get(), self.prefix.get())
        self.c.set_tls(self.tls_verify.get(), self.cafile.get())
        try:
            self.c.set_fps_unlock(int(self.fps.get().strip() or 0))
        except ValueError:
            self.app.status.set("FPS unlock must be a number (0 = off)")
            return
        self.app.status.set("settings saved")
        self.app.refresh_all()
