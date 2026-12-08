"""GUI layer tests without a display: controller.py for real, the tk views against fake
tkinter modules (MagicMock widgets + real-valued Variables). Run: python3 -I tests/test_gui_smoke.py"""
import json, os, shutil, sys, tempfile, threading, time, types
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
T = tempfile.mkdtemp(prefix="gipsl-gui-")
os.environ["GIPSL_RUNTIME_SEARCH_HOME"] = os.path.join(T, "home")   # never the real ~
os.environ["GIPSL_CONFIG_DIR"] = os.path.join(T, "cfg")
os.environ["GIPSL_DATA_DIR"] = os.path.join(T, "data")
os.environ["GIPSL_NO_GM_SEED"] = "1"

from gipsl import common
from gipsl.common import LauncherError, die, log
from gipsl.settings import Settings
from gipsl.controller import Controller, Job, LogTail

ok = fail = 0


def check(name, cond):
    global ok, fail
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    ok, fail = ok + bool(cond), fail + (not cond)


def drain(job, timeout=10):
    job.wait(timeout)
    return job.poll()


# ================================================================= Job runner
j = Job("ok", lambda x: (log("hello"), common.progress(5, 10, "half"), x * 2)[-1], 21).start()
ev = drain(j)
check("job success: result + ok", j.ok is True and j.result == 42)
check("job log + progress + done events", ("log", "hello") in ev and ("progress", 5, 10, "half") in ev
      and ev[-1][0] == "done" and ev[-1][1] is True)
j = Job("bad", lambda: die("broken thing")).start()
ev = drain(j)
check("job LauncherError -> failure with message", j.ok is False and ev[-1][1] is False
      and "broken thing" in ev[-1][2])
j = Job("exit", lambda: sys.exit(3)).start()
ev = drain(j)
check("job SystemExit(3) -> failure", j.ok is False and "exit 3" in ev[-1][2])
j = Job("boom", lambda: 1 / 0).start()
ev = drain(j)
check("job unexpected exception reported, not swallowed", j.ok is False and "ZeroDivisionError" in ev[-1][2])
check("ctx cleared on the main thread", common.ctx() is None)


def wants_confirm():
    return "yes" if common.confirm("Run these build steps?", False, "step 1\nstep 2") else "no"


for answer in (True, False):
    j = Job("confirm", wants_confirm).start()
    req = None
    end = time.time() + 5
    while req is None and time.time() < end:
        for e in j.poll():
            if e[0] == "confirm":
                req = e[1]
        time.sleep(0.02)
    check(f"confirm request reaches the GUI with details verbatim ({answer})",
          req is not None and req.details == "step 1\nstep 2" and req.title.startswith("Run these"))
    Job.answer(req, answer)
    drain(j)
    check(f"confirm answer {answer} returned to the worker", j.result == ("yes" if answer else "no"))


def slow():
    for _ in range(200):
        common.check_cancel()
        time.sleep(0.02)
    return "finished"


j = Job("slow", slow).start()
time.sleep(0.1)
j.cancel()
ev = drain(j)
check("cancel stops a job (check_cancel)", j.ok is False and "cancelled" in ev[-1][2])
j = Job("confirm-cancel", wants_confirm).start()
time.sleep(0.1)
j.cancel()
drain(j)
check("cancel while waiting for a confirm answers No", j.result == "no")
# a cancelled job kills its child process
j = Job("child", lambda: common.stream_run([sys.executable, "-c", "import time; time.sleep(30)"])).start()
time.sleep(0.5)
t0 = time.time()
j.cancel()
drain(j, 20)
check("cancel kills the job's child process", j.ok is False and time.time() - t0 < 15)

# ================================================================= LogTail
lf = os.path.join(T, "server.log")
ansi_info = "04:00:41 <\x1b[34mINFO\x1b[0;39m:\x1b[1;30m?\x1b[0;39m> [Gacha] Sending 126 banner(s) to client."
plain_info = "04:00:41 <INFO:?> [Gacha] Sending 126 banner(s) to client."
with open(lf, "w") as fh:
    fh.write(ansi_info + "\n[INFO] \x1b[32mSEND\x1b[0m: PingRsp\n[INFO] RECV: PingReq\nready\n\x1b[38;")
tail = LogTail(lf, hide_packets=True, ansi=True)


def plain(lines):
    return ["".join(run[0] for run in line) for line in lines]


lines = tail.read_new()
check("tail decodes ANSI colors and filters colorized SEND:/RECV:", plain(lines) == [plain_info, "ready"])
check("ANSI foreground, bold and resets are preserved as styles",
      lines[0][1][1:] == ("#7aafff", None, False) and lines[0][3][1:] == ("#778291", None, True)
      and lines[0][-1][1:] == (None, None, False))
check("partial line held back", tail.read_new() == [])
with open(lf, "a") as fh:
    fh.write("5;36mpartial line\r\n\x1b]8;;https://example.org\x1b\\more\x1b]8;;\x1b\\\n")
lines = tail.read_new()
check("split 256-color escape and OSC hyperlink keep text and multiline color",
      lines == [[("partial line", "#00af87", None, False)], [("more", "#00af87", None, False)]])
tail.hide_packets = False
check("toggle shows decoded packet lines from history", plain(tail.lines()) == [
    plain_info, "[INFO] SEND: PingRsp", "[INFO] RECV: PingReq", "ready", "partial line", "more"])
with open(lf) as fh:
    check("tail leaves the log file untouched", fh.readline() == ansi_info + "\n")
tail.hide_packets = True
os.replace(lf, lf + ".1")                       # rotation (new inode)
with open(lf, "w") as fh:
    fh.write("after rotation\n")
check("rotation resets ANSI style", tail.read_new() == [[("after rotation", None, None, False)]])
with open(lf, "w") as fh:                       # truncation, same inode
    fh.write("\x1b[2Kx\n")
check("truncation detected and cursor commands ignored", plain(tail.read_new()) == ["x"])
with open(lf, "a") as fh:
    fh.write("\x1b[38;2;1;2;3;48:2::4:5:6mRGB\x1b[39;49m default\n")
check("truecolor foreground, background and independent resets decoded",
      tail.read_new() == [[("RGB", "#010203", "#040506", False), (" default", None, None, False)]])
check("missing file -> no lines", LogTail(os.path.join(T, "nope.log")).read_new() == [])

# ================================================================= Controller data helpers
st = Settings()
c = Controller(st)
os.makedirs(os.path.dirname(c.official_cache_file()), exist_ok=True)
with open(c.official_cache_file(), "w") as fh:
    json.dump({"ts": time.time() - 3600, "versions": ["6.9.0", "7.0.0", "7.1.0"], "source": "HoYo CDN"}, fh)
st.add_mirror("http://127.0.0.1:9/m/", "home")
st.set_mirror_versions("http://127.0.0.1:9/m/", [
    {"version": "7.0.0", "url": "http://127.0.0.1:9/m/7.0.0/", "languages": ["English"], "total_size": 5}])
ents = c.version_entries()
labels = [e["label"] for e in ents]
check("version entries labelled by source, official newest first",
      labels == ["7.1.0  (official)", "7.0.0  (official)", "6.9.0  (official)", "7.0.0  (mirror home)"])
check("mirror entry carries its version-folder URL + languages",
      ents[-1]["url"] == "http://127.0.0.1:9/m/7.0.0/" and ents[-1]["languages"] == ["English"])
check("cached official list read without network", c.cached_official_versions()[0] == ["6.9.0", "7.0.0", "7.1.0"])

check("default dispatch entry without patch sources", c.dispatch_entries() == ["http://127.0.0.1:8088"])
check("add_dispatch normalizes host:port", c.add_dispatch("example.org:8443") == "http://example.org:8443")
c.add_dispatch("https://game.example.org:443/")
try:
    c.add_dispatch("not a url")
    bad = False
except LauncherError:
    bad = True
check("add_dispatch rejects garbage", bad)
st.put_patch("p1", {"id": "p1", "name": "P1", "url": "https://x/y", "ref": None, "commit": "a" * 40,
                    "status": "installed", "client_versions": ["7.0.0"], "cfg_schema": 1,
                    "fingerprints": {}, "dispatch_default": "http://127.0.0.1:8088",
                    "has_server": True, "server_id": None, "patchset": {}})
check("patch source's dispatch_default first, then saved entries",
      c.dispatch_entries("p1") == ["http://127.0.0.1:8088", "http://example.org:8443",
                                   "https://game.example.org:443"])
st2 = Settings()
check("dispatch entries persisted", st2["dispatch_entries"] == ["http://example.org:8443",
                                                                 "https://game.example.org:443"])
c.remove_dispatch("http://example.org:8443")
check("remove_dispatch persisted", Settings()["dispatch_entries"] == ["https://game.example.org:443"])

# a fake installed game in the library
g = os.path.join(st.library, "7.0.0")
os.makedirs(os.path.join(g, "GenshinImpact_Data"))
open(os.path.join(g, "GenshinImpact.exe"), "wb").close()
with open(os.path.join(g, "config.ini"), "w") as fh:
    fh.write("[general]\ngame_version=7.0.0\n")
check("installed() sees the library version", [e["version"] for e in c.installed()] == ["7.0.0"])
pf = c.patches_for("7.0.0")
check("patches_for: schema-1 source compatible by version", pf and pf[0]["id"] == "p1" and pf[0]["ok"] is True)
st.put_patch("p2", dict(st.get_patch("p1"), id="p2", client_versions=["6.9.0"]))
pf = {p["id"]: p for p in c.patches_for("7.0.0")}
check("patches_for: version mismatch -> incompatible", pf["p2"]["ok"] is False)
check("server log tail path per local server", c.server_log_tail("s1").path.endswith(
    os.path.join("servers", "s1", "logs", "server.log")))
c.set_log_filter(False)
check("log filter setting persisted", Settings()["server_log_filter"] is False)
c.set_linux("/opt/runner", "")
c.set_tls(False, "/x/ca.pem")
s3 = Settings()
check("linux + tls settings persisted", s3["linux"]["runner"] == "/opt/runner" and s3["tls_verify"] is False
      and s3["tls_cafile"] == "/x/ca.pem")
try:
    c.add_extra_game(T)
    bad = False
except LauncherError:
    bad = True
check("extra game dir must hold GenshinImpact.exe", bad)
g2 = os.path.join(T, "elsewhere", "Genshin Impact Game")
os.makedirs(g2)
open(os.path.join(g2, "GenshinImpact.exe"), "wb").close()
c.add_extra_game(g2, "6.9.0")
check("existing install registered in place with its version",
      ("6.9.0", g2) in [(e["version"], e["path"]) for e in c.installed()] and c.extra_games() == [(g2, "6.9.0")])
c.remove_extra_game(g2)
check("existing install forgotten (files kept)", c.extra_games() == [] and os.path.isdir(g2))
check("server status of a never-started server", c.server_status("s1") == {"running": False, "pid": None})
try:
    c.send_command("s1", "help")
    bad = False
except LauncherError:
    bad = True
check("console send without a running server -> clear error", bad)

# existing local server (no repo URL) + dependencies
sdir = os.path.join(T, "my server")
os.makedirs(os.path.join(sdir, "resources"))
open(os.path.join(sdir, "LunaGC-7.0.jar"), "wb").close()
with open(os.path.join(sdir, "config.json"), "w") as fh:
    json.dump({"server": {"http": {"bindPort": 18999}},
               "databaseInfo": {"server": {"connectionUri": f"mongodb://127.0.0.1:{common.free_port()}"}}}, fh)
os.makedirs(os.path.join(T, "mongodb-data"))
open(os.path.join(T, "mongodb-data", "WiredTiger"), "w").close()
lp = c.server_add_existing(sdir, "Mine", java="21")
rec = st.get_server(lp)
check("server_add_existing: no repo, used in place, ready immediately",
      rec["dir"] == sdir and rec["kind"] == "existing" and rec["status"] == "ready"
      and [r[0] for r in c.server_rows()] == [lp])
check("needed_java from local servers", c.needed_java() == 21)
check("launch offer: local default + stopped local server -> offered (p1 not linked: the only server)",
      c.launch_offer("p1", "http://127.0.0.1:8088") == lp if not common.port_up("127.0.0.1:8088") else True)
check("launch offer: remote address -> never", c.launch_offer("p1", "https://example.org:443") is None)
rep = c.deps_report()
check("deps_report rows (name, ok, detail, hint)", rep and all(len(r) == 4 for r in rep))
j = Job("deps", c.deps_install).start()
end = time.time() + 120
asked = 0
while j.running and time.time() < end:
    for e in j.poll():
        if e[0] == "confirm":
            asked += 1
            Job.answer(e[1], False)          # decline every install offer
    time.sleep(0.05)
print(f"  (deps offers declined: {asked}; missing here: "
      f"{[r[0] for r in c.deps_report() if not r[1]]})")
check("deps_install job finishes (offers only what is missing)", not j.running)


def two_confirms():
    a = common.confirm("first?", False, "cmd one")
    b = common.confirm("second?", False, "cmd two")
    return (a, b)


j = Job("two", two_confirms).start()
seen = []
end = time.time() + 5
while j.running and time.time() < end:
    for e in j.poll():
        if e[0] == "confirm":
            seen.append(e[1].details)
            Job.answer(e[1], e[1].details == "cmd two")
    time.sleep(0.02)
check("sequential confirms in one job, each answered", seen == ["cmd one", "cmd two"]
      and j.result == (False, True))

# console send round trip through the real ConsoleServer
from gipsl.server import ConsoleServer
got = []
cs = ConsoleServer(c.server_logs(lp) if os.makedirs(c.server_logs(lp), exist_ok=True) is None else "",
                   lambda cmd: got.append(cmd) or True)
try:
    check("console send via controller", c.send_command(lp, "  list uid  ") == "ok" and got == ["list uid"])
finally:
    cs.close()

# ================================================================= tk views on fake modules
class Var:
    def __init__(self, master=None, value=None, name=None):
        self._v = value

    def get(self):
        return self._v

    def set(self, v):
        self._v = v


class StringVar(Var):
    def __init__(self, master=None, value="", name=None):
        super().__init__(master, value, name)


class BooleanVar(Var):
    def __init__(self, master=None, value=False, name=None):
        super().__init__(master, value, name)


def widget(*a, **k):
    w = mock.MagicMock()
    w.get_children.return_value = ()
    w.selection.return_value = ()
    w.curselection.return_value = ()
    w.yview.return_value = (0.0, 1.0)
    w.insert.side_effect = lambda *a, **k: k.get("iid") or f"I{id(a)}"
    return w


class Base:                                # LogPane subclasses ttk.Frame
    def __init__(self, *a, **k):
        pass

    def __getattr__(self, n):
        return mock.MagicMock()


tkm = types.ModuleType("tkinter")
for n in ("Tk", "Toplevel", "Text", "Listbox", "Canvas", "Menu"):
    setattr(tkm, n, widget)
tkm.StringVar, tkm.BooleanVar, tkm.IntVar = StringVar, BooleanVar, Var
tkm.TclError = type("TclError", (Exception,), {})
tkm.END = "end"
ttkm = types.ModuleType("tkinter.ttk")
for n in ("Button", "Entry", "Combobox", "Checkbutton", "Treeview", "Scrollbar",
          "Progressbar", "Notebook", "PanedWindow", "LabelFrame", "Style"):
    setattr(ttkm, n, widget)
ttkm.Frame = type("Frame", (Base,), {})
ttkm.Label = type("Label", (Base,), {})         # subclassed by WrapLabel
fontm = types.ModuleType("tkinter.font")
fontm.nametofont = widget
fontm.Font = widget
answers = {"yes": True}
mb = types.ModuleType("tkinter.messagebox")
mb.showerror = mock.MagicMock()
mb.showinfo = mock.MagicMock()
mb.askyesno = lambda *a, **k: answers["yes"]
fd = types.ModuleType("tkinter.filedialog")
fd.askdirectory = lambda *a, **k: ""
fd.askopenfilename = lambda *a, **k: ""
fd.asksaveasfilename = lambda *a, **k: ""
sd = types.ModuleType("tkinter.simpledialog")
sd.askstring = lambda *a, **k: None
tkm.ttk, tkm.messagebox, tkm.filedialog, tkm.simpledialog, tkm.font = ttkm, mb, fd, sd, fontm
sys.modules.update({"tkinter": tkm, "tkinter.ttk": ttkm, "tkinter.messagebox": mb,
                    "tkinter.filedialog": fd, "tkinter.simpledialog": sd, "tkinter.font": fontm})

from gipsl.gui import app as gapp, gui_available
root = widget()
root.winfo_screenwidth.return_value = 1920
root.winfo_screenheight.return_value = 1080
st.update(window={"geometry": "1100x760+5000+40", "log_height": 0})   # off-screen x: clamped
st.update(background={"mode": "none", "custom": ""})          # no network from this test
try:
    with mock.patch.object(tkm, "Text", wraps=widget) as text_factory:
        a = gapp.App(root, st)
    built = True
except Exception as e:
    import traceback; traceback.print_exc()
    built = False
check("App builds with all seven tabs",
      built and list(a.tabs) == ["play", "library", "patches", "local", "coop", "mods", "settings"])
if built:
    play, lib, srv, loc, sett = (a.tabs[k] for k in ("play", "library", "patches", "local", "settings"))
    console_options = next(call.kwargs for call in text_factory.call_args_list if call.args == (loc.log,))
    check("Local server: console uses the named fixed-width font and wraps words",
          console_options["font"] == "TkFixedFont" and console_options["wrap"] == "word")
    from gipsl.gui import widgets as _gw
    with mock.patch.object(_gw.sys, "platform", "win32"), \
         mock.patch.object(fontm, "families", create=True, return_value=("Segoe UI", "Consolas", "Cascadia Mono")):
        check("Windows monospace prefers Cascadia Mono", _gw.mono_font(root) == ("Cascadia Mono", 10)
              and _gw.mono_font(root, 11) == ("Cascadia Mono", 11))
    with mock.patch.object(_gw.sys, "platform", "win32"), \
         mock.patch.object(fontm, "families", create=True, return_value=("Segoe UI", "Consolas")):
        check("Windows monospace falls back to Consolas", _gw.mono_font(root) == ("Consolas", 10))
    with mock.patch.object(_gw.sys, "platform", "win32"), \
         mock.patch.object(fontm, "families", create=True, return_value=("Segoe UI",)):
        check("Windows monospace falls back to TkFixedFont when neither is present",
              _gw.mono_font(root) == "TkFixedFont")
    check("Update button inset from top and right edges",
          a.update_btn.place.call_args == mock.call(relx=1.0, x=-8, y=6, anchor="ne"))
    nb_cfg = [c.kwargs for c in a.style.configure.call_args_list if c.args == ("TNotebook",)]
    tab_map = [c.kwargs for c in a.style.map.call_args_list if c.args == ("TNotebook.Tab",)]
    check("Notebook aligns first tab with client box and keeps selected tab full-size + evenly bordered",
          nb_cfg and nb_cfg[-1].get("padding") == (8, 6, 8, 0) and nb_cfg[-1].get("tabmargins") == (0, 0, 0, 0)
          and tab_map and tab_map[-1].get("padding") == [("selected", (14, 6))]
          and tab_map[-1].get("lightcolor") == tab_map[-1].get("darkcolor")
          and ("selected", a.palette["accent"]) in tab_map[-1].get("bordercolor", ()))
    titles = [cl[1].get("text") for cl in a.nb.add.call_args_list]
    check("tab titles: Play, Game library, Patches, Local server, Co-op, Mods, Settings",
          titles == ["Play", "Game library", "Patches", "Local server", "Co-op", "Mods", "Settings"])
    mt = a.tabs["mods"]
    check("Mods tab: off by default; the checkbox saves the setting",
          Settings()["mods"] == {"enabled": False} and mt.enabled.get() is False
          and (mt.enabled.set(True), mt.toggle(), Settings()["mods"]["enabled"])[-1] is True)
    mt.enabled.set(False)
    mt.toggle()
    os.makedirs(os.path.join(st.data_dir, "mods", "gimi", "Mods", "DISABLED_Some Mod"), exist_ok=True)
    for _ in range(100):
        mt.refresh()
        time.sleep(0.05)
        mt.tick()
        if getattr(mt, "rows", None):
            break
        time.sleep(0.05)
    check("Mods tab: lists installed mods (disabled one included) without Tk-thread I/O errors",
          list(getattr(mt, "rows", {})) == ["DISABLED_Some Mod"] and not mt.rows["DISABLED_Some Mod"]["enabled"])
    with mock.patch("gipsl.mods.hash_index", return_value={}):
        job = mt.check_compat()
        end = time.time() + 10
        while job.running and time.time() < end:
            time.sleep(0.02)
        a.pump()
    check("Mods tab: compatibility check runs as a job; a mod without hashes is unknown",
          mt.compat.get("Some Mod", {}).get("status") == "unknown")
    geo = [cl[0][0] for cl in root.geometry.call_args_list if cl[0]]
    check("Window: remembered size restored, position clamped onto the screen",
          geo and geo[-1] == "1100x760+820+40")
    check("Play: empty-state hints hidden when there are versions/profiles",
          play.ver_hint.visible is False and play.prof_hint.visible is False)
    check("Patches: version hint hidden when a game is installed", srv._hint_shown is False)
    end = time.time() + 10
    while a._bg_result is None and time.time() < end:
        time.sleep(0.02)
    a._apply_background()
    check("Background worker result applied (mode none -> default palette, no image)",
          a.bg_state["note"] == "off" and play.bg_image is None and a.palette)
    sett.bg_mode.set("Official launcher art (cached weekly)")
    with mock.patch.object(a, "load_background") as lb:
        sett.on_bg_mode()
    check("Settings: background mode persisted + reload requested",
          Settings()["background"]["mode"] == "official" and lb.called)
    st.update(background={"mode": "none", "custom": ""})
    check("Play: installed version preselected", play.version.get() == "7.0.0")
    check("Play: compatible patch preselected", play.selected_profile() in ("p1", "p2"))
    check("Play: server address explained (local default + stopped local server offered)",
          "Launch offers to start it" in play.disp_text.get() or common.port_up("127.0.0.1:8088"))
    play.profile.set([x for x in play.prof_cb.configure.call_args[1]["values"] if "[p1]" in x][0])
    play.on_profile()
    check("Play: compat text for p1", play.compat_text.get().startswith("Compatible"))
    play.dispatch.set("127.0.0.1:18099")
    play.add_dispatch()
    check("Play: Save entry stores + normalizes the dispatch", "http://127.0.0.1:18099" in st["dispatch_entries"]
          and play.dispatch.get() == "http://127.0.0.1:18099")
    play.remove_dispatch()
    check("Play: Remove entry", "http://127.0.0.1:18099" not in st["dispatch_entries"])
    play.tick()
    lib.refresh()
    check("Library: version entries in the combobox", lib.entry.get() == "7.1.0  (official)")
    lib._selected_game()                      # nothing selected -> error dialog, no crash
    check("Library: no selection -> error shown", mb.showerror.called)
    srv.refresh()
    check("Patches: version list", srv.version.get() == "7.0.0")
    srv.tree.insert.reset_mock()
    srv.refresh()
    vals = [cl[1]["values"] for cl in srv.tree.insert.call_args_list]
    check("Patches: patch sources listed (no servers mixed in)", sorted(v[0] for v in vals) == ["p1", "p2"])
    started = []
    with mock.patch.object(a, "start_job", lambda name, fn, *ar, **kw: started.append((name, ar))):
        srv.tree.selection.return_value = ("p1",)
        srv.host.set(False)
        srv.install(False)
        srv.host.set(True)
        srv.install(False)
    check("Patches: Install patch = patch only; 'Also host this server locally' adds the build",
          started[0][1] == ("p1", "7.0.0", False, False) and started[1][1] == ("p1", "7.0.0", False, True))
    srv.tree.selection.return_value = ()
    loc.tree.insert.reset_mock()
    loc.refresh()
    vals = [cl[1]["values"] for cl in loc.tree.insert.call_args_list]
    check("Local server: existing server listed as ready", any(v[0] == lp and v[3] == "ready" and v[-1] == sdir
                                                             for v in vals) and loc.pid == lp)
    with open(loc.tail.path, "a") as fh:
        fh.write(ansi_info + "\n")
    loc.tick()
    rendered = loc.log.text.insert.call_args.args[1:]
    check("Local server: live console inserts clean text with Tk color tags",
          "".join(rendered[::2]) == plain_info + "\n" and rendered[3]
          and mock.call(rendered[3][0], foreground="#7aafff") in loc.log.text.tag_configure.call_args_list)
    asked = []
    fd.askdirectory = lambda *a_, **k_: sdir
    sd.askstring = lambda *a_, **k_: asked.append(a_) or "Again"
    from gipsl.gui import tab_localserver as _tl
    picked = []
    with mock.patch.object(a, "start_job", lambda name, fn, *ar, **kw: started.append((name, fn, ar))), \
         mock.patch.object(_tl, "choice_dialog", lambda root, t, p, opts: picked.append(opts) or opts[0]):
        loc.add_existing()
    check("Local server: Add existing server... asks folder + name (no repo URL) + its database",
          len(asked) == 1 and "repo" not in str(asked).lower()
          and started[-1][1].__name__ == "server_add_existing" and started[-1][2][0] == sdir)
    check("3.2 Add existing: the detected <server>/../mongodb-data is offered first and passed on; "
          "a new empty DB is only an explicit option",
          picked and picked[-1][0] == os.path.join(T, "mongodb-data") and _tl.NEW_DB in picked[-1]
          and started[-1][2][-2:] == (os.path.join(T, "mongodb-data"), False))
    fd.askdirectory = lambda *a_, **k_: ""
    sd.askstring = lambda *a_, **k_: None
    loc.hide.set(True)
    loc.toggle_filter()
    check("Local server: filter toggle persisted", Settings()["server_log_filter"] is True)
    loc.tick()
    sett.refresh()
    jd = [j for j, _ in a.jobs if j.name == "check dependencies"]
    if jd:
        jd[0].wait(60)
        a.pump()
    check("Settings: dependency table filled by the check job", sett.deps.insert.called)
    sett.save()
    check("Settings: save keeps values", Settings()["tls_cafile"] == "/x/ca.pem")
    # Windows: no "Linux: Wine runner dir / prefix" rows (values kept and saved unchanged)
    from gipsl.gui import tab_settings as _ts
    _rows, _orig_row, _flag = {}, _ts.row, _ts.SHOW_LINUX_RUNNER
    try:
        for _show in (True, False):
            _ts.SHOW_LINUX_RUNNER = _show
            _rows[_show] = []
            _ts.row = lambda p_, r_, label, w_, _l=_rows[_show], **g_: (_l.append(label), _orig_row(p_, r_, label, w_, **g_))[1]
            _tab = _ts.SettingsTab(a, a.nb)
        with mock.patch.object(a.c, "set_linux") as _sl:
            _tab.save()
    finally:
        _ts.row, _ts.SHOW_LINUX_RUNNER = _orig_row, _flag
    check("Settings: Wine runner/prefix rows shown on Linux, hidden on Windows; save still keeps them",
          "Linux: Wine runner dir" in _rows[True] and "Linux: Wine prefix" in _rows[True]
          and not any("Wine" in l for l in _rows[False]) and "Game library folder" in _rows[False]
          and _sl.called)
    # Game library > Download: no dialog up front; the job asks with size + free space
    with mock.patch.object(lib, "_entry", return_value={"source": "official", "version": "7.0.0",
                                                         "label": "7.0.0 (official)", "languages": []}), \
         mock.patch.object(a, "ask") as _ask, mock.patch.object(a, "start_job") as _sj:
        lib.download()
    check("Game library: Download starts the job directly (it confirms with size + free space)",
          _sj.called and _sj.call_args[0][1] == a.c.download and not _ask.called)
    # job pump: a job that logs, asks to confirm (dialog faked -> yes) and finishes
    with mock.patch.object(gapp, "confirm_dialog", lambda root, t, d, *lb: True):
        jj = a.start_job("demo", wants_confirm)
        end = time.time() + 5
        while jj.running and time.time() < end:
            a.pump()
            time.sleep(0.02)
        a.pump()
    check("App pump answers confirms and finishes jobs", jj.result == "yes" and a.jobs == [])

    def fake_download():
        with common.Overall(2000, done=500, step="chunk 1/2: downloading", interval=0) as ov:
            ov.add(500)
            ov.set_step("chunk 2/2: extracting")
        return True
    jd = a.start_job("download 7.0.0", fake_download)
    jd.wait(10)
    a.pump()
    check("download overall progress shown in the Game library tab (bytes/total — %)",
          lib.ov_text.get() == "1.0 / 2.0 KiB — 50.0%")
    check("... and marked finished when the job ends", lib.ov_phase.get() == "finished")
    with mock.patch.object(a.c, "open_log_folder") as olf:
        sett.open_logs()
    check("Settings: Open log folder", olf.called)
    fd.asksaveasfilename = lambda *a_, **k_: os.path.join(T, "diag.zip")
    with mock.patch.object(a, "start_job") as sj:
        sett.save_diagnostics()
    check("Settings: Save diagnostics... runs the diagnostics job to the chosen file",
          sj.call_args[0][1].__name__ == "diagnostics" and sj.call_args[0][2].endswith("diag.zip"))
    # ================================================================= 3.2 GUI
    import hashlib as _hl
    from gipsl import contenthash as _ch, profiles as _pr

    def _pump_until(job, secs=60):
        end = time.time() + secs
        while job.running and time.time() < end:
            a.pump()
            time.sleep(0.02)
        a.pump()

    PG = os.path.join(T, "packlib", "7.0.0")             # a small real install with pkg_version
    _files = {"GenshinImpact.exe": b"exe" * 300, "GenshinImpact_Data/data.unity3d": os.urandom(3000),
              "GenshinImpact_Data/Plugins/Astrolabe.dll": b"STOCK" * 200,
              "GenshinImpact_Data/StreamingAssets/AudioAssets/English(US)/1.pck": b"en" * 500}
    for _r, _b in _files.items():
        os.makedirs(os.path.dirname(os.path.join(PG, _r)), exist_ok=True)
        open(os.path.join(PG, _r), "wb").write(_b)
    _pv = lambda rs: "".join(json.dumps({"remoteName": r, "md5": _hl.md5(_files[r]).hexdigest(),
                                         "fileSize": len(_files[r])}) + "\n" for r in rs)
    open(os.path.join(PG, "pkg_version"), "w").write(_pv([r for r in _files if "AudioAssets" not in r]))
    open(os.path.join(PG, "Audio_English(US)_pkg_version"), "w").write(_pv([r for r in _files if "AudioAssets" in r]))
    open(os.path.join(PG, "config.ini"), "w").write("[general]\ngame_version=7.0.0\n")
    c.add_extra_game(PG, "7.0.0")
    lib.refresh()
    _iid = [k for k, v in lib._paths.items() if v == PG][0]
    lib.tree.selection.return_value = (_iid,)
    lib.pack()
    dlg = lib.pack_dialog
    check("3.2 Game library: 'Pack for mirror...' opens the dialog for the selected install, output "
          "defaults to the sibling packed/ folder, version detected, installed voice-overs offered",
          dlg is not None and dlg.game == PG and dlg.out.get() == os.path.join(T, "packlib", "packed")
          and dlg.version.get() == "7.0.0" and list(dlg.langs) == ["English"]
          and "not computed" in dlg.h_before.get() and "archives about" in dlg.space.get())
    mb.showerror.reset_mock()
    dlg.out.set(os.path.join(PG, "out"))
    with mock.patch.object(a, "start_job") as _sj:
        dlg.start()
    check("3.2 Pack dialog: an output folder inside the game is refused before anything starts",
          mb.showerror.called and "outside the game" in str(mb.showerror.call_args) and not _sj.called)
    dlg.out.set(os.path.join(T, "packed-out"))
    dlg.compute()
    _pump_until(dlg.job)
    h_pg = _ch.compute_full(PG)["content_hash"]
    check("3.2 Pack dialog: Compute shows the game's content hash (before)",
          dlg.h_before.get() == h_pg and "official files" in dlg.h_note.get())
    dlg.level.set("1")
    dlg.chunk.set("2K")
    dlg.start()
    jp = dlg.job
    check("3.2 Pack dialog: Pack runs the pack job (output folder, version, level, chunk, voice-overs) "
          "with progress routed to the dialog", jp.args[1:] == (os.path.join(T, "packed-out"), "7.0.0", 1,
                                                                  2048, ["English"])
          and jp.overall_sink == dlg.show_overall)
    _pump_until(jp)
    check("3.2 Pack dialog: finished — overall bytes/% shown, hash after (read back from gameassets.cfg) "
          "== before", jp.ok and dlg.prog.get().startswith("finished") and dlg.h_after.get() == h_pg
          and dlg.h_before.get() == h_pg and "same hash" in dlg.h_note.get()
          and os.path.isfile(os.path.join(T, "packed-out", "7.0.0", "PACKING.txt")))
    check("3.2 Pack dialog: the game folder got nothing new (no .gipsl, no plan, no cache)",
          sorted(os.listdir(PG)) == sorted(["GenshinImpact.exe", "GenshinImpact_Data", "pkg_version",
                                            "Audio_English(US)_pkg_version", "config.ini"]))
    lib.refresh()
    _vals = [cl[1]["values"] for cl in lib.tree.insert.call_args_list if cl[1]["values"][-1] == PG]
    check("3.2 Game library list shows the recorded content hash (official files)",
          _vals and h_pg[7:19] in _vals[-1][3] and "official files" in _vals[-1][3])
    fake = types.SimpleNamespace(ok=False, result=None, error="cancelled", running=False)
    dlg.done(fake)
    check("3.2 Pack dialog: a cancelled pack says Pack again resumes", "resumes" in dlg.phase.get()
          and dlg.prog.get() == "stopped")
    # patch-side warning through the GUI job: Continue / Cancel dialog
    for _ans in (False, True):
        _seen = []
        with mock.patch.object(gapp, "confirm_dialog", lambda root, t, d, *lb: _seen.append((t, d, lb)) or _ans):
            jw = a.start_job("hash check", _pr.confirm_hashes, st, "ProLinux", ["sha256:" + "0" * 64], PG, "7.0.0")
            _pump_until(jw)
        check(f"3.2 patch warning in the GUI: dialog 'Game files don't match the patch' with Continue "
              f"anyway / Cancel; answer {_ans}", _seen and _seen[0][0] == "Game files don't match the patch"
              and _seen[0][2] == (("Continue anyway", "Cancel"),) and "It may not work" in _seen[0][1]
              and jw.ok is _ans)
    # one job per patch source; Build/Also host only once installed; busy shown
    st.put_patch("p3", dict(st.get_patch("p1"), id="p3", status="added"))
    srv.refresh()
    srv.tree.selection.return_value = ("p3",)
    srv.build_btn.configure.reset_mock()
    srv.update_buttons()
    check("3.2 Patches: 'Build local server' + 'Also host' disabled until the source is installed",
          srv.build_btn.configure.call_args[1]["state"] == "disabled"
          and srv.host_cb.configure.call_args[1]["state"] == "disabled"
          and "Install the patch first" in srv.busy_text.get())
    mb.showerror.reset_mock()
    with mock.patch.object(a, "start_job") as _sj:
        srv.build_server()
    check("3.2 Patches: Build local server on a not-installed source -> explained, no job",
          mb.showerror.called and not _sj.called)
    srv.tree.selection.return_value = ("p1",)
    srv.update_buttons()
    check("3.2 Patches: enabled for an installed source with a server",
          srv.build_btn.configure.call_args[1]["state"] == "normal")
    _gate = threading.Event()
    jb = a.start_job("install p1", lambda: _gate.wait(10), locks=("patch:p1",))
    mb.showerror.reset_mock()
    with mock.patch.object(a.c, "server_build") as _sb:
        srv.build_server()
        _pump_until(types.SimpleNamespace(running=False))
    check("3.2 Patches: while 'install p1' runs, Build on p1 is refused as busy (no second job)",
          mb.showerror.called and "busy" in str(mb.showerror.call_args) and not _sb.called
          and srv.build_btn.configure.call_args[1]["state"] == "disabled"
          and "busy: install p1" in srv.busy_text.get())
    srv.tree.insert.reset_mock()
    srv.refresh()
    check("3.2 Patches list shows 'busy: <job>' as the status", any(
        cl[1]["values"][2] == "busy: install p1" for cl in srv.tree.insert.call_args_list))
    _gate.set()
    _pump_until(jb)
    srv.update_buttons()
    check("3.2 Patches: free again after the job", srv.build_btn.configure.call_args[1]["state"] == "normal")
    st.del_patch("p3")
    srv.tree.selection.return_value = ()
    # a failed job with a multi-line error (build step tail) -> error dialog with the tail
    mb.showerror.reset_mock()
    jf = a.start_job("build server from p1", lambda: die("server step failed (exit 5): x\n--- last 2 lines ---\nline a\nline b"))
    _pump_until(jf)
    check("3.2 a failed build job shows its last output lines in an error dialog",
          mb.showerror.called and "line b" in str(mb.showerror.call_args))
    # Local server: Database... (existing server) -> explicit new DB only after a second question
    loc.refresh()
    loc.tree.selection.return_value = (lp,)
    _st = []
    with mock.patch.object(a, "start_job", lambda name, fn, *ar, **kw: _st.append((fn, ar))), \
         mock.patch.object(_tl, "choice_dialog", lambda root, t, p, opts: _tl.NEW_DB):
        answers["yes"] = False
        loc.database()
        answers["yes"] = True
        loc.database()
    check("3.2 Local server: Database... -> 'new empty database' needs a confirmation, then set-db",
          len(_st) == 1 and _st[0][0].__name__ == "server_set_db" and _st[0][1] == (lp, None, True))
    # 3.2.2: a server build's staged progress -> Local server tab (bar, step, detail) + status bar
    def _fake_build(fail=False):
        bp = common.BuildProgress([("server", None), ("gradle", None), ("finish", None)], interval=0)
        with bp:
            bp.start("server", "file:///srv.git @ 7.0")
            bp.set(0.5, "server: Receiving objects:  50% (5/10), 1.00 MiB | 2.00 MiB/s")
            time.sleep(0.05)
            bp.start("gradle")
            bp.expected_tasks = 4
            bp.task(":compileJava")
            bp.task(":jar")
            time.sleep(0.05)
            if fail:
                die("server step failed (exit 1): ./gradlew jar")
            bp.start("finish")
            bp.finish()
        return "lunagc"
    loc.bp_bar.configure.reset_mock()
    a.pbar.configure.reset_mock()
    _sb_seen, _st_seen = [], []
    _real_sb = loc.show_build

    def _spy_sb(info):
        _sb_seen.append(dict(info))
        _real_sb(info)
        _st_seen.append((a.status.get(), loc.bp_text.get(), loc.bp_detail.get()))
    with mock.patch.object(loc, "show_build", _spy_sb), \
         mock.patch.object(lib, "show_overall") as _so:
        jbb = a.start_job("build server from p1", _fake_build)
        _pump_until(jbb)
    _vals = [cl[1].get("value") for cl in loc.bp_bar.configure.call_args_list]
    _pv = [cl[1].get("value") for cl in a.pbar.configure.call_args_list if "value" in cl[1]]
    check("3.2.2 build progress: Local server tab bar moves through the stages to 1000 (finished)",
          jbb.ok and _vals and _vals[-1] == 1000 and any(0 < v < 1000 for v in _vals[:-1])
          and _vals[:-1] == sorted(_vals[:-1]))
    check("3.2.2 build progress: step k/N + name + elapsed shown (bold line), detail line = git/"
          "gradle detail", any("step 1/3: fetch server repo" in t and "elapsed" in t for _, t, _ in _st_seen)
          and any("Receiving objects" in d for _, _, d in _st_seen)
          and any("step 2/3: gradle build" in t for _, t, _ in _st_seen)
          and any(":jar" in d and "task 2/~4" in d for _, _, d in _st_seen))
    check("3.2.2 build progress: status bar shows '<job>: <pct>% · step k/N: <name> ...' and the "
          "main bar moves", any(s_.startswith("build server from p1: ") and "step 2/3: gradle build" in s_
                                for s_, _, _ in _st_seen) and any(0 < v < 1000 for v in _pv))
    check("3.2.2 build progress: never routed to the Game library's download view",
          not _so.called and _sb_seen and _sb_seen[-1]["state"] == "done")
    check("3.2.2 build progress: finished -> 'Build finished'", loc.bp_text.get().startswith("Build finished"))
    jbf = a.start_job("build server from p1", _fake_build, True)
    _pump_until(jbf)
    check("3.2.2 build progress: a failed build says so (+ the reason, Build again / Remove)",
          not jbf.ok and loc.bp_text.get() == "Build failed" and "server step failed" in loc.bp_detail.get()
          and "Build again" in loc.bp_detail.get())
    mb.showerror.reset_mock()
    loc.tree.selection.return_value = ()
    a.cancel_jobs()
    answers["yes"] = True
    root.state.return_value = "normal"
    root.attributes.return_value = 0
    root.geometry.return_value = "1000x700+10+20"
    a.paned.winfo_height.return_value = 600
    a.paned.sashpos.return_value = 480
    a.on_close()
    check("App closes", root.destroy.called)
    check("Window size/position + log height saved on close",
          Settings()["window"] == {"geometry": "1000x700+10+20", "log_height": 120})

check("gui_available() reports the fake tk as usable", gui_available()[0] is True)
del sys.modules["tkinter"]

shutil.rmtree(T, ignore_errors=True)
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
