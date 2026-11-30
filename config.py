import logging
import requests
from flask import Blueprint, request, jsonify
import html as _html
import json
import time
import os
import re
import sys
import threading
import uuid

log = logging.getLogger(__name__)

_state_lock = threading.Lock()

config_bp = Blueprint('config', __name__)


def normalize_tag_overrides(raw):
    """Clean the user's pinned tags: {tag: 'like'|'dislike'|'ignore'}. Tags are
    comma-separated in the database, so a name with a comma can never match."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for tag, mode in raw.items():
        if not isinstance(tag, str) or mode not in ('like', 'dislike', 'ignore'):
            continue
        tag = tag.strip()
        if tag and ',' not in tag and len(tag) <= 100:
            out[tag] = mode
        if len(out) >= 500:
            break
    return out


def api_error(message, status=500, *, exc=None, log_label=None):
    """Return a JSON error response without leaking exception detail to the
    client. When `exc` is passed, the full exception (with traceback) is written
    to playdate.log server-side instead -- callers get a generic message.

    Use this for every route-level `except` handler rather than putting
    `str(e)` / a formatted exception into the response body (CodeQL
    py/stack-trace-exposure, and it's just good hygiene given CORS is enabled
    for the Steam help domain)."""
    if exc is not None:
        log.error("%s: %s", log_label or message, exc, exc_info=True)
    return jsonify({"status": "error", "message": message}), status

__version__ = "2026.10.9"
# Full tag this build came from (e.g. "1.6.5-beta.2"), overwritten by CI —
# __version__ above is always the bare X.Y.Z (stripped of any -beta/-rc
# suffix, since Inno Setup/display code assume that), so it alone can't tell
# two betas of the same base version apart. The update checker compares
# against this instead. Defaults to __version__ for local/source runs.
__build__ = __version__

# Versions are calendar versions (YYYY.M.N). From this one on, the update texts
# name the app by its new name (see base.html's _updateAppName), so an older
# install offered such a version can say so before it is installed.
RENAME_FROM_VERSION = "2026.11.0"
# PlayDate's last release points people to Zest, its successor (a separate app in its own repo). The repo page's README
# has the install steps for every OS (on a Mac the Terminal line: a Mac archive downloaded in a browser is blocked).
ZEST_URL = "https://github.com/RobbyRatpoison/zest-library-manager"
# First version whose per-user folders are named after the app (Zest) instead of PlayDate, and so the first
# that moves them (datadirs.py, installmove.py). Nothing moves on an older version; a newer release can raise
# this to hold the move back without touching the rename. PLAYDATE_FOLDER_MIGRATION=1 forces it, for testing.
FOLDER_MIGRATION_FROM_VERSION = "2026.11.0"

IN_FLATPAK = os.path.exists('/.flatpak-info')

if getattr(sys, 'frozen', False):
    BASE_DIR    = os.path.dirname(sys.executable)
    _BUNDLE_DIR = sys._MEIPASS
elif IN_FLATPAK:
    # /app is read-only at runtime; user data lives under XDG_DATA_HOME,
    # which Flatpak already isolates to ~/.var/app/<id>/data per-app.
    # PD_SRC_DIR: dev-only override to run from an rsync'd tree, skipping the
    # CI flatpak rebuild for app-code changes (see main.py for the full note).
    _BUNDLE_DIR = os.environ.get('PD_SRC_DIR') or '/app/share/playdate'
    BASE_DIR = os.path.join(
        os.environ.get('XDG_DATA_HOME', os.path.expanduser('~/.local/share')),
        'playdate')
    os.makedirs(BASE_DIR, exist_ok=True)
else:
    BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
    _BUNDLE_DIR = BASE_DIR

IS_PORTABLE = getattr(sys, 'frozen', False) and os.path.isfile(os.path.join(BASE_DIR, 'portable.txt'))

CONFIG_PATH = os.path.join(BASE_DIR, 'config.json')
STATE_PATH  = os.path.join(BASE_DIR, 'state.json')
THEME_PATH  = os.path.join(BASE_DIR, 'theme.json')

_gs_lock = threading.Lock()


def get_group_sources_path() -> str:
    """Return the group_sources JSON path for the active account."""
    cfg = load_config()
    steam_id = (cfg or {}).get('active_account', '')
    if steam_id:
        return os.path.join(BASE_DIR, f'group_sources_{steam_id}.json')
    return os.path.join(BASE_DIR, 'group_sources.json')


def load_group_sources() -> dict:
    """Load group_sources JSON for the active account. Returns empty structure if missing."""
    path = get_group_sources_path()
    try:
        if os.path.exists(path):
            with open(path) as f:
                return json.load(f)
    except Exception:
        pass
    return {'version': 1, 'sources': {}, 'assignments': {}}


def save_group_sources(data: dict):
    """Atomically save group_sources JSON for the active account."""
    path = get_group_sources_path()
    tmp = path + '.tmp'
    with _gs_lock:
        with open(tmp, 'w') as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)


def gs_is_protected(gs: dict, appid: int, group_name: str, excluding_source: str) -> bool:
    """Return True if any source other than excluding_source owns group_name on appid."""
    owners = gs.get('assignments', {}).get(str(appid), {}).get(group_name, [])
    return any(s != excluding_source for s in owners)


def gs_add_owner(gs: dict, appid: int, group_name: str, source_id: str):
    """Add source_id as owner of group_name on appid. No-op if already present."""
    game = gs.setdefault('assignments', {}).setdefault(str(appid), {})
    owners = game.setdefault(group_name, [])
    if source_id not in owners:
        owners.append(source_id)


def gs_remove_owner(gs: dict, appid: int, group_name: str, source_id: str):
    """Remove source_id as owner of group_name on appid. Cleans up empty entries."""
    assignments = gs.get('assignments', {})
    game = assignments.get(str(appid), {})
    owners = game.get(group_name, [])
    if source_id in owners:
        owners.remove(source_id)
    if not owners:
        game.pop(group_name, None)
    if not game:
        assignments.pop(str(appid), None)

DEFAULT_THEME = {
    # Backgrounds
    "--bg-page":          "#0e1419",
    "--bg-surface":       "#1b2838",
    "--bg-raised":        "#1a2332",
    "--bg-input":         "#101822",
    "--bg-card":          "#101822",
    "--bg-nav":           "#171a21",
    # Text
    "--text-primary":     "#c7d5e0",
    "--text-heading":     "#e2eaf0",
    "--text-secondary":   "#8f98a0",
    "--text-input":       "#ffffff",
    "--text-bright":      "#ffffff",
    # Accent
    "--accent":           "#66c0f4",
    "--on-accent":        "#0e1621",
    "--accent-positive":  "#5c7e10",
    # Borders
    "--border":           "#2a475e",
    # Status
    "--color-danger":     "#a32a2a",
    "--text-danger":      "#ff8080",
    "--color-warning":    "#c97c00",
    # Background
    "--bg-image-opacity": "1",
}

def load_theme():
    theme = dict(DEFAULT_THEME)
    if os.path.exists(THEME_PATH):
        try:
            with open(THEME_PATH, 'r') as f:
                saved = json.load(f)
            for k in DEFAULT_THEME:
                if k in saved:
                    theme[k] = saved[k]
        except Exception:
            pass
    return theme

def _write_theme_atomic(data):
    tmp = THEME_PATH + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f, indent=4)
    os.replace(tmp, THEME_PATH)

def save_theme(vars_dict):
    clean = {k: v for k, v in vars_dict.items() if k in DEFAULT_THEME}
    # Preserve any saved themes already in the file
    saved = {}
    if os.path.exists(THEME_PATH):
        try:
            with open(THEME_PATH, 'r') as f:
                existing = json.load(f)
            saved = existing.get('_saved', {})
        except Exception:
            pass
    if saved:
        clean['_saved'] = saved
    _write_theme_atomic(clean)

def load_saved_themes():
    if not os.path.exists(THEME_PATH):
        return {}
    try:
        with open(THEME_PATH, 'r') as f:
            data = json.load(f)
        return data.get('_saved', {})
    except Exception:
        return {}

def save_named_theme(name, vars_dict):
    clean = {k: v for k, v in vars_dict.items() if k in DEFAULT_THEME}
    saved = load_saved_themes()
    saved[name] = clean
    # Re-save the whole file preserving active theme
    active = load_theme()
    active['_saved'] = saved
    _write_theme_atomic(active)

def delete_named_theme(name):
    saved = load_saved_themes()
    saved.pop(name, None)
    active = load_theme()
    active['_saved'] = saved
    _write_theme_atomic(active)

def rename_named_theme(old_name, new_name):
    saved = load_saved_themes()
    if old_name not in saved:
        return False
    saved[new_name] = saved.pop(old_name)
    active = load_theme()
    active['_saved'] = saved
    _write_theme_atomic(active)
    return True

def _cond(column, value):
    return {"type": "condition", "column": column, "operator": "=", "value": value}

def _group(logic, *conds):
    return {"type": "group", "logic": logic, "items": list(conds)}

BUILTIN_FILTERS = {
    "all_games":     {"label": "All Games",               "where": "1=1",                                                    "group": "general"},
    "installed":     {"label": "Installed",               "where": "installed = 1",                                          "group": "general",
                      "tree": _group("AND", _cond("installed", "1"))},
    "not_installed": {"label": "Not Installed",           "where": "installed = 0",                                          "group": "general",
                      "tree": _group("AND", _cond("installed", "0"))},
    "not_beaten":    {"label": "Never Played / Unfinished", "where": "completion_status IN ('Never Played', 'Unfinished')",  "group": "general",
                      "tree": _group("OR", _cond("completion_status", "Never Played"), _cond("completion_status", "Unfinished"))},
    "beaten":        {"label": "Beaten / Completed",      "where": "completion_status IN ('Beaten', 'Completed')",           "group": "general",
                      "tree": _group("OR", _cond("completion_status", "Beaten"), _cond("completion_status", "Completed"))},
    # Individual completion statuses
    "never_played":  {"label": "Never Played",            "where": "completion_status = 'Never Played'",                    "group": "status",
                      "tree": _group("AND", _cond("completion_status", "Never Played"))},
    "unfinished":    {"label": "Unfinished",              "where": "completion_status = 'Unfinished'",                      "group": "status",
                      "tree": _group("AND", _cond("completion_status", "Unfinished"))},
    "beaten_only":   {"label": "Beaten",                  "where": "completion_status = 'Beaten'",                          "group": "status",
                      "tree": _group("AND", _cond("completion_status", "Beaten"))},
    "completed":     {"label": "Completed",               "where": "completion_status = 'Completed'",                       "group": "status",
                      "tree": _group("AND", _cond("completion_status", "Completed"))},
    "wont_play":     {"label": "Won't Play",              "where": "completion_status = 'Won''t Play'",                     "group": "status",
                      "tree": _group("AND", _cond("completion_status", "Won't Play"))},
    # Widget presets — no SQL
    "clock":            {"label": "Clock",                  "where": None},
    "completion_pie":   {"label": "Completion Chart",       "where": None},
    "achievement_pie":  {"label": "Achievement Chart",      "where": None},
}

DEFAULT_CARD_OUTLINES = {
    "enabled": {"library": True, "home": True, "pick6": True},
    "rules": [
        {"id": None, "label": "Completed",    "color": "#5BC0DE", "priority": 0,
         "filter": {"type": "preset", "preset_key": "completed"}},
        {"id": None, "label": "Beaten",       "color": "#5CB85C", "priority": 1,
         "filter": {"type": "preset", "preset_key": "beaten_only"}},
        {"id": None, "label": "Unfinished",   "color": "#F0AD4E", "priority": 2,
         "filter": {"type": "preset", "preset_key": "unfinished"}},
        {"id": None, "label": "Won't Play",   "color": "#D9534F", "priority": 3,
         "filter": {"type": "preset", "preset_key": "wont_play"}},
        {"id": None, "label": "Never Played", "color": "#EEEEEE", "priority": 4,
         "filter": {"type": "preset", "preset_key": "never_played"}},
    ]
}

# Corner badges for Library/Home/Pick 6 game cards. Unlike card outlines,
# 'installed' and 'platform' are fixed known columns (not arbitrary filter
# trees), so badge state is computed entirely client-side from data already
# present on every game object -- no server-side evaluation needed. Users can
# upload their own platform/installed icons (images.py's badge-icon routes,
# static/img/badges/); the "platform" slot also falls back to a bundled default
# badge per platform -- core ships static/img/platform/<platform>.png for Steam
# and every official plugin, and a plugin may override its own with a
# plugin.json "icon" (see plugins.platform_badge_defaults()).
DEFAULT_CARD_BADGES = {
    "enabled": {"library": True, "home": True, "pick6": True},
    "slots": {
        "top_left": None, "top_right": None,
        "bottom_left": None, "bottom_right": None,
    },
    # For the "platform" slot when no custom icon is uploaded for a platform:
    #   "default" -> the bundled default badge (falls to the text label if none)
    #   "label"   -> the platform's text label
    #   "none"    -> nothing
    "platform_fallback": "default",
    "scale": 1.0,  # size multiplier for every card badge (0.6-1.8); 1.0 == the 32px base
    "icons": {
        "installed": None,  # filename under static/img/badges/, or None if not uploaded
        "platform": {},     # {platform_id: filename}
    },
    # achievement_percent/review_score are text badges (no uploaded art): color
    # comes from whichever threshold band's "min" is the highest one <= the
    # game's value. Bands are sorted by min at render time, not stored sorted,
    # so band order here doesn't matter. A game with no achievement/review data
    # renders no badge at all rather than guessing a color for it.
    "achievement_percent": {
        "thresholds": [
            {"min": 0, "color": "#e74c3c"},
            {"min": 50, "color": "#f1c40f"},
            {"min": 90, "color": "#2ecc71"},
        ],
    },
    "review_score": {
        "mode": "weighted",  # "raw" (review_percentage) | "weighted" (weighted_percentage)
        "thresholds": [
            {"min": 0, "color": "#e74c3c"},
            {"min": 50, "color": "#f1c40f"},
            {"min": 80, "color": "#2ecc71"},
        ],
    },
    # hltb is a plain-duration text badge (fmtHours() formatting, default pill
    # color -- no thresholds, unlike achievement_percent/review_score). "mode"
    # picks which of the 3 raw columns (or a MIN/MAX across them) to show; see
    # index.py's SORT_COLUMNS for the same main/extras/completionist/min/max
    # split and library.py's _HLTB_MIN_EXPR/_HLTB_MAX_EXPR for the 0=unset rule
    # shared with this badge's client-side equivalent.
    "hltb": {
        "mode": "main",  # "main" | "extras" | "completionist" | "shortest" | "longest"
    },
}

# Which corner the game-card edit-pencil button sits in, and which pages show
# it at all -- was hardcoded to Library-only, top-right. Global corner choice
# (not per-page) so it's simple to reason about alongside card badges, which
# share the same 4 corners: whichever corner the edit button occupies is
# reserved and unavailable in the Card Badges modal, and vice versa --
# assigning either one to a corner evicts whatever the other had there.
DEFAULT_EDIT_BUTTON = {
    "corner": "top_right",
    "pages": {"library": True, "home": False, "pick6": False},
}


def resolve_outline_rule_where(rule, saved_filters, params):
    """Return a SQL WHERE string for a card outline rule, appending any bind values to params, or None if unresolvable."""
    f = rule.get('filter', {})
    ftype = f.get('type')
    if ftype == 'preset':
        entry = BUILTIN_FILTERS.get(f.get('preset_key', ''))
        if entry and entry.get('where'):
            return entry['where']
    elif ftype == 'saved':
        fid = f.get('filter_id')
        for name, sf in saved_filters.items():
            wrapped = sf if isinstance(sf, dict) and 'tree' in sf else {'tree': sf}
            if wrapped.get('id') == fid:
                from index import _filter_tree_to_sql
                return _filter_tree_to_sql(wrapped['tree'], params)
    elif ftype == 'custom':
        tree = f.get('tree')
        if tree:
            from index import _filter_tree_to_sql
            return _filter_tree_to_sql(tree, params)
    return None

DEFAULT_SHELVES = [
    {
        "id": "recently_added",
        "label": "RECENTLY ADDED",
        "preset": "not_beaten",
        "filter_key": "not_beaten",
        "custom_sql": None,
        "limit": 4,
        "row_height": 30,
        "col_width": 10,
        "split_group": "top_row",
        "sort_col": "date_added", "sort_dir": None,
        "dedup": True,
        "dedup_priority": 1,
        "visible": True
    },
    {
        "id": "clock",
        "label": "Clock [Widget]",
        "preset": "clock",
        "filter_key": "clock",
        "custom_sql": None,
        "limit": 0,
        "row_height": 30,
        "col_width": 2,
        "split_group": "top_row",
        "sort_col": None, "sort_dir": None,
        "dedup": False,
        "dedup_priority": 99,
        "visible": True
    },
    {
        "id": "recently_released",
        "label": "RECENTLY RELEASED",
        "preset": "not_beaten",
        "filter_key": "not_beaten",
        "custom_sql": None,
        "limit": 4,
        "row_height": 30,
        "col_width": 10,
        "split_group": "top_row",
        "sort_col": "release_date", "sort_dir": None,
        "dedup": True,
        "dedup_priority": 2,
        "visible": True
    },
    {
        "id": "installed",
        "label": "INSTALLED",
        "preset": "installed",
        "filter_key": "installed",
        "custom_sql": None,
        "limit": 7,
        "row_height": 38,
        "col_width": None,
        "split_group": None,
        "sort_col": "last_played", "sort_dir": None,
        "dedup": True,
        "dedup_priority": 0,
        "visible": True
    },
    {
        "id": "discovery",
        "label": "SHUFFLE",
        "preset": "not_beaten",
        "filter_key": "not_beaten",
        "custom_sql": None,
        "limit": 15,
        "row_height": 22,
        "col_width": None,
        "split_group": None,
        "sort_col": "RANDOM()", "sort_dir": None,
        "dedup": True,
        "dedup_priority": 3,
        "visible": True
    }
]

DEFAULT_STATE = {
    "startup_sync_plugins": [],
    "sort": "name",
    "order": "ASC",
    "saved_filters": {},
    "shelves": DEFAULT_SHELVES,
    "artwork_orientation": "vertical",
    "card_height": 200,
    "check_for_updates": True,
    "check_for_notifications": True,
    "beta_updates": False,
    "window_state": None,
    "hltb_match_threshold": 99,
    "group_by": None,
    "art_prefer_fit": True,   # artwork: right shape beats source order (images._download_preferring_fit)
    "ui_scale": 100,
    "auto_promote_unfinished": True,
    "auto_complete_on_100pct": True,
    "auto_downgrade_completed": True,
    "startup_page": "home",
    "renderer": "gtk",
    "evdev_gamepad": False,   # Linux/GTK: read the controller via evdev instead of the browser (see gamepad_reader.py)
    "tag_similarity_min_library_rate": 2.0,
    "tag_similarity_smoothing_k": 4,
    "tag_similarity_playtime_cap_hours": 60,
    "tag_similarity_overrides": {},   # {tag: "like" | "dislike" | "ignore"}, see database.apply_tag_overrides()
    "review_half_trust_count": 10,
    "pick6_staleness_cap_days": 730,
    "pick6_recency_cap_years": 10,
    "pick6_hltb_long_floor_hours": 10,
    "pick6_hltb_long_cap_hours": 110,
    "pick6_hltb_short_cap_hours": 10,
    # Curve exponents: signal = base ** exponent, where base is the 0-1 ramp the
    # matching cap/floor settings define. 1.0 is a straight line, below 1 rises
    # fast then flattens, above 1 stays low then climbs. Length defaults to 0.5
    # (the original square root).
    "pick6_staleness_curve": 1.0,
    "pick6_recency_curve": 1.0,
    "pick6_hltb_long_curve": 0.5,
    "pick6_hltb_short_curve": 0.5,
    "pick6_smart_tag_weight": 65,
    "gamepad_deadzone": 35,
    "gamepad_repeat_initial_ms": 400,
    "gamepad_repeat_rate_ms": 150,
}

def _current_renderer_display(state):
    """Which renderer is actually in effect right now, for the Settings
    checkbox's checked state. Source installs: state.json's own setting.
    Flatpak: the two renderers are separate app-IDs (see
    project_qtwebengine_rendering_investigation), so it's derived from which
    one is actually running, not a stored preference."""
    if not IN_FLATPAK:
        return state.get('renderer', 'gtk')
    from updater import _running_flatpak_app_id
    return 'qt' if _running_flatpak_app_id().endswith('.Qt') else 'gtk'


def evdev_gamepad_available(state=None):
    """True when the Gamepad settings should offer "Read controller directly": Linux, not a Steam Deck
    session (which always reads evdev), and not the Qt renderer (Chromium's own gamepad layer is fine,
    and the reader's GLib main-loop hand-off only works under GTK)."""
    if sys.platform != 'linux' or _is_steam_deck_session():
        return False
    return _current_renderer_display(state if state is not None else load_state()) != 'qt'


def qt_renderer_relevant():
    """True only for the NVIDIA-proprietary-driver + Wayland combination the
    Qt/QtWebEngine renderer option exists to fix. Gates the "you probably
    want this" hint (base.html's library-page nudge), not whether the
    toggle itself is shown at all -- see qt_renderer_available() for that.
    """
    if sys.platform != 'linux':
        return False
    return bool(os.environ.get('WAYLAND_DISPLAY')) and os.path.exists('/proc/driver/nvidia/version')


def qt_renderer_available():
    """True whenever the Advanced modal's renderer toggle should be shown at
    all: any Linux session except a real Steam Deck one. Deck is excluded
    for a functional reason, not a cosmetic one -- Qt's event loop starves
    the GLib.idle_add() call the Deck's evdev gamepad reader depends on, so
    main.py's _WANT_QT resolution unconditionally forces GTK back on for a
    real Deck session regardless of this setting. Showing the toggle there
    would only let someone trigger a pointless ~250MB download for a
    setting that can never actually take effect, and leave a checkbox stuck
    showing "on" with nothing to show for it after a restart.
    """
    if sys.platform != 'linux':
        return False
    return not _is_steam_deck_session()

def validate_steam_creds(api_key, steam_id):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }

    url = f"http://api.steampowered.com/ISteamUser/GetPlayerSummaries/v0002/?key={api_key}&steamids={steam_id}"

    try:
        response = requests.get(url, headers=headers, timeout=5)

        if response.status_code == 403:
            return False, "Invalid API Key (403 Forbidden)"

        response.raise_for_status()
        data = response.json()

        players = data.get('response', {}).get('players', [])
        if not players:
            return False, "API Key is valid, but Steam ID was not found."

        return True, "Valid"

    except Exception as e:
        log.warning("validate_steam_creds: %s", e)
        return False, "Connection failed — check your internet connection and try again."

def resolve_vanity_url(api_key, steam_id):
    if steam_id.isdigit():
        return steam_id

    url = f"http://api.steampowered.com/ISteamUser/ResolveVanityURL/v0001/?key={api_key}&vanityurl={steam_id}"
    try:
        response = requests.get(url).json()
        if response.get('response', {}).get('success') == 1:
            return response['response']['steamid']
    except Exception:
        pass
    return steam_id

def _active_platform_priority(state):
    """Return platform_priority for platforms that exist in the DB.

    Starts from the user-saved order (falling back to the dynamic default),
    then appends any DB-present platforms not yet in the list so newly
    installed plugins show up without requiring a manual save.
    """
    try:
        from plugins import get_platform_priority
        default = get_platform_priority()
    except Exception:
        from database import PLATFORM_PRIORITY_DEFAULT
        default = PLATFORM_PRIORITY_DEFAULT
    priority = state.get('platform_priority') or default
    try:
        from database import get_db
        db = get_db()
        rows = db.execute("SELECT DISTINCT platform AS p FROM games").fetchall()
        db.close()
        present = {r['p'] for r in rows}
        ordered = [p for p in priority if p in present]
        for p in default:
            if p in present and p not in ordered:
                ordered.append(p)
        return ordered
    except Exception:
        return priority


@config_bp.app_context_processor
def inject_config_status():
    config = load_config()
    config_exists = config is not None
    config = config or {}
    active_id = config.get('active_account')
    accounts  = config.get('accounts', {})
    active    = accounts.get(active_id, {})
    needs_config = not config_exists or not active_id or active_id not in accounts
    state = load_state()
    accounts_list = [
        {**v, 'active': k == active_id}
        for k, v in accounts.items()
    ]
    return dict(
        config_exists=config_exists,
        needs_config=needs_config,
        existing_steam_id=active.get('steam_id', ''),
        existing_api_key=active.get('api_key', ''),
        existing_sgdb_key=config.get('sgdb_key', ''),
        existing_sg_username=(active.get('sg_username') or config.get('sg_username') or ''),
        accounts_list=accounts_list,
        active_steam_id=active_id or '',
        initial_fullscreen=state.get('fullscreen', False),
        gamepad_enabled=state.get('gamepad_enabled', True),
        gamepad_suppress_on_launch=state.get('gamepad_suppress_on_launch', True),
        button_remaps=state.get('button_remaps', {}),
        gamepad_layouts=normalize_gamepad_layouts(state.get('gamepad_layouts', {})),
        hltb_match_threshold=state.get('hltb_match_threshold', 99),
        hide_duplicates=state.get('hide_duplicates', True),
        card_click_rules=normalize_card_click_rules(state['card_click_rules']) if 'card_click_rules' in state else DEFAULT_CARD_CLICK_RULES,
        hover_tooltip=state.get('hover_tooltip', DEFAULT_HOVER_TIP),
        art_source_prefs=state.get('art_source_prefs', {}),
        art_prefer_fit=bool(state.get('art_prefer_fit', True)),
        ui_scale=state.get('ui_scale', 100),
        auto_promote_unfinished=state.get('auto_promote_unfinished', True),
        auto_complete_on_100pct=state.get('auto_complete_on_100pct', True),
        auto_downgrade_completed=state.get('auto_downgrade_completed', True),
        startup_page=state.get('startup_page', 'home'),
        tag_similarity_min_library_rate=state.get('tag_similarity_min_library_rate', 2.0),
        tag_similarity_smoothing_k=state.get('tag_similarity_smoothing_k', 4),
        tag_similarity_playtime_cap_hours=state.get('tag_similarity_playtime_cap_hours', 60),
        tag_similarity_overrides=normalize_tag_overrides(state.get('tag_similarity_overrides')),
        review_half_trust_count=state.get('review_half_trust_count', 10),
        pick6_staleness_cap_days=state.get('pick6_staleness_cap_days', 730),
        pick6_recency_cap_years=state.get('pick6_recency_cap_years', 10),
        pick6_hltb_long_floor_hours=state.get('pick6_hltb_long_floor_hours', 10),
        pick6_hltb_long_cap_hours=state.get('pick6_hltb_long_cap_hours', 110),
        pick6_hltb_short_cap_hours=state.get('pick6_hltb_short_cap_hours', 10),
        pick6_staleness_curve=state.get('pick6_staleness_curve', 1.0),
        pick6_recency_curve=state.get('pick6_recency_curve', 1.0),
        pick6_hltb_long_curve=state.get('pick6_hltb_long_curve', 0.5),
        pick6_hltb_short_curve=state.get('pick6_hltb_short_curve', 0.5),
        pick6_smart_tag_weight=state.get('pick6_smart_tag_weight', 65),
        gamepad_deadzone=state.get('gamepad_deadzone', 35),
        gamepad_repeat_initial_ms=state.get('gamepad_repeat_initial_ms', 400),
        gamepad_repeat_rate_ms=state.get('gamepad_repeat_rate_ms', 150),
        platform_priority=_active_platform_priority(state),
        app_version=__build__,
        rename_from=RENAME_FROM_VERSION,
        zest_url=ZEST_URL,
        zest_notice_seen=config.get('zest_notice_seen', False),
        zest_auto_install=_zest_auto_install(),
        tutorial_seen=config.get('tutorial_seen', False),
        steam_deck_session=_is_steam_deck_session(),
        evdev_gamepad_available=evdev_gamepad_available(state),
        evdev_gamepad=bool(state.get('evdev_gamepad', False)),
        evdev_pad_active=os.environ.get('PLAYDATE_EVDEV_PAD') == '1',
        renderer=_current_renderer_display(state),
        qt_renderer_relevant=qt_renderer_relevant(),
        qt_renderer_available=qt_renderer_available(),
        qt_renderer_hint_seen=config.get('qt_renderer_hint_seen', False),
        in_flatpak=IN_FLATPAK,
    )


def _is_steam_deck_session():
    """
    True when PlayDate was launched as a Steam shortcut on a Steam Deck
    (Game Mode or Big Picture). There, WebKitGTK's own gamepad support
    grabs the built-in controller's hidraw node at startup, disables its
    firmware lizard-mode emulation and fights Steam Input over it (doubled
    / dropped input in the Steam overlay and library). On this path the
    hidraw node is blocked (flatpak/libnohidraw.c), input.js never touches
    the Gamepad API, and gamepad_reader.py reads Steam's virtual pad via
    evdev instead. `SteamDeck` and `SteamAppId` are both set by Steam in
    the launched process env; `PD_FORCE_DECK_SESSION=1` forces it for
    testing off-Deck.
    """
    if os.environ.get('PD_FORCE_DECK_SESSION') == '1':
        return True
    return os.environ.get('SteamDeck') == '1' and bool(os.environ.get('SteamAppId'))

# One process, many threads (populate, page loads, plugin syncs): every read and write of config.json goes through
# this lock, and a write goes to its own temp file and is swapped in whole, so a reader never sees a half-written file.
_CONFIG_LOCK = threading.RLock()

def load_config():
    with _CONFIG_LOCK:
        if is_configured():
            with open(CONFIG_PATH, 'r') as f:
                return json.load(f)
        return None

def is_configured():
    return os.path.exists(CONFIG_PATH)

def _save_config_data(data):
    import tempfile
    with _CONFIG_LOCK:
        fd, tmp = tempfile.mkstemp(prefix='config.', suffix='.tmp', dir=os.path.dirname(CONFIG_PATH))
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump(data, f, indent=4)
                f.flush()
                os.fsync(f.fileno())
            for attempt in range(10):
                try:
                    os.replace(tmp, CONFIG_PATH)
                    break
                except PermissionError:
                    # Windows: another process (antivirus, backup) has the file open for a moment
                    if attempt == 9:
                        raise
                    time.sleep(0.05)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

def save_config_data(data):
    """Public wrapper around the atomic config writer for other modules."""
    _save_config_data(data)

def get_active_account():
    """Returns the active account dict {steam_id, api_key, label}, or None."""
    config = load_config()
    if not config:
        return None
    active_id = config.get('active_account', '')
    return config.get('accounts', {}).get(active_id)


def get_sg_username() -> str:
    """The SteamGifts username for the active account.

    Preferred storage is per-account (accounts[<id>]['sg_username']) so a
    shared PC with two Steam accounts tracks two SG identities; falls back to
    a legacy top-level 'sg_username' key (older configs / restored backups).
    """
    cfg = load_config() or {}
    active_id = cfg.get('active_account', '')
    acct = cfg.get('accounts', {}).get(active_id) or {}
    return (acct.get('sg_username') or cfg.get('sg_username') or '').strip()


def normalize_sg_username():
    """Idempotent migration, safe to run every startup and after a backup
    restore: fold a legacy top-level 'sg_username' into the active account,
    then drop the top-level key. Not version-gated — a restored old config
    just re-heals for whichever account is active at restore time."""
    cfg = load_config()
    if not cfg:
        return
    top = (cfg.get('sg_username') or '').strip()
    if not top:
        return
    active_id = cfg.get('active_account', '')
    acct = cfg.get('accounts', {}).get(active_id)
    if acct is not None and not (acct.get('sg_username') or '').strip():
        acct['sg_username'] = top
    cfg.pop('sg_username', None)
    _save_config_data(cfg)

def get_active_db_path():
    config = load_config()
    if config:
        active_id = config.get('active_account', '')
        if active_id:
            return os.path.join(BASE_DIR, f'games_{active_id}.db')
    return os.path.join(BASE_DIR, 'games_default.db')

@config_bp.route('/api/detect-steam-id')
def detect_steam_id_route():
    from utils import detect_steam_id
    accounts = detect_steam_id()
    if not accounts:
        return jsonify({"status": "not_found"})
    if len(accounts) == 1:
        return jsonify({"status": "success", "steam_id": accounts[0]['steam_id'], "name": accounts[0]['name']})
    return jsonify({"status": "multiple", "accounts": accounts})


@config_bp.route('/save-config', methods=['POST'])
def save_config():
    data       = request.json
    api_key    = (data.get('api_key')  or '').strip()
    raw_id     = (data.get('steam_id') or '').strip()
    sgdb_key   = data.get('sgdb_key')   # None means "don't touch"
    label      = (data.get('label')    or '').strip()
    set_active = bool(data.get('_set_active', False))

    # Load existing multi-account config or start fresh
    if is_configured():
        config_data = load_config()
        if 'accounts' not in config_data:
            config_data = {'active_account': None, 'sgdb_key': config_data.get('sgdb_key', ''), 'accounts': {}}
    else:
        config_data = {'active_account': None, 'sgdb_key': '', 'accounts': {}}

    # sgdb_key-only update (no steam_id required)
    if sgdb_key is not None and not raw_id:
        config_data['sgdb_key'] = sgdb_key.strip()
        _save_config_data(config_data)
        return jsonify({"status": "success"})

    if not raw_id:
        return jsonify({"status": "error", "message": "Steam ID is required."}), 400

    if api_key:
        resolved_id = resolve_vanity_url(api_key, raw_id)
        is_valid, message = validate_steam_creds(api_key, resolved_id)
        if not is_valid:
            return jsonify({"status": "error", "message": message}), 400
    else:
        if not raw_id.isdigit():
            return jsonify({"status": "error", "message": "A numeric SteamID64 is required when no API key is provided. Vanity names can only be resolved with an API key."}), 400
        resolved_id = raw_id

    if sgdb_key is not None:
        config_data['sgdb_key'] = sgdb_key.strip()

    is_new = resolved_id not in config_data['accounts']
    existing_account = config_data['accounts'].get(resolved_id, {})
    config_data['accounts'][resolved_id] = {
        'steam_id': resolved_id,
        'api_key':  api_key,
        'label':    label or existing_account.get('label', resolved_id),
    }

    # Switch to this account when: it's new, explicitly requested, updating current active, or no active set
    if is_new or set_active or config_data.get('active_account') == resolved_id or not config_data.get('active_account'):
        config_data['active_account'] = resolved_id

    _save_config_data(config_data)
    return jsonify({"status": "success"})

def get_default_shelves():
    import copy
    return copy.deepcopy(DEFAULT_SHELVES)

def _write_state_atomic(state):
    """Write state to a temp file then rename — prevents corruption on crash mid-write."""
    tmp = STATE_PATH + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f, indent=4)
    os.replace(tmp, STATE_PATH)

def create_state(force=False):
    """Creates state.json with defaults if it doesn't exist. Caller must hold _state_lock."""
    if not os.path.exists(STATE_PATH) or force:
        import copy
        state = copy.deepcopy(DEFAULT_STATE)
        _write_state_atomic(state)
        return state
    return _load_state_unlocked()

def _load_state_unlocked():
    """Read and migrate state from disk. Caller must hold _state_lock."""
    if not os.path.exists(STATE_PATH):
        return create_state()
    with open(STATE_PATH, 'r') as f:
        try:
            state = json.load(f)
        except json.JSONDecodeError:
            return create_state(force=True)
    dirty = False
    for key, val in [('artwork_orientation', 'vertical'), ('card_height', 200), ('hide_duplicates', True)]:
        if key not in state:
            state[key] = val
            dirty = True
    if 'shelves' not in state:
        state['shelves'] = get_default_shelves()
        dirty = True

    # Migrate raw per-shelf custom_sql -> filter_tree. The visual filter builder
    # now owns "Custom Filter" for shelves; its Advanced mode still exposes a raw
    # WHERE clause, which serialises as tree.custom_sql.
    for _shelf in state.get('shelves') or []:
        _cs = (_shelf.get('custom_sql') or '').strip()
        if _cs and not _shelf.get('filter_tree'):
            _shelf['filter_tree'] = {'type': 'group', 'logic': 'AND', 'items': [], 'custom_sql': _cs}
            _shelf['filter_key'] = '__tree__'
            _shelf.pop('custom_sql', None)
            dirty = True

    # Migrate hover_tooltip {enabled, home, fields} -> per-page {library, home, pick6, fields}
    if isinstance(state.get('hover_tooltip'), dict) and 'library' not in state['hover_tooltip']:
        state['hover_tooltip'] = normalize_hover_tip(state['hover_tooltip'])
        dirty = True

    # require_double_click_launch -> card_click_rules. Keyed on state.json alone and
    # idempotent (an old backup carrying the legacy key can be restored at any time):
    # the legacy key is migrated only when no rules exist yet, and dropped either way.
    if 'require_double_click_launch' in state:
        if 'card_click_rules' not in state:
            state['card_click_rules'] = [dict(r) for r in DEFAULT_CARD_CLICK_RULES]
            if state['require_double_click_launch']:
                state['card_click_rules'][0]['click'] = 'double'
        del state['require_double_click_launch']
        dirty = True

    # Migrate saved filters: wrap bare trees as {id, tree} and assign missing UUIDs
    saved = state.get('saved_filters', {})
    for name, val in list(saved.items()):
        if not isinstance(val, dict) or 'tree' not in val:
            saved[name] = {'id': str(uuid.uuid4()), 'tree': val}
            dirty = True
        elif not val.get('id'):
            val['id'] = str(uuid.uuid4())
            dirty = True

    # Trim pagywosg_verified to library appids only — removes non-owned games stored by older builds
    def _pv_bloated(tree):
        return isinstance(tree, dict) and len(tree.get('pagywosg_verified') or {}) > 200

    _needs_pv_trim = _pv_bloated(state.get('filter_tree') or {}) or any(
        _pv_bloated(sf.get('tree') if isinstance(sf, dict) else sf)
        for sf in state.get('saved_filters', {}).values()
    )
    if _needs_pv_trim:
        try:
            from database import get_db as _get_db_cfg
            _db_cfg = _get_db_cfg()
            _lib_ids = {str(r[0]) for r in _db_cfg.execute("SELECT appid FROM games").fetchall()}
            _db_cfg.close()

            def _trim_pv(tree):
                pv = tree.get('pagywosg_verified') if isinstance(tree, dict) else None
                if not pv:
                    return tree, False
                trimmed = {k: v for k, v in pv.items() if k in _lib_ids}
                if len(trimmed) == len(pv):
                    return tree, False
                return {**tree, 'pagywosg_verified': trimmed}, True

            ft = state.get('filter_tree')
            if ft:
                ft2, ch = _trim_pv(ft)
                if ch:
                    state['filter_tree'] = ft2
                    dirty = True

            for _sname, _sf in list(state.get('saved_filters', {}).items()):
                _tree = _sf.get('tree') if isinstance(_sf, dict) else _sf
                if isinstance(_tree, dict):
                    _tree2, _ch = _trim_pv(_tree)
                    if _ch:
                        state['saved_filters'][_sname] = {**_sf, 'tree': _tree2}
                        dirty = True
        except Exception:
            pass  # Skip if DB not ready yet; will retry on next load

    # Compact pagywosg_verified and appid_list_ref in saved filters
    for _sname, _sf in list(state.get('saved_filters', {}).items()):
        _stree = _sf.get('tree') if isinstance(_sf, dict) and 'tree' in _sf else None
        if _stree:
            _stree2 = _compact_tree_pv(_compact_appid_list_refs(_stree))
            if _stree2 is not _stree:
                state['saved_filters'][_sname] = {**_sf, 'tree': _stree2}
                dirty = True

    # Lift duplicate _c id lists to shared storage
    if _compact_shared_ids(state):
        dirty = True

    # Replace full filter_tree with a saved_filter sentinel when it duplicates a saved filter
    ft = state.get('filter_tree')
    if isinstance(ft, dict) and 'saved_filter' not in ft:
        for _sname, _sf in state.get('saved_filters', {}).items():
            _stree = _sf.get('tree') if isinstance(_sf, dict) and 'tree' in _sf else _sf
            if isinstance(_stree, dict) and ft == _stree:
                state['filter_tree'] = {'saved_filter': _sname}
                dirty = True
                break

    # Seed card_outlines with defaults on first run
    if 'card_outlines' not in state:
        import copy
        outline_defaults = copy.deepcopy(DEFAULT_CARD_OUTLINES)
        for rule in outline_defaults['rules']:
            rule['id'] = str(uuid.uuid4())
        state['card_outlines'] = outline_defaults
        dirty = True

    # Seed card_badges with defaults on first run
    if 'card_badges' not in state:
        import copy
        state['card_badges'] = copy.deepcopy(DEFAULT_CARD_BADGES)
        dirty = True

    # Backfill achievement_percent/review_score onto card_badges dicts that
    # predate those features (added after card_badges itself, so the "not in
    # state" seed above won't touch an install that already has card_badges).
    for _cb_key in ('achievement_percent', 'review_score', 'hltb'):
        if _cb_key not in state['card_badges']:
            import copy
            state['card_badges'][_cb_key] = copy.deepcopy(DEFAULT_CARD_BADGES[_cb_key])
            dirty = True

    # One-time: the "platform" badge slot used to fall back to a text label; it
    # now falls back to a bundled default icon. Move installs still on the old
    # implicit "label" default over to "default" once, leaving a marker so a
    # user who then deliberately re-picks "label" isn't flipped back. "none" is
    # left alone -- that's an explicit "keep it clean" choice.
    if not state['card_badges'].get('_default_fallback_migrated'):
        if state['card_badges'].get('platform_fallback') == 'label':
            state['card_badges']['platform_fallback'] = 'default'
        state['card_badges']['_default_fallback_migrated'] = True
        dirty = True

    # Badge scale factor (added after card_badges; backfill for older installs).
    if 'scale' not in state['card_badges']:
        state['card_badges']['scale'] = DEFAULT_CARD_BADGES['scale']
        dirty = True

    # Seed edit_button with defaults on first run
    if 'edit_button' not in state:
        import copy
        state['edit_button'] = copy.deepcopy(DEFAULT_EDIT_BUTTON)
        dirty = True

    # Migrate the old combined hltb_min sort: DESC used to mean "longest to
    # 100%" (it ran a MAX expression), now hltb_min always means shortest and
    # that behavior lives under the new hltb_max option. ASC's meaning is
    # unchanged, so only DESC selections need rewriting.
    if state.get('sort') == 'hltb_min' and state.get('order') == 'DESC':
        state['sort'] = 'hltb_max'
        dirty = True
    for _shelf in state.get('shelves', []):
        if isinstance(_shelf, dict) and _shelf.get('sort_col') == 'hltb_min' and (_shelf.get('sort_dir') or 'DESC') == 'DESC':
            _shelf['sort_col'] = 'hltb_max'
            dirty = True

    if dirty:
        _write_state_atomic(state)
    return state

def _compact_pv(pv):
    """Compact pagywosg_verified by grouping appids with identical entry lists under _c key."""
    if not isinstance(pv, dict) or '_c' in pv or len(pv) < 5:
        return pv
    by_sig = {}
    for appid, entries in pv.items():
        sig = json.dumps(sorted(entries, key=lambda e: json.dumps(e, sort_keys=True)), sort_keys=True, separators=(',', ':'))
        if sig not in by_sig:
            by_sig[sig] = {'entries': entries, 'appids': []}
        by_sig[sig]['appids'].append(appid)
    compact = []
    flat = {}
    for sig, group in by_sig.items():
        if len(group['appids']) >= 5:
            compact.append({'e': group['entries'], 'ids': sorted(int(a) for a in group['appids'])})
        else:
            for appid in group['appids']:
                flat[appid] = pv[appid]
    if not compact:
        return pv
    return {**flat, '_c': compact}


def _expand_pv(pv, shared_ids=None):
    """Expand compact pagywosg_verified back to a flat {appid_str: entries} dict.
    shared_ids: optional {key: [ids]} from state['_shared_ids'] for resolving 'r' refs."""
    if not isinstance(pv, dict) or '_c' not in pv:
        return pv
    result = {k: v for k, v in pv.items() if k != '_c'}
    for group in pv['_c']:
        entries = group['e']
        ids = (shared_ids or {}).get(group['r']) if 'r' in group else group.get('ids', [])
        for appid in (ids or []):
            key = str(appid)
            existing = result.get(key)
            if existing:
                result[key] = existing + [e for e in entries if e not in existing]
            else:
                result[key] = entries
    return result


_SOURCE_NAMES = {
    'icaio_ga': 'icaio GA matches',
    'icaio_wl': 'icaio wishlist matches',
}

def _name_for_ids(ids):
    """Return a descriptive key for an id list by matching against supplement sources."""
    id_set = frozenset(ids)
    for source, source_ids in _get_supplement_source_appids().items():
        if source_ids and id_set <= source_ids:
            return _SOURCE_NAMES.get(source, source)
    return None


def _compact_shared_ids(state):
    """Lift duplicate _c id lists across saved filters into state['_shared_ids'].
    Returns True if state was modified."""
    dirty = False
    # Collect all _c groups with inline ids lists across all saved filter trees
    all_groups = []
    for sf in state.get('saved_filters', {}).values():
        tree = sf.get('tree') if isinstance(sf, dict) and 'tree' in sf else None
        pv = tree.get('pagywosg_verified') if isinstance(tree, dict) else None
        if not isinstance(pv, dict):
            continue
        for group in pv.get('_c', []):
            if 'ids' in group:
                all_groups.append(group)

    # Find lists appearing more than once
    sig_to_ids = {}
    sig_counts = {}
    for group in all_groups:
        sig = json.dumps(group['ids'], separators=(',', ':'))
        sig_to_ids[sig] = group['ids']
        sig_counts[sig] = sig_counts.get(sig, 0) + 1

    shared_sigs = {sig for sig, count in sig_counts.items() if count > 1}
    if not shared_sigs:
        return False

    existing = state.get('_shared_ids', {})
    # Build reverse map: sig -> existing key
    existing_by_sig = {json.dumps(ids, separators=(',', ':')): key for key, ids in existing.items()}

    for group in all_groups:
        sig = json.dumps(group['ids'], separators=(',', ':'))
        if sig not in shared_sigs:
            continue
        # Reuse existing key or assign a new descriptive one
        key = existing_by_sig.get(sig) or _name_for_ids(group['ids']) or f"s{len(existing)}"
        if key not in existing or existing[key] != group['ids']:
            existing = {**existing, key: group['ids']}
            existing_by_sig[sig] = key
            dirty = True
        group.pop('ids')
        group['r'] = key
        dirty = True

    if dirty:
        state['_shared_ids'] = existing
    return dirty


def _compact_tree_pv(tree):
    """Compact pagywosg_verified inside a filter tree dict, if present."""
    if not isinstance(tree, dict) or 'pagywosg_verified' not in tree:
        return tree
    pv2 = _compact_pv(tree['pagywosg_verified'])
    return tree if pv2 is tree['pagywosg_verified'] else {**tree, 'pagywosg_verified': pv2}


_supplement_appids_cache = None  # {source: frozenset(appids)}

def _get_supplement_source_appids():
    """Return cached {source_key: frozenset} for known supplement appid lists."""
    global _supplement_appids_cache
    if _supplement_appids_cache is not None:
        return _supplement_appids_cache
    result = {}
    try:
        path = os.path.join(BASE_DIR, 'pagywosg_supplement.json')
        with open(path) as f:
            sup = json.load(f)
        result['icaio_ga'] = frozenset(g['appid'] for g in sup.get('icaio_giveaways', []))
        result['icaio_wl'] = frozenset(int(k) for k in sup.get('icaio_wishlist', {}))
    except Exception:
        pass
    _supplement_appids_cache = result
    return result


def _compact_appid_list_refs(tree):
    """Replace auto appid_list nodes with appid_list_ref when appids are a subset of a supplement source."""
    if not isinstance(tree, dict):
        return tree
    if tree.get('type') == 'appid_list' and tree.get('auto'):
        node_ids = frozenset(a for a in tree.get('appids', []) if isinstance(a, int))
        for source, source_ids in _get_supplement_source_appids().items():
            if source_ids and node_ids <= source_ids:
                return {'type': 'appid_list_ref', 'label': tree.get('label', ''), 'source': source}
    if tree.get('type') == 'group':
        new_items = [_compact_appid_list_refs(item) for item in tree.get('items', [])]
        if new_items != tree.get('items', []):
            return {**tree, 'items': new_items}
    return tree


def _expand_appid_list_refs(tree):
    """Replace appid_list_ref nodes with full appid_list nodes using supplement data.
    Used before sending saved filter trees to the browser."""
    if not isinstance(tree, dict):
        return tree
    if tree.get('type') == 'appid_list_ref':
        source = tree.get('source', '')
        appids = sorted(_get_supplement_source_appids().get(source, frozenset()))
        return {'type': 'appid_list', 'appids': appids, 'label': tree.get('label', ''), 'auto': True}
    if tree.get('type') == 'group':
        new_items = [_expand_appid_list_refs(item) for item in tree.get('items', [])]
        if new_items != tree.get('items', []):
            return {**tree, 'items': new_items}
    return tree


def _expand_tree_pv(tree):
    """Expand compact pagywosg_verified inside a filter tree dict, if present."""
    if not isinstance(tree, dict) or 'pagywosg_verified' not in tree:
        return tree
    pv2 = _expand_pv(tree['pagywosg_verified'])
    return tree if pv2 is tree['pagywosg_verified'] else {**tree, 'pagywosg_verified': pv2}


def _expand_tree_pv_with_shared(tree, shared_ids):
    """Expand compact pagywosg_verified (including shared-id refs) inside a filter tree dict."""
    if not isinstance(tree, dict) or 'pagywosg_verified' not in tree:
        return tree
    pv2 = _expand_pv(tree['pagywosg_verified'], shared_ids)
    return tree if pv2 is tree['pagywosg_verified'] else {**tree, 'pagywosg_verified': pv2}


def resolve_active_filter_tree(state):
    """Resolve a {saved_filter: name} sentinel to the actual tree, or return tree as-is.
    Always expands compact pagywosg_verified and appid_list_ref nodes before returning."""
    shared_ids = state.get('_shared_ids', {})
    ft = state.get('filter_tree')
    if isinstance(ft, dict) and 'saved_filter' in ft:
        name = ft['saved_filter']
        sf = state.get('saved_filters', {}).get(name)
        if sf:
            tree = sf.get('tree') if isinstance(sf, dict) and 'tree' in sf else sf
            return _expand_appid_list_refs(_expand_tree_pv_with_shared(tree, shared_ids))
        return None  # referenced filter was deleted/renamed
    return _expand_appid_list_refs(_expand_tree_pv_with_shared(ft, shared_ids))


def load_state():
    """Loads the current state or creates it if missing."""
    with _state_lock:
        return _load_state_unlocked()

# Fields the optional library-card hover tooltip can show (order = display order).
HOVER_TIP_FIELDS = ('cover_alt', 'description', 'playtime', 'hltb', 'last_played', 'date_added',
                    'release_date', 'platform', 'community_score', 'metacritic',
                    'developers', 'publishers')
DEFAULT_HOVER_TIP = {'library': False, 'home': False, 'pick6': False, 'fields': list(HOVER_TIP_FIELDS)}

# Mouse actions on a game card: a list of {button, click, action} rules (see card_actions.js).
# The defaults reproduce the behavior from before the rules existed.
CARD_CLICK_BUTTONS = ('left', 'middle', 'right', 'back', 'forward')
CARD_CLICK_TYPES = ('single', 'double')
CARD_CLICK_ACTIONS = ('launch', 'tooltip', 'context_menu', 'store', 'open_folder', 'edit',
                      'achievements', 'community_hub', 'none')
DEFAULT_CARD_CLICK_RULES = [
    {'button': 'left',  'click': 'single', 'action': 'launch'},
    {'button': 'right', 'click': 'single', 'action': 'context_menu'},
]


# A controller's saved gamepad layout (gamepad_layout.js): {controller id: {kind, map?, style?, shape?, names?}}.
# kind 'auto' is the default and is never stored, 'standard' leaves the pad as the browser reports
# it, 'map' is an SDL mapping string (a database entry, or one a user built in the wizard).
GAMEPAD_LAYOUT_KINDS = ('standard', 'map')
GAMEPAD_LABEL_STYLES = ('xbox', 'ps', 'nintendo', 'other')
# The body outline of the controller drawing (gamepad_wizard.js BODIES) and the kinds of part placed on it.
GAMEPAD_SHAPES = ('xbox', 'ps', 'retro', 'wide', 'box', 'n64', 'blank')
GAMEPAD_PART_TYPES = ('dpad', 'stick', 'face', 'shoulder', 'trigger', 'center', 'other')
GAMEPAD_MAX_PARTS = 40
_GAMEPAD_MAP_RE = re.compile(r'^[a-z0-9:,.+~_-]{1,1000}$')


def normalize_gamepad_parts(parts):
    """The controls placed on a controller drawing, in the 400x244 viewBox: [{type, x, y, role?, label?, raw?}].
    Valid parts only, at most GAMEPAD_MAX_PARTS, one d-pad and two sticks."""
    out, count = [], {}
    for p in parts if isinstance(parts, list) else []:
        if len(out) >= GAMEPAD_MAX_PARTS:
            break
        if not (isinstance(p, dict) and p.get('type') in GAMEPAD_PART_TYPES):
            continue
        x, y = p.get('x'), p.get('y')
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 400 for v in (x,)) \
                or not (isinstance(y, (int, float)) and not isinstance(y, bool) and 0 <= y <= 244):
            continue
        t = p['type']
        if count.get(t, 0) >= {'dpad': 1, 'stick': 2}.get(t, GAMEPAD_MAX_PARTS):
            continue
        count[t] = count.get(t, 0) + 1
        clean = {'type': t, 'x': round(x), 'y': round(y)}
        if p.get('role') in ('a', 'b', 'x', 'y') and t == 'face':
            clean['role'] = p['role']
        label = p.get('label')
        if isinstance(label, str) and label.strip() and len(label.strip()) <= 12 and label.isprintable():
            clean['label'] = label.strip()
        raw = p.get('raw')
        if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= 255:
            clean['raw'] = raw
        out.append(clean)
    return out


def normalize_gamepad_layouts(layouts):
    """Valid entries only, at most 64 controllers."""
    out = {}
    for pad_id, rec in (layouts.items() if isinstance(layouts, dict) else []):
        if not (isinstance(pad_id, str) and 0 < len(pad_id) <= 200 and isinstance(rec, dict)):
            continue
        clean = {}
        if rec.get('kind') in GAMEPAD_LAYOUT_KINDS:
            clean['kind'] = rec['kind']
            if rec['kind'] == 'map':
                if not (isinstance(rec.get('map'), str) and _GAMEPAD_MAP_RE.match(rec['map'])):
                    continue
                clean['map'] = rec['map']
        if rec.get('style') in GAMEPAD_LABEL_STYLES:
            clean['style'] = rec['style']
        if rec.get('shape') in GAMEPAD_SHAPES:
            clean['shape'] = rec['shape']
        parts = normalize_gamepad_parts(rec.get('parts'))
        if parts:
            clean['parts'] = parts
        # Button names, keyed by raw button number: {'17': 'Z'}
        names = {}
        for k, v in (rec['names'].items() if isinstance(rec.get('names'), dict) else []):
            if (isinstance(k, str) and k.isdigit() and len(k) <= 3 and isinstance(v, str)
                    and v.strip() and len(v.strip()) <= 12 and v.isprintable() and len(names) < 64):
                names[k] = v.strip()
        if names:
            clean['names'] = names
        if clean:
            out[pad_id] = clean
        if len(out) >= 64:
            break
    return out


def normalize_card_click_rules(rules):
    """Valid rules only, in order, at most one per (button, click) pair."""
    out, seen = [], set()
    for r in rules if isinstance(rules, list) else []:
        if not isinstance(r, dict):
            continue
        key = (r.get('button'), r.get('click'))
        if (key[0] in CARD_CLICK_BUTTONS and key[1] in CARD_CLICK_TYPES
                and r.get('action') in CARD_CLICK_ACTIONS and key not in seen):
            seen.add(key)
            out.append({'button': key[0], 'click': key[1], 'action': r['action']})
    return out


def normalize_hover_tip(ht):
    """Current-shape hover_tooltip from a saved one. Before the per-page toggles it was
    {enabled, home, fields}: `enabled` meant the Library page, and Home only showed it when
    both were on, so a legacy value keeps exactly that behavior."""
    ht = ht if isinstance(ht, dict) else {}
    legacy = 'library' not in ht
    library = bool(ht.get('enabled')) if legacy else bool(ht.get('library'))
    home = bool(ht.get('home')) and (library or not legacy)
    want = set(ht['fields']) if isinstance(ht.get('fields'), list) else set(HOVER_TIP_FIELDS)
    return {'library': library, 'home': home, 'pick6': bool(ht.get('pick6')),
            'fields': [f for f in HOVER_TIP_FIELDS if f in want]}

def save_state(updates):
    with _state_lock:
        state = _load_state_unlocked()

        _PASSTHROUGH = {"filter_tree", "sort", "order", "artwork_orientation", "card_height",
                        "check_for_updates", "check_for_notifications", "beta_updates", "window_state", "fullscreen",
                        "pagywosg_sg_group", "shelves", "group_by",
                        "card_outlines"}
        for key in _PASSTHROUGH:
            if key in updates:
                val = updates[key]
                if key == 'filter_tree' and isinstance(val, dict) and 'saved_filter' not in val:
                    val = _compact_tree_pv(_compact_appid_list_refs(val))
                state[key] = val
        if isinstance(updates.get("hover_tooltip"), dict):
            _ht = updates["hover_tooltip"]
            state["hover_tooltip"] = {"library": bool(_ht.get("library")),
                                      "home": bool(_ht.get("home")),
                                      "pick6": bool(_ht.get("pick6")),
                                      "fields": [f for f in HOVER_TIP_FIELDS if f in set(_ht.get("fields") or [])]}
        if isinstance(updates.get("gamepad_layouts"), dict):
            state["gamepad_layouts"] = normalize_gamepad_layouts(updates["gamepad_layouts"])
        if isinstance(updates.get("card_click_rules"), list):
            state["card_click_rules"] = normalize_card_click_rules(updates["card_click_rules"])
        if isinstance(updates.get("art_source_prefs"), dict):
            _clean = {}
            for _plat, _kinds in updates["art_source_prefs"].items():
                if not (isinstance(_plat, str) and re.match(r'^[a-z][a-z0-9_]*$', _plat) and isinstance(_kinds, dict)):
                    continue
                # Each value is the ordered list of sources to try ([] = all switched off).
                _k = {}
                for kind, order in _kinds.items():
                    if kind in ('vertical', 'horizontal', 'icon') and isinstance(order, list):
                        _k[kind] = [s for i, s in enumerate(order)
                                    if s in ('store', 'steam', 'sgdb') and s not in order[:i]]
                if _k:
                    _clean[_plat] = _k
            state["art_source_prefs"] = _clean
        if "art_prefer_fit" in updates:
            state["art_prefer_fit"] = bool(updates["art_prefer_fit"])
        if "hltb_match_threshold" in updates:
            state["hltb_match_threshold"] = int(updates["hltb_match_threshold"])
        if "ui_scale" in updates:
            state["ui_scale"] = max(75, min(200, int(updates["ui_scale"])))
        if "auto_promote_unfinished" in updates:
            state["auto_promote_unfinished"] = bool(updates["auto_promote_unfinished"])
        if "auto_complete_on_100pct" in updates:
            state["auto_complete_on_100pct"] = bool(updates["auto_complete_on_100pct"])
        if "auto_downgrade_completed" in updates:
            state["auto_downgrade_completed"] = bool(updates["auto_downgrade_completed"])
        if "startup_page" in updates:
            if updates["startup_page"] in ('home', 'library', 'pick'):
                state["startup_page"] = updates["startup_page"]
        if "hide_duplicates" in updates:
            state["hide_duplicates"] = bool(updates["hide_duplicates"])
        if "tag_similarity_min_library_rate" in updates:
            state["tag_similarity_min_library_rate"] = max(0.0, min(20.0, float(updates["tag_similarity_min_library_rate"])))
        if "tag_similarity_smoothing_k" in updates:
            state["tag_similarity_smoothing_k"] = max(0, min(20, int(updates["tag_similarity_smoothing_k"])))
        if "tag_similarity_playtime_cap_hours" in updates:
            state["tag_similarity_playtime_cap_hours"] = max(1, min(500, int(updates["tag_similarity_playtime_cap_hours"])))
        if "tag_similarity_overrides" in updates:
            state["tag_similarity_overrides"] = normalize_tag_overrides(updates["tag_similarity_overrides"])
        if "review_half_trust_count" in updates:
            state["review_half_trust_count"] = max(2, min(1000, int(updates["review_half_trust_count"])))
        if "pick6_staleness_cap_days" in updates:
            state["pick6_staleness_cap_days"] = max(1, min(3650, int(updates["pick6_staleness_cap_days"])))
        if "pick6_recency_cap_years" in updates:
            state["pick6_recency_cap_years"] = max(1, min(100, int(updates["pick6_recency_cap_years"])))
        if "pick6_hltb_long_floor_hours" in updates:
            state["pick6_hltb_long_floor_hours"] = max(0, min(500, int(updates["pick6_hltb_long_floor_hours"])))
        if "pick6_hltb_long_cap_hours" in updates:
            state["pick6_hltb_long_cap_hours"] = max(1, min(1000, int(updates["pick6_hltb_long_cap_hours"])))
        if "pick6_hltb_short_cap_hours" in updates:
            state["pick6_hltb_short_cap_hours"] = max(1, min(500, int(updates["pick6_hltb_short_cap_hours"])))
        for _curve_key in ("pick6_staleness_curve", "pick6_recency_curve",
                           "pick6_hltb_long_curve", "pick6_hltb_short_curve"):
            if _curve_key in updates:
                state[_curve_key] = round(max(0.2, min(4.0, float(updates[_curve_key]))), 2)
        if "pick6_smart_tag_weight" in updates:
            state["pick6_smart_tag_weight"] = max(0, min(100, int(updates["pick6_smart_tag_weight"])))
        if "gamepad_deadzone" in updates:
            state["gamepad_deadzone"] = max(0, min(90, int(updates["gamepad_deadzone"])))
        if "gamepad_repeat_initial_ms" in updates:
            state["gamepad_repeat_initial_ms"] = max(50, min(2000, int(updates["gamepad_repeat_initial_ms"])))
        if "gamepad_repeat_rate_ms" in updates:
            state["gamepad_repeat_rate_ms"] = max(20, min(1000, int(updates["gamepad_repeat_rate_ms"])))
        if "last_backup_at" in updates:
            state["last_backup_at"] = float(updates["last_backup_at"])
        # Update-notification bookkeeping (updater.py / plugins check-updates)
        if "update_seen_version" in updates:
            state["update_seen_version"] = str(updates["update_seen_version"] or "")[:64]
        if "update_check_cache" in updates:
            v = updates["update_check_cache"]
            state["update_check_cache"] = v if isinstance(v, dict) else {}
        if "plugin_updates_seen" in updates:
            v = updates["plugin_updates_seen"]
            state["plugin_updates_seen"] = {str(k)[:64]: str(x)[:64] for k, x in v.items()} if isinstance(v, dict) else {}
        if "plugin_update_cache" in updates:
            v = updates["plugin_update_cache"]
            state["plugin_update_cache"] = v if isinstance(v, dict) else {}
        if "platform_priority" in updates:
            import re as _re
            _plat_re = _re.compile(r'^[a-z][a-z0-9_]*$')
            incoming = [p for p in (updates["platform_priority"] or []) if _plat_re.match(p or '')]
            # Append any DB platforms not already present (keeps the list complete)
            try:
                from database import get_db as _get_db
                _db = _get_db()
                _known = [r[0] for r in _db.execute(
                    "SELECT DISTINCT platform FROM games WHERE platform IS NOT NULL AND platform != ''"
                ).fetchall()]
                _db.close()
            except Exception:
                _known = []
            for p in ['steam'] + _known:
                if p and p not in incoming:
                    incoming.append(p)
            state["platform_priority"] = incoming
        if "hidden_platforms" in updates:
            import re as _re
            _plat_re = _re.compile(r'^[a-z][a-z0-9_]*$')
            state["hidden_platforms"] = [p for p in (updates["hidden_platforms"] or []) if _plat_re.match(p or '')]
        if "startup_sync_plugins" in updates:
            import re as _re
            _id_re = _re.compile(r'^[a-z][a-z0-9_]*$')
            state["startup_sync_plugins"] = sorted({p for p in (updates["startup_sync_plugins"] or [])
                                                    if isinstance(p, str) and _id_re.match(p)})
        if "pagywosg_comp_defaults" in updates:
            _valid_cs = {'Never Played', 'Unfinished', 'Beaten', 'Completed', "Won't Play"}
            state["pagywosg_comp_defaults"] = [s for s in (updates["pagywosg_comp_defaults"] or []) if s in _valid_cs]
        if "pick6_statuses" in updates:
            _valid_cs = {'Never Played', 'Unfinished', 'Beaten', 'Completed', "Won't Play"}
            state["pick6_statuses"] = [s for s in (updates["pick6_statuses"] or []) if s in _valid_cs]
        if "gamepad_enabled" in updates:
            state["gamepad_enabled"] = bool(updates["gamepad_enabled"])
        if "gamepad_suppress_on_launch" in updates:
            state["gamepad_suppress_on_launch"] = bool(updates["gamepad_suppress_on_launch"])
        if "evdev_gamepad" in updates:
            state["evdev_gamepad"] = bool(updates["evdev_gamepad"])
        if "renderer" in updates and updates["renderer"] in ("gtk", "qt"):
            state["renderer"] = updates["renderer"]
        if "button_remaps" in updates:
            _valid_actions = {'a','b','x','y','lb','rb','back','start','up','down','left','right',
                              # unset-by-default shortcuts, and 'none' = a core button that was moved away
                              'sc_store','sc_folder','sc_achievements','sc_community_hub','none'}
            remaps = updates["button_remaps"]
            if isinstance(remaps, dict):
                state["button_remaps"] = {
                    str(k): v for k, v in remaps.items()
                    if str(k).lstrip('-').isdigit() and v in _valid_actions
                }
            else:
                state["button_remaps"] = {}

        _compact_shared_ids(state)
        _write_state_atomic(state)
        return state

@config_bp.route('/api/update_state', methods=['POST'])
def update_state_api():
    new_data = request.json
    save_state(new_data)
    return jsonify({"status": "success"})

@config_bp.route('/api/theme', methods=['GET'])
def get_theme():
    return jsonify({"status": "success", "theme": load_theme(), "defaults": DEFAULT_THEME})

@config_bp.route('/api/theme', methods=['POST'])
def post_theme():
    data = request.json or {}
    if data.get('reset'):
        saved = load_saved_themes()
        if os.path.exists(THEME_PATH):
            os.remove(THEME_PATH)
        # Re-write saved themes if any existed
        if saved:
            _write_theme_atomic({'_saved': saved})
        return jsonify({"status": "success", "theme": dict(DEFAULT_THEME)})
    vars_dict = data.get('theme', {})
    if not vars_dict:
        return jsonify({"status": "error", "message": "No theme data provided."}), 400
    save_theme(vars_dict)
    return jsonify({"status": "success", "theme": load_theme()})

@config_bp.route('/api/theme/saved', methods=['GET'])
def get_saved_themes():
    return jsonify({"status": "success", "saved": load_saved_themes()})

@config_bp.route('/api/theme/saved', methods=['POST'])
def post_saved_theme():
    data = request.json or {}
    name = (data.get('name') or '').strip()
    vars_dict = data.get('theme', {})
    if not name:
        return jsonify({"status": "error", "message": "Name is required."}), 400
    if not vars_dict:
        return jsonify({"status": "error", "message": "No theme data provided."}), 400
    save_named_theme(name, vars_dict)
    return jsonify({"status": "success"})

@config_bp.route('/api/theme/saved/<name>', methods=['DELETE'])
def delete_saved_theme_route(name):
    delete_named_theme(name)
    return jsonify({"status": "success"})

@config_bp.route('/api/theme/saved/<name>', methods=['PATCH'])
def rename_saved_theme_route(name):
    data = request.json or {}
    new_name = (data.get('name') or '').strip()
    if not new_name:
        return jsonify({"status": "error", "message": "New name is required."}), 400
    ok = rename_named_theme(name, new_name)
    if not ok:
        return jsonify({"status": "error", "message": "Theme not found."}), 404
    return jsonify({"status": "success"})

@config_bp.route('/api/accounts', methods=['GET'])
def get_accounts():
    config    = load_config() or {}
    active_id = config.get('active_account')
    accounts  = config.get('accounts', {})
    return jsonify({
        'status':         'success',
        'accounts':       [{**v, 'active': k == active_id} for k, v in accounts.items()],
        'active_account': active_id,
        'sgdb_key':       config.get('sgdb_key', ''),
    })

@config_bp.route('/api/account/switch', methods=['POST'])
def switch_account():
    steam_id = ((request.json or {}).get('steam_id') or '').strip()
    if not steam_id:
        return jsonify({'status': 'error', 'message': 'steam_id required'}), 400
    config_data = load_config()
    if not config_data:
        return jsonify({'status': 'error', 'message': 'Not configured'}), 400
    if steam_id not in config_data.get('accounts', {}):
        return jsonify({'status': 'error', 'message': 'Account not found'}), 404
    config_data['active_account'] = steam_id
    _save_config_data(config_data)
    return jsonify({'status': 'success'})

@config_bp.route('/api/account/remove', methods=['POST'])
def remove_account():
    steam_id = ((request.json or {}).get('steam_id') or '').strip()
    if not steam_id:
        return jsonify({'status': 'error', 'message': 'steam_id required'}), 400
    config_data = load_config()
    if not config_data:
        return jsonify({'status': 'error', 'message': 'Not configured'}), 400
    config_data.get('accounts', {}).pop(steam_id, None)
    if config_data.get('active_account') == steam_id:
        remaining = list(config_data.get('accounts', {}).keys())
        config_data['active_account'] = remaining[0] if remaining else None
    _save_config_data(config_data)
    return jsonify({'status': 'success', 'new_active': config_data.get('active_account')})

@config_bp.route('/api/save-sg-username', methods=['POST'])
def save_sg_username():
    username = ((request.json or {}).get('sg_username') or '').strip()
    config_data = load_config()
    if not config_data:
        return jsonify({'status': 'error', 'message': 'Not configured'}), 400
    active_id = config_data.get('active_account', '')
    acct = config_data.get('accounts', {}).get(active_id)
    if acct is not None:
        acct['sg_username'] = username
        config_data.pop('sg_username', None)   # retire the legacy top-level key
    else:
        config_data['sg_username'] = username
    _save_config_data(config_data)
    return jsonify({'status': 'success'})


# ── Launcher config ───────────────────────────────────────────────────────────

def get_launcher_config(platform_id):
    """Return launcher config dict for platform_id, or {} if not set."""
    config = load_config() or {}
    return config.get('launchers', {}).get(platform_id, {})


def save_launcher_config(platform_id, cfg):
    """Persist launcher config for platform_id into config.json['launchers']."""
    config_data = load_config()
    if not config_data:
        config_data = {'active_account': None, 'sgdb_key': '', 'accounts': {}}
    launchers = config_data.setdefault('launchers', {})
    launchers[platform_id] = cfg
    _save_config_data(config_data)


def revalidate_launcher_configs():
    """
    Blank any saved wine_bin that no longer exists on the host (same check
    used for the GET /api/launcher-config response and a fresh install/
    reinstall) for every configured launcher, not just the one currently
    being viewed. A restore -- especially cross-machine -- is the other
    common way these go stale, alongside a Proton/Wine version being replaced
    on disk. Blanking (rather than trying to auto-redetect a replacement) is
    intentional: the UI already falls back to live wine_bin_detected whenever
    the saved value is empty, so this just makes that fallback kick in
    immediately instead of after the next failed install. The prefix path
    itself is left untouched -- a missing prefix just means "not installed
    yet," which the existing install/reinstall flow already handles.
    Returns the number of launcher configs blanked.
    """
    from runners.sandbox import host_is_executable
    config_data = load_config()
    if not config_data:
        return 0
    launchers = config_data.get('launchers', {})
    changed = 0
    for platform_id, lc in launchers.items():
        wb = (lc.get('wine_bin') or '').strip()
        if wb and not host_is_executable(wb):
            lc['wine_bin'] = ''
            changed += 1
            log.info(f"revalidate_launcher_configs: blanked stale wine_bin for {platform_id}: {wb}")
    if changed:
        _save_config_data(config_data)
    return changed


@config_bp.route('/api/launcher-config/<platform_id>', methods=['GET'])
def get_launcher_config_route(platform_id):
    import plugins
    from runners.sandbox import host_is_executable
    from runners.wine import find_wine_binary, find_proton_wine
    from runners.launcher_installer import default_prefix
    cfg = get_launcher_config(platform_id)
    manifest = plugins.plugin_manifest(platform_id)
    installer_cfg = manifest.get('launcher', {}).get('installer')
    detected = find_proton_wine() or find_wine_binary()
    if cfg.get('wine_bin') and not host_is_executable(cfg['wine_bin']):
        cfg = {**cfg, 'wine_bin': ''}
    return jsonify({
        'status':              'success',
        'config':              cfg,
        'wine_bin_detected':   detected,
        'installer_available': installer_cfg is not None,
        'default_prefix':      default_prefix(platform_id),
    })


@config_bp.route('/api/launcher-config/<platform_id>', methods=['POST'])
def save_launcher_config_route(platform_id):
    data = request.get_json(silent=True) or {}
    allowed = {'wine_bin', 'prefix', 'mode'}
    cfg = {k: v for k, v in data.items() if k in allowed}
    save_launcher_config(platform_id, cfg)
    return jsonify({'status': 'success'})


@config_bp.route('/api/launcher-install/<platform_id>', methods=['POST'])
def start_launcher_install_route(platform_id):
    import plugins
    from runners.launcher_installer import start_install, default_prefix
    manifest = plugins.plugin_manifest(platform_id)
    launcher = manifest.get('launcher', {})
    installer_cfg = launcher.get('installer')
    if not installer_cfg:
        return jsonify({'status': 'error', 'message': 'No installer configured for this plugin'}), 400
    installer_cfg = dict(installer_cfg)
    if 'exe_name' not in installer_cfg and launcher.get('exe_name'):
        installer_cfg['exe_name'] = launcher['exe_name']
    data     = request.get_json(silent=True) or {}
    prefix   = (data.get('prefix') or '').strip() or default_prefix(platform_id)
    wine_bin = (data.get('wine_bin') or '').strip() or None
    started = start_install(platform_id, installer_cfg, prefix, wine_bin)
    return jsonify({'status': 'started' if started else 'already_running'})


@config_bp.route('/api/launcher-install/<platform_id>/status', methods=['GET'])
def get_launcher_install_status_route(platform_id):
    from runners.launcher_installer import get_state
    return jsonify(get_state(platform_id))


@config_bp.route('/api/launcher-uninstall/<platform_id>', methods=['POST'])
def launcher_uninstall_route(platform_id):
    import shutil
    from runners.launcher_installer import default_prefix
    cfg = get_launcher_config(platform_id)
    prefix = os.path.expanduser(cfg.get('prefix', '').strip() or default_prefix(platform_id))
    removed = False
    if prefix:
        try:
            if os.path.isdir(prefix):
                # End any live Wine session first -- deleting the prefix out
                # from under a running launcher/wineserver (or racing a fresh
                # wineboot right after, as the Reinstall button does) leaves a
                # corrupt prefix that loops on next launch.
                try:
                    from runners.wine import end_prefix_session
                    end_prefix_session(prefix, cfg.get('wine_bin') or None)
                except Exception as e:
                    log.warning('Launcher uninstall [%s]: could not end Wine session: %s', platform_id, e)
                shutil.rmtree(prefix)
                removed = True
                log.info('Launcher uninstall [%s]: deleted prefix %s', platform_id, prefix)
        except Exception as e:
            log.error('Launcher uninstall [%s]: failed to delete prefix %s: %s', platform_id, prefix, e)
            return api_error('Failed to delete prefix. Check playdate.log for details.', 500, exc=e)
    config_data = load_config() or {}
    launchers = config_data.get('launchers', {})
    launchers.pop(platform_id, None)
    config_data['launchers'] = launchers
    _save_config_data(config_data)
    log.info('Launcher uninstall [%s]: cleared config (prefix_deleted=%s)', platform_id, removed)
    return jsonify({'status': 'success', 'prefix_deleted': removed})


# ── What's New ────────────────────────────────────────────────────────────────

def _parse_version_tuple(v):
    # Strip any -beta.N/-rc.N suffix so a beta build's version compares as its
    # base version here — the changelog itself only has entries per base
    # version, not per beta build.
    v = v.lstrip('v').split('-')[0]
    try:
        return tuple(int(x) for x in v.split('.'))
    except ValueError:
        return (0, 0, 0)


def _parse_changelog_sections(content, since_version=None):
    """Parse CHANGELOG.md/RELEASE_NOTES.md-format markdown into a list of HTML fragments."""
    since_tuple = _parse_version_tuple(since_version) if since_version else None
    current_tuple = _parse_version_tuple(__version__)
    sections = re.split(r'\n(?=## v)', content)
    parts = []

    for section in sections:
        m = re.match(r'^## (v[\d.]+)(?:\s*[—\-]+\s*(.+))?', section.strip())
        if not m:
            continue
        ver_str, date = m.group(1), (m.group(2) or '').strip()
        ver_tuple = _parse_version_tuple(ver_str)
        # The section for the currently running version is always shown once we
        # get here, even if since_version is an earlier beta of the same base
        # version (last_seen tracks the full build string, e.g. "1.6.6-beta.2",
        # so it can share a base version with the current build without being
        # something the user has actually already seen).
        if ver_tuple != current_tuple and since_tuple and ver_tuple <= since_tuple:
            continue

        out = (f'<div class="wn-version">'
               f'<h3>{_html.escape(ver_str)}'
               f' <span class="wn-date">{_html.escape(date)}</span></h3>')

        rest = section[m.end():].strip()
        for sub in re.split(r'\n(?=### )', rest):
            sm = re.match(r'^### (.+)\n', sub)
            if not sm:
                continue
            sub_name = sm.group(1).strip()
            items = [ln[2:].strip() for ln in sub[sm.end():].split('\n') if ln.startswith('- ')]
            if not items:
                continue
            out += f'<div class="wn-section"><h4>{_html.escape(sub_name)}</h4><ul>'
            for item in items:
                escaped = _html.escape(item)
                escaped = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', escaped)
                escaped = re.sub(r'\*(.+?)\*',     r'<em>\1</em>',         escaped)
                out += f'<li>{escaped}</li>'
            out += '</ul></div>'

        out += '</div>'
        parts.append(out)

    return parts


def _build_whats_new_html(since_version=None):
    changelog_path = os.path.join(_BUNDLE_DIR, 'CHANGELOG.md')
    parts = []
    if os.path.exists(changelog_path):
        with open(changelog_path, 'r', encoding='utf-8') as f:
            parts = _parse_changelog_sections(f.read(), since_version)

    if not parts:
        # Beta builds share their base version number with the eventual
        # stable release (CI strips the -beta.N suffix), so CHANGELOG.md
        # won't have an entry for it yet — fall back to RELEASE_NOTES.md's
        # current in-progress draft so beta testers still see what changed.
        notes_path = os.path.join(_BUNDLE_DIR, 'RELEASE_NOTES.md')
        if os.path.exists(notes_path):
            with open(notes_path, 'r', encoding='utf-8') as f:
                parts = _parse_changelog_sections(f.read(), since_version)

    return ''.join(parts)


@config_bp.route('/api/whats-new', methods=['GET'])
def get_whats_new():
    if not is_configured():
        return jsonify({'show': False})
    config_data = load_config() or {}
    last_seen = config_data.get('last_seen_version')
    if last_seen == __build__:
        return jsonify({'show': False})
    notes_html = _build_whats_new_html(since_version=last_seen)
    if not notes_html:
        return jsonify({'show': False})
    return jsonify({'show': True, 'html': notes_html, 'version': __version__})


@config_bp.route('/api/whats-new/dismiss', methods=['POST'])
def dismiss_whats_new():
    if not is_configured():
        return jsonify({'status': 'ok'})
    config_data = load_config() or {}
    config_data['last_seen_version'] = __build__
    _save_config_data(config_data)
    return jsonify({'status': 'ok'})


def _zest_auto_install():
    """Install Zest can install it here (updater.zest_install_kind); otherwise the dialog opens the download page."""
    from updater import zest_install_kind
    return bool(zest_install_kind())


@config_bp.route('/api/zest-notice/seen', methods=['POST'])
def mark_zest_notice_seen():
    """The "PlayDate is now Zest" dialog was shown on its own once (Check for Updates shows it again any time)."""
    if not is_configured():
        return jsonify({'status': 'ok'})
    config_data = load_config() or {}
    config_data['zest_notice_seen'] = True
    _save_config_data(config_data)
    return jsonify({'status': 'ok'})


@config_bp.route('/api/tutorial/seen', methods=['POST'])
def mark_tutorial_seen():
    if not is_configured():
        return jsonify({'status': 'ok'})
    config_data = load_config() or {}
    config_data['tutorial_seen'] = True
    _save_config_data(config_data)
    return jsonify({'status': 'ok'})


@config_bp.route('/api/qt-renderer/hint-seen', methods=['POST'])
def mark_qt_renderer_hint_seen():
    config_data = load_config() or {}
    config_data['qt_renderer_hint_seen'] = True
    _save_config_data(config_data)
    return jsonify({'status': 'ok'})


# ── Background image ──────────────────────────────────────────────────────

@config_bp.route('/api/set-background', methods=['POST'])
def set_background():
    if 'background' not in request.files:
        return jsonify({"status": "error", "message": "No file uploaded."}), 400
    f = request.files['background']
    if not f.filename:
        return jsonify({"status": "error", "message": "Empty filename."}), 400
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in ('.jpg', '.jpeg', '.png', '.webp'):
        return jsonify({"status": "error", "message": "Unsupported format. Use JPG, PNG, or WebP."}), 400
    try:
        bg_dir  = os.path.join(BASE_DIR, 'static', 'img', 'backgrounds')
        os.makedirs(bg_dir, exist_ok=True)
        bg_path = os.path.join(bg_dir, 'background.jpg')
        # Convert/copy via Pillow so we always write a JPEG regardless of input format
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(f.read())).convert('RGB')
        img.save(bg_path, 'JPEG', quality=92)
        return jsonify({"status": "success"})
    except Exception as e:
        return api_error('Something went wrong on the server. Check playdate.log for details.', 500, exc=e)

@config_bp.route('/api/set-background-from-path', methods=['POST'])
def set_background_from_path():
    from utils import validate_user_path
    data = request.get_json(force=True)
    path = validate_user_path((data or {}).get('path', ''))
    if not path or not os.path.isfile(path):
        return jsonify({"status": "error", "message": "File not found."}), 400
    ext = os.path.splitext(path)[1].lower()
    if ext not in ('.jpg', '.jpeg', '.png', '.webp'):
        return jsonify({"status": "error", "message": "Unsupported format. Use JPG, PNG, or WebP."}), 400
    try:
        bg_dir  = os.path.join(BASE_DIR, 'static', 'img', 'backgrounds')
        os.makedirs(bg_dir, exist_ok=True)
        bg_path = os.path.join(bg_dir, 'background.jpg')
        from PIL import Image
        img = Image.open(path).convert('RGB')
        img.save(bg_path, 'JPEG', quality=92)
        return jsonify({"status": "success"})
    except Exception as e:
        return api_error('Something went wrong on the server. Check playdate.log for details.', 500, exc=e)

@config_bp.route('/api/preview-bg-from-path')
def preview_bg_from_path():
    from flask import send_file
    # This serves back an arbitrary local file (whatever path the user picked via
    # the native file dialog), so it must not be reachable by a plain cross-origin
    # <img>/GET request from some other page open in the browser while PlayDate's
    # localhost server is running. A simple request can't set custom headers.
    if request.headers.get('X-PlayDate-Internal') != '1':
        return ('', 403)
    from utils import validate_user_path
    path = validate_user_path(request.args.get('path', ''))
    if not path or not os.path.isfile(path):
        return ('', 404)
    ext = os.path.splitext(path)[1].lower()
    if ext not in ('.jpg', '.jpeg', '.png', '.webp'):
        return ('', 400)
    mime = 'image/webp' if ext == '.webp' else ('image/png' if ext == '.png' else 'image/jpeg')
    return send_file(path, mimetype=mime)

@config_bp.route('/api/reset-background', methods=['POST'])
def reset_background():
    try:
        os.remove(os.path.join(BASE_DIR, 'static', 'img', 'backgrounds', 'background.jpg'))
    except FileNotFoundError:
        pass
    except Exception as e:
        return api_error('Something went wrong on the server. Check playdate.log for details.', 500, exc=e)
    return jsonify({"status": "success"})

# ── Theme import/export ───────────────────────────────────────────────────

@config_bp.route('/api/theme-to-path', methods=['POST'])
def theme_to_path():
    """Write a theme JSON directly to a user-chosen path."""
    from utils import validate_user_path
    data      = request.json or {}
    save_path = validate_user_path(data.get('path', '').strip())
    theme     = data.get('theme', {})
    if not save_path:
        return jsonify({"status": "error", "message": "No path provided."}), 400
    clean = {k: v for k, v in theme.items() if k in DEFAULT_THEME}
    if not clean:
        return jsonify({"status": "error", "message": "No valid theme data."}), 400
    try:
        with open(save_path, 'w', encoding='utf-8') as f:
            json.dump({"playdate_theme": clean}, f, indent=2)
        return jsonify({"status": "success", "path": save_path})
    except Exception as e:
        return api_error('Something went wrong on the server. Check playdate.log for details.', 500, exc=e)

@config_bp.route('/api/read-theme-file', methods=['POST'])
def read_theme_file():
    from utils import validate_user_path
    path = validate_user_path((request.json.get('path') or '').strip())
    if not path or not os.path.exists(path):
        return jsonify({'status': 'error', 'message': 'File not found.'}), 400
    try:
        with open(path, 'r', encoding='utf-8') as f:
            text = f.read()
        return jsonify({'status': 'success', 'text': text})
    except Exception as e:
        return api_error('Could not read file. Check playdate.log for details.', 500, exc=e)

@config_bp.route('/api/active-steam-id')
def active_steam_id():
    account = get_active_account() or {}
    return jsonify({'steam_id': account.get('steam_id', '')})
