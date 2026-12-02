# GI-PS-Launcher: guide for patch-source and mirror maintainers

This guide is for people who publish things that GI-PS-Launcher reads:

* **Patch sources.** A git repository with a `patcher.cfg` at its root. It describes the
  client patch for each OS, the Linux runtime and, optionally, the private server that goes
  with the patch.
* **Mirrors.** A static file host with a packed, **unpatched** game. It holds
  `gameassets.cfg` per version folder and, optionally, `gameassets-index.cfg` at the root.

It describes launcher **3.8.x** (`gi-ps-launcher --version`). File formats are versioned with
a `schema` number. A launcher refuses a schema newer than the one it understands and says
"update the launcher", so use the oldest schema that has the features you need.

In the examples, `gi-ps-launcher` stands for whatever you run: the AppImage, the Windows
`.exe`, or `python3 gi-ps-launcher.py` from a source checkout.

---

## 1. Overview

### What the launcher reads

| File | Where | Read how |
|---|---|---|
| `patcher.cfg` | Root of a git repo. The repo can be at any `https://` git host, a `file://` URL or a local directory. | `git fetch` at a commit. The repo is not cloned until the user installs it. |
| `gameassets.cfg` | A mirror's version folder, e.g. `https://example.com/genshin/7.0.0/` | `GET` over HTTP(S), or `cat` over SSH |
| `gameassets-index.cfg` | A mirror's root, e.g. `https://example.com/genshin/` | The same. It is optional, because version folders can also be found from a directory listing. |
| `<set>/INDEX` | Each set folder of a `chunked-7z` mirror version | The same |

### Trust model

The launcher treats every file listed above as untrusted input. Write your files with these
rules in mind:

* **Strict parsing.**
  * Unknown sections and unknown keys are errors.
  * A duplicate key or section is an error.
  * A missing required key is an error.
  * A schema newer than the launcher understands is refused.
  * Nothing is guessed or skipped.
* **Commits are pinned.**
  * When a user adds a patch source, the launcher records the commit that the user's ref
    (branch, tag or SHA; the default is the remote `HEAD`) points to.
  * **Install** checks out exactly that commit.
  * **Update** moves the record to the newest commit of the *same* ref.
  * A user who added your repo at a tag or a SHA never moves forward until they add it again.
* **Paths stay inside their directory.** Every path in a cfg must be relative and must use
  `/` as the separator. The launcher refuses any path that:
  * contains a `..` component or a `\`;
  * is absolute, or starts with a drive letter or `~`.

  Paths are also resolved with `realpath`, so a symlink cannot lead outside its directory.
* **Patch files are never downloaded from a URL.** Every patch file and tool comes from the
  patch repo (`repo:`), from the server repo (`server:`) or from your build's output
  (`stage:`).
* **The only URL downloads a patcher.cfg can trigger** are the Linux runner, Wine Mono and
  DXVK archives.
  * Each must be `https://`. Plain `http://` is allowed only to `127.0.0.1`, `localhost`
    or `[::1]`.
  * Each must have a sha256, which is mandatory and is checked after the download.
* **HoYo files are refused.** A patch repo may never ship the following, as a patch file or
  as a tool:
  * the game binaries: `GenshinImpact.exe`, `YuanShen.exe`, `UnityPlayer.dll` and
    `mhypbase.dll`;
  * the anti-cheat files: `HoYoKProtect.sys`, `mhyprot2.sys`, `mhyprot3.sys` and
    `rtlbase.dll`;
  * any path with a `secfile` component;
  * any `osrel*.bin` file.
* **Users see every command before it runs.** Before an install or a server build, the
  launcher shows the plan, including every build command exactly as it will run, and asks
  for confirmation.
* **Checksums.**
  * Patch files can be pinned with a sha256. The launcher always records each file's
    sha256 and compares it again at every launch.
  * `chunked-7z` mirror chunks are checked against the sha256 in their `INDEX`.
  * `multivolume-7z` sets have no INDEX, so only their total size is checked. Use
    `chunked-7z`.
  * Before extracting, the launcher checks each archive's listing for absolute paths,
    `..` components and links.
  * After a download, the game is checked against `pkg_version` and/or the content hash.
* **The game folder stays stock.** Installing a patch source never touches the game.
  * Patch files are copied in at launch.
  * Before a stock file is replaced for the first time, it is backed up to
    `<game>/.gipsl/stock/` once its md5 has been checked against `pkg_version`.
  * Mirrors must be **unpatched**.

### What users do with your work

* **Patch source:** add the repo URL, then press **Install**. Later, press **Update**.
  The launcher runs your per-OS build, checks the files and keeps them ready. They are
  swapped into the game at **Launch**.
* **Local server (optional):** press **Build local server** (`server build --from SOURCE`).
  The launcher fetches and builds the server that your `[server]` section describes, then
  starts and stops it, and applies your `config_set` at every start.
* **Mirror:** add the mirror URL in the Game library (or `mirror add URL`), pick a version
  and download it.

---

## 2. Patch source repos: `patcher.cfg` reference

### File format

* The file is INI. **Section names are case-sensitive**: `[Patcher]` fails with `missing
  [patcher] section`, and `[Patch:Windows]` with `unknown section`. Key names are
  case-insensitive, but keep them lower case.
* **Comments:**
  * `#` or `;` at the start of a line makes the whole line a comment. This also works
    between the continuation lines of a multi-line value.
  * `;` is also an inline comment, but only when whitespace comes before it. So
    `cmd1 ; cmd2` is cut to `cmd1`. Write `cmd1;cmd2`, put each command on its own line,
    or move the logic into a script.
* **`%` is literal.** The parser does no interpolation, so URLs can contain `%`.
* **Multi-line values:** indent the continuation lines. The first line may be empty, as in
  `config_set =` followed by indented lines.
  * `build`, `secfile_fetch` and `config_set`: one entry per non-empty line.
  * `client_versions`, `files`, `tools`, `fingerprint` and `content_hash` (in
    `[client:X]`): entries are separated by commas and/or newlines.
  * `sha256` (in `[patch:*]`): entries are separated by **commas only**. To spread it over
    several lines, end each line with a comma.
* **Schemas:**
  * `schema = 1` is the base format.
  * `schema = 2` adds the `[client:X.Y.Z]` sections. It is needed only when you use them.

### Sections

| Section | Required | Purpose |
|---|---|---|
| `[patcher]` | yes | Identity, supported versions, patch type, default server address |
| `[server]` | no | The private server that pairs with this patch. Used by *Build local server* and by `server:` paths. |
| `[patch:windows]` | at least one `[patch:*]` for an OS to be supported | Client patch for Windows |
| `[patch:linux]` | the same | Client patch and launch tools for Linux/Wine |
| `[linux]` | no, but needed in practice on Linux | Wine runner, Wine Mono, DXVK and the security-file step |
| `[client:X.Y.Z]` | no (`schema = 2` only) | Checks that a game install is the build you expect |

The parser rejects any other section. An install on an OS that has no `[patch:<os>]`
section fails with `patcher.cfg has no [patch:linux] section — '<name>' does not support
linux`.

### `[patcher]`

| Key | Required | Value |
|---|---|---|
| `schema` | yes | `1` or `2` |
| `name` | yes | Display name. It is also used to make the patch source id, e.g. `My Server` becomes `my-server`. |
| `game` | yes | Must be `GenshinImpact`. This is checked when the source is added. |
| `region` | yes | Must be `global`. This is checked when the source is added. |
| `client_versions` | yes | The game versions this patch supports, as a list: `7.0.0` or `7.0.0, 7.1.0`. Each must match `X.Y` or `X.Y.Z`. An install whose version is not listed is refused. |
| `patch_type` | yes | `astrolabe-dll`, currently the only type. A patch of this type makes the client talk to `http://127.0.0.1:8088`. |
| `dispatch_default` | no | The server address that the launcher uses by default when it launches with this source. Forms: `HOST:PORT`, `http://HOST:PORT`, `https://HOST:PORT` or `[IPv6]:PORT`. A trailing `/` is allowed. The default is `127.0.0.1:8088`. |

`dispatch_default` sets where the game connects by default:

* If it is the client's own fixed target, `http://127.0.0.1:8088`, the game connects there
  directly. This is the right value when the server you describe runs locally.
* Any other address is reached through a local forwarder on `127.0.0.1:8088`.
* Users can always type another address.

For a hosted public server, set `dispatch_default = https://play.example.com:443`.

If you describe a local server, keep its HTTP port (`server.http.bindPort` in its
`config.json`) at **8088**. The launcher reads that port to find out where the server
listens, and 8088 is the address the patched client uses.

### `[server]` (optional)

This section describes how to fetch, build, start, and stop your server. It is also used
when `[patch:*]` takes files from `server:` or uses `{server}`.

| Key | Required | Value |
|---|---|---|
| `repo` | yes | Git URL of the server: `https://…`, `file://…` or an existing local directory. SSH and plain `http://` are refused. Git runs without credential prompts, so the repo must be readable anonymously. |
| `ref` | yes | Branch, tag or commit SHA. **Use a full commit SHA** so that builds can be reproduced. A branch is fetched again at every build, so users get whatever the branch holds that day. If a host does not serve a commit by its id, the launcher falls back to fetching every branch and tag. |
| `artifact` | without `run` | Path of the server jar after the build, relative to the server checkout, e.g. `LunaGC-7.0.jar`. The Java build fails if this file is missing. |
| `resources_repo` | no | Git URL of a separate resources repo. It is fetched into the server checkout *before* the build steps run. The same URL rules apply. |
| `resources_ref` | no, needs `resources_repo` | Ref of the resources repo. The default is its `HEAD`. Pin a SHA. |
| `resources_dir` | no, needs `resources_repo` | Where the resources go inside the server checkout. The default is `resources`. It must not already exist with content in your server repo. |
| `java` | no | The minimum Java major version, e.g. `21` or `25`. For a Java server with build commands, the launcher checks for a compatible JDK and offers to install one if needed. It also checks the version at startup. Ignored when `run` is set. |
| `build` | no | Build commands, one per line. They run in the server checkout. See *Build steps*. |
| `run` | no | Foreground shell commands to start the server. When omitted, the launcher runs the Java jar. The launcher ignores `artifact` and skips Java checks when `run` is set. |
| `stop` | no, needs `run` | Shell commands that ask the stack to shut down cleanly. The launcher terminates the run process tree if it is still running. Omitting `stop` goes straight to process termination. |
| `mongo_port` | no | Java servers default to `27017` and can fall back to the next free port up to `+19`. With `run`, managed MongoDB is opt-in and uses the specified port. The stack must configure its own connection to it. |
| `config_set` | no | Java only. Settings written into the server's `config.json` at every start. A nonempty value is rejected with `run`. |

`run` and `stop` run in the checkout using the host shell (`sh` on Linux and
`cmd.exe` on Windows). Enter one command per line and indent continuation lines. The
launcher joins the commands with `&&` and passes them to the shell without launcher
placeholder expansion. The last `run` command should stay in the foreground for the
lifetime of the stack. Commands get closed stdin. Background output goes to
`server.log`, and foreground output goes to the terminal. **Start** waits for the
supervisor to spawn the command. For game launches that start the server first, the
stack must also open the launcher's configured local dispatch address.

#### Rust / Cargo

```ini
[server]
repo = https://example.com/my-rust-server.git
ref = v1.0.0
build = cargo build --release --locked
run = cargo run --release --locked --bin my-server
```

Install the Rust toolchain and any native build dependencies before building. On
shutdown, the launcher terminates the foreground process tree. A stack can set
`stop` to call its own shutdown script if it needs extra cleanup.

#### Docker Compose

```ini
[server]
repo = https://example.com/my-compose-server.git
ref = v1.0.0
build = docker compose build
run = docker compose up
stop = docker compose down
```

Install Docker and the Compose plugin and ensure the launcher account can access
the Docker daemon. Publish the ports the client needs. Use named volumes or bind
mounts outside the checkout for data that must survive a rebuild.

Git LFS works. If your server or resources repo routes files through LFS in
`.gitattributes`, the launcher runs `git lfs pull` and fails if any pointer file is left.
Check the repo's LFS quota.

#### `config_set`

Each line has the form `json.path = <JSON value>`:

```ini
config_set =
    server.dispatch.regions = [{"Name": "os_usa", "Title": "My Server", "Ip": "127.0.0.1", "Port": 22101}]
    server.game.gameOptions.questing.enabled = true
    account.autoCreate = true
    language.language = "en_US"
```

* **Path:** dot-separated words (`[A-Za-z0-9_]`). A number selects a list element, e.g.
  `server.dispatch.regions.0.Name`.
* **Value:** must be valid JSON, so strings need double quotes (`"en_US"`). Booleans are
  `true` or `false`. Lists and objects are allowed.
* **When it is applied:**
  * At **every start** of a server that the launcher built. It is not applied at build
    time.
  * On the first start, the launcher first runs the jar once so that it writes its default
    `config.json`, and then applies your settings.
  * It is never applied to a server that the user added with *Add existing server*. That
    server's `config.json` is never rewritten.
* **How paths are resolved:**
  * Every key along the path except the last must already exist in the server's
    `config.json`.
  * List indices must already exist.
  * Only the last key can be created.
  * If a path fails, the start fails with `config_set <path>: <part> not found in
    …/config.json`.
  * Lists are often empty in a fresh `config.json`, as `regions` is. Set the whole list
    instead of `regions.0.…`.
* **Database connection:** the launcher also always sets
  `databaseInfo.server.connectionUri` and `databaseInfo.game.connectionUri` to the MongoDB
  it runs (`mongodb://127.0.0.1:<port>`). Don't set these yourself.
* **Backup:** before the first change, a single `config.json.bak` is written.
* **Updates:** the server uses the `config_set` of the patch source it was built from **as
  of the user's latest Update**. A new `config_set` line therefore reaches users with
  **Update** alone. No rebuild is needed for it. Two limits apply:
  * Removing a line does not revert its value in `config.json`. To change a value back,
    set it explicitly.
  * If a release removes *all* `config_set` lines, the copy taken at build time keeps
    being applied until the user rebuilds the server.

### `[patch:windows]` and `[patch:linux]`

| Key | Required | Value |
|---|---|---|
| `files` | yes | A list of `<prefix>:<src> -> <dest>` entries. `<dest>` is relative to the game folder. |
| `sha256` | no | Expected sha256 of each file, in the same order, separated by commas. Use `-` to skip an entry. If present, it must have exactly as many entries as `files`. |
| `build` | no | Commands that produce the files. They run in the patch repo checkout. |
| `tools` | no | A list of `<prefix>:<path>` files copied to `<source home>/tools/<path>`, keeping the relative path. They are used by the launch on Linux. |

**Source prefixes:**

* `repo:<path>`: a file in your patch repo, at the pinned commit.
* `server:<path>`: a file in the `[server]` repo at `ref`. This requires a `[server]`
  section. For the install, the launcher makes a temporary shallow checkout of the server
  repo, without resources and without a build. If a local server built from this source
  exists, it uses that one instead.
* `stage:<path>`: a file that your `build` wrote into `{stage}`. That directory is empty at
  the start and is deleted after the install.

**Rules for `<dest>`:**

* It must not be inside `.gipsl/`.
* It must not be a HoYo file (see the *Trust model*).
* If `<dest>` does not exist in the game, the patch *adds* the file. It is removed again
  when the user switches to another patch source or restores the stock files.

**Pinning:** pin every file that you commit to the repo with a sha256. If a file is built
from source and its output is not byte-for-byte reproducible, use `-` for it. The plan
then shows `[no sha256 pinned]`. On a mismatch the install stops with `sha256 mismatch for
repo:<path>: <got> != <expected> — refusing`.

**Linux launch tools.** The Linux launch needs two tools from your `[patch:linux]
tools`, and the launch fails if either is missing:

* `bin/secsrv.py`, the security-file stand-in:
  * The launcher starts it with its own Python, as `python -I tools/bin/secsrv.py`.
  * It gets the environment variables `SEC_PAYLOAD=<sec_payload>` and
    `SECSRV_PORT=443`.
  * It must serve TLS on `127.0.0.1:443`, using `tools/secfile/cert.pem` and
    `tools/secfile/key.pem`, and serve the payload from `tools/secfile/<sec_payload>`.
* `bin/hostredirect.c`, an `LD_PRELOAD` shim. The launcher compiles it with `gcc` to
  `tools/bin/hostredirect.so`.

Any other scripts (helpers, diagnostics) can also be listed. You cannot list a file under
`secfile/`.

### `[linux]`

This section is used only for a Linux install. Runners are shared between patch sources
that name the same runner archive (the same sha256). Each runner gets its own Wine prefix
in the launcher's data dir. Users can override the runner and prefix in Settings, or with
`--runner` and `--prefix`. If they already have a runner and prefix, the launcher offers
to use those instead of downloading.

| Key | Required | Value |
|---|---|---|
| `runner_url` | no | A `https://` URL of a **tar** archive (`.tar.xz`, `.tar.gz`, …) of a Wine/Proton runner. Without it, users must pick a runner in Settings. |
| `runner_sha256` | with `runner_url` | 64 hex digits |
| `runner_dir` | with `runner_url` | The folder inside the archive that contains `bin/wine`, e.g. `dwproton-11.0-17-x86_64/files`. |
| `mono_url` / `mono_sha256` | no / with the URL | Wine Mono **.msi**. It is installed into the prefix if missing. |
| `dxvk_url` / `dxvk_sha256` | no / with the URL | DXVK **tar** archive. Its `x64/` and `x32/` DLLs are copied in, and native DLL overrides are set. |
| `dxvk_dir` | no | The folder inside the DXVK archive that holds `x64/` and `x32/`, e.g. `dxvk-2.7.1`. |
| `sec_payload` | no | The file name of the security payload that the stand-in serves. The default is `OSRELWin7.1.0.bin`. |
| `secfile_fetch` | no | Commands, one per line. They run in `<source home>/tools` after the runtime is ready. Use them to create `secfile/cert.pem`, `secfile/key.pem` and the payload. |

* **Runner:** use a Proton-based runner that provides `system32/steam.exe` in the prefix.
  The launch goes through `steam.exe`, and the launcher only warns when it is missing.
* **Payload:** the security payload is a HoYo file. Never commit it, and never list it as a
  tool. If it is still missing after `secfile_fetch`, the install prints a note, and the
  launch fails with `missing in …/secfile: <payload>` until the user copies it there.
* **Certificate:** if your step doesn't create `cert.pem` and `key.pem`, the launcher
  makes a self-signed pair. This needs `openssl`, which the launcher installs on Linux
  together with `gcc`.

### `[client:X.Y.Z]` (schema 2)

These sections let you say exactly which game build your patch was made for. `X.Y.Z` must be
listed in `client_versions`. Each section needs at least one of these keys:

| Key | Value | Effect |
|---|---|---|
| `fingerprint` | A list of `<relpath>:md5:<32 hex>` | **Hard check.** Install and launch are refused if any listed file's md5 differs. If the file is one that your patch replaces, its verified stock copy is checked instead. |
| `content_hash` | A list of `sha256:<64 hex>` | **Soft check.** The launcher compares the game's content hash at install, launch and server build. If none of the listed hashes matches, the user gets a warning and can choose *Continue anyway* or *Cancel*. On the CLI this needs `--yes`. |

For a version with no `[client:X]` section, only the version is checked.

To get a content hash, run `gi-ps-launcher hash GAME_DIR`. Its output ends with a line
ready to paste:

```
for patcher.cfg:  [client:<version>]  content_hash = sha256:…
```

`hash --fast` computes the hash from `pkg_version` alone. That is exact for an unmodified
official install. Patched files count as their stock copies, so a patched install has the
same hash as the stock one. Launchers older than 3.2 reject the `content_hash` key in
`[client:X]`.

### Build steps and placeholders

Each line of `build` or `secfile_fetch` is one shell command:

* On Linux it runs with `sh`. On Windows it runs with `cmd.exe`.
* It inherits a non-interactive git environment.
* If a step exits non-zero, the job stops and shows the last 30 lines of output.

The commands can use these placeholders, and no others. Any other `{…}` is an error,
including shell `${VAR}`, so write such logic in a script.

| Placeholder | In `[patch:*] build` and `[linux] secfile_fetch` | In `[server] build` |
|---|---|---|
| `{repo}` | The patch repo checkout. This is the working directory of `[patch:*] build`. | The patch repo checkout. Use it to run your scripts and apply your patch files. |
| `{server}` | A checkout of the `[server]` repo for `server:` files: a temporary shallow one, or the linked built server | The server checkout. This is the working directory. |
| `{stage}` | An empty scratch dir. It is deleted after the install. | An empty scratch dir. It is deleted after the build. |
| `{game}` | The game folder. Treat it as read-only. | The empty string. Don't use it. |
| `{install}` | The patch source's home dir | The server's home dir |
| `{tools}` | `<source home>/tools`. This is the working directory of `secfile_fetch`. | The patch source's `tools` dir |
| `{python}` | The launcher's own Python | The same |

* **Quoting:**
  * On Linux, placeholder values are quoted with `shlex`. On Windows they are put in double
    quotes.
  * On Windows, a path that contains `% ^ & | < > "` is refused.
  * Don't add quotes around placeholders yourself.
* **`{python}`:** it runs a **stdlib-only** script with the launcher's interpreter. In the
  `.exe` and AppImage builds that is the launcher itself, so users need no system Python. A
  step that *starts with* `python3`, `python` or `py` is rewritten to `{python}`. That
  rewrite doesn't happen anywhere else in the line. Prefer `{python} {repo}/bin/tool.py`.
* **gradle:** `gradlew` and `gradle` get `--no-daemon --console=plain` added. On Windows,
  `./gradlew` runs `gradlew.bat`.
* **Dependencies:**
  * Git is always required.
  * A step that starts with `curl` makes the launcher ensure `curl` is installed.
  * A Linux install ensures `gcc` and `openssl`.
  * A server build with `java` ensures a JDK.
* **One list for every OS:** `[server] build` has no separate Windows and Linux versions,
  so the same lines run under `sh` and under `cmd.exe`. Keep them to plain commands that
  work in both. `git …`, `a || b`, `./gradlew …` and `{python} script args` all do. Put
  anything else into a `{python}` script.

**Make every step idempotent.** A step must succeed when it runs again on a tree where it
has already run, and must do the same thing. Make it detect "already done" and skip. For
example, to apply a git patch only once:

```
git apply -q -R --check {repo}/server-patches/0001-fixes.patch || git apply {repo}/server-patches/0001-fixes.patch
```

The checkouts are fresh on every run:

* Install and Update reset the patch repo to the pinned commit and run `git clean -fdx`.
* Every server build deletes the old server checkout and fetches `ref` again.

So steps never inherit an old build's output. Idempotent steps still protect users who
re-run a step by hand, or whose build was interrupted part way.

### What Install, Update and Build do

1. **Add** reads only `patcher.cfg` at the ref, using a blob-less shallow fetch. It
   validates the file, checks that `game` and `region` are supported, and records the
   commit. If the user names a game version, compatibility is checked too.
2. **Install** works in these steps:
   1. It clones the repo, checks out the pinned commit and runs `git clean -fdx`.
   2. It validates the cfg again.
   3. It checks compatibility: the version is listed and the fingerprints match.
   4. It checks the content hash, which only warns.
   5. It shows the plan and asks the user to confirm it.
   6. It runs `[patch:<os>] build`.
   7. It checks each file's sha256 and copies the files to `<source home>/patch/<os>/`.
   8. It copies the tools.
   9. On Linux, it also prepares the runner and prefix, runs `secfile_fetch` and creates
      the certificate.

   Install **never builds or starts a server.**
3. **Update** fetches the newest commit of the source's ref and then runs Install. It also
   refreshes the stored copy of the `[server]` section, including `config_set`.
4. **Build local server** (`server build --from SOURCE`) is available once the source is
   installed:
   1. It fetches `[server] repo@ref` into a fresh checkout, and then the resources.
   2. It runs `[server] build`.
   3. For Java servers, it checks that `artifact` exists. For stacks using `run`, it
      records the commands after a successful build.
   4. A rebuild replaces the checkout. For Java servers, the launcher's build copies
      `config.json` aside and restores it. Launcher-managed MongoDB data lives in
      the server's home outside the checkout.

   An *existing* server, one added by path, is never rebuilt.

The two paths for users are:

* Normal update: **Update**, then (if they host) **Stop**, **Build local server** and
  **Start**.
* Only `config_set` changed: **Update**, then restart the server.

### Minimal example (schema 1, Windows only, client patch only)

```ini
[patcher]
schema = 1
name = Example Server
game = GenshinImpact
region = global
client_versions = 7.0.0
patch_type = astrolabe-dll
dispatch_default = https://play.example.com:443

[patch:windows]
files = repo:patch/windows/Astrolabe.dll -> GenshinImpact_Data/Plugins/Astrolabe.dll
sha256 = e34d634385642a1d1a66fd24d46e16a151937214bb422c99cd27e18792d604e7
```

### Annotated full example

This example is based on the public
[ProLinux-Toolkit](https://github.com/Oroborius/ProLinux-Toolkit) patch
source, with `schema = 2` and a `[client:7.0.0]` section added. Replace the URLs, hashes and
paths with your own.

```ini
# Unknown keys/sections are errors. ';' after whitespace starts an inline comment.

[patcher]
schema = 2                          ; 2 because of [client:7.0.0] below
name = Example LunaGC
game = GenshinImpact
region = global
client_versions = 7.0.0
patch_type = astrolabe-dll
dispatch_default = 127.0.0.1:8088   ; the local server described below

[server]
# Server and resources pinned to full commit SHAs: every user builds the same thing.
repo = https://git.example.com/example/LunaGC-Renewed
ref = 136c3f1deb3c02cd7a7fcdcfe4c663189f5baa45
resources_repo = https://git.example.com/example/LunaGCR-Resources
resources_ref = a64cf90adbcbb4fec3ad1c00d94bfb455511e080
resources_dir = resources
java = 25
# Runs in the server checkout (resources already in resources/). Each step is idempotent:
#  1. apply our server fixes unless already applied
#  2. and 3. stdlib-only resource fix-up scripts from this repo (a leading python3 = {python})
#  4. build the jar
build = git apply -q -R --check {repo}/server-patches/0001-fixes.patch || git apply {repo}/server-patches/0001-fixes.patch
        python3 {repo}/bin/remove-openstates.py resources/ExcelBinOutput/OpenStateConfigData.json 6101
        python3 {repo}/bin/fix-resources.py resources
        ./gradlew jar -PskipHandbook=1
artifact = LunaGC-7.0.jar
mongo_port = 27017
# Applied to config.json at every start of a launcher-built server. The whole region list is
# set because a fresh config.json has an empty one.
config_set =
    server.dispatch.regions = [{"Name": "os_usa", "Title": "LunaGC", "Ip": "127.0.0.1", "Port": 22101}]
    server.game.gameOptions.questing.enabled = true
    server.http.encryption.useEncryption = false
    server.http.encryption.useInRouting = false
    account.autoCreate = true
    language.language = "en_US"

[patch:windows]
# Client patch DLL, committed to this repo and pinned by sha256
files = repo:patch/windows/Astrolabe.dll -> GenshinImpact_Data/Plugins/Astrolabe.dll
sha256 = e34d634385642a1d1a66fd24d46e16a151937214bb422c99cd27e18792d604e7

[patch:linux]
# A Wine-compatible build of the same DLL, also committed and pinned
files = repo:patch/linux/Astrolabe.wine.dll -> GenshinImpact_Data/Plugins/Astrolabe.dll
sha256 = 105a72412fc9aa6c95ec60e86290a229e35323663d4b56eb4f7b3803e3f23449
# copied to <source home>/tools/<same path>; bin/secsrv.py and bin/hostredirect.c are required
tools = repo:bin/secsrv.py, repo:bin/hostredirect.c,
        repo:bin/fetch-security-file.sh

[linux]
runner_url = https://github.com/dawn-winery/dwproton-mirror/releases/download/dwproton-11.0-17/dwproton-11.0-17-x86_64.tar.xz
runner_sha256 = dd8af140eacca2bb78ac3cdd641649091dbf65c30c24ede36cef8e875fbb0dd8
runner_dir = dwproton-11.0-17-x86_64/files
mono_url = https://github.com/wine-mono/wine-mono/releases/download/wine-mono-11.3.0/wine-mono-11.3.0-x86.msi
mono_sha256 = df2dfc1665c2511882e7cabd56eafd0c0a3d94e5a7e86f969277f6c189d418d3
dxvk_url = https://github.com/doitsujin/dxvk/releases/download/v2.7.1/dxvk-2.7.1.tar.gz
dxvk_sha256 = d85ce7c79f57ecd765aaa1b9e7007cb875e6fde9f6d331df799bce73d513ce87
dxvk_dir = dxvk-2.7.1
sec_payload = OSRELWin7.1.0.bin
# Runs in <source home>/tools; skips when the payload is already there. The payload is a HoYo
# file and is never part of this repo.
secfile_fetch = [ -s secfile/OSRELWin7.1.0.bin ] || bash bin/fetch-security-file.sh

[client:7.0.0]
# Soft check: a warning (Continue/Cancel) when the user's game hashes differently.
# Get the value with:  gi-ps-launcher hash GAME_DIR
content_hash = sha256:0000000000000000000000000000000000000000000000000000000000000000
```

---

## 3. Pairing server and client patches, and releasing updates

* **Keep the server and the client patch in one patch source.** The client patch only
  works with the server protocol it was made for, so pin both in the same `patcher.cfg`:
  * `[server] ref` (and `resources_ref`) as full SHAs;
  * the client DLL committed in your repo, with a `sha256`.
* **List exactly the client builds you tested** in `client_versions`. With `schema = 2`,
  add a `content_hash` for each version, so that users with a different build are warned.
  Use a `fingerprint` only for files that must match exactly, because it blocks the
  install.
* **Ship patch files with a sha256.** Every committed binary gets a pin. If a file is built
  by the install, check that the build produces the same bytes, then pin it. If it can't,
  use `-` for that entry.
* **Release on the branch your users follow.** Most users add your repo without `--ref`,
  which follows the remote `HEAD`, or with a branch name. Update moves them to the newest
  commit of that ref. A release is therefore:
  1. Change the pins: bump `[server] ref` and `resources_ref`, replace the DLL and its
     `sha256`, edit `config_set`, and so on.
  2. Validate locally (see §5).
  3. Commit and push to the default branch, or to the branch you publish.
  4. Tell users to press **Update** and then, if they host, **Build local server**. If
     only `config_set` changed, Update and a server restart are enough.
* **Don't rewrite history on the published branch.** Each user's record pins a commit. A
  user who added the source before a force-push and installs it later gets a fresh clone
  that no longer contains that commit, so Install fails with `git checkout … failed`. Update
  still works, because it moves to the new tip first. Add commits instead of rewriting.
* **Tags** are useful for users who want to stay on a release (`--ref v1.2`). Those users
  never move forward automatically.
* **New game version:** add it to `client_versions` and add a `[client:X.Y.Z]` section.
  Keep the old version listed only if the same patch and server still work with it. There
  is a single `[patch:*]` file set per OS, not one per version.
* **Never commit HoYo files** (see the *Trust model*). The parser refuses them as patch
  files and tools. Fetch the security payload on the user's machine with `secfile_fetch`.

---

## 4. Mirrors

A mirror holds an **unpatched** game. The launcher applies the patch separately, at launch.

Mirrors are **self-hosted**. You make your own with the packer (`pack`, below) and upload it
yourself to your own server. This project does **not** provide any official game-file mirror.

### Layout

```
<root>/                                       e.g. https://example.com/genshin/
├── gameassets-index.cfg                      optional, recommended
└── 7.0.0/                                    one folder per version, named exactly X.Y.Z
    ├── gameassets.cfg
    ├── game/
    │   ├── INDEX
    │   ├── Genshin-7.0.0-game.c001.7z
    │   └── …
    ├── audio-English/                        one set per voice-over:
    │   ├── INDEX                             audio-English, audio-Chinese,
    │   └── Genshin-7.0.0-audio-English.c001.7z   audio-Japanese, audio-Korean
    ├── SHA256SUMS                            informational (written by pack)
    ├── CONTENT.txt                           informational (hashes, differing paths)
    └── PACKING.txt                           informational (hosting notes)
```

Users can add either the **root** URL or a **version folder** URL.

* **Root URL.** The launcher looks for files in this order:
  1. `gameassets-index.cfg`, which lists the versions.
  2. If there is no index, `gameassets.cfg`, in case the URL is really a version folder.
  3. If neither exists, the root's **directory listing**, from which `X.Y.Z/` sub-folders
     that hold a valid `gameassets.cfg` are taken.
* **Directory-listing discovery** only follows relative links in double quotes, such as
  `href="7.0.0/"`, `href="7.0.0"` or `href="./7.0.0/"`. The folder name must equal the cfg's `version`.
* **The index is recommended.** It saves a request per version and is what `pack` writes.

### Making a mirror with `pack`

`pack` needs `7z` (p7zip / 7-Zip). It only reads the game folder, never changes it.

```
gi-ps-launcher pack GAME_DIR OUT_ROOT [-v X.Y.Z] [--level 0-9] [--chunk 2G] [--languages English,Japanese] [--min-free 5G]
```

* **Output:** `OUT_ROOT/<version>/`, as in the layout above, plus a fresh
  `OUT_ROOT/gameassets-index.cfg`. The version is detected from the game, or you give it
  with `-v`.
* **Defaults:** chunks are 2 GiB and the 7z level is 9. `--level 0` stores without
  compression.
* **Voice-overs:** all installed voice-overs are packed unless you pass `--languages`.
* **What is packed:** the same rule as for the content hash. Launcher state (`.gipsl/`),
  `config.ini`, `Persistent/`, caches, logs, crash dumps and backups are **never** packed.
* **Patched games:**
  * A file that the launcher patched is packed as its verified stock copy, so a patched
    install still produces an unpatched mirror.
  * A patched `Astrolabe.dll` without a verified stock copy is refused. Restore the stock
    files first with `gi-ps-launcher patch --restore GAME_DIR`.
* **Folders:** `OUT_ROOT` must not be inside the game folder, and the game folder must not
  be inside it.
* **Resuming:** run the same command again. Finished chunks are skipped.
* **Version folder as output:** if the last component of `OUT_ROOT` is itself a version,
  as in `pack GAME_DIR /srv/mirror/genshin/7.0.0`, that folder is used as the version
  folder and the parent's index is rewritten.

The other mirror commands:

```
gi-ps-launcher pack --cfg-only OUT_DIR [-v X.Y.Z]   # rewrite OUT_DIR/gameassets.cfg (+ parent index)
gi-ps-launcher index ROOT                          # rewrite ROOT/gameassets-index.cfg
gi-ps-launcher repack OUT_DIR [--level 9]           # recompress a chunked version folder in place
gi-ps-launcher hash GAME_DIR [--fast] [--json]      # content hash of an install
```

* **`--cfg-only`** describes an already packed folder from its `INDEX` files (or its
  multi-volume files), using file sizes only.
  * It keeps any content hash already in the old `gameassets.cfg`.
  * It takes `pkg_version_md5` from the old cfg or from the chunk that holds `pkg_version`.
  * It **asserts `unpatched = true`** without looking inside the chunks.
  * It always writes **schema 3**, also for a folder whose old cfg was schema 1 or 2.
    Launchers before 3.2 refuse schema 3, and no option writes an older schema.
  * Run it after you change chunks by hand.
* **`index`** reads every `ROOT/X.Y.Z/gameassets.cfg`. It leaves out invalid ones, and ones
  whose folder name differs from their `version`, with a warning.
* **Write cfgs with these commands instead of by hand.** `gameassets.cfg` accepts only
  `=` between key and value (`key: value` is a parse error). The tools also keep sizes,
  counts and hashes consistent.

### `gameassets.cfg` reference

```ini
[gameassets]
schema = 3
game = GenshinImpact
region = global
version = 7.0.0
layout = chunked-7z
unpatched = true
languages = English
sets = game, audio-English
total_size = 95470902823
created = 2026-11-18T05:24:02Z
packer = gi-ps-launcher 3.10.0
pkg_version_md5 = <32 hex>
content_hash = sha256:<64 hex>
content_files = <number>
modified = false
audio_hash:English = sha256:<64 hex>

[set:game]
index = game/INDEX
chunks = 40
size = 77888411859

[set:audio-English]
index = audio-English/INDEX
chunks = 9
size = 17582490964
```

| Key | Schema | Required | Rule |
|---|---|---|---|
| `schema` | 1+ | yes | `1`, `2` or `3`. `pack` writes `3`. Launchers before 3.2 refuse schema 3. |
| `game` | 1+ | yes | `GenshinImpact` |
| `region` | 1+ | yes | `global`. `cn` is not supported yet. |
| `version` | 1+ | yes | `X.Y` or `X.Y.Z`. It must equal the folder name. |
| `layout` | 1+ | yes | `chunked-7z` (recommended) or `multivolume-7z` |
| `unpatched` | 1+ | yes | Must be `true` |
| `languages` | 1+ | no | Voice-overs from `English`, `Chinese`, `Japanese` and `Korean`. They must match the `audio-*` sets exactly. |
| `sets` | 1+ | yes | Must include `game`, plus one `audio-<Language>` set per entry in `languages`. Duplicates are not allowed. |
| `total_size` | 1+ | no | If present, it must equal the sum of the set sizes. |
| `created`, `packer` | 1+ | no | Informational |
| `pkg_version_md5` | 2+ | no | md5 of the packed `pkg_version`. A download is refused if it differs. |
| `content_hash`, `content_files`, `modified` | 3 | no | `content_files` and `modified` need `content_hash`. `modified` is `true` or `false`. |
| `audio_hash:<Language>` | 3 | no | Only for listed languages |

A key that belongs to a higher schema than the file declares counts as unknown.

Each set listed in `sets` needs a `[set:<name>]` section, and no other sections are allowed:

* **`chunked-7z`:** `index = <set>/INDEX`, `chunks` (at least 1) and `size` (in bytes), all
  required. The `INDEX` must list exactly `chunks` lines, and their sizes must add up to
  `size`.
* **`multivolume-7z`:** `chunks` and `size`. The volumes are named
  `<set>/Genshin-<ver>-<set>.7z.001`, `.002`, and so on. They have no per-file sha256, and
  all volumes must be on the user's disk at once.

### `INDEX` (chunked sets)

There is one line per chunk, in extraction order. Blank lines and `#` lines are ignored.

```
Genshin-7.0.0-game.c001.7z 1400901038 eb05b313ba735e39a79eaa7460078f14550789a2bd5952f23bc0f944ea67d85b
<file name> <size in bytes> <sha256>
```

* **File names** must match `[A-Za-z0-9_.-]+\.c<digits>\.7z`. They are fetched from
  `<version>/<set>/<name>`.
* **Checks:** each chunk is checked for size and sha256 before it is extracted.
* **Archive contents:** each archive holds paths relative to the game root, for example
  `GenshinImpact.exe` and `GenshinImpact_Data/…`. One top-level folder that holds the game
  is also accepted. Absolute paths, `..` components and links are refused.

### Content hash and "modified" mirrors

For each install, the content hash is computed as

```
"sha256:" + sha256( sorted lines "<path>\t<size>\t<md5>\n" )
```

over the game files. Voice-overs get their own `audio_hash:<Language>`. Videos and
launcher, runtime and backup files are left out.

After a download, the launcher checks the result:

* **Official files** (`modified = false`, or no content hash): the files are checked
  against `pkg_version`. With a content hash, the launcher also requires that the download
  contains no files beyond `pkg_version` and that the hash matches.
* **`modified = true`:** the launcher does a full content-hash scan instead of the
  `pkg_version` check. A mirror with files that differ from `pkg_version` **must** be
  schema 3 with a `content_hash`. Otherwise the default verification fails for its users.
  `pack` handles this automatically.

### `gameassets-index.cfg` reference

```ini
[index]
schema = 1
game = GenshinImpact
region = global

[version:7.0.0]
path = 7.0.0/
languages = English
total_size = 95470902823
```

| Key | Rule |
|---|---|
| `[index] schema` | `1`, or `2` when a version has `content_hash`/`modified`. `pack` and `index` write `1` unless a version has a hash, so older launchers can still read the file. |
| `[index] game` / `region` | `GenshinImpact` / `global` (both required) |
| `[version:X.Y.Z] path` | Required. Must be exactly `X.Y.Z/`. No other path is ever followed. |
| `languages`, `total_size` | Optional. They are shown in the version list. |
| `content_hash`, `modified` | Schema 2 only, optional |

### Hosting requirements

* **Static files** over HTTPS. Any web server or object store with public read access
  works, and no server-side code is needed.
  * Plain `http://` mirrors are accepted, but use HTTPS.
  * Upload the root folder as it is, and keep every file and folder name.
* **Missing files must return a real `404`.** The launcher probes for
  `gameassets-index.cfg` and `gameassets.cfg`. It treats a 404 as "not here" and any other
  HTTP error as fatal. A catch-all page served with `200` fails as `not a valid INI file`.
* **Range requests are optional.** They are only used to resume an interrupted chunk
  download. Without them, the chunk starts over.
* **Directory listing is optional.** It is only needed when there is no
  `gameassets-index.cfg`.
* **Don't block the launcher's User-Agent**, which is `gi-ps-launcher/<version>
  (+https://github.com/Oroborius/GI-PS-Launcher)`.
* **Size limits:** cfg and `INDEX` files must be smaller than 16 MiB.
* **Unfinished work:** never publish a `.plan`, `.lock` or `.repack` folder. They come from
  an unfinished `pack` or `repack` and contain local paths.

Example of a self-hosted mirror: `https://mirror.example.com/genshin/` (a placeholder). Its
root has `gameassets-index.cfg`, and `7.0.0/` has `gameassets.cfg` (schema 1) and chunked sets.

### SSH mirrors

The launcher can also read a mirror over SSH. This suits private mirrors.

* **URL forms:**
  * `ssh://[user@]host[:port]/path`
  * `sftp://…`
  * scp-style `[user@]host:path`, where `host` may be an alias from `~/.ssh/config`
  * `ssh://host/~/path` for a path relative to the home directory
* **Reading files:** small files are read with `cat` through the remote shell. Discovery
  without an index uses `ls -1`.
* **Fetching chunks:** chunks are fetched with `rsync -aP --partial`, so **rsync is needed
  on both ends**.
* **Authentication** must work without a password prompt: use keys, an agent or
  `~/.ssh/config`.

---

## 5. Validation and local testing

### Checklist: patch source

- [ ] `patcher.cfg` is at the repo root and **committed**. The launcher reads it through git,
      so uncommitted edits are not seen.
- [ ] `schema`, `name`, `game = GenshinImpact`, `region = global`, `client_versions` and
      `patch_type = astrolabe-dll` are set.
- [ ] The section and key names are only the ones in this guide.
- [ ] Every `[patch:*] files` entry is `repo:`, `server:` or `stage:` → a relative game path.
- [ ] Each `sha256` list has one entry per file, separated by commas.
- [ ] `[server] ref` and `resources_ref` are full commit SHAs. The repos are public `https://`.
- [ ] `artifact` is the jar path your build produces.
- [ ] Each `config_set` value is JSON, and each path exists in the server's default
      `config.json`.
- [ ] Build steps are idempotent, use only the seven placeholders and avoid ` ;`. Shared
      `[server] build` lines work in both `sh` and `cmd.exe`.
- [ ] `[patch:linux] tools` contains `bin/secsrv.py` and `bin/hostredirect.c`.
- [ ] Each `[linux]` URL is `https://` with a sha256, and the runner and DXVK archives are
      tar files. `runner_dir` contains `bin/wine`.
- [ ] No HoYo binaries or security payload are in the repo.
- [ ] If you use `[client:X.Y.Z]`, `schema = 2` is set and the version is in
      `client_versions`.

### Checklist: mirror

- [ ] The tree was made by `pack`, or the cfgs were rewritten by `pack --cfg-only` and `index`.
- [ ] Folder names equal `version`, and `path = X.Y.Z/` in the index.
- [ ] `unpatched = true`, and the game really is stock.
- [ ] `languages` match the `audio-*` sets.
- [ ] `INDEX` line counts and sizes match `chunks` and `size`.
- [ ] Missing files return 404 rather than an HTML page with 200.
- [ ] No `.plan`, `.lock` or `.repack` folder is uploaded.

### Test with a throwaway launcher profile

Point the launcher at empty settings and data dirs, so tests don't touch your real setup:

```sh
export GIPSL_CONFIG_DIR="$(mktemp -d)" GIPSL_DATA_DIR="$(mktemp -d)"
```

**Patch source: check the cfg only.** This step doesn't clone, build or download anything:

```sh
cd my-patch-repo && git commit -am "release"          # add reads the committed HEAD
gi-ps-launcher patch-source add "$PWD"                # a local dir or file:// URL works
gi-ps-launcher patch-source add https://git.example.com/me/my-patch --ref my-branch   # after pushing
gi-ps-launcher patch-source list
```

`add` runs every check in §2 and prints `added patch source '<id>': <name> (versions …,
commit …)`, or the exact error. To check the file without git, run the parser from a
launcher source checkout:

```sh
python3 -I -c 'import sys; sys.path.insert(0, "."); from gipsl.cfg import load_patch_cfg; \
c = load_patch_cfg(sys.argv[1]); print(c["name"], c["client_versions"], sorted(c["platforms"]))' /path/to/patcher.cfg
```

The parser alone does not check that `game` and `region` have supported values. `add` does.

**Patch source: full run.** You need an installed game of a listed version. Add it with
`gi-ps-launcher library add-existing GAME_DIR` if needed. Then:

```sh
gi-ps-launcher patch-source install <id> -v 7.0.0     # shows the plan, runs your build, checks sha256
gi-ps-launcher server build --from <id> -v 7.0.0      # optional: builds your [server]
gi-ps-launcher server list                            # the built server's id
gi-ps-launcher server start <server-id>               # applies config_set, starts MongoDB + the jar
```

On Linux, `--runner DIR --prefix DIR` reuses an existing runtime instead of downloading the
cfg's runner. Install never modifies the game folder.

**Mirror: serve the output locally and add it.** This downloads no chunks:

```sh
python3 -m http.server 8000 --bind 127.0.0.1 --directory OUT_ROOT &
gi-ps-launcher mirror add http://127.0.0.1:8000/       # validates gameassets-index.cfg (or each discovered gameassets.cfg)
gi-ps-launcher versions --mirrors-only
gi-ps-launcher download --url http://127.0.0.1:8000/ -v 7.0.0 -a all </dev/null
```

The `download` command, run without `--yes` and without a terminal, does the following:

1. It reads and validates `gameassets.cfg`.
2. It reads every `INDEX` and cross-checks it against the cfg. With `-a all`, this covers
   every voice-over set. The default is `-a English`, which fails with `voice-over(s) not
   on the mirror` on a mirror without English.
3. It prints the size, and then stops before it fetches any chunk. It stops either at the
   confirmation with `download cancelled — stdin is not a terminal`, or earlier with `not
   enough free space` when the disk is smaller than the mirror. Either message means the
   cfg and INDEX checks passed.

It needs `7z` installed. Run the same check against your public URL after uploading. For a
full test, run the download with `--yes` into a scratch directory. The launcher then also
verifies `pkg_version` and the content hash.

### Common errors

| Message (abridged) | Cause |
|---|---|
| `patcher.cfg: [patcher] has unknown key(s): foo` | The key is misspelled, or only newer launchers know it. |
| `patcher.cfg: unknown section [extra]` | Only the sections in §2 are allowed. |
| `unknown section [client:7.0.0] ([client:X] sections need schema = 2)` | Set `schema = 2`. |
| `patcher.cfg: missing [patcher] section` | The section is missing, or written in another case. Section names are case-sensitive. |
| `[client:7.1.0] names a version not in client_versions` | Add the version to `client_versions`. |
| `[client:7.0.0] needs a fingerprint and/or a content_hash` | The section is empty. |
| `patcher.cfg uses schema 3; this launcher only understands schema 2 — update the launcher` | The schema is newer than the launcher supports. |
| `[patcher] schema must be an integer, got ''` | `schema` is missing. |
| `[patcher] is missing: name` | A required key is empty or missing. |
| `not a valid INI file: … option 'name' in section 'patcher' already exists` | A key is duplicated. |
| `patch_type 'foo' not supported (known: astrolabe-dll)` | Unsupported `patch_type`. |
| `unknown placeholder {HOME} in 'echo ${HOME}' (allowed: {repo}, …)` | A brace that is not one of the seven placeholders. Move the logic into a script. |
| `source 'https://…' must start with repo:, server: or stage:` | Patch files are never downloaded from URLs. |
| `files entry 'repo:a.dll' must be '<prefix>:<src> -> <dest>'` | `-> <dest>` is missing. |
| `path '../a.dll' must be relative and stay inside its directory` | An absolute path, `..`, `\` or a drive letter. |
| `refusing HoYo file 'x/UnityPlayer.dll' -> 'UnityPlayer.dll'` | The entry is a HoYo file, which a patch repo may never ship. |
| `destination '.gipsl/a.dll' is inside the launcher's state dir` | The `<dest>` is under `.gipsl/`. |
| `sha256 has 1 entries for 2 files (use '-' to skip one)` | The `sha256` list doesn't match `files`. Separate entries with commas. |
| `server:/{server} used but there is no [server] section` | Add a `[server]` section, or use `repo:`. |
| `[server] repo: only https://, file:// or a local path are allowed` | An SSH or plain-http git URL. |
| `[server] is missing: artifact` | Set `artifact` for Java startup, or supply a foreground `run` command. |
| `config_set: value for account.autoCreate is not JSON: 'yes'` | Use `true`, or a string in quotes: `"…"`. |
| `resources_ref/resources_dir need resources_repo` | Set `resources_repo` too. |
| `runner_url needs a valid runner_sha256 (downloads are always verified)` | A sha256 is missing or malformed. |
| `download URL must be https://` | A `[linux]` URL is plain http to a non-local host. |
| `runner_dir (the folder inside the archive that holds bin/wine) is required` | `runner_dir` is missing. |
| `dispatch_default: expected HOST:PORT (or [IPv6]:PORT), got 'example.com'` | The port is missing. |
| `fingerprint must be '<relpath>:md5:<32 hex>'` | Only md5 fingerprints are supported. |
| `… is not compatible with the 7.0.0 install …: fingerprint mismatch` | The user's game is a different build. This is the hard check. |
| `sha256 mismatch for repo:…: … — refusing` | The committed or built file differs from the pinned sha256. |
| `config_set server.x.y: x not found in …/config.json` | That path doesn't exist in the server's default config. |
| `gameassets.cfg: not a valid INI file … 'schema: 1'` | Use `=`, not `:`. |
| `gameassets.cfg: not a valid INI file: File contains no section headers` | The host served an HTML page instead of a 404 or the file. |
| `unpatched = 'false' — only unpatched mirrors are accepted` | Mirrors must be stock. |
| `languages (English, Japanese) do not match the audio sets (audio-English)` | `languages` and `sets` disagree. |
| `total_size 1 != sum of set sizes` | Run `pack --cfg-only` again. |
| `[set:game] index must be game/INDEX` | The `index` must be `<set>/INDEX`. |
| `unexpected section [set:audio-english]` | Section names are case-sensitive. Use `audio-English`. |
| `gameassets.cfg uses schema 4; this launcher only understands schema 3` | The file is newer than the user's launcher. |
| `[version:7.0.0] path must be 7.0.0/` | The index `path` must equal the version plus `/`. |
| `bad INDEX line 1 in set 'game': …` | A name, size or sha256 in INDEX is malformed. |
| `game/INDEX disagrees with gameassets.cfg (chunks/size)` | Run `pack --cfg-only` again after changing chunks. |
| `… has neither gameassets-index.cfg (mirror root) nor gameassets.cfg (version folder), and no version folders … were found` | The URL is wrong, the host doesn't return 404 for missing files, or there is no index and no listing. |
| `content hash mismatch after the download` | The chunks don't match the cfg's hash. Pack the mirror again, or upload it again. |
