"""Background art + palette: fake launcher API and image server (local http.server), cache
expiry, offline fallback, no-Pillow fallback, palette contrast, settings persistence.
Run: python3 -I tests/test_background.py"""
import http.server, io, json, os, shutil, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
T = tempfile.mkdtemp(prefix="gipsl-bg-")
os.environ["GIPSL_RUNTIME_SEARCH_HOME"] = os.path.join(T, "home")   # never the real ~
os.environ["GIPSL_CONFIG_DIR"] = os.path.join(T, "cfg")
os.environ["GIPSL_DATA_DIR"] = os.path.join(T, "data")

from gipsl import background as bg
from gipsl.settings import Settings

ok = fail = 0


def check(name, cond):
    global ok, fail
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    ok, fail = ok + bool(cond), fail + (not cond)


HAVE_PIL = bg.pillow() is not None


def make_png(rgb_top, rgb_bottom):
    if not HAVE_PIL:            # magic is all the cache checks without Pillow
        return b"\x89PNG\r\n\x1a\n" + b"\0" * 64
    from PIL import Image
    im = Image.new("RGB", (320, 180), rgb_top)
    im.paste(Image.new("RGB", (320, 60), rgb_bottom), (0, 120))
    im.paste(Image.new("RGB", (60, 60), (220, 60, 40)), (240, 20))
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


# ---------------------------------------------------------------- fake API + image server
STATE = {"api_hits": 0, "img_hits": 0, "img": "a.png", "fail_api": False}
IMAGES = {"a.png": make_png((20, 40, 80), (200, 210, 230)),
          "b.png": make_png((70, 20, 30), (240, 200, 120)), "bad.png": b"<html>nope</html>"}


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/api"):
            STATE["api_hits"] += 1
            if STATE["fail_api"]:
                self.send_error(503)
                return
            base = f"http://127.0.0.1:{self.server.server_port}"
            body = json.dumps({"retcode": 0, "data": {"game_info_list": [{"game": {"id": "gopR6Cufr3"},
                "backgrounds": [
                    {"type": "BACKGROUND_TYPE_VIDEO", "background": {"url": base + "/img/video-poster.png"}},
                    {"type": "BACKGROUND_TYPE_UNSPECIFIED", "background": {"url": base + "/img/" + STATE["img"]}}]}]}})
            data = body.encode()
        elif self.path.startswith("/img/"):
            STATE["img_hits"] += 1
            data = IMAGES.get(self.path[5:])
            if data is None:
                self.send_error(404)
                return
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
API = f"http://127.0.0.1:{srv.server_port}/api"
C = os.path.join(T, "cache", "background")

# ---------------------------------------------------------------- API parsing
check("pick_background skips the video entry", bg.pick_background(json.loads(
    '{"data":{"game_info_list":[{"backgrounds":[{"type":"BACKGROUND_TYPE_VIDEO","background":{"url":"https://x/v.webp"}},'
    '{"type":"BACKGROUND_TYPE_UNSPECIFIED","background":{"url":"https://x/p.webp"}}]}]}}')) == "https://x/p.webp")
check("pick_background: garbage -> None", bg.pick_background({"data": None}) is None
      and bg.pick_background({}) is None)

# ---------------------------------------------------------------- fetch + cache expiry
t0 = 1_800_000_000
p, m, note = bg.official(C, api_url=API, now=t0)
check("first run downloads the picture background", p and p.endswith("official.png") and note == "downloaded"
      and m["url"].endswith("/img/a.png") and STATE["img_hits"] == 1)
check("meta.json records url + fetched_at", bg.Cache(C).meta()["fetched_at"] == t0)
hits = STATE["api_hits"]
p2, _, note = bg.official(C, api_url=API, now=t0 + 6 * 86400)
check("within 7 days: cache only, no API call", p2 == p and note == "cached" and STATE["api_hits"] == hits)
p3, m3, note = bg.official(C, api_url=API, now=t0 + 8 * 86400)
check("after 7 days: API re-checked, same URL not re-downloaded",
      STATE["api_hits"] == hits + 1 and STATE["img_hits"] == 1 and note.startswith("checked")
      and m3["fetched_at"] == t0 + 8 * 86400)
STATE["img"] = "b.png"
p4, m4, note = bg.official(C, api_url=API, now=t0 + 8 * 86400 + 60, force=True)
check("force + new URL -> new image downloaded", note == "downloaded" and m4["url"].endswith("/img/b.png")
      and STATE["img_hits"] == 2 and open(p4, "rb").read() == IMAGES["b.png"])

# ---------------------------------------------------------------- offline / broken
STATE["fail_api"] = True
p5, _, note = bg.official(C, api_url=API, now=t0 + 30 * 86400)
check("API down: stale cache still used", p5 == p4 and note.startswith("offline") and "cached image" in note)
dead = "http://127.0.0.1:9/api"
p6, _, note = bg.official(C, api_url=dead, now=t0 + 31 * 86400)
check("no network: stale cache still used", p6 == p4 and note.startswith("offline"))
empty = os.path.join(T, "cache", "empty")
p7, _, note = bg.official(empty, api_url=dead, now=t0)
check("no network + no cache -> None, no exception", p7 is None and "no image" in note)
STATE["fail_api"] = False
STATE["img"] = "bad.png"
p8, _, note = bg.official(os.path.join(T, "cache", "bad"), api_url=API, now=t0)
check("non-image download refused", p8 is None and "not a webp/png/jpeg" in note)
STATE["img"] = "b.png"
check("partial download never left behind", not any(f.endswith(".part") for f in os.listdir(C)))

# ---------------------------------------------------------------- resolve + palette
r = bg.resolve("official", "", C, api_url=API, now=t0 + 30 * 86400 + 1)
if HAVE_PIL:
    check("resolve(official): image + palette, palette cached in meta",
          r["official"] and r["path"] == p4 and bg.cached_palette(C) == r["palette"])
    img = bg.load_image(p4)
    check("load_image decodes to RGB", img is not None and img.mode == "RGB" and img.size == (320, 180))
    out = bg.cover(img, 200, 300, dim=(0, 0, 50, 50, (0, 0, 0), 0.5))
    check("cover() fills exactly the requested size", out.size == (200, 300))
    pal = bg.palette_for(p4)
    check("palette differs from the default for a red-ish image", pal != bg.DEFAULT_PALETTE)
else:
    print("  (Pillow missing: image decoding checks skipped)")
check("resolve(none) -> default palette, no image", bg.resolve("none", "", C)["path"] is None)
r = bg.resolve("custom", os.path.join(T, "missing.png"), C)
check("resolve(custom, missing file) -> no image + note", r["path"] is None and "not found" in r["note"])

worst = 99
for colors in ([], [(100, (250, 250, 250))], [(100, (0, 0, 0))], [(60, (255, 230, 0)), (40, (0, 0, 255))],
               [(50, (128, 128, 128)), (50, (130, 125, 120))], [(90, (200, 30, 30)), (10, (20, 200, 30))],
               [(30, (19, 38, 72)), (20, (134, 156, 185)), (10, (180, 194, 211))]):
    pal = bg.derive_palette(colors)
    worst = min([worst] + list(bg.palette_contrasts(pal).values()))
check(f"every derived palette keeps text contrast >= 4.5 (worst {worst:.2f})", worst >= bg.MIN_CONTRAST)
check("contrast(): black/white = 21", abs(bg.contrast("#000000", "#ffffff") - 21) < 0.01)

# ---------------------------------------------------------------- no Pillow
saved = {k: v for k, v in sys.modules.items() if k == "PIL" or k.startswith("PIL.")}
for k in saved:
    del sys.modules[k]
sys.modules["PIL"] = None                     # import PIL -> ImportError
try:
    check("no Pillow: pillow() is None", bg.pillow() is None)
    check("no Pillow: load_image -> None", bg.load_image(p4) is None)
    check("no Pillow: palette_for -> default palette", bg.palette_for(p4) == bg.DEFAULT_PALETTE)
    r = bg.resolve("official", "", C, api_url=API, now=t0 + 30 * 86400 + 2)
    check("no Pillow: resolve still returns the cached path + a palette", r["path"] == p4 and r["palette"])
finally:
    del sys.modules["PIL"]
    sys.modules.update(saved)

# ---------------------------------------------------------------- settings persistence
st = Settings()
check("background setting default = official", st["background"] == {"mode": "official", "custom": ""})
st.update(background={"mode": "custom", "custom": "/x/y.webp"})
check("background setting persisted", Settings()["background"] == {"mode": "custom", "custom": "/x/y.webp"})

srv.shutdown()
shutil.rmtree(T, ignore_errors=True)
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
