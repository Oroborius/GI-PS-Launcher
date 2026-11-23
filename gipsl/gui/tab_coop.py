"""Co-op tab: passcode tunnel for playing with a friend over the internet, no port-forwarding.

Because home routers drop unsolicited inbound UDP, the tunnel uses a BIDIRECTIONAL punch (see
gipsl.tunnel / [[coop-tunnel-design]]): a two-way code exchange.
  Host:  Start hosting -> share your HOST code. Each friend sends you a JOIN code back; paste it in
         "Add a friend" so your launcher punches toward them.
  Join:  paste the host's code -> Join. Your launcher shows a JOIN code; send it to the host. Once
         both sides are punching, you connect and the Play tab's Server address is pointed at the
         tunnel, so Launch drops you into the host's world.

Both sides only run the two launchers. Works on cone NAT (most home routers); a symmetric/CGNAT peer
can't hole-punch (the tunnel reports that). The asyncio loop runs in a background thread
(gipsl.cotunnel.TunnelService); host()/join()/add_joiner() are driven off the Tk thread via start_job.
"""
import tkinter as tk
from tkinter import ttk

from .widgets import mono_font

# The joiner's tunnel listens on the SAME local ports the client uses (dispatch 8088, game UDP 22101),
# so it's a drop-in replacement for the launcher's dispatch forwarder. A pure joiner runs no local
# server, so these ports are free; Leave frees them for normal play.
LOCAL_DISPATCH = 8088
LOCAL_GAME = 22101


class CoopTab:
    def __init__(self, app, nb):
        self.app, self.c = app, app.c
        self.svc = None
        self._res = None
        self._err = None
        self._polling = False
        self.frame = ttk.Frame(nb, style="Bg.TFrame", padding=16)
        f = ttk.Frame(self.frame, style="Panel.TFrame", padding=14)
        f.grid(row=0, column=0, sticky="nw")
        self.frame.body = f
        f.columnconfigure(0, weight=1)

        ttk.Label(f, text="Co-op over the internet", font=("TkDefaultFont", 12, "bold")).grid(
            row=0, column=0, sticky="w")
        ttk.Label(f, style="Hint.TLabel", wraplength=560, justify="left",
                  text="Play with friends with no port-forwarding — both of you just run the launcher. "
                       "You trade a short code each way (home routers need both sides to reach out), "
                       "then you're connected.").grid(row=1, column=0, sticky="w", pady=(2, 12))

        # ---- Host
        host = ttk.LabelFrame(f, text="Host  (you run the server; friends join you)", padding=10)
        host.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        host.columnconfigure(0, weight=1)
        self.host_btn = ttk.Button(host, text="Start hosting", command=self.start_host)
        self.host_btn.grid(row=0, column=0, sticky="w")
        self.stop_host_btn = ttk.Button(host, text="Stop", command=self.stop_tunnel, state="disabled")
        self.stop_host_btn.grid(row=0, column=1, padx=6)

        ttk.Label(host, text="1. Share this code with your friends:", style="Hint.TLabel").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(10, 0))
        crow = ttk.Frame(host)
        crow.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(2, 0))
        crow.columnconfigure(0, weight=1)
        code_font = mono_font(f, 11)
        self.code_var = tk.StringVar(value="")
        self.code_entry = ttk.Entry(crow, textvariable=self.code_var, state="readonly",
                                    font=code_font)
        self.code_entry.grid(row=0, column=0, sticky="ew")
        self.copy_btn = ttk.Button(crow, text="Copy", command=self.copy_code, state="disabled")
        self.copy_btn.grid(row=0, column=1, padx=6)

        ttk.Label(host, text="2. Paste each friend's code back (they'll send you one):",
                  style="Hint.TLabel").grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 0))
        arow = ttk.Frame(host)
        arow.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(2, 0))
        arow.columnconfigure(0, weight=1)
        self.friend_var = tk.StringVar(value="")
        self.friend_entry = ttk.Entry(arow, textvariable=self.friend_var, font=code_font,
                                      state="disabled")
        self.friend_entry.grid(row=0, column=0, sticky="ew")
        self.add_btn = ttk.Button(arow, text="Add friend", command=self.add_friend, state="disabled")
        self.add_btn.grid(row=0, column=1, padx=6)
        self.host_status = tk.StringVar(value="Make sure your local server is running first.")
        ttk.Label(host, textvariable=self.host_status, style="Hint.TLabel",
                  wraplength=560, justify="left").grid(row=5, column=0, columnspan=2,
                                                       sticky="w", pady=(6, 0))

        # ---- Join
        join = ttk.LabelFrame(f, text="Join  (connect to a friend's world)", padding=10)
        join.grid(row=3, column=0, sticky="ew")
        join.columnconfigure(0, weight=1)
        ttk.Label(join, text="1. Paste your friend's host code:", style="Hint.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w")
        jrow = ttk.Frame(join)
        jrow.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(2, 0))
        jrow.columnconfigure(0, weight=1)
        self.join_var = tk.StringVar(value="")
        self.join_entry = ttk.Entry(jrow, textvariable=self.join_var, font=code_font)
        self.join_entry.grid(row=0, column=0, sticky="ew")
        self.join_btn = ttk.Button(jrow, text="Join", command=self.start_join)
        self.join_btn.grid(row=0, column=1, padx=6)

        ttk.Label(join, text="2. Send THIS code back to the host:", style="Hint.TLabel").grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(10, 0))
        brow = ttk.Frame(join)
        brow.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(2, 0))
        brow.columnconfigure(0, weight=1)
        self.myjoin_var = tk.StringVar(value="")
        self.myjoin_entry = ttk.Entry(brow, textvariable=self.myjoin_var, state="readonly",
                                      font=code_font)
        self.myjoin_entry.grid(row=0, column=0, sticky="ew")
        self.copy_join_btn = ttk.Button(brow, text="Copy", command=self.copy_join, state="disabled")
        self.copy_join_btn.grid(row=0, column=1, padx=6)

        self.leave_btn = ttk.Button(join, text="Leave", command=self.stop_tunnel, state="disabled")
        self.leave_btn.grid(row=4, column=0, sticky="w", pady=(8, 0))
        self.join_status = tk.StringVar(value="")
        ttk.Label(join, textvariable=self.join_status, style="Hint.TLabel",
                  wraplength=560, justify="left").grid(row=5, column=0, columnspan=2,
                                                       sticky="w", pady=(6, 0))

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
            except Exception as e:                       # noqa: BLE001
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
        self.friend_entry.configure(state="normal")
        self.add_btn.configure(state="normal")
        self.join_btn.configure(state="disabled")
        self.host_status.set("Hosting. Send your friends the code above; each one sends you a code "
                             "back — paste it in step 2. Keep your local server and this launcher open.")

    def add_friend(self):
        code = self.friend_var.get().strip()
        if not code:
            self.host_status.set("Paste the friend's code (the one THEY got after joining) first.")
            return
        self.add_btn.configure(state="disabled")
        self._res = self._err = None

        def work(_j=None):
            try:
                self._service().add_joiner(code)
                self._res = "ok"
            except Exception as e:                       # noqa: BLE001
                self._err = str(e)

        self.app.start_job("add friend", work, locks=("coop-tunnel-add",), on_done=self._add_done)

    def _add_done(self, _j):
        self.add_btn.configure(state="normal")
        if self._err:
            self.host_status.set("Couldn't add that friend: " + self._err)
            return
        self.friend_var.set("")
        self.host_status.set("Added — connecting to that friend. They should see 'Connected' on their "
                             "side shortly, then they Launch. Add another friend's code any time.")

    def copy_code(self):
        self._to_clipboard(self.code_var.get(), self.host_status, "Host code copied.")

    # ---- join
    def start_join(self):
        code = self.join_var.get().strip()
        if not code:
            self.join_status.set("Paste a code first.")
            return
        self.join_btn.configure(state="disabled")
        self.join_status.set("Setting up (discovering your address)...")
        self._res = self._err = None

        def work(_j=None):
            try:
                self._res = self._service().join(code, LOCAL_DISPATCH, LOCAL_GAME)
            except Exception as e:                       # noqa: BLE001
                self._err = str(e)

        self.app.start_job("join co-op", work, locks=("coop-tunnel",), on_done=self._join_done)

    def _join_done(self, _j):
        if self._err:
            e = self._err.lower()
            if "address already in use" in e or "errno 98" in e or "in use" in e:
                self.join_status.set(
                    "Those ports are busy — your local server is probably running. Stop it first "
                    "(Local server tab → Stop), then Join again. You join the host's world, so "
                    "you don't run your own server while joined.")
            elif "join code" in e or "host code" in e:
                self.join_status.set("That doesn't look like a host's code. Paste the code your "
                                     "friend shared from their Host section.")
            else:
                self.join_status.set("Couldn't start: " + self._err)
            self.join_btn.configure(state="normal")
            return
        self.myjoin_var.set(self._res or "")
        self.copy_join_btn.configure(state="normal")
        self.leave_btn.configure(state="normal")
        self.host_btn.configure(state="disabled")
        self.join_status.set("Send the code in step 2 to the host (same way they sent you theirs). "
                             "Waiting for the host to add you and connect...")
        self._polling = True
        self._poll_connected()

    def _poll_connected(self):
        if not self._polling or self.svc is None:
            return
        if self.svc.is_connected():
            self._polling = False
            play = self.app.tabs.get("play")
            addr = f"http://127.0.0.1:{LOCAL_DISPATCH}"
            if play is not None and hasattr(play, "dispatch"):
                play.dispatch.set(addr)
            self.join_status.set(f"Connected! ✓  Server address set to {addr} on the Play tab — "
                                 f"go there and press Launch to enter your friend's world.")
            return
        self.app.root.after(500, self._poll_connected)

    def copy_join(self):
        self._to_clipboard(self.myjoin_var.get(), self.join_status, "Your code copied — send it to the host.")

    # ---- shared
    def _to_clipboard(self, text, status_var, msg):
        try:
            self.app.root.clipboard_clear()
            self.app.root.clipboard_append(text)
            status_var.set(msg)
        except tk.TclError:
            pass

    def stop_tunnel(self):
        self._polling = False
        if self.svc is not None:
            self.svc.stop()
        self.code_var.set("")
        self.myjoin_var.set("")
        self.friend_var.set("")
        self.copy_btn.configure(state="disabled")
        self.copy_join_btn.configure(state="disabled")
        self.stop_host_btn.configure(state="disabled")
        self.leave_btn.configure(state="disabled")
        self.friend_entry.configure(state="disabled")
        self.add_btn.configure(state="disabled")
        self.host_btn.configure(state="normal")
        self.join_btn.configure(state="normal")
        self.host_status.set("Stopped.")
        self.join_status.set("")
