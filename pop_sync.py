import json
import logging
import os
import threading
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup
from flask import Blueprint, jsonify, request

from config import BASE_DIR, get_active_account, api_error
from database import get_db
from library import bulk_edit_games

log = logging.getLogger(__name__)

pop_bp = Blueprint('pop', __name__)

POP_BASE = "https://www.playorpay.games"
POP_FILTER_NAME = "Play or Pay"

_sync_lock = threading.Lock()


def _pop_sync_path(steam_id):
    return os.path.join(BASE_DIR, f'pop_sync_{steam_id}.json')


def _load_sync_state(steam_id):
    path = _pop_sync_path(steam_id)
    try:
        if os.path.exists(path):
            with open(path) as f:
                data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get('events'), dict):
                    return data
    except Exception:
        pass
    return {'events': {}}


def _save_sync_state(steam_id, data):
    path = _pop_sync_path(steam_id)
    tmp = path + '.tmp'
    with _sync_lock:
        with open(tmp, 'w') as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)


def _get_html(path):
    r = requests.get(f"{POP_BASE}{path}", timeout=30, headers={'User-Agent': 'PlayDate'})
    r.raise_for_status()
    return BeautifulSoup(r.text, 'html.parser')


def _parse_utc(text):
    return datetime.fromisoformat((text or '').replace('Z', '+00:00')).date()


def _parse_cycles(soup):
    """The cycle list page -> [{id, name, start, end}] (dates as ISO strings)."""
    cycles = []
    for entry in soup.select('.cycle-entry'):
        link = entry.select_one('a[href^="/cycles/"]')
        name = entry.select_one('.cycle-name')
        dates = entry.select('.cycle-dates [data-utc]')
        if not link or not name or len(dates) < 2:
            continue
        cid = link['href'].rstrip('/').rsplit('/', 1)[-1]
        if not cid.isdigit():
            continue
        cycles.append({'id': cid, 'name': name.get_text(strip=True),
                       'start': dates[0]['data-utc'], 'end': dates[1]['data-utc']})
    return cycles


def _fetch_events():
    return _parse_cycles(_get_html('/cycles'))


def _fetch_event(cycle_id):
    """A cycle's page, parsed. The old playorpaysg.com API stopped being updated when the site moved to
    playorpay.games (Oct 2026), so the picks are read from the cycle page's HTML."""
    return {'id': str(cycle_id), 'soup': _get_html(f'/cycles/{cycle_id}')}


def _active_events_for_today(events):
    today = datetime.now(timezone.utc).date()
    active = []
    for event in events:
        try:
            start, end = _parse_utc(event['start']), _parse_utc(event['end'])
        except Exception:
            continue
        if start <= today <= end:
            active.append(event)
    return active


def _sanitize_tag(name):
    return ' '.join((name or '').replace(',', '').split())


def _extract_steam_picks(event_detail, steam_id):
    """Return (appids, name_map) for the given steam_id's picks in this cycle, or (None, {}) when they are not in it."""
    soup = event_detail['soup']
    steam_id = str(steam_id)
    if not any(c.get('data-participant') == steam_id for c in soup.select('.cycle-card')):
        return None, {}

    appids, name_map = [], {}
    for slot in soup.select('.cycle-picker-slot'):
        if slot.get('data-participant') != steam_id:
            continue
        pick = slot.select_one('.pick-display')
        if pick is None:
            continue
        try:
            appid = int(pick.get('data-appid', ''))
        except ValueError:
            continue
        if appid not in name_map:
            appids.append(appid)
            img = pick.select_one('img[alt]')
            name_map[appid] = (img.get('alt') if img else '') or ''
    return appids, name_map


def _existing_appids(appids):
    if not appids:
        return set()
    db = get_db()
    placeholders = ','.join('?' * len(appids))
    rows = db.execute(f"SELECT appid FROM games WHERE appid IN ({placeholders})", appids).fetchall()
    db.close()
    return {row['appid'] for row in rows}


def _sync_pop_filter(tags):
    """Keep a single evergreen "Play or Pay" saved filter matching the union of
    every tag currently tracked in sync_state, rather than one filter per event
    cycle. tags=[] removes the filter (nothing currently tracked)."""
    from config import _state_lock, _load_state_unlocked, _write_state_atomic, _compact_shared_ids
    import uuid as _uuid
    with _state_lock:
        state = _load_state_unlocked()
        saved = state.setdefault('saved_filters', {})
        if not tags:
            saved.pop(POP_FILTER_NAME, None)
        else:
            existing = saved.get(POP_FILTER_NAME, {})
            existing_id = existing.get('id') if isinstance(existing, dict) else None
            saved[POP_FILTER_NAME] = {
                'id': existing_id or str(_uuid.uuid4()),
                'tree': {
                    'type': 'group',
                    'logic': 'AND',
                    'items': [
                        {'type': 'condition', 'column': 'groups', 'operator': 'LIKE', 'value': sorted(tags)},
                    ],
                },
            }
        _compact_shared_ids(state)
        _write_state_atomic(state)


def sync_pop_picks(confirm_cleanup=None):
    """confirm_cleanup: None = ask if a cleanup decision is needed (returns
    status 'confirm_cleanup' without changing anything); True = remove groups
    for cycles the user is no longer part of; False = leave old groups in
    place for this run (caller already asked and the user declined)."""
    account = get_active_account()
    steam_id = (account or {}).get('steam_id', '').strip()
    if not steam_id:
        return {'status': 'info', 'message': 'No active Steam account configured.'}

    events = _fetch_events()
    candidates = _active_events_for_today(events)
    if not candidates:
        return {'status': 'info', 'message': 'No active PoP event found.'}

    sync_state = _load_sync_state(steam_id)
    participating_events = []
    for event in candidates:
        detail = _fetch_event(event['id'])
        detail['name'] = event['name']
        appids, name_map = _extract_steam_picks(detail, steam_id)
        if appids is None:
            continue
        participating_events.append((detail, appids, name_map))

    if not participating_events:
        return {'status': 'info', 'message': "You're not signed up for the current PoP cycle."}

    # State saved against the old API is keyed by a uuid; the same cycle is now keyed by its number. Carry it over by tag
    # so the user is not asked to clean up groups that are about to be tagged again.
    for detail, _, _ in participating_events:
        key, tag = detail['id'], _sanitize_tag(detail.get('name', 'PoP'))
        if key in sync_state['events']:
            continue
        old = next((u for u, v in sync_state['events'].items() if '-' in u and v.get('tag') == tag), None)
        if old:
            sync_state['events'][key] = sync_state['events'].pop(old)

    known_uuids = set(sync_state['events'].keys())
    current_uuids = {detail['id'] for detail, _, _ in participating_events}
    newly_seen = current_uuids - known_uuids
    stale_uuids = known_uuids - current_uuids

    if newly_seen and stale_uuids and confirm_cleanup is None:
        stale_tags = [sync_state['events'][u].get('tag') for u in stale_uuids if sync_state['events'][u].get('tag')]
        return {'status': 'confirm_cleanup', 'stale_tags': stale_tags}

    if confirm_cleanup and stale_uuids:
        for u in stale_uuids:
            old = sync_state['events'].pop(u, {})
            old_tag, old_appids = old.get('tag'), old.get('appids') or []
            if old_tag and old_appids:
                bulk_edit_games({'column': 'groups', 'mode': 'remove', 'value': old_tag, 'appids': old_appids})

    summaries = []
    for detail, appids, name_map in participating_events:
        uuid = detail['id']
        tag = _sanitize_tag(detail.get('name', 'PoP'))

        prior = sync_state['events'].get(uuid, {})
        prior_tag = prior.get('tag')
        prior_appids = set(prior.get('appids', []))

        new_appids_set = set(appids)
        if prior_tag == tag:
            stale = list(prior_appids - new_appids_set)
        else:
            stale = list(prior_appids)

        if stale:
            bulk_edit_games({'column': 'groups', 'mode': 'remove', 'value': prior_tag or tag, 'appids': stale})

        if appids:
            bulk_edit_games({'column': 'groups', 'mode': 'append', 'value': tag, 'appids': appids})

        sync_state['events'][uuid] = {'tag': tag, 'appids': appids}

        matched = _existing_appids(appids)
        missing_names = [name_map.get(a, str(a)) for a in appids if a not in matched]

        summaries.append({
            'event': detail.get('name', ''),
            'tag': tag,
            'total_picks': len(appids),
            'matched': len(matched),
            'missing': missing_names,
        })

    _save_sync_state(steam_id, sync_state)
    _sync_pop_filter({v['tag'] for v in sync_state['events'].values() if v.get('tag')})

    parts = []
    for s in summaries:
        part = f"{s['tag']}: tagged {s['matched']}/{s['total_picks']} game(s)"
        if s['missing']:
            part += f" ({len(s['missing'])} not in library: {', '.join(s['missing'])})"
        parts.append(part)

    return {'status': 'ok', 'message': '; '.join(parts), 'events': summaries}


@pop_bp.route('/api/pop-sync', methods=['POST'])
def pop_sync():
    try:
        data = request.get_json(silent=True) or {}
        confirm_cleanup = data.get('confirm_cleanup')
        result = sync_pop_picks(confirm_cleanup=confirm_cleanup)
        return jsonify(result)
    except Exception as e:
        log.error(f"pop-sync failed: {e}", exc_info=True)
        return api_error('Something went wrong on the server. Check playdate.log for details.', 500, exc=e)
