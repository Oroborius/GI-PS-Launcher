"""The "Banners" tab of the server config editor: a searchable list of every gacha banner on the
build, with a form to edit the name, type, featured 5★/4★ items, cost currency and rotation end
date (the rotation timer), plus add/remove. Banner JSON lives in the build's data/Banners/ files;
edits are applied there in place and also recorded on the server so they travel in the exported
config profile (gipsl.serverconfig) and re-apply on a compatible build. Weights and fallback pools
are preserved untouched."""
import tkinter as tk
from tkinter import ttk

from .. import bannerconfig as bc
from ..common import LauncherError
from .widgets import PAD, Tooltip, WrapLabel, pick_items, scrolled_tree

_TYPE_LABELS = [bc.GACHA_TYPES[k] for k in (301, 400, 302, 200, 500)]
_LABEL_TO_TYPE = {v: k for k, v in bc.GACHA_TYPES.items()}


class BannersTab(ttk.Frame):
    def __init__(self, parent, app, sid):
        super().__init__(parent, padding=PAD)
        self.app, self.c, self.sid = app, app.c, sid
        self.rows = {}          # tree iid -> summary dict
        self.current = None     # selected banner id
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)

        WrapLabel(self, text="Edit this build's gacha banners — the featured 5★/4★ items, the "
                             "banner type, the wish currency and the rotation end date (the "
                             "rotation timer). Pity weights and fallback pools are left untouched. "
                             "Changes apply on the next server restart, and travel with the config "
                             "profile (Export/Import) to other compatible builds.",
                  style="Hint.TLabel", minwrap=560).grid(row=0, column=0, sticky="ew", pady=(0, 6))

        top = ttk.Frame(self)
        top.grid(row=1, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="Search:").grid(row=0, column=0, padx=(0, 6))
        self.search = tk.StringVar()
        self.search.trace_add("write", lambda *_: self._fill())
        ttk.Entry(top, textvariable=self.search).grid(row=0, column=1, sticky="ew")

        fr, self.tree = scrolled_tree(self, ["name", "type", "end", "id"],
                                      [180, 130, 100, 150], height=9)
        fr.grid(row=2, column=0, sticky="nsew", pady=6)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        self._build_form()

        btns = ttk.Frame(self)
        btns.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        btns.columnconfigure(2, weight=1)
        ttk.Button(btns, text="Apply to banner", command=self.apply).grid(row=0, column=0)
        ttk.Button(btns, text="Create banner…", command=self.create).grid(row=0, column=1, padx=6)
        ttk.Button(btns, text="Remove banner", command=self.remove).grid(row=0, column=3)
        self.status = tk.StringVar()
        WrapLabel(self, textvariable=self.status, style="Hint.TLabel").grid(
            row=5, column=0, sticky="ew", pady=(6, 0))

        self._load()

    def _build_form(self):
        try:
            names = self.c.server_item_names(self.sid)
        except Exception:                                # noqa: BLE001 - names are a convenience
            names = {"characters": [], "weapons": [], "currencies": []}
        self._item_opts = names["characters"] + names["weapons"]
        self._name_by_id = dict(self._item_opts)
        self._curr_labels = [n for _, n in names["currencies"]]
        self._curr_id = {n: i for i, n in names["currencies"]}
        self._id_curr = {i: n for i, n in names["currencies"]}
        form = ttk.LabelFrame(self, text="Selected banner", padding=8)
        form.grid(row=3, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)
        self.f = {}
        self._epick = {"rateUpItems5": [], "rateUpItems4": []}
        self._edisp = {}

        def lbl(r, t):
            ttk.Label(form, text=t).grid(row=r, column=0, sticky="w", padx=(0, 10), pady=2)
        lbl(0, "Name")
        self.f["comment"] = tk.StringVar()
        ttk.Entry(form, textvariable=self.f["comment"]).grid(row=0, column=1, columnspan=2,
                                                             sticky="ew", pady=2)
        lbl(1, "Type")
        self.f["gachaType"] = tk.StringVar()
        ttk.Combobox(form, textvariable=self.f["gachaType"], state="readonly",
                     values=_TYPE_LABELS).grid(row=1, column=1, columnspan=2, sticky="ew", pady=2)

        def item_row(r, key, label):
            lbl(r, label)
            dv = tk.StringVar(value="—")
            self._edisp[key] = dv
            ttk.Entry(form, textvariable=dv, state="readonly").grid(row=r, column=1, sticky="ew", pady=2)

            def pick():
                sel = pick_items(self.winfo_toplevel(), f"{label} — search by name",
                                 self._item_opts, preselected=self._epick[key])
                if sel is not None:
                    self._epick[key] = sel
                    dv.set(self._names(sel))
            ttk.Button(form, text="Pick…", command=pick, width=7).grid(row=r, column=2, padx=(6, 0))
        item_row(2, "rateUpItems5", "Featured 5★")
        item_row(3, "rateUpItems4", "Featured 4★")
        lbl(4, "Wish currency")
        self.f["costItemId"] = tk.StringVar()
        ttk.Combobox(form, textvariable=self.f["costItemId"], state="readonly",
                     values=self._curr_labels).grid(row=4, column=1, columnspan=2, sticky="ew", pady=2)
        lbl(5, "Rotation ends (YYYY-MM-DD)")
        self.f["endTime"] = tk.StringVar()
        ttk.Entry(form, textvariable=self.f["endTime"]).grid(row=5, column=1, columnspan=2,
                                                            sticky="ew", pady=2)

    def _names(self, ids):
        return ", ".join(self._name_by_id.get(i, str(i)) for i in ids) or "—"

    # ---- data ----------------------------------------------------------------
    def _load(self):
        try:
            self.all = self.c.server_banners(self.sid)
        except (LauncherError, Exception) as e:  # noqa: BLE001 - surface any load issue in-tab
            self.all = []
            self.status.set(f"Could not load banners: {e}")
        self._fill()

    def _fill(self):
        q = self.search.get().strip().lower()
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        for s in self.all:
            hay = f"{s['name']} {s['type']} {s['id']}".lower()
            if q and q not in hay:
                continue
            iid = self.tree.insert("", "end",
                                   values=(s["name"], s["type"], s["endDate"] or "—", s["id"]))
            self.rows[iid] = s

    def _on_select(self, _evt=None):
        sel = self.tree.selection()
        if not sel:
            return
        s = self.rows.get(sel[0])
        if not s:
            return
        self.current = s["id"]
        self.f["comment"].set(s["name"] if s["name"] != "(unnamed)" else "")
        self.f["gachaType"].set(bc.GACHA_TYPES.get(s["gachaType"], ""))
        self._epick["rateUpItems5"] = list(s["rateUpItems5"])
        self._edisp["rateUpItems5"].set(self._names(s["rateUpItems5"]))
        self._epick["rateUpItems4"] = list(s["rateUpItems4"])
        self._edisp["rateUpItems4"].set(self._names(s["rateUpItems4"]))
        self.f["costItemId"].set(self._id_curr.get(s["costItemId"], ""))
        self.f["endTime"].set(s["endDate"])

    # ---- actions -------------------------------------------------------------
    def apply(self):
        if not self.current:
            self.status.set("Pick a banner from the list first.")
            return
        fields = {"rateUpItems5": self._epick["rateUpItems5"],
                  "rateUpItems4": self._epick["rateUpItems4"]}
        if self.f["comment"].get().strip():
            fields["comment"] = self.f["comment"].get().strip()
        tlabel = self.f["gachaType"].get()
        if tlabel in _LABEL_TO_TYPE:
            fields["gachaType"] = _LABEL_TO_TYPE[tlabel]
        if self.f["costItemId"].get() in self._curr_id:
            fields["costItemId"] = self._curr_id[self.f["costItemId"].get()]
        if self.f["endTime"].get().strip():
            fields["endTime"] = self.f["endTime"].get().strip()
        try:
            self.c.server_banner_edit(self.sid, self.current, fields)
        except (ValueError, LauncherError) as e:
            self.app.error("Edit banner", str(e))
            return
        self._load()
        self.status.set(f"Saved. Restart the server to apply. ({self.current})")

    def create(self):
        """Guided creator: pick a type (clones an authentic template so pity/weights/pools are real),
        and choose featured characters/weapons and currency BY NAME (no raw ids)."""
        names = self.c.server_item_names(self.sid)
        item_opts = names["characters"] + names["weapons"]
        name_by_id = dict(item_opts)
        curr = names["currencies"]
        curr_labels = [n for _, n in curr]
        curr_id = {n: i for i, n in curr}

        top = tk.Toplevel(self)
        top.title("Create banner")
        top.transient(self.winfo_toplevel())
        frm = ttk.Frame(top, padding=PAD)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(1, weight=1)
        WrapLabel(frm, text="Clones an authentic template of the chosen type (real pity / weights / "
                            "pools). Pick the featured characters or weapons by name — no item ids "
                            "to look up. Leave a field blank to keep the template's.",
                  style="Hint.TLabel", minwrap=440).grid(row=0, column=0, columnspan=3,
                                                         sticky="ew", pady=(0, 8))
        tvar = tk.StringVar(value=_TYPE_LABELS[0])
        cvar = tk.StringVar()
        evar = tk.StringVar()
        curvar = tk.StringVar(value=curr_labels[0] if curr_labels else "")
        picks = {"rateUpItems5": [], "rateUpItems4": []}
        disp = {}

        def row_label(r, text):
            ttk.Label(frm, text=text).grid(row=r, column=0, sticky="w", padx=(0, 10), pady=2)
        row_label(1, "Type")
        ttk.Combobox(frm, textvariable=tvar, state="readonly", values=_TYPE_LABELS).grid(
            row=1, column=1, columnspan=2, sticky="ew", pady=2)
        row_label(2, "Name")
        ttk.Entry(frm, textvariable=cvar).grid(row=2, column=1, columnspan=2, sticky="ew", pady=2)

        def item_row(r, key, label):
            row_label(r, label)
            dv = tk.StringVar(value="(none — keeps template's)")
            disp[key] = dv
            ttk.Entry(frm, textvariable=dv, state="readonly").grid(row=r, column=1, sticky="ew", pady=2)

            def do_pick():
                sel = pick_items(top, f"{label} — search a character or weapon by name",
                                 item_opts, preselected=picks[key])
                if sel is not None:
                    picks[key] = sel
                    dv.set(", ".join(name_by_id.get(i, str(i)) for i in sel) or "(none)")
            ttk.Button(frm, text="Pick…", command=do_pick, width=7).grid(row=r, column=2, padx=(6, 0))
        item_row(3, "rateUpItems5", "Featured 5★")
        item_row(4, "rateUpItems4", "Featured 4★")
        row_label(5, "Wish currency")
        ttk.Combobox(frm, textvariable=curvar, state="readonly", values=curr_labels).grid(
            row=5, column=1, columnspan=2, sticky="ew", pady=2)
        row_label(6, "Rotation ends (YYYY-MM-DD)")
        ttk.Entry(frm, textvariable=evar).grid(row=6, column=1, columnspan=2, sticky="ew", pady=2)
        st = tk.StringVar()
        WrapLabel(frm, textvariable=st, style="Hint.TLabel").grid(
            row=7, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        bb = ttk.Frame(frm)
        bb.grid(row=8, column=0, columnspan=3, sticky="e", pady=(8, 0))

        def do_create():
            gt = _LABEL_TO_TYPE.get(tvar.get())
            if gt is None:
                st.set("Pick a banner type.")
                return
            fields = {}
            if cvar.get().strip():
                fields["comment"] = cvar.get().strip()
            if picks["rateUpItems5"]:
                fields["rateUpItems5"] = picks["rateUpItems5"]
            if picks["rateUpItems4"]:
                fields["rateUpItems4"] = picks["rateUpItems4"]
            if curvar.get() in curr_id:
                fields["costItemId"] = curr_id[curvar.get()]
            if evar.get().strip():
                fields["endTime"] = evar.get().strip()
            try:
                bid = self.c.server_banner_create(self.sid, gt, fields)
            except (ValueError, LauncherError) as e:
                st.set(str(e))
                return
            top.destroy()
            self._load()
            self.status.set(f"Created a {tvar.get()} banner ({bid}) — restart the server to apply.")
        ttk.Button(bb, text="Create", command=do_create).pack(side="right")
        ttk.Button(bb, text="Cancel", command=top.destroy).pack(side="right", padx=(0, 6))

    def remove(self):
        if not self.current:
            self.status.set("Pick a banner to remove first.")
            return
        if not self.app.ask("Remove banner", f"Delete banner {self.current}? This cannot be undone."):
            return
        try:
            self.c.server_banner_remove(self.sid, self.current)
        except (ValueError, LauncherError) as e:
            self.app.error("Remove banner", str(e))
            return
        self.current = None
        self._load()
        self.status.set("Removed. Restart the server to apply.")

    def _file_of(self, summary):
        """The on-disk file for a summary row, so Add clones into the same file."""
        if not summary:
            return None
        for e in bc.load_banners(self._sdir()):
            if e["id"] == summary["id"]:
                return e["file"]
        return None

    def _sdir(self):
        from .. import localservers
        return localservers.server_dir(self.c.st, self.sid)
