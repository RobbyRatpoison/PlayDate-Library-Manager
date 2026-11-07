"""Keep credentials out of the log file and out of submitted logs.

The `requests` library puts the full URL in its error text, and Steam's Web API wants the key in the URL, so a plain connection error used to
write `...?key=<api key>&steamid=<id>` into playdate.log, which "Send Log to Developer" then uploaded as it was. Everything that writes or
sends log text goes through `redact()`.
"""
import logging
import re

_PLACEHOLDER = '[redacted]'

# name=value pairs in a URL query or form body
_QUERY = re.compile(
    r'(?i)(?P<pre>[?&;\s,(]|^)(?P<name>key|api_key|apikey|access_token|refresh_token|id_token|auth_token|token|password|passwd|secret|client_secret|steamid|sessionid)'
    r'=(?P<val>[^&\s\'"<>)]+)')
# "name": "value" in JSON-looking text
_JSON = re.compile(r'(?i)(?P<pre>"(?:api_key|apikey|access_token|refresh_token|id_token|auth_token|password|secret|client_secret|sessionid)"\s*:\s*")(?P<val>[^"]+)')
# Authorization / Cookie headers
_HEADER = re.compile(r'(?i)(?P<pre>(?:authorization|cookie|x-api-key)\s*[:=]\s*(?:bearer\s+|basic\s+)?)(?P<val>[^\s\'",;]+)')
# a bare 32-hex string right after "key" in prose is covered by _QUERY; a Steam Web API key is 32 hex characters anywhere in a URL path segment
_STEAM_KEY_IN_PATH = re.compile(r'(?i)(?P<pre>[?&]key=)[0-9a-f]{32}')


def redact(text):
    """`text` with credential values replaced by [redacted]. Safe on any string; non-strings are returned unchanged."""
    if not isinstance(text, str) or not text:
        return text
    text = _QUERY.sub(lambda m: f"{m.group('pre')}{m.group('name')}={_PLACEHOLDER}", text)
    text = _JSON.sub(lambda m: f"{m.group('pre')}{_PLACEHOLDER}", text)
    text = _HEADER.sub(lambda m: f"{m.group('pre')}{_PLACEHOLDER}", text)
    return text


def redact_bytes(data):
    """The same for a log file's bytes (UTF-8, damaged bytes kept as replacement characters)."""
    return redact(data.decode('utf-8', errors='replace')).encode('utf-8')


class RedactingFormatter(logging.Formatter):
    """A formatter whose output (message, arguments and any exception text) has credentials removed."""
    def format(self, record):
        return redact(super().format(record))
