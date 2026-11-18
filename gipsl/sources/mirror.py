"""Mirror source: a chunked mirror over HTTP(S) or SSH. A URL is either a mirror ROOT (holds
gameassets-index.cfg listing its versions; legacy roots without an index still work with an
explicit version: <root>/<ver>/gameassets.cfg) or a version folder (holds gameassets.cfg)."""
import http.client, os, shlex, shutil, subprocess, urllib.error
from ..common import Overall, run_hidden

from ..common import (ASSET_CFG, AUDIO_PACKS, GAME_ID, INDEX_CFG, VERSION_RE, _partial_size,
                      _read_marker, _write_marker, check_cancel, confirm_download, die, download, extract_archive,
                      http_read, human, is_ssh_url, log, md5_file, need_free, parse_audio, rmtree,
                      sha256_file, write_config_ini)
from ..cfg import parse_asset_cfg, parse_index, parse_root_index
from ..verify import verify_or_die

def ssh_split(url):
    """Return (host_spec, remote_path, port) for ssh://, sftp:// or [user@]host:path."""
    if url.startswith(("ssh://", "sftp://")):
        from urllib.parse import urlsplit
        p = urlsplit(url)
        user = (p.username + "@") if p.username else ""
        path = p.path
        if path.startswith("/~"):                 # ssh://host/~/x -> ~/x (home-relative)
            path = path[1:]
        return f"{user}{p.hostname}", path, p.port
    host, path = url.split(":", 1)
    return host, path, None


def _remote_quote(path):
    """Quote a remote path for the remote shell, keeping a leading ~ expandable."""
    if path == "~" or path.startswith("~/"):
        rest = path[2:]
        return "~/" + (shlex.quote(rest) if rest else "")
    return shlex.quote(path)


def ssh_read(host, path, port):
    """cat a small remote file over ssh; None if it does not exist."""
    script = f"f={_remote_quote(path)}; [ -f \"$f\" ] || exit 3; cat -- \"$f\""
    cmd = ["ssh"] + (["-p", str(port)] if port else []) + [host, script]
    try:
        r = run_hidden(cmd, capture_output=True)
    except OSError as e:
        die(f"cannot run ssh: {e}")
    if r.returncode == 3:
        return None
    if r.returncode != 0:
        die(f"ssh to {host} failed reading {path}: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout.decode("utf-8", "replace")

def need_rsync():
    rsync = shutil.which("rsync")
    if not rsync:
        die("rsync is required (locally and on the remote) for ssh:// / scp-style URLs — "
            "install the rsync package")
    return rsync


def _flatten_single_subdir(verdir):
    """If an archive extracted into verdir/<one subdir>/..., move its contents up."""
    entries = [e for e in os.listdir(verdir)]
    if len(entries) == 1:
        sub = os.path.join(verdir, entries[0])
        if os.path.isdir(sub) and not os.path.exists(os.path.join(verdir, "GenshinImpact.exe")):
            if os.path.exists(os.path.join(sub, "GenshinImpact.exe")) or \
               any(x.endswith("_Data") for x in os.listdir(sub)):
                for item in os.listdir(sub):
                    shutil.move(os.path.join(sub, item), os.path.join(verdir, item))
                os.rmdir(sub)


class Mirror:
    """A custom mirror version folder over HTTP(S) or SSH."""
    def __init__(self, url):
        self.ssh = is_ssh_url(url)
        if not self.ssh and not url.startswith(("http://", "https://")):
            die(f"--url must be http(s)://…, ssh://…, sftp://… or [user@]host:path — got {url!r}")
        self.url = url if url.endswith("/") else url + "/"
        if self.ssh:
            self.host, self.path, self.port = ssh_split(self.url)

    def child(self, rel):
        m = Mirror.__new__(Mirror)
        m.__dict__.update(self.__dict__)
        m.url = self.url + rel.strip("/") + "/"
        if self.ssh:
            m.path = self.path.rstrip("/") + "/" + rel.strip("/") + "/"
        return m

    def where(self, rel=""):
        return (f"{self.host}:{self.path}" if self.ssh else self.url) + rel

    def read(self, rel):
        check_cancel()
        if self.ssh:
            return ssh_read(self.host, self.path.rstrip("/") + "/" + rel, self.port)
        return http_read(self.url + rel)

    def fetch(self, rel, dest):
        if self.ssh:
            cmd = [need_rsync(), "-aP", "--partial"] + \
                  (["-e", f"ssh -p {self.port}"] if self.port else []) + \
                  [f"{self.host}:{self.path.rstrip('/')}/{rel}", dest]
            from ..common import stream_run
            rc = stream_run(cmd)
            if rc:
                raise subprocess.CalledProcessError(rc, cmd)
        else:
            download(self.url + rel, dest)


def locate_asset_cfg(url, want_version):
    """The URL is a version folder (holds gameassets.cfg), or a root: then the version comes
    from its gameassets-index.cfg (or, for roots without an index, <ver>/gameassets.cfg)."""
    m = Mirror(url)
    text = m.read(ASSET_CFG)
    if text is None and want_version:
        if not VERSION_RE.match(want_version):
            die(f"bad version {want_version!r}")
        itext = m.read(INDEX_CFG)
        if itext is not None:
            entries = parse_root_index(itext, m.where(INDEX_CFG))
            if not any(e["version"] == want_version for e in entries):
                die(f"mirror {m.where()} does not list version {want_version} (it has: "
                    f"{', '.join(e['version'] for e in entries) or 'none'})")
        m = m.child(want_version)
        text = m.read(ASSET_CFG)
    if text is None:
        die(f"no {ASSET_CFG} at {Mirror(url).where()}"
            + (f" (nor {want_version}/{ASSET_CFG})" if want_version else
               " — for a mirror root, pick a version")
            + " — custom URLs must point at a mirror folder with a valid asset cfg "
              "(the mirror owner can create one with `gi-ps-launcher.py pack --cfg-only`)")
    return m, parse_asset_cfg(text, m.where(ASSET_CFG))


def list_mirror_versions(url):
    """[{version, url, languages, total_size}] that a mirror URL offers: every entry of a
    root's gameassets-index.cfg, or the single version of a version-folder URL."""
    m = Mirror(url)
    itext = m.read(INDEX_CFG)
    if itext is not None:
        return [{"version": e["version"], "url": m.child(e["version"]).where(),
                 "languages": e["languages"], "total_size": e["total_size"]}
                for e in parse_root_index(itext, m.where(INDEX_CFG))]
    text = m.read(ASSET_CFG)
    if text is None:
        die(f"{m.where()} has neither {INDEX_CFG} (mirror root) nor {ASSET_CFG} (version "
            f"folder) — not a mirror")
    c = parse_asset_cfg(text, m.where(ASSET_CFG))
    return [{"version": c["version"], "url": m.where(), "languages": c["languages"],
             "total_size": c["total_size"]}]


def download_custom(url, want_version, audio, outdir, verify=True, data_dir=None, yes=False,
                    force=False):
    """A mirror version -> <outdir>/<version>/. Before any chunk: size + free space, confirmed
    (GUI dialog / terminal) unless yes; too little space is refused unless force."""
    from ..deps import ensure
    from ..settings import default_data_dir
    ensure(["7z"] + (["rsync"] if is_ssh_url(url) else []), data_dir or default_data_dir(),
           what="a mirror download")
    m, cfg = locate_asset_cfg(url, want_version)
    version = cfg["version"]
    if want_version and want_version != version:
        die(f"mirror {m.where()} holds version {version}, you asked for {want_version}")
    want = parse_audio(audio)
    langs = cfg["languages"] if want is None else want
    missing = [l for l in langs if l not in cfg["languages"]]
    if missing:
        die(f"voice-over(s) not on the mirror: {', '.join(missing)} — available: "
            f"{', '.join(cfg['languages']) or 'none'}")
    log(f"mirror {m.where()}: {GAME_ID} {version} ({cfg['region']}), layout {cfg['layout']}, "
        f"languages {', '.join(cfg['languages']) or 'none'}"
        + (f", packed {cfg['created']}" if cfg["created"] else ""))
    sets = [s for s in cfg["sets"] if s["name"] == "game" or s["name"][6:] in langs]
    # read and cross-check every INDEX before downloading anything
    plans = []
    for s in sets:
        if cfg["layout"] == "chunked-7z":
            text = m.read(f"{s['name']}/INDEX")
            if text is None:
                die(f"{m.where(s['name'] + '/INDEX')} is missing")
            index = parse_index(text, s["name"])
            if len(index) != s["chunks"] or sum(sz for _, sz, _ in index) != s["size"]:
                die(f"{s['name']}/INDEX disagrees with {ASSET_CFG} (chunks/size) — mirror "
                    f"inconsistent; re-run `pack --cfg-only` on it")
            plans.append((s, index))
        else:
            plans.append((s, None))
    total = sum(s["size"] for s in sets)
    log(f"sets: {', '.join(s['name'] for s in sets)}  ({human(total)} to download)")
    outdir = os.path.abspath(outdir)
    verdir = os.path.join(outdir, version)
    # deterministic staging, kept on failure: a re-run reuses .part files and skips every
    # chunk whose .done marker (= its INDEX sha256) says it was already extracted
    stage = os.path.join(outdir, f".gi-dl-{version}")
    have = resume_bytes(stage, plans, version)
    remaining = max(total - have, 0)
    if any(index is None for _, index in plans):     # multi-volume: all volumes + extraction
        need = remaining + total
    else:                                            # chunk by chunk: extracted + one chunk
        need = remaining + max((sz for _, index in plans for _, sz, _ in index), default=0)
    confirm_download(f"Download Genshin Impact {version} from mirror {m.where()}, sets: "
                     f"{', '.join(s['name'] for s in sets)}", verdir, total, need, have, yes,
                     force, note="sizes are the archives; extracted files can be larger")
    os.makedirs(verdir, exist_ok=True)
    ov = Overall(total, have, "starting")
    if ov.done:
        log(f"resuming: {human(ov.done)} of {human(total)} already here")
    with ov:
        verdir = _fetch_sets(m, plans, stage, verdir, version, ov)
        return _finish(cfg, verdir, version, langs, stage, verify, ov)


def resume_bytes(stage, plans, version):
    """Bytes of the download already done before this run (extracted chunks, complete or
    partial chunk files), so a resumed download's counter starts there."""
    done = 0
    for s, index in plans:
        sd = os.path.join(stage, s["name"])
        if index is not None:
            for cn, size, sha in index:
                dest = os.path.join(sd, cn)
                if _read_marker(dest + ".done") == sha:
                    done += size
                elif os.path.isfile(dest):
                    done += min(os.path.getsize(dest), size)
                else:
                    done += min(_partial_size(dest), size)
        else:
            if _read_marker(os.path.join(sd, ".done")) == f"{s['chunks']} {s['size']}":
                done += s["size"]
                continue
            for i in range(1, s["chunks"] + 1):
                v = os.path.join(sd, f"Genshin-{version}-{s['name']}.7z.{i:03d}")
                done += os.path.getsize(v) if os.path.isfile(v) else _partial_size(v)
    return done


def _fetch_sets(m, plans, stage, verdir, version, ov):
    nall = sum(len(index) if index is not None else s["chunks"] for s, index in plans)
    k = 0
    try:
        for s, index in plans:
            name = s["name"]
            sd = os.path.join(stage, name)
            os.makedirs(sd, exist_ok=True)
            if index is not None:                # standalone chunks: one at a time
                for i, (cn, size, sha) in enumerate(index, 1):
                    k += 1
                    dest = os.path.join(sd, cn)
                    mark = dest + ".done"
                    if _read_marker(mark) == sha:
                        log(f"{name}: chunk {i}/{len(index)} {cn} already extracted, skipping")
                        continue
                    if os.path.isfile(dest) and os.path.getsize(dest) == size and \
                       sha256_file(dest) == sha:
                        log(f"{name}: chunk {i}/{len(index)} {cn} already downloaded")
                    else:
                        part = _partial_size(dest)
                        # the chunk (minus what is already here) + its extracted size
                        # (unknown until it is listed; ~ the chunk for -mx=0 mirrors, more for
                        # compressed ones — extract_archive re-checks with the real size)
                        need_free(sd, max(size - part, 0) + size, f"{name}/{cn}")
                        log(f"{name}: chunk {i}/{len(index)} {cn} ({human(size)})"
                            + (f", resuming at {human(part)}" if part else ""))
                        ov.set_step(f"chunk {k}/{nall}: downloading")
                        target = ov.done - part + size
                        m.fetch(f"{name}/{cn}", dest)
                        ov.set_done(target)
                        got = os.path.getsize(dest)
                        if got != size:
                            os.remove(dest)
                            die(f"{cn}: size {got} != INDEX {size} — mirror out of date or "
                                f"download broken")
                        if sha256_file(dest) != sha:
                            os.remove(dest)
                            die(f"{cn}: sha256 mismatch — corrupt download (re-run to retry)")
                    ov.set_step(f"chunk {k}/{nall}: extracting")
                    extract_archive(dest, verdir)
                    _write_marker(mark, sha)
                    os.remove(dest)
            else:                                # one multi-volume archive, N volumes
                vols = [f"Genshin-{version}-{name}.7z.{i:03d}"
                        for i in range(1, s["chunks"] + 1)]
                mark = os.path.join(sd, ".done")
                if _read_marker(mark) == f"{s['chunks']} {s['size']}":
                    log(f"{name}: already extracted, skipping")
                    continue
                have = sum(os.path.getsize(os.path.join(sd, v)) if
                           os.path.isfile(os.path.join(sd, v)) else
                           _partial_size(os.path.join(sd, v)) for v in vols)
                log(f"{name}: multi-volume set — all {len(vols)} volumes ({human(s['size'])}) "
                    f"must be on disk at once, plus about as much again while extracting")
                need_free(sd, max(s["size"] - have, 0) + s["size"], name)
                for i, v in enumerate(vols, 1):
                    k += 1
                    if os.path.isfile(os.path.join(sd, v)) and not m.ssh:
                        continue                 # complete (http renames only when whole)
                    log(f"{name}: volume {i}/{len(vols)} {v}")
                    ov.set_step(f"volume {k}/{nall}: downloading")
                    vp = os.path.join(sd, v)
                    before = os.path.getsize(vp) if os.path.isfile(vp) else _partial_size(vp)
                    m.fetch(f"{name}/{v}", vp)
                    if m.ssh:                    # rsync: no byte feed — account afterwards
                        ov.add(os.path.getsize(vp) - before)
                got = sum(os.path.getsize(os.path.join(sd, v)) for v in vols)
                if got != s["size"]:
                    for v in vols:
                        os.remove(os.path.join(sd, v))
                    die(f"{name}: volumes total {got} bytes, {ASSET_CFG} says {s['size']}")
                ov.set_step(f"{name}: extracting")
                extract_archive(os.path.join(sd, vols[0]), verdir)
                _write_marker(mark, f"{s['chunks']} {s['size']}")
                for v in vols:
                    os.remove(os.path.join(sd, v))
    except (urllib.error.URLError, http.client.HTTPException, OSError,
            subprocess.CalledProcessError) as e:
        die(f"download/extract failed from {m.where()}: {e}\npartial data is kept in "
            f"{stage}; re-run the same command to resume")
    return verdir


def _finish(cfg, verdir, version, langs, stage, verify, ov):
    ov.set_step("finishing")
    rmtree(stage)
    _flatten_single_subdir(verdir)
    for l in langs:
        d = os.path.join(verdir, "GenshinImpact_Data", "StreamingAssets", "AudioAssets",
                         AUDIO_PACKS[l])
        if not os.path.isdir(d):
            log(f"WARNING: audio-{l} extracted but {d} is missing — check the packaging")
    log("voice-over(s): " + (", ".join(langs) or "none"))
    if not os.path.exists(os.path.join(verdir, "GenshinImpact.exe")):
        die(f"GenshinImpact.exe not found in {verdir} — download incomplete or bad packaging")
    pv = os.path.join(verdir, "pkg_version")
    if cfg["pkg_version_md5"]:
        got = md5_file(pv) if os.path.isfile(pv) else None
        if got != cfg["pkg_version_md5"]:
            die("pkg_version from the mirror " + ("is missing" if got is None else
                f"has md5 {got}, {ASSET_CFG} says {cfg['pkg_version_md5']}") +
                " — mirror inconsistent; not trusting this download")
        log(f"pkg_version md5 OK ({got})")
    elif cfg["schema"] < 2:
        log("NOTE: schema-1 mirror (no pkg_version_md5): pkg_version itself can't be checked")
    write_config_ini(verdir, version)
    if verify:
        if os.path.isfile(pv):
            ov.set_step("verifying")
            verify_or_die(verdir, what="mirror download")
        else:
            log("WARNING: the mirror's game has no pkg_version — files can't be verified")
    ov.set_step("done")
    return verdir, version
