"""Tests for the v3 features. Run: python3 -I tests/test_v3.py
Uses only temp dirs, free high ports, local git repos (file://), a local http.server, fake
java/mongod/wine. Never touches 8088/27017/27018/443, the real game dir or prefix; no network."""
import contextlib, hashlib, io, json, os, shutil, socket, ssl, subprocess, sys, tempfile, threading
import time, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
FIX = os.path.join(HERE, "fixtures")
T = tempfile.mkdtemp(prefix="gipsl-v3-")
os.environ["GIPSL_RUNTIME_SEARCH_HOME"] = os.path.join(T, "home")   # never the real ~
os.environ["GIPSL_CONFIG_DIR"] = os.path.join(T, "config")
os.environ["GIPSL_DATA_DIR"] = os.path.join(T, "data")
os.environ["GIPSL_NO_GM_SEED"] = "1"
sys.path.insert(0, APP)
from gipsl import (cfg, cli, common, forwarder, library, patchstate, profiles, server, settings,
                   verify)
from gipsl.sources import mirror, official

ENTRY = os.path.join(APP, "gi-ps-launcher.py")
ok = fail = 0


def check(name, cond):
    global ok, fail
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    ok, fail = ok + bool(cond), fail + (not cond)


def dies(fn, *a, **kw):
    try:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            fn(*a, **kw)
    except SystemExit as e:
        return e.code not in (0, None)
    return False


def err_of(fn, *a, **kw):
    try:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            fn(*a, **kw)
    except SystemExit as e:
        return str(e)
    return ""


def put(p, b):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(b if isinstance(b, bytes) else b.encode())


def get(p):
    with open(p, "rb") as fh:
        return fh.read()


def md5(b):
    return hashlib.md5(b).hexdigest()


def sha(b):
    return hashlib.sha256(b).hexdigest()


def cli_run(*args, env=None):
    r = subprocess.run([sys.executable, "-I", ENTRY, *args], capture_output=True, text=True,
                       env=dict(os.environ, **(env or {})), timeout=600)
    return r.returncode, r.stdout + r.stderr


def http_serve(root):
    port = common.free_port()
    p = subprocess.Popen([sys.executable, "-I", "-m", "http.server", str(port), "--bind",
                          "127.0.0.1", "--directory", root], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    import atexit
    atexit.register(p.terminate)
    for _ in range(100):
        if common.port_up(f"127.0.0.1:{port}", 0.2):
            break
        time.sleep(0.05)
    return p, port


def make_game(root, version="7.0.0", files=None, langs=("English",), videos=False):
    """A fake install with real-format pkg_version lists."""
    files = dict(files or {})
    files.setdefault("GenshinImpact.exe", b"exe" * 100)
    files.setdefault("GenshinImpact_Data/Plugins/Astrolabe.dll", b"STOCK-ASTROLABE " * 50)
    files.setdefault("GenshinImpact_Data/Managed/Metadata/global-metadata.dat", b"META-7.0.0" * 30)
    files.setdefault("GenshinImpact_Data/data.unity3d", os.urandom(5000))
    vid = {"GenshinImpact_Data/StreamingAssets/VideoAssets/StandaloneWindows64/a.usm": b"v" * 300}
    aud = {"English": {"GenshinImpact_Data/StreamingAssets/AudioAssets/English(US)/1.pck": b"en" * 400},
           "Japanese": {"GenshinImpact_Data/StreamingAssets/AudioAssets/Japanese/1.pck": b"jp" * 400}}
    main = dict(files)
    main.update(vid)          # pkg_version lists the videos even when they aren't installed
    for rel, b in files.items():
        put(os.path.join(root, rel), b)
    if videos:
        for rel, b in vid.items():
            put(os.path.join(root, rel), b)
    lines = [json.dumps({"remoteName": r, "md5": md5(b), "hash": "x", "fileSize": len(b)})
             for r, b in sorted(main.items())]
    put(os.path.join(root, "pkg_version"), "\n".join(lines) + "\n")
    for lang in langs:
        folder = common.AUDIO_PACKS[lang]
        for rel, b in aud[lang].items():
            put(os.path.join(root, rel), b)
        put(os.path.join(root, f"Audio_{folder}_pkg_version"), "\n".join(
            json.dumps({"remoteName": r, "md5": md5(b), "fileSize": len(b)}) for r, b in aud[lang].items()) + "\n")
    common.write_text(os.path.join(root, "config.ini"),
                      f"[general]\ngame_version={version}\nchannel=1\n", 0o644)
    return root


# ================================================================= 1. official version list
calls = []


def fake_probe(have):
    def probe(tag):
        calls.append(tag)
        return tag in have
    return probe


HAVE = {f"{a}.{b}.0" for a, b in [(4, 2), (4, 3), (4, 4), (4, 5), (4, 6), (4, 7), (4, 8)] +
        [(5, i) for i in range(9)] + [(6, i) for i in range(8)] + [(7, 0), (7, 1), (7, 2)]}
vs = official.probe_versions(fake_probe(HAVE), lambda: "7.2.0", pause=0)
check("versions: probe finds exactly what the CDN has (27, anchored on latest)",
      vs == sorted(HAVE, key=common.version_key) and len(vs) == 27)
check("versions: stops after a major with no hits (3.x probed, 2.x not)",
      any(c.startswith("3.") for c in calls) and not any(c.startswith("2.") for c in calls))
calls.clear()
vs2 = official.probe_versions(fake_probe(HAVE | {"7.3.1", "8.0.0", "8.1.0"} - {"7.2.0"}),
                              lambda: "8.1.0", pause=0)
check("versions: nothing hardcoded (new major 8.x and a latest patch tag appear)",
      "8.1.0" in vs2 and "8.0.0" in vs2 and vs2[-1] == "8.1.0" and "7.1.0" in vs2)
cache = os.path.join(T, "cache", "ov.json")
n0 = len(calls)
v, ts, src = official.list_versions(cache, probe=fake_probe(HAVE), latest=lambda: "7.2.0", pause=0)
n1 = len(calls)
v2, ts2, src2 = official.list_versions(cache, probe=fake_probe(set()), latest=lambda: "7.2.0", pause=0)
check("versions: cached for 24h (second call doesn't probe)", v == v2 and len(calls) == n1 > n0
      and src == "HoYo CDN" and src2 == "HoYo CDN")
c = json.load(open(cache)); c["ts"] -= 25 * 3600; json.dump(c, open(cache, "w"))
v3, _, _ = official.list_versions(cache, probe=fake_probe({"7.0.0"}), latest=lambda: "7.0.0", pause=0)
check("versions: stale cache re-probed", v3 == ["7.0.0"])
v4, _, _ = official.list_versions(cache, refresh=True, probe=fake_probe(HAVE), latest=lambda: "7.2.0", pause=0)
check("versions: refresh ignores a fresh cache", v4 == vs)
put(cache, "{broken")
v5, _, _ = official.list_versions(cache, probe=fake_probe(HAVE), latest=lambda: "7.2.0", pause=0)
check("versions: corrupt cache -> probe again", v5 == vs)
check("versions: a strange latest tag is refused", dies(official.probe_versions, fake_probe(HAVE),
                                                         lambda: "../x", 0))

# ================================================================= 2. cfg schema 2 + root index
A1 = """[gameassets]
schema = 1
game = GenshinImpact
region = global
version = 7.0.0
layout = chunked-7z
unpatched = true
languages = English
sets = game, audio-English
[set:game]
index = game/INDEX
chunks = 1
size = 10
[set:audio-English]
index = audio-English/INDEX
chunks = 1
size = 5
"""
c1 = cfg.parse_asset_cfg(A1, "a1")
check("gameassets schema 1 still loads (no pkg_version_md5)", c1["schema"] == 1 and c1["pkg_version_md5"] is None)
check("gameassets schema 1 + pkg_version_md5 refused (unknown key)",
      dies(cfg.parse_asset_cfg, A1.replace("unpatched = true", "unpatched = true\npkg_version_md5 = " + "a" * 32), "x"))
A2 = A1.replace("schema = 1", "schema = 2").replace("unpatched = true", "unpatched = true\npkg_version_md5 = " + "ab" * 16)
c2 = cfg.parse_asset_cfg(A2, "a2")
check("gameassets schema 2 loads with pkg_version_md5", c2["schema"] == 2 and c2["pkg_version_md5"] == "ab" * 16)
check("gameassets schema 2 bad md5 refused", dies(cfg.parse_asset_cfg, A2.replace("ab" * 16, "zz"), "x"))
check("gameassets schema 4 refused with 'update the launcher'",
      "update the launcher" in err_of(cfg.parse_asset_cfg, A1.replace("schema = 1", "schema = 4"), "x"))
r = cfg.render_asset_cfg("7.0.0", "global", "chunked-7z", [("game", 1, 10), ("audio-English", 1, 5)],
                         "2026-01-01T00:00:00Z", "cd" * 16)
check("render writes schema 3 and round-trips (no content hash given: none written)",
      cfg.parse_asset_cfg(r, "r")["pkg_version_md5"] == "cd" * 16 and "schema = 3" in r
      and cfg.parse_asset_cfg(r, "r")["content_hash"] is None)
IX = cfg.render_root_index([{"version": "7.0.0", "languages": ["English"], "total_size": 15},
                            {"version": "6.9.0", "languages": [], "total_size": 3}])
ix = cfg.parse_root_index(IX, "ix")
check("root index round-trip, sorted by version", [e["version"] for e in ix] == ["6.9.0", "7.0.0"]
      and ix[1]["languages"] == ["English"] and ix[1]["total_size"] == 15 and ix[1]["path"] == "7.0.0/")
check("root index: path must be <version>/ (untrusted)",
      dies(cfg.parse_root_index, IX.replace("path = 7.0.0/", "path = ../evil/"), "x"))
check("root index: unknown key refused", dies(cfg.parse_root_index, IX.replace("region = global", "region = global\nfoo = 1"), "x"))
check("root index: schema 3 refused", dies(cfg.parse_root_index, IX.replace("schema = 1", "schema = 3"), "x"))
check("root index without hashes is written as schema 1 (readable by launchers < 3.2)",
      "schema = 1" in IX and "content_hash" not in IX)

# root index write from subfolders (pack --cfg-only style mirrors)
ROOT = os.path.join(T, "mroot")
for ver, langs in (("6.9.0", []), ("7.0.0", ["English"])):
    d = os.path.join(ROOT, ver)
    sets = [("game", 1, 10)] + [(f"audio-{l}", 1, 5) for l in langs]
    put(os.path.join(d, "gameassets.cfg"), cfg.render_asset_cfg(ver, "global", "chunked-7z", sets, "x", None))
put(os.path.join(ROOT, "junk", "gameassets.cfg"), "nonsense")
put(os.path.join(ROOT, "7.1.0", "gameassets.cfg"), cfg.render_asset_cfg("7.0.9", "global", "chunked-7z", [("game", 1, 1)], "x"))
rc, o = cli_run("index", ROOT)
ents = cfg.parse_root_index(get(os.path.join(ROOT, "gameassets-index.cfg")).decode(), "w")
check("index ROOT: lists valid version folders only (mismatched 7.1.0 and junk left out)",
      rc == 0 and [e["version"] for e in ents] == ["6.9.0", "7.0.0"] and "left out" in o)
hp_, port = http_serve(ROOT)
try:
    got = mirror.list_mirror_versions(f"http://127.0.0.1:{port}/")
    check("mirror root listing via index", [e["version"] for e in got] == ["6.9.0", "7.0.0"]
          and got[1]["url"] == f"http://127.0.0.1:{port}/7.0.0/" and got[1]["languages"] == ["English"])
    got = mirror.list_mirror_versions(f"http://127.0.0.1:{port}/7.0.0")
    check("version-folder URL still works (single version)", [e["version"] for e in got] == ["7.0.0"])
    check("non-mirror URL refused", dies(mirror.list_mirror_versions, f"http://127.0.0.1:{port}/junk/x/"))
    check("root without the requested version refused",
          "does not list version 6.8.0" in err_of(mirror.locate_asset_cfg, f"http://127.0.0.1:{port}/", "6.8.0"))
    st = settings.Settings()
    rc, o = cli_run("mirror", "add", f"http://127.0.0.1:{port}/", "--name", "local")
    st.load()
    check("mirror add validates + saves the listing",
          rc == 0 and st["mirrors"][0]["name"] == "local"
          and [e["version"] for e in st["mirrors"][0]["versions"]] == ["6.9.0", "7.0.0"])
finally:
    hp_.terminate(); hp_.wait(10)

# ================================================================= 3. patcher.cfg schema 2 + compat
PC = get(os.path.join(FIX, "repo-patcher.cfg")).decode()
META = b"META-7.0.0" * 30
PC2 = PC.replace("schema = 1", "schema = 2") + (
    "\n[client:7.0.0]\nfingerprint = GenshinImpact_Data/Managed/Metadata/global-metadata.dat:md5:"
    + md5(META) + "\n")
c_1 = cfg.load_patch_cfg(None, PC)
c_2 = cfg.load_patch_cfg(None, PC2)
check("patcher.cfg schema 1 loads (no fingerprints)", c_1["schema"] == 1 and c_1["clients"] == {})
check("patcher.cfg schema 2 parses [client:7.0.0]", c_2["clients"]["7.0.0"][0] ==
      ("GenshinImpact_Data/Managed/Metadata/global-metadata.dat", "md5", md5(META)))
check("[client:X] in schema 1 refused", "schema = 2" in err_of(cfg.load_patch_cfg, None,
                                                                PC + "\n[client:7.0.0]\nfingerprint = a:md5:" + "0" * 32 + "\n"))
check("[client:X] for an unlisted version refused", dies(cfg.load_patch_cfg, None, PC2.replace("[client:7.0.0]", "[client:7.1.0]")))
check("fingerprint with .. refused", dies(cfg.load_patch_cfg, None, PC2.replace("GenshinImpact_Data/Managed", "../x")))
check("fingerprint bad hash refused", dies(cfg.load_patch_cfg, None, PC2.replace(md5(META), "1234")))
check("patcher.cfg schema 3 refused", dies(cfg.load_patch_cfg, None, PC.replace("schema = 1", "schema = 3")))
check("dispatch_default normalised to a URL", c_1["dispatch_default"] == "http://127.0.0.1:8088")
G = make_game(os.path.join(T, "lib", "7.0.0"))
check("compat: schema 2, version + fingerprint match", profiles.compat(c_2, G, "7.0.0")[0])
check("compat: version not listed", not profiles.compat(c_2, G, "7.1.0")[0])
G_other = make_game(os.path.join(T, "other", "7.0.0"),
                    files={"GenshinImpact_Data/Managed/Metadata/global-metadata.dat": b"OTHER BUILD"})
okc, why = profiles.compat(c_2, G_other, "7.0.0")
check("compat: fingerprint mismatch (different build) refused with a reason",
      not okc and "fingerprint mismatch" in why[0])
check("compat: schema 1 fallback = version only", profiles.compat(c_1, G_other, "7.0.0")[0])
check("compat: schema 2 without [client:] for that version = version only + note",
      profiles.compat(c_2, G_other, "6.9.0") == (True, ["note: no [client:6.9.0] fingerprint — version match only"]))
for s_, want in (("127.0.0.1:8088", "http://127.0.0.1:8088"), ("https://ex.org:443/", "https://ex.org:443"),
                 ("http://[::1]:80", "http://[::1]:80")):
    check(f"dispatch parse {s_}", cfg.parse_dispatch(s_)["url"] == want)
check("dispatch: ftp:// refused", dies(cfg.parse_dispatch, "ftp://a:1"))
check("dispatch: listen == local (no forwarder)", cfg.dispatch_is_listen(cfg.parse_dispatch("127.0.0.1:8088")))
check("dispatch: https to 127.0.0.1:8088 is not 'local'",
      not cfg.dispatch_is_listen(cfg.parse_dispatch("https://127.0.0.1:8088")))

# ================================================================= 4. verify
G = make_game(os.path.join(T, "vg", "7.0.0"))
r = verify.verify_game(G)
check("verify: clean install good (videos not installed -> skipped)", r.good and r.ok == 5 and r.skipped == 1)
check("verify: installed languages from Audio_*_pkg_version", verify.installed_languages(G) == ["English"])
os.remove(os.path.join(G, "GenshinImpact_Data/data.unity3d"))
dll = os.path.join(G, "GenshinImpact_Data/Plugins/Astrolabe.dll")
b = bytearray(get(dll)); b[0] ^= 1; put(dll, bytes(b))
r = verify.verify_game(G)
check("verify: missing file reported", r.missing == ["GenshinImpact_Data/data.unity3d"])
check("verify: same-size md5 mismatch reported", r.bad == [("GenshinImpact_Data/Plugins/Astrolabe.dll", "md5 mismatch")])
check("verify --quick: sizes only (md5 change not seen)", verify.verify_game(G, quick=True).bad == [])
put(dll, b"PATCHED BY X")
r = verify.verify_game(G, {"GenshinImpact_Data/Plugins/Astrolabe.dll": [("LunaGC", sha(b"PATCHED BY X"))]})
check("verify: patch target holding a profile's file = 'patched by <profile>'",
      r.patched == [("GenshinImpact_Data/Plugins/Astrolabe.dll", "LunaGC")] and not r.bad)
r = verify.verify_game(G, {"GenshinImpact_Data/Plugins/Astrolabe.dll": [("LunaGC", sha(b"other"))]})
check("verify: patch target with an unknown file = bad", r.bad and r.bad[0][0].endswith("Astrolabe.dll"))
G2 = make_game(os.path.join(T, "vg2", "7.0.0"), videos=True, langs=("English", "Japanese"))
r = verify.verify_game(G2)
check("verify: videos + 2 languages installed -> checked", r.good and r.ok == 7 and r.skipped == 0)
os.remove(os.path.join(G2, "Audio_Japanese_pkg_version"))
check("verify: a language without its pkg_version is not checked", verify.verify_game(G2).ok == 6)
put(os.path.join(G2, "pkg_version"), get(os.path.join(G2, "pkg_version")) + b"not json\n")
r = verify.verify_game(G2)
check("verify: malformed pkg_version -> clear error, no traceback", r.error and "line" in r.error and not r.good)
os.remove(os.path.join(G2, "pkg_version"))
check("verify: no pkg_version -> clear error", "no pkg_version" in verify.verify_game(G2).error)
put(os.path.join(G2, "pkg_version"), json.dumps({"remoteName": "../../etc/passwd", "md5": "0" * 32, "fileSize": 1}) + "\n")
check("verify: unsafe remoteName refused", "unsafe" in (verify.verify_game(G2).error or ""))

# ================================================================= 5. patch on launch (ensure state)
G = make_game(os.path.join(T, "pg", "7.0.0"))
DLL = "GenshinImpact_Data/Plugins/Astrolabe.dll"
stock_dll = get(os.path.join(G, DLL))
pa = os.path.join(T, "prof-a", DLL); put(pa, b"PATCH-A 127.0.0.1:8088")
pb = os.path.join(T, "prof-b", DLL); put(pb, b"PATCH-B 127.0.0.1:8088")
pb_new = os.path.join(T, "prof-b", "GenshinImpact_Data/Plugins/extra.dll"); put(pb_new, b"EXTRA")
FA = [{"dest": DLL, "src": pa, "sha256": sha(b"PATCH-A 127.0.0.1:8088")}]
FB = [{"dest": DLL, "src": pb, "sha256": sha(b"PATCH-B 127.0.0.1:8088")},
      {"dest": "GenshinImpact_Data/Plugins/extra.dll", "src": pb_new, "sha256": sha(b"EXTRA")}]
acts = patchstate.ensure_state(G, "a", FA)
check("ensure: stock swapped for profile A's file", get(os.path.join(G, DLL)) == b"PATCH-A 127.0.0.1:8088"
      and acts == [f"patched {DLL}"])
check("ensure: stock backed up once, md5-verified", get(os.path.join(G, ".gipsl/stock", DLL)) == stock_dll)
m1 = os.path.getmtime(os.path.join(G, DLL))
check("ensure: idempotent (no action, file untouched)", patchstate.ensure_state(G, "a", FA) == []
      and os.path.getmtime(os.path.join(G, DLL)) == m1)
acts = patchstate.ensure_state(G, "b", FB)
check("ensure: switching profile swaps files (+ adds B's new file)",
      get(os.path.join(G, DLL)) == b"PATCH-B 127.0.0.1:8088" and get(os.path.join(G, "GenshinImpact_Data/Plugins/extra.dll")) == b"EXTRA"
      and get(os.path.join(G, ".gipsl/stock", DLL)) == stock_dll)
check("ensure: state records profile + added file", patchstate.current_profile(G) == "b"
      and patchstate.load_state(G)["files"]["GenshinImpact_Data/Plugins/extra.dll"]["added"])
acts = patchstate.ensure_state(G, "a", FA)
check("ensure: back to A removes B's added file", not os.path.exists(os.path.join(G, "GenshinImpact_Data/Plugins/extra.dll"))
      and get(os.path.join(G, DLL)) == b"PATCH-A 127.0.0.1:8088")
check("verify after patch: target reported as patched by profile",
      verify.verify_game(G, {DLL: [("A", FA[0]["sha256"])]}).patched == [(DLL, "A")])
patchstate.restore_stock(G)
check("restore stock: game verifies clean again", verify.verify_game(G).good and patchstate.current_profile(G) is None)
# a damaged backup is discarded, never restored
patchstate.ensure_state(G, "a", FA)
put(os.path.join(G, ".gipsl/stock", DLL), b"corrupt")
check("ensure: damaged stock backup + patched game -> refused (needs repair)",
      "repair" in err_of(patchstate.ensure_state, G, "b", FB[:1]))
# repair (re-download puts the stock file back): then the backup is rebuilt
put(os.path.join(G, DLL), stock_dll)
patchstate.ensure_state(G, "b", FB[:1])
check("ensure: after a repair the backup is rebuilt from the verified stock file",
      get(os.path.join(G, ".gipsl/stock", DLL)) == stock_dll)
# unknown modification without a backup
G3 = make_game(os.path.join(T, "pg3", "7.0.0"))
put(os.path.join(G3, DLL), b"someone else's dll")
check("ensure: unknown modification and no stock copy -> refused", dies(patchstate.ensure_state, G3, "a", FA))
check("ensure: ... and the game file is untouched", get(os.path.join(G3, DLL)) == b"someone else's dll")
put(os.path.join(G3, DLL + ".orig"), stock_dll)
patchstate.ensure_state(G3, "a", FA)
check("ensure: a v2 .orig that matches pkg_version is adopted as the stock copy",
      get(os.path.join(G3, ".gipsl/stock", DLL)) == stock_dll)
put(pa, b"tampered")
check("ensure: a changed prepared patch file is refused", "install/update the profile" in err_of(patchstate.ensure_state, G3, "a", FA))
put(pa, b"PATCH-A 127.0.0.1:8088")
os.makedirs(os.path.join(G3, ".gipsl", "lock"), exist_ok=True)
put(os.path.join(G3, ".gipsl", "lock", "pid"), "999999")
check("ensure: stale lock (dead pid) is taken over", not dies(patchstate.ensure_state, G3, "a", FA))
os.makedirs(os.path.join(G3, ".gipsl", "lock"), exist_ok=True)
sl = subprocess.Popen(["sleep", "30"])
put(os.path.join(G3, ".gipsl", "lock", "pid"), str(sl.pid))
check("ensure: live lock refused", "another launcher" in err_of(patchstate.ensure_state, G3, "a", FA))
sl.kill(); sl.wait()
shutil.rmtree(os.path.join(G3, ".gipsl", "lock"))
from gipsl import pack as pk
try:
    pk.pack_check_source(G3)
    msg = ""
except pk.PackError as e:
    msg = str(e)
check("pack refuses a patched game and points at `patch --restore`", "--restore" in msg)
check("pack excludes .gipsl/", pk.pack_set_of(".gipsl/stock/x") is None and pk.pack_set_of(".gipsl") is None)
check("verify ignores .gipsl/ (not in pkg_version)", patchstate.restore_stock(G3) is not None and verify.verify_game(G3).good)

# ================================================================= 6. settings
SP = os.path.join(T, "s1", "settings.json")
s1 = settings.Settings(path=SP)
s1.add_dispatch("https://example.org:443")
s1.add_dispatch("https://example.org:443")
s1.add_mirror("http://m/", "m")
s1["last"]["version"] = "7.0.0"
s1.save()
s2 = settings.Settings(path=SP)
check("settings: persisted (dispatch de-duplicated, mirror, last)",
      s2["dispatch_entries"] == ["https://example.org:443"] and s2["mirrors"][0]["url"] == "http://m/"
      and s2["last"]["version"] == "7.0.0")
check("settings: env config dir", settings.config_dir() == os.environ["GIPSL_CONFIG_DIR"])
os.environ.pop("GIPSL_CONFIG_DIR")
check("settings: portable -> <app>/config", settings.config_dir(portable=True) == os.path.join(APP, "config"))
os.environ["XDG_CONFIG_HOME"] = os.path.join(T, "xdg")
check("settings: XDG config dir", settings.config_dir(portable=False) == os.path.join(T, "xdg", "gi-ps-launcher"))
os.environ["GIPSL_CONFIG_DIR"] = os.path.join(T, "config")
put(SP, "{not json")
s3 = settings.Settings(path=SP)
check("settings: unreadable file moved aside, defaults used",
      s3["dispatch_entries"] == [] and any(f.startswith("settings.json.broken") for f in os.listdir(os.path.dirname(SP))))
put(SP, json.dumps({"schema": 99}))
check("settings: newer schema refused", dies(settings.Settings, SP))
check("settings: bad patch source / server id refused", dies(s2.patch_dir, "../x") and dies(s2.server_home, "../x"))

# v3.0 -> v3.1 migration: one `profiles` list -> patch sources + local servers
MD = os.path.join(T, "mig")
MSP = os.path.join(MD, "settings.json")
ext_dir = os.path.join(MD, "srv-existing")
put(os.path.join(ext_dir, "LunaGC-7.0.jar"), "jar")
DATA = settings.default_data_dir()
put(os.path.join(DATA, "profiles", "built", "server", "LunaGC-7.0.jar"), "jar")
base_p = {"cfg_name": "X", "cfg_schema": 1, "client_versions": ["7.0.0"], "commit": "c" * 40,
          "dispatch_default": "http://127.0.0.1:8088", "fingerprints": {}, "linux": None,
          "platforms": ["linux"], "ref": None, "added": 1.0}
old = {"schema": 1, "listen": "127.0.0.1:8088", "dispatch_entries": ["http://127.0.0.1:443"],
       "last": {"version": "7.0.0", "profile": "gclinux", "dispatch": "http://127.0.0.1:443", "source": "official"},
       "profiles": {
           # add-local + repo (the reported case: status 'added' showed "not installed")
           "gclinux": dict(base_p, id="gclinux", name="GCLinux", url="https://h/o/r", status="added",
                           has_server=True, patchset={},
                           server={"artifact": "LunaGC-7.0.jar", "commit": None, "config_set": [],
                                   "external_dir": ext_dir, "java": 25, "mongo_port": 27018}),
           # repo profile that built its server
           "built": dict(base_p, id="built", name="Built", url="https://h/o/b", status="installed",
                         has_server=True, patchset={"linux": [{"dest": DLL, "sha256": "0" * 64, "size": 1}]},
                         server={"artifact": "LunaGC-7.0.jar", "commit": "d" * 40, "java": 25, "mongo_port": 27017,
                                 "config_set": [[["server", "http", "bindPort"], 18088]]}),
           # repo profile installed with --no-server
           "plain": dict(base_p, id="plain", name="Plain", url="https://h/o/p", status="installed",
                         has_server=False, patchset={}, server=None),
           # server-only add-local
           "solo": dict(base_p, id="solo", name="Solo", url=None, status="installed", has_server=True,
                        patchset={}, server={"artifact": "LunaGC-7.0.jar", "external_dir": ext_dir,
                                             "java": None, "mongo_port": 27017, "config_set": []})}}
put(MSP, json.dumps(old))
with contextlib.redirect_stdout(io.StringIO()):
    ms = settings.Settings(path=MSP)
ps_, sv_ = ms.patch_sources(), ms.servers()
check("migration: repo profiles -> patch sources (same ids), server-only profile -> no patch source",
      set(ps_) == {"gclinux", "built", "plain"} and ps_["built"]["patchset"]["linux"][0]["dest"] == DLL)
check("migration: add-local + repo -> existing local server READY + linked patch source (status kept)",
      sv_["gclinux"]["kind"] == "existing" and sv_["gclinux"]["status"] == "ready"
      and sv_["gclinux"]["dir"] == ext_dir and ps_["gclinux"]["server_id"] == "gclinux"
      and ps_["gclinux"]["status"] == "added" and sv_["gclinux"]["mongo_port"] == 27018)
check("migration: built server -> local server 'built' in its old dir (nothing moved), linked",
      sv_["built"]["kind"] == "built" and sv_["built"]["status"] == "ready"
      and ms.server_home("built") == os.path.join(DATA, "profiles", "built")
      and ms.patch_dir("built") == os.path.join(DATA, "profiles", "built")
      and ps_["built"]["server_id"] == "built" and sv_["built"]["config_set"][0][1] == 18088)
check("migration: --no-server profile -> patch source only; server-only -> local server only",
      ps_["plain"]["server_id"] is None and "plain" not in sv_ and sv_["solo"]["kind"] == "existing"
      and sv_["solo"]["source"] is None)
saved = json.load(open(MSP))
check("migration: saved as schema 2 (old list gone), last.profile -> last.patch/server, backup kept",
      saved["schema"] == 2 and "profiles" not in saved and saved["last"]["patch"] == "gclinux"
      and saved["last"]["server"] == "gclinux" and "profile" not in saved["last"]
      and json.load(open(MSP + ".pre-v3.1"))["profiles"]["gclinux"]["status"] == "added")
old2 = dict(old, profiles={"gclinux": old["profiles"]["gclinux"]})
put(MSP, json.dumps(old2))                 # an older launcher still running wrote v3.0 back
with contextlib.redirect_stdout(io.StringIO()):
    ms2 = settings.Settings(path=MSP)
check("migration is repeatable (old file written back by a v3.0 launcher -> same result)",
      ms2.servers()["gclinux"]["status"] == "ready" and ms2.patch_sources()["gclinux"]["server_id"] == "gclinux"
      and json.load(open(MSP + ".pre-v3.1"))["profiles"].keys() == old["profiles"].keys())

# ================================================================= 7. frozen (PyInstaller) simulation
real_exe = sys.executable
sys.frozen = True
sys._MEIPASS = os.path.join(T, "meipass")
sys.executable = os.path.join(T, "bin", "gi-ps-launcher")
try:
    check("frozen: self_cmd re-invokes the binary (no script)", common.self_cmd("run", "-v", "7") ==
          [sys.executable, "run", "-v", "7"])
    check("frozen: internal_cmd uses the hidden --internal subcommand",
          common.internal_cmd("forwarder", "--listen", "x") == [sys.executable, "--internal", "forwarder", "--listen", "x"])
    check("frozen: resource_path under _MEIPASS", common.resource_path("vendor", "x") ==
          os.path.join(T, "meipass", "gipsl", "vendor", "x"))
    check("frozen: app dir = the binary's dir", common.app_dir() == os.path.join(T, "bin"))
    os.environ.pop("GIPSL_CONFIG_DIR")
    check("frozen: portable config next to the binary", settings.config_dir(portable=True) == os.path.join(T, "bin", "config"))
    os.environ["GIPSL_CONFIG_DIR"] = os.path.join(T, "config")
    from gipsl import steps
    oldpath = os.environ["PATH"]
    os.environ["PATH"] = os.path.join(T, "nopython")
    import shlex as _shl
    check("3.2 frozen: `python3` build steps run inside the launcher binary (--internal runpy), "
          "no system python needed (empty PATH)",
          steps.fill("python3 x.py", {}, "linux") == _shl.quote(sys.executable) + " --internal runpy x.py")
    os.environ["PATH"] = oldpath
    os.environ["APPIMAGE"] = os.path.join(T, "apps", "GI-PS-Launcher.AppImage")
    check("frozen AppImage: children re-run $APPIMAGE (the mount dies with the GUI)",
          common.self_cmd("run-server") == [os.environ["APPIMAGE"], "run-server"])
    check("frozen AppImage: portable dir = next to the .AppImage", common.app_dir() == os.path.join(T, "apps"))
    del os.environ["APPIMAGE"]
finally:
    sys.executable = real_exe
    del sys.frozen, sys._MEIPASS
real_stdin = sys.stdin
sys.stdin = None                                   # windowed Windows exe
try:
    check("confirm with no stdin (windowed exe child) -> No, cleanly", common.confirm("x?") is False)
finally:
    sys.stdin = real_stdin
check("source: self_cmd = python + entry script", common.self_cmd("x") == [real_exe, common.ENTRY, "x"])
check("source: resource_path in the package", common.resource_path("vendor") == os.path.join(APP, "gipsl", "vendor"))
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = cli.main(["--internal", "genshinmanager", "--help"])
check("internal dispatch: genshinmanager runs the vendored module in-process",
      "GenshinManager" in buf.getvalue() or rc == 0)
with contextlib.redirect_stderr(io.StringIO()):
    check("internal dispatch: unknown name -> exit 2", cli.main(["--internal", "nope"]) == 2)
    check("internal dispatch: forwarder rejects a looping target",
          cli.main(["--internal", "forwarder", "--listen", "127.0.0.1:1", "--target", "127.0.0.1:1"]) == 2)
rc, o = cli_run("--internal", "genshinmanager", "--help")
check("internal dispatch through the entry script (child process)", rc == 0 and "--list-versions" in o)

# official download end to end: download_official -> internal_cmd -> `--internal genshinmanager`
# child -> load_gm() ($GIPSL_GM stub instead of HoYo's CDN) -> config.ini + verify. Once from
# source, once with a simulated frozen binary (a wrapper that re-enters the entry script).
from gipsl.sources import official as _off
os.environ["GIPSL_GM"] = os.path.join(FIX, "fakes", "fake_gm.py")
try:
    OLIB = os.path.join(T, "official-lib")
    glog = []
    common.set_ctx(common.JobContext(log=glog.append))      # GUI-job path: child output piped
    try:
        vd, rv = _off.download_official("7.0.0", ["English"], OLIB, yes=True)
    finally:
        common.set_ctx(None)
    check("official download (source): GM child via internal_cmd, config.ini written, verified",
          rv == "7.0.0" and vd == os.path.join(OLIB, "7.0.0")
          and any("[GM] fake GM: 7.0.0 audio=English" in l for l in glog)
          and "game_version=7.0.0" in get(os.path.join(vd, "config.ini")).decode() and verify.verify_game(vd).good)
    with contextlib.redirect_stdout(io.StringIO()):
        vd2, rv2 = _off.download_official("latest", [], os.path.join(T, "official-lib2"), yes=True)
    check("official download 'latest' resolves the real version and renames the folder",
          rv2 == "7.0.0" and vd2.endswith(os.path.join("official-lib2", "7.0.0")))
    fake_bin = os.path.join(T, "frozen-bin", "gi-ps-launcher")
    put(fake_bin, f"#!/bin/sh\nexec {real_exe} -I {ENTRY} \"$@\"\n")
    os.chmod(fake_bin, 0o755)
    sys.frozen, sys._MEIPASS, sys.executable = True, os.path.join(T, "meipass"), fake_bin
    try:
        cmd = common.internal_cmd("genshinmanager", "-v=7.0.0")
        glog = []
        common.set_ctx(common.JobContext(log=glog.append))
        try:
            vd3, rv3 = _off.download_official("7.0.0", ["English"], os.path.join(T, "official-frozen"),
                                              yes=True)
        finally:
            common.set_ctx(None)
    finally:
        sys.executable = real_exe
        del sys.frozen, sys._MEIPASS
    check("official download (frozen): binary re-invoked with --internal genshinmanager, install verified",
          cmd[:3] == [fake_bin, "--internal", "genshinmanager"] and rv3 == "7.0.0"
          and any("[GM] fake GM: 7.0.0" in l for l in glog) and verify.verify_game(vd3).good)
    os.environ["GIPSL_GM"] = os.path.join(T, "no-such-gm.py")
    with contextlib.redirect_stdout(io.StringIO()):
        failed = dies(_off.download_official, "7.0.0", ["English"], os.path.join(T, "official-bad"),
                      yes=True)
    check("official download: a failing GM child -> clean error (no traceback, no config.ini)",
          failed and not os.path.exists(os.path.join(T, "official-bad", "7.0.0", "config.ini")))
finally:
    os.environ.pop("GIPSL_GM", None)
    _off._gm_mod = None
check("vendored GenshinManager loads in-process and exposes main/get_build",
      callable(_off.load_gm().main) and callable(_off.load_gm().get_build))

# ================================================================= 7b. User-Agent on every HTTP request
import http.server as _hs


class _UAHandler(_hs.BaseHTTPRequestHandler):
    """Like Adoptium: 403 for urllib's default Python-urllib/x.y User-Agent."""
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        ua = self.headers.get("User-Agent", "")
        _UAHandler.seen.append(ua)
        if not ua or ua.startswith("Python-urllib"):
            self.send_response(403); self.send_header("Content-Length", "0"); self.end_headers()
            return
        body = (b'{"ok": true}' if self.path.endswith(".json") else b"x" * 3000)
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


_uas = _hs.ThreadingHTTPServer(("127.0.0.1", 0), _UAHandler)
threading.Thread(target=_uas.serve_forever, daemon=True).start()
UA_URL = f"http://127.0.0.1:{_uas.server_address[1]}"
try:
    urllib.request.urlopen(UA_URL + "/plain", timeout=5)
    blocked = False
except urllib.error.HTTPError as e:
    blocked = e.code == 403
check("UA test server rejects urllib's default User-Agent (like api.adoptium.net)", blocked)
check("http_read sends the launcher User-Agent", common.http_read(UA_URL + "/a.json") == '{"ok": true}'
      and _UAHandler.seen[-1] == common.USER_AGENT and common.USER_AGENT.startswith("gi-ps-launcher/"))
_dl = os.path.join(T, "ua", "f.bin")
os.makedirs(os.path.dirname(_dl), exist_ok=True)
common.download(UA_URL + "/f.bin", _dl)
check("download() sends the launcher User-Agent", get(_dl) == b"x" * 3000 and _UAHandler.seen[-1] == common.USER_AGENT)
from gipsl import background as _bgm
check("background art fetch sends the launcher User-Agent",
      _bgm._get(UA_URL + "/bg.json", 1000) == b'{"ok": true}' and _UAHandler.seen[-1] == common.USER_AGENT)
from gipsl.vendor import genshinmanager as _gmv
check("vendored GenshinManager API calls send the launcher User-Agent",
      _gmv.api_json(UA_URL + "/api.json") == {"ok": True} and _UAHandler.seen[-1] == common.USER_AGENT)
import re as _re2
_raw = []
for _r, _ds, _fs in os.walk(os.path.join(APP, "gipsl")):
    for _f in _fs:
        if _f.endswith(".py"):
            _t = open(os.path.join(_r, _f), encoding="utf-8").read()
            for _m in _re2.finditer(r'urllib\.request\.urlopen\(([^)]*)\)', _t):
                _raw.append((_f, _m.group(1)))
check("no bare urlopen(url) without a User-Agent'd Request anywhere in the package",
      all(_f in ("common.py", "genshinmanager.py") and ("req" in a) for _f, a in _raw))
_uas.shutdown()

# ================================================================= 7c. no console windows on Windows
_spawned = []


class _FakePopen:
    def __init__(self, cmd, **kw):
        _spawned.append((cmd, kw))
        self.pid, self.returncode, self.args = 4242, 0, cmd
        import io as _io
        self.stdout = _io.BytesIO(b"line one\n") if kw.get("stdout") == subprocess.PIPE else None
        self.stderr = None

    def communicate(self, *a, **k):
        return (b"", b"")

    def wait(self, *a, **k):
        return 0

    def poll(self):
        return 0

    def kill(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


_real_popen, _real_osname = subprocess.Popen, os.name
_real_si = getattr(subprocess, "STARTUPINFO", None)


class _SI:
    def __init__(self):
        self.dwFlags, self.wShowWindow = 0, 1


subprocess.Popen = _FakePopen
subprocess.STARTUPINFO = _SI
os.name = "nt"
try:
    from gipsl import steps as _steps, server as _srv
    common.run_hidden(["git", "--version"], capture_output=True)
    common.popen_hidden(["mongod"], stdin=subprocess.DEVNULL)
    common.stream_run(["7z", "x"])                                # terminal mode
    common.set_ctx(common.JobContext(log=lambda m: None))
    common.stream_run(["git", "clone"], label="[git]")             # GUI job mode (piped)
    common.set_ctx(None)
    _steps._git(T, ["status"])
    _srv.spawn_detached(["run-server", "--server", "x"], os.path.join(T, "w", "s.log"))
    common.popen_hidden(["java", "-jar", "x.jar"], **_srv.bg_flags())
    _srv.kill_pid(999999)
    _n_hidden = len(_spawned)
    from gipsl import runtime_windows as _rw
    _gw = os.path.join(T, "wingame")
    put(os.path.join(_gw, "GenshinImpact.exe"), b"exe")
    _rw.launch_windows(_gw, dry_run=False, wait=False)
finally:
    os.name = _real_osname
    subprocess.Popen = _real_popen
    if _real_si is None:
        del subprocess.STARTUPINFO
    else:
        subprocess.STARTUPINFO = _real_si
_game_spawns = _spawned[_n_hidden:]
_spawned = _spawned[:_n_hidden]
check("Windows: the game itself (a GUI program) is NOT started with SW_HIDE (its window would stay hidden)",
      any(c[0].endswith("GenshinImpact.exe") and "startupinfo" not in kw for c, kw in _game_spawns))
_flags = [(c, kw.get("creationflags", 0), kw.get("startupinfo")) for c, kw in _spawned]
check(f"Windows: every spawn path passes CREATE_NO_WINDOW + hidden STARTUPINFO ({len(_flags)} spawns)",
      len(_flags) >= 8 and all(f & common.CREATE_NO_WINDOW for _, f, _ in _flags)
      and all(si is not None and si.wShowWindow == 0 for _, _, si in _flags))
check("Windows: detached supervisor without DETACHED_PROCESS (its java/mongod/git would get "
      "console windows) but with its own process group",
      any(c[-3:] == ["run-server", "--server", "x"] and not f & common.DETACHED_PROCESS
          and f & common.CREATE_NEW_PROCESS_GROUP for c, f, _ in _flags))
_direct = []
for _r, _ds, _fs in os.walk(os.path.join(APP, "gipsl")):
    if "vendor" in _r:
        continue                      # GM runs inside a hidden child; its zstd inherits that
    for _f in _fs:
        if _f.endswith(".py"):
            for _n, _l in enumerate(open(os.path.join(_r, _f), encoding="utf-8"), 1):
                if _re2.search(r'subprocess\.(run|Popen|call|check_call|check_output)\(|os\.system\(', _l) \
                        and "popen_kwargs(kw)" not in _l:
                    _direct.append(f"{_f}:{_n}")
check("no subprocess call bypasses popen_kwargs() in the package: " + (", ".join(_direct) or "none"),
      not _direct)

# ================================================================= 7d. launcher.log + diagnostics
from gipsl import applog, controller as _ctl
_LD = os.path.join(T, "logdata")
_lp = applog.setup(_LD, ["run", "--dispatch", "https://user:hunter2@example.org:443/?token=abc"], force=True)
common.log("fetching https://bob:s3cret@git.example.org/x.git?access_token=XYZ&ref=main")
_j = _ctl.Job("boom-job", lambda: 1 / 0).start()
_j.wait(10)
_jl = _ctl.Job("ok-job", lambda: common.log("inside job") or 7).start()
_jl.wait(10)
_txt = get(_lp).decode()
check("launcher.log: startup line with version, OS, Python, frozen/AppImage flags",
      "==== start app=gi-ps-launcher " in _txt and "python=" in _txt and "frozen=" in _txt
      and "appimage=" in _txt and "platform=" in _txt)
check("launcher.log: secrets redacted (URL credentials, token query values)",
      "hunter2" not in _txt and "s3cret" not in _txt and "XYZ" not in _txt and "abc" not in _txt.split("token=")[1][:3]
      and "***" in _txt and "ref=main" in _txt)
check("launcher.log: job start/end and a crash with its full traceback",
      "job start: boom-job" in _txt and "ZeroDivisionError" in _txt and "Traceback" in _txt
      and "job end: ok-job: done" in _txt and "inside job" in _txt)
check("launcher.log is a 2 MB x 5 rotating log", applog.MAX_BYTES == 2 << 20 and applog.BACKUPS == 5
      and applog._logger.handlers[0].maxBytes == 2 << 20)
_ds = settings.Settings(path=os.path.join(T, "diag-cfg", "settings.json"))
_ds.add_mirror("https://u:pw@mirror.example.org/g/?key=K1", "m")
os.environ["GIPSL_DATA_DIR"], _old_dd = _LD, os.environ["GIPSL_DATA_DIR"]
try:
    _zp = applog.diagnostics(_ds, os.path.join(T, "diag", "d.zip"))
finally:
    os.environ["GIPSL_DATA_DIR"] = _old_dd
import zipfile as _zf
with _zf.ZipFile(_zp) as _z:
    _names = _z.namelist()
    _sett = _z.read("settings.json").decode()
    _sys = json.loads(_z.read("system.json"))
check("diagnostics zip: launcher.log, redacted settings, deps report, system info",
      "logs/launcher.log" in _names and "deps.txt" in _names and "system.json" in _names
      and "pw@" not in _sett and "K1" not in _sett and "mirror.example.org" in _sett
      and _sys["app"].startswith("gi-ps-launcher"))
applog.shutdown()
_rc, _o = cli_run("diagnostics", os.path.join(T, "diag", "cli.zip"))
check("CLI `diagnostics OUT.zip` writes the zip (and the CLI wrote launcher.log)",
      _rc == 0 and os.path.isfile(os.path.join(T, "diag", "cli.zip"))
      and os.path.isfile(os.path.join(os.environ["GIPSL_DATA_DIR"], "logs", "launcher.log")))

# ================================================================= 7e. overall download progress
_clock = [100.0]
_ev = []
_ov = common.Overall(1000, done=400, step="chunk 1/4: downloading", interval=0.25,
                     emit=_ev.append, now=lambda: _clock[0])
_ov.tick(True)
check("overall: a resumed download starts at the bytes already there (40%)",
      _ev[-1]["done"] == 400 and abs(_ev[-1]["pct"] - 40.0) < 1e-9 and _ev[-1]["speed"] == 0.0)
_clock[0] += 1.0
_ov.add(100)
check("overall: speed counts only bytes fetched in this run (100 B/s, not 500)",
      abs(_ov.speed - 100.0) < 1e-6 and abs(_ev[-1]["eta"] - 5.0) < 1e-6 and abs(_ev[-1]["pct"] - 50) < 1e-9)
_n = len(_ev)
_clock[0] += 0.1
_ov.add(10)
check("overall: UI updates throttled (~4/s)", len(_ev) == _n)
_clock[0] += 0.9
_ov.add(190)
check("overall: speed smoothed (EMA), not the last sample alone",
      100.0 < _ov.speed < 200.0)
_ov.set_phase("verifying 1203/2615 files", True)
_line = common.fmt_overall(_ev[-1])
check("overall line: '7.0 / 10.0 GiB — 70.0% · speed · ETA · step [phase]' format",
      common.fmt_overall({"done": int(37.2 * 2**30), "total": int(88.9 * 2**30), "pct": 41.8,
                          "speed": 12.3 * 2**20, "eta": 3723, "step": "chunk 12/49: downloading",
                          "phase": ""}) == "37.2 / 88.9 GiB — 41.8% · 12.3 MiB/s · ETA 1:02:03 · chunk 12/49: downloading"
      and "[verifying 1203/2615 files]" in _line)
# mirror resume start: extracted chunk + complete chunk + partial chunk
_st = os.path.join(T, "resume-stage")
_idx = [("c1.7z", 100, "a" * 64), ("c2.7z", 200, "b" * 64), ("c3.7z", 300, "c" * 64), ("c4.7z", 400, "d" * 64)]
put(os.path.join(_st, "game", "c1.7z.done"), "a" * 64)
put(os.path.join(_st, "game", "c2.7z"), b"x" * 200)
put(os.path.join(_st, "game", "c3.7z.part"), b"x" * 120)
check("mirror resume: counter starts at extracted + downloaded + partial bytes (420 of 1000)",
      mirror.resume_bytes(_st, [({"name": "game", "chunks": 4, "size": 1000}, _idx)], "7.0.0") == 420)
# download(): a server that ignores Range restarts the file -> the counter is corrected
_ev2 = []
_rs = _hs.ThreadingHTTPServer(("127.0.0.1", 0), _UAHandler)
threading.Thread(target=_rs.serve_forever, daemon=True).start()
_f2 = os.path.join(T, "ua", "g.bin")
put(_f2 + ".part", b"x" * 1000)
with common.Overall(3000, done=1000, emit=_ev2.append) as _ov2:
    common.download(f"http://127.0.0.1:{_rs.server_address[1]}/g.bin", _f2)
check("download(): server ignored Range -> overall not double-counted (3000/3000)",
      _ov2.done == 3000 and _ev2[-1]["pct"] == 100.0)
_rs.shutdown()
# official: GenshinManager @progress lines -> overall events through the job; resume = `have`
_ov3 = common.Overall(0, emit=lambda i: None)
check("official: @progress lines are parsed and swallowed, other lines pass",
      official.gm_progress_line('@progress {"done": 50, "total": 200, "have": 40, "files_done": 1, "files": 4}', _ov3)
      and _ov3.total == 200 and _ov3.done == 50 and _ov3.base == 40 and _ov3.step == "files 1/4: downloading"
      and official.gm_progress_line("[*] 4 files, 0.00 GiB", _ov3) is False)
os.environ["GIPSL_GM"] = os.path.join(FIX, "fakes", "fake_gm.py")
os.environ["FAKE_GM_HAVE"] = "500"
official._gm_mod = None
_jobev = []
_jj = _ctl.Job("dl", official.download_official, "7.0.0", ["English"], os.path.join(T, "official-ov"),
               yes=True).start()
_jj.wait(120)
_jobev = _jj.poll(5000)
os.environ.pop("GIPSL_GM"); os.environ.pop("FAKE_GM_HAVE")
_ovs = [e[1] for e in _jobev if e[0] == "overall"]
_logs = [e[1] for e in _jobev if e[0] == "log"]
check("official download in a GUI job: overall events (resume start = files already there, ends at 100%)",
      _jj.ok and _ovs and any(o["done"] == 500 and o["base"] == 500 for o in _ovs)
      and _ovs[-1]["pct"] == 100.0 and not any("@progress" in l for l in _logs)
      and any(o.get("phase", "").startswith("verifying") for o in _ovs))
# ================================================================= 3.1.1: GenshinManager's Windows write
# path + download confirmation, against a fake sophon CDN on 127.0.0.1 (fixtures/fakes/fake_sophon.py;
# GenshinManager pointed at it with the testing hook GIPSL_SOPHON_API). No HoYo traffic.
import ntpath, pty, select, types
sys.path.insert(0, os.path.join(FIX, "fakes"))
import fake_sophon
if not fake_sophon.zstd_ok():
    print("SKIP 3.1.1 fake sophon CDN tests: no compression.zstd (Python < 3.14) and no zstd CLI")
else:
    from gipsl.vendor import genshinmanager as _gm
    official._gm_mod = None
    os.environ.pop("GIPSL_GM", None)
    _fs = fake_sophon.FakeSophon(os.path.join(T, "fake-cdn")).start()
    _api_before = os.environ.pop("GIPSL_SOPHON_API", None)
    check("getBuild goes to HoYo's API host unless the testing hook is set",
          _gm.getbuild_url("7.0.0").startswith("https://sg-public-api.hoyoverse.com/downloader/"))
    os.environ["GIPSL_SOPHON_API"] = _fs.base
    check("GIPSL_SOPHON_API rebases the getBuild URL (path + query kept)",
          _gm.getbuild_url("7.0.0").startswith(_fs.base + "/downloader/sophon_chunk/api/getBuild?")
          and "tag=7.0.0" in _gm.getbuild_url("7.0.0"))
    _EXP = fake_sophon.expected()
    _GF = fake_sophon.game_files()


    def _chunk_reqs():
        return sum(1 for r in _fs.requests if r.startswith("/chunks/"))


    # _write_at without os.pwrite (= Windows): lseek + write, out-of-order offsets, binary bytes
    _pw, _lseek = os.pwrite, os.lseek
    _seeks = []
    _wf = os.path.join(T, "write-at.bin")
    _fd = os.open(_wf, _gm._OPEN_FLAGS, 0o644)
    del os.pwrite
    os.lseek = lambda fd, off, how: (_seeks.append(off), _lseek(fd, off, how))[1]
    try:
        _gm._write_at(_fd, b"B\n\x1a", 3)
        _gm._write_at(_fd, b"A\r\n", 0)
    finally:
        os.close(_fd)
        os.pwrite, os.lseek = _pw, _lseek
    check("_write_at without os.pwrite: lseek + write at each offset, bytes exact (\\r\\n, \\x1a)",
          get(_wf) == b"A\r\nB\n\x1a" and _seeks == [3, 0])
    check("chunk files are opened with O_BINARY where the OS has it (Windows), O_TRUNC, write-only",
          _gm._OPEN_FLAGS & getattr(os, "O_BINARY", 0) == getattr(os, "O_BINARY", 0)
          and _gm._OPEN_FLAGS & os.O_TRUNC and _gm._OPEN_FLAGS & os.O_WRONLY)
    _real_os = _gm.os
    _gm.os = types.SimpleNamespace(name="nt", path=ntpath)
    try:
        _lp = _gm._long_path("C:\\Users\\x\\" + "deep\\" * 60 + "f.pck")
        _lu = _gm._long_path("\\\\server\\share\\" + "deep\\" * 60 + "f.pck")
        _ls = _gm._long_path("C:\\games\\f.pck")
    finally:
        _gm.os = _real_os
    check("long Windows paths get the \\\\?\\ prefix (drive and UNC), short ones and POSIX are untouched",
          _lp.startswith("\\\\?\\C:\\Users\\x\\deep\\") and _lu.startswith("\\\\?\\UNC\\server\\share\\")
          and _ls == "C:\\games\\f.pck" and _gm._long_path("/x" * 200) == "/x" * 200)

    # plan(): sizes from the manifests only, no chunk downloaded
    _n0 = _chunk_reqs()
    _pl = _gm.plan("7.0.0", _gm.resolve_audio("English"))
    check("GenshinManager.plan(): version, files and total from build metadata, no chunk fetched, "
          "videos excluded by default",
          _pl["version"] == "7.0.0" and set(_pl["jobs"]) == set(_EXP)
          and _pl["total"] == sum(len(_GF[c][p]) for c in _GF for p in _GF[c] if p in _EXP)
          and _chunk_reqs() == _n0)

    # the whole GenshinManager download with os.pwrite removed (the Windows branch) -> md5s
    _seeks = []
    del os.pwrite
    os.lseek = lambda fd, off, how: (_seeks.append(off), _lseek(fd, off, how))[1]
    try:
        _gout = os.path.join(T, "gm-win")
        with contextlib.redirect_stdout(io.StringIO()) as _gbuf:
            _grc = _gm.main(["-v=7.0.0", "-a=English", "--yes", "--chunk-workers=3", _gout])
    finally:
        os.pwrite, os.lseek = _pw, _lseek
    _got = {p: md5(get(os.path.join(_gout, *p.split("/")))) for p in _EXP
            if os.path.isfile(os.path.join(_gout, *p.split("/")))}
    check("GenshinManager download without os.pwrite (Windows branch): every file's md5 matches",
          _grc == 0 and _got == _EXP and "ALL FILES VERIFIED OK" in _gbuf.getvalue())
    check("... multi-chunk file written at non-zero offsets through lseek",
          fake_sophon.CHUNK in _seeks and 2 * fake_sophon.CHUNK in _seeks)
    check("... binary data with \\n, \\r\\n, \\x1a, \\x00 byte-exact; videos skipped; receipt written",
          get(os.path.join(_gout, "GenshinImpact.exe")) == _GF["game"]["GenshinImpact.exe"]
          and b"\r\n\x1a\n" in get(os.path.join(_gout, "GenshinImpact.exe"))
          and get(os.path.join(_gout, "GenshinImpact_Data", "StreamingAssets", "text_like.txt"))
          == b"line1\nline2\r\nend\n\x1a tail"
          and not os.path.exists(os.path.join(_gout, "GenshinImpact_Data", "StreamingAssets", "VideoAssets"))
          and json.load(open(os.path.join(_gout, ".GenshinManager.json")))["finished"] is True)
    check("... the final message is plain ASCII (a cp1252 pipe on Windows can't print a check mark)",
          "[OK] Genshin Impact 7.0.0 is ready" in _gbuf.getvalue())


    def _dl_cli(lib, *extra, stdin=subprocess.DEVNULL):
        r = subprocess.run([sys.executable, "-I", ENTRY, "download", lib, "-v", "7.0.0", "-a", "English",
                            *extra], capture_output=True, text=True, stdin=stdin, timeout=300)
        return r.returncode, r.stdout + r.stderr


    def _dl_pty(lib, answer):
        """`download` on a pseudo-terminal: wait for the prompt, type the answer."""
        m, s_ = pty.openpty()
        p = subprocess.Popen([sys.executable, "-I", ENTRY, "download", lib, "-v", "7.0.0", "-a", "English"],
                             stdin=s_, stdout=s_, stderr=s_, close_fds=True)
        os.close(s_)
        buf, sent, end = b"", False, time.time() + 300
        while time.time() < end:
            r, _, _ = select.select([m], [], [], 0.5)
            if r:
                try:
                    d = os.read(m, 65536)
                except OSError:
                    d = b""
                if not d:
                    break
                buf += d
                if not sent and b"Continue? [y/N]" in buf:
                    os.write(m, answer.encode() + b"\n")
                    sent = True
            elif p.poll() is not None:
                break
        p.wait(60)
        os.close(m)
        return p.returncode, buf.decode("utf-8", "replace")


    _L1 = os.path.join(T, "off-cli")
    _n0 = _chunk_reqs()
    rc, o = _dl_cli(_L1)
    check("CLI download without --yes on a non-terminal: size + free space shown, aborted with a hint, "
          "no chunk fetched, nothing created",
          rc != 0 and "Continue? [y/N] -> no" in o and "size:" in o and "free space:" in o
          and "pass --yes" in o and _chunk_reqs() == _n0 and not os.path.exists(os.path.join(_L1, "7.0.0")))
    rc, o = _dl_pty(_L1, "n")
    check("CLI download on a terminal: asks 'Continue? [y/N]' after size + free space; 'n' aborts",
          rc != 0 and "Continue? [y/N]" in o and "free space:" in o and "download cancelled" in o
          and _chunk_reqs() == _n0)
    rc, o = _dl_pty(_L1, "y")
    check("... 'y' downloads: install verified, md5s match the fake CDN, config.ini written",
          rc == 0 and _chunk_reqs() > _n0 and all(md5(get(os.path.join(_L1, "7.0.0", *p.split("/")))) == h
                                                  for p, h in _EXP.items())
          and "game_version=7.0.0" in get(os.path.join(_L1, "7.0.0", "config.ini")).decode())
    _L2 = os.path.join(T, "off-cli-yes")
    rc, o = _dl_cli(_L2, "--yes")
    check("CLI download --yes: no question, size + free space still shown, verified install",
          rc == 0 and "Continue?" not in o and "free space:" in o and "0 missing, 0 bad" in o
          and verify.verify_game(os.path.join(_L2, "7.0.0")).good)
    rc, o = _dl_cli(_L2, "--yes")
    check("CLI download --yes again (resume/repair): the size line counts what is already there",
          rc == 0 and "already here" in o)

    # free space: refused up front (even with --yes) unless force; the GUI gets a dialog with both
    _du = shutil.disk_usage
    shutil.disk_usage = lambda p_: shutil._ntuple_diskusage(10 ** 9, 10 ** 9 - 1000, 1000)
    _n0 = _chunk_reqs()
    try:
        _e = err_of(official.download_official, "7.0.0", ["English"], os.path.join(T, "off-small"), yes=True)
        _ok_forced = False
        with contextlib.redirect_stdout(io.StringIO()) as _fb:
            _vd, _ = official.download_official("7.0.0", ["English"], os.path.join(T, "off-forced"),
                                                yes=True, force=True)
            _ok_forced = verify.verify_game(_vd).good
    finally:
        shutil.disk_usage = _du
    check("official download refused up front when the disk is too small (--yes too); --force offered",
          "not enough free space" in _e and "--force" in _e and not os.path.exists(os.path.join(T, "off-small")))
    check("... --force downloads anyway (with a warning)", _ok_forced and "WARNING: --force" in _fb.getvalue())
    _jg = _ctl.Job("dl", official.download_official, "7.0.0", ["English"], os.path.join(T, "off-gui")).start()
    _req, _evs, _end = None, [], time.time() + 120
    while _req is None and time.time() < _end and not _jg.done.is_set():
        for ev in _jg.poll():
            _evs.append(ev)
            if ev[0] == "confirm":
                _req = ev[1]
        time.sleep(0.05)
    _n0 = _chunk_reqs()
    if _req is not None:
        _ctl.Job.answer(_req, False)
    _jg.wait(60)
    check("GUI download job: confirmation dialog with size + free space before any chunk; "
          "'Cancel' -> nothing downloaded",
          _req is not None and "free space:" in _req.details and "size:" in _req.details
          and _req.labels == ("Download", "Cancel") and not _jg.ok and "cancelled" in (_jg.error or "")
          and _chunk_reqs() == _n0 and not os.path.exists(os.path.join(T, "off-gui", "7.0.0")))
    import builtins as _bi
    _stdin, _input = sys.stdin, _bi.input
    sys.stdin = types.SimpleNamespace(isatty=lambda: True)      # Windows: `< NUL` claims to be a tty


    def _eof(*a_):
        raise EOFError


    _bi.input = _eof
    try:
        with contextlib.redirect_stdout(io.StringIO()) as _eb:
            _ans = common.confirm("Continue?")
    finally:
        sys.stdin, _bi.input = _stdin, _input
    check("confirm: a 'terminal' that hits EOF (Windows `< NUL`) -> No, with the --yes hint",
          _ans is False and "pass --yes" in _eb.getvalue())
    _fs.stop()
    if _api_before is None:
        os.environ.pop("GIPSL_SOPHON_API", None)
    else:
        os.environ["GIPSL_SOPHON_API"] = _api_before
    official._gm_mod = None

# ---- forgejo -> GitHub mirror fallback (local file:// "mirror", unreachable primary)
from gipsl import steps as _fb
_g = lambda *a, cwd=None: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                                         text=True).stdout.strip()
_old = (_fb.PRIMARY_HOST, _fb.MIRROR_BASE)
check("fallback: mapping (case-insens., .git, other host/owner)",
      _fb.candidate_urls("https://GIT.wyrd.games/Oroborius/GI-PS-Launcher.git")
      == [("https://GIT.wyrd.games/Oroborius/GI-PS-Launcher.git", False),
          ("https://github.com/Oroborius/GI-PS-Launcher", True)]
      and len(_fb.candidate_urls("https://git.wyrd.games/oroborius/X")) == 2
      and len(_fb.candidate_urls("https://git.wyrd.games/other/X")) == 1
      and len(_fb.candidate_urls("https://example.com/oroborius/X")) == 1)
check("fallback: conn errors vs real errors",
      all(_fb.is_conn_error(x) for x in (
          "fatal: unable to access 'https://x/': Could not resolve host: x",
          "fatal: unable to access 'https://x/': Failed to connect to x port 443: Connection refused",
          "fatal: unable to access 'https://x/': Operation timed out",
          "fatal: unable to access 'https://x/': SSL certificate problem",
          "fatal: unable to access 'https://x/': The requested URL returned error: 502"))
      and not any(_fb.is_conn_error(x) for x in (
          "fatal: couldn't find remote ref refs/heads/nope",
          "fatal: unable to access 'https://x/': The requested URL returned error: 404",
          "remote: Repository not found.", "", None)))
_sha = "ab" * 20
check("fallback: sha -> fj tag only for 40-hex on the mirror",
      _fb.mirror_ref(_sha.upper(), True) == "refs/tags/fj/" + _sha
      and _fb.mirror_ref(_sha, False) == _sha and _fb.mirror_ref("main", True) == "main"
      and _fb.mirror_ref("abc1234", True) == "abc1234" and _fb.mirror_ref(None, True) is None)
_mir = os.path.join(T, "fbmirrors"); _wk = os.path.join(T, "fbwork")
os.makedirs(_mir); os.makedirs(_wk)
_g("init", "-q", "-b", "main", cwd=_wk)
open(os.path.join(_wk, "patcher.cfg"), "w").write("hello\n")
_g("add", ".", cwd=_wk)
_g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "m", cwd=_wk)
_mc = _g("rev-parse", "HEAD", cwd=_wk)
_g("tag", "fj/" + _sha, cwd=_wk)
_g("clone", "-q", "--bare", _wk, os.path.join(_mir, "Fb"))
_fb.PRIMARY_HOST, _fb.MIRROR_BASE = "127.0.0.1:9", "file://" + _mir
_u = "https://127.0.0.1:9/oroborius/Fb.git"
try:
    with contextlib.redirect_stdout(io.StringIO()):
        _t, _c = _fb.git_peek_file(_u, _sha, "patcher.cfg", os.path.join(T, "fbpeek"))
    check("fallback: peek by forgejo sha -> mirror tag, returns forgejo sha", _t == "hello\n" and _c == _sha)
    with contextlib.redirect_stdout(io.StringIO()):
        _t, _c = _fb.git_peek_file(_u, "main", "patcher.cfg", os.path.join(T, "fbpeek2"))
    check("fallback: peek by branch -> pinned id mapped to forgejo sha", _t == "hello\n" and _c == _sha)
    with contextlib.redirect_stdout(io.StringIO()):
        _c = _fb.git_fetch(_u, _sha, os.path.join(T, "fbfetch"), "t")
    check("fallback: git_fetch by sha", _c == _sha and os.path.isfile(os.path.join(T, "fbfetch", "patcher.cfg")))
    with contextlib.redirect_stdout(io.StringIO()):
        _c = _fb.git_fetch(_u, "main", os.path.join(T, "fbfetch2"), "t")
    check("fallback: git_fetch by branch", _c == _sha)
    with contextlib.redirect_stdout(io.StringIO()):
        _c = _fb.git_clone_full(_u, os.path.join(T, "fbclone"), None, _sha)
    check("fallback: git_clone_full pinned forgejo sha", _c == _sha
          and _g("rev-parse", "HEAD", cwd=os.path.join(T, "fbclone")) == _mc)
    check("fallback: missing ref on the mirror stays an error",
          dies(_fb.git_fetch, _u, "nope-branch", os.path.join(T, "fbfetch3"), "t")
          and dies(_fb.git_fetch, _u, "cd" * 20, os.path.join(T, "fbfetch4"), "t"))
finally:
    _fb.PRIMARY_HOST, _fb.MIRROR_BASE = _old

BUILD = os.path.join(APP, "build")
check("build/: PyInstaller spec present", os.path.isfile(os.path.join(BUILD, "gi-ps-launcher.spec")))

if __name__ == "__main__" and os.environ.get("GIPSL_V3_PART") != "1":
    exec(open(os.path.join(HERE, "test_v3_live.py")).read())
    exec(open(os.path.join(HERE, "test_v32.py")).read())        # 3.2: content hash, pack, fixes
shutil.rmtree(T, ignore_errors=True)
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
