"""User-friendly gacha banner + rotation editing. Reads the server's banner JSON files
(data/Banners/ — each file is an array of banner objects), summarises each banner (name, type,
featured 5★/4★ items, rotation end time) and writes edits back in place. The fields a host
actually wants to set: the featured 5★/4★ characters & weapons, the banner type, the cost
currency, and the rotation end time. Everything else in a banner (pity weights, fallback pools)
is left untouched. Banner edits also fold into the portable config profile (gipsl.serverconfig)."""
import glob
import json
import os
import time

GACHA_TYPES = {
    200: "Standard (Wanderlust)",
    301: "Character Event",
    400: "Character Event-2",
    302: "Weapon Event",
    500: "Chronicled Wish",
}

# Fields the editor exposes (others in the banner JSON are preserved verbatim).
EDITABLE = ("comment", "gachaType", "rateUpItems5", "rateUpItems4", "costItemId", "endTime")

BANNER_SUBDIR = os.path.join("data", "Banners")


def banners_root(server_dir):
    return os.path.join(server_dir, BANNER_SUBDIR)


def _files(server_dir):
    root = banners_root(server_dir)
    return sorted(glob.glob(os.path.join(root, "**", "*.json"), recursive=True))


def load_banners(server_dir):
    """Every banner across the server's banner files. Each entry: {id, file, index, banner}. The id
    is stable (relative path + index within the file) so edits can be addressed later."""
    root = banners_root(server_dir)
    out = []
    for f in _files(server_dir):
        try:
            with open(f, encoding="utf-8") as fh:
                arr = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(arr, list):
            continue
        rel = os.path.relpath(f, root)
        for i, b in enumerate(arr):
            if isinstance(b, dict):
                out.append({"id": f"{rel}#{i}", "file": f, "index": i, "banner": b})
    return out


def summary(entry):
    """Compact, display-ready view of a banner entry (from load_banners)."""
    b = entry["banner"]
    end = b.get("endTime")
    return {
        "id": entry["id"],
        "name": b.get("comment") or "(unnamed)",
        "gachaType": b.get("gachaType"),
        "type": GACHA_TYPES.get(b.get("gachaType"), f"type {b.get('gachaType')}"),
        "rateUpItems5": b.get("rateUpItems5") or [],
        "rateUpItems4": b.get("rateUpItems4") or [],
        "costItemId": b.get("costItemId"),
        "endTime": end,
        "endDate": fmt_date(end),
    }


# ---- value helpers ----------------------------------------------------------
def fmt_date(ts):
    try:
        return time.strftime("%Y-%m-%d", time.localtime(int(ts))) if ts else ""
    except (ValueError, OSError, OverflowError):
        return ""


def parse_date(s):
    """A 'YYYY-MM-DD' (or unix int) rotation-end into a unix timestamp. '' -> None. Raises ValueError."""
    s = str(s).strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    return int(time.mktime(time.strptime(s, "%Y-%m-%d")))


def int_list(s):
    """'1022, 1003' (or a list) -> [1022, 1003]. Empty -> []. Raises ValueError on a non-integer."""
    if isinstance(s, list):
        return [int(x) for x in s]
    s = str(s).strip()
    if not s:
        return []
    return [int(x.strip()) for x in s.replace(";", ",").split(",") if x.strip()]


def coerce_field(name, value):
    if name == "comment":
        return str(value)
    if name == "gachaType" or name == "costItemId":
        return int(value)
    if name in ("rateUpItems5", "rateUpItems4"):
        return int_list(value)
    if name == "endTime":
        return parse_date(value)
    raise ValueError(f"not an editable banner field: {name}")


# ---- editing ----------------------------------------------------------------
def _write_file(path, arr):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(arr, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def apply_edit(server_dir, banner_id, fields):
    """Apply {field: raw_value} to the banner with this id and save its file in place. Only the
    EDITABLE fields are touched; the rest of the banner (weights, pools) is preserved. Returns the
    updated banner dict. Raises ValueError on a bad id or value."""
    rel, _, idx = banner_id.rpartition("#")
    path = os.path.join(banners_root(server_dir), rel)
    try:
        index = int(idx)
    except ValueError:
        raise ValueError(f"bad banner id: {banner_id}")
    with open(path, encoding="utf-8") as fh:
        arr = json.load(fh)
    if not (isinstance(arr, list) and 0 <= index < len(arr) and isinstance(arr[index], dict)):
        raise ValueError(f"banner {banner_id} not found")
    for name, raw in fields.items():
        if name not in EDITABLE:
            raise ValueError(f"not an editable banner field: {name}")
        arr[index][name] = coerce_field(name, raw)
    _write_file(path, arr)
    return arr[index]


def add_banner(server_dir, template_file=None):
    """Append a new banner (cloned from an existing one as a sane template) to a banner file and
    return its new id. Without a template, the first banner found is used."""
    entries = load_banners(server_dir)
    if not entries:
        raise ValueError("no existing banner to use as a template — add a banner file first")
    tmpl = next((e for e in entries if e["file"] == template_file), entries[0])
    path = tmpl["file"]
    import copy
    with open(path, encoding="utf-8") as fh:
        arr = json.load(fh)
    nb = copy.deepcopy(arr[tmpl["index"]])
    nb["comment"] = (nb.get("comment") or "Banner") + " (copy)"
    arr.append(nb)
    _write_file(path, arr)
    rel = os.path.relpath(path, banners_root(server_dir))
    return f"{rel}#{len(arr) - 1}"


def create_banner(server_dir, gacha_type, fields, file=None):
    """Create a NEW banner of `gacha_type` by cloning an authentic template of that same type (so the
    real pity curves, weights and fallback pools from the game data are preserved — the banner behaves
    exactly like an official one of that type), assigning a fresh unique scheduleId + sortId, and
    applying the editable `fields` (comment, rateUpItems5/4, costItemId, endTime). Appends to `file`
    (relative path) or the template's file. Returns the new banner id. Raises ValueError with no
    template of that type."""
    import copy
    entries = load_banners(server_dir)
    if not entries:
        raise ValueError("no existing banners to base a new one on")
    gt = int(gacha_type)
    tmpl = next((e for e in entries if e["banner"].get("gachaType") == gt), None)
    if tmpl is None:
        raise ValueError(f"no existing banner of type {gt} to base the new one on "
                         f"(need one real banner of that type as the template)")
    scheds = [e["banner"].get("scheduleId") for e in entries if isinstance(e["banner"].get("scheduleId"), int)]
    sorts = [e["banner"].get("sortId") for e in entries if isinstance(e["banner"].get("sortId"), int)]
    target = os.path.join(banners_root(server_dir), file) if file else tmpl["file"]
    with open(target, encoding="utf-8") as fh:
        arr = json.load(fh)
    nb = copy.deepcopy(tmpl["banner"])
    nb["gachaType"] = gt
    nb["scheduleId"] = (max(scheds) if scheds else 0) + 1
    nb["sortId"] = (max(sorts) if sorts else 0) + 1
    nb["comment"] = str(fields.get("comment") or (nb.get("comment") or "Banner") + " (new)")
    for k in ("rateUpItems5", "rateUpItems4", "costItemId", "endTime"):
        v = fields.get(k)
        if v not in (None, ""):
            nb[k] = coerce_field(k, v)
    arr.append(nb)
    _write_file(target, arr)
    rel = os.path.relpath(target, banners_root(server_dir))
    return f"{rel}#{len(arr) - 1}"


def remove_banner(server_dir, banner_id):
    rel, _, idx = banner_id.rpartition("#")
    path = os.path.join(banners_root(server_dir), rel)
    with open(path, encoding="utf-8") as fh:
        arr = json.load(fh)
    index = int(idx)
    if not (0 <= index < len(arr)):
        raise ValueError(f"banner {banner_id} not found")
    del arr[index]
    _write_file(path, arr)
