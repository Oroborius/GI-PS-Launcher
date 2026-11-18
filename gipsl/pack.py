"""Mirror builder: pack an unpatched install into a chunked mirror version folder
(<set>/Genshin-<ver>-<set>.cNNN.7z + INDEX + SHA256SUMS + gameassets.cfg), recompress one in
place (repack), and maintain the mirror root index (gameassets-index.cfg)."""
import argparse, datetime, hashlib, json, os, re, shutil, subprocess, zlib
from .common import run_hidden, popen_hidden

from .common import (ASSET_CFG, AUDIO_PACKS, AUDIO_REL, GAME_ID, INDEX_CFG, LAUNCH_CFG,
                     PATCH_MARKER, STATE_DIR, VERSION_RE, _7z_env, _read_marker, _write_marker,
                     archive_problems, die, human, list_archive, log, md5_file, rmtree,
                     set_names, sevenzip, sha256_file, slt_entries, slt_is_dir, slt_listing,
                     version_key, write_text)
from .cfg import (asset_cfg_pkg_md5, parse_asset_cfg, parse_index, parse_root_index,
                  render_asset_cfg, render_root_index)

LANG_DIRS = list(AUDIO_PACKS.items())            # (set suffix, AudioAssets/ folder)
PACK_EXCLUDE = {".GenshinManager.json", "config.ini", LAUNCH_CFG}


class PackError(Exception):
    pass


def parse_size(txt):
    """'2G', '500M', '1.5GiB', '1048576' -> bytes (IEC, 1K = 1024)."""
    m = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*([KMGTP]?)(?:i?B)?\s*', str(txt), re.I)
    if not m:
        raise argparse.ArgumentTypeError(f"bad size '{txt}' (use e.g. 2G, 500M)")
    mult = 1024 ** " KMGTP".index((m.group(2) or " ").upper())
    return int(float(m.group(1)) * mult)


def parse_level(txt):
    if not re.fullmatch(r'[0-9]', str(txt).strip()):
        raise argparse.ArgumentTypeError(f"bad level '{txt}' (0-9)")
    return int(txt)


def pack_set_of(rel):
    """Game-root-relative path -> set name ('game', 'audio-<Lang>') or None (excluded)."""
    if rel in PACK_EXCLUDE or rel == STATE_DIR or rel.startswith(STATE_DIR + "/"):
        return None
    for lang, folder in LANG_DIRS:
        if rel == f"{AUDIO_REL}/{folder}" or rel.startswith(f"{AUDIO_REL}/{folder}/") or \
           rel == f"Audio_{folder}_pkg_version":
            return f"audio-{lang}"
    return "game"


def pack_check_source(src, exe_packed=False):
    """Region + unpatched check, done on every run before anything can be deleted.
    exe_packed: GenshinImpact.exe is in a finished chunk (may already be deleted)."""
    if os.path.exists(os.path.join(src, "YuanShen.exe")):
        raise PackError("this is a CN (YuanShen) install — only global builds are supported")
    if not exe_packed and not os.path.exists(os.path.join(src, "GenshinImpact.exe")):
        raise PackError(f"{src} has no GenshinImpact.exe — not a game root")
    dll = os.path.join(src, "GenshinImpact_Data", "Plugins", "Astrolabe.dll")
    if os.path.isfile(dll):
        with open(dll, "rb") as fh:
            if PATCH_MARKER in fh.read():
                raise PackError(f"{dll} is the LunaGC patch DLL — mirrors must be unpatched "
                                f"(restore the stock files first: `gi-ps-launcher.py patch "
                                f"--restore GAME_DIR`)")
    return "global"


def pack_make_plan(src, plan, version, chunk, level):
    """Walk src once and cut each set into chunks by cumulative size. Written to
    plan.tmp then renamed, so a half-written plan is never reused."""
    region = pack_check_source(src)
    tmp = plan + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    entries, odd = [], []                        # (rel, size | "D")
    for root, dirs, files in os.walk(src):
        for name in dirs + files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, src).replace(os.sep, "/")
            if os.path.islink(full):
                odd.append(rel); continue
            if name in files:
                if not os.path.isfile(full):
                    odd.append(rel); continue
                entries.append((rel, os.path.getsize(full)))
            elif not os.listdir(full):
                entries.append((rel, "D"))       # empty dir: archive it explicitly
    if odd:
        raise PackError("source has symlinks/special files, refusing: " + ", ".join(odd[:5]))
    if any(c in rel for rel, _ in entries for c in "*?\r\n"):
        raise PackError("paths containing * ? CR or LF are not supported by 7z list files")
    sets = {}
    for rel, size in sorted(entries):
        s = pack_set_of(rel)
        if s:
            sets.setdefault(s, []).append([rel, size])
    if not sets:
        raise PackError(f"nothing to pack in {src}")
    for s, items in sets.items():
        chunks, cur, cur_b = [], [], 0
        for rel, size in items:
            b = 0 if size == "D" else size
            if cur and cur_b + b > chunk:
                chunks.append(cur); cur, cur_b = [], 0
            cur.append([rel, size]); cur_b += b
        if cur:
            chunks.append(cur)
        os.makedirs(os.path.join(tmp, s))
        for i, c in enumerate(chunks, 1):
            with open(os.path.join(tmp, s, f"c{i:03d}.json"), "w") as fh:
                json.dump(c, fh)
    pv = os.path.join(src, "pkg_version")
    with open(os.path.join(tmp, "META.json"), "w") as fh:
        json.dump({"version": version, "chunk": chunk, "src": src, "region": region,
                   "unpatched": True, "level": level,
                   "pkg_version_md5": md5_file(pv) if os.path.isfile(pv) else ""}, fh)
    os.rename(tmp, plan)


def pack_archive_listing(arc, crc=False):
    """7z l -slt -> {path: size | 'D'} ('/' separators on every OS); crc=True gives
    {path: (size | 'D', crc | None)}."""
    try:
        text = list_archive(arc)
    except OSError as e:
        raise PackError(str(e))
    return slt_listing(text, crc=crc)


def crc32_file(p):
    c = 0
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            c = zlib.crc32(b, c)
    return c


def pack_check_against_archive(src, items, arc, tag):
    """Before deleting sources: every planned file still present in src must be in the
    archive with the same size (and CRC, when 7z lists one). Raises on any mismatch, so a
    chunk's sources are deleted all-or-nothing."""
    got = pack_archive_listing(arc, crc=True)
    bad = []
    for rel, size in items:
        full = os.path.join(src, rel)
        if size == "D" or not os.path.lexists(full):
            continue
        a = got.get(rel)
        if os.path.islink(full) or not os.path.isfile(full) or a is None or a[0] != size \
           or os.path.getsize(full) != size:
            bad.append(rel)
        elif a[1] is not None and crc32_file(full) != a[1]:
            bad.append(rel)
    if bad:
        raise PackError(f"{tag}: source files differ from {os.path.basename(arc)} (not in it, "
                        f"other size or CRC): {', '.join(bad[:5])} — refusing to delete any "
                        f"source of this chunk")


def pack_delete_verified(src, items, arc, tag):
    pack_check_against_archive(src, items, arc, tag)
    pack_delete_sources(src, items)


def pack_verify(arc, items, logf):
    """7z t (CRCs) + the listing must equal the chunk's plan exactly."""
    with open(logf, "ab") as lf:
        if run_hidden([sevenzip(), "t", "-bd", arc], stdout=lf, stderr=lf,
                          env=_7z_env()).returncode != 0:
            raise PackError(f"7z t failed for {os.path.basename(arc)} (see {logf})")
    want = {rel: size for rel, size in items}
    got = pack_archive_listing(arc)
    if got != want:
        miss = sorted(set(want) - set(got))[:5]
        extra = sorted(set(got) - set(want))[:5]
        diff = sorted(k for k in set(want) & set(got) if want[k] != got[k])[:5]
        with open(logf, "a") as lf:
            lf.write(f"listing mismatch: missing={miss} extra={extra} size-differs={diff}\n")
        raise PackError(f"listing of {os.path.basename(arc)} does not match the plan "
                        f"(missing {miss}, extra {extra}, size differs {diff})")


def pack_delete_sources(src, items):
    for rel, size in items:
        if size != "D":
            try:
                os.remove(os.path.join(src, rel))
            except FileNotFoundError:
                pass
    for rel, size in items:
        if size == "D":
            try:
                os.rmdir(os.path.join(src, rel))
            except OSError:
                pass


def sevenzip_add_args(level, threads=None):
    """`7z a` compression switches. Level 0 = store (Copy); 1-9 = 7z's default method for
    that level (LZMA2, plus BCJ2 for executables). -mmt stays 7z's default unless threads."""
    return [f"-mx={level}"] + ([f"-mmt={threads}"] if threads else [])


def pack(src, out, version, chunk, min_free, delete_source, level=9):
    """Pack an install into OUT/<set>/Genshin-<ver>-<set>.cNNN.7z + INDEX + SHA256SUMS
    + gameassets.cfg. Resumable: the plan is made once; finished chunks are skipped."""
    if not sevenzip(required=False):
        raise PackError("`7z` not found (install p7zip-full / 7zip)")
    if not os.path.isdir(src):
        raise PackError(f"not a directory: {src}")
    if not VERSION_RE.match(version):
        raise PackError(f"bad version '{version}' (pass -v X.Y.Z)")
    src = os.path.realpath(src)
    out = os.path.realpath(out)
    if (out + os.sep).startswith(src + os.sep) or (src + os.sep).startswith(out + os.sep):
        raise PackError("SRC_DIR and OUT_DIR must not contain each other")
    if not os.path.exists(os.path.join(out, ".plan")):
        pack_check_source(src)                   # refuse early, before OUT_DIR is created
    os.makedirs(out, exist_ok=True)
    plan = os.path.join(out, ".plan")
    lock = os.path.join(out, ".lock")
    try:
        os.mkdir(lock)
    except FileExistsError:
        raise PackError(f"another pack run holds {lock} (remove it if none is running)")
    try:
        _pack_locked(src, out, plan, version, chunk, min_free, delete_source, level)
    finally:
        os.rmdir(lock)


def _pack_locked(src, out, plan, version, chunk, min_free, delete_source, level):
    meta_f = os.path.join(plan, "META.json")
    if os.path.exists(meta_f):
        with open(meta_f) as fh:
            meta = json.load(fh)
        if meta["version"] != version:
            raise PackError(f"existing plan in {plan} is for version {meta['version']}, not {version}")
        if os.path.realpath(meta.get("src") or "") != src:
            raise PackError(f"existing plan in {plan} was made for SRC_DIR {meta.get('src')!r}, "
                            f"not {src} — use the same SRC_DIR or a new OUT_DIR")
        if meta["chunk"] != chunk:
            log(f"note: reusing the existing plan (chunk {human(meta['chunk'])}); --chunk ignored")
        # plans from patcher 2.0 have no level: their chunks were stored (-mx=0)
        if meta.get("level", 0) != level:
            log(f"note: the existing plan was started with --level {meta.get('level', 0)}; "
                f"keeping it so the chunks don't mix levels (--level {level} ignored — use "
                f"`repack` afterwards to change it)")
        log(f"resuming with existing plan {plan}")
    else:
        if os.path.exists(plan):
            raise PackError(f"{plan} exists without META.json — inspect/remove it")
        log(f"planning {src} (chunk {human(chunk)}) ...")
        pack_make_plan(src, plan, version, chunk, level)
        log(f"plan written to {plan}")
        with open(meta_f) as fh:
            meta = json.load(fh)
    region = meta.get("region", "global")        # plans from patcher < 2.0 have no region
    level = meta.get("level", 0)

    sets = sorted(d for d in os.listdir(plan) if os.path.isdir(os.path.join(plan, d)))
    sets.sort(key=lambda s: s != "game")         # game first, then audio-* alphabetically
    chunks = {}
    for s in sets:
        chunks[s] = []
        for f in sorted(x for x in os.listdir(os.path.join(plan, s)) if x.endswith(".json")):
            with open(os.path.join(plan, s, f)) as fh:
                chunks[s].append((f[:-5], json.load(fh)))
    size_of = lambda items: sum(sz for _, sz in items if sz != "D")
    total = sum(size_of(i) for s in sets for _, i in chunks[s])
    done_b = sum(size_of(i) for s in sets for c, i in chunks[s]
                 if os.path.exists(os.path.join(plan, s, c + ".done")))
    exe_packed = any(r == "GenshinImpact.exe" for s in sets for c, i in chunks[s]
                     if os.path.exists(os.path.join(plan, s, c + ".done")) for r, _ in i)
    pack_check_source(src, exe_packed)           # every run, also when resuming
    log(f"sets: {' '.join(sets)}   total {human(total)}, already done {human(done_b)}"
        f"   level={level}   delete-source={'yes' if delete_source else 'no'}")

    for s in sets:
        os.makedirs(os.path.join(out, s), exist_ok=True)
        n = len(chunks[s])
        for c, items in chunks[s]:
            pdir = os.path.join(plan, s)
            done_f, logf = os.path.join(pdir, c + ".done"), os.path.join(pdir, c + ".log")
            name = f"Genshin-{version}-{s}.{c}.7z"
            arc = os.path.join(out, s, name)
            tmp = arc + ".tmp"
            b = size_of(items)
            nfiles = sum(1 for _, sz in items if sz != "D")
            tag = f"{s} {c[1:]}/{n:03d} ({nfiles} files, {human(b)})"
            if os.path.exists(done_f):
                # packed earlier (perhaps without --delete-source): free its sources now
                if delete_source and any(os.path.lexists(os.path.join(src, r))
                                         for r, _ in items):
                    with open(done_f) as fh:
                        dsize = int(fh.read().split()[1])
                    if not os.path.isfile(arc) or os.path.getsize(arc) != dsize:
                        raise PackError(f"{tag}: marked done but {name} is missing or its "
                                        f"size changed; not deleting its sources")
                    log(f"{tag}: done earlier; checking its sources against {name}")
                    pack_delete_verified(src, items, arc, tag)
                    log(f"{tag}: deleted its sources")
                else:
                    log(f"{tag}: done, skipping")
                continue
            open(logf, "w").close()
            if os.path.exists(arc):
                # finalised archive, but the run stopped before the marker: re-verify
                log(f"{tag}: finished archive without marker, re-verifying")
                pack_verify(arc, items, logf)
            else:
                for rel, sz in items:            # every planned source, planned size
                    full = os.path.join(src, rel)
                    if sz == "D":
                        if not os.path.isdir(full):
                            raise PackError(f"{tag}: planned dir missing: {rel}")
                    elif not os.path.isfile(full):
                        raise PackError(f"{tag}: planned file missing: {rel}")
                    elif os.path.getsize(full) != sz:
                        raise PackError(f"{tag}: size changed since planning: {rel}")
                free = shutil.disk_usage(out).free
                if free < min_free + b:
                    raise PackError(
                        f"{tag}: not enough space on {out}: {human(free)} free, need "
                        f"{human(min_free + b)} (min-free {human(min_free)} + chunk). Free "
                        f"space or lower --min-free, then re-run.")
                if os.path.exists(tmp):
                    os.remove(tmp)               # never let `7z a` update a stale archive
                listf = os.path.join(pdir, c + ".list")
                with open(listf, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write("".join(rel + "\n" for rel, _ in items))
                log(f"{tag}: archiving -> {s}/{name}")
                with open(logf, "ab") as lf:
                    rc = run_hidden([sevenzip(), "a", "-t7z", *sevenzip_add_args(level),
                                         "-scsUTF-8", "-bd", "-y", tmp, "@" + listf], cwd=src,
                                        stdout=lf, stderr=lf, env=_7z_env()).returncode
                if rc != 0:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                    raise PackError(f"{tag}: 7z a failed (exit {rc}, see {logf}); sources untouched")
                log(f"{tag}: testing")
                try:
                    pack_verify(tmp, items, logf)
                except PackError:
                    os.remove(tmp)
                    raise
                os.replace(tmp, arc)
            sha = sha256_file(arc)
            if delete_source:
                log(f"{tag}: verified, checking sources against it and deleting them")
                pack_delete_verified(src, items, arc, tag)
            with open(done_f + ".tmp", "w") as fh:
                fh.write(f"{name} {os.path.getsize(arc)} {sha}\n")
            os.replace(done_f + ".tmp", done_f)
            done_b += b
            log(f"{tag}: done   [overall {human(done_b)} / {human(total)}]")
        idx = os.path.join(out, s, "INDEX")
        with open(idx + ".tmp", "w") as fh:
            for c, _ in chunks[s]:
                with open(os.path.join(plan, s, c + ".done")) as d:
                    fh.write(d.read())
        os.replace(idx + ".tmp", idx)
        log(f"{s}: complete, {n} chunk(s), INDEX written")

    write_sha256sums(out, sets)
    write_asset_cfg(out, version, region, meta.get("pkg_version_md5"))
    update_parent_index(out, version)
    if delete_source:
        for root, dirs, files in os.walk(src, topdown=False):
            if root != src and not os.listdir(root):
                os.rmdir(root)
        left = [x for x in os.listdir(src) if x not in PACK_EXCLUDE]
        if left:
            log(f"WARNING: unexpected leftovers in {src}: {', '.join(left[:5])}")
    log(f"all sets complete: {out}  (SHA256SUMS + {ASSET_CFG} written). Remove {plan} before "
        f"publishing — it holds file lists, logs and the source path.")


def write_sha256sums(out, sets):
    """OUT/SHA256SUMS from the sets' INDEX files (sets in pack order: game, audio-* a-z)."""
    sums = os.path.join(out, "SHA256SUMS")
    with open(sums + ".tmp", "w") as fh:
        for s in sets:
            with open(os.path.join(out, s, "INDEX")) as ix:
                for line in ix:
                    if line.strip():
                        nm, _, h = line.split()
                        fh.write(f"{h}  {s}/{nm}\n")
    os.replace(sums + ".tmp", sums)

# ---------------------------------------------------------------- describe / cfg / root index
def describe_mirror(out, version, region, pkg_md5=None):
    """Build the asset cfg text for a packed version folder from its INDEX files (chunked)
    or its .7z.NNN volumes (multivolume). Only stats the chunk files; never reads them."""
    found = {}
    for s in set_names():
        d = os.path.join(out, s)
        if not os.path.isdir(d):
            continue
        idx = os.path.join(d, "INDEX")
        vols = sorted(f for f in os.listdir(d)
                      if re.fullmatch(re.escape(f"Genshin-{version}-{s}.7z.") + r'\d{3}', f))
        if os.path.isfile(idx):
            with open(idx) as fh:
                index = parse_index(fh.read(), s)
            for name, size, _ in index:
                p = os.path.join(d, name)
                if not os.path.isfile(p) or os.path.getsize(p) != size:
                    raise PackError(f"{s}/{name}: missing or size differs from INDEX")
            found[s] = ("chunked-7z", len(index), sum(sz for _, sz, _ in index),
                        os.path.getmtime(idx))
        elif vols:
            want = [f"Genshin-{version}-{s}.7z.{i:03d}" for i in range(1, len(vols) + 1)]
            if vols != want:
                raise PackError(f"{s}: volumes are not contiguous from .001: {vols[:5]}")
            paths = [os.path.join(d, v) for v in vols]
            found[s] = ("multivolume-7z", len(vols), sum(os.path.getsize(p) for p in paths),
                        max(os.path.getmtime(p) for p in paths))
        elif any(re.search(r'\.c\d+\.7z(\.tmp)?$', f) for f in os.listdir(d)):
            raise PackError(f"{s}: has chunks but no INDEX — still being packed?")
    if "game" not in found:
        raise PackError(f"no game/ set (with INDEX or Genshin-{version}-game.7z.001) in {out}")
    layouts = {v[0] for v in found.values()}
    if len(layouts) != 1:
        raise PackError(f"mixed layouts in {out}: {', '.join(sorted(layouts))}")
    order = [s for s in set_names() if s in found]
    created = datetime.datetime.fromtimestamp(max(v[3] for v in found.values()),
                                              datetime.timezone.utc)
    return render_asset_cfg(version, region, layouts.pop(),
                            [(s, found[s][1], found[s][2]) for s in order],
                            created.strftime("%Y-%m-%dT%H:%M:%SZ"), pkg_md5)


def mirror_pkg_md5(out):
    """pkg_version_md5 for a packed folder whose source is gone: carried over from the existing
    gameassets.cfg, else read from the game chunk that holds pkg_version (7z e -so)."""
    try:
        with open(os.path.join(out, ASSET_CFG), encoding="utf-8") as fh:
            got = asset_cfg_pkg_md5(fh.read())
        if got:
            return got
    except OSError:
        pass
    idx = os.path.join(out, "game", "INDEX")
    if not os.path.isfile(idx) or not sevenzip(required=False):
        return None
    with open(idx) as fh:
        index = parse_index(fh.read(), "game")
    for name, _, _ in index:
        arc = os.path.join(out, "game", name)
        try:
            if "pkg_version" not in slt_listing(list_archive(arc)):
                continue
        except OSError:
            return None
        h = hashlib.md5()
        p = popen_hidden([sevenzip(), "e", "-so", arc, "pkg_version"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=_7z_env())
        for b in iter(lambda: p.stdout.read(1 << 20), b""):
            h.update(b)
        if p.wait() == 0:
            log(f"pkg_version_md5 read from game/{name}")
            return h.hexdigest()
        return None
    return None


def write_asset_cfg(out, version, region, pkg_md5=None):
    if pkg_md5 is None:
        pkg_md5 = mirror_pkg_md5(out)
    if not pkg_md5:
        pkg_md5 = None
        log(f"NOTE: no pkg_version in {out} — {ASSET_CFG} gets no pkg_version_md5 (downloads "
            f"of it cannot be verified file by file)")
    text = describe_mirror(out, version, region, pkg_md5)
    parse_asset_cfg(text, "generated " + ASSET_CFG)          # self-check
    p = os.path.join(out, ASSET_CFG)
    with open(p + ".tmp", "w", newline="\n") as fh:
        fh.write(text)
    os.replace(p + ".tmp", p)
    log(f"wrote {p}")
    return p


# ---------------------------------------------------------------- repack (recompress in place)
REPACK_DIR = ".repack"


def chunk_methods(entries):
    """'stored' (every non-empty file is Copy), 'compressed' (every one uses LZMA/LZMA2/…,
    no Copy), 'mixed', or 'empty'. The dictionary size in Method depends on the data size and
    the 7z version, so the exact level can't be read back from an archive."""
    kinds = set()
    for e in entries:
        m = e.get("Method", "").strip()
        if slt_is_dir(e) or not m:
            continue
        kinds.add("stored" if m.split() == ["Copy"] else
                  "compressed" if "Copy" not in m.split() else "mixed")
    if not kinds:
        return "empty"
    return kinds.pop() if len(kinds) == 1 else "mixed"


def mirror_sets(out):
    """Chunked sets of a packed folder in pack order (game, then audio-* a-z), each with its
    parsed INDEX. Refuses sets that have chunks but no INDEX (pack still running)."""
    sets = []
    for s in set_names():
        d = os.path.join(out, s)
        if not os.path.isdir(d):
            continue
        idx = os.path.join(d, "INDEX")
        if os.path.isfile(idx):
            with open(idx) as fh:
                text = fh.read()
            try:
                sets.append((s, parse_index(text, s)))
            except SystemExit:
                raise PackError(f"{s}/INDEX is malformed")
        elif any(re.search(r'\.c\d+\.7z(\.tmp)?$', f) for f in os.listdir(d)):
            raise PackError(f"{s}: has chunks but no INDEX — still being packed?")
        elif any(re.search(r'\.7z\.\d{3}$', f) for f in os.listdir(d)):
            raise PackError(f"{s}: multi-volume layout — repack handles chunked-7z mirrors only")
    if not any(s == "game" for s, _ in sets):
        raise PackError(f"no game/INDEX in {out} — not a chunked mirror made by `pack`")
    sets.sort(key=lambda x: (x[0] != "game", x[0]))
    return sets


def write_index(out, s, index):
    idx = os.path.join(out, s, "INDEX")
    text = "".join(f"{name} {size} {sha}\n" for name, size, sha in index)
    with open(idx) as fh:
        if fh.read() == text:
            return                               # unchanged: keep its mtime (cfg 'created')
    with open(idx + ".tmp", "w") as fh:
        fh.write(text)
    os.replace(idx + ".tmp", idx)


def repack_version(out, version):
    if version:
        return version
    try:
        with open(os.path.join(out, ASSET_CFG)) as fh:
            m = re.search(r'^\s*version\s*=\s*(\S+)\s*$', fh.read(), re.M)
        if m and VERSION_RE.match(m.group(1)):
            return m.group(1)
    except OSError:
        pass
    return os.path.basename(out)


def repack(out, version, level=9, min_free=5 << 30, threads=None, force=False):
    """Recompress every chunk of a chunked mirror at `level`, in place, one at a time.
    Resumable (state in OUT/.repack/); a failure leaves the current chunk untouched."""
    if not sevenzip(required=False):
        raise PackError("`7z` not found (install p7zip-full / 7zip)")
    out = os.path.realpath(out)
    if not os.path.isdir(out):
        raise PackError(f"not a directory: {out}")
    version = repack_version(out, version)
    if not VERSION_RE.match(version):
        raise PackError(f"can't tell the version of {out} — pass -v X.Y.Z")
    if not 0 <= level <= 9:
        raise PackError("--level must be 0-9")
    lock = os.path.join(out, ".lock")
    try:
        os.mkdir(lock)
    except FileExistsError:
        raise PackError(f"another pack/repack run holds {lock} (remove it if none is running)")
    try:
        _repack_locked(out, version, level, min_free, threads, force)
    finally:
        os.rmdir(lock)


def _repack_locked(out, version, level, min_free, threads, force):
    if os.path.exists(os.path.join(out, ".plan")):
        raise PackError(f"{out}/.plan exists. If that pack finished, delete .plan (it is only "
                        f"a resume aid and must not be published); a later `pack` resume would "
                        f"rewrite INDEX from its pre-repack hashes. If it did not finish, "
                        f"finish it first.")
    sets = mirror_sets(out)
    state = os.path.join(out, REPACK_DIR)
    os.makedirs(state, exist_ok=True)
    meta_f = os.path.join(state, "META.json")
    if os.path.exists(meta_f):
        with open(meta_f) as fh:
            meta = json.load(fh)
        if meta.get("level") != level:
            log(f"note: this repack was started with --level {meta.get('level')}; keeping it "
                f"so the chunks don't mix levels (--level {level} ignored)")
            level = meta.get("level")
        log(f"resuming repack (state in {state})")
    else:
        with open(meta_f + ".tmp", "w") as fh:
            json.dump({"version": version, "level": level}, fh)
        os.replace(meta_f + ".tmp", meta_f)
    region = "global"
    pkg_md5 = mirror_pkg_md5(out)
    work = os.path.join(state, "work")
    nall = sum(len(ix) for _, ix in sets)
    before = sum(sz for _, ix in sets for _, sz, _ in ix)
    log(f"repacking {out} ({GAME_ID} {version}): {nall} chunk(s), {human(before)}, "
        f"target level {level}" + (f", {threads} thread(s)" if threads else ""))
    k = 0
    for si, (s, index) in enumerate(sets):
        sdir = os.path.join(state, s)
        os.makedirs(sdir, exist_ok=True)
        for i, (name, isize, isha) in enumerate(index):
            k += 1
            tag = f"{s}/{name} [{k}/{nall}]"
            arc = os.path.join(out, s, name)
            done_f = os.path.join(sdir, name + ".done")
            pend_f = os.path.join(sdir, name + ".pending")
            new = repack_chunk(arc, tag, isize, isha, level, min_free, threads, force,
                               done_f, pend_f, work, os.path.join(sdir, name + ".log"))
            if new != (isize, isha):
                index[i] = (name, *new)
                # keep the mirror self-consistent after every replaced chunk
                write_index(out, s, index)
                write_sha256sums(out, [x for x, _ in sets])
                write_asset_cfg(out, version, region, pkg_md5)
    for s, index in sets:
        write_index(out, s, index)
    write_sha256sums(out, [x for x, _ in sets])
    cfg = write_asset_cfg(out, version, region, pkg_md5)
    with open(cfg) as fh:
        parse_asset_cfg(fh.read(), cfg)
    update_parent_index(out, version)
    rmtree(state)
    after = sum(sz for _, ix in sets for _, sz, _ in ix)
    log(f"repack complete: {human(before)} -> {human(after)} (level {level}); INDEX, "
        f"SHA256SUMS and {ASSET_CFG} rewritten, {REPACK_DIR}/ removed")


def repack_chunk(arc, tag, isize, isha, level, min_free, threads, force, done_f, pend_f,
                 work, logf):
    """One chunk. Returns its (size, sha256) afterwards (unchanged when skipped)."""
    if not os.path.isfile(arc):
        raise PackError(f"{tag}: missing")
    cur = os.path.getsize(arc)
    d = (_read_marker(done_f) or "").split()
    if len(d) == 3 and d[0] == str(level) and int(d[1]) == cur:
        log(f"{tag}: already at level {level}, skipping")
        return int(d[1]), d[2]
    p = (_read_marker(pend_f) or "").split()
    if len(p) == 3 and p[0] == str(level) and int(p[1]) == cur \
       and sha256_file(arc) == p[2]:
        _write_marker(done_f, " ".join(p))       # replaced, but stopped before the marker
        os.remove(pend_f)
        log(f"{tag}: replaced in an earlier run, marking done")
        return int(p[1]), p[2]
    if os.path.exists(pend_f):
        os.remove(pend_f)
    if cur != isize or sha256_file(arc) != isha:
        raise PackError(f"{tag}: does not match its INDEX entry (size/sha256) — mirror "
                        f"inconsistent; not touching it")
    try:
        text = list_archive(arc)
    except OSError as e:
        raise PackError(str(e))
    entries = slt_entries(text)
    bad = archive_problems(entries)
    if bad:
        raise PackError(f"{tag}: unsafe entries in the archive: "
                        + ", ".join(f"{n!r} ({w})" for n, w in bad[:5]))
    kind = chunk_methods(entries)
    if not force and (kind == "empty" or (kind == "stored" and level == 0)
                      or (kind == "compressed" and level > 0)):
        log(f"{tag}: already {kind}" + (" (exact level unknown; --force recompresses)"
                                        if kind == "compressed" else "") + ", skipping")
        _write_marker(done_f, f"{level} {isize} {isha}")
        return isize, isha
    old = slt_listing(text, crc=True)
    paths = sorted(old)
    if any(c in x for x in paths for c in "*?\r\n"):
        raise PackError(f"{tag}: entry names with * ? CR or LF can't go through a 7z list file")
    usize = sum(sz for sz, _ in old.values() if sz != "D")
    need = max(2 * isize, isize + usize) + min_free
    free = shutil.disk_usage(os.path.dirname(arc)).free
    if free < need:
        raise PackError(f"{tag}: not enough space: {human(free)} free, need {human(need)} "
                        f"(extracted copy + new archive + min-free {human(min_free)}). Free "
                        f"space or lower --min-free, then re-run.")
    tmp = arc + ".tmp"
    ok = False
    try:
        rmtree(work)
        os.makedirs(work)
        if os.path.exists(tmp):
            os.remove(tmp)                       # never let `7z a` update a stale archive
        open(logf, "w").close()
        log(f"{tag}: extracting ({human(usize)})")
        with open(logf, "ab") as lf:
            rc = run_hidden([sevenzip(), "x", "-y", "-bd", f"-o{work}", arc], stdout=lf,
                                stderr=lf, env=_7z_env()).returncode
        if rc != 0:
            raise PackError(f"{tag}: 7z x failed (exit {rc}, see {logf})")
        listf = work + ".list"
        with open(listf, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("".join(x + "\n" for x in paths))
        log(f"{tag}: compressing at level {level}")
        with open(logf, "ab") as lf:
            rc = run_hidden([sevenzip(), "a", "-t7z", *sevenzip_add_args(level, threads),
                                 "-scsUTF-8", "-bd", "-y", tmp, "@" + listf], cwd=work,
                                stdout=lf, stderr=lf, env=_7z_env()).returncode
        if rc != 0:
            raise PackError(f"{tag}: 7z a failed (exit {rc}, see {logf})")
        with open(logf, "ab") as lf:
            rc = run_hidden([sevenzip(), "t", "-bd", tmp], stdout=lf, stderr=lf,
                                env=_7z_env()).returncode
        if rc != 0:
            raise PackError(f"{tag}: 7z t failed for the new archive (see {logf})")
        got = pack_archive_listing(tmp, crc=True)
        if got != old:
            miss = sorted(set(old) - set(got))[:5]
            extra = sorted(set(got) - set(old))[:5]
            diff = sorted(x for x in set(old) & set(got) if old[x] != got[x])[:5]
            raise PackError(f"{tag}: new listing differs from the old one (missing {miss}, "
                            f"extra {extra}, size/CRC differs {diff}) — not replacing")
        nsize, nsha = os.path.getsize(tmp), sha256_file(tmp)
        _write_marker(pend_f, f"{level} {nsize} {nsha}")
        os.replace(tmp, arc)
        _write_marker(done_f, f"{level} {nsize} {nsha}")
        os.remove(pend_f)
        ok = True
        log(f"{tag}: {human(isize)} -> {human(nsize)}")
        return nsize, nsha
    finally:
        if not ok and os.path.exists(tmp):
            os.remove(tmp)
        rmtree(work)
        if os.path.exists(work + ".list"):
            os.remove(work + ".list")


# ---------------------------------------------------------------- mirror root index
def build_root_index(root):
    """gameassets-index.cfg text from every <root>/<X.Y.Z>/gameassets.cfg (valid ones only)."""
    entries = []
    for d in sorted(os.listdir(root), key=lambda x: version_key(x) if VERSION_RE.match(x) else ()):
        p = os.path.join(root, d, ASSET_CFG)
        if not VERSION_RE.match(d) or not os.path.isfile(p):
            continue
        with open(p, encoding="utf-8") as fh:
            try:
                c = parse_asset_cfg(fh.read(), p)
            except SystemExit:
                log(f"WARNING: {p} is not valid — left out of the index")
                continue
        if c["version"] != d:
            log(f"WARNING: {p} says version {c['version']} but lives in {d}/ — left out")
            continue
        entries.append({"version": d, "languages": c["languages"], "total_size": c["total_size"]})
    return render_root_index(entries), entries


def write_root_index(root):
    root = os.path.realpath(root)
    if not os.path.isdir(root):
        die(f"not a directory: {root}")
    text, entries = build_root_index(root)
    parse_root_index(text, "generated " + INDEX_CFG)          # self-check
    write_text(os.path.join(root, INDEX_CFG), text, 0o644)
    log(f"wrote {os.path.join(root, INDEX_CFG)} ({len(entries)} version(s): "
        f"{', '.join(e['version'] for e in entries) or 'none'})")
    return entries


def update_parent_index(out, version):
    """Packing into <root>/<X.Y.Z>: (re)write <root>/gameassets-index.cfg."""
    if os.path.basename(os.path.realpath(out)) != version:
        return
    root = os.path.dirname(os.path.realpath(out))
    try:
        write_root_index(root)
    except (OSError, SystemExit) as e:
        log(f"WARNING: could not update {os.path.join(root, INDEX_CFG)}: {e}")
