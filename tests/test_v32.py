# 3.2 features, exec'd at the end of test_v3.py inside its namespace (check, T, FIX, put, get, md5,
# sha, make_game, cli_run, http_serve, err_of, dies, make_repo, PCFG, ...). Local only: temp dirs,
# file:// git repos, a local http.server mirror; never the real game, HOME, 8088/27017/27018/443.
import re
from gipsl import contenthash as CH, pack as PK, runtime_linux as RTL
from gipsl.verify import VerifyError

V = os.path.join(T, "v32")
os.makedirs(V)
CACHE = os.path.join(V, "hcache")


def snap(root):
    """{rel: (size, mtime_ns, sha256)} of every file + the set of dirs (never-modified proof)."""
    out = {}
    for r, ds, fs in os.walk(root):
        for d in ds:
            out[os.path.relpath(os.path.join(r, d), root) + "/"] = "D"
        for f in fs:
            p = os.path.join(r, f)
            s = os.stat(p)
            out[os.path.relpath(p, root)] = (s.st_size, s.st_mtime_ns, sha(get(p)))
    return out


def quietly(fn, *a, **k):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        return fn(*a, **k), buf.getvalue()


JUNK = {"config.ini": b"[general]\ngame_version=7.0.0\n", ".GenshinManager.json": b"{}",
        "lunagc-launch.cfg": b"x", "upload_err.log": b"log", "GenshinImpact_Data/output_log.log": b"l",
        "GenshinImpact_Data/Persistent/ctable.dat": b"p" * 50,
        "GenshinImpact_Data/webCaches/2.54.0.0/LOG": b"w",
        "GenshinImpact_Data/SDKCaches/HoYoPass/ABC/HYPass_2": b"account",
        "crash_2026.dmp": b"d", "GenshinImpact.dxvk-cache": b"shader",
        "HoYoKProtect.sys.700.bak": b"b", "mhypbase.dll.aslr-orig": b"o",
        "GenshinImpact_Data/Plugins/Astrolabe.dll.orig.7.0.0": b"rot", "foo.tmp": b"t",
        ".gipsl/state.json": b'{"files": {}}'}

# ================================================================= 1. canonical content hash
G1 = make_game(os.path.join(V, "g1", "7.0.0"), langs=("English", "Japanese"))
os.remove(os.path.join(G1, "config.ini"))
bare = CH.compute_full(G1)
for rel, b in JUNK.items():
    put(os.path.join(G1, rel), b)
r1 = CH.compute_full(G1, CACHE)
r1b = CH.compute_full(G1)
check("hash: deterministic (same result twice, with and without the md5 cache)",
      r1["content_hash"] == r1b["content_hash"] and r1["audio"] == r1b["audio"])
check("hash: excluded files (launcher records, Persistent/, webCaches/, SDKCaches/, logs, dumps, "
      "dxvk cache, *.bak/*.orig*/-orig backups, .gipsl/) change nothing and are not 'modified'",
      r1["content_hash"] == bare["content_hash"] and r1["modified"] is False
      and r1["content_files"] == bare["content_files"])
copy = os.path.join(V, "elsewhere", "copy of game")
shutil.copytree(G1, copy)
check("hash: independent of the install's location", CH.compute_full(copy)["content_hash"] == r1["content_hash"])
tbl = {"b/x.dat": (3, md5(b"abc")), "a.exe": (2, md5(b"zz"))}
want = "sha256:" + sha(f"a.exe\t2\t{md5(b'zz')}\nb/x.dat\t3\t{md5(b'abc')}\n".encode())
check("hash: definition = sha256 over sorted '<rel>\\t<size>\\t<md5>\\n' lines", CH.digest(tbl) == want)
check("hash: format sha256:<64 hex> + files count", re.fullmatch(r"sha256:[0-9a-f]{64}", r1["content_hash"])
      and r1["content_files"] == 5)
check("hash: voice-overs have their own hashes (English, Japanese), not in the game hash",
      sorted(r1["audio"]) == ["English", "Japanese"] and r1["audio"]["English"] != r1["audio"]["Japanese"]
      and not any("AudioAssets/English" in p for p in r1["modified_paths"]))
os.remove(os.path.join(G1, "Audio_Japanese_pkg_version"))
shutil.rmtree(os.path.join(G1, "GenshinImpact_Data/StreamingAssets/AudioAssets/Japanese"))
check("hash: removing a voice-over leaves the game hash alone",
      CH.compute_full(G1, CACHE)["content_hash"] == r1["content_hash"])
for rel in ("GenshinImpact_Data/StreamingAssets/Persistent/plugindelayed.config",
            "GenshinImpact_Data/upload_crash.exe", "GenshinImpact_Data/StreamingAssets/AudioAssets/BeyondUGC/b.pck",
            "GenshinImpact_Data/Plugins/crashreport.exe", "HoYoKProtect.sys", "mhypbase.dll"):
    check(f"hash: HoYo file not excluded: {rel}", not CH.excluded(rel) and CH.component_of(rel) == "game")
REAL_PV = os.environ.get("GIPSL_REAL_PKG_VERSION", "")   # optional: path to a real pkg_version
if os.path.isfile(REAL_PV):                          # read-only; skipped on other machines
    names = [json.loads(l)["remoteName"] for l in open(REAL_PV, encoding="utf-8") if l.strip()]
    check(f"hash: no path listed in the real 7.0.0 pkg_version is excluded ({len(names)} checked)",
          names and not [n for n in names if CH.excluded(n)])

# ================================================================= 2. fast path == full scan
for vids in (False, True):
    Gf = make_game(os.path.join(V, f"fast{int(vids)}", "7.0.0"), langs=("English", "Japanese"), videos=vids)
    for rel, b in JUNK.items():
        put(os.path.join(Gf, rel), b)
    fast, full = CH.from_pkg_version(Gf), CH.compute_full(Gf)
    check(f"fast path (pkg_version only) == full scan for an unmodified install (videos={vids})",
          fast["content_hash"] == full["content_hash"] and fast["audio"] == full["audio"]
          and fast["content_files"] == full["content_files"] and full["modified"] is False
          and fast["videos"] == full["videos"] and (full["videos"] is not None) == vids)
try:
    CH.from_pkg_version(os.path.join(V, "elsewhere"))
    nopv = False
except VerifyError:
    nopv = True
check("fast path: no pkg_version -> VerifyError", nopv)

# ================================================================= 3. patched == stock
G3 = make_game(os.path.join(V, "g3", "7.0.0"))
h_stock = CH.compute_full(G3)["content_hash"]
PATCHED = b"PATCHED 127.0.0.1:8088 " * 40
pf = os.path.join(V, "patchfile.dll")
put(pf, PATCHED)
ADDED = os.path.join(V, "added.dll")
put(ADDED, b"NEW FILE BY PATCH")
DLLREL = "GenshinImpact_Data/Plugins/Astrolabe.dll"
quietly(patchstate.ensure_state, G3, "src1", [
    {"dest": DLLREL, "src": pf, "sha256": sha(PATCHED)},
    {"dest": "GenshinImpact_Data/Plugins/extra.dll", "src": ADDED, "sha256": sha(get(ADDED))}])
r3 = CH.compute_full(G3, CACHE)
check("patched by a profile (.gipsl/stock) hashes as stock; the patch-added file is not counted; "
      "not 'modified'", get(os.path.join(G3, DLLREL)) == PATCHED and r3["content_hash"] == h_stock
      and r3["modified"] is False and any(DLLREL in s for s in r3["substituted"]))
GL = make_game(os.path.join(V, "legacy", "7.0.0"))
h_gl = CH.from_pkg_version(GL)["content_hash"]            # (make_game data differs per install)
stock_b = get(os.path.join(GL, DLLREL))
put(os.path.join(GL, DLLREL + ".orig"), stock_b)
put(os.path.join(GL, DLLREL), PATCHED)
put(os.path.join(GL, ".gipsl", "state.json"), json.dumps(
    {"files": {DLLREL: {"added": False, "profile": "x", "sha256": sha(PATCHED)}}, "profile": "x"}))
rl = CH.compute_full(GL)
check("legacy in-place patch (<dll>.orig + state.json, like the real 7.0.0 install) hashes as stock",
      rl["content_hash"] == h_gl and rl["modified"] is False
      and any(".orig" in s for s in rl["substituted"]))
os.remove(os.path.join(GL, ".gipsl", "state.json"))
check("legacy .orig without state.json: patch marker in the live DLL -> stock counted",
      CH.compute_full(GL)["content_hash"] == h_gl)
put(os.path.join(GL, DLLREL + ".orig"), b"not the stock dll")
rl2 = CH.compute_full(GL)
check("a .orig that does not match pkg_version is NOT trusted (patched DLL counted, modified)",
      rl2["content_hash"] != h_gl and rl2["modified"] is True)

# ================================================================= 4. modified detection
GM = make_game(os.path.join(V, "gm", "7.0.0"))
fast_m = CH.from_pkg_version(GM)["content_hash"]
p_ = os.path.join(GM, "GenshinImpact_Data/data.unity3d")
b_ = bytearray(get(p_)); b_[10] ^= 0xFF; put(p_, bytes(b_))
put(os.path.join(GM, "GenshinImpact_Data/mods/extra.txt"), b"mod")
os.remove(os.path.join(GM, "GenshinImpact_Data/Managed/Metadata/global-metadata.dat"))
rm_ = CH.compute_full(GM, CACHE)
check("modified: changed (same size), added and missing files are listed; hash differs from the "
      "pkg_version fast path", rm_["modified"] is True and rm_["content_hash"] != fast_m
      and "changed  GenshinImpact_Data/data.unity3d" in rm_["modified_paths"]
      and "added    GenshinImpact_Data/mods/extra.txt" in rm_["modified_paths"]
      and "missing  GenshinImpact_Data/Managed/Metadata/global-metadata.dat" in rm_["modified_paths"])
before_cache = snap(GM)
cnt = {"n": 0}
_real_md5 = CH.md5_file
CH.md5_file = lambda p: (cnt.__setitem__("n", cnt["n"] + 1), _real_md5(p))[1]
try:
    again = CH.compute_full(GM, CACHE)
finally:
    CH.md5_file = _real_md5
check("md5 cache (size + mtime): an unchanged install is not read again", cnt["n"] == 0
      and again["content_hash"] == rm_["content_hash"])
check("md5 cache lives outside the game; the game dir is not written to", snap(GM) == before_cache
      and os.listdir(CACHE))
check("md5 cache inside the game dir refused", "inside the game" in err_of(CH.compute_full, GM,
                                                                           os.path.join(GM, "c")))

# ================================================================= 5. pack for mirror
G5 = make_game(os.path.join(V, "lib5", "7.0.0"), langs=("English", "Japanese"))
for rel, b in JUNK.items():
    put(os.path.join(G5, rel), b)
quietly(patchstate.ensure_state, G5, "src1", [{"dest": DLLREL, "src": pf, "sha256": sha(PATCHED)}])
g5_before = snap(G5)
h5 = CH.compute_full(G5)
for out_, why in ((os.path.join(G5, "packed"), "inside the game"), (os.path.dirname(G5), "contains the game"),
                  (G5, "the game itself")):
    try:
        quietly(PK.pack_for_mirror, G5, out_)
        refused = False
    except PK.PackError as e:
        refused = "must not contain each other" in str(e)
    check(f"pack refuses an output folder {why}", refused and snap(G5) == g5_before)
rc, o = cli_run("pack", G5, os.path.join(G5, "out"))
check("CLI pack refuses OUT inside GAME", rc != 0 and "must not contain each other" in o
      and snap(G5) == g5_before)
rc, o = cli_run("pack", G5, os.path.join(V, "maint", "7.0.0"), "--delete-source")
check("--delete-source without --i-understand-this-deletes-the-game refused, game intact",
      rc != 0 and "i-understand-this-deletes-the-game" in o and snap(G5) == g5_before)
OUTR = os.path.join(V, "packed")
check("default output folder = sibling <game parent>/packed", PK.default_out_root(G5)
      == os.path.join(os.path.dirname(G5), "packed"))
rc, o = cli_run("pack", G5, OUTR, "--chunk", "1K", "--level", "1", "--languages", "English")
O5 = os.path.join(OUTR, "7.0.0")
check("CLI pack GAME OUT_ROOT -> OUT_ROOT/<ver>/ (version detected), ok", rc == 0 and os.path.isdir(O5))
check("pack never changes or deletes anything in the game (patched install included)",
      snap(G5) == g5_before)
c5 = cfg.parse_asset_cfg(get(os.path.join(O5, "gameassets.cfg")).decode(), "c5")
check("pack writes gameassets.cfg schema 3: content_hash = the game's (patched DLL counted as stock), "
      "files, modified=false, audio_hash for the packed voice-over only",
      c5["schema"] == 3 and c5["content_hash"] == h5["content_hash"]
      and h5["content_hash"] == CH.from_pkg_version(G5)["content_hash"]
      and c5["content_files"] == h5["content_files"] and c5["modified"] is False
      and c5["audio_hash"] == {"English": h5["audio"]["English"]} and c5["languages"] == ["English"])
listing = {}
for s_ in ("game", "audio-English"):
    for n_, _, _ in cfg.parse_index(get(os.path.join(O5, s_, "INDEX")).decode(), s_):
        listing.update(PK.pack_archive_listing(os.path.join(O5, s_, n_)))
check("packed files = the hashed set: no launcher state, caches, logs, backups or account data",
      not [k for k in listing if CH.excluded(k)] and "GenshinImpact.exe" in listing
      and not any("SDKCaches" in k or k.endswith((".log", ".bak")) or ".gipsl" in k for k in listing))
check("voice-overs not selected are not packed", not os.path.exists(os.path.join(O5, "audio-Japanese"))
      and not any("AudioAssets/Japanese" in k for k in listing))
import subprocess as _sp
_x = os.path.join(V, "x5")
for s_ in ("game",):
    for n_, _, _ in cfg.parse_index(get(os.path.join(O5, s_, "INDEX")).decode(), s_):
        _sp.run([common.sevenzip(), "x", "-y", f"-o{_x}", os.path.join(O5, s_, n_)], stdout=_sp.DEVNULL)
check("the patched DLL is packed as its verified STOCK copy",
      get(os.path.join(_x, DLLREL)) == get(os.path.join(G5, ".gipsl", "stock", DLLREL))
      and get(os.path.join(G5, DLLREL)) == PATCHED)
check("pack output: PACKING.txt (how to host), CONTENT.txt, SHA256SUMS; no .plan/.lock left "
      "(they hold local paths)", all(os.path.isfile(os.path.join(O5, f)) for f in
                                     ("PACKING.txt", "CONTENT.txt", "SHA256SUMS", "gameassets.cfg"))
      and "static HTTPS host" in get(os.path.join(O5, "PACKING.txt")).decode()
      and not os.path.exists(os.path.join(O5, ".plan")) and not os.path.exists(os.path.join(O5, ".lock"))
      and h5["content_hash"] in get(os.path.join(O5, "CONTENT.txt")).decode())
ix5 = cfg.parse_root_index(get(os.path.join(OUTR, "gameassets-index.cfg")).decode(), "ix5")
check("root index (schema 2) lists content_hash + modified per version",
      "schema = 2" in get(os.path.join(OUTR, "gameassets-index.cfg")).decode()
      and ix5[0]["content_hash"] == h5["content_hash"] and ix5[0]["modified"] is False)
# modified install -> modified mirror
GMOD = make_game(os.path.join(V, "libmod", "7.0.0"))
p_ = os.path.join(GMOD, "GenshinImpact_Data/data.unity3d")
b_ = bytearray(get(p_)); b_[3] ^= 1; put(p_, bytes(b_))
put(os.path.join(GMOD, "GenshinImpact_Data/mods/m.txt"), b"mod")
hmod = CH.compute_full(GMOD)
OUTM = os.path.join(V, "packedmod")
(resm, om) = quietly(PK.pack_for_mirror, GMOD, OUTM, None, 0, 2048)
cm = cfg.parse_asset_cfg(get(os.path.join(OUTM, "7.0.0", "gameassets.cfg")).decode(), "cm")
check("a modified install packs as a modified mirror (modified = true, its own hash, differing "
      "paths in CONTENT.txt)", cm["modified"] is True and cm["content_hash"] == hmod["content_hash"]
      and "changed  GenshinImpact_Data/data.unity3d" in get(os.path.join(OUTM, "7.0.0", "CONTENT.txt")).decode())
# resume after a cancel/failure: finished chunks are kept
OUTC = os.path.join(V, "packedcancel")
_real7 = PK.run_7z
calls7 = {"n": 0}


def _fail_third(*a, **k):
    calls7["n"] += 1
    if calls7["n"] == 3:
        raise common.LauncherError("cancelled")
    return _real7(*a, **k)


PK.run_7z = _fail_third
try:
    quietly(PK.pack_for_mirror, G5, OUTC, None, 0, 1024, ["English"])
    stopped = False
except SystemExit:
    stopped = True
finally:
    PK.run_7z = _real7
done_before = len([f for f in os.listdir(os.path.join(OUTC, "7.0.0", ".plan", "game")) if f.endswith(".done")])
calls7["n"] = 0
PK.run_7z = lambda *a, **k: (calls7.__setitem__("n", calls7["n"] + 1), _real7(*a, **k))[1]
try:
    (resc, oc) = quietly(PK.pack_for_mirror, G5, OUTC, None, 0, 1024, ["English"])
finally:
    PK.run_7z = _real7
nchunks = len(cfg.parse_index(get(os.path.join(OUTC, "7.0.0", "game", "INDEX")).decode(), "game")) + \
    len(cfg.parse_index(get(os.path.join(OUTC, "7.0.0", "audio-English", "INDEX")).decode(), "audio-English"))
check("pack: a cancelled run stops cleanly; packing again resumes (finished chunks skipped)",
      stopped and done_before >= 1 and "resuming with existing plan" in oc
      and resc["content"]["content_hash"] == h5["content_hash"] and calls7["n"] < nchunks + 1
      and snap(G5) == g5_before)
# maintenance path still works with both flags (on a throwaway copy)
GDEL = os.path.join(V, "del", "7.0.0")
shutil.copytree(make_game(os.path.join(V, "delsrc", "7.0.0")), GDEL)
rc, o = cli_run("pack", GDEL, os.path.join(V, "maint2", "7.0.0"), "--delete-source",
                "--i-understand-this-deletes-the-game", "--min-free", "0")
check("mirror maintenance: --delete-source + the explicit second flag still works (deletes the "
      "packed sources)", rc == 0 and not os.path.exists(os.path.join(GDEL, "GenshinImpact.exe")))
rc, o = cli_run("pack", G5, os.path.join(V, "maint3", "7.0.0"), "--delete-source",
                "--i-understand-this-deletes-the-game", "--min-free", "0")
check("--delete-source refuses a patched source (stock copies would be packed)", rc != 0
      and "patched" in o and snap(G5) == g5_before)

# ================================================================= 6. schema 3 cfg + compat
H1, H2 = "sha256:" + "a" * 64, "sha256:" + "b" * 64
r3c = cfg.render_asset_cfg("7.0.0", "global", "chunked-7z", [("game", 1, 10), ("audio-English", 1, 5)],
                           "x", "cd" * 16, {"content_hash": H1, "content_files": 7, "modified": True,
                                            "audio": {"English": H2}})
p3 = cfg.parse_asset_cfg(r3c, "r3")
check("schema 3 round-trip: content_hash, content_files, modified, audio_hash:English, pkg_version_md5",
      "schema = 3" in r3c and "audio_hash:English = " + H2 in r3c and p3["content_hash"] == H1
      and p3["content_files"] == 7 and p3["modified"] is True and p3["audio_hash"] == {"English": H2}
      and p3["pkg_version_md5"] == "cd" * 16)
check("schema 3: bad content_hash refused", dies(cfg.parse_asset_cfg, r3c.replace(H1, "sha256:xyz"), "x"))
check("schema 3: audio_hash for a language the mirror lacks refused",
      dies(cfg.parse_asset_cfg, r3c.replace("audio_hash:English", "audio_hash:Korean"), "x"))
check("schema 3: content_files/modified without content_hash refused",
      dies(cfg.parse_asset_cfg, r3c.replace("content_hash = " + H1 + "\n", ""), "x"))
check("schema 3: modified must be true/false", dies(cfg.parse_asset_cfg, r3c.replace("modified = true", "modified = yes"), "x"))
check("schema 2 cfg with content_hash refused (unknown key)", dies(cfg.parse_asset_cfg,
      r3c.replace("schema = 3", "schema = 2"), "x"))
check("schema 1 and 2 still load (no hashes)", cfg.parse_asset_cfg(A1, "a1")["content_hash"] is None
      and cfg.parse_asset_cfg(A2, "a2")["content_hash"] is None)
IX3 = cfg.render_root_index([{"version": "7.0.0", "languages": ["English"], "total_size": 15,
                              "content_hash": H1, "modified": False}])
check("root index schema 2 round-trip (content_hash + modified)",
      cfg.parse_root_index(IX3, "i")[0]["content_hash"] == H1 and cfg.parse_root_index(IX3, "i")[0]["modified"] is False)
check("root index schema 1 with content_hash refused", dies(cfg.parse_root_index, IX3.replace("schema = 2", "schema = 1"), "x"))
PCH = PC.replace("schema = 1", "schema = 2") + f"\n[client:7.0.0]\ncontent_hash = {H1}, {H2}\n"
ch_ = cfg.load_patch_cfg(None, PCH)
check("patcher.cfg [client:X] content_hash (comma list), fingerprint optional",
      ch_["content_hashes"] == {"7.0.0": [H1, H2]} and ch_["clients"]["7.0.0"] == [])
check("patcher.cfg: bad content_hash refused", dies(cfg.load_patch_cfg, None, PCH.replace(H2, "md5:12")))
check("patcher.cfg: [client:X] with neither fingerprint nor content_hash refused",
      dies(cfg.load_patch_cfg, None, PC.replace("schema = 1", "schema = 2") + "\n[client:7.0.0]\n"))

# ================================================================= 7. index listing + download verify
hp5, port5 = http_serve(OUTR)
hpm, portm = http_serve(OUTM)
try:
    lv = mirror.list_mirror_versions(f"http://127.0.0.1:{port5}/")
    check("mirror listing carries content_hash + modified", lv[0]["content_hash"] == h5["content_hash"]
          and lv[0]["modified"] is False)
    st32 = settings.Settings()
    st32.add_mirror(f"http://127.0.0.1:{port5}/", "Wyrd")
    st32.set_mirror_versions(f"http://127.0.0.1:{port5}/", lv)
    st32.add_mirror(f"http://127.0.0.1:{portm}/", "Mods")
    st32.set_mirror_versions(f"http://127.0.0.1:{portm}/", mirror.list_mirror_versions(f"http://127.0.0.1:{portm}/"))
    from gipsl.controller import Controller
    labels = [e["label"] for e in Controller(st32).version_entries() if e["source"] == "mirror"]
    check("version dropdown: '7.0.0  (mirror Wyrd, official files)' / '(mirror Mods, modified)'",
          "7.0.0  (mirror Wyrd, official files)" in labels and "7.0.0  (mirror Mods, modified)" in labels)
    DL = os.path.join(V, "dl1")
    (res_, od) = quietly(mirror.download_custom, f"http://127.0.0.1:{port5}/", "7.0.0", "English", DL,
                         yes=True, settings=st32)
    gd = os.path.join(DL, "7.0.0")
    rec_ = CH.recorded(st32, gd)
    check("download from a schema-3 mirror: content hash verified + recorded in the library entry",
          "content hash OK" in od and rec_ and rec_["content_hash"] == h5["content_hash"]
          and rec_["verified"] is True and rec_["modified"] is False)
    st32.update(library=DL)
    check("... and shown in the library list (content hash + official/modified)",
          any(e["path"] == gd and e["content_hash"] == h5["content_hash"] and e["modified"] is False
              for e in library.scan(st32)))
    cnt["n"] = 0
    CH.md5_file = lambda p: (cnt.__setitem__("n", cnt["n"] + 1), _real_md5(p))[1]
    try:
        r_after = CH.compute(st32, gd)
    finally:
        CH.md5_file = _real_md5
    check("after the verified download the md5 cache is seeded (the next hash check reads nothing)",
          cnt["n"] == 0 and r_after["content_hash"] == h5["content_hash"])
    # corrupt: a cfg whose content_hash does not match what the chunks hold
    BAD = os.path.join(V, "badroot")
    shutil.copytree(OUTR, BAD)
    cp_ = os.path.join(BAD, "7.0.0", "gameassets.cfg")
    put(cp_, get(cp_).decode().replace(h5["content_hash"], H1))
    hpb, portb = http_serve(BAD)
    try:
        e_ = err_of(mirror.download_custom, f"http://127.0.0.1:{portb}/7.0.0/", "7.0.0", "English",
                    os.path.join(V, "dl2"), yes=True, settings=st32)
    finally:
        hpb.terminate(); hpb.wait(10)
    check("download whose files don't match the cfg's content_hash -> error (corrupt), not recorded",
          "content hash mismatch" in e_ and not (CH.recorded(st32, os.path.join(V, "dl2", "7.0.0")) or {}).get("verified"))
    (res_, odm) = quietly(mirror.download_custom, f"http://127.0.0.1:{portm}/", "7.0.0", "none",
                          os.path.join(V, "dl3"), yes=True, settings=st32)
    check("download from a MODIFIED mirror: pkg_version differences are expected; the content hash "
          "is the check (passes)", "content hash OK" in odm and "modified mirror" in odm)
finally:
    hp5.terminate(); hp5.wait(10)
    hpm.terminate(); hpm.wait(10)

# ================================================================= 8. patch-side warning (CLI)
GW = make_game(os.path.join(V, "gw", "7.0.0"))
hw = CH.compute_full(GW)["content_hash"]
stw = settings.Settings()
w_none = profiles.hash_mismatch(stw, "P", [], GW, "7.0.0")
w_ok = profiles.hash_mismatch(stw, "P", [H1, hw], GW, "7.0.0")
w_bad = profiles.hash_mismatch(stw, "ProLinux", [H1], GW, "7.0.0")
check("hash check: no hash listed -> no warning; a listed hash matches -> no warning",
      w_none is None and w_ok is None)
check("hash check: mismatch -> clear warning text (game hash, official/modified, patch, version, "
      "expected)", w_bad and "don't match what ProLinux expects for 7.0.0" in w_bad
      and CH.short(hw) in w_bad and CH.short(H1) in w_bad and "official files" in w_bad
      and "It may not work" in w_bad)
e_ = err_of(profiles.confirm_hashes, stw, "ProLinux", [H1], GW, "7.0.0", False)
check("CLI (no terminal, no --yes): mismatch stops with a printed WARNING and the --yes hint",
      "pass --yes" in e_)
(okw, ow) = quietly(profiles.confirm_hashes, stw, "ProLinux", [H1], GW, "7.0.0", True)
check("CLI --yes: warning printed, continues", okw is True and "WARNING" in ow and "--yes" in ow)
(okm, om_) = quietly(profiles.confirm_hashes, stw, "ProLinux", [hw], GW, "7.0.0", False)
check("CLI: matching hash -> continues without a warning", okm is True and "WARNING" not in om_)
for ans in (True, False):
    asked = []
    common.set_ctx(common.JobContext(log=lambda m: None,
                                     confirm=lambda t, d, lb=None: asked.append((t, d, lb)) or ans))
    try:
        res_w = err_of(profiles.confirm_hashes, stw, "ProLinux", [H1], GW, "7.0.0", False)
    finally:
        common.set_ctx(None)
    check(f"GUI: mismatch -> Continue/Cancel dialog with the warning; answer {ans}",
          asked and asked[0][2] == ("Continue anyway", "Cancel") and "It may not work" in asked[0][1]
          and (res_w == "" if ans else "don't match" in res_w))

# launch / install / server build paths with a patch source that lists hashes
www2, wport2 = http_serve(os.path.join(FIX, "www"))
try:
    PCFGH = PCFG.replace(f"http://127.0.0.1:{wport}/", f"http://127.0.0.1:{wport2}/") \
        + f"content_hash = {H1}\n"
    prh_url, _ = make_repo("prh", os.path.join(FIX, "repo-pr"), {"patcher.cfg": PCFGH})
    LIBW = os.path.join(V, "libw")
    stw.update(library=LIBW, listen=f"127.0.0.1:{common.free_port()}")
    GWL = make_game(os.path.join(LIBW, "7.0.0"))
    hwl = CH.compute_full(GWL)["content_hash"]
    pidh = profiles.add_source(stw, prh_url, None, "hashed", GWL, "7.0.0")
    check("patch source records the cfg's content hashes", stw.get_patch(pidh)["content_hashes"] == {"7.0.0": [H1]})
    e_ = err_of(profiles.install_source, stw, pidh, GWL, "7.0.0", "linux", False)
    check("install (CLI, no --yes): content-hash WARNING stops it before anything is built",
          "pass --yes" in e_ and not os.path.exists(os.path.join(stw.patch_dir(pidh), "patch")))
    (oki, oi) = quietly(profiles.install_source, stw, pidh, GWL, "7.0.0", "linux", True)
    check("install --yes: warning printed, installed", oki and "WARNING: This game's files" in oi
          and stw.get_patch(pidh)["status"] == "installed")
    r_ = stw.get_patch(pidh); r_["linux"]["secsrv_port"] = common.free_port(); stw.put_patch(pidh, r_)
    rc, o = cli_run("run", "-v", "7.0.0", "--patch", pidh, "--dry-run", "--no-start-server")
    check("CLI run (no --yes): warning + refused", rc != 0 and "don't match what" in o and "--yes" in o)
    rc, o = cli_run("run", "-v", "7.0.0", "--patch", pidh, "--dry-run", "--no-start-server", "--yes")
    check("CLI run --yes: warning printed, launched (dry run)", rc == 0 and "WARNING" in o and "dry run" in o)
    rc, o = cli_run("run", "-v", "7.0.0", "--patch", pidh, "--dry-run", "--no-start-server", "--hash-ok")
    check("GUI child (--hash-ok: the preflight asked already): no second check", rc == 0
          and "don't match" not in o)
    r_ = stw.get_patch(pidh); r_["content_hashes"] = {"7.0.0": [H2, hwl]}; stw.put_patch(pidh, r_)
    rc, o = cli_run("run", "-v", "7.0.0", "--patch", pidh, "--dry-run", "--no-start-server")
    check("CLI run: one of the listed hashes matches -> no warning (patched game counted as stock)",
          rc == 0 and "matches what" in o and "WARNING: This game" not in o)
    r_ = stw.get_patch(pidh); r_["content_hashes"] = {}; stw.put_patch(pidh, r_)
    rc, o = cli_run("run", "-v", "7.0.0", "--patch", pidh, "--dry-run", "--no-start-server")
    check("CLI run: no hash listed -> no check at all", rc == 0 and "content hash" not in o)
    r_ = stw.get_patch(pidh); r_["content_hashes"] = {"7.0.0": [H1]}; stw.put_patch(pidh, r_)
    asked = []
    common.set_ctx(common.JobContext(log=lambda m: None,
                                     confirm=lambda t, d, lb=None: asked.append(t) or False))
    try:
        e_ = err_of(L.preflight, stw, "7.0.0", pidh, None, "linux")
    finally:
        common.set_ctx(None)
    check("GUI Launch preflight: the warning dialog; Cancel stops the launch",
          asked == ["Game files don't match the patch"] and "don't match" in e_)
    e_ = err_of(LS.build_server, stw, pidh, None, False, None, "linux", GWL, "7.0.0")
    check("server build for a game: content-hash warning (CLI without --yes stops)", "pass --yes" in e_)
    rc, o = cli_run("hash", GWL)
    check("CLI hash GAME: prints the content hash + the patcher.cfg line", rc == 0
          and f"content_hash = {hwl}" in o and "[client:<version>]" in o)
    rc, o = cli_run("hash", GWL, "--fast")
    check("CLI hash --fast (pkg_version only)", rc == 0 and "content_hash = sha256:" in o)
finally:
    www2.terminate(); www2.wait(10)

# ================================================================= 9. existing runner / prefix offer
FH = os.path.join(V, "fakehome")
AG = os.path.join(FH, ".local", "share", "anime-game-launcher")
put(os.path.join(AG, "runners", "dwproton-11", "files", "bin", "wine"), "#!/bin/sh\necho wine\n")
os.chmod(os.path.join(AG, "runners", "dwproton-11", "files", "bin", "wine"), 0o755)
put(os.path.join(AG, "runners", "system-wine", "bin", "wine"), "#!/bin/sh\necho wine\n")
os.chmod(os.path.join(AG, "runners", "system-wine", "bin", "wine"), 0o755)
armw = os.path.join(FH, ".steam", "root", "compatibilitytools.d", "Proton-arm64", "files", "bin", "wine")
put(armw, b"\x7fELF\x02\x01\x01" + b"\0" * 11 + (0xB7).to_bytes(2, "little") + b"\0" * 40)
os.chmod(armw, 0o755)
put(os.path.join(AG, "prefix", "system.reg"), "x")
put(os.path.join(AG, "game_prefix", "system.reg"), "x")
put(os.path.join(AG, "game_prefix", "drive_c", "windows", "system32", "steam.exe"), "x")
put(os.path.join(AG, "config.json"), json.dumps({"game": {"wine": {
    "builds": os.path.join(AG, "runners"), "selected": "system-wine", "prefix": os.path.join(AG, "prefix")}}}))
stw2 = settings.Settings(os.path.join(V, "s2", "settings.json"))
rs_, ps_ = RTL.find_runtimes(stw2, home=FH)
import platform as _pf
check("runtime search: Proton-layout runner (<dir>/files) found and ranked first; foreign-arch "
      "(arm64) Proton skipped", rs_ and rs_[0][0] == os.path.join(AG, "runners", "dwproton-11", "files")
      and any(r == os.path.join(AG, "runners", "system-wine") for r, _ in rs_)
      and (not any("arm64" in r for r, _ in rs_) or _pf.machine().lower() in ("aarch64", "arm64")))
check("runtime search: prefix with system32/steam.exe (the launch chain needs it) ranked first",
      ps_ and ps_[0][0] == os.path.join(AG, "game_prefix") and len(ps_) == 2)
LX = {"runner_url": "https://example.invalid/r.tar.gz", "runner_sha256": "0" * 64, "runner_dir": "r"}
os.environ["GIPSL_RUNTIME_SEARCH_HOME"] = FH
try:
    (rp, cl) = quietly(profiles.choose_runtime, stw2, "x", LX)
    check("install (CLI): runner download needed + existing found -> existing used by default, said so",
          rp[0] == os.path.join(AG, "runners", "dwproton-11", "files") and rp[1] == os.path.join(AG, "game_prefix")
          and "--fresh-runtime" in cl)
    check("install --fresh-runtime: the cfg runner is downloaded instead",
          profiles.choose_runtime(stw2, "x", LX, fresh=True)[:2] == ("", ""))
    check("install --runner/--prefix: used as given",
          profiles.choose_runtime(stw2, "x", LX, "/r", "/p")[:2] == ("/r", "/p"))
    for ans in (True, False):
        asked = []
        common.set_ctx(common.JobContext(log=lambda m: None,
                                         confirm=lambda t, d, lb=None: asked.append((t, d, lb)) or ans))
        try:
            got = profiles.choose_runtime(stw2, "x", LX)
        finally:
            common.set_ctx(None)
        check(f"install (GUI): 'Use existing runner X and prefix Y? / Download fresh' dialog -> {ans}",
              asked and asked[0][2] == ("Use existing", "Download fresh") and "dwproton-11" in asked[0][1]
              and "game_prefix" in asked[0][1]
              and (got[:2] == (os.path.join(AG, "runners", "dwproton-11", "files"), os.path.join(AG, "game_prefix"))
                   if ans else got[:2] == ("", "")))
    stw2.update(linux={"runner": "/set/runner", "prefix": "/set/prefix"})
    check("Settings overrides still win (no question)", profiles.choose_runtime(stw2, "x", LX)[:2]
          == ("/set/runner", "/set/prefix"))
finally:
    os.environ["GIPSL_RUNTIME_SEARCH_HOME"] = os.path.join(T, "home")

# ================================================================= 10. existing server database
S10 = os.path.join(V, "srv10", "server")
put(os.path.join(S10, "LunaGC-7.0.jar"), "jar")
put(os.path.join(S10, "resources", "x"), "r")
P10 = common.free_port()
put(os.path.join(S10, "config.json"), json.dumps({"databaseInfo": {"server": {"connectionUri": f"mongodb://127.0.0.1:{P10}"}}}))
st10 = settings.Settings(os.path.join(V, "s10", "settings.json"))
check("add existing: no database found -> refused (asks), never a silent new DB",
      "--mongo-new-db" in err_of(LS.add_existing, st10, S10))
check("add existing: a non-MongoDB folder as --mongo-dbpath refused",
      "not a MongoDB data dir" in err_of(LS.add_existing, st10, S10, mongo_dbpath=os.path.join(V, "srv10")))
put(os.path.join(V, "srv10", "mongodb-data", "WiredTiger"), "x")
put(os.path.join(V, "srv10", "data2", "WiredTiger.wt"), "x")
(sid10, o10) = quietly(LS.add_existing, st10, S10, "s10")
check("add existing: <server>/../mongodb-data detected and stored",
      st10.get_server(sid10)["mongo_dbpath"] == os.path.join(V, "srv10", "mongodb-data"))
quietly(LS.set_db, st10, sid10, os.path.join(V, "srv10", "data2"))
check("set-db: another data dir chosen", st10.get_server(sid10)["mongo_dbpath"] == os.path.join(V, "srv10", "data2"))
quietly(LS.set_db, st10, sid10, None, True)
check("set-db --mongo-new-db: explicit new DB", st10.get_server(sid10)["mongo_new_db"] is True
      and st10.get_server(sid10)["mongo_dbpath"] is None)
r10 = st10.get_server(sid10)
r10.pop("mongo_dbpath"); r10.pop("mongo_new_db")              # a record from 3.1.1
st10.put_server(sid10, r10)
(_, o10b) = quietly(LS.ensure_db_choice, st10, sid10)
check("3.1.1 record (no database choice): the server's own data dir is detected and saved before "
      "start", st10.get_server(sid10)["mongo_dbpath"] == os.path.join(V, "srv10", "mongodb-data")
      and "saved" in o10b)
_coop = ["server", "game", "gameOptions", "questing", "coop"]
_cq0 = [v for p, v in LS.server_spec(st10, sid10)["config_set"] if list(p) == _coop]
_rec = dict(st10.get_server(sid10))
st10.put_server(sid10, dict(_rec, coop_quests=True))
_cq1 = [v for p, v in LS.server_spec(st10, sid10)["config_set"] if list(p) == _coop]
st10.put_server(sid10, _rec)
check("Seamless Co-op: never set leaves the config alone, the checkbox writes questing.coop",
      _cq0 == [] and _cq1 == [True])
_loot = ["server", "game", "gameOptions", "questing", "sharedLoot"]
_sl = []
for _v in (None, True, False):
    st10.put_server(sid10, dict(_rec, shared_loot=_v))
    _sl.append([v for p, v in LS.server_spec(st10, sid10)["config_set"] if list(p) == _loot])
st10.put_server(sid10, _rec)
check("Shared Loot: never set leaves the config alone, the checkbox writes questing.sharedLoot",
      _sl == [[], [True], [False]])
_hq = []
for _v in (None, True, False):
    st10.put_server(sid10, dict(_rec, host_quests=_v))
    _hq.append([v for p, v in LS.server_spec(st10, sid10)["config_set"] if p[-1] == "hostQuests"])
st10.put_server(sid10, _rec)
check("Show each other's quests: never set leaves the config alone, the checkbox writes questing.hostQuests",
      _hq == [[], [True], [False]])
_ft = []
for _v in (None, True, False):
    st10.put_server(sid10, dict(_rec, full_teams=_v))
    _ft.append([v for p, v in LS.server_spec(st10, sid10)["config_set"] if p[-1] == "fullTeams"])
st10.put_server(sid10, _rec)
check("Full teams: never set leaves the config alone, the checkbox writes questing.fullTeams",
      _ft == [[], [True], [False]])
spec10 = dict(LS.server_spec(st10, sid10), mongo_dbpath=None, mongo_new_db=False)
check("server: an existing server without a database choice never gets an empty mongod",
      "never starts an empty database" in err_of(server.ensure_mongo, spec10)
      and not os.path.exists(os.path.join(spec10["mongo_dir"], "data")))
rc, o = cli_run("server", "set-db", "nope")
check("CLI server set-db needs --mongo-dbpath or --mongo-new-db", rc != 0 and "set-db" in o)

# ================================================================= 11. Windows-report fixes
from gipsl import steps as STEPS, deps as DEPS
from gipsl.controller import Controller as _Ctl
# --- 11.1 one job per patch source / server (controller) ---------------------------------
_c11 = _Ctl(stw)
_gate = threading.Event()
_j1 = _c11.run_job("install p", lambda: _gate.wait(10), locks=("patch:p",))
e_ = err_of(_c11.run_job, "build server from p", lambda: None, locks=("patch:p", "build:p"))
check("GUI jobs: a second job on the same patch source is refused while the first runs "
      "(the 'Build server during clone' race)", "busy" in e_ and "install p" in e_
      and _c11.busy_with("patch:p") == "install p")
_j2 = _c11.run_job("other", lambda: 1, locks=("patch:q",))
_j2.wait(5)
check("... other patch sources are not blocked", _j2.ok)
_gate.set(); _j1.wait(10)
time.sleep(0.05)
_j3 = _c11.run_job("build server from p", lambda: 2, locks=("patch:p",))
_j3.wait(5)
check("... and once it finished the next job runs", _j3.ok and _c11.busy_with("patch:p") is None)
# --- 11.2 on-disk lock (CLI + GUI processes) ----------------------------------------------
_sl = subprocess.Popen(["sleep", "60"])
_lockd = os.path.join(stw.patch_dir(pidh), ".busy-patch")
os.makedirs(_lockd)
put(os.path.join(_lockd, "owner"), f"{_sl.pid} install")
rc, o = cli_run("patch-source", "install", pidh, "-v", "7.0.0", "-y")
e2 = err_of(LS.build_server, stw, pidh, None, True, None, "linux")
check("CLI/other process: install and build refused while another process holds the patch "
      "source ('busy ... pid')", rc != 0 and "busy" in o and str(_sl.pid) in o and "busy" in e2)
_sl.kill(); _sl.wait()
put(os.path.join(_lockd, "owner"), f"{_sl.pid} install")          # now a dead pid: stale
with common.ResourceLock(stw.patch_dir(pidh), "test", "patch source"):
    _took = os.path.isfile(os.path.join(_lockd, "owner")) and \
        get(os.path.join(_lockd, "owner")).decode().startswith(str(os.getpid()))
check("a stale lock (dead pid) is taken over; released afterwards", _took and not os.path.exists(_lockd))
# --- 11.3 build needs an installed (cloned) patch source ---------------------------------
_r = stw.get_patch(pidh); _saved = _r["status"]; _r["status"] = "added"; stw.put_patch(pidh, _r)
check("build server from a patch source that is not installed yet: refused clearly",
      "not installed yet" in err_of(LS.build_server, stw, pidh, None, True, None, "linux"))
_r["status"] = _saved; stw.put_patch(pidh, _r)
# --- 11.4 failed removals abort, naming the holders (Windows simulated) ------------------
_held = os.path.join(V, "held")
put(os.path.join(_held, ".git", "objects", "pack", "tmp_pack_x"), "x")
_real_rm, _real_rh = common.rmtree, common.run_hidden
common.rmtree = lambda p: None                      # "WinError 32": nothing could be deleted
common.run_hidden = lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, stdout=
    '"java.exe","4242","Console","1","500 K"\n"git.exe","77","Console","1","5 K"\n"notepad.exe","9","C","1","1 K"\n')
_real_os = os.name
os.name = "nt"
try:
    e_ = err_of(common.remove_or_die, _held, "the server checkout")
finally:
    os.name = _real_os
    common.rmtree, common.run_hidden = _real_rm, _real_rh
check("a removal that leaves files ABORTS with 'files are still in use' + the processes that "
      "typically hold them (tasklist)", "still in use" in e_ and "java.exe (pid 4242)" in e_
      and "git.exe (pid 77)" in e_ and "notepad" not in e_ and "tmp_pack_x" in e_)
# --- 11.5 git_fetch over an existing / half-made dir -------------------------------------
_gf = os.path.join(V, "gf", "server")
put(os.path.join(_gf, "old.txt"), "old")
put(os.path.join(V, "gf", "server.gipsl-new", ".git", "shallow.lock"), "x")
(c_, _) = quietly(STEPS.git_fetch, srv_url, "7.0", _gf)
check("git_fetch replaces an existing dir and a leftover half fetch (no FileExistsError)",
      len(c_) == 40 and not os.path.exists(os.path.join(_gf, "old.txt"))
      and not os.path.exists(os.path.join(V, "gf", "server.gipsl-new"))
      and os.path.isdir(os.path.join(_gf, ".git")))
check("our checkouts use core.autocrlf=false (patch files keep their line endings)",
      subprocess.run(["git", "-C", _gf, "config", "core.autocrlf"], capture_output=True,
                     text=True).stdout.strip() == "false" and "core.autocrlf=false" in STEPS.GIT_CFG)
common.rmtree = lambda p: None
try:
    put(os.path.join(_gf, "locked.txt"), "x")
    e_ = err_of(STEPS.git_fetch, srv_url, "7.0", _gf)
finally:
    common.rmtree = _real_rm
check("git_fetch: when the old dir can't be removed it stops (no half-deleted dir, no crash)",
      "still in use" in e_ and os.path.isfile(os.path.join(_gf, "locked.txt")))
# --- 11.6 Git LFS -------------------------------------------------------------------------
_lfsrc = os.path.join(V, "lfs-src")
put(os.path.join(_lfsrc, ".gitattributes"), "*.json filter=lfs diff=lfs merge=lfs -text\n")
put(os.path.join(_lfsrc, "TextMap", "TextMapEN.json"),
    "version https://git-lfs.github.com/spec/v1\noid sha256:" + "a" * 64 + "\nsize 12345\n")
put(os.path.join(_lfsrc, "small.txt"), "not lfs")
lfs_url, _ = make_repo("lfs", _lfsrc)
_lfsbin = os.path.join(V, "lfsbin")
put(os.path.join(_lfsbin, "git-lfs"), """#!/bin/sh
case "$1" in
  version) echo "git-lfs/9.9.9 (fake)";;
  install) exit 0;;
  pull) [ -n "$FAKE_LFS_NOOP" ] && exit 0
        echo "Downloading LFS objects: 100% (1/1), 12 KB | 1 MB/s, done." >&2
        grep -rl --exclude-dir=.git "^version https://git-lfs" . | while read f; do echo '{"real": 1}' > "$f"; done;;
esac
""")
os.chmod(os.path.join(_lfsbin, "git-lfs"), 0o755)
check("LFS: a repo whose .gitattributes uses filter=lfs is detected; pointer files are found",
      STEPS.uses_lfs(_lfsrc) and STEPS.lfs_pointers(_lfsrc) == ["TextMap/TextMapEN.json"])
if not DEPS.is_ok("git-lfs")[0]:
    e_ = err_of(STEPS.git_fetch, lfs_url, None, os.path.join(V, "lfs1"))
    check("LFS: git-lfs missing -> stops with the install offer/hint (never a server built "
          "from pointer files)", "Git LFS" in e_ and "required" in e_)
_path0 = os.environ["PATH"]
os.environ["PATH"] = _lfsbin + os.pathsep + _path0
_gcg = os.environ.get("GIT_CONFIG_GLOBAL")
os.environ["GIT_CONFIG_GLOBAL"] = os.devnull    # a global `git lfs install` would run the fake as a filter
try:
    (c_, ol) = quietly(STEPS.git_fetch, lfs_url, None, os.path.join(V, "lfs2"), "resources")
    check("LFS: git lfs install --local + pull; real files afterwards, progress lines handled",
          get(os.path.join(V, "lfs2", "TextMap", "TextMapEN.json")) == b'{"real": 1}\n'
          and "Git LFS files downloaded" in ol)
    os.environ["FAKE_LFS_NOOP"] = "1"
    e_ = err_of(STEPS.git_fetch, lfs_url, None, os.path.join(V, "lfs3"), "resources")
    check("LFS: pointer files left after the pull -> clear failure naming them",
          "still pointer files" in e_ and "TextMapEN.json" in e_)
finally:
    os.environ["PATH"] = _path0
    os.environ.pop("FAKE_LFS_NOOP", None)
    os.environ.pop("GIT_CONFIG_GLOBAL", None)
    if _gcg is not None:
        os.environ["GIT_CONFIG_GLOBAL"] = _gcg
check("deps: git-lfs is a known dependency (winget GitHub.GitLFS / git-lfs packages)",
      DEPS.DEPS["git-lfs"]["winget"] == "GitHub.GitLFS" and "git-lfs" in DEPS.DEPS["git-lfs"]["pkgs"]["pacman"])
# 3.10.1: Windows installs without winget; nothing Linux-only listed there; git before git-lfs
_osname, _ensured = os.name, []
_real = DEPS.is_ok, DEPS.install_portable, DEPS.options, DEPS._refresh_windows_path
_have = set()
try:
    DEPS.is_ok = lambda n, java=None: (n in _have and (n != "git-lfs" or "git" in _have), n)
    DEPS.install_portable = lambda kind, d, java=None: (_ensured.append(kind), _have.add(kind))
    DEPS.options = lambda n, java=None: [("portable", "portable", n), ("page", "page", "http://x/")]
    quietly(DEPS.ensure, ["git-lfs", "7z"], V, None, True)
    check("deps: git-lfs without git installs git first, never falls through to the web page",
          _ensured == ["git", "git-lfs", "7z"])
    DEPS._refresh_windows_path = lambda: _have.add("curl")
    check("deps: programs installed while the launcher is open are found by the next check",
          DEPS.missing(["curl"]) == [])
    DEPS.os.name = "nt"
    _rel = DEPS.relevant()
finally:
    DEPS.os.name = _osname
    DEPS.is_ok, DEPS.install_portable, DEPS.options, DEPS._refresh_windows_path = _real
check("deps: Windows does not list gcc/openssl/rsync; Linux does",
      not {"gcc", "openssl", "rsync"} & set(_rel) and {"gcc", "openssl", "rsync"} <= set(DEPS.relevant())
      and _rel.index("git") < _rel.index("git-lfs"))
# --- 11.7 {python}, --internal runpy, gradle ---------------------------------------------
_vals = {"repo": "/r", "server": "/s", "stage": "/st", "game": "/g", "install": "/i", "tools": "/t"}
f1 = STEPS.fill("python3 bin/remove-openstates.py {repo}/x", _vals, "linux")
f2 = STEPS.fill("{python} bin/x.py", _vals, "linux")
check("cfg steps: {python} and a leading python3 run the launcher's own interpreter (from source: "
      "sys.executable)", f1.startswith(shlex_q(sys.executable) + " bin/remove-openstates.py") if
      (shlex_q := __import__("shlex").quote) else False)
check("... {python} placeholder", f2 == shlex_q(sys.executable) + " bin/x.py")
_real_frozen, _real_exe = common.frozen, sys.executable
common.frozen = lambda: True
sys.executable = r"C:\Games\GI-PS-Launcher\gi-ps-launcher.exe"
os.name = "nt"
try:
    fw = STEPS.fill("python3 {repo}/bin/remove-openstates.py --in x", dict(_vals, repo=r"C:\p\repo"), "windows")
    fg = STEPS.fill("./gradlew jar", _vals, "windows")
finally:
    os.name = _real_os
    common.frozen, sys.executable = _real_frozen, _real_exe
check("Windows frozen: `python3 script` -> the launcher exe `--internal runpy script` (no python3 needed)",
      fw == '"C:\\Games\\GI-PS-Launcher\\gi-ps-launcher.exe" --internal runpy "C:\\p\\repo"/bin/remove-openstates.py --in x')
check("Windows: ./gradlew -> gradlew (gradlew.bat via cmd) with --no-daemon --console=plain",
      fg == "gradlew jar --no-daemon --console=plain")
check("Linux: gradle steps also get --no-daemon (+ --console=plain, 3.2.2); GRADLE_OPTS disables "
      "the daemon", STEPS.fill("./gradlew jar", _vals, "linux") == "./gradlew jar --no-daemon --console=plain"
      and STEPS.fill("./gradlew jar --no-daemon", _vals, "linux") == "./gradlew jar --no-daemon --console=plain"
      and STEPS.fill("./gradlew jar --console=rich", _vals, "linux") == "./gradlew jar --console=rich --no-daemon"
      and "-Dorg.gradle.daemon=false" in STEPS.step_env()["GRADLE_OPTS"]
      and STEPS.fill("cp build.gradle x", _vals, "linux") == "cp build.gradle x")
_rp = os.path.join(V, "rp")
put(os.path.join(_rp, "helper.py"), "VALUE = 'sibling ok'\n")
put(os.path.join(_rp, "s.py"), "import sys, helper\nprint('ARGS', sys.argv[1:], helper.VALUE, __name__)\nsys.exit(3)\n")
rc, o = cli_run("--internal", "runpy", "-I", os.path.join(_rp, "s.py"), "a", "b c")
check("--internal runpy SCRIPT ARGS: runs it like `python SCRIPT` (argv, sibling imports, "
      "__main__, exit code)", rc == 3 and "ARGS ['a', 'b c'] sibling ok __main__" in o)
# gradlew.bat under the Windows simulation: what is run, and the daemon stop after a failure
_gw = os.path.join(V, "gwbuild")
put(os.path.join(_gw, "gradlew.bat"), "@echo off\r\n")
_ran, _hid = [], []
_real_sr, _real_srh = STEPS.stream_run, STEPS.run_hidden


def _fake_sr(line, label="", on_line=None, **kw):
    _ran.append((line, kw))
    for i in range(1, 61):
        on_line and on_line(f"gradle output {i}")
    return 1


STEPS.stream_run = _fake_sr
STEPS.run_hidden = lambda cmd, **k: _hid.append(cmd) or subprocess.CompletedProcess(cmd, 0)
os.name = "nt"
try:
    e_ = err_of(STEPS.run_steps, ["./gradlew jar"], _gw, _vals, "windows", "server")
finally:
    os.name = _real_os
    STEPS.stream_run, STEPS.run_hidden = _real_sr, _real_srh
check("Windows: the gradle step runs `gradlew jar --no-daemon --console=plain` in the dir with "
      "gradlew.bat (shell), daemon disabled in its env",
      _ran and _ran[0][0] == "gradlew jar --no-daemon --console=plain"
      and _ran[0][1]["shell"] and _ran[0][1]["cwd"] == _gw
      and "-Dorg.gradle.daemon=false" in _ran[0][1]["env"]["GRADLE_OPTS"])
check("... after the failure the gradle daemon is stopped (cmd /c gradlew.bat --stop)",
      any(c[:2] == ["cmd", "/c"] and c[2].endswith("gradlew.bat") and c[3] == "--stop" for c in _hid))
check("a failed step's error shows its last 30 output lines", "gradle output 60" in e_
      and "gradle output 31" in e_ and "gradle output 30\n" not in e_ and "last 30 lines" in e_)
_seen = []
common.set_ctx(common.JobContext(log=lambda m: _seen.append(m)))
try:
    e_ = err_of(STEPS.run_steps, ["sh -c 'for i in $(seq 1 45); do echo out$i; done; exit 4'"], V,
                _vals, "linux", "server")
finally:
    common.set_ctx(None)
check("real step: every output line goes to the job log (and launcher.log); failure = exit + tail",
      any("out1" == m.split()[-1] for m in _seen) and "out45" in e_ and "exit 4" in e_)
# --- 11.8 Windows: Store python alias, taskkill ------------------------------------------
check("deps: the Microsoft Store python3.exe alias (WindowsApps) is not a Python",
      DEPS.is_store_alias(r"C:\Users\t\AppData\Local\Microsoft\WindowsApps\python3.EXE")
      and not DEPS.is_store_alias(r"C:\Python313\python.exe"))
_real_which = shutil.which
shutil.which = lambda n, *a, **k: r"C:\Users\t\AppData\Local\Microsoft\WindowsApps\python3.EXE"
try:
    _rpy = DEPS.real_python()
finally:
    shutil.which = _real_which
check("... real_python() skips it", _rpy is None)
common.frozen = lambda: True
try:
    _pyok = DEPS.is_ok("python")
finally:
    common.frozen = _real_frozen
check("deps: frozen launcher: python is built in (--internal runpy), never 'missing'", _pyok[0])
_tk = []
common.run_hidden = lambda cmd, **k: _tk.append(cmd)
try:
    common.kill_tree_windows(1234)
finally:
    common.run_hidden = _real_rh
check("Windows cancel kills the whole tree (taskkill /T /F /PID)", _tk == [["taskkill", "/T", "/F", "/PID", "1234"]])
# --- 11.9 failed/cancelled install + build leave a retryable/removable state --------------
prf_url, _ = make_repo("prf", os.path.join(FIX, "repo-pr"), {"patcher.cfg": PCFG.replace(
    "build = python3 bin/make-wine-patch.py", "build = sh -c 'echo boom-step; exit 7' ; python3 bin/make-wine-patch.py")})
pidf = profiles.add_source(stw, prf_url, None, "failing", GWL, "7.0.0")
e_ = err_of(profiles.install_source, stw, pidf, GWL, "7.0.0", "linux", True)
rf = stw.get_patch(pidf)
check("a failed first install: status 'failed' + the error (with the step's last lines) kept",
      "boom-step" in e_ and rf["status"] == "failed" and "boom-step" in rf["last_error"]
      and not os.path.exists(os.path.join(stw.patch_dir(pidf), ".busy-patch")))
(_, orm) = quietly(profiles.remove_source, stw, pidf, [])
check("... Remove works after a failure (everything of it deleted)", pidf not in stw.patch_sources()
      and not os.path.exists(stw.patch_dir(pidf)))
_r = stw.get_patch(pidh)
_r["server_cfg"] = dict(_r["server_cfg"], build=["sh -c 'echo gradle-broke; exit 5'"])
stw.put_patch(pidh, _r)
e_ = err_of(LS.build_server, stw, pidh, None, True, None, "linux")
_bs = [k for k, r in stw.servers().items() if r.get("source") == pidh]
check("a failed server build: the server is listed as 'build failed' with the reason (not a "
      "half state), lock released", "gradle-broke" in e_ and _bs
      and LS.refresh(stw, _bs[0])["status"] == "build failed"
      and not os.path.exists(os.path.join(stw.server_home(_bs[0]), ".busy-server")))
(_, orm) = quietly(LS.remove_server, stw, _bs[0])
check("... Remove works after a failed build (checkout, stage, logs gone)", _bs[0] not in stw.servers()
      and not os.path.exists(os.path.join(stw.server_home(_bs[0]), "server")))
# --- 11.10 no-game state is quiet; mongod is offered ---------------------------------------
_lib0 = os.path.join(V, "lib-nover")
put(os.path.join(_lib0, "7.0.0", "GenshinImpact.exe"), "x")          # mid-download: no version
_flogs = []
_real_flog = common.flog
common.flog = lambda m, lvl=20: _flogs.append(m)
_st0 = settings.Settings(os.path.join(V, "s0", "settings.json"))
_st0.update(library=_lib0)
_buf = io.StringIO()
try:
    with contextlib.redirect_stderr(_buf), contextlib.redirect_stdout(_buf):
        _sc = [library.scan(_st0) for _ in range(3)]
finally:
    common.flog = _real_flog
check("UI refreshes with an install whose version is unknown (mid-download): no ERROR logged, "
      "listed", bool(_sc[0]) and _sc[0][0]["version"] in ("7.0.0", "?"))
check("... nothing in launcher.log / stderr", not any("ERROR" in m for m in _flogs)
      and "ERROR" not in _buf.getvalue())
_real_chk = DEPS.CHECKS["mongod"]
DEPS.CHECKS["mongod"] = lambda: (False, "no mongod on PATH")
_asked = []
common.set_ctx(common.JobContext(log=lambda m: None,
                                 confirm=lambda t, d, lb=None: _asked.append((t, d)) or False))
try:
    S11 = os.path.join(V, "srv11")
    put(os.path.join(S11, "LunaGC-7.0.jar"), "jar")
    put(os.path.join(S11, "resources", "x"), "r")
    put(os.path.join(S11, "config.json"), json.dumps({"databaseInfo": {"server": {
        "connectionUri": f"mongodb://127.0.0.1:{common.free_port()}"}}}))
    _sid11 = quietly(LS.add_existing, _st0, S11, "s11", None, 25, None, None, True)[0]
    e_ = err_of(L.start_local_server, _st0, _sid11, 5)
finally:
    common.set_ctx(None)
    DEPS.CHECKS["mongod"] = _real_chk
check("Start server without mongod: the portable MongoDB download is offered (first option), "
      "not a bare failure", _asked and "MongoDB" in _asked[0][0] and "portable" in _asked[0][1]
      and "MongoDB" in e_)

# ================================================================= 12. review follow-ups
GS = make_game(os.path.join(V, "gshot", "7.0.0"))
hs0 = CH.compute_full(GS)
put(os.path.join(GS, "ScreenShot", "20261118.png"), b"png")
hs1 = CH.compute_full(GS)
check("in-game screenshots (<game>/ScreenShot/) neither change the hash nor make it 'modified'",
      hs1["content_hash"] == hs0["content_hash"] and hs1["modified"] is False)
put(os.path.join(GS, "GenshinImpact_Data/mods/x.txt"), b"m")
wm = profiles.hash_mismatch(stw, "ProLinux", [H1], GS, "7.0.0")
check("the hash warning names what differs from pkg_version (diagnosable false positives)",
      "GenshinImpact_Data/mods/x.txt (added)" in wm)
_lines = []
_logs = []
common.set_ctx(common.JobContext(log=lambda m: _logs.append(m),
                                 progress=lambda d, t, l="": _lines.append((d, l))))
_fakegit = os.path.join(V, "fakegit")
put(os.path.join(_fakegit, "git"), "#!/bin/sh\nprintf 'remote: Counting objects:  10%% (1/10)\\rremote: Counting objects: 100%% (10/10), done.\\nremote: Compressing objects:  50%% (5/10)\\rReceiving objects:  42%% (42/100), 1.00 MiB | 2 MiB/s\\rReceiving objects: 100%% (100/100), done.\\nremote: Total 100 (delta 0)\\n'\n")
os.chmod(os.path.join(_fakegit, "git"), 0o755)
os.environ["PATH"] = _fakegit + os.pathsep + _path0
try:
    rc_, tail_ = STEPS.git_progress(V, ["fetch"], "resources")
finally:
    os.environ["PATH"] = _path0
    common.set_ctx(None)
check("git progress: 'remote: Counting/Compressing objects' and 'Receiving objects' lines move "
      "the progress instead of flooding the log", rc_ == 0 and (42, "resources: receiving objects") in _lines
      and any(l == "resources: counting objects" for _, l in _lines)
      and any("Total 100" in m for m in _logs))
check("git progress (3.2.2): the \\r spam is collapsed — only the LAST line of each phase is "
      "logged, once, in order", [m for m in _logs if "objects" in m] == [
          "resources: remote: Counting objects: 100% (10/10), done.",
          "resources: remote: Compressing objects:  50% (5/10)",
          "resources: Receiving objects: 100% (100/100), done."])
OUTL = os.path.join(V, "packedlock")
os.makedirs(os.path.join(OUTL, "7.0.0", ".lock"))
put(os.path.join(OUTL, "7.0.0", ".lock", "pid"), "999999")       # a crashed run's lock
(resl, ol_) = quietly(PK.pack_for_mirror, GS, OUTL, None, 0, 1 << 20)
check("pack: a lock left by a crashed run (dead pid) is taken over — Resume just works",
      resl["content"]["content_hash"] == CH.compute_full(GS)["content_hash"] and "taking over" in ol_)
_sl = subprocess.Popen(["sleep", "30"])
os.makedirs(os.path.join(OUTL, "7.0.0", ".lock"))
put(os.path.join(OUTL, "7.0.0", ".lock", "pid"), str(_sl.pid))
try:
    quietly(PK.pack_for_mirror, GS, OUTL, None, 0, 1 << 20)
    _refused = False
except PK.PackError as e:
    _refused = "another pack run" in str(e)
_sl.kill(); _sl.wait()
check("... but a live pack run's lock is respected", _refused)
