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
from .widgets import PAD, Tooltip, WrapLabel, scrolled_tree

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
        ttk.Button(btns, text="Add banner", command=self.add).grid(row=0, column=1, padx=6)
        ttk.Button(btns, text="Remove banner", command=self.remove).grid(row=0, column=3)
        self.status = tk.StringVar()
        WrapLabel(self, textvariable=self.status, style="Hint.TLabel").grid(
            row=5, column=0, sticky="ew", pady=(6, 0))

        self._load()

    def _build_form(self):
        form = ttk.LabelFrame(self, text="Selected banner", padding=8)
        form.grid(row=3, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)
        self.f = {}
        specs = [("comment", "Name", "entry", None),
                 ("gachaType", "Type", "choice", _TYPE_LABELS),
                 ("rateUpItems5", "Featured 5★ (item ids, comma-separated)", "entry", None),
                 ("rateUpItems4", "Featured 4★ (item ids, comma-separated)", "entry", None),
                 ("costItemId", "Wish currency (item id)", "entry", None),
                 ("endTime", "Rotation ends (YYYY-MM-DD)", "entry", None)]
        for r, (key, label, kind, opts) in enumerate(specs):
            ttk.Label(form, text=label).grid(row=r, column=0, sticky="w", padx=(0, 10), pady=2)
            if kind == "choice":
                var = tk.StringVar()
                w = ttk.Combobox(form, textvariable=var, state="readonly", values=opts)
            else:
                var = tk.StringVar()
                w = ttk.Entry(form, textvariable=var)
            w.grid(row=r, column=1, sticky="ew", pady=2)
            self.f[key] = var
        Tooltip(form, "Item ids come from the game's avatar/weapon tables (e.g. 1052 = Raiden, "
                      "4103 = a 5★ weapon). Leave a field unchanged to keep it.")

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
        self.f["rateUpItems5"].set(", ".join(str(x) for x in s["rateUpItems5"]))
        self.f["rateUpItems4"].set(", ".join(str(x) for x in s["rateUpItems4"]))
        self.f["costItemId"].set("" if s["costItemId"] is None else str(s["costItemId"]))
        self.f["endTime"].set(s["endDate"])

    # ---- actions -------------------------------------------------------------
    def apply(self):
        if not self.current:
            self.status.set("Pick a banner from the list first.")
            return
        fields = {"comment": self.f["comment"].get(),
                  "rateUpItems5": self.f["rateUpItems5"].get(),
                  "rateUpItems4": self.f["rateUpItems4"].get(),
                  "costItemId": self.f["costItemId"].get(),
                  "endTime": self.f["endTime"].get()}
        tlabel = self.f["gachaType"].get()
        if tlabel in _LABEL_TO_TYPE:
            fields["gachaType"] = _LABEL_TO_TYPE[tlabel]
        # drop blanks so a cleared field doesn't wipe a value unintentionally
        fields = {k: v for k, v in fields.items()
                  if not (isinstance(v, str) and v.strip() == "") or k in ("rateUpItems5", "rateUpItems4")}
        try:
            self.c.server_banner_edit(self.sid, self.current, fields)
        except (ValueError, LauncherError) as e:
            self.app.error("Edit banner", str(e))
            return
        self._load()
        self.status.set(f"Saved. Restart the server to apply. ({self.current})")

    def add(self):
        tmpl = self.rows.get(self.tree.selection()[0]) if self.tree.selection() else None
        try:
            bid = self.c.server_banner_add(self.sid, self._file_of(tmpl))
        except (ValueError, LauncherError) as e:
            self.app.error("Add banner", str(e))
            return
        self._load()
        self.status.set(f"Added {bid} (a copy — edit it, then restart to apply).")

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
