# genshin-patcher

> **Deprecated:** this v2.1 CLI is superseded by GI-PS-Launcher v3 at the repository root; kept for reference only.

An all-in-one installer and launcher for a Genshin Impact (global PC) private server, on Windows
and Linux. It is one Python script (3.13+, stdlib only) that drives a few external tools.

```
Download game (version X) -> Patch game? (repo URL) -> sets up the paired server next to it
                          -> Run server? -> Run client (dispatch IP:PORT)? -> done
```

```
patcher/genshin-patcher.py                        # guided mode (same as `wizard`)
patcher/genshin-patcher.py download OUTDIR [-v VER] [-a LANGS] [--url URL]
patcher/genshin-patcher.py pack SRC_DIR OUT_DIR [-v VER] [--chunk 2G] [--level 9] [--min-free 5G] [--delete-source]
patcher/genshin-patcher.py pack --cfg-only OUT_DIR [-v VER]
patcher/genshin-patcher.py repack OUT_DIR [-v VER] [--level 9] [--min-free 5G] [--threads N] [--force]
patcher/genshin-patcher.py patch GAME_DIR --repo GIT_URL [--ref REF] [--platform auto|windows|linux]
                                 [--dispatch HOST:PORT] [--install-dir DIR] [--server-dir DIR]
                                 [--no-server] [--runner DIR] [--wine-prefix DIR] [--game-version VER] [--yes]
patcher/genshin-patcher.py run-server [INSTALL] [--detach | --stop] [--wait SECS]
patcher/genshin-patcher.py run [INSTALL] [--dispatch HOST:PORT] [--dry-run]
```

`download`, `pack` and `patch` never start each other. `download` never patches. `run` starts the
local server in the background if it isn't running yet. Without `--yes`, `patch` prints its plan and
asks y/N. If stdin is not a terminal, the answer is No.

## The full flow

```bash
# 1. clean game -> ./Genshin/7.0.0/  (+ config.ini with game_version=7.0.0)
patcher/genshin-patcher.py download ./Genshin -v 7.0.0 -a English
# 2. patch it; the install (server, tools, runner, prefix, manifest) goes into ./Genshin/
patcher/genshin-patcher.py patch ./Genshin/7.0.0 --repo https://git.wyrd.games/oroborius/LunaGC-Renewed-ProLinux
# 3. server (MongoDB + LunaGC); foreground, or --detach for the background
python3 ./Genshin/genshin-patcher.py run-server --detach
# 4. client
python3 ./Genshin/genshin-patcher.py run
python3 ./Genshin/genshin-patcher.py run-server --stop
```

Or run the script with no arguments. The guided mode asks for these things in order, each with a
default and each skippable:
1. the install directory;
2. whether to download, then the source (`official` or a mirror URL), the version (`7.0.0`) and the
   voice-overs (`English`);
3. whether to patch, then the repo URL, the ref and the dispatch address (`127.0.0.1:8088`). The
   patch step then shows its plan and asks again;
4. whether to start the server in the background;
5. whether to start the game.

The default repo URL comes from `DEFAULT_PATCH_REPO` at the top of the script, which is set to
`https://git.wyrd.games/oroborius/LunaGC-Renewed-ProLinux`, the patch source for client 7.0.0 (its
`patcher.cfg` pairs the LunaGC server + its patch series with the client patches). If input ends
(EOF), the wizard stops. It never treats a missing answer as yes.

### Install layout written by `patch`

```
<install>/                    (default: the parent of GAME_DIR, e.g. ./Genshin — but if that parent
                              is $HOME, /home, / or a drive root: <parent>/<game folder>-launcher)
  7.0.0/                      the game; lunagc-launch.cfg points back to <install> (+ dispatch, informational)
  launcher.cfg                install manifest: run / run-server need no flags
  genshin-patcher.py          copy of this script
  tools/                      the patch repo's tools, lunagc-forward.py, logs/; Linux: secfile/, game -> ../7.0.0
  server/                     paired server checkout (+ resources/), built; config.json
  mongodb/data/               project-local MongoDB data
  runner/ prefix/ downloads/  Linux: Wine runner, Wine prefix, cached runner/Mono/DXVK archives
  logs/                       server.log, mongod.log, game.log
```

`launcher.cfg` (written by `patch`; `run-server` updates `mongo_port`):
```ini
[install]
schema = 1
patcher = LunaGC-Renewed ProLinux
repo = https://… ; repo_commit = <sha>
platform = linux
game_dir = /…/Genshin/7.0.0
game_version = 7.0.0
tools_dir = /…/Genshin/tools
listen = 127.0.0.1:8088          ; what the patch DLL talks to (fixed)
dispatch = 127.0.0.1:8088        ; real dispatch server (forwarded if different)
[server]
enabled = yes                    ; no = --no-server or remote dispatch
dir = /…/Genshin/server
artifact = LunaGC-7.0.jar
java = 25
mongo_port = 27017               ; the port actually used is written back here
config_set = [...]               ; from patcher.cfg, applied to config.json by run-server
[linux]
runner = /…/Genshin/runner/<runner_dir>
prefix = /…/Genshin/prefix
sec_payload = OSRELWin7.1.0.bin
secsrv_port = 443
```

## download

- **Official (default)**: HoYoverse sophon CDN via `../GenshinManager` (`-v`, `-a`, `--with-videos`,
  `--yes`). `-v latest` is resolved through `.GenshinManager.json` and the folder is renamed to the
  real version.
- **Custom (`--url`)**: accepted only if the folder has a valid `gameassets.cfg`. Without one you get
  a clear error. The URL may point at the version folder itself, or at a parent that holds
  `<ver>/gameassets.cfg` when `-v` is given. It can be `http(s)://`, `ssh://`, `sftp://` or
  `[user@]host:path` (the SSH forms need `rsync` + `ssh`). Plain archive URLs, sophon-base URLs
  and the old `--source external`/`MIRRORS` mode are gone.
- **Checks before anything downloads**:
  - `schema` (a higher number means "update the patcher"), `game = GenshinImpact`, `region = global`
    and `unpatched = true`;
  - `version` is a valid `X.Y.Z` and equals `-v` (if `-v` is omitted, the mirror's version is used);
  - the requested languages are all in `languages`, and the `layout` is supported;
  - every `INDEX` is read, and its chunk count and byte total must match the cfg.
- **Chunked sets**: one chunk at a time: download, check size and sha256, extract, delete. Free
  space needed is the installed size plus one chunk. **Multivolume sets**: all `chunks` volumes are
  fetched, their total size is checked, then they are extracted. A warning tells you the whole set
  must be on disk at once, plus about as much again while extracting.
- **Free space** is checked before every chunk (the chunk + its extracted size; ~2x the chunk until
  it can be listed) and again from the archive listing right before extracting.
- **Resumable**: downloads are staged in `OUTDIR/.gi-dl-<ver>/<set>/`, which is kept when a run
  fails. A re-run reuses the `.part` files (HTTP Range) and skips every chunk whose
  `<chunk>.done` marker (its INDEX sha256) says it was already extracted. The staging dir is
  removed once everything succeeded. A connection that drops before `Content-Length` is reached
  is an error, never a silently short file.
- **Archive listing check**: before extracting, every mirror archive is listed (`7z l -slt`), and
  absolute paths, drive letters, `..` components, backslashes in names, and symlink / hard-link /
  reparse-point / device entries are refused. Extraction also refuses to go through an existing
  symlinked dir.
- **After either source succeeds**: `<ver>/config.ini` is written:
  `[general] game_version=<ver> channel=1 sub_channel=0 cps=mihoyo`.

## gameassets.cfg (schema 1)

It lives in the mirror's version folder. `pack` writes it, and `pack --cfg-only` writes it for a
folder that is already packed.

```ini
[gameassets]
schema = 1
game = GenshinImpact
region = global                 ; global|cn (only global is downloadable for now)
version = 7.0.0
layout = chunked-7z             ; or multivolume-7z
unpatched = true                ; must be true
languages = English, Japanese
sets = game, audio-English, audio-Japanese
total_size = 5000816            ; sum of the set sizes (archive bytes)
created = 2026-11-18T03:05:08Z  ; newest INDEX (or volume) mtime -> deterministic
packer = genshin-patcher 2.1     ; free text (informational)

[set:game]
index = game/INDEX              ; chunked only; must be <set>/INDEX
chunks = 2                      ; chunk count (chunked) or volume count (multivolume)
size = 2200356                  ; bytes of the archives in this set
```

Folder layout: `<ver>/<set>/Genshin-<ver>-<set>.cNNN.7z` + `INDEX` (`<name> <size> <sha256>` per
line), or `<ver>/<set>/Genshin-<ver>-<set>.7z.001 …`. Sets are `game` and `audio-<English|Japanese|Chinese|Korean>`.
Unknown keys or sections are errors. The compression level is deliberately **not** recorded in the
cfg: patcher 2.0 would reject an unknown key, and it doesn't need one (7z archives are
self-describing, and 2.0 extracts LZMA2 chunks fine).

## pack

`pack SRC_DIR OUT_DIR` builds the chunked layout, `SHA256SUMS` and `gameassets.cfg`. It is resumable
through `OUT_DIR/.plan/` and stays memory/disk-safe with `--delete-source`.
- On every run (first or resumed), the source must be a global install (`GenshinImpact.exe`) and **unpatched**:
  an `Astrolabe.dll` that contains `127.0.0.1:8088` is refused. That check runs before anything can be
  deleted.
- `config.ini`, `.GenshinManager.json` and `lunagc-launch.cfg` are not packed.
- `--level N` (0-9, default **9**): 7z level for new chunks. 1-9 use 7z's default method for that
  level (LZMA2, plus BCJ2 for executables); `--level 0` is the old store mode (`-mx=0`, what 2.0
  always did). Threads are 7z's default (`-mmt`). The level is recorded in `.plan/META.json`; a
  resumed pack keeps the recorded level and says so if `--level` differs, so chunks never mix
  levels silently. A plan from 2.0 (no level recorded) is treated as level 0.
  Measured on the 7.0.0 mirror (-mx=0 -> -mx=9): game c001 2133 -> 1401 MB, c040 1432 -> 1043 MB,
  c020 2120 -> 2057 MB, audio 2140 -> 2131 MB.
- `pack --cfg-only OUT_DIR [-v VER]` rebuilds the cfg from `INDEX` files, or from `.7z.NNN` volumes.
  It only stats the chunks and never reads them, so it cannot check that they are unpatched: it
  writes `unpatched = true` as an assertion. Use it for a mirror whose source has already been deleted.
- **Resuming** (`OUT_DIR/.plan` exists): refused if SRC_DIR is not the one the plan was made for.
  The region/unpatched check runs on every run. With `--delete-source`, a chunk's sources are only
  deleted after each remaining source file was matched against the archive's own listing (path,
  size and CRC); on any mismatch nothing of that chunk is deleted and the run stops.
  On a folder that `pack` wrote, it reproduces the same cfg byte for byte.

## repack

`repack OUT_DIR [--level 9] [--min-free 5G] [--threads N] [--force]` recompresses an existing
chunked mirror **in place**, for mirrors whose source install is gone (`--delete-source`). Chunk
names do not change. It holds the same `OUT_DIR/.lock` as `pack`, and keeps its state in
`OUT_DIR/.repack/` (removed on success).

For each chunk listed in each set's `INDEX` (sets in pack order: `game`, then `audio-*`):
1. Skip it if its `.repack/<set>/<chunk>.done` marker says it is already at the target level. Without
   a marker, the `7z l -slt` `Method` field is used: all `Copy` = stored, all LZMA/LZMA2 = compressed.
   A compressed chunk is skipped for any `--level` 1-9, because its exact level can't be read back
   (the dictionary shown depends on the data size and the 7z version); `--force` recompresses it anyway.
2. Check that the chunk still matches its `INDEX` entry (size and sha256), so a stale INDEX or a
   corrupt chunk stops the run rather than being recompressed.
3. Check free space: `max(2 x chunk, chunk + extracted size) + --min-free`.
4. Extract into `OUT_DIR/.repack/work/`, `7z a -t7z -mx=N` (+ `-mmt=N` with `--threads`) into
   `<chunk>.tmp`, `7z t` it, and compare its listing (path, size, CRC) with the old chunk's listing
   exactly.
5. Write a `.pending` marker (level, new size, sha256), `os.replace` the `.tmp` over the chunk, then
   write the `.done` marker. If the run dies between the replace and the marker, the next run finds
   the chunk matching `.pending` and marks it done.
6. Update that set's `INDEX`, `SHA256SUMS` and `gameassets.cfg`, so the mirror is self-consistent
   between chunks. A client that is downloading the chunk being replaced gets a sha256 mismatch and
   must re-run its download. For a public mirror, take it offline or accept that during the repack.

Any failure (7z error, failed test, listing mismatch, not enough space) stops the run with the old
chunk intact; the `.tmp` and the work dir are removed. Re-run the same command to resume. Once
every chunk is done, every `INDEX`, `SHA256SUMS` and `gameassets.cfg` are rewritten (the cfg with
the same code as `pack --cfg-only`, schema 1, no new keys; it stays readable by patcher 2.0).

- The level is recorded in `.repack/META.json`; a resumed repack keeps it and says so if `--level`
  differs.
- `repack` refuses while `OUT_DIR/.plan/` exists: a later `pack` resume would rewrite `INDEX` from
  the pre-repack hashes. If the pack has finished, delete `.plan/` (it must not be published anyway).
- **Resources**: one chunk is worked on at a time. LZMA2 at `-mx=9` uses roughly 0.7 GB of RAM per
  2 threads with 7z's default thread count (all cores). On a shared server, cap it with
  `--threads N`, and consider `nice -n 19 ionice -c3`. Expect several minutes per 2 GB chunk.
- Example (7.0.0 mirror, on the mirror host):
  `nice -n 19 python3 genshin-patcher.py repack /srv/mirror/7.0.0 --level 9 --min-free 5G --threads 8`

## patch

1. It shallow-fetches the repo with `git init` + `fetch --depth 1 <ref>` + `checkout FETCH_HEAD`,
   so the ref can be a branch, a tag or a commit. Accepted URLs are `https://`, `file://` and local
   paths. `ssh`, `http`, `ext::` and anything starting with `-` are refused. The same rules apply
   to the server and resources repos.
2. It requires `patcher.cfg` at the repo root and validates the schema, `game`, `region` and
   `patch_type`. It also refuses unknown keys and checks every path and placeholder.
3. It detects the installed version in this order: `config.ini game_version`, then
   `.GenshinManager.json version`, then `GenshinImpact_Data/Persistent/ScriptVersion`. If none of
   those works, it errors and asks for `--game-version`. The version must appear in `client_versions`.
4. It prints a summary: the exact build commands with placeholders filled in, every file and tool,
   every download with its sha256, and the server, runner and prefix plan. Then it asks y/N.
5. It runs the steps in this order. Everything that can fail runs **before the game dir is
   touched**, so e.g. a failing `secfile_fetch` leaves the game unchanged:
   1. the server: fetch it, then fetch the resources, then run the build, then check `artifact`.
      If a previous `patch` left a server in the install, that server is kept;
   2. the platform build (in the repo);
   3. it verifies every patch file (exists, sha256) and tool;
   4. it copies the tools to `<install>/tools`, writes the forwarder and copies itself into the
      install;
   5. on Linux: the runner, the prefix, the security-file step and the cert;
   6. it applies the patch files to the game, then writes `lunagc-launch.cfg` and the manifest. If
      anything in this last step fails, the game files are restored to what they were.
- **Backups (`.orig`)**: a file that already equals the patch file is left alone. A file that
  contains the patch marker (`127.0.0.1:8088`) is never saved as `.orig`. If `.orig` exists but
  differs from the current (unpatched) file, e.g. after a game update, the old backup is moved to
  `.orig.<previous version>` (or `.orig.<timestamp>`) and the current file becomes `.orig`.

### patcher.cfg (schema 1)

```ini
[patcher]
schema = 1
name = LunaGC-Renewed ProLinux
game = GenshinImpact
region = global
client_versions = 7.0.0              ; comma list, exact match
patch_type = astrolabe-dll           ; only type known
dispatch_default = 127.0.0.1:8088

[server]                             ; optional; omitted = patch only
repo = https://github.com/Merprose2/LunaGC-Renewed
ref = 7.0
resources_repo = https://github.com/Merprose2/LunaGCR-Resources
resources_ref = main
resources_dir = resources
java = 25                            ; checked before building and before running
build = git apply -q -R --check {repo}/server-patches/0001-lunagc-prolinux.patch || git apply {repo}/server-patches/0001-lunagc-prolinux.patch
        python3 {repo}/bin/remove-openstates.py resources/ExcelBinOutput/OpenStateConfigData.json 6101
        ./gradlew jar -PskipHandbook=1     ; one shell command per line, run in the server dir
artifact = LunaGC-7.0.jar             ; required: what run-server starts (java -jar)
mongo_port = 27017                   ; optional; default 27017
config_set =                         ; optional; config.json edits done by run-server
    server.dispatch.regions.0.Name = "os_usa"

[patch:windows]
files = server:patch/Astrolabe.dll -> GenshinImpact_Data/Plugins/Astrolabe.dll
sha256 = <optional: one per file, same order, '-' to skip one>

[patch:linux]
build = python3 bin/make-wine-patch.py {server}/patch/Astrolabe.dll {stage}/Astrolabe.wine.dll
files = stage:Astrolabe.wine.dll -> GenshinImpact_Data/Plugins/Astrolabe.dll
tools = repo:Game.sh, repo:Server.sh, repo:bin/secsrv.py, repo:bin/hostredirect.c, repo:bin/make-wine-patch.py

[linux]                              ; optional: runner + prefix automation
runner_url = https://github.com/…/dwproton-11.0-17-x86_64.tar.xz
runner_sha256 = <required with runner_url>
runner_dir = dwproton-11.0-17-x86_64/files     ; dir inside the archive that holds bin/wine
mono_url = https://github.com/wine-mono/…/wine-mono-11.3.0-x86.msi   ; optional
mono_sha256 = …
dxvk_url = https://github.com/doitsujin/dxvk/releases/download/v2.7.1/dxvk-2.7.1.tar.gz   ; optional
dxvk_sha256 = …
dxvk_dir = dxvk-2.7.1                ; dir inside the archive holding x64/ x32/
sec_payload = OSRELWin7.1.0.bin      ; file name in tools/secfile/
secfile_fetch = <optional commands run in tools/ to obtain the payload>
```

**Safety rules**
- Sources must use the prefix `repo:` (the patch repo), `server:` (the server checkout) or `stage:`
  (build output). A cfg can never name a URL for a game file.
- Every path must be relative. Absolute paths, `..`, backslashes and drive letters are refused.
  Each path is also re-checked with `realpath` after joining, which catches symlinks that point out
  of the repo, server, game or tools dir.
- These are refused as `files` sources or destinations, and as `tools`: HoYo files such as
  `GenshinImpact.exe`, `UnityPlayer.dll`, `mhypbase.dll` and `HoYoKProtect.sys`, any `OSREL*.bin`,
  and anything under a `secfile/` path.
- Placeholders in commands are limited to `{repo} {server} {stage} {game} {install} {tools}`.
  Values are shell-quoted, so **cfg authors must not wrap a placeholder in their own quotes**
  (`"{server}"` would break). On Linux they are quoted with `shlex.quote`; on Windows every value
  is put in double quotes, and a path containing `%`, `^`, `&`, `|`, `<`, `>` or `"` is refused
  (cmd.exe can't quote those safely). A leading `python3` becomes the running interpreter. On
  Windows a leading `./` is dropped, so `./gradlew` runs `gradlew.bat` under `cmd`.
- `[linux]` downloads are limited to runner, Mono and DXVK. They must be `https://` (or `http://`
  to `127.0.0.1` for local tests), and the sha256 is required and verified. Tars are extracted with
  the `data` filter.

**`--no-server`** skips the resources, the Java check, the build and the local server entry. If
`server:` or `{server}` is used, the server repo is still checked out temporarily for those files.

### Dispatch

The patch DLL hardcodes `http://127.0.0.1:8088`; this was checked in the DLL's strings, and it
has no config. So `--dispatch` defaults to `127.0.0.1:8088`, which is the paired local server.
- **Another `HOST:PORT`**: it is stored in `launcher.cfg`. `run` then starts `tools/lunagc-forward.py`
  (asyncio TCP relay `127.0.0.1:8088 -> HOST:PORT`) before the game, and no local server is set up.
  The forwarder and a local server can't both hold 8088, so `run` refuses to start the forwarder
  while 8088 is busy.
- **Per-run override**: `run --dispatch HOST:PORT`.
- **Remote servers**: the game's UDP address comes from the server's dispatch response
  (`server.dispatch.regions[].Ip/Port` in its `config.json`). A remote server must put an address
  there that the client can reach. The forwarder only relays the HTTP dispatch.
- **Linux**: the security-file stand-in (`bin/secsrv.py`, `127.0.0.1:443`) and the
  `bin/hostredirect.c` LD_PRELOAD shim are needed whichever dispatch target you use. They come from
  the patch repo's `tools`. secsrv proxies non-security requests to `127.0.0.1:8088`, so with a
  forwarder they also reach the remote server.

## run-server

`run-server [INSTALL]` (default: this script's dir, then the current dir):
- **Java**: checks `java` and the major version from `launcher.cfg`. If it is missing or too old,
  it tells you which package to install (Arch `jre-openjdk-headless`, Debian `openjdk-NN-jre-headless`
  or Temurin).
- **MongoDB**:
  - it needs `mongod` on PATH; if it isn't there, you get install hints;
  - it starts a project-local `mongod` (data in `<install>/mongodb/data`, `127.0.0.1` only) on
    `mongo_port`, default 27017. If that port is taken, it uses the next free one (27018…) and
    writes the port back to `launcher.cfg`;
  - it puts `mongodb://127.0.0.1:<port>` into `config.json` `databaseInfo.server/game.connectionUri`
    (keeping a `config.json.bak`), then applies the cfg's `config_set` edits;
  - if `config.json` doesn't exist yet, it starts the server once so the server writes its defaults,
    stops it, and then edits the file.
- **The server process**: it runs `java -jar <artifact>` in the server dir. Its stdin is a pipe that
  stays open, so the LunaGC console never sees EOF (no "EOF detected" spam). Ctrl+C or
  `run-server --stop` sends `stop` to the console, then stops MongoDB.
- **`--stop`** works the same on Linux and Windows: it writes `logs/run-server.stop`, which the
  running `run-server` polls; that run then stops the server and MongoDB cleanly and exits. Only
  if it hasn't exited after `--wait` seconds (min 60) is it signalled (SIGTERM / `taskkill /T`,
  then `/F`), and the result is reported as it is. The pid in `logs/run-server.pid` is only acted
  on if it is still this tool's `run-server` (same start time and command line; where the OS
  can't tell, the dispatch port must be up) — a stale pid file is removed, not signalled.
- **Windows**: `mongod` and `java` are started with `CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`.
  `mongod --shutdown` doesn't exist there, so MongoDB is stopped with `mongosh`/`mongo`
  `db.adminCommand({shutdown:1})` if one is on PATH, else CTRL_BREAK, else terminated (reported).
- **`--detach`**: runs the same thing in the background (`logs/server.log`) and waits for the
  dispatch port.

## run

**Windows**
1. Starts the forwarder if the dispatch isn't the default.
2. Otherwise starts the local server in the background if it isn't running.
3. Launches `GenshinImpact.exe`. If Windows asks for elevation, it uses `runas`.

**Linux** does the same thing `Game.sh` does:
1. Starts the forwarder or the local server, as on Windows.
2. Runs `wineserver -k`, then removes the `HoYoProtect` service from the prefix's `system.reg` and
   `HoYoKProtect.sys`. It also restores `mhypbase.dll` from `.bak` if needed.
3. Starts `tools/bin/secsrv.py` on `127.0.0.1:443` with `tools/secfile/<sec_payload>` + `cert.pem`/
   `key.pem`.
4. Builds `tools/bin/hostredirect.so` with `gcc` if it is missing or older than `hostredirect.c`,
   and puts it in `LD_PRELOAD`. `ld.so` splits that variable on spaces and colons, so if the path
   has either, a copy named by its sha256 is preloaded from `$XDG_RUNTIME_DIR/genshin-patcher/`
   (or a private `<tmp>/genshin-patcher-<uid>/`).
5. Launches `wine c:\windows\system32\steam.exe Z:\…\GenshinImpact.exe` with the prefix, the runner
   and `WINE_ENABLE_TIMEOUT_FIX=1 WINELOADERNOEXEC=1 DXVK_STATE_CACHE_PATH=<game>`.
   The log goes to `logs/game.log`.
6. When the game exits, it stops the stand-in and the forwarder. The background server keeps running.

**Port 443**: binding it needs `net.ipv4.ip_unprivileged_port_start <= 443`, or root. `run` checks
this and, if needed, prints the exact
`sudo sysctl -w net.ipv4.ip_unprivileged_port_start=443` (plus a `/etc/sysctl.d/` line to make it
stick). On this machine the value is `0`, so no change is needed.

**The security payload** (`OSRELWin7.1.0.bin`) is a HoYo file. It is never bundled or shipped by a
patch repo. Copy it into `<install>/tools/secfile/`, or use a repo whose cfg has a `secfile_fetch`
step (shown and confirmed like any other command). `patch` generates `cert.pem`/`key.pem` (self-signed,
`CN=dispatchosglobal.yuanshen.com`) with `openssl` if they are missing.

### Linux runner + prefix (from `[linux]`, or `--runner DIR` / `--wine-prefix DIR`)

This is the logic of `bin/prefix-setup.sh`, ported. Every step is skipped when it is already done.
1. Downloads the runner archive, checks its sha256 and extracts it into `<install>/runner/`.
2. `wineserver -k`.
3. If there is no `system.reg`: `wine wineboot -u` into `<install>/prefix`, followed by
   `wineserver -w`.
4. Wine Mono, if `mono_url` is set and `wine uninstaller --list` doesn't show it:
   `msiexec /i … /qn /norestart`.
5. DXVK, if `dxvk_url` is set and `user.reg` has no `"dxgi"="native"`: copies `x64/*.dll` to
   `system32` and `x32/*.dll` to `syswow64`, then sets native `DllOverrides` for
   `d3d9 d3d10core d3d11 dxgi`.
6. Warns if `system32/steam.exe` is missing. Proton-based runners such as dwproton provide it, and
   the launch chain needs it.

`patch` writes `.genshin-patcher-prefix` into a prefix it creates. A non-empty dir without
`system.reg` (a failed wineboot) is only wiped if it has that marker; otherwise `patch` refuses.
`patch` uses an existing prefix given with `--wine-prefix` as it is. `run` still removes the
HoYoProtect service from it on every launch, as `Game.sh` did.

## Requirements

- `download`: Python 3.13+ and `7z`; `zstd` for the official source (GenshinManager); `rsync` and
  `ssh` for SSH mirrors.
- `pack`, `repack`: `7z`.
- `patch`: `git`; whatever the cfg's build needs (Java 25 for LunaGC). On Linux, the
  LunaGC-Renewed-ProLinux repo's steps also need `gcc`, `openssl`, `curl` (its `secfile_fetch`),
  `7z` and `rsync`.
- `run-server`: `java`, `mongod`.
- Linux `run`: `gcc` (once, for the shim) and `openssl` (once, for the cert).

For personal, self-hosted use with your own server.
