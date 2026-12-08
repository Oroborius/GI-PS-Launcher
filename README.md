# GI-PS-Launcher 3.10.0

Genshin Impact private-server launcher: downloads a clean game (official CDN or a mirror),
verifies it, patches the client **on launch** from a *patch source*, and connects it to any server
address. Hosting a server on the same computer is optional and handled separately.

Stdlib Python 3.13+ (tkinter for the GUI; Pillow optional for the background art). Run from
source with `python3 gi-ps-launcher.py` (GUI, or a text wizard without a display), or use the
Windows `.exe` / Linux AppImage builds from `build/`.

**Maintaining a patch source or a mirror?** See [docs/MAINTAINERS.md](docs/MAINTAINERS.md): the full `patcher.cfg`,
`gameassets.cfg` and `gameassets-index.cfg` reference, examples, and a pre-release checklist.

## Updating, step by step

There are three separate things that can need an update. Do them in this order; skip the ones
that have nothing new.

| What | Where the new version comes from | How you notice |
|---|---|---|
| **The launcher** itself | [Releases](https://github.com/Oroborius/GI-PS-Launcher/releases) | a newer tag than the version in the window title |
| **The patch** (client patch + server fixes) | the patch source's git repo | the patch repo has new commits (or you were told so) |
| **The local server** (only if you host one) | rebuilt from the updated patch source | after every patch update that touches the server |

Your game install, settings, saved server addresses, the server's `config.json` and the
server's **database (your save)** are kept through all of these steps.

**1. Update the launcher** (only when there is a new release)

1. Close the launcher.
2. Download the new file from the newest release: `gi-ps-launcher.exe` (Windows) or
   `GI-PS-Launcher-x86_64.AppImage` (Linux, then `chmod +x` it).
3. Replace the old file with it (or just run the new one). Settings live outside the program
   file, so nothing else needs to move.

**2. Update the patch**

1. Close the game.
2. Open the **Patches** tab.
3. Click the patch source in the list (e.g. `lunagc-renewed-prolinux`).
4. Under **For game version**, pick the game install you play on (e.g. `7.0.0`).
5. Click **Update**. The launcher fetches the newest commit, shows the plan and asks you to
   confirm it.
6. Wait until the job finishes (status bar). The *commit* column now shows the new commit.

The client patch is applied on the next **Launch**, so the game itself needs no extra step.

**3. Rebuild the local server** (only if you host one that was *built* from this patch source)

1. Open the **Local server** tab, select the server and click **Stop**. Wait until it shows
   stopped (it saves first; this can take up to a minute).
2. Go back to the **Patches** tab, keep the same patch source selected, and click
   **Build local server**. The same server is rebuilt in place.
3. Watch the progress bar (Local server tab / status bar). A build takes a few minutes, mostly
   gradle.
4. When it says *ready*, click **Start** on the Local server tab (or just **Launch** on the
   Play tab, which offers to start it).
5. Wait for the server log to show `Done! For help, type "help"` before logging in. If you are
   early, the server turns the login away and you just try again a few seconds later.

A server you added with *Add existing server…* is never rebuilt by the launcher. Update that one
the way you set it up.

**If something goes wrong:** Settings → **Save diagnostics…** and send the zip (see *Reporting a
problem* below).

## Maintaining and updating the server: the bare minimum

For a server built from a patch source. Each time the patch repo has news:

1. Close the game.
2. **Local server** tab → select the server → **Stop**.
3. **Patches** tab → select the patch source → pick your game version → **Update** → confirm.
4. **Patches** tab → **Build local server** → wait for *ready*.
5. **Local server** tab → **Start** → wait for `Done!` in the log → play.

Your save and `config.json` are kept. Day to day you only need **Start** and **Stop**. Always
stop the server with **Stop** (not by killing it), so it can finish saving.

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
server starts.

**Its database is its own.** *Add existing server…* looks for the MongoDB data dir the server
already uses next to it (`<server>/../mongodb-data`, `<server>/mongodb-data`, `<server>/data/db`,
… — a folder with WiredTiger files) and lets you confirm it or pick another folder
(CLI: detected automatically when there is exactly one, else `--mongo-dbpath DIR`). The launcher
then starts `mongod --dbpath <that dir>` on the port from the server's `config.json` (pid file and
log stay in the launcher's data dir). If MongoDB already runs on that port it is used as it is.
A new, empty database is only created when you explicitly ask for it (*Start a NEW, empty
database* / `--mongo-new-db`); when nothing is found the launcher asks instead of creating one.
Change it later with *Database…* on the Local server tab or `server set-db ID --mongo-dbpath DIR`.
Servers added with 3.1.x get their data dir detected (and saved) on the next start; the empty
database 3.1.1 created in `<data>/servers/<id>/mongodb/` is left untouched.

## GUI tabs

* **Play** — *Game version*, *Patch* (with compatibility against the selected install),
  *Server address* (defaults to the patch source's `dispatch_default`; saved entries), Launch.
  A line under the address says what Launch will do (forwarder / local server state).
* **Game library** — download (official / mirrors), verify, add existing installs, **Pack for
  mirror…** (below). The *Content* column shows an install's recorded content hash
  (official files / modified). Mirror versions are labelled e.g. `7.0.0 (mirror MyMirror, official
  files)` or `(mirror X, modified)` when the mirror publishes content hashes. A running
  download shows its overall progress there and in the status bar: bytes done / total, %,
  smoothed speed, ETA and the current step (`chunk 12/49: downloading`, `extracting`,
  `verifying 1203/2615 files`). A resumed download starts at what is already on disk.
  Before anything is fetched a dialog shows the download size and the free disk space; a disk
  that is too small is refused.
* **Patches** — add a patch source by repo URL (only `patcher.cfg` is read), *Install patch* /
  *Update* / *Remove*, *Also host this server locally*, *Build local server*. On Linux, when the
  patch source's Wine runner would have to be downloaded (or a new prefix made) and no override
  is set in Settings, installing looks for existing runners/prefixes (other patch sources, An
  Anime Game Launcher's runner + `game_prefix`, Lutris, Steam Proton) and asks **Use existing /
  Download fresh** (existing is the default; Proton-style runners and prefixes that already have
  `steam.exe` rank first; an existing prefix is used unchanged).
* **Local server** — the list of local servers (kind, status, running, linked patch, directory);
  *Add existing server…* (folder + name + its database, no repo URL), *Build from patch
  source…*, *Database…*, *Remove*;
  *Start* / *Stop*, live log (packet lines filterable) and console for the selected server.
  A running build shows its progress here (and in the status bar), like downloads: a bar,
  *step k/N: <stage>* with % / elapsed / ETA, and a detail line (git transfer, gradle task).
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
hash GAME [--fast] [--json]                 content hash of an install (see below)
pack GAME_DIR OUT_ROOT [-v VER] [--level 9] [--chunk 2G] [--languages English,...]
                                            -> OUT_ROOT/<ver>/ + OUT_ROOT/gameassets-index.cfg

patch-source add URL [--ref REF] [--name N] [-v VER]     validate patcher.cfg, no clone
patch-source list
patch-source install ID [-v VER] [--host-server] [-y]    prepare client patch files only
          [--runner DIR] [--prefix DIR] [--fresh-runtime]  (Linux: existing runner/prefix)
patch-source update ID ...                               newest commit of its ref
patch-source link ID --server SID                        (empty --server = unlink)
patch-source remove ID                                   games it patched back to stock

server add-existing PATH [--name N] [--jar X.jar] [--java N] [--link PATCH_SOURCE]
                         [--mongo-dbpath DIR | --mongo-new-db]
server set-db ID --mongo-dbpath DIR | --mongo-new-db
server build --from PATCH_SOURCE [--name N] [-v VER] [-y]
server list | start ID | stop ID | cmd ID COMMAND... | remove ID

run -v VER --patch ID [--dispatch URL] [--server SID] [--start-server | --no-start-server] [--dry-run] [-y]
patch VER --patch ID | --restore             apply now / put stock files back
run-server --server ID [--detach|--stop]     a local server in the foreground (what `server start` runs)
forward --listen 127.0.0.1:8088 --target URL
diagnostics [OUT.zip]                        zip for bug reports (see below)
deps list | install [NAME...]
repack / index / mirror ...                 mirror tooling
```

`run` without `--start-server`/`--no-start-server` asks on a terminal and never starts a server
when there is no terminal. The v3.0 commands still work as deprecated aliases: `profile
add|add-local|list|install|update|remove`, `run -p ID`, `server-cmd -p ID`.

## Content hash

One canonical fingerprint of an install's game files, used by mirrors, the downloader and patch
sources:

    content_hash = "sha256:" + sha256( sorted lines "<path>\t<size>\t<md5>\n" )

over every **game** file (`<path>` relative to the game folder with `/`, `<md5>` lower-case).
Voice-overs (`AudioAssets/<Language>/` + `Audio_<Language>_pkg_version`) each get their own
`audio_hash:<Language>`, cutscene videos (`StreamingAssets/VideoAssets/`) are left out of the
game hash, so an install with or without them hashes the same. Never counted (and never packed):

| excluded | why |
|---|---|
| `config.ini`, `.GenshinManager.json`, `lunagc-launch.cfg` (top level) | launcher records |
| `.gipsl/` | this launcher's state and stock backups |
| `GenshinImpact_Data/Persistent/` | written by the game at runtime |
| `GenshinImpact_Data/webCaches/`, `GenshinImpact_Data/SDKCaches/` | browser/SDK caches (account data) |
| `*.log`, `*.dmp`, `*.mdmp` | logs, crash dumps (`upload_err.log`, …) |
| `*.dxvk-cache`, `vkd3d-proton.cache*` | shader caches written into the game dir |
| `*.tmp`, `*.part`, `*.gipsl-tmp` | half-written files |
| `*.orig`, `*.bak`, `*.old`, `*.backup` (also `.orig.<x>`, `-orig`, `_bak`) | backups made by patch scripts |

The rules are anchored to exact top-level names, exact directories and file-name suffixes; no
file listed in 7.0.0's `pkg_version` matches them (tested against the real list).

* **Patched = stock.** A file a patch source replaced is counted as its verified stock copy
  (`.gipsl/stock/…`, or the legacy `<file>.orig` of genshin-patcher 2.x / the old scripts when it
  matches `pkg_version`); files a patch *added* are not counted. A patched official install has
  the same hash as the unpatched one.
* **Fast path.** For an unmodified official install the hash follows from `pkg_version` alone
  (`hash --fast`); a full scan gives the same value. `modified` = some file differs from
  `pkg_version`, is missing, or is extra; the differing paths are listed.
* **Cache.** The full scan keeps an md5 cache (size + mtime) in `<data>/cache/contenthash/`, so
  later checks only read changed files. Nothing is ever written into the game folder.

`gi-ps-launcher hash GAME` prints the hash and the line for a `patcher.cfg`.

## Packing an install for a mirror

*Game library → select an install → Pack for mirror…* (or `pack GAME_DIR OUT_ROOT`): prepares
an install — unmodified or modified, patched or not — in the format the downloader reads (the
same layout as a 7.0.0 mirror made from the official download). Mirrors are self-hosted: you
pack and upload your own; there is no official game-file mirror:

    OUT_ROOT/gameassets-index.cfg            lists every version folder (+ content_hash, modified)
    OUT_ROOT/<ver>/game/Genshin-<ver>-game.cNNN.7z + INDEX
    OUT_ROOT/<ver>/audio-<Language>/…        one set per included voice-over
    OUT_ROOT/<ver>/gameassets.cfg            schema 3 (sizes, pkg_version_md5, content hashes)
    OUT_ROOT/<ver>/SHA256SUMS, CONTENT.txt (hashes, differing paths), PACKING.txt (how to host)

* The output goes to a **separate folder** (default: `packed/` next to the game folder); a
  folder inside the game, or one that contains it, is refused.
* The game is **only read**: nothing in it is changed or deleted (it may be your official
  install). Patched files are packed as their verified stock copies; launcher state, caches,
  logs and backups are never packed (same rules as the hash).
* The dialog shows the content hash before (computed/recorded) and after (read back from the
  written `gameassets.cfg`), the size estimate and free space, and the overall progress (bytes,
  %, speed, ETA). Cancel stops cleanly; *Pack*/*Resume* with the same output folder continues
  where it stopped. The resume data (`.plan`, which holds local paths) is removed when done.
* To publish: upload `OUT_ROOT` as-is to any static HTTPS host and add its URL as a mirror.
* Mirror maintenance only (CLI): `pack SRC <root>/<X.Y.Z> --delete-source
  --i-understand-this-deletes-the-game` deletes each chunk's sources once it is verified; it
  refuses patched sources. Never offered in the GUI.

**Downloads from a schema-3 mirror** are checked against `content_hash` (and the downloaded
voice-overs' `audio_hash`) after extraction: an official-files mirror by `pkg_version` md5 +
"no extra files" + the fast path, a modified mirror by a full scan. A mismatch is an error (the
download is corrupt); a match is recorded for that install (Game library *Content* column).

**Compatibility:** mirrors written by 3.2 use `gameassets.cfg` schema 3, which launchers before
3.2 refuse ("update the launcher"); the root index stays schema 1 unless a version has a hash.

## Patch sources and the content hash

`patcher.cfg` schema 2 `[client:X.Y.Z]` may list one or more expected hashes:

    [client:7.0.0]
    fingerprint = GenshinImpact_Data/Managed/Metadata/global-metadata.dat:md5:…   ; optional now
    content_hash = sha256:…, sha256:…

When hashes are listed, installing the patch, Launch/`run` and building its server compare the
selected game's content hash (cached). No match = a **warning, not a block**: "This game's files
(sha256:abcd…, modified) don't match what <patch> expects for 7.0.0 (sha256:…). It may not work."
— *Continue anyway / Cancel* in the GUI, printed + `--yes` needed in the CLI. No hash listed = no
check. The version and fingerprint checks are unchanged. (A `content_hash` key in `[client:X]`
is rejected as unknown by launchers before 3.2.)

## Jobs, locks and partial states

* **One job at a time per patch source and per local server.** Install/Update/Remove of a patch
  source, building or removing a server, starting it or changing its database each hold a lock
  (in the GUI and on disk: `<home>/.busy-patch` / `.busy-server` with the owner's pid, so a CLI
  run and the GUI can't collide either). A second action on the same source/server is refused
  with "busy: '<job>' is still running"; the Patches list shows *busy: …*. A lock left by a
  process that died is taken over.
* **Build local server** and **Also host this server locally** are only enabled once the patch
  source is installed (its repo cloned); the CLI refuses `server build --from` before that.
* A failed or cancelled first install leaves the source **failed** (with the error); *Install*
  retries, *Remove* deletes whatever is left. A failed server build is listed as
  **build failed** with the reason; *Build* retries, *Remove* deletes the checkout.
* Every deletion the launcher does is checked: if files are still in use (Windows: an antivirus,
  a running `git.exe`/`java.exe`, …) the job **stops** with "files are still in use — running:
  git.exe (pid …)" instead of carrying on over a half-deleted folder. Close the program (or
  wait for the other job) and try again.
* git fetches go into a fresh `<dir>.gipsl-new` that is renamed into place when complete, so an
  interrupted fetch never leaves a broken checkout; our clones use `core.autocrlf=false` (patch
  files keep their line endings). Large fetches report their progress.
* **Git LFS:** repos whose `.gitattributes` use `filter=lfs` (e.g. server resources with TextMap
  JSON) get `git lfs install --local` + `git lfs pull`; afterwards no LFS pointer file may be
  left, else the job fails with the file names. `git-lfs` is a dependency (offered for install;
  Git for Windows includes it).

## Build steps (patcher.cfg)

* `{python}` runs a stdlib-only script with the launcher's own Python: from source the running
  interpreter, in the Windows .exe / AppImage the launcher itself (`--internal runpy SCRIPT
  ARGS`). A step that starts with `python3` / `python` / `py` is treated as `{python}` (older
  cfgs), so no system Python is needed. (The Microsoft Store `python3.exe` alias is never
  taken for a Python.) The Linux security-file stand-in runs the same way.
* gradle never keeps a daemon: `--no-daemon` is added to `gradlew`/`gradle` steps and
  `GRADLE_OPTS=-Dorg.gradle.daemon=false` is set; after a failed or cancelled step
  `gradlew --stop` runs and the step's process tree is killed (Windows: `taskkill /T /F`).
  On Windows `./gradlew` runs `gradlew.bat` through cmd.
* Every step's output goes to the job log and `launcher.log`; a failed step's error (and the
  GUI error dialog) shows its last 30 lines.
* **Build progress** (3.2.2): a server build runs in stages — fetch server repo, fetch resources
  repo (+ Git LFS), build steps, gradle build, finish — weighted by the server's last build
  (defaults until then: resources and gradle dominate). git fetch/checkout/`lfs pull` report
  their `--progress` %; gradle steps get `--console=plain` and move by `> Task` lines against
  the last build's task count (10 before the first build). The CLI shows one updating line on a
  terminal; the job log keeps the full output, git's progress collapsed to the last line of
  each phase.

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

Build steps never need a system Python (see *Build steps*); `./gradlew` runs `gradlew.bat`
without a daemon; a cancelled job kills its whole process tree (`taskkill /T /F`); a folder
that can't be deleted because a program still holds a file stops the job and names the
program (`tasklist`). MongoDB missing when a server starts: a portable MongoDB is offered first.
git, Git LFS, 7-Zip, Java and MongoDB can all be installed by the launcher itself (*Settings →
Install missing…*): official downloads, sha256-checked, unpacked into its data folder without
admin rights. winget and the download page are only offered if you decline that. Programs you
install yourself are found without restarting the launcher.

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

Verbose server log: start the local server with `GIPSL_SERVER_DEBUG=1` set (it adds `-debugall`;
every packet, spawn and death is logged — large logs, for bug hunting only).

## Mods

*Mods* tab (off by default): installs an optional mod loader and manages mods for the game.

* **Enable mods** — when on, a launch prepares the loader (downloaded once, sha256-checked, into
  `<data>/mods/`) and starts a small helper as soon as the game process appears; it stays up for the
  session and its output goes to the launcher log. If the loader can't be prepared, a warning is
  logged and the game starts anyway. Nothing is written into the game folder or the Wine prefix.
  Linux runs the helper in the game's prefix; on Windows it runs natively.
  The loader has to be in the game before it creates its graphics device, so it normally starts at
  once. To start it later, set the `GIPSL_MOD_DELAY` environment variable (seconds), or add
  `"delay": <seconds>` to `"mods"` in `settings.json`; too late and no mod applies (F12 does nothing).
* **Installed mods** — the folders in `<data>/mods/gimi/Mods/`. Disabling renames a folder with a
  `DISABLED_` prefix (the loader ignores those); *Remove* moves a mod to `<data>/mods/trash/`.
  *Install from file...* takes `.zip` (and `.7z`/`.rar` through 7-Zip); unsafe archives (absolute
  paths, `..`, symlinks) are refused. Reinstalling or repairing the loader never touches `Mods/`.
* **GameBanana** — search or browse Genshin mods (newest / most liked / recently updated), see a
  mod's files, scan result and license, and install one. A file whose scan result is not "clean" needs
  an explicit confirmation. Installed mods remember where they came from (`<data>/mods/mods.json`), so
  *Check for updates* can flag newer uploads. Requests are few, cached for 10 minutes, and sent with a
  generic `GI-PS-Launcher/<version>` user agent.
* **Compatibility** — after an install, or with *Check compatibility*, each mod's `[TextureOverride]`
  hashes are compared with public hash data for the game version picked on *Play*: ✓ should apply,
  ⚠ partly outdated, ✗ outdated, ? the data doesn't cover it. Mod files are not changed. The data is
  downloaded at run time and cached for a week (`<data>/mods/hash-index.json`):
  [GI-Model-Importer-Assets](https://github.com/SilentNightSound/GI-Model-Importer-Assets) and the
  hash tables of SilentNightSound's [fix script](https://gamebanana.com/tools/16433) (read as data,
  never run). It is not a per-version snapshot, so ✓ is a good sign, not a guarantee.

Mods are third-party files and can break after a game update.

## Tests

```
python3 -I tests/test_regression.py
python3 -I tests/test_v3.py          # + tests/test_v3_live.py (local git repos, fake java/mongod/wine)
python3 -I tests/test_gui_smoke.py
python3 -I tests/test_background.py
python3 -I tests/test_mods.py
```

`test_v3.py` also runs `tests/test_v32.py` (content hash, pack for mirror, schema 3, download
hash check, patch warnings, existing runner/prefix and database detection). They use temp dirs,
free high ports and local fakes only (no network, never 8088/27017/27018/443, never the real
home's runners/prefixes: `GIPSL_RUNTIME_SEARCH_HOME`).
Official downloads are tested against a fake sophon CDN on 127.0.0.1
(`tests/fixtures/fakes/fake_sophon.py`). Testing hook: `GIPSL_SOPHON_API=http://127.0.0.1:PORT`
points GenshinManager's getBuild API at such a fake (it is never needed for normal use).

## Credits

This launcher stands on a lot of other people's work — thank you to everyone who
contributed, directly or indirectly.

**Direct contributors**

- **oroborius** — author and maintainer.
- **aster** ([aster.sh](https://aster.sh/) · `@asterssh`) — launcher UI fixes and the
  terminal ANSI/SGR renderer that makes the server-log consoles readable (PR #1).

**Built on the work of (indirect)**

- **[LunaGC-Renewed](https://github.com/Merprose2/LunaGC-Renewed)** and
  **[LunaGCR-Resources](https://github.com/Merprose2/LunaGCR-Resources)** by Merprose2 —
  the private server this launcher downloads, patches and hosts.
- **[Grasscutter](https://github.com/Grasscutters/Grasscutter)** and its many contributors —
  the server lineage LunaGC descends from.
- **xeondev** — the client encryption patch the Windows/Wine builds apply.
- **[Wine](https://www.winehq.org/)**, **Proton** (dwproton build) and
  **[DXVK](https://github.com/doitsujin/dxvk)** — the compatibility layer, runner and
  Direct3D→Vulkan translation that run the Windows client on Linux.
- **[an-anime-game-launcher](https://github.com/an-anime-team/an-anime-game-launcher)** —
  the Wine-prefix approach this builds on.
- **[MongoDB](https://www.mongodb.com/)** — the server's datastore.

And, of course, **HoYoverse / miHoYo**, the creators of Genshin Impact. This is an
unofficial, fan-made tool for self-hosted and offline play; it is not affiliated with,
endorsed by, or connected to HoYoverse in any way.
