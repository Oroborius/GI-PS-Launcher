"""Mods tab: switch the optional mod loader on, manage the installed mods (enable/disable,
remove, install from a file) and find/install mods from GameBanana.

All network and disk work runs as app jobs (or, for the cheap local listing, a short worker
thread picked up in tick()) — never on the Tk thread. API text is shown as plain data."""
import os
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import filedialog, ttk

from .. import mods
from ..common import human
from .widgets import ScrollFrame, WrapLabel, scrolled_tree

SORT_LABELS = [label for _, label, _ in mods.GB_SORTS]


def day(ts):
    try:
        return time.strftime("%Y-%m-%d", time.localtime(int(ts))) if ts else ""
    except (OverflowError, OSError, ValueError):
        return ""


NEXUS_URL = "https://www.nexusmods.com/genshinimpact/mods/"

class ModsTab:
    def __init__(self, app, nb):
        self.app, self.c = app, app.c
        self.frame = ScrollFrame(nb)
        f = self.frame.body
        f.columnconfigure(0, weight=1)
        self.data_dir = self.c.st.data_dir
        self._local = None           # worker result: (status, listing)
        self._loading = False
        self.updates = {}            # base name -> GameBanana details of a newer upload
        self.results = []            # current GameBanana page
        self.detail = None           # details of the selected result
        self.page, self.pages, self.total = 1, 1, 0
        self.query = ""

        # ---- loader
        top = ttk.LabelFrame(f, text="Mod loader", padding=8)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)
        self.enabled = tk.BooleanVar(value=bool((self.c.st["mods"] or {}).get("enabled")))
        ttk.Checkbutton(top, text="Enable mods", variable=self.enabled,
                        command=self.toggle).grid(row=0, column=0, sticky="w")
        self.status = tk.StringVar(value="")
        ttk.Label(top, textvariable=self.status, style="Hint.TLabel").grid(
            row=0, column=1, sticky="w", padx=12)
        ttk.Button(top, text="Install/repair loader", command=self.install_loader).grid(
            row=0, column=2)
        WrapLabel(top, style="Hint.TLabel",
                  text="Mods are third-party files: they can break or stop working after a game "
                       "update. The loader is downloaded once into the launcher's data folder; "
                       "nothing is added to the game folder.").grid(
            row=1, column=0, columnspan=3, sticky="ew", pady=(4, 0))

        # ---- installed mods
        inst = ttk.LabelFrame(f, text="Installed mods", padding=8)
        inst.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        inst.columnconfigure(0, weight=1)
        tf, self.tree = scrolled_tree(inst, ("name", "state", "size", "source", "update"),
                                      (240, 80, 80, 200, 140), height=6)
        tf.grid(row=0, column=0, sticky="nsew")
        bb = ttk.Frame(inst)
        bb.grid(row=0, column=1, sticky="n", padx=(6, 0))
        for text, cmd in (("Enable / disable", self.toggle_selected), ("Remove", self.remove),
                          ("Open Mods folder", self.open_folder),
                          ("Install from file...", self.install_file),
                          ("Check for updates", self.check_updates),
                          ("Update selected", self.update_selected)):
            ttk.Button(bb, text=text, command=cmd).pack(fill="x", pady=2)

        # ---- GameBanana
        gb = ttk.LabelFrame(f, text="Find mods on GameBanana", padding=8)
        gb.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        gb.columnconfigure(0, weight=1)
        sr = ttk.Frame(gb)
        sr.grid(row=0, column=0, sticky="ew")
        sr.columnconfigure(0, weight=1)
        self.search = tk.StringVar()
        e = ttk.Entry(sr, textvariable=self.search)
        e.grid(row=0, column=0, sticky="ew")
        e.bind("<Return>", lambda ev: self.do_search())
        ttk.Button(sr, text="Search", command=self.do_search).grid(row=0, column=1, padx=(6, 0))
        self.sort = tk.StringVar(value=SORT_LABELS[0])
        cb = ttk.Combobox(sr, textvariable=self.sort, state="readonly", width=16, values=SORT_LABELS)
        cb.grid(row=0, column=2, padx=(6, 0))
        cb.bind("<<ComboboxSelected>>", lambda ev: self.do_search())
        self.show_mature = tk.BooleanVar(value=False)
        ttk.Checkbutton(sr, text="Show mature mods", variable=self.show_mature,
                        command=self.show_results).grid(row=0, column=3, padx=(6, 0))
        rf, self.rtree = scrolled_tree(gb, ("name", "author", "likes", "updated"),
                                       (300, 140, 60, 90), height=8, selectmode="browse")
        rf.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self.rtree.bind("<<TreeviewSelect>>", lambda ev: self.select_result())
        pg = ttk.Frame(gb)
        pg.grid(row=2, column=0, sticky="w", pady=(4, 0))
        ttk.Button(pg, text="< Previous", command=lambda: self.go_page(-1)).grid(row=0, column=0)
        self.page_text = tk.StringVar(value="")
        ttk.Label(pg, textvariable=self.page_text).grid(row=0, column=1, padx=8)
        ttk.Button(pg, text="Next >", command=lambda: self.go_page(1)).grid(row=0, column=2)
        self.info = tk.StringVar(value="Pick a mod to see its files.")
        WrapLabel(gb, textvariable=self.info).grid(row=3, column=0, sticky="ew", pady=(8, 0))
        ff, self.ftree = scrolled_tree(gb, ("file", "size", "scan"), (320, 80, 160), height=3,
                                       selectmode="browse")
        ff.grid(row=4, column=0, sticky="ew", pady=(4, 0))
        ab = ttk.Frame(gb)
        ab.grid(row=5, column=0, sticky="w", pady=(4, 0))
        ttk.Button(ab, text="Install selected file", command=self.install_selected).grid(
            row=0, column=0)
        ttk.Button(ab, text="Open page", command=self.open_page).grid(row=0, column=1, padx=6)
        # Nexus Mods only allows downloads through its website: browse there, then
        # "Install from file..." above.
        ttk.Button(ab, text="Browse Nexus Mods", command=lambda: webbrowser.open(NEXUS_URL)).grid(
            row=0, column=2)
        ttk.Label(ab, text="(download there, then use Install from file...)").grid(
            row=0, column=3, padx=(6, 0))
        self.first_browse = True

    # ---- local state (worker thread -> tick)
    def refresh(self):
        self.enabled.set(bool((self.c.st["mods"] or {}).get("enabled")))
        if self._loading:
            return
        self._loading = True
        dd = self.data_dir

        def work():
            try:
                self._local = (mods.loader_status(dd), mods.list_mods(dd))
            except Exception as e:                         # a broken folder must not break the tab
                self._local = ({"ok": False, "missing": [], "update": False, "error": repr(e)}, [])
        threading.Thread(target=work, daemon=True, name="mods-list").start()

    def tick(self):
        res, self._local = self._local, None
        if res is None:
            return
        self._loading = False
        st, rows = res
        self.status.set("loader installed" if st["ok"] else
                        "loader out of date (Install/repair updates it)" if st["update"] else
                        "loader not installed yet")
        for i in self.tree.get_children():
            self.tree.delete(i)
        self.rows = {}
        for m in rows:
            meta = m["meta"]
            src = (f"GameBanana #{meta['gamebanana']}" + (f" {meta['version']}" if meta.get("version") else "")
                   if meta.get("gamebanana") else "")
            self.rows[m["folder"]] = m
            self.tree.insert("", "end", iid=m["folder"], values=(
                m["name"], "on" if m["enabled"] else "off", human(m["size"]), src,
                "update available" if m["name"] in self.updates else ""))
        if self.first_browse and self.app.nb.select() == str(self.frame):
            self.first_browse = False
            self.do_search()

    def selected(self):
        sel = self.tree.selection()
        return sel[0] if sel else None

    def local_job(self, name, fn, *args):
        self.app.start_job(name, fn, *args, on_done=lambda j: self.refresh())

    # ---- loader + installed mods
    def toggle(self):
        self.c.set_mods_enabled(self.enabled.get())
        self.app.status.set("mods " + ("on — the loader is prepared at launch" if self.enabled.get()
                                       else "off"))

    def install_loader(self):
        self.local_job("mods: install loader", mods.ensure_loader, self.data_dir, True)

    def toggle_selected(self):
        sel = self.selected()
        if not sel:
            return
        try:
            mods.set_enabled(self.data_dir, sel, not mods.is_enabled(sel))
        except SystemExit as e:
            self.app.error("Mods", str(e))
        self.refresh()

    def remove(self):
        sel = self.selected()
        if sel and self.app.ask("Remove mod", f"Move {sel} to the trash folder?\n"
                                f"({mods.trash_dir(self.data_dir)})"):
            self.local_job("mods: remove", mods.remove_mod, self.data_dir, sel)

    def open_folder(self):
        from .. import applog
        os_dir = mods.mods_folder(self.data_dir)
        try:
            applog.open_folder(os_dir)
        except OSError as e:
            self.app.error("Mods", f"{os_dir}\n\n(could not open it: {e})")

    def install_file(self):
        p = filedialog.askopenfilename(parent=self.app.root, title="Mod archive",
                                       filetypes=[("Mod archives", "*.zip *.7z *.rar"),
                                                  ("All files", "*")])
        if p:
            name = os.path.splitext(os.path.basename(p))[0]
            self.local_job("mods: install", mods.install_archive, self.data_dir, p, name)

    def check_updates(self):
        def done(j):
            if j.ok:
                self.updates = j.result or {}
                self.app.info("Mod updates", f"{len(self.updates)} update(s) available."
                              if self.updates else "All GameBanana mods are up to date.")
            self.refresh()
        self.app.start_job("mods: check updates", mods.check_updates, self.data_dir, on_done=done)

    def update_selected(self):
        sel = self.selected()
        base = mods.base_name(sel) if sel else None
        if not sel or base not in self.updates:
            self.app.info("Mods", "Select a mod marked 'update available' (use Check for updates).")
            return
        files = self.updates[base]["files"]
        meta = mods.load_meta(self.data_dir)["mods"].get(base) or {}
        f = next((x for x in files if x["name"] == meta.get("file_name")), None) or files[0]
        if not self.confirm_scan(f):
            return

        def done(j):
            if j.ok:
                self.updates.pop(base, None)
            self.refresh()
        self.app.start_job("mods: update", mods.gb_update, self.data_dir, sel, True, on_done=done)

    # ---- GameBanana
    def confirm_scan(self, f):
        """Files whose GameBanana scan result is not 'clean' need an explicit yes."""
        if f["clean"]:
            return True
        return self.app.ask("Scan result", f"GameBanana's scan result for {f['name']} is "
                            f"'{f['av']}', not 'clean'.\n\nInstall it anyway?")

    def do_search(self):
        self.query = self.search.get().strip()
        self.page = 1
        self.load_page()

    def go_page(self, d):
        if 1 <= self.page + d <= self.pages:
            self.page += d
            self.load_page()

    def load_page(self):
        sort = next((k for k, label, _ in mods.GB_SORTS if label == self.sort.get()), "newest")

        def done(j):
            if not j.ok:
                return
            self.results = j.result["records"]
            self.pages = j.result["pages"]
            self.total = j.result["total"]
            self.show_results()
        self.app.start_job("mods: GameBanana", mods.gb_list, self.page, sort, self.query,
                           on_done=done)

    def show_results(self):
        """Fill the results list; mods GameBanana flags as mature stay hidden unless asked for."""
        shown = [r for r in self.results if self.show_mature.get() or not r.get("mature")]
        hidden = len(self.results) - len(shown)
        self.page_text.set(f"page {self.page} of {self.pages} ({self.total} mods"
                           + (f", {hidden} mature hidden on this page)" if hidden else ")"))
        for i in self.rtree.get_children():
            self.rtree.delete(i)
        for r in shown:
            self.rtree.insert("", "end", iid=str(r["id"]),
                              values=(r["name"], r["author"], r["likes"], day(r["updated"])))

    def select_result(self):
        sel = self.rtree.selection()
        if not sel:
            return

        def done(j):
            if not j.ok:
                return
            d = self.detail = j.result
            self.info.set(f"{d['name']} by {d['author']}   version {d['version'] or '?'}   "
                          f"updated {day(d['updated'])}\nLicense: {d['license'] or 'not stated'}")
            for i in self.ftree.get_children():
                self.ftree.delete(i)
            for f in d["files"]:
                self.ftree.insert("", "end", iid=str(f["id"]), values=(
                    f["name"], human(f["size"]), ("scan: " + f["av"]) if f["clean"] else
                    f"scan: {f['av']}  (NOT clean)"))
        self.app.start_job("mods: GameBanana details", mods.gb_details, int(sel[0]), on_done=done)

    def install_selected(self):
        sel = self.ftree.selection()
        if not self.detail or not sel:
            self.app.info("Mods", "Pick a mod and one of its files first.")
            return
        f = next((x for x in self.detail["files"] if str(x["id"]) == sel[0]), None)
        if f is None or not self.confirm_scan(f):
            return
        self.local_job("mods: install", mods.gb_install, self.data_dir, self.detail["id"], f["id"],
                       True)

    def open_page(self):
        if self.detail and self.detail.get("url"):
            webbrowser.open(self.detail["url"])
