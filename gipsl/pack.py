"""Mirror builder: pack an install into a chunked mirror version folder
(<set>/Genshin-<ver>-<set>.cNNN.7z + INDEX + SHA256SUMS + gameassets.cfg schema 3 with content
hashes), recompress one in place (repack), and maintain the mirror root index
(gameassets-index.cfg).

`pack_for_mirror` (GUI "Pack for mirror…", CLI `pack GAME_DIR OUT_ROOT`) is the user-facing flow:
the output goes to OUT_ROOT/<version>/ (never inside the game, and the game never inside it),
the game is only read — never changed or deleted — and files a patch replaced are packed as
their verified stock copies. Which files are packed is decided by contenthash (the same rule
that computes the content hash), so launcher state, caches, logs and backups never end up in a
mirror. `--delete-source` (mirror maintenance only, CLI, needs a second explicit flag) is the
only code path that removes anything from a source."""
import argparse, datetime, hashlib, json, os, re, shutil, subprocess, threading, zlib
from .common import run_hidden, popen_hidden

from .common import (ASSET_CFG, AUDIO_PACKS, GAME_ID, INDEX_CFG, LAUNCH_CFG,
                     PATCH_MARKER, STATE_DIR, VERSION_RE, Overall, _7z_env, _read_marker,
                     _write_marker, archive_problems, check_cancel, ctx, die, human,
                     list_archive, log, md5_file, popen_flags, rmtree, set_names, sevenzip,
                     sha256_file, slt_entries, slt_is_dir, slt_listing, terminate_tree,
                     version_key, write_text)
from .cfg import (asset_cfg_content, asset_cfg_pkg_md5, parse_asset_cfg, parse_index,
                  parse_root_index, render_asset_cfg, render_root_index)
from . import contenthash

LANG_DIRS = list(AUDIO_PACKS.items())            # (set suffix, AudioAssets/ folder)
PACK_EXCLUDE = {".GenshinManager.json", "config.ini", LAUNCH_CFG}
STAGE = "stage"                                  # .plan/stage: stock copies of patched files
PACKING_TXT = "PACKING.txt"
CONTENT_TXT = "CONTENT.txt"
COMPRESS_RATIO = 0.95        # game data is mostly compressed already: archive ~ 95 % (level>0)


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


def pack_set_of(rel, languages=None):
    """Game-root-relative path -> set name ('game', 'audio-<Lang>') or None (excluded, or a
    voice-over not in `languages` when given). Same exclusions as the content hash."""
    c = contenthash.component_of(rel)
    if c is None:
        return None
    if c.startswith("audio:"):
        lang = c[6:]
        if languages is not None and lang not in languages:
            return None
        return f"audio-{lang}"
    return "game"                                # incl. videos (they are part of the game set)


def nested(a, b):
    """True if a and b (realpaths) are the same or one contains the other."""
    a, b = os.path.realpath(a), os.path.realpath(b)
    return a == b or (a + os.sep).startswith(b.rstrip(os.sep) + os.sep) or \
        (b + os.sep).startswith(a.rstrip(os.sep) + os.sep)


def stock_subs(src):
    """{rel: stock file rel (game-relative)} for patch targets that are currently patched,
    and the set of patch-added files (never packed). Read-only."""
    pv = contenthash.pv_table(src)
    state = contenthash._state(src)
    added = {rel for rel, r in state.items() if isinstance(r, dict) and r.get("added")}
    md5_of = lambda key, path: md5_file(path)
    subs = {}
    cands = set(state)
    sd = os.path.join(src, STATE_DIR, "stock")
    for r, _, fs in os.walk(sd):
        for f in fs:
            cands.add(os.path.relpath(os.path.join(r, f), sd).replace(os.sep, "/"))
    for rel, _ in contenthash.walk(src):
        if os.path.isfile(os.path.join(src, *rel.split("/")) + ".orig"):
            cands.add(rel)
    for rel in sorted(cands - added):
        if not os.path.isfile(os.path.join(src, *rel.split("/"))) or contenthash.excluded(rel):
            continue
        got = contenthash.stock_source(src, rel, pv, state, md5_of)
        if got:
            subs[rel] = got[1]
    return subs, added


def pack_check_source(src, exe_packed=False, subs=None):
    """Region + unpatched check, done on every run before anything can be deleted.
    exe_packed: GenshinImpact.exe is in a finished chunk (may already be deleted).
    subs: patched files that will be packed from their stock copy instead."""
    if os.path.exists(os.path.join(src, "YuanShen.exe")):
        raise PackError("this is a CN (YuanShen) install — only global builds are supported")
    if not exe_packed and not os.path.exists(os.path.join(src, "GenshinImpact.exe")):
        raise PackError(f"{src} has no GenshinImpact.exe — not a game root")
    rel = "GenshinImpact_Data/Plugins/Astrolabe.dll"
    dll = os.path.join(src, *rel.split("/"))
    if os.path.isfile(dll) and rel not in (subs or {}):
        with open(dll, "rb") as fh:
            if PATCH_MARKER in fh.read():
                raise PackError(f"{dll} is the LunaGC patch DLL and there is no verified stock "
                                f"copy of it — mirrors must be unpatched (restore the stock "
                                f"files first: `gi-ps-launcher.py patch --restore GAME_DIR`)")
    return "global"


def plan_files(src, languages=None):
    """[(rel, size | 'D')] of everything a pack of src contains (files of the packed sets +
    empty directories), the stock substitutions and the odd entries (symlinks)."""
    subs, added = stock_subs(src)
    entries, odd = [], []
    for root, dirs, files in os.walk(src):
        rr = os.path.relpath(root, src).replace(os.sep, "/")
        rr = "" if rr == "." else rr + "/"
        dirs[:] = [d for d in dirs if not contenthash.excluded_dir(rr + d)]
        for name in dirs + files:
            full = os.path.join(root, name)
            rel = rr + name
            if os.path.islink(full):
                if pack_set_of(rel, languages):
                    odd.append(rel)
                continue
            if name in files:
                if rel in added or not pack_set_of(rel, languages):
                    continue
                if not os.path.isfile(full):
                    odd.append(rel); continue
                s = rel in subs and os.path.join(src, *subs[rel].split("/"))
                entries.append((rel, os.path.getsize(s or full)))
            elif not os.listdir(full) and pack_set_of(rel + "/x", languages):
                entries.append((rel, "D"))       # empty dir: archive it explicitly
    return entries, subs, odd


def pack_make_plan(src, plan, version, chunk, level, languages=None, cache_dir=None):
    """Walk src once and cut each set into chunks by cumulative size; hash the content.
    Written to plan.tmp then renamed, so a half-written plan is never reused."""
    entries, subs, odd = plan_files(src, languages)
    region = pack_check_source(src, subs=subs)
    tmp = plan + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    if odd:
        raise PackError("source has symlinks/special files, refusing: " + ", ".join(odd[:5]))
    if any(c in rel for rel, _ in entries for c in "*?\r\n"):
        raise PackError("paths containing * ? CR or LF are not supported by 7z list files")
    sets = {}
    for rel, size in sorted(entries):
        s = pack_set_of(rel if size != "D" else rel + "/x", languages)
        if s:
            sets.setdefault(s, []).append([rel, size])
    if not sets:
        raise PackError(f"nothing to pack in {src}")
    if "game" not in sets:
        raise PackError(f"{src} has no game files to pack")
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
    for rel in subs:
        log(f"{rel} is patched: packing its verified stock copy {subs[rel]}")
    log("computing the content hash of what is packed ...")
    content = contenthash.compute_full(src, cache_dir, contenthash.progress_logger("hashing"))
    langs = sorted(s[6:] for s in sets if s != "game")
    pv = os.path.join(src, "pkg_version")
    with open(os.path.join(tmp, "META.json"), "w") as fh:
        json.dump({"version": version, "chunk": chunk, "src": src, "region": region,
                   "unpatched": True, "level": level, "languages": langs, "subs": subs,
                   "content": content,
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


def run_7z(cmd, cwd, logf, ov=None, watch=None, base=0, size=0):
    """A 7z child that a GUI Cancel kills (registered with the job context). With ov, 7z's
    own percentage (-bsp2, on stderr) moves the overall progress from `base` across `size`
    bytes, and the phase shows how much of the archive is written."""
    c = ctx()
    if ov is not None and size:                  # -bd would switch the percentage off
        cmd = cmd[:2] + ["-bsp2"] + [x for x in cmd[2:] if x != "-bd"]
    with open(logf, "ab") as lf:
        p = popen_hidden(cmd, cwd=cwd, stdout=lf,
                         stderr=subprocess.PIPE if ov is not None and size else lf,
                         stdin=subprocess.DEVNULL, env=_7z_env(), **popen_flags())
    reader = None
    if p.stderr is not None:
        def read():
            from .common import set_ctx
            set_ctx(c)                           # progress goes to the same job (GUI) as 7z's
            pct_re = re.compile(rb'(\d{1,3})%')
            with open(logf, "ab") as lf:
                for data in iter(lambda: p.stderr.read1(4096) if hasattr(p.stderr, "read1")
                                 else p.stderr.read(4096), b""):
                    got = pct_re.findall(data)
                    if got:
                        pct = min(int(got[-1]), 100)
                        ov.set_done(base + size * pct // 100)
                    text = re.sub(rb'\s*\d{1,3}%[^\x08\n]*', b"", data.replace(b"\x08", b""))
                    if text.strip():
                        lf.write(text)
        reader = threading.Thread(target=read, daemon=True, name="7z-progress")
        reader.start()
    if c is not None:
        with c.lock:
            c.procs.add(p)
    try:
        while True:
            try:
                return p.wait(1)
            except subprocess.TimeoutExpired:
                pass
            if c is not None and c.cancelled.is_set():
                terminate_tree(p)
                p.wait()
                check_cancel()
            if ov is not None and watch and os.path.exists(watch):
                ov.set_phase(f"{human(os.path.getsize(watch))} written")
    except KeyboardInterrupt:
        terminate_tree(p)
        raise
    finally:
        if reader is not None:
            reader.join(5)
        if c is not None:
            with c.lock:
                c.procs.discard(p)


def pack(src, out, version, chunk, min_free, delete_source, level=9, languages=None,
         cache_dir=None, keep_plan=True):
    """Pack an install into OUT/<set>/Genshin-<ver>-<set>.cNNN.7z + INDEX + SHA256SUMS
    + gameassets.cfg. Resumable: the plan is made once; finished chunks are skipped.
    Returns the content hash result recorded in the cfg."""
    if not sevenzip(required=False):
        raise PackError("`7z` not found (install p7zip-full / 7zip)")
    if not os.path.isdir(src):
        raise PackError(f"not a directory: {src}")
    if not VERSION_RE.match(version):
        raise PackError(f"bad version '{version}' (pass -v X.Y.Z)")
    src = os.path.realpath(src)
    out = os.path.realpath(out)
    if nested(src, out):
        raise PackError("SRC_DIR and OUT_DIR must not contain each other")
    if cache_dir and nested(src, cache_dir):
        raise PackError(f"the hash cache {cache_dir} must not be inside {src}")
    if not os.path.exists(os.path.join(out, ".plan")):
        subs, _ = stock_subs(src)
        pack_check_source(src, subs=subs)        # refuse early, before OUT_DIR is created
        if delete_source and subs:
            raise PackError("--delete-source: the source is patched (" + ", ".join(subs)
                            + ") — restore the stock files first (`patch --restore`)")
    os.makedirs(out, exist_ok=True)
    plan = os.path.join(out, ".plan")
    lock = os.path.join(out, ".lock")
    take_lock(lock)
    try:
        content = _pack_locked(src, out, plan, version, chunk, min_free, delete_source, level,
                               languages, cache_dir)
    finally:
        rmtree(lock)
    if not keep_plan:
        rmtree(plan)
        log(f"removed {plan} (resume data with the source path — never published)")
    return content


def take_lock(lock):
    """OUT/.lock with the owner's pid; a lock left by a crashed/killed run (dead pid) is taken
    over, so Resume works without manual cleanup."""
    for _ in range(3):
        try:
            os.mkdir(lock)
            with open(os.path.join(lock, "pid"), "w") as fh:
                fh.write(str(os.getpid()))
            return
        except FileExistsError:
            try:
                with open(os.path.join(lock, "pid")) as fh:
                    pid = int(fh.read().strip() or 0)
            except (OSError, ValueError):
                pid = 0
            from .server import pid_alive
            if pid and pid_alive(pid):
                raise PackError(f"another pack run (pid {pid}) is working on this folder — wait "
                                f"for it to finish")
            log(f"taking over the lock of an earlier pack run that did not finish ({lock})")
            rmtree(lock)
    raise PackError(f"cannot take the lock {lock}")


def _pack_locked(src, out, plan, version, chunk, min_free, delete_source, level, languages,
                 cache_dir):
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
        if languages is not None and "languages" in meta and \
                sorted(languages) != sorted(meta["languages"]):
            log(f"note: the existing plan packs voice-overs {', '.join(meta['languages']) or 'none'}; "
                f"keeping them (start with a new output folder to change that)")
        if delete_source and meta.get("subs"):
            raise PackError("--delete-source: this plan packs stock copies of patched files — "
                            "restore the stock files first")
        log(f"resuming with existing plan {plan}")
    else:
        if os.path.exists(plan):
            raise PackError(f"{plan} exists without META.json — inspect/remove it")
        log(f"planning {src} (chunk {human(chunk)}) ...")
        pack_make_plan(src, plan, version, chunk, level, languages, cache_dir)
        log(f"plan written to {plan}")
        with open(meta_f) as fh:
            meta = json.load(fh)
    region = meta.get("region", "global")        # plans from patcher < 2.0 have no region
    level = meta.get("level", 0)
    subs = meta.get("subs") or {}

    sets = sorted(d for d in os.listdir(plan) if os.path.isdir(os.path.join(plan, d))
                  and d != STAGE)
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
    pack_check_source(src, exe_packed, subs)     # every run, also when resuming
    log(f"sets: {' '.join(sets)}   total {human(total)}, already done {human(done_b)}"
        f"   level={level}   delete-source={'yes' if delete_source else 'no'}")
    nall = sum(len(chunks[s]) for s in sets)
    k = 0
    with Overall(total, done_b, "packing") as ov:
        for s in sets:
            os.makedirs(os.path.join(out, s), exist_ok=True)
            n = len(chunks[s])
            for c, items in chunks[s]:
                k += 1
                check_cancel()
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
                ov.set_step(f"chunk {k}/{nall}: compressing ({s})")
                open(logf, "w").close()
                if os.path.exists(arc):
                    # finalised archive, but the run stopped before the marker: re-verify
                    log(f"{tag}: finished archive without marker, re-verifying")
                    pack_verify(arc, items, logf)
                else:
                    _archive_chunk(src, plan, pdir, c, items, subs, tag, out, tmp, arc, logf,
                                   level, min_free, b, ov, done_b)
                sha = sha256_file(arc)
                if delete_source:
                    log(f"{tag}: verified, checking sources against it and deleting them")
                    pack_delete_verified(src, items, arc, tag)
                with open(done_f + ".tmp", "w") as fh:
                    fh.write(f"{name} {os.path.getsize(arc)} {sha}\n")
                os.replace(done_f + ".tmp", done_f)
                done_b += b
                ov.set_done(done_b, force=True)
                log(f"{tag}: done   [overall {human(done_b)} / {human(total)}]")
            idx = os.path.join(out, s, "INDEX")
            with open(idx + ".tmp", "w") as fh:
                for c, _ in chunks[s]:
                    with open(os.path.join(plan, s, c + ".done")) as d:
                        fh.write(d.read())
            os.replace(idx + ".tmp", idx)
            log(f"{s}: complete, {n} chunk(s), INDEX written")
        ov.set_step("finishing")
        content = meta.get("content")
        if content and not delete_source:
            # the hash was taken when planning: the source must still be the same now
            ov.set_phase("re-checking the content hash")
            now = contenthash.compute_full(src, cache_dir)
            if now["content_hash"] != content["content_hash"] or now["audio"] != content["audio"]:
                raise PackError(f"the game changed while it was packed (content hash "
                                f"{contenthash.short(content['content_hash'])} when planned, "
                                f"{contenthash.short(now['content_hash'])} now) — start again "
                                f"with a new output folder")
        packed_langs = [s[6:] for s in sets if s != "game"]
        if content:
            content = dict(content, audio={l: h for l, h in (content.get("audio") or {}).items()
                                           if l in packed_langs})
        write_sha256sums(out, sets)
        write_asset_cfg(out, version, region, meta.get("pkg_version_md5"), content)
        if content:
            write_content_txt(out, version, content, subs, packed_langs)
        write_packing_txt(out, version)
        update_parent_index(out, version)
    if delete_source:
        for root, dirs, files in os.walk(src, topdown=False):
            if root != src and not os.listdir(root):
                os.rmdir(root)
        left = [x for x in os.listdir(src) if x not in PACK_EXCLUDE]
        if left:
            log(f"WARNING: unexpected leftovers in {src}: {', '.join(left[:5])}")
    log(f"all sets complete: {out}  (SHA256SUMS + {ASSET_CFG} written)")
    return content


def _archive_chunk(src, plan, pdir, c, items, subs, tag, out, tmp, arc, logf, level, min_free,
                   b, ov, base=0):
    for rel, sz in items:                        # every planned source, planned size
        full = os.path.join(src, *subs[rel].split("/")) if rel in subs else os.path.join(src, rel)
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
        os.remove(tmp)                           # never let `7z a` update a stale archive
    listf = os.path.join(pdir, c + ".list")
    direct = [rel for rel, _ in items if rel not in subs]
    staged = [rel for rel, _ in items if rel in subs]
    with open(listf, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("".join(rel + "\n" for rel in direct))
    log(f"{tag}: archiving -> {os.path.relpath(arc, out)}")
    a7 = [sevenzip(), "a", "-t7z", *sevenzip_add_args(level), "-scsUTF-8", "-bd", "-y", tmp]
    try:
        if direct:
            sb = sum(sz for rel, sz in items if rel in subs and sz != "D")
            rc = run_7z(a7 + ["@" + listf], src, logf, ov, tmp, base, b - sb)
            if rc != 0:
                raise PackError(f"{tag}: 7z a failed (exit {rc}, see {logf}); sources untouched")
        if staged:
            # stock copies of patched files: staged under their game paths, added second
            sdir = os.path.join(plan, STAGE, os.path.basename(pdir), c)
            rmtree(sdir)
            for rel in staged:
                dst = os.path.join(sdir, *rel.split("/"))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(os.path.join(src, *subs[rel].split("/")), dst)
            slist = os.path.join(pdir, c + ".stock.list")
            with open(slist, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("".join(rel + "\n" for rel in staged))
            log(f"{tag}: adding stock copies of {', '.join(staged)}")
            rc = run_7z(a7 + ["@" + slist], sdir, logf, ov, tmp)
            rmtree(sdir)
            if rc != 0:
                raise PackError(f"{tag}: 7z a failed for the stock copies (exit {rc}, see {logf})")
        log(f"{tag}: testing")
        ov.set_phase("testing")
        pack_verify(tmp, items, logf)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    os.replace(tmp, arc)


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


def write_content_txt(out, version, content, subs, langs):
    """Human-readable record of the packed content (hashes, modified paths, stock copies)."""
    L = [f"# {GAME_ID} {version} — content of this mirror version (written by pack)",
         "# content_hash = sha256 over the sorted lines '<path>\\t<size>\\t<md5>\\n' of every",
         "# game file (voice-overs and cutscene videos separate; launcher state, caches, logs",
         "# and backups excluded). The launcher checks it after every download.", ""]
    L += contenthash.describe(dict(content, audio={l: h for l, h in content["audio"].items()
                                                   if l in langs},
                                   substituted=[f"{r} <- {s}" for r, s in sorted(subs.items())]))
    write_text(os.path.join(out, CONTENT_TXT), "\n".join(L) + "\n", 0o644)


def write_packing_txt(out, version):
    root = os.path.dirname(os.path.realpath(out))
    text = f"""How to host this mirror version ({GAME_ID} {version})
{'=' * 60}

This folder was written by {PACKER_NAME()} "Pack for mirror". It holds the game in
chunked 7z archives (game/, audio-<Language>/), one INDEX per set, SHA256SUMS and
gameassets.cfg (schema 3, with the content hash of the packed files). The folder above it
({os.path.basename(root)}/) holds gameassets-index.cfg, which lists every version folder next
to it.

1. Upload the ROOT folder ({os.path.basename(root)}/, i.e. gameassets-index.cfg and the
   {version}/ folder) as-is to any static HTTPS host (a web server directory, object storage
   with public read, ...). No server-side code is needed; plain file downloads are enough.
   Keep the folder names and file names exactly as they are.
2. In the launcher: Game library -> Add mirror URL... -> the URL of that root folder
   (the one that serves gameassets-index.cfg), e.g. https://example.org/genshin/
3. The version shows up in the download list. After a download the launcher checks the
   game files against the content hash in gameassets.cfg.

Do not upload a ".plan" or ".lock" folder if one is present (an unfinished pack: resume data
that contains local paths). Re-run the same pack to resume an interrupted one.
"""
    write_text(os.path.join(out, PACKING_TXT), text, 0o644)


def PACKER_NAME():
    from .common import PACKER_ID
    return PACKER_ID

# ---------------------------------------------------------------- describe / cfg / root index
def describe_mirror(out, version, region, pkg_md5=None, content=None):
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
                            created.strftime("%Y-%m-%dT%H:%M:%SZ"), pkg_md5, content)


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


def mirror_content(out):
    """The content hashes of an existing gameassets.cfg (carried through --cfg-only/repack:
    neither changes the packed files), or None."""
    try:
        with open(os.path.join(out, ASSET_CFG), encoding="utf-8") as fh:
            return asset_cfg_content(fh.read())
    except OSError:
        return None


def write_asset_cfg(out, version, region, pkg_md5=None, content=None):
    if pkg_md5 is None:
        pkg_md5 = mirror_pkg_md5(out)
    if not pkg_md5:
        pkg_md5 = None
        log(f"NOTE: no pkg_version in {out} — {ASSET_CFG} gets no pkg_version_md5 (downloads "
            f"of it cannot be verified file by file)")
    if content is None:
        content = mirror_content(out)
    text = describe_mirror(out, version, region, pkg_md5, content)
    parse_asset_cfg(text, "generated " + ASSET_CFG)          # self-check
    p = os.path.join(out, ASSET_CFG)
    with open(p + ".tmp", "w", newline="\n") as fh:
        fh.write(text)
    os.replace(p + ".tmp", p)
    log(f"wrote {p}")
    return p


# ---------------------------------------------------------------- user-facing: pack for mirror
def default_out_root(game):
    """Sibling of the game folder: <game parent>/packed/."""
    return os.path.join(os.path.dirname(os.path.realpath(game).rstrip(os.sep)), "packed")


def game_version(game, version=None):
    if version:
        if not VERSION_RE.match(version):
            raise PackError(f"bad version '{version}' (X.Y.Z)")
        return version
    from .cfg import detect_installed
    try:
        return detect_installed(game)[0]
    except SystemExit:
        base = os.path.basename(os.path.realpath(game).rstrip(os.sep))
        if VERSION_RE.match(base):
            return base
        raise PackError(f"can't tell the version of {game} — pass -v X.Y.Z")


def estimate(game, languages=None, level=9):
    """(bytes to pack, estimated archive size) — stats only."""
    entries, _, _ = plan_files(game, languages)
    total = sum(sz for _, sz in entries if sz != "D")
    return total, int(total if level == 0 else total * COMPRESS_RATIO)


def pack_for_mirror(game, out_root, version=None, level=9, chunk=2 << 30, languages=None,
                    cache_dir=None, min_free=1 << 30):
    """GUI "Pack for mirror…" / CLI `pack GAME_DIR OUT_ROOT`: OUT_ROOT/<version>/ +
    OUT_ROOT/gameassets-index.cfg. Never writes into or deletes anything from the game.
    Resumable (re-run with the same arguments). Returns {out, version, content}."""
    if not os.path.isfile(os.path.join(game, "GenshinImpact.exe")):
        raise PackError(f"{game} has no GenshinImpact.exe — not a (global) game folder")
    version = game_version(game, version)
    out_root = os.path.realpath(os.path.expanduser(out_root))
    out = os.path.join(out_root, version)
    for o in (out_root, out):
        if nested(game, o):
            raise PackError(f"the output folder {o} and the game {os.path.realpath(game)} must "
                            f"not contain each other — pick a folder outside the game, e.g. "
                            f"{default_out_root(game)}")
    if cache_dir and nested(game, cache_dir):
        raise PackError(f"the hash cache {cache_dir} must not be inside the game")
    if languages is not None:
        bad = [l for l in languages if l not in AUDIO_PACKS]
        if bad:
            raise PackError(f"unknown voice-over(s): {', '.join(bad)}")
    total, est = estimate(game, languages, level)
    from .common import free_space
    free, where = free_space(out_root)
    have = 0
    if os.path.isdir(out):
        for s in os.listdir(out):
            d = os.path.join(out, s)
            if os.path.isdir(d) and s in set_names():
                have += sum(os.path.getsize(os.path.join(d, f)) for f in os.listdir(d)
                            if f.endswith(".7z"))
    need = max(est - have, 0)
    log(f"pack {game} -> {out}: {human(total)} of game data, archives about {human(est)} "
        f"(level {level}); {human(free)} free on {where}")
    if free < need:
        log(f"WARNING: the output disk looks too small: about {human(need)} still needed, "
            f"{human(free)} free — packing stops cleanly when a chunk does not fit (free space "
            f"and re-run to resume)")
    content = pack(game, out, version, chunk, min_free, False, level, languages, cache_dir,
                   keep_plan=False)
    log(f"packed {GAME_ID} {version}: {out}  content_hash {content['content_hash']} "
        f"({'MODIFIED' if content.get('modified') else 'official files'})")
    log(f"to publish: upload {out_root} as-is to a static HTTPS host (see {out}/{PACKING_TXT})")
    return {"out": out, "out_root": out_root, "version": version, "content": content}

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
    take_lock(lock)
    try:
        _repack_locked(out, version, level, min_free, threads, force)
    finally:
        rmtree(lock)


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
        entries.append({"version": d, "languages": c["languages"], "total_size": c["total_size"],
                        "content_hash": c.get("content_hash"), "modified": c.get("modified")})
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
