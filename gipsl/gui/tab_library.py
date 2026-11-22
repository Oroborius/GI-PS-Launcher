"""Game library: downloadable versions (official, live from HoYo + saved mirrors), voice-overs,
Download / Verify / Restore stock, mirror sources, installed versions."""
import os
import tkinter as tk
from tkinter import simpledialog, ttk

from ..controller import LANGUAGES
from .widgets import ScrollFrame, WrapLabel, path_field, scrolled_tree


class LibraryTab:
    def __init__(self, app, nb):
        self.app, self.c = app, app.c
        self.frame = ScrollFrame(nb)
        f = self.frame.body
        f.columnconfigure(0, weight=1)

        dl = ttk.LabelFrame(f, text="Download", padding=8)
        dl.grid(row=0, column=0, sticky="ew")
        dl.columnconfigure(1, weight=1)
        ttk.Label(dl, text="Version").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.entry = tk.StringVar()
        self.ver_cb = ttk.Combobox(dl, textvariable=self.entry, state="readonly")
        self.ver_cb.grid(row=0, column=1, sticky="ew")
        ttk.Button(dl, text="Refresh list", command=self.refresh_versions).grid(
            row=0, column=2, padx=(6, 0))
        self.age = tk.StringVar()
        WrapLabel(dl, textvariable=self.age, style="Hint.TLabel").grid(row=1, column=1, columnspan=2,
                                                                  sticky="ew")
        ttk.Label(dl, text="Voice-overs").grid(row=2, column=0, sticky="nw", padx=(0, 8), pady=4)
        lf = ttk.Frame(dl)
        lf.grid(row=2, column=1, columnspan=2, sticky="w", pady=4)
        want = set(self.c.st["languages"])
        self.langs = {}
        for i, l in enumerate(LANGUAGES):
            v = tk.BooleanVar(value=l in want)
            ttk.Checkbutton(lf, text=l, variable=v).grid(row=0, column=i, sticky="w", padx=(0, 10))
            self.langs[l] = v
        self.videos = tk.BooleanVar(value=bool(self.c.st["with_videos"]))
        ttk.Checkbutton(lf, text="Cutscene videos (official, +~38 GiB)",
                        variable=self.videos).grid(row=1, column=0, columnspan=len(LANGUAGES),
                                                   sticky="w", pady=(4, 0))
        ttk.Label(dl, text="Library").grid(row=3, column=0, sticky="w", padx=(0, 8))
        self.lib_text = tk.StringVar()
        path_field(dl, self.lib_text).grid(row=3, column=1, columnspan=2, sticky="ew")
        ttk.Button(dl, text="Download (+ verify)", command=self.download).grid(
            row=4, column=1, sticky="w", pady=(8, 0))
        # overall progress of a running download (hidden otherwise)
        self.ovf = ttk.Frame(dl)
        self.ovf.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        self.ovf.columnconfigure(0, weight=1)
        self.ov_bar = ttk.Progressbar(self.ovf, mode="determinate", maximum=1000)
        self.ov_bar.grid(row=0, column=0, sticky="ew")
        self.ov_text = tk.StringVar()
        self.ov_phase = tk.StringVar()
        ttk.Label(self.ovf, textvariable=self.ov_text, font=("TkDefaultFont", 11, "bold")).grid(
            row=1, column=0, sticky="w", pady=(4, 0))
        WrapLabel(self.ovf, textvariable=self.ov_phase, style="Hint.TLabel").grid(
            row=2, column=0, sticky="ew")
        self.ovf.grid_remove()

        ms = ttk.LabelFrame(f, text="Mirror sources", padding=8)
        ms.grid(row=1, column=0, sticky="ew", pady=8)
        ms.columnconfigure(0, weight=1)
        self.mirrors = tk.Listbox(ms, height=3)
        self.mirrors.grid(row=0, column=0, rowspan=2, sticky="nsew")
        mys = ttk.Scrollbar(ms, orient="vertical", command=self.mirrors.yview)
        self.mirrors.configure(yscrollcommand=mys.set)
        mys.grid(row=0, column=1, rowspan=2, sticky="ns")
        ttk.Button(ms, text="Add mirror URL...", command=self.add_mirror).grid(
            row=0, column=2, padx=(6, 0), sticky="ew")
        ttk.Button(ms, text="Remove", command=self.remove_mirror).grid(
            row=1, column=2, padx=(6, 0), pady=(4, 0), sticky="new")

        ins = ttk.LabelFrame(f, text="Installed", padding=8)
        ins.grid(row=2, column=0, sticky="nsew")
        f.rowconfigure(2, weight=1)
        ins.columnconfigure(0, weight=1)
        ins.rowconfigure(0, weight=1)
        tf, self.tree = scrolled_tree(ins, ("version", "voice", "source", "content", "path"),
                                      (80, 150, 80, 230, 300), height=5, selectmode="browse")
        tf.grid(row=0, column=0, sticky="nsew")
        b = ttk.Frame(ins)
        b.grid(row=0, column=1, sticky="n", padx=(6, 0))
        ttk.Button(b, text="Verify files", command=lambda: self.verify(False)).pack(fill="x")
        ttk.Button(b, text="Quick verify (sizes)", command=lambda: self.verify(True)).pack(fill="x", pady=4)
        ttk.Button(b, text="Restore stock files", command=self.restore).pack(fill="x")
        ttk.Button(b, text="Pack for mirror...", command=self.pack).pack(fill="x", pady=(12, 0))
        ttk.Button(b, text="Add existing...", command=self.add_existing).pack(fill="x", pady=(12, 4))
        ttk.Button(b, text="Forget (keep files)", command=self.forget).pack(fill="x")
        self._entries = []
        self._paths = {}
        self._versions = {}
        self._auto = False
        self.pack_dialog = None

    def refresh(self):
        self._entries = self.c.version_entries()
        labels = [e["label"] for e in self._entries]
        self.ver_cb.configure(values=labels)
        if self.entry.get() not in labels:
            self.entry.set(labels[0] if labels else "")
        _, ts, src = self.c.cached_official_versions()
        if ts:
            import time
            self.age.set(f"official list from {src}, {int((time.time() - ts) // 3600)} h old")
        else:
            self.age.set("no official list yet — Refresh list asks HoYo's servers")
            if not self._auto and not self.app.busy("versions"):
                self._auto = True
                self.refresh_versions()
        self.lib_text.set(os.path.join(self.c.st.library, "<version>", ""))
        self.mirrors.delete(0, "end")
        for m in self.c.st["mirrors"]:
            n = len(m.get("versions") or [])
            self.mirrors.insert("end", f"{m['name']}  —  {m['url']}  ({n} version(s))")
        keep = None                            # keep the selected install across refreshes
        try:
            sel = self.tree.selection()
            keep = self._paths.get(sel[0]) if sel else None
        except (tk.TclError, TypeError, IndexError):
            pass
        for i in self.tree.get_children():
            self.tree.delete(i)
        self._paths = {}
        self._versions = {}
        for e in self.c.installed():
            h = e.get("content_hash")
            content = "" if not h else (h[7:19] + "… " + ("(modified)" if e.get("modified")
                                                            else "(official files)"))
            if not e.get("complete", True):       # interrupted download — Download resumes it
                content = "⚠ download incomplete — click Download to resume"
            iid = self.tree.insert("", "end", values=(e["version"], ", ".join(e["languages"]) or "none",
                                                      e["source"], content, e["path"]))
            self._paths[iid] = e["path"]
            self._versions[iid] = e["version"]
            if keep and e["path"] == keep:
                try:
                    self.tree.selection_set(iid)
                except (tk.TclError, TypeError):
                    pass

    def _entry(self):
        for e in self._entries:
            if e["label"] == self.entry.get():
                return e
        return None

    def refresh_versions(self):
        def work():
            self.c.official_versions(refresh=True)
            self.c.refresh_mirrors()
        self.app.start_job("versions", work)

    def show_overall(self, info):
        """Overall progress of the running download (from the job's ("overall", info) events)."""
        from ..common import fmt_bytes_pair, fmt_eta
        try:
            self.ovf.grid()
        except tk.TclError:
            pass
        self.ov_bar.configure(value=int(info["pct"] * 10))
        txt = f"{fmt_bytes_pair(info['done'], info['total'])} — {info['pct']:.1f}%"
        if info.get("speed"):
            txt += f"   {info['speed'] / (1 << 20):.1f} MiB/s   ETA {fmt_eta(info.get('eta'))}"
        self.ov_text.set(txt)
        self.ov_phase.set(" · ".join(x for x in (info.get("step"), info.get("phase")) if x))

    def overall_done(self, job):
        self.ov_phase.set(("finished" if job.ok else "stopped — " + (job.error or "failed")
                           + " (Download again resumes)"))

    def download(self):
        e = self._entry()
        if not e:
            self.app.error("Download", "No version selected (Refresh list first).")
            return
        langs = [l for l, v in self.langs.items() if v.get()]
        if e["source"] == "mirror":
            missing = [l for l in langs if l not in e["languages"]]
            if missing:
                self.app.error("Download", f"The mirror has no {', '.join(missing)} voice-over "
                                           f"(it has: {', '.join(e['languages']) or 'none'}).")
                return
        self.c.set_languages(langs, self.videos.get())
        # no dialog here: the job resolves the real download size first, then asks with the size
        # and the free disk space (common.confirm_download -> the confirmation dialog)
        self.app.start_job(f"download {e['version']}", self.c.download, e, langs, self.videos.get())

    def _selected_game(self):
        sel = self.tree.selection()
        if not sel:
            self.app.error("Installed", "Select an installed version first.")
            return None
        return self._paths.get(sel[0])

    def pack(self):
        g = self._selected_game()
        if not g:
            return
        sel = self.tree.selection()
        ver = self._versions.get(sel[0], "") if sel else ""
        from .dialog_pack import PackDialog
        self.pack_dialog = PackDialog(self.app, g, ver if ver != "?" else "")

    def verify(self, quick):
        g = self._selected_game()
        if g:
            self.app.start_job("verify", self.c.verify, g, quick)

    def restore(self):
        g = self._selected_game()
        if g and self.app.ask("Restore", f"Put the stock (unpatched) files back in {g}?"):
            self.app.start_job("restore stock", self.c.restore_stock, g)

    def add_existing(self):
        from tkinter import filedialog
        d = filedialog.askdirectory(parent=self.app.root,
                                    title="Existing game folder (holds GenshinImpact.exe)")
        if not d:
            return
        v = simpledialog.askstring("Existing install", "Version (empty = detect it):",
                                   parent=self.app.root)
        if v is None:
            return
        verify = self.app.ask("Existing install", "Verify its files against pkg_version now? "
                                                  "(reads every file; can take a while)")
        self.app.start_job("add existing install", self.c.add_extra_game, d, v.strip() or None, verify)

    def forget(self):
        g = self._selected_game()
        if not g:
            return
        if not any(e["path"] == g and e["source"] == "external" for e in self.c.installed()):
            self.app.error("Forget", "Only existing installs added from elsewhere can be "
                                     "forgotten; library versions live in the library folder.")
            return
        if self.app.ask("Forget", f"Forget {g}? Its files are not touched."):
            self.c.remove_extra_game(g)
            self.refresh()

    def add_mirror(self):
        url = simpledialog.askstring("Add mirror", "Mirror URL (root with gameassets-index.cfg, "
                                                   "or a version folder):", parent=self.app.root)
        if not url:
            return
        name = simpledialog.askstring("Add mirror", "Name (optional):", parent=self.app.root) or ""
        self.app.start_job("add mirror", self.c.add_mirror, url, name)

    def remove_mirror(self):
        sel = self.mirrors.curselection()
        if not sel:
            return
        m = self.c.st["mirrors"][sel[0]]
        if self.app.ask("Remove mirror", f"Remove {m['url']}?"):
            self.c.remove_mirror(m["url"])
            self.refresh()
