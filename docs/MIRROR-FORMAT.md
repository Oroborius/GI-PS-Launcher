# Mirror pack format (`gameassets-index.cfg` + `gameassets.cfg`)

How a game mirror is laid out and what each config file means. A mirror holds **unpatched**
game builds split into `.7z` chunks; the launcher downloads a version, verifies it, concatenates
the chunks and extracts a clean install. The client patch is applied separately at launch — a
mirror never contains patched files (`unpatched = true` is enforced).

The launcher reads these files in `gipsl/sources/mirror.py`; both configs are parsed and validated
by `parse_asset_cfg` / the index reader in `gipsl/cfg.py` (they come from an untrusted host, so
every field is checked). Config files are INI with `key = value`.

## Layout

```
<mirror root>/                         # e.g. a static-file host serving the folders below
├── gameassets-index.cfg               # MAIN-FOLDER config: lists the versions in this mirror
└── 7.0.0/                             # one folder per version (path from the index)
    ├── gameassets.cfg                 # VERSION config: sets, chunk counts, sizes, metadata
    ├── SHA256SUMS                      # sha256 of every chunk (git-style: "<hash>  <set>/<chunk>")
    ├── game/
    │   ├── INDEX                       # per-chunk manifest for the "game" set
    │   ├── Genshin-7.0.0-game.c001.7z  # chunks, 1-based, zero-padded (.c001 … .c040)
    │   └── … .c040.7z
    └── audio-English/
        ├── INDEX
        └── Genshin-7.0.0-audio-English.c001.7z … .c009.7z
```

A **root** is recognised by `gameassets-index.cfg`; a URL that points straight at a **version
folder** (one holding `gameassets.cfg`) also works without an index. The mirror serves plain files
over HTTP — no special server logic.

## Main-folder config — `gameassets-index.cfg`

Lists what versions the mirror offers. One `[version:X.Y.Z]` section per build.

```ini
[index]
schema  = 1
game    = GenshinImpact
region  = global

[version:7.0.0]
path       = 7.0.0/
languages  = English
total_size = 95470902823
```

| Field | Meaning |
|---|---|
| `[index] schema` | index format version (currently `1`). |
| `[index] game` | must be `GenshinImpact`. |
| `[index] region` | `global` (only global PC builds are supported; `cn` is rejected). |
| `[version:X.Y.Z] path` | folder (relative to the root) holding that version's `gameassets.cfg`. |
| `[version:X.Y.Z] languages` | audio packs available for this version (comma-separated). |
| `[version:X.Y.Z] total_size` | uncompressed install size in bytes (used for the pre-download free-space check). |

The launcher reads this to populate the Download dropdown. Without an index it falls back to
probing `X.Y.Z/gameassets.cfg` under the root.

## Version config — `gameassets.cfg`

Describes one build: which **sets** it has (always `game`, plus one `audio-<Lang>` per language),
how many chunks each set is, and the total sizes.

```ini
[gameassets]
schema     = 1
game       = GenshinImpact
region     = global
version    = 7.0.0
layout     = chunked-7z
unpatched  = true
languages  = English
sets       = game, audio-English
total_size = 95470902823
created    = 2026-11-18T05:24:02Z
packer     = genshin-patcher 2.1

[set:game]
index  = game/INDEX
chunks = 40
size   = 77888411859

[set:audio-English]
index  = audio-English/INDEX
chunks = 9
size   = 17582490964
```

| Field | Meaning |
|---|---|
| `schema` | `1` base. `2` adds `pkg_version_md5`; `3` adds `content_hash`, `content_files`, `modified`, `audio_hash:<lang>`. The launcher reads all three. The deployed 7.0.0 mirror is **schema 1**. |
| `layout` | `chunked-7z`: each set is numbered `.cNNN.7z` parts that concatenate into one 7z archive, extracted to rebuild the install. |
| `unpatched` | must be `true`. Mirrors only host clean game files; patching happens at launch. |
| `sets` | the sets present. Must include `game`; each `audio-<Lang>` must match a `languages` entry. |
| `[set:NAME] index` | path to that set's `INDEX` (must be `NAME/INDEX`). |
| `[set:NAME] chunks` | number of `.cNNN.7z` parts (≥ 1). |
| `[set:NAME] size` | compressed total of that set's chunks, in bytes. |
| `pkg_version_md5` *(schema ≥ 2)* | md5 of the build's `pkg_version` manifest, for a post-extract file check. Absent here. |
| `content_hash` *(schema ≥ 3)* | launcher content-hash of the install, for cross-checking against a patch source. Absent here. |

## Per-set `INDEX`

One line per chunk, in order: `<chunk filename> <size-bytes> <sha256>`.

```
Genshin-7.0.0-game.c001.7z 1400901038 eb05b313ba735e39a79eaa7460078f14550789a2bd5952f23bc0f944ea67d85b
Genshin-7.0.0-game.c002.7z 2095068379 4d0fc999bd5a8dae57cb71eaa364c2f16aaf5bbbe4d5d23fd038a6cbffb08c82
…
```

This is the authoritative per-chunk manifest: the launcher downloads each named chunk, checks its
size and sha256 against this line, and resumes a partial download by skipping chunks already
present and correct. `SHA256SUMS` at the version root is the same hashes in git `sha256sum` format
(`<hash>␠␠<set>/<chunk>`), handy for a manual `sha256sum -c`.

## How the launcher consumes a mirror

1. Read `gameassets-index.cfg` at the root → list versions (or probe `X.Y.Z/gameassets.cfg`).
2. For the chosen version, read `gameassets.cfg` → the set list and chunk counts; `languages`
   selects which `audio-<Lang>` sets to fetch.
3. For each set, read `<set>/INDEX` → download every `.cNNN.7z`, verifying size + sha256 per line
   (re-fetching only mismatched/missing chunks).
4. Concatenate each set's chunks in order and extract the 7z → a clean, unpatched install.
5. Post-extract checks when the metadata is present: `pkg_version` md5 (schema ≥ 2) and the
   launcher content hash (schema ≥ 3). The schema-1 mirror relies on the per-chunk sha256 only.

## Packing a new mirror

The current launcher writes this layout (up to schema 3, adding `pkg_version_md5` + `content_hash`)
via **Game library → Pack for mirror** (`gipsl pack`, `gipsl/pack.py`). The deployed 7.0.0 set was
made by the legacy `genshin-patcher 2.1` at schema 1; re-packing with the launcher produces a
richer schema-3 set that still downloads the same way, plus the post-extract hash checks.
