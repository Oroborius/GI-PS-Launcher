"""Mods (gipsl/mods.py): d3dx.ini patching, archive install safety, enable/disable naming,
GameBanana parsing, mods.json. No network. Run: python3 -I tests/test_mods.py"""
import contextlib, io, json, os, shutil, sys, tempfile, zipfile
import queue, threading, urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
T = tempfile.mkdtemp(prefix="gipsl-mods-")
os.environ["GIPSL_CONFIG_DIR"] = os.path.join(T, "cfg")
os.environ["GIPSL_DATA_DIR"] = os.path.join(T, "data")
from gipsl import mods
from gipsl.settings import DEFAULTS

ok = fail = 0


def check(name, cond):
    global ok, fail
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    ok, fail = ok + bool(cond), fail + (not cond)


def dies(fn, *a, **kw):
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            fn(*a, **kw)
    except SystemExit as e:
        return e.code not in (0, None)
    return False


def zipped(path, files, links=()):
    with zipfile.ZipFile(path, "w") as z:
        for n, data in files.items():
            z.writestr(n, data)
        for n, target in links:
            zi = zipfile.ZipInfo(n)
            zi.external_attr = 0o120777 << 16
            z.writestr(zi, target)
    return path


def new_dir():
    d = tempfile.mkdtemp(dir=T)
    os.makedirs(mods.mods_folder(d))
    return d


# ---------- game compatibility: own mod versions are not game compatibility
from datetime import datetime, timedelta, timezone
TZ = timezone(timedelta(hours=8))
def stamp(day):
    return datetime.fromisoformat(day).replace(tzinfo=TZ).timestamp()

for record, expected in [
    ({"_sName": "Remove Transparency Filter (5.0 Update!)"}, ("5.0", "text")),
    ({"name": "TexFx - 1.066 (Genshin 6.6)"}, ("6.6", "text")),
    ({"_sName": "Adventure Map+", "_sVersion": "7.2 (7.0 data)"}, ("7.0", "text")),
    ({"name": "Adventure Map+", "version": "7.2 (for 7.0)"}, ("7.0", "text")),
    ({"name": "signature gliders v2.1.2", "updated": stamp("2026-06-01")}, ("6.6", "date")),
    ({"name": "TexFx 1.066", "version": "v2.1.2"}, ("", "")),
    ({"name": "gliders v6.6 fix / patch 7.2"}, ("7.2", "text")),
    ({"name": "gliders (6.6)"}, ("6.6", "text")),
    ({"name": "gliders 7.2"}, ("", "")),
    ({"name": "gliders", "files": [{"name": "Genshin_6.6_fix.zip"}]}, ("6.6", "text")),
    ({"_aFiles": [{"_sFile": "for_7.0.zip"}]}, ("7.0", "text")),
    ({"_sDescription": "Updated for 4.x"}, ("4.0", "text")),
    ({"_sText": "<p>Genshin 6.6 update</p>"}, ("6.6", "text")),
    ({"name": "for 0.9 / patch 10.1 / GI 6.66 / for 7.0.1"}, ("", "")),
    ({"updated": "bad"}, ("", "")),
    ({"updated": 10**30}, ("", "")),
    ({"updated": stamp("2020-09-27")}, ("", "")),
    ({"_tsDateModified": stamp("2026-11-05"), "_tsDateUpdated": stamp("2026-08-13")}, ("7.0", "date")),
]:
    check(f"mod target {record!r}", mods.mod_target_version(record) == expected)

previous = ""
for version, day in mods.GENSHIN_RELEASES.items():
    ts = stamp(day)
    check(f"release boundary {version} ({day})", mods.mod_target_version({"updated": ts}) == (version, "date")
          and mods.mod_target_version({"updated": ts - 1}) == ((previous, "date") if previous else ("", "")))
    previous = version
check("release table: delay, shortened patches, Luna and 7.x", len(mods.GENSHIN_RELEASES) == 54
      and mods.GENSHIN_RELEASES["2.7"] == "2022-05-31"
      and mods.GENSHIN_RELEASES["3.1"] == "2022-09-28"
      and mods.GENSHIN_RELEASES["6.6"] == "2026-05-20"
      and mods.GENSHIN_RELEASES["7.0"] == "2026-08-12"
      and mods.GENSHIN_RELEASES["7.2"] == "2026-11-04")
check("newer target: numeric comparison, older and unknown don't warn",
      mods.target_is_newer("7.2", "7.0.0") and not mods.target_is_newer("6.6", "7.0.0")
      and not mods.target_is_newer("7.0", "7.0.0") and not mods.target_is_newer("7.2", ""))
check("date estimates never warn", not mods.target_is_newer("7.2", "7.0.0", "date")
      and mods.target_is_newer("7.2", "7.0.0", "text"))

# ---------- d3dx.ini
STOCK = ("; header\r\n[Loader]\r\n; Target process to load into:\r\ntarget = Other.exe\r\n\r\n"
         "loader = XXMI Launcher.exe\r\n;launch = old\r\nlaunch = C:\\Games\\GenshinImpact.exe\r\n"
         "module = d3d11.dll\r\nrequire_admin = true\r\n\r\n[Include]\r\nnamespace = x\r\n")
p1 = mods.patch_d3dx_ini(STOCK)
sec = p1.split("[Include]")[0]
check("ini: [Loader] keys set", all(x in sec for x in (
    "loader = gipsl-modloader.exe", "target = GenshinImpact.exe", "require_admin = false")))
check("ini: launch removed, commented line and other keys kept",
      not any(l.startswith("launch") for l in sec.splitlines())
      and ";launch = old" in sec and "module = d3d11.dll" in sec and "namespace = x" in p1)
old = p1.replace("require_admin = false\r\n", "require_admin = false\r\nlaunch =\r\n")
check("ini: the blank launch key an older launcher wrote is removed",
      old != p1 and mods.patch_d3dx_ini(old) == p1)
check("ini: idempotent", mods.patch_d3dx_ini(p1) == p1)
check("ini: CRLF kept", "\n" not in p1.replace("\r\n", ""))
bare = mods.patch_d3dx_ini("[Hunting]\nx = 1\n")
check("ini: no [Loader] section gets one", bare.startswith("[Loader]\n") and "target =" in bare
      and "launch" not in bare and mods.patch_d3dx_ini(bare) == bare)
sparse = mods.patch_d3dx_ini("[Loader]\nmodule = d3d11.dll\n\n[Include]\ny = 2\n")
check("ini: missing keys added inside the section", sparse.index("target = GenshinImpact.exe")
      < sparse.index("[Include]") and mods.patch_d3dx_ini(sparse) == sparse)
dup = mods.patch_d3dx_ini("[Loader]\ntarget = a\ntarget = b\nlaunch = a\n Launch=b\n")
check("ini: duplicate keys collapse, every launch line goes",
      dup.count("target") == 1 and "aunch" not in dup)

# ---------- names
check("name: enable/disable", mods.folder_name("Foo", False) == "DISABLED_Foo"
      and mods.base_name("DISABLED_Foo") == "Foo" and mods.base_name("disabled-Foo") == "Foo"
      and mods.base_name("DISABLEDFoo") == "Foo" and mods.base_name("Foo") == "Foo"
      and mods.is_enabled("Foo") and not mods.is_enabled("DISABLED_Foo"))
check("name: sanitize", mods.sanitize_name("../../evil/x") == "evil_x" and mods.sanitize_name("") == "mod"
      and mods.sanitize_name("a" * 200) == "a" * 80 and mods.sanitize_name(" .. ") == "mod")

d = new_dir()
os.makedirs(os.path.join(mods.mods_folder(d), "Foo"))
open(os.path.join(mods.mods_folder(d), "Foo", "a.ini"), "w").write("x")
check("enable/disable: renames", mods.set_enabled(d, "Foo", False) == "DISABLED_Foo"
      and os.path.isdir(os.path.join(mods.mods_folder(d), "DISABLED_Foo")))
lst = mods.list_mods(d)
check("list: disabled flag + base name + size", len(lst) == 1 and lst[0]["name"] == "Foo"
      and not lst[0]["enabled"] and lst[0]["size"] == 1)
check("enable/disable: back", mods.set_enabled(d, "DISABLED_Foo", True) == "Foo")
os.makedirs(os.path.join(mods.mods_folder(d), "DISABLED_Foo"))
check("enable/disable: refuses to clobber", dies(mods.set_enabled, d, "Foo", False))
check("enable/disable: refuses path-like names", dies(mods.set_enabled, d, "../x", False))

# ---------- archive install
d = new_dir()
z = zipped(os.path.join(T, "single.zip"), {"Cool Mod/a.ini": "1", "Cool Mod/tex/b.dds": "22"})
check("install: single top folder is the mod folder",
      mods.install_archive(d, z, "ignored") == "Cool Mod"
      and os.path.isfile(os.path.join(mods.mods_folder(d), "Cool Mod", "tex", "b.dds")))
check("install: duplicate refused", dies(mods.install_archive, d, z, "x"))
z = zipped(os.path.join(T, "loose.zip"), {"a.ini": "1", "b/c.dds": "2"})
check("install: loose files wrapped in a folder named after the mod",
      mods.install_archive(d, z, "My: Mod?") == "My_ Mod"
      and os.path.isfile(os.path.join(mods.mods_folder(d), "My_ Mod", "b", "c.dds")))
z = zipped(os.path.join(T, "back.zip"), {"Win Mod\\x.ini": "1", "Win Mod\\y\\z.ini": "2"})
check("install: backslash separators from Windows zips", mods.install_archive(d, z, "q") == "Win Mod"
      and os.path.isfile(os.path.join(mods.mods_folder(d), "Win Mod", "y", "z.ini")))
for label, files, links in (("zip slip", {"../../evil.txt": "x"}, ()),
                            ("nested zip slip", {"m/../../evil.txt": "x"}, ()),
                            ("absolute path", {"/tmp/evil-abs.txt": "x"}, ()),
                            ("drive path", {"C:/evil.txt": "x"}, ()),
                            ("symlink", {"m/a.ini": "1"}, (("m/link", "/etc"),))):
    d2 = new_dir()
    before = set(os.listdir(T))
    z = zipped(os.path.join(T, "bad.zip"), files, links)
    check(f"install: {label} rejected, nothing written",
          dies(mods.install_archive, d2, z, "bad") and os.listdir(mods.mods_folder(d2)) == []
          and not os.path.exists(os.path.join(T, "evil.txt")) and not os.path.exists("/tmp/evil-abs.txt")
          and set(os.listdir(T)) == before | {"bad.zip"})
    os.remove(os.path.join(T, "bad.zip"))
check("install: not an archive", dies(mods.install_archive, d, os.path.join(T, "nothere.zip"), "x"))
open(os.path.join(T, "junk.zip"), "wb").write(b"PKnot a zip at all")
check("install: broken zip", dies(mods.install_archive, d, os.path.join(T, "junk.zip"), "x"))

# update: replaces, keeps disabled state, old copy goes to the trash
d = new_dir()
v1 = zipped(os.path.join(T, "v1.zip"), {"M/a.ini": "old"})
v2 = zipped(os.path.join(T, "v2.zip"), {"M/a.ini": "new"})
mods.install_archive(d, v1, "M", meta={"gamebanana": 5, "updated": 10})
mods.set_enabled(d, "M", False)
got = mods.install_archive(d, v2, "M", meta={"gamebanana": 5, "updated": 20}, replace="DISABLED_M")
check("update: new copy installed, still disabled", got == "DISABLED_M"
      and open(os.path.join(mods.mods_folder(d), got, "a.ini")).read() == "new")
check("update: old copy in the trash", len(os.listdir(mods.trash_dir(d))) == 1
      and mods.load_meta(d)["mods"]["M"]["updated"] == 20)

# ---------- remove + mods.json
d = new_dir()
mods.install_archive(d, v1, "M", meta={"gamebanana": 5, "file": 9, "version": "1.0", "updated": 10,
                                       "url": "https://gamebanana.com/mods/5"})
meta = mods.load_meta(d)
check("mods.json: round trip", meta["mods"]["M"]["gamebanana"] == 5 and meta["mods"]["M"]["file"] == 9
      and "installed" in meta["mods"]["M"])
mods.save_meta(d, meta)
check("mods.json: stable after save", mods.load_meta(d) == meta)
open(mods.meta_path(d), "w").write("not json")
check("mods.json: corrupt file reads as empty", mods.load_meta(d) == {"version": 1, "mods": {}})
mods.save_meta(d, meta)
dst = mods.remove_mod(d, "M")
check("remove: moved to the trash, metadata dropped", os.path.isfile(os.path.join(dst, "a.ini"))
      and mods.list_mods(d) == [] and "M" not in mods.load_meta(d)["mods"])

# Fresh details are checked before downloads, including updates. Metadata survives install.
d = new_dir()
newer = mods.parse_details({"_idRow": 5, "_sName": "Outfit for 7.2", "_sVersion": "v1",
    "_tsDateUpdated": stamp("2026-11-05"), "_aFiles": [{"_idRow": 9, "_sFile": "outfit.zip",
    "_sDownloadUrl": "https://gamebanana.com/dl/9", "_sAvResult": "clean"}]})
with mock.patch.object(mods, "gb_details", return_value=newer) as details, \
     mock.patch.object(mods, "confirm", return_value=False) as ask, \
     mock.patch.object(mods, "download") as dl:
    check("newer mod: declining stops before download", dies(mods.gb_install, d, 5, 9, True, game_version="7.0.0")
          and ask.call_count == 1 and not dl.called and mods.list_mods(d) == [])
    check("newer mod: confirmation uses fresh details + versions", details.call_args == mock.call(5, fresh=True)
          and "7.2" in ask.call_args.args[0] and "7.0" in ask.call_args.args[0])

with mock.patch.object(mods, "gb_details", return_value=newer), \
     mock.patch.object(mods, "confirm", return_value=True) as ask, \
     mock.patch.object(mods, "download", side_effect=lambda url, dest: shutil.copyfile(v1, dest)):
    folder = mods.gb_install(d, 5, 9, True, game_version="7.0.0")
    installed = mods.list_mods(d)[0]["meta"]
    check("newer mod: one approval installs and persists target", ask.call_count == 1
          and installed["target_version"] == "7.2" and installed["target_source"] == "text")
    ask.reset_mock()
    ask.return_value = False
    check("update: declining newer target preserves installed copy",
          dies(mods.gb_update, d, folder, True, "7.0.0")
          and ask.call_count == 1 and mods.list_mods(d)[0]["meta"] == installed)
    for game in ("", "7.2.0", "8.0.0"):
        ask.reset_mock()
        mods.gb_install(new_dir(), 5, 9, True, game_version=game)
        check(f"no target warning for game {game!r}", not ask.called)

# The whole page text is read, not just the shown part.
long = {"_sName": "Outfit", "_sDescription": "A short subtitle", "_tsDateUpdated": stamp("2026-08-13"),
        "_sText": "<p>" + "words " * 200 + "<b>Updated for 7.2</b></p>"}
check("target: stated past the shown length, below a subtitle", mods.mod_target_version(long) == ("7.2", "text")
      and mods.parse_details(long)["target_version"] == "7.2")


# An install goes by the chosen file, not by the highest version among the page's downloads.
def downloads(title):
    return mods.parse_details({"_idRow": 5, "_sName": title, "_tsDateUpdated": stamp("2026-11-05"), "_aFiles": [
        {"_idRow": i, "_sFile": n, "_sDownloadUrl": f"https://gamebanana.com/dl/{i}", "_sAvResult": "clean"}
        for i, n in ((9, "Outfit_for_7.0.zip"), (10, "Outfit_for_7.2.zip"), (11, "Outfit.zip"))]})


def targets(page):
    return [(f["target_version"], f["target_source"]) for f in page["files"]]


two = downloads("Outfit")
check("target: the page counts all files; an unmarked file never borrows another's name (date)",
      (two["target_version"], two["target_source"]) == ("7.2", "text")
      and targets(two) == [("7.0", "text"), ("7.2", "text"), ("7.2", "date")])
check("target: file name first, then the page text", targets(downloads("Outfit for 6.6")) ==
      [("7.0", "text"), ("7.2", "text"), ("6.6", "text")])
with mock.patch.object(mods, "gb_details", return_value=two), \
     mock.patch.object(mods, "confirm", return_value=False) as ask, \
     mock.patch.object(mods, "download", side_effect=lambda url, dest: shutil.copyfile(v1, dest)):
    d70 = new_dir()
    mods.gb_install(d70, 5, 9, True, game_version="7.0.0")
    meta = mods.list_mods(d70)[0]["meta"]
    check("install 7.0 file beside a 7.2 one: no warning, 7.0 stored",
          not ask.called and (meta["target_version"], meta["target_source"]) == ("7.0", "text"))
    check("install the 7.2 file: warns", dies(mods.gb_install, new_dir(), 5, 10, True, game_version="7.0.0")
          and "7.2" in ask.call_args.args[0])

# ---------- GameBanana parsing (fixtures captured from the live API, trimmed)
FIX = os.path.join(HERE, "fixtures", "gamebanana")
idx = mods.parse_listing(json.load(open(os.path.join(FIX, "index.json"))))
r0 = idx["records"][0]
check("gb list: records parsed", len(idx["records"]) == 2 and r0["id"] > 0 and r0["name"]
      and r0["author"] and r0["likes"] > 0 and r0["updated"] > 0 and idx["total"] > 1000
      and r0["url"].startswith("https://gamebanana.com/mods/"))
compat = {"_idRow": 1, "_sName": "Adventure Map+", "_sVersion": "7.2 (7.0 data)",
          "_tsDateUpdated": stamp("2026-11-05")}
for parsed in (mods.parse_listing({"_aRecords": [compat]})["records"][0], mods.parse_details(compat)):
    check("parsed records retain explicit compatibility", mods.mod_target_version(parsed) == ("7.0", "text"))
det = mods.parse_details(json.load(open(os.path.join(FIX, "profile.json"))))
f0 = det["files"][0]
check("gb details: fields", det["id"] == 529138 and det["version"] == "7.0.1" and det["updated"] > 0
      and det["author"] == "ENDcloud" and "<" not in det["license"] and "Creative Commons" in det["license"])
check("gb details: file", f0["id"] == 1797220 and f0["name"] == "removetransparency_7_0_1.7z"
      and f0["size"] == 485 and len(f0["md5"]) == 32 and f0["clean"] and f0["av"] == "clean"
      and f0["url"] == "https://gamebanana.com/dl/1797220")
hostile = mods.parse_details({"_idRow": 1, "_sName": "x\x00\x1b[31mred" + "y" * 500,
                              "_sProfileUrl": "javascript:alert(1)",
                              "_aFiles": [{"_idRow": 2, "_sFile": "../../a.zip", "_sAvResult": "infected",
                                           "_sDownloadUrl": "https://evil.example/dl/2"},
                                          {"_idRow": 3, "_sFile": "b.zip", "_sDownloadUrl":
                                           "https://files.gamebanana.com/b.zip"}]})
check("gb details: API text treated as data", len(hostile["name"]) <= 200 and "\x00" not in hostile["name"]
      and "\x1b" not in hostile["name"] and hostile["url"] == "https://gamebanana.com/mods/1"
      and hostile["files"][0]["name"] == "a.zip" and hostile["files"][0]["url"] == ""
      and not hostile["files"][0]["clean"] and not hostile["files"][1]["clean"]
      and hostile["files"][1]["av"] == "not scanned" and hostile["files"][1]["url"])
mat = mods.parse_listing({"_aRecords": [
    {"_idRow": 1, "_sName": "a", "_sInitialVisibility": "show", "_bHasContentRatings": False},
    {"_idRow": 2, "_sName": "b", "_sInitialVisibility": "hide", "_bHasContentRatings": True},
    {"_idRow": 3, "_sName": "c", "_sInitialVisibility": "warn"},
    {"_idRow": 4, "_sName": "d"}]})["records"]
check("gb list: mature flag from GameBanana's ratings/visibility",
      [r["mature"] for r in mat] == [False, True, True, False])
check("gb list: junk records skipped", mods.parse_listing({"_aRecords": [{"x": 1}, "s", {"_idRow": 0}]})
      ["records"] == [])

# ---------- previews, pagination and request scheduling (no network)
image_record = {"_idRow": 42, "_aPreviewMedia": {"_aImages": [{
    "_sBaseUrl": "https://images.gamebanana.com/img/ss/mods/", "_sFile100": "100.jpg",
    "_sFile220": "220.jpg"}]}}
image_row = mods.parse_listing({"_aRecords": [image_record]})["records"][0]
check("gb images: small and larger preview URLs parsed", image_row["thumbnail"] ==
      "https://images.gamebanana.com/img/ss/mods/100.jpg" and image_row["preview"].endswith("/220.jpg"))
for bad in ("http://images.gamebanana.com/x", "https://evil.example/x",
            "https://images.gamebanana.com.evil.example/x", "https://files.gamebanana.com/x",
            "https://user@gamebanana.com/x", "https://gamebanana.com:8443/x", "https://[bad"):
    check("gb images: reject " + bad, not mods.gb_image_url_ok(bad))
check("gb images: allow only the intended HTTPS hosts", mods.gb_image_url_ok("https://gamebanana.com/x")
      and mods.gb_image_url_ok(image_row["thumbnail"]))
for malformed in ({}, {"_aImages": []}, {"_aImages": [None]}, "junk",
                  {"_aImages": [{"_sBaseUrl": "https://evil.example", "_sFile100": "x"}]}):
    row = mods.parse_listing({"_aRecords": [{"_idRow": 1, "_aPreviewMedia": malformed}]})["records"][0]
    check("gb images: missing/hostile preview stays empty", row["thumbnail"] == row["preview"] == "")
with mock.patch.object(mods.urllib.request, "build_opener") as opener:
    try:
        mods.gb_image("https://evil.example/x")
    except ValueError:
        pass
    check("gb images: disallowed host never fetched", not opener.called)
try:
    mods._ImageRedirect().redirect_request(urllib.request.Request(image_row["thumbnail"]), None,
                                          302, "Found", {}, "https://evil.example/x")
except ValueError:
    check("gb images: off-host redirect blocked before following", True)
else:
    check("gb images: off-host redirect blocked before following", False)
with mock.patch.object(mods.urllib.request, "build_opener") as opener, \
     mock.patch.object(mods, "_gb_images", mods.collections.OrderedDict()):
    response = opener.return_value.open.return_value.__enter__.return_value
    response.geturl.return_value = image_row["thumbnail"]
    response.read1.side_effect = [b"image bytes", b""]
    first = mods.gb_image(image_row["thumbnail"])
    check("gb images: in-memory cache avoids repeat download", first == b"image bytes"
          and mods.gb_image(image_row["thumbnail"]) == first and opener.call_count == 1)
    response.read1.side_effect = None
    response.read1.return_value = b"x" * (mods.GB_IMAGE_LIMIT + 1)
    try:
        mods.gb_image(image_row["preview"])
    except ValueError:
        check("gb images: oversized download rejected", True)
    else:
        check("gb images: oversized download rejected", False)

for query, perpage, total in (("", 20, 41), ("amber", 15, 31)):
    with mock.patch.object(mods, "_gb_get", return_value={"_aMetadata": {
            "_nRecordCount": total, "_nPerpage": perpage}, "_aRecords": []}) as get:
        page = mods.gb_list(2, "liked", query)
    url = get.call_args.args[0]
    check("gb paging: index/search page + API page size " + repr(query),
          page["page"] == 2 and page["pages"] == 3 and "_nPage=2" in url
          and ("_sSearchString=amber" in url if query else "_sSort=Generic_MostLiked" in url))

from gipsl import common
cached = {"_aRecords": []}
clock = [100.0]
waits = []
def sleep_outside_lock(seconds):
    acquired = mods._gb_lock.acquire(blocking=False)
    waits.append(acquired)
    if acquired:
        mods._gb_lock.release()
    clock[0] += seconds
    # A cache hit must complete immediately while another request is throttled.
    check("gb throttle: cached request not blocked", mods._gb_get("cached") is cached)
with mock.patch.object(mods, "_gb_cache", {"cached": (100.0, cached)}), \
     mock.patch.object(mods, "_gb_last", [99.5]), \
     mock.patch.object(mods.time, "monotonic", side_effect=lambda: clock[0]), \
     mock.patch.object(mods.time, "sleep", side_effect=sleep_outside_lock), \
     mock.patch.object(mods, "http_open") as http:
    http.return_value.__enter__.return_value.read1.side_effect = [b"{}", b""]
    check("gb throttle: request completes", mods._gb_get("uncached") == {})
check("gb throttle: all sleeps outside lock, gap observed", waits and all(waits) and clock[0] >= 100.5)
with mock.patch.object(mods, "_gb_cache", {}), mock.patch.object(mods, "_gb_last", [0]), \
     mock.patch.object(mods, "http_open", side_effect=TimeoutError):
    try:
        mods._gb_get("timeout")
    except common.LauncherError as e:
        check("gb timeout: readable error", "timed out" in str(e) and "12s" in str(e))
ctx = common.JobContext()
ctx.cancel()
common.set_ctx(ctx)
try:
    with mock.patch.object(mods, "http_open") as http:
        check("gb cancel: before network", dies(mods._gb_get, "cancelled") and not http.called)
finally:
    common.set_ctx(None)

# Exercise the actual UI callbacks with plain variables/mocked widgets, no Tk root.
# These callbacks need no display or installed Tk package, just widget methods.
with mock.patch.dict(sys.modules, {"tkinter": mock.MagicMock(),
                                  "gipsl.gui.widgets": mock.MagicMock()}):
    from gipsl.gui.tab_mods import ModsTab
    from gipsl.gui.app import App
class Var:
    def __init__(self, value=""):
        self.value = value
    def get(self):
        return self.value
    def set(self, value):
        self.value = value

tab = ModsTab.__new__(ModsTab)
tab.app = mock.Mock()
tab.app.tabs = {"play": mock.Mock(version=Var("7.0.0"))}
tab.search, tab.sort, tab.show_mature = Var(""), Var("Newest"), Var(False)
tab.page_text, tab.info = Var(), Var()
tab.page, tab.pages, tab.total, tab.query = 1, 3, 60, ""
tab.results, tab.detail = [], None
tab._list_gen = tab._detail_gen = tab._image_gen = 0
tab._list_loading = False
tab._selected_id = tab._detail_job = None
tab._image_stop, tab._image_results = threading.Event(), queue.Queue()
tab._thumbs, tab._previews = {}, {}
tab._load_images = mock.Mock()
for name in ("rtree", "ftree", "sort_box", "prev_btn", "next_btn", "preview_label"):
    setattr(tab, name, mock.MagicMock())
jobs = []
def start(name, fn, *args, **kw):
    job = mock.Mock(ok=True, result=None, error=None)
    jobs.append((job, kw["on_done"], args))
    return job
tab.app.start_job.side_effect = start
def finish(index, page, mid, *, ok=True):
    job, done, args = jobs[index]
    job.ok = ok
    job.error = None if ok else "request timed out"
    job.result = {"page": page, "pages": 3, "total": 60, "records": [{
        "id": mid, "name": str(mid), "author": "author", "likes": mid,
        "updated": 1, "mature": False}]}
    done(job)

tab.do_search()                             # oldest request
tab.sort.set("Most liked")
tab.do_search()                             # newer request
check("gb UI: pending requests have loading row and paging disabled", tab._list_loading
      and tab.prev_btn.configure.call_args.kwargs["state"] == "disabled"
      and tab.next_btn.configure.call_args.kwargs["state"] == "disabled"
      and any(c.kwargs.get("iid") == "loading" for c in tab.rtree.insert.call_args_list))
finish(1, 1, 7084)
finish(0, 1, 2)                             # old newest response arrives last
check("gb UI: stale success cannot overwrite most liked", tab.results[0]["id"] == 7084
      and jobs[1][2] == (1, "liked", "") and not tab._list_loading)
finish(0, 1, 2, ok=False)
check("gb UI: stale failure cannot replace success", "Could not" not in tab.page_text.get())
tab.go_page(1)
check("gb UI: requested page not committed early", tab.page == 1 and jobs[-1][2][0] == 2)
before = len(jobs)
tab.go_page(1)
check("gb UI: pending paging does not queue duplicates", len(jobs) == before)
finish(-1, 2, 7000)
tab.go_page(-1)
finish(-1, 1, 7084)
check("gb UI: next then previous commits returned pages", tab.page == 1 and tab.results[0]["id"] == 7084)
tab.search.set("amber")
tab.do_search()
finish(-1, 1, 5)
tab.go_page(1)
check("gb UI: search paging keeps query", jobs[-1][2] == (2, "liked", "amber")
      and tab.sort_box.configure.call_args.kwargs["state"] == "disabled")
finish(-1, 2, 6)
tab.go_page(-1)
finish(-1, 1, 5)
check("gb UI: previous search page works", tab.page == 1 and "relevance" in tab.page_text.get())
tab.go_page(1)
finish(-1, 2, 6, ok=False)
check("gb UI: failure clears loading with readable error, retains committed page", not tab._list_loading
      and tab.page == 1 and "timed out" in tab.page_text.get()
      and tab.next_btn.configure.call_args.kwargs["state"] == "disabled")
tab._list_loading = False
tab.results = mat
tab.show_results()
check("gb UI: mature thumbnails not queued by default", [r["id"] for r in tab._load_images.call_args.args[0]] == [1, 4])
tab.show_mature.set(True)
tab.show_results()
check("gb UI: mature opt-in shows all records", len(tab._load_images.call_args.args[0]) == 4)
tab.rtree.selection.return_value = ("1",)
tab.select_result()
detail_job, detail_done, _ = jobs[-1]
tab.load_page(1)
detail_done(detail_job)
check("gb UI: paging clears details and ignores old detail callback", tab.detail is None
      and detail_job.cancel.called and detail_job.superseded is True)
tab._image_results.put((tab._image_gen - 1, "1", object(), object()))
with mock.patch.dict(ModsTab._fill_images.__globals__, {"ImageTk": mock.Mock()}):
    tab._fill_images()
    check("gb UI: retired thumbnails never touch Tk",
          not ModsTab._fill_images.__globals__["ImageTk"].PhotoImage.called)

# The game version comes from Play, including changes after browsing.
check("gb UI: target and estimate flags", tab.target_text({"target_version": "7.2", "target_source": "text"}) == "7.2 ⚠"
      and tab.target_text({"target_version": "6.6", "target_source": "date"}) == "≈6.6")
tab.app.tabs["play"].version.set("")
check("gb UI: unknown game has no warning", tab.target_text({"target_version": "7.2"}) == "7.2")
tab.app.tabs["play"].version.set("7.0.0")
tab.results = [{"id": 1, "target_version": "7.2", "target_source": "text"}]
tab.rows = {"outfit": {"meta": tab.results[0]}}
tab.tree = mock.MagicMock()
tab.compat, tab.compat_info = {}, Var()
tab._local = None
tab.tick()
check("gb UI: Play 7.0 flags browser and installed rows",
      tab.rtree.set.call_args == mock.call("1", "for", "7.2 ⚠")
      and tab.tree.set.call_args == mock.call("outfit", "for", "7.2 ⚠"))
tab.app.tabs["play"].version.set("7.3.0")
tab.tick()
check("gb UI: changing Play updates flags without another search",
      tab.rtree.set.call_args == mock.call("1", "for", "7.2")
      and tab.tree.set.call_args == mock.call("outfit", "for", "7.2"))

app = App.__new__(App)
app.c, app.log, app.pbar, app.cancel_btn = (mock.Mock() for _ in range(4))
app.status, app.jobs, app.tabs = Var(), [], {}
app.refresh_all = mock.Mock()
old, latest = mock.Mock(superseded=False), mock.Mock(superseded=False)
old.poll.return_value, latest.poll.return_value = [], [("done", True, "latest: done")]
old.running = True
latest.running, latest.ok = False, True
app.c.run_job.side_effect = [old, latest]
old_done, latest_done = mock.Mock(), mock.Mock()
app.start_job("old", lambda: None, on_done=old_done, replace_key="list")
app.start_job("latest", lambda: None, on_done=latest_done, replace_key="list")
app.pump()
check("gb pump: latest completes despite retired job still running", app.status.get() == "latest: done"
      and latest_done.called and not old_done.called and old.cancel.called
      and app.cancel_btn.configure.call_args.kwargs["state"] == "disabled")
old.poll.return_value = [("progress", 1, 2, "stale"), ("done", False, "old: cancelled")]
old.running = False
app.pump()
check("gb pump: retired completion cannot overwrite status or call done", app.status.get() == "latest: done"
      and not old_done.called and app.jobs == [])

# ---------- hash compatibility: ini parsing (all hashes here are made up)
import hashlib, urllib.error

d = new_dir()
M = os.path.join(mods.mods_folder(d), "DISABLED_Outfit")      # a switched-off mod is still checked
def put(rel, data):
    p = os.path.join(M, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(data if isinstance(data, bytes) else data.encode())

put("outfit.ini", "﻿; header\r\n[textureOVERRIDEBody] ; note\r\nHash = 0xABCDEF01 ; comment\r\n"
                  "  ; hash = 11111111\r\nvb0 = ResourceX\r\n[ShaderOverrideFace]\r\nhash = 22222222\r\n"
                  "[ShaderOverrideX]\nhash=653c63ba4a73ca8b\n[ResourceBody]\nhash = 33333333\n"
                  "[TextureOverrideHead]\n\thash=abcdef02\n;[TextureOverrideOld]\n;hash=44444444\n")
put("sub/deeper/more.INI", b"[TextureOverrideA]\nhash = abcdef03\n; \xff\xfe junk\n")
put("wide.ini", "[TextureOverrideW]\nhash = abcdef04\n".encode("utf-16"))
put("DISABLED_variant.ini", "[TextureOverrideB]\nhash = 55555555\n")
put("DISABLEDbackup/b.ini", "[TextureOverrideC]\nhash = 66666666\n")
put("desktop.ini", "[TextureOverrideD]\nhash = 77777777\n")
put("notes.txt", "[TextureOverrideE]\nhash = 88888888\n")
check("hashes: TextureOverride only; case, comments, BOM, UTF-16, subfolders; DISABLED skipped",
      mods.mod_hashes(M) == {"abcdef01", "abcdef02", "abcdef03", "abcdef04"})

# ---------- hash compatibility: fix script parsing (never executed)
SCRIPT = """
import os
raise SystemExit("the downloaded script must not run")
oldvsnew_41 = {}
alljson_41 = [{"old_draw_vb": "aaaa0001", "new_draw_vb": "bbbb0001", "position_vb": "cccc0001", "path": ""},
              {"old_draw_vb": "aaaa0002", "new_draw_vb": "", "position_vb": "cccc0002", "path": ""}]
old_vs_new = {"aaaa0003": "bbbb0003", "bbbb0003": "dddd0003", "aaaa0004": "aaaa0004"}
old_vs_new_72 = {"Characters": {"Someone": {"aaaa0005": "bbbb0005"}}}
old_vs_new_73 = {**old_vs_new_72, "aaaa0007": "bbbb0007"}
remaps = {"aaaa0006": open("x")}
"""
MAPS = [["4.1", "4.1", {"aaaa0001": "bbbb0001"}],
        ["3.4", "4.7", {"aaaa0003": "bbbb0003", "bbbb0003": "dddd0003"}],
        ["7.2", "7.2", {"aaaa0005": "bbbb0005"}]]
check("fix script: tables read per version; empty/identity rows and position hashes ignored",
      mods.parse_fix_script(SCRIPT) == MAPS)

# ---------- hash compatibility: status rules
INDEX = {"assets": ["a0000001", "a0000002", "aaaa0001"], "maps": MAPS}


def verdict(hashes, game="7.0.0", index=INDEX):
    folder = tempfile.mkdtemp(dir=T)
    with open(os.path.join(folder, "m.ini"), "w") as fh:
        fh.write("".join(f"[TextureOverride{i}]\nhash = {h}\n" for i, h in enumerate(hashes)))
    return mods.check_mod(folder, game, index)


r = verdict(["a0000001", "a0000002"])
check("compat: all hashes known -> ok", (r["status"], r["matched"], r["total"], r["fixable"]) == ("ok", 2, 2, False))
r = verdict(["a0000001", "a0000002", "ffff0001"])
check("compat: mostly known, rest unlisted -> ok and says so", r["status"] == "ok" and r["matched"] == 2
      and "not in the public data" in mods.compat_text(r, "7.0.0"))
r = verdict(["a0000001", "ffff0001", "ffff0002"])
check("compat: mostly unlisted -> unknown", (r["status"], r["reason"]) == ("unknown", "uncovered"))
check("compat: nothing listed -> unknown, never outdated", verdict(["ffff0001"])["status"] == "unknown")
r = verdict(["aaaa0001", "aaaa0003"])
check("compat: old hashes only -> outdated + fixable (a map beats a stale asset dump)",
      (r["status"], r["outdated_hashes"], r["fixable"], r["newer"]) == ("outdated", ["aaaa0001", "aaaa0003"], True, 0))
r = verdict(["a0000001", "a0000002", "aaaa0001"])
check("compat: some old -> partial n/m", r["status"] == "partial" and mods.compat_label(r) == "⚠ partial 2/3"
      and "1 of 3 hashes are outdated" in mods.compat_text(r, "7.0.0"))
r = verdict(["bbbb0005"])
check("compat: a 7.2 hash on 7.0 is outdated (newer game), no forward fix offered",
      (r["status"], r["newer"], r["fixable"]) == ("outdated", 1, False)
      and "newer game" in mods.compat_text(r, "7.0.0") and "Fixable" not in mods.compat_text(r, "7.0.0"))
check("compat: the same hash is fine on 7.2", verdict(["bbbb0005"], "7.2.0")["status"] == "ok")
check("compat: a hash 7.2 will replace is not proof of a match without the dump",
      verdict(["aaaa0005"])["status"] == "unknown")
r = verdict(["aaaa0003", "dddd0003"])
check("compat: a chain's end beside the old hash covers it", (r["status"], r["matched"], r["total"]) == ("ok", 1, 1))
check("compat: inside a combined table's version span it is not used", verdict(["aaaa0003"], "4.5")["status"] == "unknown")
check("compat: no hashes / no game version / no data",
      verdict([])["reason"] == "empty" and verdict(["a0000001"], "")["reason"] == "version"
      and verdict(["a0000001"], index={})["reason"] == "nodata")

# ---------- hash compatibility: download, cache, offline (no network)
blob = io.BytesIO()
with zipfile.ZipFile(blob, "w") as z:
    z.writestr("fix.py", SCRIPT)
blob = blob.getvalue()
web = {"md5": hashlib.md5(blob).hexdigest(), "sha": "t1", "calls": [], "offline": False}


def fake_get(url, limit):
    web["calls"].append(url)
    if web["offline"]:
        raise urllib.error.URLError("offline")
    if url.endswith("ProfilePage"):
        return json.dumps({"_aFiles": [
            {"_idRow": 9, "_sFile": "fix.zip", "_nFilesize": len(blob), "_sMd5Checksum": web["md5"],
             "_sDownloadUrl": "https://gamebanana.com/dl/9"},
            {"_idRow": 8, "_sFile": "fix.exe", "_nFilesize": 5, "_sDownloadUrl": "https://gamebanana.com/dl/8"}]}).encode()
    if url == "https://gamebanana.com/dl/9":
        return blob
    if url == mods.ASSETS_TREE_URL:
        return json.dumps({"sha": web["sha"], "tree": [
            {"type": "blob", "path": "PlayerCharacterData/A B/hash.json"},
            {"type": "blob", "path": "PlayerCharacterData/A B/x.dds"}]}).encode()
    if url == mods.ASSETS_RAW_URL + "PlayerCharacterData/A%20B/hash.json":
        return b'[{"root_vs": "653c63ba4a73ca8b", "ib": "A0000001", "texture_hashes": [["D", ".dds", "a0000002"]]}]'
    raise AssertionError("unexpected URL " + url)


d = new_dir()
with mock.patch.object(mods, "_index_get", fake_get), contextlib.redirect_stdout(io.StringIO()):
    index = mods.hash_index(d)
    check("index: assets (8-hex only) + maps downloaded and cached",
          index["assets"] == ["a0000001", "a0000002"] and index["maps"] == MAPS
          and os.path.isfile(mods.hash_index_path(d)) and len(web["calls"]) == 4)
    web["calls"].clear()
    check("index: a fresh cache needs no request", mods.hash_index(d)["maps"] == MAPS and web["calls"] == [])
    mods.hash_index(d, ttl=0)
    check("index: unchanged sources are not downloaded again", len(web["calls"]) == 2)
    web["offline"] = True
    check("index: offline uses the old cache",
          mods.hash_index(d, ttl=0)["assets"] == ["a0000001", "a0000002"])
    e = new_dir()
    os.makedirs(os.path.join(mods.mods_folder(e), "X"))
    with open(os.path.join(mods.mods_folder(e), "X", "x.ini"), "w") as fh:
        fh.write("[TextureOverrideX]\nhash = a0000001\n")
    check("index: offline without a cache -> unknown",
          mods.check_mods(e, "7.0.0")["X"]["reason"] == "nodata")
    web["offline"], web["md5"] = False, "0" * 32
    check("index: a fix script failing its md5 is not used", "maps" not in mods.hash_index(e)
          and "checked" not in mods.hash_index(e))
    web["md5"] = hashlib.md5(blob).hexdigest()
    check("index: the next check completes it", mods.check_mods(e, "7.0.0")["X"]["status"] == "ok")
check("index: https on the three data hosts only, redirects included",
      all(mods._index_url_ok(u) for u in (mods.ASSETS_TREE_URL, mods.ASSETS_RAW_URL, "https://files.gamebanana.com/f"))
      and not any(mods._index_url_ok(u) for u in (
          "http://api.github.com/x", "https://evil.example/x", "https://gamebanana.com.evil.example/",
          "https://u@gamebanana.com/", "file:///etc/passwd", "")))
try:
    mods._IndexRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example/")
    check("index: redirect to another host refused", False)
except ValueError:
    check("index: redirect to another host refused", True)

# ---------- hash compatibility: a file not read to its end is no evidence
cut = tempfile.mkdtemp(dir=T)
text = ("[TextureOverrideA]\nhash = aaaa0001\n" + "; filler\n" * 20 + "[TextureOverrideB]\nhash = bbbb0001\n")
with open(os.path.join(cut, "big.ini"), "w", newline="") as fh:
    fh.write(text)
with mock.patch.object(mods, "INI_LIMIT", 60):
    r = mods.check_mod(cut, "7.0.0", INDEX)
with mock.patch.object(mods, "INI_LIMIT", len(text)):
    whole = mods.check_mod(cut, "7.0.0", INDEX)
check("compat: replacement beyond the read limit -> unknown, not outdated",
      (r["status"], r["reason"], r["outdated_hashes"], r["fixable"]) == ("unknown", "incomplete", [], False)
      and "too large" in mods.compat_text(r, "7.0.0"))
check("compat: a file of exactly the limit is complete", whole["status"] == "ok")
os.symlink(os.path.join(cut, "missing"), os.path.join(cut, "gone.ini"))
check("compat: an unreadable .ini -> unknown", mods.check_mod(cut, "7.0.0", INDEX)["reason"] == "incomplete")

# ---------- hash compatibility: overlapping checks share one cache
running, overlap, errors = [0], [0], []


def slow_get(url, limit):
    if url.endswith("ProfilePage"):
        running[0] += 1
        overlap[0] = max(overlap[0], running[0])
        time.sleep(0.2)
        running[0] -= 1
    return fake_get(url, limit)


def refresh_in_thread(folder):
    try:
        mods.hash_index(folder)
    except BaseException as e:
        errors.append(e)


import time
d = new_dir()
web["calls"].clear()
with mock.patch.object(mods, "_index_get", slow_get), contextlib.redirect_stdout(io.StringIO()):
    threads = [threading.Thread(target=refresh_in_thread, args=(d,)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
with open(mods.hash_index_path(d)) as fh:
    saved = json.load(fh)
check("index: overlapping checks refresh one at a time and download once",
      errors == [] and overlap[0] == 1 and len(web["calls"]) == 4 and saved["maps"] == MAPS)
os.mkdir(mods.hash_index_path(d) + ".tmp")      # another writer's temp name must not matter
with mock.patch.object(mods, "_index_get", fake_get), contextlib.redirect_stdout(io.StringIO()):
    mods.hash_index(d, ttl=0)
check("index: each save uses its own temp file and leaves none",
      [n for n in os.listdir(mods.mods_root(d)) if n.startswith("hash-index-")] == [])

waiting = common.JobContext()
waiting.cancelled.set()
held = mods._index_locks[os.path.realpath(d)]
held.acquire()
common.set_ctx(waiting)
try:
    check("index: a job waiting for another refresh can be cancelled", dies(mods.hash_index, d))
finally:
    common.set_ctx(None)
    held.release()

# ---------- hash compatibility: Mods tab
tab.app.tabs["play"].version.set("7.0.0")
tab._last_game_version = "7.0.0"
tab.data_dir, tab.rows = e, {"X": {"name": "X", "meta": {}}}
tab.tree.selection.return_value = ("X",)
tab.app.start_job.side_effect = None
tab.check_compat()
call = tab.app.start_job.call_args
tab.tree.set.reset_mock()
call.kwargs["on_done"](mock.Mock(ok=True, result={"X": verdict(["a0000001"])}))
check("compat UI: background job fills the column and the details line",
      call.args[1] is mods.check_mods and call.args[3] == "7.0.0" and call.kwargs["replace_key"] == "mods-compat"
      and tab.tree.set.call_args == mock.call("X", "compat", "✓")
      and tab.compat_info.get().startswith("X: Should apply on 7.0"))
tab.app.tabs["play"].version.set("7.2.0")
tab.tick()
check("compat UI: results are dropped when the game version changes", tab.compat == {}
      and tab.compat_info.get() == "")

# ---------- loader state + settings
d = new_dir()
check("loader: not installed", not mods.loader_status(d)["ok"] and mods.loader_status(d)["missing"])
check("settings: mods off by default", DEFAULTS["mods"] == {"enabled": False})
check("launch_info: failure -> None (game still starts)", (lambda: [
    setattr(mods, "ensure_loader", lambda *a, **k: mods.die("no network")), mods.launch_info(d)][-1])() is None)

# ---------- helper start: when the game process appears (+ delay), output to the log
import subprocess, time
from gipsl import common
lines = []
common.log, mods.log = (lambda *a: lines.append(" ".join(map(str, a)))), (lambda *a: lines.append(" ".join(map(str, a))))
procs, t0 = [], time.time()
game = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
env = mods.helper_env({"A": "1"}, {"loader": "L", "importer": "I"}, lambda p: "Z:" + p)
check("helper env: DLL paths + game exe", env["GIPSL_LOADER_DLL"] == "Z:L" and env["GIPSL_IMPORTER_DLL"] == "Z:I"
      and env["GIPSL_GAME_EXE"] == "GenshinImpact.exe" and env["A"] == "1")
mods.start_helper([sys.executable, "-c", "print('mod loader: HookLibrary failed: 400', flush=True)"], env,
                  game, procs, delay=1)
time.sleep(0.3)
check("helper: not started before the delay", procs == [])
time.sleep(1.5)
check("helper: started after the delay, its output is logged",
      len(procs) == 1 and time.time() - t0 >= 1 and "mod loader: HookLibrary failed: 400" in lines)
game.kill()
game.wait(timeout=5)
procs2 = []
mods.start_helper([sys.executable, "-c", "pass"], {}, game, procs2, delay=1)
time.sleep(1.5)
check("helper: not started when the game already exited", procs2 == [])

say = [sys.executable, "-c", "print('mod loader: active in the game', flush=True)"]


def run_helper(secs, **kw):
    del lines[:]
    g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    got = []
    mods.start_helper(say, env, g, got, **kw)
    time.sleep(secs)
    return g, got


check("delay: the helper starts at once by default", mods.HELPER_DELAY == 0
      and mods.helper_delay({"enabled": True}, {}) == 0)
check("delay: env over setting over default", mods.helper_delay({"delay": 3}, {}) == 3
      and mods.helper_delay({"delay": 3}, {"GIPSL_MOD_DELAY": "1.5"}) == 1.5
      and mods.helper_delay({"delay": "2"}, {"GIPSL_MOD_DELAY": ""}) == 2)
del lines[:]
check("delay: bad values are ignored with a warning",
      mods.helper_delay({"delay": -1}, {"GIPSL_MOD_DELAY": "soon"}) == 0
      and mods.helper_delay({"delay": [1]}, {"GIPSL_MOD_DELAY": "nan"}) == 0 and len(lines) == 4)

seen = []
g, got = run_helper(0.4, game_seen=lambda: bool(seen))
check("helper: waits for the game process", got == [])
seen.append(1)
time.sleep(0.6)
check("helper: started when the game process appears, then reported active",
      len(got) == 1 and "mod loader: active in the game" in lines)
g.kill()
g, got = run_helper(1.0, game_seen=lambda: False, detect_timeout=0.2)
check("helper: started anyway when the game process is not seen, not claimed active",
      len(got) == 1 and any("was not seen" in l for l in lines)
      and "mod loader: active in the game" not in lines and any("possibly late" in l for l in lines))
g.kill()
g, got = run_helper(1.2, delay=0.3)
check("helper: after a delay the log does not claim it is active", len(got) == 1
      and "mod loader: active in the game" not in lines and any("0.3 s late" in l for l in lines))
g.kill()

from gipsl import runtime_linux
fake = new_dir()
for pid, cmdline in (("11", b"c:\\windows\\system32\\steam.exe\0Z:\\g\\GenshinImpact.exe\0"),
                     ("12", b"Z:\\g\\GenshinImpact.exe\0\0")):
    os.makedirs(os.path.join(fake, pid))
    with open(os.path.join(fake, pid, "cmdline"), "wb") as fh:
        fh.write(cmdline)
check("detect: the game process by its own name, not as an argument",
      runtime_linux._has_process("Z:\\g\\GenshinImpact.exe", fake)
      and not runtime_linux._has_process("Z:\\other\\GenshinImpact.exe", fake))
os.remove(os.path.join(fake, "12", "cmdline"))
check("detect: steam.exe alone is not the game",
      not runtime_linux._has_process("Z:\\g\\GenshinImpact.exe", fake))

shutil.rmtree(T, ignore_errors=True)
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
