"""Local server: the local servers you host (optional — playing never needs one). Add an
existing server directory (no repo URL) or build one from a patch source; per server start /
stop / remove, status, live log (packet lines filtered), console."""
import os
import tkinter as tk
from tkinter import ttk

from ..common import LauncherError
from .widgets import LogPane, PAD, WrapLabel, choice_dialog, scrolled_tree

STATUS_EVERY = 8          # ticks between status polls (~1 s)


class LocalServerTab:
    def __init__(self, app, nb):
        self.app, self.c = app, app.c
        self.frame = f = ttk.Frame(nb, padding=PAD)     # the log fills the tab: no scrolling body
        f.columnconfigure(0, weight=1)
        top = ttk.Frame(f)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        cols = ("id", "name", "kind", "status", "state", "linked_patch", "directory")
        tf, self.tree = scrolled_tree(top, cols, (110, 150, 70, 90, 70, 140, 260), height=4,
                                      selectmode="browse")
        tf.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.switch())
        bb = ttk.Frame(top)
        bb.grid(row=0, column=1, sticky="n", padx=(6, 0))
        ttk.Button(bb, text="Add existing server...", command=self.add_existing).pack(fill="x")
        ttk.Button(bb, text="Build from patch source...", command=self.build).pack(fill="x", pady=4)
        ttk.Button(bb, text="Database...", command=self.database).pack(fill="x")
        ttk.Button(bb, text="Configure…", command=self.configure).pack(fill="x", pady=(4, 0))
        ttk.Button(bb, text="Remove", command=self.remove).pack(fill="x", pady=(4, 0))
        WrapLabel(top, text="Optional: only needed to host a server on this computer. Existing "
                            "servers are used in place (no repo needed). Launching against "
                            "127.0.0.1:8088 offers to start the linked server.",
                  style="Hint.TLabel").grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        # progress of a running server build (hidden until one runs): bar, step + %, detail
        self.bpf = ttk.Frame(top)
        self.bpf.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.bpf.columnconfigure(0, weight=1)
        self.bp_bar = ttk.Progressbar(self.bpf, mode="determinate", maximum=1000)
        self.bp_bar.grid(row=0, column=0, sticky="ew")
        self.bp_text = tk.StringVar()
        self.bp_detail = tk.StringVar()
        ttk.Label(self.bpf, textvariable=self.bp_text, font=("TkDefaultFont", 11, "bold")).grid(
            row=1, column=0, sticky="w", pady=(4, 0))
        WrapLabel(self.bpf, textvariable=self.bp_detail, style="Hint.TLabel").grid(
            row=2, column=0, sticky="ew")
        self.bpf.grid_remove()
        ctl = ttk.Frame(f)
        ctl.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        ctl.columnconfigure(2, weight=1)
        ttk.Button(ctl, text="Start", command=self.start).grid(row=0, column=0)
        ttk.Button(ctl, text="Stop", command=self.stop).grid(row=0, column=1, padx=4)
        ttk.Button(ctl, text="Version", command=self.version_info).grid(row=0, column=4, padx=4)
        self.quest = tk.BooleanVar(value=True)
        quests = ttk.Frame(ctl)
        quests.grid(row=0, column=2, sticky="w", padx=(12, 0))
        ttk.Checkbutton(quests, text="Quest Mode", variable=self.quest,
                        command=self.toggle_quest).grid(row=0, column=0, sticky="w")
        self.coop_quests = tk.BooleanVar(value=False)
        ttk.Checkbutton(quests, text="Seamless Co-op (experimental)", variable=self.coop_quests,
                        command=self.toggle_coop_quests).grid(row=0, column=1, sticky="w",
                                                              padx=(12, 0))
        # only shown while Seamless Co-op is on
        self.shared_loot = tk.BooleanVar(value=True)
        self.shared_loot_box = ttk.Checkbutton(quests, text="Shared Loot", variable=self.shared_loot,
                                               command=self.toggle_shared_loot)
        self.shared_loot_box.grid(row=1, column=1, sticky="w", padx=(32, 0))
        self.shared_loot_box.grid_remove()
        self.host_quests = tk.BooleanVar(value=False)
        self.host_quests_box = ttk.Checkbutton(quests, text="Show each other's quests (experimental)",
                                               variable=self.host_quests,
                                               command=self.toggle_host_quests)
        self.host_quests_box.grid(row=2, column=1, sticky="w", padx=(32, 0))
        self.host_quests_box.grid_remove()
        self.full_teams = tk.BooleanVar(value=False)
        self.full_teams_box = ttk.Checkbutton(quests, text="Full teams (experimental)",
                                              variable=self.full_teams,
                                              command=self.toggle_full_teams)
        self.full_teams_box.grid(row=3, column=1, sticky="w", padx=(32, 0))
        self.full_teams_box.grid_remove()
        self.hide = tk.BooleanVar(value=bool(self.c.st["server_log_filter"]))
        ttk.Checkbutton(ctl, text="Hide SEND:/RECV: packet lines", variable=self.hide,
                        command=self.toggle_filter).grid(row=0, column=3, sticky="e")
        self.state = tk.StringVar(value="")
        WrapLabel(ctl, textvariable=self.state).grid(row=1, column=0, columnspan=4, sticky="ew",
                                                     pady=(4, 0))
        self.log = LogPane(f, height=10, wrap="word")
        self.log.text.configure(padx=8, pady=6, spacing1=2)
        self.log.grid(row=2, column=0, sticky="nsew", pady=6)
        f.rowconfigure(2, weight=1)
        cmd = ttk.Frame(f)
        cmd.grid(row=3, column=0, sticky="ew")
        cmd.columnconfigure(1, weight=1)
        ttk.Label(cmd, text="Console command").grid(row=0, column=0, padx=(0, 8))
        self.cmd = tk.StringVar()
        e = ttk.Entry(cmd, textvariable=self.cmd)
        e.grid(row=0, column=1, sticky="ew", padx=(0, 4))
        e.bind("<Return>", lambda ev: self.send())
        ttk.Button(cmd, text="Send", command=self.send).grid(row=0, column=2)
        self.tail = None
        self.pid = None
        self.n = 0
        self._rows = {}

    # ---- list
    def refresh(self):
        sel = self.selected() or self.pid
        for i in self.tree.get_children():
            self.tree.delete(i)
        srcs = self.c.patch_sources()
        links = {}
        for pid, r in srcs.items():
            if r.get("server_id"):
                links.setdefault(r["server_id"], []).append(pid)
        self._rows = {}
        for sid, rec, running in self.c.server_rows():
            self._rows[sid] = (rec, running)
            status = rec.get("status") or "?"
            self.tree.insert("", "end", iid=sid, values=(
                sid, rec.get("name") or sid, rec.get("kind"), status,
                "running" if running else "stopped", ", ".join(links.get(sid, [])) or "-",
                rec.get("dir") or "(built) " + os.path.join("servers", sid)))
        ids = list(self._rows)
        if sel not in ids:
            from ..localservers import pick_server
            sel = pick_server(self.c.st, self.c.st["last"].get("patch")) if ids else None
        if sel:
            try:
                self.tree.selection_set(sel)
            except tk.TclError:
                pass
        if sel != self.pid:
            self.switch(sel)
        if not ids:
            self.state.set("no local server — add an existing one or build one (optional)")

    def selected(self):
        s = self.tree.selection()
        return s[0] if s else None

    def switch(self, sid=None):
        sid = sid or self.selected()
        if sid == self.pid and self.tail is not None:
            return
        self.pid = sid
        if sid:
            self.quest.set(self.c.server_questing(sid))
            self.coop_quests.set(self.c.server_coop_quests(sid))
            self.shared_loot.set(self.c.server_shared_loot(sid))
            self.host_quests.set(self.c.server_host_quests(sid))
            self.full_teams.set(self.c.server_full_teams(sid))
            self.show_coop_options()
        self.log.clear()
        self.tail = self.c.server_log_tail(self.pid, self.hide.get()) if self.pid else None
        if self.tail:
            self.tail.read_new()
            self.log.set_lines(self.tail.lines())
        self.poll_status()

    def toggle_filter(self):
        self.c.set_log_filter(self.hide.get())
        if self.tail:
            self.tail.hide_packets = self.hide.get()
            self.log.set_lines(self.tail.lines())

    def toggle_quest(self):
        if not self.pid:
            self.quest.set(True)
            self.state.set("Select a local server first to toggle Quest Mode.")
            return
        self.c.set_server_questing(self.pid, self.quest.get())
        self.state.set(f"Quest Mode {'enabled' if self.quest.get() else 'disabled'} for this server — "
                       f"restart it (Stop then Start) to apply.")

    def toggle_coop_quests(self):
        if not self.pid:
            self.coop_quests.set(False)
            self.state.set("Select a local server first to toggle Seamless Co-op.")
            return
        on = self.coop_quests.get()
        self.c.set_server_coop_quests(self.pid, on)
        self.show_coop_options()
        self.state.set(f"Seamless Co-op {'enabled' if on else 'disabled'} for this server — restart it "
                       f"(Stop then Start) to apply."
                       + (" Needs Quest Mode and an up-to-date server build." if on else ""))

    def show_coop_options(self):
        for box in (self.shared_loot_box, self.host_quests_box, self.full_teams_box):
            if self.coop_quests.get():
                box.grid()
            else:
                box.grid_remove()

    def toggle_host_quests(self):
        if not self.pid:
            return
        on = self.host_quests.get()
        self.c.set_server_host_quests(self.pid, on)
        self.state.set(f"Show each other's quests {'enabled' if on else 'disabled'} for this server — restart "
                       f"it (Stop then Start) to apply."
                       + (" Needs an up-to-date server build." if on else ""))

    def toggle_full_teams(self):
        if not self.pid:
            return
        on = self.full_teams.get()
        self.c.set_server_full_teams(self.pid, on)
        self.state.set(f"Full teams {'enabled' if on else 'disabled'} for this server — restart it "
                       f"(Stop then Start) to apply."
                       + (" Needs an up-to-date server build." if on else ""))

    def toggle_shared_loot(self):
        if not self.pid:
            return
        on = self.shared_loot.get()
        self.c.set_server_shared_loot(self.pid, on)
        self.state.set(f"Shared Loot {'enabled' if on else 'disabled'} for this server — restart it "
                       f"(Stop then Start) to apply.")

    def version_info(self):
        if not self.pid:
            self.state.set("Select a local server first.")
            return
        try:
            self.log.append(self.c.server_version_info(self.pid))
        except LauncherError as e:
            self.state.set(str(e))

    def poll_status(self):
        if not self.pid:
            return
        try:
            s = self.c.server_status(self.pid)
            rec = self._rows.get(self.pid, ({}, False))[0]
            extra = "" if rec.get("status") in ("ready", None) else \
                f" — {rec.get('status')}: " + "; ".join(rec.get("problems") or [])
            c = rec.get("commit")
            self.state.set(f"{self.pid}: " + (f"running (pid {s['pid']})" if s["running"]
                                              else "stopped") + extra
                           + (f" — built at {c[:12]}" if c else ""))
        except LauncherError as e:
            self.state.set(str(e))

    def tick(self):
        if self.tail:
            self.log.append(self.tail.read_new())
        self.n += 1
        if self.n % STATUS_EVERY == 0:
            self.poll_status()

    # ---- build progress
    def show_build(self, info):
        """A running server build's staged progress (the job's ("build", info) events)."""
        from ..common import fmt_eta
        try:
            self.bpf.grid()
        except tk.TclError:
            pass
        self.bp_bar.configure(value=int(info["pct"] * 10))
        txt = f"Building: {info['pct']:.1f}% — step {info['step']}/{info['steps']}: {info['name']}"
        txt += f"   {fmt_eta(info.get('elapsed'))} elapsed"
        if info.get("eta") is not None and info.get("state") == "running":
            txt += f"   ETA ~{fmt_eta(info['eta'])}"
        if info.get("state") in ("failed", "cancelled"):
            txt = f"Build {info['state']} at step {info['step']}/{info['steps']}: {info['name']}"
        self.bp_text.set(txt)
        self.bp_detail.set(info.get("detail") or "")

    def build_done(self, job):
        if job.ok and job.result:
            self.bp_bar.configure(value=1000)
            self.bp_text.set("Build finished" + (f": {job.result}" if isinstance(job.result, str)
                                                 else ""))
            self.bp_detail.set("")
        elif job.ok:
            self.bp_text.set("Build not done (declined)")
        else:
            self.bp_text.set("Build cancelled" if job.error == "cancelled" else "Build failed")
            self.bp_detail.set(("" if job.error == "cancelled" else
                                (job.error or "failed").splitlines()[0][:300] + " — ")
                               + "Build again, or Remove")

    # ---- actions
    def add_existing(self):
        add_existing_server(self.app)

    def database(self):
        sid = self.selected()
        if not sid:
            self.app.error("Database", "Select a local server first.")
            return
        rec = self._rows.get(sid, ({}, False))[0] or self.c.servers().get(sid) or {}
        if rec.get("kind") != "existing":
            self.app.error("Database", "A server built by the launcher keeps its database in "
                                       "the launcher's data folder.")
            return
        got = choose_database(self.app, rec.get("dir") or "", current=rec.get("mongo_dbpath"))
        if got is None:
            return
        dbpath, new = got
        self.app.start_job("database of " + sid, self.c.server_set_db, sid, dbpath, new,
                           locks=(f"server:{sid}",))

    def configure(self):
        sid = self.selected()
        if not sid:
            self.app.error("Configure", "Select a local server first.")
            return
        from .dialog_serverconfig import ServerConfigDialog
        ServerConfigDialog(self.app, sid)

    def build(self):
        srcs = self.c.patch_sources()
        opts = [f"{r.get('name') or pid} [{pid}]" for pid, r in sorted(srcs.items())
                if r.get("has_server")]
        if not opts:
            self.app.error("Build local server", "No patch source describes a server to build. "
                                                 "Add a patch source on the Patches tab, or add "
                                                 "an existing server directory.")
            return
        pick = choice_dialog(self.app.root, "Build local server",
                             "Build the server described by patch source:", opts)
        if not pick:
            return
        pid = pick.rsplit("[", 1)[1].rstrip("]")
        if self.c.patch_sources().get(pid, {}).get("status") != "installed":
            self.app.error("Build local server", f"Install patch source {pid} first (Patches "
                                                 f"tab: Install patch) — its repo is cloned then.")
            return
        self.app.start_job("build server from " + pid, self.c.server_build, pid,
                           locks=(f"patch:{pid}", f"build:{pid}"))

    def remove(self):
        sid = self.selected()
        if not sid:
            return
        rec = self._rows.get(sid, ({}, False))[0]
        what = ("Its build, logs and database are deleted." if rec.get("kind") == "built" else
                f"The server folder {rec.get('dir')} itself is not touched.")
        if self.app.ask("Remove local server", f"Remove local server {sid}? {what}"):
            self.app.start_job("remove server " + sid, self.c.server_remove, sid,
                               locks=(f"server:{sid}",) + ((f"build:{rec['source']}",)
                                                          if rec.get("source") else ()))

    def start(self):
        if self.pid:
            self.app.start_job(f"start server {self.pid}", self.c.server_start, self.pid,
                               locks=(f"server:{self.pid}",))

    def stop(self):
        if self.pid:
            self.app.start_job(f"stop server {self.pid}", self.c.server_stop, self.pid)

    def send(self):
        text = self.cmd.get().strip()
        if not text or not self.pid:
            return
        try:
            self.c.send_command(self.pid, text)
            self.log.append(f"> {text}")
            self.cmd.set("")
        except LauncherError as e:
            self.app.error("Console", str(e))


def add_existing_server(app):
    """Folder picker + name (+ which jar, if there are several). No repo URL: an existing server
    is used in place and is ready right away."""
    from tkinter import filedialog, simpledialog
    d = filedialog.askdirectory(parent=app.root, title="Existing server folder (holds the server .jar)")
    if not d:
        return
    from ..localservers import jars_in
    jars = jars_in(d)
    if not jars:
        app.error("Existing server", f"{d} has no .jar file — pick the folder that holds the "
                                     f"server jar (with config.json and resources).")
        return
    jar = None
    if len(jars) > 1:
        jar = choice_dialog(app.root, "Existing server", "Which jar is the server?", jars)
        if not jar:
            return
    name = simpledialog.askstring("Existing server", "Name:", initialvalue=os.path.basename(d),
                                  parent=app.root)
    if name is None:
        return
    got = choose_database(app, d)
    if got is None:
        return
    dbpath, new = got
    app.start_job("add existing server", app.c.server_add_existing, d, name.strip(), jar,
                  None, None, dbpath, new)


NEW_DB = "Start a NEW, empty database (in the launcher's data folder)"
PICK_DB = "Choose another folder..."
RUNNING_DB = "Use the MongoDB that is running on port {port} (no data folder)"


def choose_database(app, server_dir, current=None):
    """Which MongoDB data dir an existing server uses. Detected ones (next to the server) are
    offered first; the user can pick a folder, or explicitly ask for a new empty database.
    Returns (dbpath or None, new_db) or None (cancelled)."""
    from tkinter import filedialog
    from ..common import port_up
    found, port = app.c.mongo_candidates(server_dir)
    opts = ([current] if current and current not in found else []) + found
    running = port_up(f"127.0.0.1:{port}")
    extra = ([RUNNING_DB.format(port=port)] if running and not found else []) + [PICK_DB, NEW_DB]
    prompt = (f"The server's database (its config.json uses MongoDB port {port}).\n"
              + (f"Found next to the server: {len(found)} data folder(s) — the first one is "
                 f"selected." if found else
                 "No MongoDB data folder was found next to the server — choose the one it "
                 "uses (the folder mongod runs with --dbpath)."))
    pick = choice_dialog(app.root, "Server database", prompt, opts + extra)
    if pick is None:
        return None
    if pick == NEW_DB:
        if not app.ask("Server database", "Start a NEW, EMPTY database for this server? Its "
                                          "existing accounts and progress will not be there."):
            return None
        return None, True
    if pick == PICK_DB:
        d = filedialog.askdirectory(parent=app.root, title="MongoDB data folder (has WiredTiger files)",
                                    initialdir=os.path.dirname(server_dir.rstrip(os.sep)) or None)
        if not d:
            return None
        return d, False
    if pick.startswith("Use the MongoDB that is running"):
        return None, False
    return pick, False
