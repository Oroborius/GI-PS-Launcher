"""Stand-in for GenshinManager (loaded through $GIPSL_GM): same CLI as the vendored copy's
main(), writes a tiny but real-format install instead of talking to HoYo's sophon CDN."""
import hashlib, json, os, sys

FILES = {"GenshinImpact.exe": b"exe" * 100,
         "GenshinImpact_Data/Plugins/Astrolabe.dll": b"STOCK-ASTROLABE " * 50}
AUDIO = {"English": ("English(US)", b"en" * 300)}


def get_build(tag):
    return {"tag": "7.0.0" if tag == "latest" else tag}, None


def main(argv):
    ver, audio, out, yes = "latest", "English", None, False
    machine = "--machine-progress" in argv
    for a in argv:
        if a.startswith("-v="):
            ver = a[3:]
        elif a.startswith("-a="):
            audio = a[3:]
        elif a in ("--yes", "-y"):
            yes = True
        elif not a.startswith("-"):
            out = a
    if not yes or not out:
        print("fake GM: needs --yes and OUT", file=sys.stderr)
        return 2
    real = "7.0.0" if ver == "latest" else ver
    print(f"fake GM: {real} audio={audio} -> {out} (frozen={getattr(sys, 'frozen', False)})", flush=True)
    files = dict(FILES)
    for lang in [x for x in audio.split(",") if x in AUDIO]:
        folder, b = AUDIO[lang]
        rel = f"GenshinImpact_Data/StreamingAssets/AudioAssets/{folder}/1.pck"
        files[rel] = b
        with open(os.path.join(out, f"Audio_{folder}_pkg_version"), "w") as fh:
            fh.write(json.dumps({"remoteName": rel, "md5": hashlib.md5(b).hexdigest(), "fileSize": len(b)}) + "\n")
    lines = []
    for rel, b in files.items():
        p = os.path.join(out, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(b)
        if "AudioAssets" not in rel:
            lines.append(json.dumps({"remoteName": rel, "md5": hashlib.md5(b).hexdigest(), "fileSize": len(b)}))
    if machine:                       # like the vendored GM: resume = files already there
        total = sum(len(b) for b in files.values())
        have = int(os.environ.get("FAKE_GM_HAVE", "0"))
        print("@progress " + json.dumps({"done": have, "total": total, "have": have,
                                          "files_done": 0, "files": len(files)}), flush=True)
        print("@progress " + json.dumps({"done": total, "total": total, "have": have,
                                          "files_done": len(files), "files": len(files)}), flush=True)
    with open(os.path.join(out, "pkg_version"), "w") as fh:
        fh.write("\n".join(lines) + "\n")
    with open(os.path.join(out, ".GenshinManager.json"), "w") as fh:
        json.dump({"version": real}, fh)
    return 0
