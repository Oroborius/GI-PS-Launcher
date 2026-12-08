"""Mods tab: switch the optional mod loader on, manage the installed mods (enable/disable,
remove, install from a file) and find/install mods from GameBanana.

All network and disk work runs as app jobs (or, for the cheap local listing, a short worker
thread picked up in tick()) — never on the Tk thread. API text is shown as plain data."""
import os
import io
import queue
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import filedialog, ttk

from .. import mods
from ..common import human
from .widgets import ScrollFrame, WrapLabel, scrolled_tree

try:
    from PIL import Image, ImageTk
except ImportError:                 # browsing and installs work without Pillow
    Image = ImageTk = None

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
        self.rows = {}
        self.updates = {}            # base name -> GameBanana details of a newer upload
        self.compat = {}             # base name -> mods.check_mod result for _last_game_version
        self.results = []            # current GameBanana page
        self.detail = None           # details of the selected result
        self.page, self.pages, self.total = 1, 1, 0
        self.query = ""
        self._list_gen = self._detail_gen = self._image_gen = 0
        self._list_loading = False
        self._selected_id = None
        self._detail_job = None
        self._image_stop = threading.Event()
        self._image_results = queue.Queue()
        self._thumbs, self._previews = {}, {}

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
        tf, self.tree = scrolled_tree(inst, ("name", "state", "size", "for", "compat", "source", "update"),
                                      (200, 50, 70, 70, 105, 140, 120), height=6)
        tf.grid(row=0, column=0, sticky="nsew")
        self.compat_info = tk.StringVar(value="")
        WrapLabel(inst, textvariable=self.compat_info, style="Hint.TLabel").grid(
            row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self.tree.bind("<<TreeviewSelect>>", lambda ev: self.show_compat())
        bb = ttk.Frame(inst)
        bb.grid(row=0, column=1, sticky="n", padx=(6, 0))
        for text, cmd in (("Enable / disable", self.toggle_selected), ("Remove", self.remove),
                          ("Open Mods folder", self.open_folder),
                          ("Install from file...", self.install_file),
                          ("Check for updates", self.check_updates),
                          ("Update selected", self.update_selected),
                          ("Check compatibility", self.check_compat)):
            ttk.Button(bb, text=text, command=cmd).pack(fill="x", pady=2)

        # ---- GameBanana
        gb = ttk.LabelFrame(f, text="Find mods on GameBanana", padding=8)
        gb.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        gb.columnconfigure(0, weight=1)
        # A selected preview can change the natural height after the tab is mapped.
        gb.bind("<Configure>", lambda ev: self.frame.fit())
        sr = ttk.Frame(gb)
        sr.grid(row=0, column=0, sticky="ew")
        sr.columnconfigure(0, weight=1)
        self.search = tk.StringVar()
        e = ttk.Entry(sr, textvariable=self.search)
        e.grid(row=0, column=0, sticky="ew")
        e.bind("<Return>", lambda ev: self.do_search())
        ttk.Button(sr, text="Search", command=self.do_search).grid(row=0, column=1, padx=(6, 0))
        self.sort = tk.StringVar(value=SORT_LABELS[0])
        cb = self.sort_box = ttk.Combobox(sr, textvariable=self.sort, state="readonly", width=17, values=SORT_LABELS)
        cb.grid(row=0, column=2, padx=(6, 0))
        cb.bind("<<ComboboxSelected>>", lambda ev: self.do_search())
        self.show_mature = tk.BooleanVar(value=False)
        ttk.Checkbutton(sr, text="Show mature mods", variable=self.show_mature,
                        command=self.show_results).grid(row=0, column=3, padx=(6, 0))
        rf, self.rtree = scrolled_tree(gb, ("name", "author", "for", "likes", "updated"),
                                       (270, 130, 75, 65, 100), height=5, selectmode="browse",
                                       stretch="name")
        if Image is not None:
            self.app.style.configure("Mods.Treeview", rowheight=60)
            self.rtree.configure(show="tree headings", style="Mods.Treeview")
            self.rtree.column("#0", width=112, minwidth=112, stretch=False)
            self.rtree.heading("#0", text="Preview", anchor="center")
        self.tree.column("for", width=75, minwidth=65, stretch=False, anchor="center")
        for col, anchor in (("for", "center"), ("likes", "e"), ("updated", "center")):
            self.rtree.column(col, anchor=anchor, stretch=False)
            self.rtree.heading(col, anchor=anchor)
        rf.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self.rtree.bind("<<TreeviewSelect>>", lambda ev: self.select_result())
        pg = ttk.Frame(gb)
        pg.grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.prev_btn = ttk.Button(pg, text="< Previous", command=lambda: self.go_page(-1), state="disabled")
        self.prev_btn.grid(row=0, column=0)
        self.page_text = tk.StringVar(value="")
        ttk.Label(pg, textvariable=self.page_text).grid(row=0, column=1, padx=8)
        self.next_btn = ttk.Button(pg, text="Next >", command=lambda: self.go_page(1), state="disabled")
        self.next_btn.grid(row=0, column=2)
        details = ttk.Frame(gb)
        details.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        details.columnconfigure(0, weight=1)
        self.info = tk.StringVar(value="Pick a mod to see its files.")
        WrapLabel(details, textvariable=self.info).grid(row=0, column=0, sticky="ew")
        self.preview_label = ttk.Label(details)
        self.preview_label.grid(row=0, column=1, sticky="e", padx=(12, 0))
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

    def game_version(self):
        play = self.app.tabs.get("play")
        value = play.version.get() if play is not None else ""
        return value if isinstance(value, str) else ""

    def target_text(self, record):
        v, source = ((record["target_version"], record.get("target_source", ""))
                     if "target_version" in record else mods.mod_target_version(record))
        return (("≈" if source == "date" else "") + v
                + (" ⚠" if mods.target_is_newer(v, self.game_version(), source) else "")) if v else ""

    def detail_text(self):
        d = self.detail
        v = d.get("target_version", "")
        target = ""
        if v:
            target = f"\nMade for {v}"
            if mods.target_is_newer(v, self.game_version(), d.get("target_source")):
                game = '.'.join(self.game_version().split('.')[:2])
                target += f"; you run {game} — may not work."
            if d.get("target_source") == "date":
                target += " (estimated from update date)"
        return (f"{d['name']} by {d['author']}   version {d['version'] or '?'}   "
                f"updated {day(d['updated'])}\nLicense: {d['license'] or 'not stated'}" + target)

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
        game = self.game_version()
        if game != getattr(self, "_last_game_version", None):
            self._last_game_version = game
            self.compat = {}                        # the results were for the other version
            for iid in self.rows:
                if self.tree.exists(iid):
                    self.tree.set(iid, "compat", "")
            self.show_compat()
            for r in self.results:
                if self.rtree.exists(str(r["id"])):
                    self.rtree.set(str(r["id"]), "for", self.target_text(r))
            for iid, r in self.rows.items():
                if self.tree.exists(iid):
                    self.tree.set(iid, "for", self.target_text(r["meta"]))
            if self.detail:
                self.info.set(self.detail_text())
        self._fill_images()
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
                m["name"], "on" if m["enabled"] else "off", human(m["size"]), self.target_text(meta),
                mods.compat_label(self.compat[m["name"]]) if m["name"] in self.compat else "", src,
                "update available" if m["name"] in self.updates else ""))
        self.show_compat()
        if self.first_browse and self.app.nb.select() == str(self.frame):
            self.first_browse = False
            self.do_search()

    def selected(self):
        sel = self.tree.selection()
        return sel[0] if sel else None

    def local_job(self, name, fn, *args):
        self.app.start_job(name, fn, *args, on_done=lambda j: self.refresh())

    def install_job(self, name, fn, *args):
        """An install, followed by a compatibility check in the background."""
        def done(j):
            self.refresh()
            if j.ok:
                self.check_compat()
        self.app.start_job(name, fn, *args, on_done=done)

    # ---- compatibility
    def check_compat(self):
        game = self.game_version()

        def done(j):
            if j.ok and game == self.game_version():
                self.compat = j.result
                for iid, m in self.rows.items():
                    if self.tree.exists(iid) and m["name"] in self.compat:
                        self.tree.set(iid, "compat", mods.compat_label(self.compat[m["name"]]))
                self.show_compat()
        return self.app.start_job("mods: compatibility", mods.check_mods, self.data_dir, game,
                                  on_done=done, replace_key="mods-compat")

    def show_compat(self):
        sel = self.selected()
        name = mods.base_name(sel) if sel else None
        self.compat_info.set(f"{name}: {mods.compat_text(self.compat[name], self.game_version())}"
                             if name in self.compat else "")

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
            self.install_job("mods: install", mods.install_archive, self.data_dir, p, name)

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
                self.compat.pop(base, None)
            self.refresh()
            if j.ok:
                self.check_compat()
        self.app.start_job("mods: update", mods.gb_update, self.data_dir, sel, True, self.game_version(), on_done=done)

    # ---- GameBanana
    def confirm_scan(self, f):
        """Files whose GameBanana scan result is not 'clean' need an explicit yes."""
        if f["clean"]:
            return True
        return self.app.ask("Scan result", f"GameBanana's scan result for {f['name']} is "
                            f"'{f['av']}', not 'clean'.\n\nInstall it anyway?")

    def do_search(self):
        self.first_browse = False
        self.query = self.search.get().strip()
        # Search's API order is relevance; don't offer an ineffective index sort.
        self.sort_box.configure(state="disabled" if self.query else "readonly")
        self.load_page(1)

    def go_page(self, d):
        if not self._list_loading and 1 <= self.page + d <= self.pages:
            self.load_page(self.page + d)

    def load_page(self, page=None):
        page = self.page if page is None else page
        self._list_gen += 1
        gen = self._list_gen
        self._list_loading = True
        self._clear_details()
        self.results = []
        self._stop_images()
        self._clear_results()
        self.rtree.insert("", "end", iid="loading", values=("Loading…", "", "", "", ""))
        self.page_text.set(f"Loading page {page}…")
        self._page_buttons()
        sort = next((k for k, label, _ in mods.GB_SORTS if label == self.sort.get()), "newest")

        def done(j):
            if gen != self._list_gen:
                return
            self._list_loading = False
            if not j.ok:
                self._clear_results()
                error = "Cancelled" if j.error == "cancelled" else f"Could not load mods: {j.error or 'unknown error'}"
                self.rtree.insert("", "end", iid="error", values=(error, "", "", "", ""))
                self.page_text.set(error)
                self._page_buttons()
                return
            self.results = j.result["records"]
            self.page = j.result["page"]
            self.pages = j.result["pages"]
            self.total = j.result["total"]
            self.show_results()
        self.app.start_job("mods: GameBanana", mods.gb_list, page, sort, self.query,
                           on_done=done, replace_key="mods-list")

    def _page_buttons(self):
        for button, allowed in ((self.prev_btn, self.page > 1),
                                (self.next_btn, self.page < self.pages)):
            button.configure(state="normal" if allowed and self.results and not self._list_loading else "disabled")

    def _clear_results(self):
        for i in self.rtree.get_children():
            self.rtree.delete(i)

    def _clear_details(self):
        if self._detail_job is not None:
            self._detail_job.superseded = True
            self._detail_job.cancel()
            self._detail_job = None
        self._detail_gen += 1
        self._selected_id = None
        self.detail = None
        self.info.set("Pick a mod to see its files.")
        self.preview_label.configure(image="", text="")
        for i in self.ftree.get_children():
            self.ftree.delete(i)

    def _stop_images(self):
        self._image_stop.set()
        self._image_gen += 1
        self._thumbs, self._previews = {}, {}

    def show_results(self):
        """Fill the results list; mods GameBanana flags as mature stay hidden unless asked for."""
        if self._list_loading:
            return
        self._clear_details()
        self._stop_images()
        shown = [r for r in self.results if self.show_mature.get() or not r.get("mature")]
        hidden = len(self.results) - len(shown)
        self.page_text.set(f"Page {self.page} of {self.pages} ({self.total} mods"
                           + (f", {hidden} mature hidden on this page)" if hidden else ")"))
        if self.query:
            self.page_text.set(self.page_text.get() + " · relevance order")
        self._clear_results()
        for r in shown:
            self.rtree.insert("", "end", iid=str(r["id"]),
                              values=(r["name"], r["author"], self.target_text(r), r["likes"], day(r["updated"])))
        if not shown:
            self.rtree.insert("", "end", iid="empty", values=(
                "No visible mods on this page." if hidden else "No mods found.", "", "", "", ""))
        self._page_buttons()
        self._load_images(shown)

    def _load_images(self, rows):
        if Image is None:
            return
        stop = self._image_stop = threading.Event()
        gen, results = self._image_gen, self._image_results

        def work():
            # One worker per visible page. Retired workers stop after their bounded
            # download; only plain PIL images cross the queue, never Tk objects.
            for r in rows:
                if stop.is_set():
                    return
                url = r.get("preview") or r.get("thumbnail")
                if not url:
                    continue
                try:
                    raw = mods.gb_image(url)
                    if stop.is_set():
                        return
                    with Image.open(io.BytesIO(raw)) as image:
                        if image.width * image.height > 4_000_000:
                            continue
                        image = image.convert("RGB")
                        preview = image.copy()
                        preview.thumbnail((176, 96))
                        image.thumbnail((88, 54))
                    results.put((gen, str(r["id"]), image, preview))
                except Exception:             # a missing/bad image must not block browsing
                    continue
        threading.Thread(target=work, daemon=True, name="mods-thumbnails").start()

    def _fill_images(self):
        while True:
            try:
                gen, mid, thumb, preview = self._image_results.get_nowait()
            except queue.Empty:
                break
            if gen != self._image_gen or not self.rtree.exists(mid):
                continue
            self._thumbs[mid] = ImageTk.PhotoImage(thumb, master=self.app.root)
            self._previews[mid] = ImageTk.PhotoImage(preview, master=self.app.root)
            self.rtree.item(mid, image=self._thumbs[mid])
            if mid == self._selected_id:
                self.preview_label.configure(image=self._previews[mid], text="")

    def select_result(self):
        sel = self.rtree.selection()
        if not sel or not any(str(r["id"]) == sel[0] for r in self.results):
            return
        self._clear_details()
        self._selected_id = mid = sel[0]
        gen = self._detail_gen
        self.info.set("Loading mod details…")
        self.preview_label.configure(image=self._previews.get(mid, ""))

        def done(j):
            if gen != self._detail_gen or self._selected_id != mid:
                return
            if not j.ok:
                self.info.set(f"Could not load details: {j.error or 'unknown error'}")
                return
            d = self.detail = j.result
            self.info.set(self.detail_text())
            # Details may include compatibility in file names or description absent from Index.
            for r in self.results:
                if str(r["id"]) == mid:
                    for key in ("target_version", "target_source"):
                        r[key] = d[key]
            self.rtree.set(mid, "for", self.target_text(d))
            for i in self.ftree.get_children():
                self.ftree.delete(i)
            for f in d["files"]:
                self.ftree.insert("", "end", iid=str(f["id"]), values=(
                    f["name"], human(f["size"]), ("scan: " + f["av"]) if f["clean"] else
                    f"scan: {f['av']}  (NOT clean)"))
        self._detail_job = self.app.start_job("mods: GameBanana details", mods.gb_details, int(mid),
                                              on_done=done, replace_key="mods-details")

    def install_selected(self):
        sel = self.ftree.selection()
        if not self.detail or not sel:
            self.app.info("Mods", "Pick a mod and one of its files first.")
            return
        f = next((x for x in self.detail["files"] if str(x["id"]) == sel[0]), None)
        if f is None or not self.confirm_scan(f):
            return
        self.install_job("mods: install", mods.gb_install, self.data_dir, self.detail["id"], f["id"],
                         True, None, self.game_version())

    def open_page(self):
        if self.detail and self.detail.get("url"):
            webbrowser.open(self.detail["url"])
