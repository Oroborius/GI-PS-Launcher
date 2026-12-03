# GenshinManager

Download any **Genshin Impact (global PC)** version straight from HoYoverse's
sophon chunk CDN — into any directory, with the voice-over(s) of your choice.
Single-file tool, no dependencies beyond Python 3 + `zstd`.

## Usage

```bash
./GenshinManager -v=7.0.0 -a=English ./Downloads/7.0.0/
./GenshinManager -v=7.0.0 -a=English ./Downloads/7.0.0-For-LunaGC/
./GenshinManager -v=latest .                         # newest live version
./GenshinManager -v=7.0.0 -a=none --with-videos ./full-copy/
./GenshinManager --list-versions
```

Options:

| flag | meaning |
|---|---|
| `-v=X.Y.Z` | version tag (`latest` = whatever the CDN serves) |
| `-a=...` | voice-over: `English`, `Chinese`, `Japanese`, `Korean`, `none`, `all`, or comma list |
| `--with-videos` | include cutscene videos (**+~38 GiB**, skipped by default — game runs fine without) |
| `--chunk-workers N` | parallel CDN connections (default 16) |
| `--file-workers N` | files assembled simultaneously (default 5) |
| `--yes` | don't ask for confirmation |
| `--list-versions` | probe which versions the CDN carries, then exit |

## Behaviour & guarantees

- **Resume / repair**: rerun the same command; fully-downloaded files (md5-verified)
  are skipped, incomplete ones are re-fetched.
- **Every chunk and every finished file is md5-verified.** On mismatch the engine
  retries with fresh connections and rotates across all of the CDN's IP addresses.
- **Version availability**: the chunk CDN only carries roughly **5.0.0 and newer**.
  Older versions return "not available on the CDN". `--list-versions` shows the
  real list (cached 24 h in `version-cache.json`).
- A receipt `.GenshinManager.json` is written into the output directory.

## Technical notes

Manifest chunk fields (verified empirically against 7.0.0): the record's
`csz` field is the **decompressed** content size, `usz` is the **compressed**
wire size, `md5` is the md5 of the decompressed content, and file offsets step
by `csz`. Language selection uses the manifest's `matching_field` field
(`category_name` is localized Chinese).
