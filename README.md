# GI-PS-Launcher

A cross-platform (Windows + Linux) launcher for a self-hosted **Genshin Impact (global PC)**
private server. One Python script, stdlib only:

- **download** a clean client: from HoYoverse's official sophon CDN (via the bundled
  `GenshinManager`) or from a chunked mirror that publishes a `gameassets.cfg`;
- **patch** it from a *patch repo*: a git repo whose `patcher.cfg` pins the paired server, how to
  build it, and the client patch for each platform. Nothing runs unless the cfg validates against
  the installed client version, and you confirm the printed plan;
- set up **Wine** on Linux (runner, prefix, Wine Mono, DXVK, all sha256-verified), plus the
  security-file stand-in and host redirect the 7.x client needs there;
- **run-server** (MongoDB + LunaGC) and **run** the patched client.

The default patch repo is
**[LunaGC-Renewed-ProLinux](https://git.wyrd.games/oroborius/LunaGC-Renewed-ProLinux)**: LunaGC-Renewed
for client **7.0.0** (pinned upstream + a patch series) and its client patches.

```
Download game (version X) -> Patch game? (repo URL) -> sets up the paired server next to it
                          -> Run server? -> Run client (dispatch IP:PORT)? -> done
```

## Quick start

```bash
git clone https://git.wyrd.games/oroborius/GI-PS-Launcher
cd GI-PS-Launcher

# guided mode: asks each step below in order, every step skippable, nothing runs without a yes
python3 patcher/genshin-patcher.py            # same as: python3 patcher/genshin-patcher.py wizard

# or step by step:
# 1. clean 7.0.0 client from the mirror -> ./Genshin/7.0.0/
python3 patcher/genshin-patcher.py download ./Genshin -v 7.0.0 -a English \
        --url https://dl.wyrd.games/genshin/7.0.0/
#    (omit --url to download from the official HoYoverse CDN instead)
# 2. patch it; server, tools, runner and prefix are installed into ./Genshin/
python3 patcher/genshin-patcher.py patch ./Genshin/7.0.0 \
        --repo https://git.wyrd.games/oroborius/LunaGC-Renewed-ProLinux
# 3. MongoDB + LunaGC in the background
python3 ./Genshin/genshin-patcher.py run-server --detach
# 4. the game (under Wine on Linux)
python3 ./Genshin/genshin-patcher.py run
# stop the server
python3 ./Genshin/genshin-patcher.py run-server --stop
```

On Windows use `py` (or `python`) instead of `python3`. `patch` copies the script into the install,
so `run-server` and `run` need no flags afterwards. Add `--dispatch HOST:PORT` to `patch` or `run`
to play on a remote server instead of the local one.

## Requirements

All platforms:
- **Python 3.13+** (stdlib only)
- **git** (patch repo, server and resources checkouts)
- **7-Zip** (`7z`/`7za`/`7zr` on PATH, or the default install on Windows) for mirror downloads (`--url`)
- for official downloads: Python 3.14 (`compression.zstd`) or the `zstd` tool
- for the local server: a **JDK 25** (the server is built with Gradle) and **MongoDB** (`mongod`)

Linux, additionally:
- `gcc` (builds the host-redirect shim), `openssl` (self-signed cert for the security-file stand-in),
  `curl` (used by the patch repo's security-file fetch)
- `rsync` + `ssh` only for `ssh://` / `host:path` mirrors
- binding `127.0.0.1:443` as a user: `net.ipv4.ip_unprivileged_port_start <= 443` (`run` checks it
  and prints the exact `sysctl` command if needed)
- Wine runner, prefix, Mono and DXVK are downloaded by `patch` from the patch repo's `[linux]` section

Windows, additionally:
- `mongosh` is optional (used for a clean MongoDB shutdown)
- the patched client may ask for elevation; `run` uses `runas` then

Arch: `pacman -S python git 7zip zstd jdk-openjdk gcc openssl` + MongoDB from the AUR.
Debian/Ubuntu: `apt install python3 git 7zip zstd openjdk-25-jdk-headless gcc openssl` (or Temurin 25) +
MongoDB from mongodb.org. Windows: Python, Git, 7-Zip, Temurin JDK 25 and MongoDB Community from
their installers.

## Layout

```
patcher/genshin-patcher.py     the launcher (download, pack, repack, patch, run-server, run, wizard)
patcher/README.md              detailed docs: every subcommand, gameassets.cfg + patcher.cfg schema, safety rules
GenshinManager/GenshinManager  official sophon CDN downloader used by `download` (no --url)
GenshinManager/sophon.py       sophon manifest parser
GenshinManager/README.md       GenshinManager on its own
```

The script finds `GenshinManager/` next to `patcher/`, so keep the two folders together.

## Documentation

**[patcher/README.md](patcher/README.md)** covers everything in detail: the guided mode, the install
layout and `launcher.cfg`, `download` sources and checks, building a mirror (`pack` / `repack`,
`gameassets.cfg`), how `patch` validates and orders its steps, the `patcher.cfg` schema for writing
your own patch repo, dispatch / remote servers, `run-server`, `run`, and the Linux runner/prefix setup.

## Notes

- No game files, HoYo payloads or patch binaries are part of this repo. The client comes from HoYo's
  CDN or your mirror; server and client patches come from the patch repo you choose.
- The 7.x security payload the Linux setup needs is a HoYo file: it is fetched from live dispatch by
  the patch repo's `secfile_fetch` step (shown and confirmed like any other command), never shipped.
- For personal, self-hosted use with your own server.
