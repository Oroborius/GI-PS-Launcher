"""Play: game version, patch (with compatibility), server address, Launch. No local server is
needed; for the local default address a stopped local server is offered (not forced).
The tab shows the background art (scaled to cover, re-rendered on resize, debounced) with the
controls in a panel on the left; the art under the panel's rim is pre-darkened so the panel
looks translucent (Tk has no alpha)."""
import os
import tkinter as tk
from tkinter import ttk

from ..common import LauncherError
from ..background import ATTRIBUTION, rgb_
from .widgets import Hint, LogPane, WrapLabel, row

MARGIN = 18             # panel distance from the tab edges
RIM = 12                # darkened art around the panel
RENDER_DELAY = 120      # ms debounce for re-rendering the art on resize


class PlayTab:
    def __init__(self, app, nb):
        self.app, self.c = app, app.c
        self.frame = ttk.Frame(nb, style="Bg.TFrame")
        self.frame.rowconfigure(0, weight=1)
        self.frame.columnconfigure(0, weight=1)
        self.canvas = tk.Canvas(self.frame, highlightthickness=0, borderwidth=0)
        self.canvas.keep_background = True          # theme walker: base colour set here
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.panel = f = ttk.Frame(self.canvas, style="Panel.TFrame", padding=14)
        self.frame.body = f                          # App.place_window sizes from this
        self._panel_win = self.canvas.create_window(MARGIN, MARGIN, window=f, anchor="nw")
        self._img_item = self.canvas.create_image(0, 0, anchor="nw")
        self._credit_bg = self.canvas.create_rectangle(0, 0, 0, 0, width=0, state="hidden")
        self._credit = self.canvas.create_text(0, 0, anchor="se", text="", state="hidden",
                                               font=("TkDefaultFont", 8))
        self.canvas.tag_lower(self._img_item)
        self.canvas.bind("<Configure>", lambda e: self.schedule_render())
        self.bg_image = None                         # PIL image (or None)
        self.bg_official = False
        self.palette = None
        self._photo = None
        self._render_job = None
        self._size = None
        f.columnconfigure(1, weight=1)
        self.version = tk.StringVar()
        self.profile = tk.StringVar()
        self.dispatch = tk.StringVar()
        self.compat_text = tk.StringVar()
        self.ver_cb = row(f, 0, "Game version", ttk.Combobox(f, textvariable=self.version,
                                                              state="readonly"))
        self.ver_cb.bind("<<ComboboxSelected>>", lambda e: self.on_version())
        self.ver_hint = Hint(f, "No games yet — download one or add an existing install in "
                                "Game library.", "Open Game library",
                             lambda: app.show_tab("library"))
        self.ver_hint.grid(row=1, column=1, sticky="ew", pady=(0, 4))
        self.prof_cb = row(f, 2, "Patch", ttk.Combobox(f, textvariable=self.profile,
                                                        state="readonly"))
        self.prof_cb.bind("<<ComboboxSelected>>", lambda e: self.on_profile())
        self.prof_hint = Hint(f, "No patches yet — add a patch source (repo URL) in Patches.",
                              "Open Patches", lambda: app.show_tab("patches"))
        self.prof_hint.grid(row=3, column=1, sticky="ew", pady=(0, 4))
        WrapLabel(f, textvariable=self.compat_text, style="Hint.TLabel").grid(
            row=4, column=1, sticky="ew")
        drow = ttk.Frame(f)
        drow.columnconfigure(0, weight=1)
        self.disp_cb = ttk.Combobox(drow, textvariable=self.dispatch)
        self.disp_cb.grid(row=0, column=0, sticky="ew")
        self.disp_cb.bind("<<ComboboxSelected>>", lambda e: self.on_dispatch())
        self.disp_cb.bind("<FocusOut>", lambda e: self.on_dispatch())
        ttk.Button(drow, text="Save entry", command=self.add_dispatch).grid(row=0, column=1, padx=4)
        ttk.Button(drow, text="Remove", command=self.remove_dispatch).grid(row=0, column=2)
        row(f, 5, "Server address", drow, pady=(6, 3))
        self.disp_text = tk.StringVar()
        WrapLabel(f, textvariable=self.disp_text, style="Hint.TLabel").grid(
            row=6, column=1, sticky="ew")
        self.launch_btn = ttk.Button(f, text="Launch", command=self.launch, style="Accent.TButton")
        self.launch_btn.grid(row=7, column=1, sticky="w", pady=8)
        self.status_lbl = ttk.Label(f, text="Status")
        self.status_lbl.grid(row=8, column=0, sticky="nw")
        self.out = LogPane(f, height=4, wrap="word")
        self.out.grid(row=8, column=1, sticky="nsew")
        self._status_shown = True
        f.rowconfigure(8, weight=1)
        self._compat_cache = {}
        self._ids = []
        self.tail = None
        self.launched = None

    # ---- background art
    def set_background(self, img, official, palette):
        """img: PIL image or None. Called on the Tk thread when the background is (re)loaded."""
        self.bg_image, self.bg_official, self.palette = img, official, palette
        self._size = None
        self.schedule_render()

    def schedule_render(self):
        try:
            if self._render_job:
                self.canvas.after_cancel(self._render_job)
            self._render_job = self.canvas.after(RENDER_DELAY, self.render)
        except tk.TclError:
            pass

    def render(self):
        self._render_job = None
        cv = self.canvas
        try:
            w, h = int(cv.winfo_width()), int(cv.winfo_height())
        except (tk.TclError, TypeError, ValueError):
            return
        if w < 50 or h < 50:
            return
        p = self.palette or {}
        mg = MARGIN if h >= 520 else MARGIN // 2
        pw = min(max(int(w * 0.52), 560), 820, w - 2 * mg)
        ph = h - 2 * mg
        cv.coords(self._panel_win, mg, mg)
        cv.itemconfigure(self._panel_win, width=pw, height=ph)
        self._fit_status(ph)
        if p:
            cv.configure(background=p["base"])
        if (w, h, id(self.bg_image)) == self._size:
            return
        self._size = (w, h, id(self.bg_image))
        if self.bg_image is None:
            cv.itemconfigure(self._img_item, image="")
            self._photo = None
            cv.itemconfigure(self._credit, state="hidden")
            cv.itemconfigure(self._credit_bg, state="hidden")
            return
        try:
            from PIL import ImageTk
            from ..background import cover
            rim = (mg - RIM, mg - RIM, mg + pw + RIM, mg + ph + RIM,
                   rgb_(p.get("base", "#000000")), 0.55)
            self._photo = ImageTk.PhotoImage(cover(self.bg_image, w, h, dim=rim), master=cv)
            cv.itemconfigure(self._img_item, image=self._photo)
        except Exception as e:                       # Pillow without ImageTk etc.: plain theme
            self._photo = None
            cv.itemconfigure(self._img_item, image="")
            self.app.log.append(f"background: cannot show the image ({e})")
            return
        if self.bg_official:
            cv.itemconfigure(self._credit, text=ATTRIBUTION, state="normal",
                             fill=p.get("fg", "#ffffff"))
            cv.coords(self._credit, w - 8, h - 5)
            x0, y0, x1, y1 = cv.bbox(self._credit)
            cv.coords(self._credit_bg, x0 - 6, y0 - 2, x1 + 4, y1 + 1)
            cv.itemconfigure(self._credit_bg, state="normal", fill=p.get("base", "#000000"))
            cv.tag_raise(self._credit_bg)
            cv.tag_raise(self._credit)
        else:
            cv.itemconfigure(self._credit, state="hidden")
            cv.itemconfigure(self._credit_bg, state="hidden")

    def _fit_status(self, ph):
        """Short windows: drop the Status box rather than squeezing it to a sliver (launch
        output then goes to the job log below)."""
        try:
            self.panel.update_idletasks()
            req = int(self.panel.winfo_reqheight())
            box = int(self.out.winfo_reqheight()) + 4
            full = req if self._status_shown else req + box
            show = ph >= full
            if show != self._status_shown:
                self._status_shown = show
                for wdg in (self.status_lbl, self.out):
                    wdg.grid() if show else wdg.grid_remove()
        except (tk.TclError, TypeError, ValueError):
            pass

    def _emit(self, lines):
        self.out.append(lines)
        if not self._status_shown and lines:
            self.app.log.append(lines)

    # ---- data
    def refresh(self):
        st = self.c.st
        # Only fully-downloaded installs are launchable; an interrupted download is surfaced in
        # the Game library tab (with Resume), not offered here as if it were ready to play.
        inst = [e for e in self.c.installed() if e.get("complete", True)]
        vals = [e["version"] for e in inst]
        self.ver_cb.configure(values=vals)
        self.ver_hint.show(not vals)
        cur = self.version.get()
        if cur not in vals:
            last = st["last"].get("version")
            self.version.set(last if last in vals else (vals[0] if vals else ""))
        self.on_version(keep_dispatch=True)
        self.schedule_render()                 # hints may have changed the panel's height

    def _profile_rows(self):
        ver = self.version.get()
        rows = []
        for pid, rec in sorted(self.c.patch_sources().items()):
            key = (pid, ver, rec.get("commit"), rec.get("status"))
            if key not in self._compat_cache:
                p = [x for x in self.c.patches_for(ver) if x["id"] == pid] if ver else []
                self._compat_cache[key] = (p[0]["ok"], p[0]["why"]) if p else (None, [])
            ok, why = self._compat_cache[key]
            rows.append((pid, rec, ok, why))
        return rows

    def on_version(self, keep_dispatch=False):
        rows = self._profile_rows()
        self._ids = [pid for pid, _, _, _ in rows]
        labels = []
        for pid, rec, ok, _ in rows:
            tag = "" if rec.get("status") == "installed" else " — not installed"
            tag += "" if ok is None else ("" if ok else " — incompatible")
            labels.append(f"{rec.get('name') or pid} [{pid}]{tag}")
        self.prof_cb.configure(values=labels)
        self.prof_hint.show(not labels)
        sel = self.selected_profile()
        if sel not in self._ids:
            last = self.c.st["last"].get("patch")
            good = [pid for pid, rec, ok, _ in rows if ok and rec.get("status") == "installed"]
            want = last if last in self._ids else (good or self._ids or [None])[0]
            self.profile.set(labels[self._ids.index(want)] if want else "")
        self.on_profile(keep_dispatch)

    def selected_profile(self):
        v = self.profile.get()
        for pid in self._ids:
            if f"[{pid}]" in v:
                return pid
        return None

    def on_profile(self, keep_dispatch=False):
        pid = self.selected_profile()
        entries = self.c.dispatch_entries(pid)
        self.disp_cb.configure(values=entries)
        cur = self.dispatch.get()
        if not keep_dispatch or not cur:
            last = self.c.st["last"].get("dispatch")
            self.dispatch.set(last if (keep_dispatch and last) else entries[0])
        txt = ""
        for p, rec, ok, why in self._profile_rows():
            if p == pid:
                if rec.get("status") != "installed":
                    txt = "Not installed yet — Patches tab: Install patch."
                elif ok is False:
                    txt = "Incompatible: " + "; ".join(why)
                elif ok:
                    txt = "Compatible" + ("" if not why else " (" + "; ".join(why) + ")")
        self.compat_text.set(txt)
        self.on_dispatch()

    def on_dispatch(self):
        """Explain what Launch will do with the chosen address."""
        from ..cfg import dispatch_is_listen, parse_dispatch
        listen = self.c.st["listen"]
        try:
            d = parse_dispatch(self.dispatch.get().strip(), "dispatch")
        except LauncherError:
            self.disp_text.set("http(s)://host:port of the server to play on.")
            return
        if not dispatch_is_listen(d, listen):
            self.disp_text.set(f"Remote server: the patched client talks to {listen}, a local "
                               f"forwarder relays to {d['url']}. No local server needed.")
            return
        rows = {sid: (rec, run) for sid, rec, run in self.c.server_rows()}
        if not rows:
            self.disp_text.set(f"Local default address ({listen}): the game connects to whatever "
                               f"server runs there (no local server configured).")
            return
        from ..localservers import pick_server
        sid = pick_server(self.c.st, self.selected_profile())
        rec, run = rows.get(sid, ({}, False))
        name = rec.get("name") or sid
        self.disp_text.set(f"Local default address ({listen}): local server '{name}' is "
                           + ("running." if run else "stopped — Launch offers to start it first "
                                                    "(or connect anyway)."))

    # ---- actions
    def add_dispatch(self):
        try:
            url = self.c.add_dispatch(self.dispatch.get())
        except LauncherError as e:
            self.app.error("Dispatch", str(e))
            return
        self.dispatch.set(url)
        self.on_profile(keep_dispatch=True)

    def remove_dispatch(self):
        self.c.remove_dispatch(self.dispatch.get().strip())
        self.dispatch.set("")
        self.on_profile()

    def launch(self):
        ver, pid, d = self.version.get(), self.selected_profile(), self.dispatch.get().strip()
        if not ver or not pid:
            self.app.error("Launch", "Pick an installed game version and a patch.")
            return
        self.app.start_job("launch checks", self.c.launch_preflight, ver, pid, d,
                           on_done=lambda j: j.ok and self._spawn(ver, pid, d))

    def _spawn(self, ver, pid, d):
        lf = self.c.launch_log()
        start = os.path.getsize(lf) if os.path.exists(lf) else 0
        try:
            p = self.c.launch(ver, pid, d)
        except LauncherError as e:
            self.app.error("Launch", str(e))
            return
        from ..controller import LogTail
        self.tail = LogTail(lf, hide_packets=False)
        self.tail.offset = start
        self.launched = p
        self.out.clear()
        self._emit(f"started launcher process {p.pid} (log {self.c.launch_log()})")
        self.app.status.set(f"launching {ver} with patch {pid} ...")

    def tick(self):
        if self.tail is not None:
            self._emit(self.tail.read_new())
            if self.launched is not None and self.launched.poll() is not None:
                self._emit(self.tail.read_new())
                self._emit(f"launcher process exited (code {self.launched.returncode})")
                self.launched = None
                self.tail = None
