"""Config file formats (all untrusted input, validated strictly):
- gameassets.cfg (mirror version folder; schema 1 and 2 — 2 adds pkg_version_md5)
- gameassets-index.cfg (mirror root index; schema 1)
- patcher.cfg (patch repo; schema 1 and 2 — 2 adds [client:X.Y.Z] fingerprints)
plus dispatch-address parsing and installed-version detection."""
import configparser, json, os, re

from .common import (AUDIO_PACKS, DISPATCH_LISTEN, GAME_ID, PATCH_CFG, VERSION_RE, PACKER_ID,
                     check_keys, check_rel, check_schema, die, ini_read, is_ssh_url, set_names,
                     split_list, version_key)

ASSET_SCHEMA = 2          # highest gameassets.cfg schema understood (and written by pack)
INDEX_SCHEMA = 1          # gameassets-index.cfg
PATCH_SCHEMA = 2          # patcher.cfg
LAYOUTS = ("chunked-7z", "multivolume-7z")
CHUNK_NAME_RE = re.compile(r'^[\w.\-]+\.c\d+\.7z$')
MD5_RE = re.compile(r'[0-9a-f]{32}')


# ================================================================= gameassets.cfg
def parse_index(text, setname):
    """Parse a set INDEX ('<name> <size> <sha256>' per line). The INDEX comes from the
    mirror, so names are validated before they are used in a URL or a local path."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        f = line.split()
        if len(f) != 3 or not CHUNK_NAME_RE.match(f[0]) or ".." in f[0] or \
           not f[1].isdigit() or not re.fullmatch(r'[0-9a-fA-F]{64}', f[2]):
            die(f"bad INDEX line {n} in set '{setname}': {line!r}")
        out.append((f[0], int(f[1]), f[2].lower()))
    if not out:
        die(f"empty INDEX for set '{setname}'")
    return out


def parse_asset_cfg(text, where):
    """Validate a gameassets.cfg (untrusted: it comes from the mirror). Returns a dict."""
    cp = ini_read(text, where)
    schema = check_schema(cp, "gameassets", where, ASSET_SCHEMA)
    g = cp["gameassets"]
    keys = ["schema", "game", "region", "version", "layout", "unpatched", "languages",
            "sets", "total_size", "created", "packer"]
    if schema >= 2:
        keys.append("pkg_version_md5")
    check_keys(g, keys, ("game", "region", "version", "layout", "unpatched", "sets"), where)
    if g["game"].strip() != GAME_ID:
        die(f"{where}: game = {g['game']!r}, this tool handles {GAME_ID}")
    region = g["region"].strip()
    if region not in ("global", "cn"):
        die(f"{where}: region must be global or cn, got {region!r}")
    if region != "global":
        die(f"{where}: region {region} is not supported yet (only global PC builds)")
    version = g["version"].strip()
    if not VERSION_RE.match(version):
        die(f"{where}: bad version {version!r}")
    layout = g["layout"].strip()
    if layout not in LAYOUTS:
        die(f"{where}: layout {layout!r} not supported (known: {', '.join(LAYOUTS)})")
    if g["unpatched"].strip().lower() != "true":
        die(f"{where}: unpatched = {g['unpatched'].strip()!r} — only unpatched mirrors are "
            f"accepted (the patch is applied separately, at launch)")
    pkg_md5 = g.get("pkg_version_md5", "").strip().lower() or None
    if pkg_md5 and not MD5_RE.fullmatch(pkg_md5):
        die(f"{where}: pkg_version_md5 must be 32 hex digits, got {pkg_md5!r}")
    langs = split_list(g.get("languages", ""))
    for l in langs:
        if l not in AUDIO_PACKS:
            die(f"{where}: unknown language {l!r} (known: {', '.join(AUDIO_PACKS)})")
    sets = split_list(g["sets"])
    if "game" not in sets:
        die(f"{where}: sets must include 'game'")
    if len(set(sets)) != len(sets):
        die(f"{where}: duplicate set names")
    for s in sets:
        if s not in set_names():
            die(f"{where}: bad set name {s!r}")
    if sorted(s[6:] for s in sets if s != "game") != sorted(langs):
        die(f"{where}: languages ({', '.join(langs) or 'none'}) do not match the audio sets "
            f"({', '.join(s for s in sets if s != 'game') or 'none'})")
    for s in cp.sections():
        if s != "gameassets" and (not s.startswith("set:") or s[4:] not in sets):
            die(f"{where}: unexpected section [{s}]")
    out_sets = []
    for s in sets:
        sec_name = f"set:{s}"
        if not cp.has_section(sec_name):
            die(f"{where}: missing [{sec_name}]")
        sec = cp[sec_name]
        if layout == "chunked-7z":
            check_keys(sec, ("index", "chunks", "size"), ("index", "chunks", "size"), where)
            if sec["index"].strip() != f"{s}/INDEX":
                die(f"{where}: [{sec_name}] index must be {s}/INDEX")
        else:
            check_keys(sec, ("chunks", "size"), ("chunks", "size"), where)
        for k in ("chunks", "size"):
            if not sec[k].strip().isdigit():
                die(f"{where}: [{sec_name}] {k} must be a number")
        if int(sec["chunks"]) < 1:
            die(f"{where}: [{sec_name}] chunks must be >= 1")
        out_sets.append({"name": s, "chunks": int(sec["chunks"]), "size": int(sec["size"])})
    ts = g.get("total_size", "").strip()
    if ts:
        if not ts.isdigit() or int(ts) != sum(x["size"] for x in out_sets):
            die(f"{where}: total_size {ts} != sum of set sizes")
    return {"schema": schema, "version": version, "region": region, "layout": layout,
            "languages": langs, "sets": out_sets, "created": g.get("created", "").strip(),
            "packer": g.get("packer", "").strip(), "pkg_version_md5": pkg_md5,
            "total_size": sum(x["size"] for x in out_sets)}


def render_asset_cfg(version, region, layout, sets, created, pkg_md5=None):
    """sets: [(name, chunks, size)] with 'game' first. Deterministic output (schema 2)."""
    langs = [s[6:] for s, _, _ in sets if s != "game"]
    lines = ["[gameassets]", f"schema = {ASSET_SCHEMA}", f"game = {GAME_ID}",
             f"region = {region}", f"version = {version}", f"layout = {layout}",
             "unpatched = true", f"languages = {', '.join(langs)}",
             f"sets = {', '.join(s for s, _, _ in sets)}",
             f"total_size = {sum(sz for _, _, sz in sets)}", f"created = {created}",
             f"packer = {PACKER_ID}"]
    if pkg_md5:
        lines.append(f"pkg_version_md5 = {pkg_md5}")
    lines.append("")
    for s, n, sz in sets:
        lines.append(f"[set:{s}]")
        if layout == "chunked-7z":
            lines.append(f"index = {s}/INDEX")
        lines += [f"chunks = {n}", f"size = {sz}", ""]
    return "\n".join(lines)


def asset_cfg_pkg_md5(text):
    """pkg_version_md5 of an existing cfg text (lenient; used to carry it forward)."""
    m = re.search(r'^\s*pkg_version_md5\s*=\s*([0-9a-fA-F]{32})\s*$', text or "", re.M)
    return m.group(1).lower() if m else None


# ================================================================= gameassets-index.cfg
def parse_root_index(text, where):
    """Mirror root index: [index] schema/game/region + [version:X.Y.Z] path/languages/size.
    Returns [{version, path, languages, total_size}] sorted by version."""
    cp = ini_read(text, where)
    check_schema(cp, "index", where, INDEX_SCHEMA)
    ix = cp["index"]
    check_keys(ix, ("schema", "game", "region"), ("game", "region"), where)
    if ix["game"].strip() != GAME_ID:
        die(f"{where}: game = {ix['game']!r}, this tool handles {GAME_ID}")
    if ix["region"].strip() != "global":
        die(f"{where}: region {ix['region'].strip()!r} is not supported (only global)")
    out = []
    for s in cp.sections():
        if s == "index":
            continue
        if not s.startswith("version:") or not VERSION_RE.match(s[8:]):
            die(f"{where}: unexpected section [{s}]")
        v = s[8:]
        sec = cp[s]
        check_keys(sec, ("path", "languages", "total_size"), ("path",), where)
        path = sec["path"].strip()
        if path != f"{v}/":             # untrusted: never follow an arbitrary path
            die(f"{where}: [{s}] path must be {v}/, got {path!r}")
        langs = split_list(sec.get("languages", ""))
        for l in langs:
            if l not in AUDIO_PACKS:
                die(f"{where}: [{s}] unknown language {l!r}")
        ts = sec.get("total_size", "").strip()
        if ts and not ts.isdigit():
            die(f"{where}: [{s}] total_size must be a number")
        out.append({"version": v, "path": path, "languages": langs,
                    "total_size": int(ts) if ts else None})
    out.sort(key=lambda e: version_key(e["version"]))
    return out


def render_root_index(entries, region="global"):
    lines = ["[index]", f"schema = {INDEX_SCHEMA}", f"game = {GAME_ID}", f"region = {region}", ""]
    for e in sorted(entries, key=lambda e: version_key(e["version"])):
        lines += [f"[version:{e['version']}]", f"path = {e['version']}/",
                  f"languages = {', '.join(e['languages'])}",
                  f"total_size = {e['total_size']}", ""]
    return "\n".join(lines)


# ================================================================= patcher.cfg
PATCH_TYPES = {"astrolabe-dll"}
PLACEHOLDERS = ("repo", "server", "stage", "game", "install", "tools")
SRC_PREFIXES = ("repo", "server", "stage")
# HoYo binaries a patch repo must never ship (checked on every destination name)
HOYO_BINARIES = {"genshinimpact.exe", "yuanshen.exe", "unityplayer.dll", "mhypbase.dll",
                 "hoyokprotect.sys", "mhyprot2.sys", "mhyprot3.sys", "rtlbase.dll"}


def hoyo_file(rel):
    """HoYo files a patch repo must never ship: game binaries and the security payload."""
    parts = rel.lower().split("/")
    return parts[-1] in HOYO_BINARIES or "secfile" in parts or \
        bool(re.fullmatch(r'osrel.*\.bin', parts[-1]))


def parse_src(spec, what):
    m = re.fullmatch(r'(\w+):(.+)', spec.strip())
    if not m or m.group(1) not in SRC_PREFIXES:
        die(f"{what}: source {spec!r} must start with repo:, server: or stage: "
            f"(nothing is ever downloaded from a cfg URL)")
    check_rel(m.group(2), what)
    return m.group(1), m.group(2)


def check_commands(text, what):
    cmds = [l.strip() for l in (text or "").splitlines() if l.strip()]
    for c in cmds:
        for name in re.findall(r'\{([^{}]*)\}', c):
            if name not in PLACEHOLDERS:
                die(f"{what}: unknown placeholder {{{name}}} in {c!r} "
                    f"(allowed: {', '.join('{' + p + '}' for p in PLACEHOLDERS)})")
        rest = re.sub(r'\{(?:' + "|".join(PLACEHOLDERS) + r')\}', "", c)
        if rest.count("{") or rest.count("}"):
            die(f"{what}: stray brace in {c!r}")
    return cmds


def check_git_url(url, what):
    u = url.strip()
    if u.startswith("-") or "::" in u:
        die(f"{what}: refusing git URL {u!r}")
    if u.startswith(("https://", "file://")):
        return u
    if "://" in u or is_ssh_url(u):
        die(f"{what}: only https://, file:// or a local path are allowed, got {u!r}")
    if os.path.isdir(u):
        return os.path.abspath(u)
    die(f"{what}: {u!r} is not an https:// URL, file:// URL or existing local directory")


def check_ref(ref, what):
    if ref is None:
        return None
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._/\-]*', ref) or ".." in ref or \
       ref.endswith((".", "/", ".lock")):
        die(f"{what}: bad git ref {ref!r}")
    return ref


def parse_hostport(s, what):
    m = re.fullmatch(r'\[([0-9A-Fa-f:.]+)\]:(\d{1,5})|([A-Za-z0-9.\-]+):(\d{1,5})', (s or "").strip())
    if not m:
        die(f"{what}: expected HOST:PORT (or [IPv6]:PORT), got {s!r}")
    host = m.group(1) or m.group(3)
    port = int(m.group(2) or m.group(4))
    if not 0 < port < 65536 or host.startswith("-"):
        die(f"{what}: bad HOST:PORT {s!r}")
    return (f"[{host}]" if m.group(1) else host) + f":{port}"


def parse_dispatch(s, what="dispatch"):
    """'host:port', 'http://host:port' or 'https://host:port' (a trailing '/' is allowed).
    Returns {scheme, host, port, hostport, url}."""
    s = (s or "").strip()
    m = re.fullmatch(r'(?:(https?)://)?([^/]+?)/?', s)
    if not m:
        die(f"{what}: expected [http://|https://]HOST:PORT, got {s!r}")
    scheme = (m.group(1) or "http").lower()
    hp = parse_hostport(m.group(2), what)
    host, _, port = hp.rpartition(":")
    return {"scheme": scheme, "host": host.strip("[]"), "port": int(port), "hostport": hp,
            "url": f"{scheme}://{hp}"}


def dispatch_is_listen(d, listen=DISPATCH_LISTEN):
    """True when the client's fixed target is the dispatch itself (no forwarder needed)."""
    return d["scheme"] == "http" and d["hostport"] == listen


def check_dl_url(url, what):
    """cfg downloads (runner, Mono, DXVK only — never game files): https, or plain http to
    this machine (local test mirrors)."""
    u = (url or "").strip()
    if u.startswith("https://") or re.match(r'http://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?/', u):
        return u
    die(f"{what}: download URL must be https:// (got {u!r})")


def parse_config_set(text, where):
    """'json.path = <JSON value>' per line, e.g. server.dispatch.regions.0.Name = "os_usa"."""
    out = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        if "=" not in line:
            die(f"{where} config_set: expected 'path = json-value', got {line.strip()!r}")
        path, val = (x.strip() for x in line.split("=", 1))
        if not re.fullmatch(r'\w+(\.\w+)*', path):
            die(f"{where} config_set: bad JSON path {path!r}")
        try:
            out.append((path.split("."), json.loads(val)))
        except ValueError:
            die(f"{where} config_set: value for {path} is not JSON: {val!r}")
    return out


def parse_linux_section(cp, where):
    s = cp["linux"]
    w = f"{where} [linux]"
    check_keys(s, ("runner_url", "runner_sha256", "runner_dir", "mono_url", "mono_sha256",
                   "dxvk_url", "dxvk_sha256", "dxvk_dir", "sec_payload", "secfile_fetch"),
               (), where)
    lx = {"runner_url": None, "runner_sha256": None, "runner_dir": None, "mono_url": None,
          "mono_sha256": None, "dxvk_url": None, "dxvk_sha256": None, "dxvk_dir": None,
          "sec_payload": s.get("sec_payload", "").strip() or "OSRELWin7.1.0.bin",
          "secfile_fetch": check_commands(s.get("secfile_fetch"), f"{w} secfile_fetch")}
    if not re.fullmatch(r'[\w.\-]+', lx["sec_payload"]):
        die(f"{w}: bad sec_payload file name {lx['sec_payload']!r}")
    for k in ("runner", "mono", "dxvk"):
        url = s.get(f"{k}_url", "").strip()
        if not url:
            if s.get(f"{k}_sha256", "").strip():
                die(f"{w}: {k}_sha256 without {k}_url")
            continue
        lx[f"{k}_url"] = check_dl_url(url, f"{w} {k}_url")
        h = s.get(f"{k}_sha256", "").strip().lower()
        if not re.fullmatch(r'[0-9a-f]{64}', h):
            die(f"{w}: {k}_url needs a valid {k}_sha256 (downloads are always verified)")
        lx[f"{k}_sha256"] = h
    if lx["runner_url"]:
        if not s.get("runner_dir", "").strip():
            die(f"{w}: runner_dir (the folder inside the archive that holds bin/wine) is required")
        lx["runner_dir"] = check_rel(s["runner_dir"].strip(), f"{w} runner_dir")
    if lx["dxvk_url"]:
        d = s.get("dxvk_dir", "").strip()
        lx["dxvk_dir"] = check_rel(d, f"{w} dxvk_dir") if d else None
    return lx


def parse_fingerprint(spec, what):
    """'<relpath>:md5:<hex>' (the path may itself contain ':' only on non-Windows names — we
    split from the right)."""
    parts = spec.strip().rsplit(":", 2)
    if len(parts) != 3 or parts[1].lower() != "md5" or not MD5_RE.fullmatch(parts[2].lower()):
        die(f"{what}: fingerprint must be '<relpath>:md5:<32 hex>', got {spec.strip()!r}")
    return (check_rel(parts[0], what), "md5", parts[2].lower())


def load_patch_cfg(path, text=None):
    where = PATCH_CFG
    if text is None:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    cp = ini_read(text, where)
    schema = check_schema(cp, "patcher", where, PATCH_SCHEMA)
    for s in cp.sections():
        if s in ("patcher", "server", "patch:windows", "patch:linux", "linux"):
            continue
        if s.startswith("client:") and schema >= 2:
            continue
        die(f"{where}: unknown section [{s}]" +
            (" ([client:X] sections need schema = 2)" if s.startswith("client:") else ""))
    p = cp["patcher"]
    check_keys(p, ("schema", "name", "game", "region", "client_versions", "patch_type",
                   "dispatch_default"),
               ("name", "game", "region", "client_versions", "patch_type"), where)
    cfg = {"schema": schema, "name": p["name"].strip(), "game": p["game"].strip(),
           "region": p["region"].strip(),
           "client_versions": split_list(p["client_versions"]),
           "patch_type": p["patch_type"].strip(),
           "dispatch_default": parse_dispatch(p.get("dispatch_default", DISPATCH_LISTEN),
                                              f"{where} dispatch_default")["url"],
           "server": None, "platforms": {}, "clients": {}}
    for v in cfg["client_versions"]:
        if not VERSION_RE.match(v):
            die(f"{where}: bad client version {v!r}")
    for s in cp.sections():
        if not s.startswith("client:"):
            continue
        v = s[7:]
        if v not in cfg["client_versions"]:
            die(f"{where}: [{s}] names a version not in client_versions")
        check_keys(cp[s], ("fingerprint",), ("fingerprint",), where)
        cfg["clients"][v] = [parse_fingerprint(x, f"{where} [{s}]")
                             for x in split_list(cp[s]["fingerprint"])]
    if cfg["patch_type"] not in PATCH_TYPES:
        die(f"{where}: patch_type {cfg['patch_type']!r} not supported "
            f"(known: {', '.join(sorted(PATCH_TYPES))}) — update the launcher?")
    if cp.has_section("server"):
        s = cp["server"]
        check_keys(s, ("repo", "ref", "resources_repo", "resources_ref", "resources_dir",
                       "java", "build", "artifact", "mongo_port", "config_set"),
                   ("repo", "ref", "artifact"), where)   # artifact: what run-server starts
        srv = {"repo": check_git_url(s["repo"], f"{where} [server] repo"),
               "ref": check_ref(s["ref"].strip(), f"{where} [server] ref"),
               "resources_repo": None, "resources_ref": None, "resources_dir": None,
               "java": None, "build": check_commands(s.get("build"), f"{where} [server] build"),
               "artifact": None, "mongo_port": 27017,
               "config_set": parse_config_set(s.get("config_set", ""), f"{where} [server]")}
        if s.get("mongo_port", "").strip():
            mp = s["mongo_port"].strip()
            if not mp.isdigit() or not 0 < int(mp) < 65536:
                die(f"{where}: [server] mongo_port must be a port number")
            srv["mongo_port"] = int(mp)
        if s.get("resources_repo", "").strip():
            srv["resources_repo"] = check_git_url(s["resources_repo"],
                                                  f"{where} [server] resources_repo")
            srv["resources_ref"] = check_ref(s.get("resources_ref", "").strip() or None,
                                             f"{where} [server] resources_ref")
            srv["resources_dir"] = check_rel(s.get("resources_dir", "resources").strip(),
                                             f"{where} [server] resources_dir")
        elif s.get("resources_ref", "").strip() or s.get("resources_dir", "").strip():
            die(f"{where}: resources_ref/resources_dir need resources_repo")
        if s.get("java", "").strip():
            if not s["java"].strip().isdigit():
                die(f"{where}: [server] java must be a major version number")
            srv["java"] = int(s["java"])
        if s.get("artifact", "").strip():
            srv["artifact"] = check_rel(s["artifact"].strip(), f"{where} [server] artifact")
        cfg["server"] = srv
    for plat in ("windows", "linux"):
        sec = f"patch:{plat}"
        if not cp.has_section(sec):
            continue
        s = cp[sec]
        w = f"{where} [{sec}]"
        check_keys(s, ("build", "files", "sha256", "tools"), ("files",), where)
        files = []
        for ent in split_list(s["files"]):
            if "->" not in ent:
                die(f"{w}: files entry {ent!r} must be '<prefix>:<src> -> <dest>'")
            src, dest = (x.strip() for x in ent.split("->", 1))
            kind, rel = parse_src(src, w)
            check_rel(dest, w)
            if hoyo_file(dest) or hoyo_file(rel):
                die(f"{w}: refusing HoYo file {rel!r} -> {dest!r} (never shipped by a patch repo)")
            if dest.split("/")[0] == ".gipsl":
                die(f"{w}: destination {dest!r} is inside the launcher's state dir")
            files.append({"kind": kind, "rel": rel, "dest": dest, "sha256": None})
        shas = [x.strip() for x in (s.get("sha256") or "").split(",")] \
            if s.get("sha256", "").strip() else []
        if shas:
            if len(shas) != len(files):
                die(f"{w}: sha256 has {len(shas)} entries for {len(files)} files "
                    f"(use '-' to skip one)")
            for f, h in zip(files, shas):
                if h != "-":
                    if not re.fullmatch(r'[0-9a-fA-F]{64}', h):
                        die(f"{w}: bad sha256 {h!r}")
                    f["sha256"] = h.lower()
        tools = []
        for t in split_list(s.get("tools", "")):
            kind, rel = parse_src(t, w)
            if hoyo_file(rel):
                die(f"{w}: refusing HoYo file {rel!r} as a tool (never shipped by a patch repo)")
            tools.append((kind, rel))
        cfg["platforms"][plat] = {"build": check_commands(s.get("build"), f"{w} build"),
                                  "files": files, "tools": tools}
    cfg["linux"] = parse_linux_section(cp, where) if cp.has_section("linux") else None
    uses_server = any(f["kind"] == "server" for pl in cfg["platforms"].values() for f in pl["files"]) \
        or any(k == "server" for pl in cfg["platforms"].values() for k, _ in pl["tools"]) \
        or any("{server}" in c for pl in cfg["platforms"].values() for c in pl["build"])
    if uses_server and not cfg["server"]:
        die(f"{where}: server:/{{server}} used but there is no [server] section")
    cfg["uses_server"] = uses_server
    return cfg


# ================================================================= installed game
def detect_installed(game, override=None):
    """(version, where-from, region)."""
    if os.path.isfile(os.path.join(game, "GenshinImpact.exe")):
        region, data = "global", "GenshinImpact_Data"
    elif os.path.isfile(os.path.join(game, "YuanShen.exe")):
        region, data = "cn", "YuanShen_Data"
    else:
        die(f"{game} has neither GenshinImpact.exe nor YuanShen.exe — not a game directory")
    if override:
        if not VERSION_RE.match(override):
            die(f"bad --game-version {override!r}")
        return override, "--game-version", region
    ini = os.path.join(game, "config.ini")
    if os.path.isfile(ini):
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            cp.read(ini, encoding="utf-8")
            v = cp.get("general", "game_version", fallback="").strip()
        except configparser.Error:
            v = ""
        if VERSION_RE.match(v):
            return v, "config.ini", region
    rec = os.path.join(game, ".GenshinManager.json")
    if os.path.isfile(rec):
        try:
            with open(rec) as fh:
                v = str(json.load(fh).get("version", "")).strip()
        except (OSError, ValueError):
            v = ""
        if VERSION_RE.match(v):
            return v, ".GenshinManager.json", region
    sv = os.path.join(game, data, "Persistent", "ScriptVersion")
    if os.path.isfile(sv):
        with open(sv, errors="replace") as fh:
            m = re.match(r'\s*(\d+\.\d+(?:\.\d+)?)', fh.read(64))
        if m:
            return m.group(1), f"{data}/Persistent/ScriptVersion", region
    die("can't tell the installed game version (no config.ini game_version, "
        ".GenshinManager.json or Persistent/ScriptVersion) — pass --game-version X.Y.Z")
