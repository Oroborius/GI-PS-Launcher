"""Co-op tab: passcode tunnel for playing with a friend over the internet, no port-forwarding.

Host: Start hosting -> a shareable CODE (hole-punched via public STUN; see gipsl.cotunnel). Share it.
Join: paste a friend's code -> local listeners come up and the Play tab's Server address is pointed at
them, so Launch connects you into the host's world through the tunnel.

Both sides only run the two launchers. Works on cone NAT (most home routers); a symmetric/CGNAT peer
can't hole-punch (the tunnel reports that). The tunnel's asyncio loop runs in a background thread
(gipsl.cotunnel.TunnelService); host()/join() are driven off the Tk thread via start_job.
"""
import tkinter as tk
from tkinter import ttk

# The joiner's tunnel is a drop-in replacement for the launcher's dispatch forwarder: it listens on
# the SAME local ports the launcher/client use (dispatch 8088, game UDP 22101), so the client's traffic
# flows straight through it to the host. The host advertises both endpoints on 127.0.0.1 (server config
# accessAddress), so no dispatch-response rewrite is needed. (A pure joiner runs no local server, so
# these ports are free; Leave frees them for normal play.)
LOCAL_DISPATCH = 8088      # joiner-side local dispatch listener (replaces the forwarder)
LOCAL_GAME = 22101         # joiner-side local game UDP listener (matches the advertised gateserver)


class CoopTab:
    def __init__(self, app, nb):
        self.app, self.c = app, app.c
        self.svc = None            # cotunnel.TunnelService (created on first use)
        self._res = None           # worker -> UI handoff
        self._err = None
        self.frame = ttk.Frame(nb, style="Bg.TFrame", padding=16)
        f = ttk.Frame(self.frame, style="Panel.TFrame", padding=14)
        f.grid(row=0, column=0, sticky="nw")
        self.frame.body = f
        f.columnconfigure(0, weight=1)

        ttk.Label(f, text="Co-op over the internet", font=("TkDefaultFont", 12, "bold")).grid(
            row=0, column=0, sticky="w")
        ttk.Label(f, style="Hint.TLabel", wraplength=520, justify="left",
                  text="Play with friends with no port-forwarding — both of you just run the launcher. "
                       "One person hosts (shares a code); the others join with it.").grid(
            row=1, column=0, sticky="w", pady=(2, 12))

        # ---- Host
        host = ttk.LabelFrame(f, text="Host  (you run the server; friends join you)", padding=10)
        host.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        host.columnconfigure(0, weight=1)
        self.host_btn = ttk.Button(host, text="Start hosting", command=self.start_host)
        self.host_btn.grid(row=0, column=0, sticky="w")
        self.stop_host_btn = ttk.Button(host, text="Stop", command=self.stop_tunnel, state="disabled")
        self.stop_host_btn.grid(row=0, column=1, padx=6)
        ttk.Label(host, text="Share this code:", style="Hint.TLabel").grid(
            row=1, column=0, sticky="w", pady=(10, 0))
        crow = ttk.Frame(host)
        crow.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(2, 0))
        crow.columnconfigure(0, weight=1)
        self.code_var = tk.StringVar(value="")
        self.code_entry = ttk.Entry(crow, textvariable=self.code_var, state="readonly",
                                    font=("TkFixedFont", 11))
        self.code_entry.grid(row=0, column=0, sticky="ew")
        self.copy_btn = ttk.Button(crow, text="Copy", command=self.copy_code, state="disabled")
        self.copy_btn.grid(row=0, column=1, padx=6)
        self.host_status = tk.StringVar(value="Make sure your local server is running first.")
        ttk.Label(host, textvariable=self.host_status, style="Hint.TLabel",
                  wraplength=520, justify="left").grid(row=3, column=0, columnspan=2,
                                                       sticky="w", pady=(6, 0))

        # ---- Join
        join = ttk.LabelFrame(f, text="Join  (connect to a friend's world)", padding=10)
        join.grid(row=3, column=0, sticky="ew")
        join.columnconfigure(0, weight=1)
        ttk.Label(join, text="Paste your friend's code:", style="Hint.TLabel").grid(
            row=0, column=0, sticky="w")
        jrow = ttk.Frame(join)
        jrow.grid(row=1, column=0, sticky="ew", pady=(2, 0))
        jrow.columnconfigure(0, weight=1)
        self.join_var = tk.StringVar(value="")
        self.join_entry = ttk.Entry(jrow, textvariable=self.join_var, font=("TkFixedFont", 11))
        self.join_entry.grid(row=0, column=0, sticky="ew")
        self.join_btn = ttk.Button(jrow, text="Join", command=self.start_join)
        self.join_btn.grid(row=0, column=1, padx=6)
        self.leave_btn = ttk.Button(join, text="Leave", command=self.stop_tunnel, state="disabled")
        self.leave_btn.grid(row=2, column=0, sticky="w", pady=(6, 0))
        self.join_status = tk.StringVar(value="")
        ttk.Label(join, textvariable=self.join_status, style="Hint.TLabel",
                  wraplength=520, justify="left").grid(row=3, column=0, sticky="w", pady=(6, 0))

    # ---- lifecycle
    def _service(self):
        if self.svc is None:
            from ..cotunnel import TunnelService
            self.svc = TunnelService()
        return self.svc

    def refresh(self):
        pass

    # ---- host
    def start_host(self):
        self.host_btn.configure(state="disabled")
        self.host_status.set("Setting up (discovering your address via STUN)...")
        self._res = self._err = None

        def work(_j=None):
            try:
                self._res = self._service().host()
            except Exception as e:                       # noqa: BLE001 - surfaced to the user
                self._err = str(e)

        self.app.start_job("host co-op", work, locks=("coop-tunnel",), on_done=self._host_done)

    def _host_done(self, _j):
        if self._err:
            self.host_status.set("Couldn't start hosting: " + self._err)
            self.host_btn.configure(state="normal")
            return
        self.code_var.set(self._res or "")
        self.copy_btn.configure(state="normal")
        self.stop_host_btn.configure(state="normal")
        self.join_btn.configure(state="disabled")
        self.host_status.set("Hosting. Give the code to your friends; keep the launcher open. "
                             "(They join, then Launch — you keep your server running.)")

    def copy_code(self):
        try:
            self.app.root.clipboard_clear()
            self.app.root.clipboard_append(self.code_var.get())
            self.host_status.set("Code copied to clipboard.")
        except tk.TclError:
            pass

    # ---- join
    def start_join(self):
        code = self.join_var.get().strip()
        if not code:
            self.join_status.set("Paste a code first.")
            return
        self.join_btn.configure(state="disabled")
        self.join_status.set("Connecting to the host (hole-punching)...")
        self._res = self._err = None

        def work(_j=None):
            try:
                self._service().join(code, LOCAL_DISPATCH, LOCAL_GAME)
                self._res = "ok"
            except Exception as e:                       # noqa: BLE001
                self._err = str(e)

        self.app.start_job("join co-op", work, locks=("coop-tunnel",), on_done=self._join_done)

    def _join_done(self, _j):
        if self._err:
            e = self._err.lower()
            if "address already in use" in e or "errno 98" in e or "in use" in e:
                # The tunnel needs the local dispatch/game ports; a running local server holds them.
                self.join_status.set(
                    "Those ports are busy — your local server is probably running. Stop it first "
                    "(Local server tab → Stop), then Join again. You join the host's world, so "
                    "you don't run your own server while joined.")
            else:
                self.join_status.set("Couldn't connect: " + self._err +
                                     "  (host offline, wrong code, or a strict/mobile NAT.)")
            self.join_btn.configure(state="normal")
            return
        # point the Play tab's Server address at the local tunnel listener, then nudge to Launch
        play = self.app.tabs.get("play")
        addr = f"http://127.0.0.1:{LOCAL_DISPATCH}"
        if play is not None and hasattr(play, "dispatch"):
            play.dispatch.set(addr)
        self.leave_btn.configure(state="normal")
        self.host_btn.configure(state="disabled")
        self.join_status.set(f"Connected. Server address set to {addr} on the Play tab — go there and "
                             f"press Launch to enter your friend's world.")

    def stop_tunnel(self):
        if self.svc is not None:
            self.svc.stop()
        self.code_var.set("")
        self.copy_btn.configure(state="disabled")
        self.stop_host_btn.configure(state="disabled")
        self.leave_btn.configure(state="disabled")
        self.host_btn.configure(state="normal")
        self.join_btn.configure(state="normal")
        self.host_status.set("Stopped.")
        self.join_status.set("")
