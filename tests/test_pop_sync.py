"""Play or Pay sync after the site moved to playorpay.games (Oct 2026): cycles and picks are read from HTML."""
from datetime import datetime, timezone
from bs4 import BeautifulSoup

import pop_sync

SID = '76561198000000001'

CYCLES = '''
<div class="cycle-entry"><a href="/cycles/27" class="cycle-entry-link"><span class="cycle-name">PoP Oktober 2026</span>
<span class="cycle-dates"><span data-utc="2026-09-25T00:00:00Z">a</span> – <span data-utc="2026-12-31T00:00:00Z">b</span></span></a></div>
<div class="cycle-entry"><a href="/cycles/26" class="cycle-entry-link"><span class="cycle-name">PoP July 2026</span>
<span class="cycle-dates"><span data-utc="2026-06-27T00:00:00Z">a</span> – <span data-utc="2026-09-30T00:00:00Z">b</span></span></a></div>
'''

CYCLE = f'''
<div class="cycle-card" data-participant="{SID}"></div><div class="cycle-card" data-participant="999"></div>
<div class="cycle-picker-slot" data-participant="{SID}" data-slot="1"><div class="pick-display" data-appid="250900"><img alt="Isaac"></div></div>
<div class="cycle-picker-slot" data-participant="{SID}" data-slot="2"></div>
<div class="cycle-picker-slot" data-participant="{SID}" data-slot="3"><div class="pick-display" data-appid="oops"></div></div>
<div class="cycle-picker-slot" data-participant="{SID}" data-slot="4"><div class="pick-display" data-appid="694280"><img alt="Zombie"></div></div>
<div class="cycle-picker-slot" data-participant="999" data-slot="1"><div class="pick-display" data-appid="111"></div></div>
<div class="cycle-picker-slot"><div class="pick-display" data-appid="222"></div></div>
'''


def _soup(html):
    return BeautifulSoup(html, 'html.parser')


def test_parse_cycles():
    cycles = pop_sync._parse_cycles(_soup(CYCLES))
    assert [c['id'] for c in cycles] == ['27', '26']
    assert cycles[0]['name'] == 'PoP Oktober 2026'
    assert cycles[0]['end'] == '2026-12-31T00:00:00Z'


def test_active_cycle_is_the_one_running_today():
    cycles = pop_sync._parse_cycles(_soup(CYCLES))
    today = datetime.now(timezone.utc).date()
    active = pop_sync._active_events_for_today(cycles)
    for c in active:
        assert pop_sync._parse_utc(c['start']) <= today <= pop_sync._parse_utc(c['end'])


def test_extract_picks_only_for_this_participant():
    appids, names = pop_sync._extract_steam_picks({'soup': _soup(CYCLE)}, SID)
    assert appids == [250900, 694280]
    assert names[250900] == 'Isaac'


def test_not_in_cycle():
    assert pop_sync._extract_steam_picks({'soup': _soup(CYCLE)}, '123') == (None, {})
