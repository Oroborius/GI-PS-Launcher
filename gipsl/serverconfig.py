"""User-friendly server config editing. Exposes a data-driven spec of the config.json values
worth editing (rates, resin, gameplay toggles, limits, Spiral Abyss rotation, shop, birthday
gifts), reads the current effective values, and stores edits as a per-server `config_overrides`
list. Overrides are applied LAST in localservers.server_spec (after the patch source's config_set),
so they win on every start and never get reverted — the same mechanism as the Quest Mode toggle
and the co-op region fix. Edits are also exportable as a portable profile with a compatibility
stamp (server kind + game version + schema) so one config can be pasted onto another compatible
build."""
import json
import os
import time

SCHEMA = 1
PROFILE_EXT = ".gipsprofile"


# ---- field spec -------------------------------------------------------------
# Each field: (path tuple, label, kind, meta). kind: "float"|"int"|"bool"|"choice".
# meta carries range (lo, hi, step) for numbers, options for choice, and a help string.
# Sections group fields for the GUI. The spec drives both the editor UI and validation, so the
# only place to add a knob is here.
def _f(path, label, kind, help="", lo=None, hi=None, step=None, options=None):
    return {"path": tuple(path), "label": label, "kind": kind, "help": help,
            "lo": lo, "hi": hi, "step": step, "options": options}


GO = ("server", "game", "gameOptions")

SECTIONS = [
    ("Rates & progression", [
        _f((*GO, "rates", "adventureExp"), "Adventure EXP rate", "float",
           "Multiplier on adventure/character EXP gain.", 0.1, 100.0, 0.1),
        _f((*GO, "rates", "mora"), "Mora rate", "float",
           "Multiplier on Mora gained.", 0.1, 100.0, 0.1),
        _f((*GO, "rates", "leyLines"), "Ley line rate", "float",
           "Multiplier on Ley Line Blossom rewards.", 0.1, 100.0, 0.1),
    ]),
    ("Resin", [
        _f((*GO, "resinOptions", "resinUsage"), "Resin is consumed", "bool",
           "Off = infinite resin (actions never spend it)."),
        _f((*GO, "resinOptions", "cap"), "Resin cap", "int", "Maximum resin.", 0, 9999, 10),
        _f((*GO, "resinOptions", "rechargeTime"), "Recharge time (s per resin)", "int",
           "Seconds to regenerate one resin (default 480 = 8 min).", 1, 100000, 10),
    ]),
    ("Gameplay", [
        _f((*GO, "staminaUsage"), "Stamina is consumed", "bool",
           "Off = infinite stamina (sprint/climb/glide never drains it)."),
        _f((*GO, "energyUsage"), "Energy is consumed", "bool",
           "Off = elemental bursts are always ready."),
        _f((*GO, "questing", "enabled"), "Quest Mode", "bool",
           "Enable the quest system (also on the main toggle in this tab)."),
        _f((*GO, "questing", "coop"), "Seamless Co-op (experimental)", "bool",
           "Share quests and waypoints with everyone in co-op, and let guests open chests (also on the "
           "main toggle in this tab). Needs Quest Mode."),
        _f((*GO, "questing", "sharedLoot"), "Shared Loot", "bool",
           "With Seamless Co-op: drops, chests and gathered items go to everyone. Off = whoever takes "
           "them keeps them."),
        _f((*GO, "questing", "hostQuests"), "Show each other's quests (experimental)", "bool",
           "With Seamless Co-op: you see each other's quests and can help with them while you play "
           "together, even ones you already finished. Only their owner's progress changes."),
        _f((*GO, "questing", "fullTeams"), "Full teams (experimental)", "bool",
           "With Seamless Co-op: every player uses four characters, instead of sharing the four places."),
        _f((*GO, "trialCostumes"), "All costumes available", "bool",
           "Unlock outfits for trial/use."),
        _f((*GO, "fishhookTeleport"), "Fishhook teleport", "bool",
           "Allow the fishing-hook fast teleport."),
    ]),
    ("Inventory & team limits", [
        _f((*GO, "inventoryLimits", "weapons"), "Weapon slots", "int", "", 100, 100000, 100),
        _f((*GO, "inventoryLimits", "relics"), "Artifact slots", "int", "", 100, 100000, 100),
        _f((*GO, "inventoryLimits", "materials"), "Material slots", "int", "", 100, 100000, 100),
        _f((*GO, "inventoryLimits", "furniture"), "Furniture slots", "int", "", 100, 100000, 100),
        _f((*GO, "inventoryLimits", "all"), "Total item slots", "int", "", 1000, 1000000, 1000),
        _f((*GO, "avatarLimits", "singlePlayerTeam"), "Single-player team size", "int",
           "Characters per team in single player (vanilla 4).", 1, 8, 1),
        _f((*GO, "avatarLimits", "multiplayerTeam"), "Co-op team size", "int",
           "Characters per player in co-op (vanilla 4).", 1, 8, 1),
    ]),
    ("Spiral Abyss", [
        _f((*GO, "tower", "scheduleId"), "Abyss schedule id", "int",
           "Which blessing/enemy schedule to run (0 = server default).", 0, 100000, 1),
        _f((*GO, "tower", "rotate"), "Rotate the blessing pool", "bool",
           "Cycle the Abyssal Moon blessing automatically."),
        _f((*GO, "tower", "rotationPool"), "Rotation pool size", "int", "", 1, 64, 1),
        _f((*GO, "tower", "skipEntranceFloors"), "Skip entrance floors", "bool",
           "Start players past floors 1-8."),
    ]),
    ("Shop", [
        _f((*GO, "enableShopItems"), "Shop items enabled", "bool",
           "Serve the in-game shop goods."),
    ]),
]

# Flat path -> field, for validation/lookup.
FIELDS = {f["path"]: f for _, fs in SECTIONS for f in fs}

# Official Genshin 7.0.0 values — what a vanilla retail server runs with. "Set to official defaults"
# applies these as per-server overrides so the server behaves like retail; the host can then tweak.
# Verified against official docs: Original Resin cap 200 (since v4.7) regenerating 1/8 min (480 s);
# rates are 1x; teams are 4. Inventory limits and the Abyss schedule are server/storage concerns (not
# retail "behavior", and exact caps vary by patch) so they're left at the build's values, not forced.
OFFICIAL_DEFAULTS = {
    (*GO, "rates", "adventureExp"): 1.0,
    (*GO, "rates", "mora"): 1.0,
    (*GO, "rates", "leyLines"): 1.0,
    (*GO, "resinOptions", "resinUsage"): True,
    (*GO, "resinOptions", "cap"): 200,
    (*GO, "resinOptions", "rechargeTime"): 480,
    (*GO, "staminaUsage"): True,
    (*GO, "energyUsage"): True,
    (*GO, "questing", "enabled"): True,
    (*GO, "questing", "coop"): False,
    (*GO, "questing", "sharedLoot"): True,
    (*GO, "questing", "hostQuests"): False,
    (*GO, "questing", "fullTeams"): False,
    (*GO, "trialCostumes"): False,
    (*GO, "fishhookTeleport"): False,
    (*GO, "avatarLimits", "singlePlayerTeam"): 4,
    (*GO, "avatarLimits", "multiplayerTeam"): 4,
    (*GO, "enableShopItems"): True,
}


def official_defaults():
    """{path tuple: official-7.0.0 value} for the fields a vanilla retail server uses (only fields the
    editor actually knows). Applied by the 'Set to official defaults' action."""
    return {p: v for p, v in OFFICIAL_DEFAULTS.items() if p in FIELDS}


# ---- nested dict access -----------------------------------------------------
def get_in(d, path, default=None):
    cur = d
    for k in path:
        if not isinstance(cur, dict) or k not in cur:
            return default
        cur = cur[k]
    return cur


def set_in(d, path, value):
    cur = d
    for k in path[:-1]:
        nxt = cur.get(k)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[k] = nxt
        cur = nxt
    cur[path[-1]] = value


def coerce(field, value):
    """Coerce/validate a raw value to the field's type and range. Raises ValueError on bad input."""
    k = field["kind"]
    if k == "bool":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if k == "choice":
        if value not in (field.get("options") or []):
            raise ValueError(f"{field['label']}: {value!r} is not one of {field.get('options')}")
        return value
    if k in ("int", "float"):
        num = int(round(float(value))) if k == "int" else float(value)
        lo, hi = field.get("lo"), field.get("hi")
        if lo is not None and num < lo:
            raise ValueError(f"{field['label']}: {num} is below minimum {lo}")
        if hi is not None and num > hi:
            raise ValueError(f"{field['label']}: {num} is above maximum {hi}")
        return num
    return value


# ---- current values ---------------------------------------------------------
def read_config(server_dir):
    """The server's live config.json as a dict, or {} if missing/invalid. A built server writes it
    on first start; before that, values come from the patch-source defaults (config_set)."""
    try:
        with open(os.path.join(server_dir, "config.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def effective_values(server_dir, config_set=None, overrides=None):
    """Current value for each spec field: the live config.json, with the patch source's config_set
    then the per-server overrides layered on top (overrides win, exactly as at server start)."""
    cfg = read_config(server_dir)
    for path, val in (config_set or []):
        set_in(cfg, tuple(path), val)
    for path, val in (overrides or []):
        set_in(cfg, tuple(path), val)
    out = {}
    for path, field in FIELDS.items():
        v = get_in(cfg, path)
        out[path] = v
    return out


# ---- overrides (stored on the server record) --------------------------------
def overrides_to_pairs(overrides):
    """Normalise a stored overrides list ([ [path,val], ... ]) to [(tuple, val), ...]."""
    return [(tuple(p), v) for p, v in (overrides or [])]


def apply_edits(current_overrides, edits):
    """Merge a {path: raw_value} edit map into the overrides list, coercing + validating each and
    dropping any whose value equals the field default is NOT done here (we keep explicit choices).
    Returns the new overrides list [[path_list, value], ...]. Raises ValueError on bad input."""
    by_path = {tuple(p): v for p, v in overrides_to_pairs(current_overrides)}
    for path, raw in edits.items():
        path = tuple(path)
        field = FIELDS.get(path)
        if not field:
            raise ValueError(f"unknown config field: {'.'.join(path)}")
        by_path[path] = coerce(field, raw)
    return [[list(p), v] for p, v in by_path.items()]


# ---- compatibility + portable profiles --------------------------------------
def compat_stamp(server_kind=None, game_version=None):
    """The identity a profile must match to be safely imported onto a build."""
    return {"schema": SCHEMA,
            "serverKind": (server_kind or "unknown"),
            "gameVersion": (game_version or "unknown")}


def compatible(profile_compat, target_compat):
    """True when a profile's stamp can be applied to a target build. Schema must not be newer than
    we understand; server kind must match; game version must match (unknown on either side is
    treated as a soft match so hand-made profiles still load, with the caller free to warn)."""
    if not isinstance(profile_compat, dict):
        return False
    if int(profile_compat.get("schema", 0)) > SCHEMA:
        return False
    pk, tk = profile_compat.get("serverKind"), target_compat.get("serverKind")
    if pk and tk and pk != "unknown" and tk != "unknown" and pk != tk:
        return False
    pv, tv = profile_compat.get("gameVersion"), target_compat.get("gameVersion")
    if pv and tv and pv != "unknown" and tv != "unknown" and pv != tv:
        return False
    return True


def export_profile(overrides, server_kind=None, game_version=None, name=None, banner_edits=None):
    """Build a portable profile dict from the per-server config overrides and (optionally) the
    per-server banner edits. Saved as a .gipsprofile JSON. banner_edits: {banner_id: {field: value}}
    as recorded by the banner editor; carried verbatim so it can be re-applied on a compatible build."""
    prof = {"gipsprofile": SCHEMA,
            "name": name or "server config",
            "exported": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "compat": compat_stamp(server_kind, game_version),
            "overrides": [[list(p), v] for p, v in overrides_to_pairs(overrides)]}
    if banner_edits:
        prof["bannerEdits"] = {str(bid): dict(f) for bid, f in banner_edits.items() if f}
    return prof


def load_profile(path):
    """Read + sanity-check a .gipsprofile file. Returns the profile dict (with a validated
    "overrides" list and "bannerEdits" map). Raises ValueError."""
    with open(path, encoding="utf-8") as fh:
        prof = json.load(fh)
    if not isinstance(prof, dict) or "overrides" not in prof or "compat" not in prof:
        raise ValueError("not a valid server-config profile")
    # Validate every override against the field spec so a bad/edited file can't poison a config.
    clean = []
    for p, v in prof.get("overrides") or []:
        path = tuple(p)
        field = FIELDS.get(path)
        if not field:
            continue                     # silently drop fields this version doesn't know
        clean.append([list(path), coerce(field, v)])
    prof["overrides"] = clean
    # Banner edits (optional): {banner_id: {editable_field: value}}; drop unknown fields and
    # coerce each value to the banner field's type so a hand-edited profile can't inject junk.
    from . import bannerconfig
    be = {}
    for bid, fields in (prof.get("bannerEdits") or {}).items():
        if not isinstance(fields, dict):
            continue
        cf = {}
        for name, val in fields.items():
            if name in bannerconfig.EDITABLE:
                try:
                    cf[name] = bannerconfig.coerce_field(name, val)
                except (ValueError, TypeError):
                    continue
        if cf:
            be[str(bid)] = cf
    prof["bannerEdits"] = be
    return prof
