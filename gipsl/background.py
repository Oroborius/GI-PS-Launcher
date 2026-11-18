"""GUI background art + a colour palette derived from it. No tkinter here (testable headless).

Official art: the key art HoYo's own launcher shows, from the launcher API (fetched at RUNTIME,
never bundled). Cached in <data>/cache/background/ (image + meta.json {url, fetched_at, file,
palette}); the API is asked again only when the cache is older than MAX_AGE, and an existing
cache is reused when offline. Custom: a user-picked png/jpg/webp. Decoding needs Pillow, which is
optional: without it the GUI keeps the default palette and says so in Settings.

Palette: pure-Python colour maths (WCAG contrast), fed by Pillow's median-cut quantizer."""
import colorsys, json, os, time, urllib.error, urllib.request

API_URL = ("https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getAllGameBasicInfo"
           "?launcher_id=VYTpXlbWo8&language=en-us&game_id=gopR6Cufr3")
MAX_AGE = 7 * 86400
MAX_IMAGE = 32 << 20
MIN_CONTRAST = 4.5
ATTRIBUTION = "Background: HoYoverse official launcher art"
MODES = ("official", "custom", "none")
_MAGIC = (b"RIFF", b"\x89PNG", b"\xff\xd8\xff")         # webp, png, jpeg


# ================================================================= Pillow (optional)
def pillow():
    """The PIL.Image module, or None when Pillow is missing/broken."""
    try:
        from PIL import Image
        return Image
    except Exception:
        return None


def load_image(path, max_w=2560):
    """Decoded RGB PIL image (downscaled to <= max_w wide), or None (no Pillow / bad file)."""
    Image = pillow()
    if Image is None or not path or not os.path.isfile(path):
        return None
    try:
        with Image.open(path) as im:
            im = im.convert("RGB")
            if im.width > max_w:
                im = im.resize((max_w, round(im.height * max_w / im.width)), Image.LANCZOS)
            return im
    except Exception:
        return None


def cover(img, w, h, dim=None):
    """Scale+centre-crop img to exactly w x h (CSS 'cover'). dim=(x0, y0, x1, y1, rgb, alpha)
    pre-blends a translucent-looking rectangle (Tk has no alpha)."""
    Image = pillow()
    s = max(w / img.width, h / img.height)
    nw, nh = max(1, round(img.width * s)), max(1, round(img.height * s))
    out = img.resize((nw, nh), Image.BILINEAR)
    x, y = (nw - w) // 2, (nh - h) // 2
    out = out.crop((x, y, x + w, y + h))
    if dim:
        x0, y0, x1, y1, rgb, alpha = dim
        x0, y0, x1, y1 = max(0, x0), max(0, y0), min(w, x1), min(h, y1)
        if x1 > x0 and y1 > y0:
            box = (x0, y0, x1, y1)
            out.paste(Image.blend(out.crop(box), Image.new("RGB", (x1 - x0, y1 - y0), rgb), alpha),
                      box)
    return out


def image_colors(img, n=8):
    """[(count, (r, g, b)), ...] most common first, from a median-cut quantization."""
    Image = pillow()
    small = img.convert("RGB").resize((96, 54), Image.BILINEAR)
    q = small.quantize(colors=n, method=Image.Quantize.MEDIANCUT)
    pal = q.getpalette()[:3 * n]
    out = []
    for count, idx in sorted(q.getcolors(), reverse=True):
        out.append((count, tuple(pal[3 * idx:3 * idx + 3])))
    return out


# ================================================================= colour maths
def hex_(rgb):
    return "#%02x%02x%02x" % tuple(max(0, min(255, round(c))) for c in rgb)


def rgb_(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def luminance(rgb):
    def ch(c):
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (ch(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b):
    """WCAG contrast ratio of two colours (rgb tuples or #hex)."""
    a = rgb_(a) if isinstance(a, str) else a
    b = rgb_(b) if isinstance(b, str) else b
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def with_lightness(rgb, l, s=None):
    h, _, s0 = colorsys.rgb_to_hls(*(c / 255 for c in rgb))
    return tuple(c * 255 for c in colorsys.hls_to_rgb(h, l, s0 if s is None else s))


def hls(rgb):
    return colorsys.rgb_to_hls(*(c / 255 for c in rgb))


def ensure_contrast(fg, bg, minimum=MIN_CONTRAST, lighter=True):
    """Move fg's lightness away from bg (up if `lighter`) until contrast >= minimum."""
    h, l, s = hls(fg)
    for _ in range(101):
        c = tuple(x * 255 for x in colorsys.hls_to_rgb(h, l, s))
        if contrast(c, bg) >= minimum:
            return c
        l = min(1.0, l + 0.01) if lighter else max(0.0, l - 0.01)
        if l in (0.0, 1.0):
            s = max(0.0, s - 0.05)
    return (255, 255, 255) if lighter else (0, 0, 0)


DEFAULT_SEED = [(60, (24, 32, 54)), (25, (52, 74, 120)), (15, (214, 170, 92))]   # night + gold


def derive_palette(colors=None):
    """Palette dict (#hex) from [(count, rgb), ...]: dark base, surfaces, light text, muted text,
    accent (+ its text). Text contrast >= MIN_CONTRAST against every surface it sits on."""
    colors = [c for c in (colors or []) if c[0] > 0] or DEFAULT_SEED
    total = sum(c for c, _ in colors)
    dom = colors[0][1]
    h, _, s = hls(dom)
    base = with_lightness(dom, 0.09, min(s, 0.45))
    surface = with_lightness(dom, 0.15, min(s, 0.40))
    raised = with_lightness(dom, 0.21, min(s, 0.38))
    field = with_lightness(dom, 0.06, min(s, 0.40))
    # accent: the most saturated reasonably common colour (fallback: gold)
    cands = [(hls(rgb)[2] * (0.3 + min(cnt / total, 0.3)), rgb) for cnt, rgb in colors
             if cnt / total >= 0.02 and 0.15 < hls(rgb)[1] < 0.92]
    acc_seed = max(cands)[1] if cands and max(cands)[0] > 0.12 else (214, 170, 92)
    ah, al, as_ = hls(acc_seed)
    accent = tuple(c * 255 for c in colorsys.hls_to_rgb(ah, min(max(al, 0.55), 0.70),
                                                          max(as_, 0.45)))
    accent = ensure_contrast(accent, surface, 3.0)               # visible as a UI element
    tinted = with_lightness(dom, 0.93, min(s, 0.25))
    fg = tinted
    for bg in (base, surface, raised, field):
        fg = ensure_contrast(fg, bg, MIN_CONTRAST)
    muted = with_lightness(dom, 0.72, min(s, 0.18))
    for bg in (base, surface, raised, field):
        muted = ensure_contrast(muted, bg, MIN_CONTRAST)
    dark_txt = with_lightness(acc_seed, 0.08, 0.3)
    accent_fg = dark_txt if contrast(dark_txt, accent) >= MIN_CONTRAST else \
        ensure_contrast(dark_txt, accent, MIN_CONTRAST, lighter=False)
    select = with_lightness(accent, 0.30, 0.45)
    select_fg = ensure_contrast(fg, select, MIN_CONTRAST)
    border = with_lightness(dom, 0.30, min(s, 0.30))
    return {k: hex_(v) for k, v in (
        ("base", base), ("surface", surface), ("raised", raised), ("field", field),
        ("fg", fg), ("muted", muted), ("accent", accent), ("accent_fg", accent_fg),
        ("select", select), ("select_fg", select_fg), ("border", border))}


def palette_contrasts(p):
    """{(text, background): ratio} for every text/background pair the theme uses."""
    pairs = [("fg", b) for b in ("base", "surface", "raised", "field")]
    pairs += [("muted", b) for b in ("base", "surface", "raised", "field")]
    pairs += [("accent_fg", "accent"), ("select_fg", "select")]
    return {(a, b): contrast(p[a], p[b]) for a, b in pairs}


DEFAULT_PALETTE = derive_palette()


def palette_for(path):
    """Palette from an image file; DEFAULT_PALETTE without Pillow or on a bad file."""
    img = load_image(path, max_w=640)
    return derive_palette(image_colors(img)) if img is not None else dict(DEFAULT_PALETTE)


# ================================================================= official art: API + cache
def pick_background(api):
    """URL of the first non-video background in a getAllGameBasicInfo response, or None."""
    try:
        for g in api["data"]["game_info_list"]:
            for b in g.get("backgrounds") or []:
                url = ((b.get("background") or {}).get("url") or "").strip()
                if b.get("type") != "BACKGROUND_TYPE_VIDEO" and url.startswith(("https://", "http://")):
                    return url
    except (KeyError, TypeError, AttributeError):
        pass
    return None


def _get(url, limit, timeout=20):
    from .common import http_open
    with http_open(url, timeout=timeout) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{url}: larger than {limit} bytes")
    return data


class Cache:
    """<dir>/meta.json + <dir>/official.<ext>."""
    def __init__(self, d):
        self.dir = d
        self.meta_path = os.path.join(d, "meta.json")

    def meta(self):
        try:
            with open(self.meta_path, encoding="utf-8") as fh:
                m = json.load(fh)
            return m if isinstance(m, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_meta(self, m):
        os.makedirs(self.dir, exist_ok=True)
        tmp = self.meta_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(m, fh, indent=1)
        os.replace(tmp, self.meta_path)

    def image(self, m=None):
        m = self.meta() if m is None else m
        p = os.path.join(self.dir, os.path.basename(m.get("file") or ""))
        return p if m.get("file") and os.path.isfile(p) else None


def official(cache_dir, api_url=API_URL, now=None, get=_get, force=False):
    """(image path or None, meta, note). Uses the cache while younger than MAX_AGE; otherwise
    asks the API (and downloads only if the URL changed). Any network/API failure falls back to
    the cached image. force=True re-checks the API regardless of age. Never raises for network
    problems."""
    now = time.time() if now is None else now
    c = Cache(cache_dir)
    m = c.meta()
    img = c.image(m)
    age = now - float(m.get("fetched_at") or 0)
    if img and not force and 0 <= age < MAX_AGE:
        return img, m, "cached"
    try:
        url = pick_background(json.loads(_text(get(api_url, 4 << 20))))
        if not url:
            raise ValueError("no picture background in the launcher API response")
        if not (img and m.get("url") == url):
            data = get(url, MAX_IMAGE)
            if not data.startswith(_MAGIC):
                raise ValueError(f"{url}: not a webp/png/jpeg image")
            ext = os.path.splitext(url.split("?")[0])[1].lower()
            ext = ext if ext in (".webp", ".png", ".jpg", ".jpeg") else ".img"
            os.makedirs(cache_dir, exist_ok=True)
            name = "official" + ext
            tmp = os.path.join(cache_dir, name + ".part")
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, os.path.join(cache_dir, name))
            if img and os.path.basename(img) != name:
                try:
                    os.remove(img)
                except OSError:
                    pass
            m = {"url": url, "file": name, "palette": None}
            note = "downloaded"
        else:
            note = "checked (unchanged)"
        m["fetched_at"] = now
        c.save_meta(m)
        return c.image(m), m, note
    except (OSError, ValueError, urllib.error.URLError) as e:
        return img, m, f"offline/unavailable ({e}); " + ("using the cached image" if img else "no image")


def _text(b):
    return b.decode("utf-8", "replace") if isinstance(b, bytes) else b


def resolve(mode, custom, cache_dir, **kw):
    """The background to show: {"path", "palette", "official", "note"} (path None = none).
    Computes and caches the official image's palette in meta.json."""
    if mode == "none":
        return {"path": None, "palette": dict(DEFAULT_PALETTE), "official": False, "note": "off"}
    if mode == "custom":
        if not custom or not os.path.isfile(custom):
            return {"path": None, "palette": dict(DEFAULT_PALETTE), "official": False,
                    "note": f"custom image not found: {custom or '(none chosen)'}"}
        return {"path": custom, "palette": palette_for(custom), "official": False, "note": "custom"}
    path, m, note = official(cache_dir, **kw)
    pal = m.get("palette") if isinstance(m.get("palette"), dict) else None
    if path and pal is None and pillow() is not None:
        pal = palette_for(path)
        try:
            Cache(cache_dir).save_meta(dict(m, palette=pal))
        except OSError:
            pass
    return {"path": path, "palette": pal or dict(DEFAULT_PALETTE), "official": bool(path),
            "note": note}


def cached_palette(cache_dir):
    """The official image's palette from meta.json (startup, before the worker finishes)."""
    p = Cache(cache_dir).meta().get("palette")
    return p if isinstance(p, dict) and all(k in p for k in DEFAULT_PALETTE) else None
