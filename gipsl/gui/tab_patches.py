"""Patches: patch sources (repos with a patcher.cfg) — add (validates patcher.cfg without
cloning), install / update the client patch (plan shown verbatim, confirmed; no server is built),
remove. Hosting the server a source describes is optional: "Also host this server locally" or
"Build local server" (a local server, managed on the Local server tab)."""
import tkinter as tk
from tkinter import ttk

from .widgets import ScrollFrame, WrapLabel, row, scrolled_tree


class PatchesTab:
    def __init__(self, app, nb):
        self.app, self.c = app, app.c
        self.frame = ScrollFrame(nb)
        f = self.frame.body
        f.columnconfigure(0, weight=1)
        add = ttk.LabelFrame(f, text="Add a patch source", padding=8)
        add.grid(row=0, column=0, sticky="ew")
        add.columnconfigure(1, weight=1)
        self.url = tk.StringVar()
        self.ref = tk.StringVar()
        self.name = tk.StringVar()
        row(add, 0, "Git repo URL (https)", ttk.Entry(add, textvariable=self.url))
        row(add, 1, "Branch / tag / commit", ttk.Entry(add, textvariable=self.ref))
        row(add, 2, "Display name (optional)", ttk.Entry(add, textvariable=self.name))
        ttk.Button(add, text="Validate + add", command=self.add).grid(row=3, column=1, sticky="w", pady=4)
        WrapLabel(add, text="A patch source prepares the client patch files from the repo's "
                            "patcher.cfg. Only patcher.cfg is read now; nothing is cloned until "
                            "you install, and installing never builds or starts a server — to "
                            "play on someone else's server you only need the patch and their "
                            "address.", style="Hint.TLabel").grid(row=4, column=1, sticky="ew")

        lst = ttk.LabelFrame(f, text="Patch sources", padding=8)
        lst.grid(row=1, column=0, sticky="nsew", pady=8)
        f.rowconfigure(1, weight=1)
        lst.columnconfigure(0, weight=1)
        lst.rowconfigure(0, weight=1)
        cols = ("id", "name", "status", "versions", "dispatch", "local_server", "commit", "url")
        tf, self.tree = scrolled_tree(lst, cols, (130, 180, 70, 70, 190, 110, 80, 220), height=6,
                                      selectmode="browse")
        tf.grid(row=0, column=0, sticky="nsew")
        b = ttk.Frame(lst)
        b.grid(row=0, column=1, sticky="n", padx=(6, 0))
        ttk.Label(b, text="For game version").pack(anchor="w")
        self.version = tk.StringVar()
        self.ver_cb = ttk.Combobox(b, textvariable=self.version, state="readonly", width=16)
        self.ver_cb.pack(fill="x", pady=(2, 2))
        self.ver_hint = ttk.Frame(b)
        self.ver_hint.pack(fill="x")
        ttk.Label(self.ver_hint, text="No game installed yet —\npatches are checked against\n"
                                     "an installed version.", style="Hint.TLabel",
                  justify="left").pack(anchor="w")
        ttk.Button(self.ver_hint, text="Open Game library",
                   command=lambda: app.show_tab("library")).pack(fill="x", pady=(2, 0))
        self._hint_shown = True
        self.btns = ttk.Frame(b)
        self.btns.pack(fill="x", pady=(8, 0))
        ttk.Button(self.btns, text="Install patch", command=lambda: self.install(False)).pack(fill="x")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.update_buttons())
        ttk.Button(self.btns, text="Update", command=lambda: self.install(True)).pack(fill="x", pady=4)
        ttk.Button(self.btns, text="Remove", command=self.remove).pack(fill="x")
        self.host = tk.BooleanVar(value=False)
        self.host_cb = ttk.Checkbutton(self.btns, text="Also host this server\nlocally (build it)",
                                       variable=self.host)
        self.host_cb.pack(anchor="w", pady=(10, 2))
        self.build_btn = ttk.Button(self.btns, text="Build local server", command=self.build_server)
        self.build_btn.pack(fill="x", pady=(4, 0))
        self.busy_text = tk.StringVar()
        WrapLabel(self.btns, textvariable=self.busy_text, style="Hint.TLabel", minwrap=150).pack(
            fill="x", pady=(4, 0))

    def _show_hint(self, on):
        if on == self._hint_shown:
            return
        self._hint_shown = on
        try:
            if on:
                self.ver_hint.pack(fill="x", before=self.btns)
            else:
                self.ver_hint.pack_forget()
        except tk.TclError:
            pass

    def refresh(self):
        vers = [e["version"] for e in self.c.installed()]
        self.ver_cb.configure(values=vers)
        self._show_hint(not vers)
        if self.version.get() not in vers:
            last = self.c.st["last"].get("version")
            self.version.set(last if last in vers else (vers[0] if vers else ""))
        sel = self.selected()
        for i in self.tree.get_children():
            self.tree.delete(i)
        srvs = self.c.servers()
        srcs = self.c.patch_sources()
        for pid, r in sorted(srcs.items()):
            sid = r.get("server_id")
            local = (srvs[sid].get("name") or sid) if sid in srvs else \
                ("can build" if r.get("has_server") else "-")
            busy = self.c.busy_with(f"patch:{pid}", f"build:{pid}")
            self.tree.insert("", "end", iid=pid, values=(
                pid, r.get("name"), f"busy: {busy}" if busy else r.get("status"), ", ".join(r.get("client_versions") or []),
                r.get("dispatch_default") or "", local, (r.get("commit") or "")[:10],
                (r.get("url") or "") + (f" @ {r['ref']}" if r.get("ref") else "")))
        if sel and sel in srcs:
            self.tree.selection_set(sel)
        self.update_buttons()

    def update_buttons(self):
        """'Build local server' / 'Also host' only for an installed (cloned) patch source with
        a [server] section and no job of its own running; a running job shows 'busy'."""
        pid = self.selected()
        rec = self.c.patch_sources().get(pid) if pid else None
        busy = self.c.busy_with(f"patch:{pid}", f"build:{pid}") if pid else None
        ready = bool(rec) and rec.get("status") == "installed" and rec.get("has_server") \
            and not busy
        try:
            self.build_btn.configure(state="normal" if ready else "disabled")
            self.host_cb.configure(state="normal" if ready else "disabled")
            if not ready:
                self.host.set(False)
        except (tk.TclError, AttributeError):
            pass
        self.busy_text.set(f"busy: {busy}" if busy else
                           ("" if not rec or rec.get("status") == "installed" else
                            "Install the patch first — then its server can be built."
                            if rec.get("has_server") else ""))

    def selected(self):
        s = self.tree.selection()
        return s[0] if s else None

    def add(self):
        url = self.url.get().strip()
        if not url:
            self.app.error("Add patch source", "Enter the patch repo's git URL.")
            return

        def done(job):
            if job.ok:
                self.url.set(""); self.ref.set(""); self.name.set("")
        self.app.start_job("add patch source", self.c.patch_add, url, self.ref.get().strip() or None,
                           self.name.get().strip() or None, self.version.get() or None,
                           on_done=done)

    def install(self, update):
        pid = self.selected()
        if not pid:
            self.app.error("Install", "Select a patch source first.")
            return
        if not self.version.get():
            self.app.error("Install", "Download a game version first: compatibility is checked "
                                      "against an installed version.")
            return
        host = bool(self.host.get())
        if host and not self.c.patch_sources()[pid].get("has_server"):
            self.app.error("Install", "This patch source's patcher.cfg describes no server to "
                                      "build. Untick \"Also host this server locally\", or add "
                                      "an existing server on the Local server tab.")
            return
        self.app.start_job(("update " if update else "install ") + pid, self.c.patch_install,
                           pid, self.version.get(), update, host,
                           locks=(f"patch:{pid}",) + ((f"build:{pid}",) if host else ()),
                           on_done=lambda j: self.update_buttons())
        self.update_buttons()

    def build_server(self):
        pid = self.selected()
        if not pid:
            self.app.error("Build local server", "Select a patch source first.")
            return
        if not self.c.patch_sources()[pid].get("has_server"):
            self.app.error("Build local server", "This patch source's patcher.cfg describes no "
                                                 "server. Add an existing server on the Local "
                                                 "server tab instead.")
            return
        if self.c.patch_sources()[pid].get("status") != "installed":
            self.app.error("Build local server", "Install this patch source first (Install "
                                                 "patch) — its repo is cloned then; the server "
                                                 "can't be built before that.")
            return
        self.app.start_job("build server from " + pid, self.c.server_build, pid, None,
                           self.version.get() or None, locks=(f"patch:{pid}", f"build:{pid}"),
                           on_done=lambda j: self.update_buttons())
        self.update_buttons()

    def remove(self):
        pid = self.selected()
        if pid and self.app.ask("Remove patch source",
                                f"Remove patch source {pid}? Its checkout and prepared patch "
                                f"files are deleted; games it patched get their stock files "
                                f"back. Local servers are kept."):
            self.app.start_job("remove " + pid, self.c.patch_remove, pid,
                               locks=(f"patch:{pid}", f"build:{pid}"))
