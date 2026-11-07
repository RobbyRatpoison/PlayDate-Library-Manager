"""Credentials never reach the log or a submitted log (redact.py)."""
import logging

import requests

import redact as R

KEY = 'ABCDEF0123456789ABCDEF0123456789'


def test_a_real_requests_connection_error_is_cleaned():
    try:
        requests.get(f'https://127.0.0.1:1/IPlayerService/GetOwnedGames/v1/?key={KEY}&steamid=76561198000000000&format=json', timeout=1)
    except Exception as e:
        raw = str(e)
    assert KEY in raw, 'the library really does put the key in its error text'
    clean = R.redact(raw)
    assert KEY not in clean and '76561198000000000' not in clean
    assert 'GetOwnedGames' in clean and 'format=json' in clean      # the rest stays readable


def test_other_places_a_secret_shows_up():
    assert KEY not in R.redact(f'Authorization: Bearer {KEY}')
    assert KEY not in R.redact(f'{{"api_key": "{KEY}", "x": 1}}')
    assert KEY not in R.redact(f'POST https://x/token?access_token={KEY}&scope=a')
    assert KEY not in R.redact(f'Cookie: sessionid={KEY}; other=1')
    assert R.redact('ordinary line with no secrets, key figures and exit code=1') == 'ordinary line with no secrets, key figures and exit code=1'
    assert R.redact(None) is None and R.redact('') == ''


def test_the_log_formatter_cleans_messages_arguments_and_exception_text():
    f = R.RedactingFormatter('%(message)s')
    rec = logging.LogRecord('x', logging.WARNING, __file__, 1, 'fetch failed: %s', (f'https://a/b?key={KEY}',), None)
    assert KEY not in f.format(rec)
    try:
        raise RuntimeError(f'boom https://a/b?key={KEY}')
    except RuntimeError:
        import sys
        rec = logging.LogRecord('x', logging.ERROR, __file__, 1, 'oops', (), sys.exc_info())
    assert KEY not in f.format(rec)


def test_a_log_that_already_holds_a_key_is_cleaned_before_it_is_sent():
    old_log = f'2026-01-01 [WARNING] Steam library fetch: connection error: ...url: /x?key={KEY}&steamid=1\n'.encode()
    assert KEY.encode() not in R.redact_bytes(old_log)
    assert R.redact_bytes(b'\xff\xfe broken bytes') is not None
