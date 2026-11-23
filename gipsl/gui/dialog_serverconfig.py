"""Local server -> "Configure…": a friendly editor for a server's config.json values (rates,
resin, gameplay, limits, Spiral Abyss, shop…). Controls are generated from gipsl.serverconfig's
field spec. Changes are saved as per-server overrides that win on every restart (never reverted
by the patch source). Export/Import move a whole config between compatible builds as a portable
.gipsprofile file."""
import tkinter as tk
from tkinter import filedialog, ttk

from ..common import LauncherError
from .. import serverconfig as sc
from .widgets import PAD, ScrollFrame, Tooltip, WrapLabel


def _fmt(field, value):
    """Display string for a value in an entry/spinbox (bools are handled separately)."""
    if value is None:
        return ""
    if field["kind"] == "float":
        return f"{float(value):g}"
    return str(value)


class ServerConfigDialog:
    def __init__(self, app, sid):
        self.app, self.c, self.sid = app, app.c, sid
        name = (app.c.servers().get(sid, {}) or {}).get("name") or sid
        self.vars = {}          # path -> (tk var, kind)
        self.initial = {}       # path -> initial display string / bool
        try:
            values = self.c.server_config_values(sid)
        except LauncherError as e:
            app.error("Configure server", str(e))
            return

        self.top = top = tk.Toplevel(app.root)
        top.title(f"Configure server: {name}")
        top.transient(app.root)
        outer = ttk.Frame(top, padding=PAD)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)

        compat = self.c.server_compat(sid)
        WrapLabel(outer, text=f"Edit this server's settings. Changes are saved per server and "
                              f"applied on the next restart — the patch source never overwrites "
                              f"them. Export saves a portable profile you can import onto another "
                              f"compatible build ({compat['serverKind']} · game {compat['gameVersion']}).",
                  style="Hint.TLabel", minwrap=560).grid(row=0, column=0, sticky="ew", pady=(0, 8))

        nb = ttk.Notebook(outer)
        nb.grid(row=1, column=0, sticky="nsew")
        for title, fields in sc.SECTIONS:
            sf = ScrollFrame(nb)
            nb.add(sf, text=title)
            body = sf.body
            body.columnconfigure(1, weight=1)
            for r, field in enumerate(fields):
                self._add_field(body, r, field, values.get(field["path"]))
        from .banners_tab import BannersTab
        nb.add(BannersTab(nb, app, sid), text="Banners")

        btns = ttk.Frame(outer)
        btns.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        btns.columnconfigure(3, weight=1)
        ttk.Button(btns, text="Save", command=self.save).grid(row=0, column=0)
        ttk.Button(btns, text="Official defaults", command=self.official).grid(row=0, column=1, padx=6)
        ttk.Button(btns, text="Reset to build defaults", command=self.reset).grid(row=0, column=2)
        ttk.Button(btns, text="Export profile…", command=self.export).grid(row=0, column=4, padx=(0, 4))
        ttk.Button(btns, text="Import profile…", command=self.do_import).grid(row=0, column=5)
        ttk.Button(btns, text="Close", command=top.destroy).grid(row=0, column=6, padx=(6, 0))
        self.status = tk.StringVar()
        WrapLabel(outer, textvariable=self.status, style="Hint.TLabel").grid(
            row=3, column=0, sticky="ew", pady=(6, 0))

    def _add_field(self, body, r, field, value):
        path, kind = field["path"], field["kind"]
        ttk.Label(body, text=field["label"]).grid(row=r, column=0, sticky="w", padx=(0, 10), pady=3)
        if kind == "bool":
            var = tk.BooleanVar(value=bool(value))
            w = ttk.Checkbutton(body, variable=var)
            self.initial[path] = bool(value)
        elif kind == "choice":
            var = tk.StringVar(value=_fmt(field, value))
            w = ttk.Combobox(body, textvariable=var, state="readonly",
                             values=field.get("options") or [])
            self.initial[path] = var.get()
        else:                                  # int / float
            var = tk.StringVar(value=_fmt(field, value))
            inc = field.get("step") or (1 if kind == "int" else 0.1)
            w = ttk.Spinbox(body, textvariable=var, from_=field.get("lo", 0),
                            to=field.get("hi", 10 ** 9), increment=inc, width=14)
            self.initial[path] = var.get()
        w.grid(row=r, column=1, sticky="w" if kind == "bool" else "ew", pady=3)
        if field.get("help"):
            Tooltip(w, field["help"])
            Tooltip(body.grid_slaves(row=r, column=0)[0], field["help"])
        self.vars[path] = (var, kind)

    def _edits(self):
        """Only the fields the user actually changed, as a {path: raw value} map."""
        edits = {}
        for path, (var, kind) in self.vars.items():
            cur = var.get()
            if cur != self.initial.get(path):
                if kind in ("int", "float") and str(cur).strip() == "":
                    continue           # left blank → not an edit
                edits[path] = cur
        return edits

    def save(self):
        edits = self._edits()
        if not edits:
            self.status.set("No changes to save.")
            return
        try:
            saved = self.c.server_config_save(self.sid, edits)
        except (ValueError, LauncherError) as e:
            self.app.error("Save config", str(e))
            return
        for path in edits:
            self.initial[path] = self.vars[path][0].get()
        self.status.set(f"Saved {len(edits)} change(s) — {len(saved)} override(s) total. "
                        f"Restart the server (Stop then Start) to apply.")

    def reset(self):
        if not self.app.ask("Reset config", "Clear ALL custom settings for this server and go "
                                            "back to the build defaults?"):
            return
        self.c.server_config_reset(self.sid)
        self._reload()
        self.status.set("Reset to build defaults. Restart the server to apply.")

    def official(self):
        if not self.app.ask("Official defaults", "Set this server to the official Genshin 7.0.0 "
                                                 "defaults — 1× rates, resin consumed (cap 200), "
                                                 "stamina/energy on, 4-character teams, shop on? "
                                                 "You can still tweak any value afterwards."):
            return
        self.c.server_config_official_defaults(self.sid)
        self._reload()
        self.status.set("Set to official Genshin 7.0.0 defaults. Restart the server to apply.")

    def export(self):
        path = filedialog.asksaveasfilename(
            parent=self.top, title="Export server config profile",
            defaultextension=sc.PROFILE_EXT, initialfile="server-config" + sc.PROFILE_EXT,
            filetypes=[("Server config profile", "*" + sc.PROFILE_EXT), ("All files", "*.*")])
        if not path:
            return
        try:
            self.c.server_config_save(self.sid, self._edits())    # fold in unsaved edits first
            self.c.server_config_export(self.sid, path)
        except (ValueError, LauncherError) as e:
            self.app.error("Export config", str(e))
            return
        self.status.set(f"Exported to {path}")

    def do_import(self):
        path = filedialog.askopenfilename(
            parent=self.top, title="Import server config profile",
            filetypes=[("Server config profile", "*" + sc.PROFILE_EXT), ("All files", "*.*")])
        if not path:
            return
        try:
            prof = self.c.server_config_import(self.sid, path)
        except (ValueError, LauncherError) as e:
            self.app.error("Import config", str(e))
            return
        self._reload()
        banners = prof.get("bannersApplied") or 0
        skipped = prof.get("bannersSkipped") or 0
        extra = (f" and {banners} banner edit(s)" if banners else "") + \
                (f" ({skipped} banner(s) not on this build — skipped)" if skipped else "")
        self.status.set(f"Imported {len(prof['overrides'])} setting(s){extra} from "
                        f"{prof.get('name') or path}. Restart the server to apply.")

    def _reload(self):
        values = self.c.server_config_values(self.sid)
        for path, (var, kind) in self.vars.items():
            v = values.get(path)
            if kind == "bool":
                var.set(bool(v))
            else:
                var.set(_fmt(sc.FIELDS[path], v))
            self.initial[path] = var.get() if kind != "bool" else bool(v)
