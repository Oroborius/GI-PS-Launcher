# GI-PS-Launcher 3.1.1

Genshin Impact private-server launcher: downloads a clean game (official CDN or a mirror),
verifies it, patches the client **on launch** from a *patch source*, and connects it to any server
address. Hosting a server on the same computer is optional and handled separately.

Stdlib Python 3.13+ (tkinter for the GUI; Pillow optional for the background art). Run from
source with `python3 gi-ps-launcher.py` (GUI, or a text wizard without a display), or use the
Windows `.exe` / Linux AppImage builds from `build/`.

## The model: patches and servers are separate

| | What it is | Needs |
|---|---|---|
| **Patch source** (client side) | A git repo with a `patcher.cfg`. Installing it prepares the client patch files per OS (plus, on Linux, the Wine runner/prefix and tools needed to launch). | A repo URL. Never builds or starts a server. |
| **Local server** (hosting side, optional) | A server on this computer: an **existing server directory** added by path, or one **built** from a patch source's `[server]` section. | A folder (existing), or a patch source that describes a server (build). No repo URL for existing servers. |
| **Launch** | Game version + patch source + server address. | Nothing else — no local server required. |

* **Play on someone else's server:** add their patch source, install it, enter their address
  (`https://host:443`, `http://1.2.3.4:8088`, ...) and Launch. A local forwarder on
  127.0.0.1:8088 (the address the patched client always uses) relays to it.
* **Host your own:** add your existing server folder (Local server → *Add existing server…*), or
  build the one a patch source describes (*Build from patch source…*, or tick *Also host this
  server locally* when installing the patch). Start/stop it, watch its log and use its console on
  the Local server tab.
* **Local default address (127.0.0.1:8088):** if nothing listens there yet and a local server is
  configured but stopped, Launch asks **"Start local server first?" — Yes / No, connect anyway**.
  It never forces it; with no local server configured it just launches.
* A patch source and a local server can be **linked** (a server built from a source is linked
  automatically; `patch-source link ID --server SID` by hand). The link only decides which server
  the launch offer starts. Removing either one leaves the other working.

An existing server is used in place: never cloned, built, rewritten or deleted (its
`config.json` stays exactly as it is). It is **ready** as soon as its jar, `config.json` and
resources folder are there; otherwise it is listed as *incomplete* with the reasons. The Java
version it needs is read from the jar; a missing Java/MongoDB is offered for install when the
server starts. If MongoDB already runs on the port in its `config.json` it is used, else the
launcher starts its own.

## GUI tabs

* **Play** — *Game version*, *Patch* (with compatibility against the selected install),
  *Server address* (defaults to the patch source's `dispatch_default`; saved entries), Launch.
  A line under the address says what Launch will do (forwarder / local server state).
* **Game library** — download (official / mirrors), verify, add existing installs. A running
  download shows its overall progress there and in the status bar: bytes done / total, %,
  smoothed speed, ETA and the current step (`chunk 12/49: downloading`, `extracting`,
  `verifying 1203/2615 files`). A resumed download starts at what is already on disk.
  Before anything is fetched a dialog shows the download size and the free disk space; a disk
  that is too small is refused.
* **Patches** — add a patch source by repo URL (only `patcher.cfg` is read), *Install patch* /
  *Update* / *Remove*, *Also host this server locally*, *Build local server*.
* **Local server** — the list of local servers (kind, status, running, linked patch, directory);
  *Add existing server…* (folder + name, no repo URL), *Build from patch source…*, *Remove*;
  *Start* / *Stop*, live log (packet lines filterable) and console for the selected server.
* **Settings** — paths, Linux runner/prefix overrides (not shown on Windows), TLS for the forwarder, dependencies,
  appearance, **Open log folder** and **Save diagnostics…**.

## Command line

```
versions                                    official + mirror versions (cached 24 h)
download -v 7.0.0 -a English                -> <library>/7.0.0/ (verified)
download ... [--yes] [--force]              shows size + free space and asks "Continue? [y/N]";
                                            --yes: don't ask (needed without a terminal);
                                            too little free space is refused unless --force
library list | add-existing PATH | remove PATH

patch-source add URL [--ref REF] [--name N] [-v VER]     validate patcher.cfg, no clone
patch-source list
patch-source install ID [-v VER] [--host-server] [-y]    prepare client patch files only
patch-source update ID ...                               newest commit of its ref
patch-source link ID --server SID                        (empty --server = unlink)
patch-source remove ID                                   games it patched back to stock

server add-existing PATH [--name N] [--jar X.jar] [--java N] [--link PATCH_SOURCE]
server build --from PATCH_SOURCE [--name N] [-y]
server list | start ID | stop ID | cmd ID COMMAND... | remove ID

run -v VER --patch ID [--dispatch URL] [--server SID] [--start-server | --no-start-server] [--dry-run]
patch VER --patch ID | --restore             apply now / put stock files back
run-server --server ID [--detach|--stop]     a local server in the foreground (what `server start` runs)
forward --listen 127.0.0.1:8088 --target URL
diagnostics [OUT.zip]                        zip for bug reports (see below)
deps list | install [NAME...]
pack / repack / index / mirror ...           mirror tooling
```

`run` without `--start-server`/`--no-start-server` asks on a terminal and never starts a server
when there is no terminal. The v3.0 commands still work as deprecated aliases: `profile
add|add-local|list|install|update|remove`, `run -p ID`, `server-cmd -p ID`.

## Reporting a problem: send us the diagnostics zip

The launcher always keeps a log, `<data>/logs/launcher.log` (rotating, 2 MB × 5): app version,
OS, Python, frozen/AppImage flag at startup, every job start/end/error with full tracebacks, and
the output of the tools it runs (downloads, builds). Detached processes write their own logs next
to it (`launch.log`) or in the server's home (`server.log`, `mongod.log`).

**Settings → Save diagnostics…** (or `gi-ps-launcher diagnostics OUT.zip`) writes one zip with
those logs, a redacted copy of your settings (paths are kept; passwords, tokens and URL
credentials are removed), the dependency report, system info and the cached version list. Send
us that zip with your bug report. The environment is never included.

## Windows notes

Every helper process (downloader, git, Java, MongoDB, 7-Zip, the forwarder, the background
server) starts without a console window; their output goes to the job log / launcher.log. Only
an elevation prompt (UAC, e.g. for winget installs) may still appear. All HTTP requests send a
`gi-ps-launcher/<version>` User-Agent (some APIs, e.g. Adoptium's, reject Python's default).

## Upgrading from 3.0

3.0 kept one list of "server profiles" mixing both sides. On first start 3.1 migrates
`settings.json` (a copy of the old file is kept as `settings.json.pre-v3.1`):

* a profile with a repo → a patch source with the same id (game folders remember it); if it had
  built its server, that becomes a linked local server (kind *built*);
* a profile from `profile add-local` → a local server (kind *existing*, ready if the folder is
  complete) and, if it had a repo, a linked patch source.

Nothing on disk is moved: migrated entries keep using `<data>/profiles/<id>/`. New patch sources
live in `<data>/patches/<id>/`, new local servers in `<data>/servers/<id>/`. A 3.0 launcher that
is still running may write the old format back on exit; 3.1 migrates it again on the next start.

## Files

Settings: `$GIPSL_CONFIG_DIR`, portable `<app>/config`, `%APPDATA%\gi-ps-launcher` or
`~/.config/gi-ps-launcher`. Data (library, patch sources, local servers, runners, prefixes,
caches, logs): `$GIPSL_DATA_DIR`, portable `<app>/data`, `%LOCALAPPDATA%\gi-ps-launcher` or
`~/.local/share/gi-ps-launcher`.

## Tests

```
python3 -I tests/test_regression.py
python3 -I tests/test_v3.py          # + tests/test_v3_live.py (local git repos, fake java/mongod/wine)
python3 -I tests/test_gui_smoke.py
python3 -I tests/test_background.py
```

They use temp dirs, free high ports and local fakes only (no network, never 8088/27017/443).
Official downloads are tested against a fake sophon CDN on 127.0.0.1
(`tests/fixtures/fakes/fake_sophon.py`). Testing hook: `GIPSL_SOPHON_API=http://127.0.0.1:PORT`
points GenshinManager's getBuild API at such a fake (it is never needed for normal use).
