"""Self-update: GitHub release polling and applying the update in place
(Windows installer download, Flatpak bundle reinstall, or source zip
extraction + pip install, depending on how PlayDate is running)."""
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time

from flask import Blueprint, jsonify

import rollback
from config import BASE_DIR
from runners.sandbox import IN_FLATPAK, host_run, host_popen

log = logging.getLogger(__name__)

updater_bp = Blueprint('updater', __name__)

_update_cache = {}  # available, latest_version, installer_url, zipball_url, checked_at, error
_update_dl_state = {'status': 'idle', 'error': None, 'manual_url': None, 'fix_command': None}  # idle|downloading|error


def _running_flatpak_app_id():
    """The app-id of the currently running Flatpak, read from /.flatpak-info.
    Falls back to the GTK (default) app-id if unavailable -- e.g. not
    actually running under Flatpak, or the file is missing/malformed."""
    import configparser
    cp = configparser.ConfigParser()
    try:
        cp.read('/.flatpak-info')
        return cp.get('Application', 'name', fallback='io.github.robbyratpoison.PlayDate')
    except Exception:
        return 'io.github.robbyratpoison.PlayDate'


def _parse_build_version(v):
    """Parse 'X.Y.Z' or 'X.Y.Z-beta.N'/'X.Y.Z-rc.N' into (numeric_tuple, prerelease_num).
    prerelease_num is None for a final release, which ranks above any
    prerelease sharing the same numeric_tuple (so a real v1.6.5 beats
    1.6.5-beta.9, but 1.6.5-beta.2 still beats 1.6.5-beta.1)."""
    v = v.lstrip('v')
    base, _, suffix = v.partition('-')
    try:
        numeric = tuple(int(x) for x in base.split('.'))
    except ValueError:
        numeric = (0, 0, 0)
    if not suffix:
        return (numeric, None)
    m = re.search(r'(\d+)$', suffix)
    return (numeric, int(m.group(1)) if m else 0)


def _build_is_newer(a, b):
    """True if version/tag string a is newer than b (prerelease-aware)."""
    a_num, a_pre = _parse_build_version(a)
    b_num, b_pre = _parse_build_version(b)
    if a_num != b_num:
        return a_num > b_num
    if a_pre is None:
        return b_pre is not None
    if b_pre is None:
        return False
    return a_pre > b_pre


def _stamp_source_build(base_dir, build):
    """After a source update, record the full release tag (with any -beta.N
    suffix) as config.py's __build__. CI does this for the Windows and Flatpak
    builds, but a source install extracts GitHub's tag zip, which still says
    `__build__ = __version__` (the bare X.Y.Z), so a source install on a beta
    reported the final version number and was never offered the next beta.
    Returns True if the line was rewritten. `build` is checked against a strict
    version pattern first because it ends up inside Python source."""
    build = (build or '').lstrip('v')
    if not re.fullmatch(r'\d+(\.\d+)*(-[0-9A-Za-z.]+)?', build):
        return False
    path = os.path.join(base_dir, 'config.py')
    with open(path, encoding='utf-8') as f:
        src = f.read()
    new, n = re.subn(r'^__build__ = __version__[ \t]*$', f'__build__ = "{build}"', src, count=1, flags=re.M)
    if not n:
        return False
    with open(path, 'w', encoding='utf-8') as f:
        f.write(new)
    return True


def _asset_this_install_needs_is_missing(installer_url, flatpak_url, zipball_url):
    """True if the download _do_update() would actually use for this
    running install isn't attached to the release yet.

    The build-flatpak matrix serializes its two variants (qt, then gtk --
    see build-windows.yml) and build-windows depends on the whole matrix,
    so a release can exist on GitHub -- with SOME assets already attached
    -- for several minutes before the specific asset this install needs
    (e.g. the non-Qt .flatpak, while only the qt one has uploaded so far)
    shows up. Reporting that half-uploaded release as "available" sends
    perform-update after a URL that doesn't exist yet, which fails with
    "No <x> URL cached" -- and kept failing the same way on every retry
    until this check, since a plain non-empty `assets` list already
    looked "ready" to the caller."""
    from config import IS_PORTABLE
    if IN_FLATPAK:
        return not flatpak_url
    if getattr(sys, 'frozen', False):
        if IS_PORTABLE:
            return False  # portable builds never auto-download; see perform_update()
        return not installer_url
    return not zipball_url  # source install


def _is_failed_version(version):
    """True for a version an earlier update rolled back from: don't offer the
    same broken build again (a newer one is offered as usual)."""
    return version in rollback.failed_versions(BASE_DIR)


@updater_bp.route('/api/rollback-notice')
def rollback_notice():
    n = rollback.read_notice(BASE_DIR)
    if not n:
        return jsonify({'show': False})
    return jsonify({'show': True, 'from_version': n.get('from_version') or '',
                    'to_version': n.get('to_version') or ''})


@updater_bp.route('/api/rollback-notice/dismiss', methods=['POST'])
def rollback_notice_dismiss():
    rollback.clear_notice(BASE_DIR)
    return jsonify({'status': 'ok'})


# Repos the update check asks, in order; the first that answers wins. A renamed
# repo is redirected by GitHub, so every installed copy keeps finding releases
# under the old name too, but listing the new name here as well (first) stops
# depending on that redirect. See CLAUDE.md, "Renaming PlayDate to Zest".
UPDATE_REPOS = ['RobbyRatpoison/PlayDate-Library-Manager']


def _github_api(path, **kwargs):
    """GET repos/<repo>/<path> as JSON from the first of UPDATE_REPOS that
    answers 200. If none does, the last answer's body, so the caller's usual
    handling of an error document applies unchanged."""
    import requests
    resp = None
    for repo in UPDATE_REPOS:
        resp = requests.get(
            f'https://api.github.com/repos/{repo}/{path}',
            headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'PlayDate-App'},
            timeout=10, **kwargs)
        if resp.status_code == 200:
            break
    return resp.json()


def _do_update_check():
    """Hit the GitHub releases API and populate _update_cache. Thread-safe."""
    from config import __build__, load_state
    try:
        if load_state().get('beta_updates', False):
            # Opted into beta: the plain /releases/latest endpoint always
            # excludes prereleases by GitHub's own definition, so beta/rc
            # builds need the full list instead — newest entry first.
            releases = _github_api('releases', params={'per_page': 30})
            # GitHub's /releases list order is not reliably newest-first (its
            # index lags, and rewriting a tag's commit reshuffles it), so pick
            # the highest version explicitly rather than trusting releases[0].
            data = {}
            best_tag = ''
            for r in (releases if isinstance(releases, list) else []):
                # Skip a release whose CI build hasn't attached assets yet --
                # picking it would just fail the download.
                if r.get('draft') or not r.get('assets'):
                    continue
                tag = (r.get('tag_name') or '').lstrip('v')
                if not data or _build_is_newer(tag, best_tag):
                    data, best_tag = r, tag
        else:
            data = _github_api('releases/latest')
        tag = data.get('tag_name', '')
        latest = tag.lstrip('v')
        available = _build_is_newer(latest, __build__) and not _is_failed_version(latest)

        # Two Flatpak variants (GTK default, Qt alternate) can both be
        # attached to the same release -- CI names the Qt one with a "-qt"
        # marker before the extension (e.g. PlayDate-1.2.3-Linux-Qt.flatpak).
        # Match against whichever variant is actually running so a normal
        # self-update never swaps renderers, and separately stash the *other*
        # variant's URL for the Qt-renderer swap-toggle (qt_renderer.py) to
        # use when someone deliberately asks to switch.
        variant_is_qt = _running_flatpak_app_id().endswith('.Qt')
        installer_url = None
        flatpak_url = None
        flatpak_url_other_variant = None
        for asset in data.get('assets', []):
            name = asset.get('name', '').lower()
            if name.endswith('.exe'):
                installer_url = asset['browser_download_url']
            elif name.endswith('.flatpak'):
                is_qt_asset = '-qt.flatpak' in name
                if is_qt_asset == variant_is_qt:
                    flatpak_url = asset['browser_download_url']
                else:
                    flatpak_url_other_variant = asset['browser_download_url']

        zipball_url = data.get('zipball_url')
        if available and _asset_this_install_needs_is_missing(installer_url, flatpak_url, zipball_url):
            # CI hasn't finished uploading this install's own asset yet --
            # report not-yet-available rather than pointing perform-update
            # at a URL that doesn't exist. A later check (the release's CI
            # run keeps going in the background) will pick it up once it's
            # actually there.
            log.info(f"Update check: {latest} exists but this install's asset isn't attached yet — treating as not available")
            available = False

        _update_cache.update({
            'available': available,
            'latest_version': latest,
            'installer_url': installer_url,
            'flatpak_url': flatpak_url,
            'flatpak_url_other_variant': flatpak_url_other_variant,
            'zipball_url': zipball_url,
            'checked_at': time.time(),
            'error': None
        })
        log.info(f"Update check: latest={latest}, current={__build__}, available={available}")
        from config import save_state
        save_state({'update_check_cache': {k: v for k, v in _update_cache.items() if k != 'error'}})
    except Exception as e:
        _update_cache.update({'available': False, 'checked_at': time.time(),
                              'error': 'Update check failed (network or GitHub error).'})
        log.warning(f"Update check failed: {e}")


UPDATE_CHECK_INTERVAL = 24 * 3600   # at most one real GitHub check per day
UPDATE_WAKE_INTERVAL = 6 * 3600     # how often the running app re-tests that gate


def _rolled_back_at():
    """When the last failed update was rolled back (0 if none is on record)."""
    try:
        return float((rollback.read_notice(BASE_DIR) or {}).get('time') or 0)
    except (TypeError, ValueError):
        return 0.0


def _maybe_update_check():
    """Real check only if the last good one is older than UPDATE_CHECK_INTERVAL;
    otherwise load the saved result into memory (no network). A saved check made
    before a rollback never counts: it predates the failed update and still names
    the version that failed, so trusting it would hide a fix for up to a day."""
    from config import load_state, __build__
    state = load_state()
    if not state.get('check_for_updates', True):
        return
    saved = state.get('update_check_cache') or {}
    checked_at = float(saved.get('checked_at') or 0)
    age = time.time() - checked_at
    if saved.get('latest_version') and 0 <= age < UPDATE_CHECK_INTERVAL \
            and checked_at >= _rolled_back_at():
        if not _update_cache or _update_cache.get('error'):
            _update_cache.update(saved)
            _update_cache['error'] = None
        # Drop a saved "available" the running build has since caught up with.
        _update_cache['available'] = bool(saved.get('available')) and \
            _build_is_newer(saved['latest_version'], __build__) and \
            not _is_failed_version(saved['latest_version'])
        return
    _do_update_check()


def _startup_update_check():
    time.sleep(5)
    while True:
        try:
            _maybe_update_check()
        except Exception as e:
            log.warning(f"Scheduled update check failed: {e}")
        time.sleep(UPDATE_WAKE_INTERVAL)


@updater_bp.route('/api/update-status')
def update_status():
    from config import load_state, __version__, IS_PORTABLE
    state = load_state()
    return jsonify({
        'current_version': __version__,
        'auto_check': state.get('check_for_updates', True),
        'beta_updates': state.get('beta_updates', False),
        'update_available': _update_cache.get('available', False),
        'latest_version': _update_cache.get('latest_version'),
        'checked': bool(_update_cache),
        'error': _update_cache.get('error'),
        'is_portable': IS_PORTABLE,
        'seen': bool(_update_cache.get('latest_version')) and
                state.get('update_seen_version') == _update_cache.get('latest_version'),
    })

@updater_bp.route('/api/update-seen', methods=['POST'])
def update_seen():
    """Record that the user opened the menu while these updates were showing, so
    the hamburger dot stays off for them on later page loads."""
    from flask import request
    from config import save_state, load_state
    data = request.get_json(silent=True) or {}
    updates = {}
    if data.get('version'):
        updates['update_seen_version'] = data['version']
    plugins = data.get('plugins')
    if isinstance(plugins, dict) and plugins:
        seen = dict(load_state().get('plugin_updates_seen') or {})
        seen.update(plugins)
        updates['plugin_updates_seen'] = seen
    if updates:
        save_state(updates)
    return jsonify({'status': 'ok'})

def _flatpak_install_scope(app_id):
    """'--user' or '--system' for the installation of the *running* copy.

    The same app-id can be installed in both scopes at once, so "does a
    --user copy exist" (the fallback below) says nothing about which one is
    running. /.flatpak-info's [Instance] app-path names the running copy's
    installation, so read that first."""
    import configparser
    cp = configparser.ConfigParser()
    try:
        cp.read('/.flatpak-info')
        app_path = cp.get('Instance', 'app-path', fallback='')
    except Exception:
        app_path = ''
    if '/var/lib/flatpak/' in app_path:
        return '--system'
    if '/.local/share/flatpak/' in app_path or app_path.startswith(os.path.expanduser('~') + os.sep):
        return '--user'
    user_check = host_run(['flatpak', 'info', '--user', app_id], capture_output=True, text=True)
    return '--user' if user_check.returncode == 0 else '--system'

@updater_bp.route('/api/flatpak-scope')
def flatpak_scope():
    """Lets the update confirmation warn about system-wide installs, which need admin approval to update."""
    if not IN_FLATPAK:
        return jsonify({'system': False})
    app_id = _running_flatpak_app_id()
    return jsonify({'system': _flatpak_install_scope(app_id) == '--system', 'app_id': app_id})

@updater_bp.route('/api/check-update', methods=['POST'])
def check_update():
    from config import __version__, IS_PORTABLE, load_state
    _do_update_check()
    return jsonify({
        'update_available': _update_cache.get('available', False),
        'latest_version': _update_cache.get('latest_version'),
        'current_version': __version__,
        'error': _update_cache.get('error'),
        'is_portable': IS_PORTABLE,
        'seen': bool(_update_cache.get('latest_version')) and
                load_state().get('update_seen_version') == _update_cache.get('latest_version'),
    })

@updater_bp.route('/api/reset-update-cache', methods=['POST'])
def reset_update_cache():
    _update_cache.clear()
    from config import save_state
    save_state({'update_check_cache': {}})
    return jsonify({'status': 'ok'})

def _rb_begin(kind, snapshot_code):
    """Snapshot what the update will replace and mark it in flight. Returns
    True when a rollback is possible. Any failure here is logged and the update
    goes ahead unprotected: a missing safety net must not block updating."""
    from config import __build__
    try:
        os.makedirs(rollback.rb_dir(BASE_DIR), exist_ok=True)
        rollback.backup_data(BASE_DIR)
        if snapshot_code() is False:
            raise RuntimeError('no code snapshot taken')
        if kind == 'source':
            # The zip is about to replace rollback.py; the watchdog runs this copy.
            shutil.copy2(os.path.join(os.path.dirname(os.path.abspath(rollback.__file__)), 'rollback.py'),
                         os.path.join(rollback.rb_dir(BASE_DIR), 'watchdog.py'))
        rollback.begin(BASE_DIR, kind, __build__, _update_cache.get('latest_version') or '')
        return True
    except Exception:
        log.warning("Update rollback unavailable; updating without a safety net", exc_info=True)
        rollback.abort(BASE_DIR)
        return False


class _Done:
    """Stands in for a Popen whose work is already finished."""
    def __init__(self, rc):
        self.rc = rc

    def wait(self):
        return self.rc


def _rb_flatpak_copy_installed(app_id, data_home, ref):
    """Copy the installed version's commit into a small local OSTree repository
    at .rollback/repo (about 3 seconds), plus .rollback/repo.ref naming the ref.
    The watchdog installs it back from there if the update fails. Only needs
    the flatpak command (`flatpak build-commit-from`), not ostree. True on
    success; on failure the partial repo is removed."""
    rb = rollback.rb_dir(BASE_DIR)
    repo = os.path.join(rb, 'repo')
    try:
        origin = host_run(['flatpak', 'info', '--user', '--show-origin', app_id],
                          capture_output=True, text=True).stdout.strip()
        if not origin:
            return False
        shutil.rmtree(repo, ignore_errors=True)
        rollback.make_empty_ostree_repo(repo)
        r = host_run(['flatpak', 'build-commit-from', '--src-repo=' + os.path.join(data_home, 'flatpak', 'repo'),
                      f'--src-ref={origin}:{ref}', repo, ref], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip())
        r = host_run(['flatpak', 'build-update-repo', repo], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip())
        with open(os.path.join(rb, 'repo.ref'), 'w', encoding='utf-8') as f:
            f.write(ref)
        return True
    except Exception as e:
        log.warning(f"Could not copy the installed version into a rollback repo: {e}")
        shutil.rmtree(repo, ignore_errors=True)
        return False


def _rb_flatpak_export_start(app_id):
    """Save the installed version so it can be put back. Returns something with
    wait() -> 0 on success, or None if nothing could be started.

    The fast way copies the commit into a local repo (seconds). If that fails
    (an old flatpak, say) it falls back to `flatpak build-bundle` into
    .rollback/old.flatpak, which compresses the whole app and takes a couple of
    minutes, so that one is left running while the new bundle downloads."""
    try:
        data_home = host_run(['sh', '-c', 'printf %s "${XDG_DATA_HOME:-$HOME/.local/share}"'],
                             capture_output=True, text=True).stdout.strip()
        ref = host_run(['flatpak', 'info', '--user', '--show-ref', app_id],
                       capture_output=True, text=True).stdout.strip()
        branch = ref.split('/')[3] if ref.count('/') == 3 else 'master'
        os.makedirs(rollback.rb_dir(BASE_DIR), exist_ok=True)
        if ref.count('/') == 3 and _rb_flatpak_copy_installed(app_id, data_home, ref):
            return _Done(0)
        out = os.path.join(rollback.rb_dir(BASE_DIR), 'old.flatpak')
        if os.path.exists(out):
            os.remove(out)
        return host_popen(['flatpak', 'build-bundle', os.path.join(data_home, 'flatpak', 'repo'),
                           out, app_id, branch],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        log.warning("Could not start exporting the installed version", exc_info=True)
        return None


@updater_bp.route('/api/perform-update', methods=['POST'])
def perform_update():
    from config import IS_PORTABLE, __build__
    if IS_PORTABLE:
        return jsonify({'status': 'error', 'message': 'Portable builds update manually — download the new zip from GitHub.'}), 400
    if not _update_cache.get('available'):
        return jsonify({'status': 'error', 'message': 'No update available'}), 400

    def _do_update():
        import tempfile, urllib.request, ssl
        time.sleep(0.5)  # let the HTTP response send first

        def _fetch(url, dest):
            """Download url to dest, retrying without SSL verification on SSL errors."""
            try:
                urllib.request.urlretrieve(url, dest)
            except ssl.SSLError as exc:
                log.warning(f"SSL error downloading update ({exc}), retrying without verification")
                ctx = ssl._create_unverified_context()
                with urllib.request.urlopen(url, context=ctx) as r, open(dest, 'wb') as f:
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)

        _update_dl_state['status'] = 'downloading'
        _update_dl_state['error'] = None
        _update_dl_state['fix_command'] = None
        try:
            if IN_FLATPAK:
                # Flatpak: download the new bundle under $HOME (a
                # flatpak-spawn --host process can't see the sandbox's
                # private /tmp), install it via the host's flatpak, then
                # relaunch. /app stays mounted to the old version for the
                # life of this process, so a fresh process is required.
                url = _update_cache.get('flatpak_url')
                if not url:
                    log.error("perform-update: no flatpak URL cached")
                    # Invalidate the cache — a missing asset URL usually means CI
                    # hadn't finished building it when we checked. Without this,
                    # "Go Back" (a page reload) re-reads the same stale cache and
                    # lands right back on "Install Update", replaying the same
                    # failure even after the asset shows up on GitHub.
                    _update_cache.clear()
                    _update_dl_state.update({'status': 'error', 'error': 'No flatpak bundle URL cached', 'manual_url': None})
                    return
                bundle_path = os.path.join(BASE_DIR, 'playdate-update.flatpak')
                log.info(f"Downloading flatpak bundle: {url}")
                _update_dl_state['manual_url'] = url

                app_id = _running_flatpak_app_id()

                # Reinstall into whichever scope this install already
                # lives in, rather than always trying --user first. That
                # blind "--user, fall back to --system on failure" logic
                # could succeed at creating a brand new --user copy
                # alongside an existing --system one (or vice versa)
                # instead of updating the copy actually running — since
                # we're IN_FLATPAK right now, the app is guaranteed to be
                # installed in at least one of the two scopes already.
                scope = _flatpak_install_scope(app_id)

                # Save the version that is installed now so it can be put
                # back: seconds normally, a couple of minutes on the slow
                # fallback (which runs while the new bundle downloads).
                # --system installs can't update themselves anyway (Polkit),
                # so only --user is covered.
                export = _rb_flatpak_export_start(app_id) if scope == '--user' else None
                _fetch(url, bundle_path)
                protected = False
                if export is not None:
                    export_ok = export.wait() == 0
                    protected = export_ok and _rb_begin('flatpak', lambda: True)
                    if not export_ok:
                        log.warning("Could not export the installed version; updating without a safety net")
                        rollback.abort(BASE_DIR)

                log.info(f"Installing flatpak bundle ({scope}): {bundle_path}")
                result = host_run(
                    ['flatpak', 'install', scope, '-y', '--reinstall', bundle_path],
                    capture_output=True, text=True
                )
                if result.returncode != 0:
                    log.error(f"perform-update: flatpak install failed: {result.stderr.strip()}")
                    if protected:
                        rollback.abort(BASE_DIR)   # nothing was replaced
                    if scope == '--system':
                        # Polkit refuses a system install with no terminal to prompt on.
                        # Keep the already-downloaded bundle and hand the user the
                        # command that installs it with admin rights. (`flatpak update`
                        # isn't offered: it only sees releases published to the ostree
                        # remote, and betas never are -- it reported "Nothing to update".)
                        _update_dl_state.update({
                            'status': 'error',
                            'error': 'System-wide installs need administrator approval, so PlayDate can\'t update itself. Close PlayDate, run this in a terminal, then reopen it:',
                            'fix_command': f'sudo flatpak install --system -y --reinstall "{bundle_path}"',
                            'manual_url': None,
                        })
                        return
                    _update_dl_state.update({'status': 'error', 'error': f'flatpak install failed: {result.stderr.strip()}'})
                try:
                    os.remove(bundle_path)
                except OSError:
                    pass
                if result.returncode != 0:
                    return

                # In Steam Deck Game Mode a bare `flatpak run` gets no window
                # surface -- gamescope only composites what Steam launched, so
                # the app would just vanish. Ask Steam to relaunch the shortcut
                # instead ($SteamGameId is the rungameid, set in the launched
                # env). Falls back to `flatpak run` off-Deck / if it's unset.
                from config import _is_steam_deck_session
                _sgid = os.environ.get('SteamGameId', '')
                try:
                    if protected:
                        # A host-side watchdog starts the new version and puts the
                        # old one back if it fails to come up (see rollback.py).
                        # On the Deck, Steam does the launching, so it can only
                        # watch whether the app is running, not its exit code.
                        deck = _is_steam_deck_session() and _sgid.isdigit()
                        launch = f'exec steam "steam://rungameid/{_sgid}"' if deck else f'exec flatpak run {app_id}'
                        script = os.path.join(rollback.rb_dir(BASE_DIR), 'watchdog.sh')
                        with open(script, 'w', encoding='utf-8') as f:
                            f.write(rollback.FLATPAK_WATCHDOG_SH)
                        log.info("Relaunching under the rollback watchdog (%s)", 'observe' if deck else 'child')
                        # Hand it to a throwaway host shell that backgrounds it under
                        # setsid and exits at once. Spawned directly, the
                        # flatpak-spawn client would stay alive inside this sandbox for
                        # as long as the watchdog runs, which keeps the OLD instance
                        # listed (and Steam's "running" state held) the whole time.
                        host_popen(['sh', '-c', 'setsid "$@" >/dev/null 2>&1 </dev/null &', 'sh',
                                    'sh', script, BASE_DIR, app_id, 'observe' if deck else 'child', launch,
                                    _update_cache.get('latest_version') or '', __build__],
                                   start_new_session=True, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    elif _is_steam_deck_session() and _sgid.isdigit():
                        # `steam steam://rungameid/<id>` forwards to the running
                        # Steam and relaunches the shortcut. `xdg-open` for the
                        # same URL does NOT reach Steam from a flatpak-spawn
                        # --host context (confirmed on a Deck) -- it goes
                        # through a desktop-file lookup that doesn't forward.
                        # The sleep lets this process fully exit first, so Steam
                        # doesn't see the shortcut as still-running and no-op.
                        log.info("Relaunching via Steam (rungameid %s)", _sgid)
                        host_popen(['sh', '-c', f'sleep 2; exec steam "steam://rungameid/{_sgid}"'],
                                   start_new_session=True)
                    else:
                        # Same reasoning as the Deck branch above: without a
                        # delay, the new process's own _port_in_use() check
                        # (main.py) can run before this process has actually
                        # torn down and released port 5000 -- confirmed live
                        # via the same pattern in qt_renderer.py's swap-toggle
                        # (which copied this relaunch code): the relaunched
                        # window opened straight to the "PlayDate is already
                        # running" fallback screen instead of the real app.
                        log.info("Relaunching via flatpak run")
                        host_popen(['sh', '-c', f'sleep 2; exec flatpak run {app_id}'],
                                   start_new_session=True)
                except Exception as _re:
                    # The update itself is already installed -- a relaunch
                    # hiccup shouldn't report the whole thing as failed.
                    log.warning("perform-update: relaunch failed, user must reopen manually: %s", _re)
            elif getattr(sys, 'frozen', False):
                # Windows frozen exe: download installer and launch it
                url = _update_cache.get('installer_url')
                if not url:
                    log.error("perform-update: no installer URL cached")
                    _update_cache.clear()  # see flatpak branch above for why
                    _update_dl_state.update({'status': 'error', 'error': 'No installer URL cached', 'manual_url': None})
                    return
                tmp = os.path.join(tempfile.gettempdir(), 'PlayDate-Setup.exe')
                log.info(f"Downloading installer: {url}")
                _update_dl_state['manual_url'] = url
                _fetch(url, tmp)
                # The running exe's own name, not a literal: a renamed build ships a
                # differently named exe, and it is this (old) version's watchdog
                # that has to recognise it.
                own_exe = os.path.basename(sys.executable)
                if _rb_begin('frozen', lambda: rollback.snapshot_frozen(BASE_DIR, own_exe)):
                    # Runs from the copy of this exe taken just now (the installer
                    # replaces the real one) and watches for the new version the
                    # installer starts.
                    new_names = [n for n in (*rollback.ALT_EXE_NAMES, own_exe)]
                    subprocess.Popen(
                        [os.path.join(rollback.rb_dir(BASE_DIR), 'code', rollback.WATCHDOG_EXE), '--pd-watchdog',
                         '--base-dir', BASE_DIR, '--kind', 'frozen',
                         '--launch', json.dumps([os.path.join(BASE_DIR, own_exe)]),
                         '--exe-name', ','.join(new_names)],
                        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                                      | subprocess.CREATE_NO_WINDOW,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                log.info(f"Launching installer: {tmp}")
                subprocess.Popen(
                    [tmp],
                    creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                )
            else:
                # Linux/macOS from source: download zip, extract over BASE_DIR, pip, restart
                import zipfile
                url = _update_cache.get('zipball_url')
                if not url:
                    log.error("perform-update: no zipball URL cached")
                    _update_cache.clear()  # see flatpak branch above for why
                    _update_dl_state.update({'status': 'error', 'error': 'No zipball URL cached', 'manual_url': None})
                    return
                tmp_zip = os.path.join(tempfile.gettempdir(), 'playdate-update.zip')
                log.info(f"Downloading source zip: {url}")
                _update_dl_state['manual_url'] = url
                _fetch(url, tmp_zip)
                log.info(f"Extracting to {BASE_DIR}")
                with zipfile.ZipFile(tmp_zip) as zf:
                    members = zf.namelist()
                    prefix = members[0].split('/')[0] + '/' if members else ''
                    rels = [m[len(prefix):] for m in members if not m.endswith('/') and m[len(prefix):]]
                    protected = _rb_begin('source', lambda: rollback.snapshot_source(BASE_DIR, rels))
                    try:
                        for member in members:
                            rel = member[len(prefix):]
                            if not rel:
                                continue
                            target = os.path.join(BASE_DIR, rel)
                            if member.endswith('/'):
                                os.makedirs(target, exist_ok=True)
                            else:
                                os.makedirs(os.path.dirname(target), exist_ok=True)
                                with zf.open(member) as src, open(target, 'wb') as dst:
                                    dst.write(src.read())
                    except Exception:
                        # A half-extracted tree is worse than the old version.
                        if protected:
                            log.error("Extraction failed; restoring the previous version", exc_info=True)
                            rollback.restore_source(BASE_DIR)
                            rollback.abort(BASE_DIR)
                        raise

                try:
                    if _stamp_source_build(BASE_DIR, _update_cache.get('latest_version')):
                        log.info("Stamped __build__ = %s", _update_cache.get('latest_version'))
                except Exception:
                    log.warning("Could not stamp __build__ after extracting", exc_info=True)

                venv_pip = os.path.join(BASE_DIR, '.venv', 'bin', 'pip')
                if os.path.exists(venv_pip):
                    log.info("Running pip install -r requirements.txt")
                    subprocess.run(
                        [venv_pip, 'install', '-r', os.path.join(BASE_DIR, 'requirements.txt')],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                    )

                launcher = os.path.join(BASE_DIR, 'playdate-launch.sh')
                launch = [launcher] if os.path.exists(launcher) \
                    else [sys.executable, os.path.join(BASE_DIR, 'main.py')]
                if protected:
                    # The watchdog is the old version's copy of rollback.py, taken
                    # before the zip replaced it. It starts the new version and
                    # restores the old one if that fails to come up.
                    subprocess.Popen(
                        [sys.executable, os.path.join(rollback.rb_dir(BASE_DIR), 'watchdog.py'), 'watch',
                         '--base-dir', BASE_DIR, '--kind', 'source', '--launch', json.dumps(launch)],
                        start_new_session=True, stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    subprocess.Popen(launch, start_new_session=True)
        except Exception as e:
            log.error(f"perform-update failed: {e}", exc_info=True)
            _update_dl_state.update({'status': 'error',
                                    'error': 'Update failed. Check playdate.log for details.'})
            return
        os._exit(0)

    threading.Thread(target=_do_update, daemon=True).start()
    return jsonify({'status': 'ok'})

@updater_bp.route('/api/update-dl-status')
def update_dl_status():
    return jsonify(_update_dl_state)


def _relaunch():
    """Spawn a fresh PlayDate process; the caller then exits this one. Same
    relaunch strategy as perform_update()'s _do_update() (Flatpak `flatpak run`
    / Steam rungameid, frozen exe, source launcher/interpreter), minus the
    update step -- used by /api/restart to pick up a downloaded plugin update.

    Every branch delays the child ~2s so this process fully exits and releases
    port 5000 first; otherwise the new process's own _choose_port() check
    (main.py) can fire early and land on the 'already running' fallback screen
    (confirmed live via the same pattern in the updater's own relaunch)."""
    if IN_FLATPAK:
        from config import _is_steam_deck_session
        app_id = _running_flatpak_app_id()
        _sgid = os.environ.get('SteamGameId', '')
        if _is_steam_deck_session() and _sgid.isdigit():
            log.info("Restart: relaunching via Steam (rungameid %s)", _sgid)
            host_popen(['sh', '-c', f'sleep 2; exec steam "steam://rungameid/{_sgid}"'],
                       start_new_session=True)
        else:
            log.info("Restart: relaunching via flatpak run %s", app_id)
            host_popen(['sh', '-c', f'sleep 2; exec flatpak run {app_id}'],
                       start_new_session=True)
    elif getattr(sys, 'frozen', False):
        log.info("Restart: relaunching frozen exe %s", sys.executable)
        subprocess.Popen(
            f'ping -n 3 127.0.0.1 >nul & "{sys.executable}"', shell=True,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        launcher = os.path.join(BASE_DIR, 'playdate-launch.sh')
        target = f'"{launcher}"' if os.path.exists(launcher) \
            else f'"{sys.executable}" "{os.path.join(BASE_DIR, "main.py")}"'
        log.info("Restart: relaunching %s", target)
        subprocess.Popen(['sh', '-c', f'sleep 2; exec {target}'], start_new_session=True)


@updater_bp.route('/api/restart', methods=['POST'])
def restart():
    """Relaunch PlayDate in place. No update, no download -- just a clean
    process restart so a freshly-downloaded plugin update gets loaded."""
    def _do_restart():
        time.sleep(0.5)  # let the HTTP response send first
        try:
            _relaunch()
        except Exception as e:
            log.error("restart: relaunch failed: %s", e, exc_info=True)
            return  # don't kill the running process if we couldn't start a new one
        os._exit(0)

    threading.Thread(target=_do_restart, daemon=True).start()
    return jsonify({'status': 'ok'})


# ── Install Zest from PlayDate ───────────────────────────────────────────────
# PlayDate's last release points to Zest, its successor (a separate app). Its Install Zest button installs the Zest that
# matches this install, so nobody has to pick a download or paste a command:
#   mac       Zest's install script (the only way on a Mac: a browser download of an un-notarized app never opens).
#             It asks nothing, needs no administrator, and checks the download itself. Zest.app goes in ~/Applications.
#   flatpak   Zest's Flatpak bundle, installed --user on the host (the bundle brings the GNOME runtime from Flathub).
#   linux     a source install: the same install script (~/.local/share/zest, a menu entry).
#   setup     Windows, installed copy: Zest-Setup.exe, run silently (per user, %USERPROFILE%\Zest).
#   portable  Windows, portable copy: the portable zip, unpacked into a Zest folder next to this one.
# Every download is checked against the release's SHA256SUMS. Anything that fails offers the download page instead.
ZEST_REPO = 'RobbyRatpoison/Zest'
ZEST_INSTALL_SH = f'https://raw.githubusercontent.com/{ZEST_REPO}/main/install.sh'
ZEST_FLATPAK_ID = 'io.github.robbyratpoison.Zest'
_zest_install = {'status': 'idle', 'lines': [], 'error': None}   # idle|running|done|error
_zest_install_lock = threading.Lock()


def zest_install_kind():
    from config import IS_PORTABLE
    if IN_FLATPAK:
        return 'flatpak'
    if sys.platform == 'darwin':
        return 'mac'
    if sys.platform.startswith('linux'):
        return 'linux'
    if sys.platform == 'win32' and getattr(sys, 'frozen', False):
        return 'portable' if IS_PORTABLE else 'setup'
    return None   # Windows from source: the download page


def _zest_program():
    """Where Zest's program is once installed this way (for Open Zest), or None."""
    kind = zest_install_kind()
    if kind == 'mac':
        return os.path.expanduser('~/Applications/Zest.app')
    if kind == 'linux':
        return os.path.join(os.environ.get('XDG_DATA_HOME') or os.path.expanduser('~/.local/share'), 'zest', 'app', 'zest')
    if kind == 'setup':
        return os.path.join(os.environ.get('USERPROFILE') or os.path.expanduser('~'), 'Zest', 'Zest.exe')
    if kind == 'portable':
        return os.path.join(os.path.dirname(os.path.abspath(BASE_DIR)), 'Zest', 'Zest.exe')
    return None


def _zest_installed():
    kind = zest_install_kind()
    if kind == 'flatpak':
        try:
            return host_run(['flatpak', 'info', ZEST_FLATPAK_ID], capture_output=True, text=True, timeout=20).returncode == 0
        except Exception:
            return False
    prog = _zest_program()
    return bool(prog) and os.path.exists(prog)


def _zest_say(line):
    _zest_install['lines'] = (_zest_install['lines'] + [line])[-6:]


def _zest_download(name, dest, sums):
    """Download one file of Zest's latest release to dest and check it against SHA256SUMS."""
    import hashlib
    import requests as _req
    _zest_say('Downloading Zest… 0%')
    with _req.get(f'https://github.com/{ZEST_REPO}/releases/latest/download/{name}', stream=True, timeout=60, headers={'User-Agent': 'PlayDate-App'}) as r:
        r.raise_for_status()
        total = int(r.headers.get('content-length') or 0)
        got, h, last = 0, hashlib.sha256(), -1
        with open(dest, 'wb') as f:
            for chunk in r.iter_content(256 * 1024):
                f.write(chunk); h.update(chunk); got += len(chunk)
                pct = int(got * 100 / total) if total else 0
                if pct != last:
                    last = pct
                    _zest_install['lines'] = _zest_install['lines'][:-1] + [f'Downloading Zest… {pct}%']
    want = sums.get(name)
    if not want or want != h.hexdigest():
        raise RuntimeError('the download is damaged (checksum mismatch). Nothing was installed')


def _zest_sums():
    import requests as _req
    r = _req.get(f'https://github.com/{ZEST_REPO}/releases/latest/download/SHA256SUMS', timeout=30, headers={'User-Agent': 'PlayDate-App'})
    r.raise_for_status()
    sums = {}
    for line in r.text.splitlines():
        parts = line.split()
        if len(parts) == 2:
            sums[parts[1].lstrip('*')] = parts[0].lower()
    return sums


def _zest_asset(sums, suffix):
    for name in sums:
        if name.endswith(suffix):
            return name
    raise RuntimeError(f'the latest Zest release has no {suffix} file')


def _zest_run_script():
    import tempfile
    import requests as _req
    tmp = tempfile.mkdtemp(prefix='zest-install-')
    try:
        r = _req.get(ZEST_INSTALL_SH, timeout=30, headers={'User-Agent': 'PlayDate-App'})
        r.raise_for_status()
        script = os.path.join(tmp, 'install.sh')
        with open(script, 'w') as f:
            f.write(r.text)
        env = dict(os.environ)
        env['PATH'] = env.get('PATH', '') + ':/usr/bin:/bin:/usr/sbin:/sbin'
        p = subprocess.Popen(['/bin/sh', script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env, text=True, errors='replace')
        for raw in p.stdout:
            # curl's progress bar redraws one line with carriage returns: keep only its last state, as a percentage
            line = raw.rstrip('\n').split('\r')[-1].strip()
            m = re.search(r'(\d+(?:\.\d+)?)%$', line)
            if m:
                line = f'Downloading Zest… {round(float(m.group(1)))}%'
            elif line and not line.strip('#=- '):
                continue
            if line:
                _zest_say(line)
        code = p.wait(timeout=900)
        if code != 0:
            raise RuntimeError(_zest_install['lines'][-1] if _zest_install['lines'] else f'the install script stopped (exit code {code})')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _run_zest_install():
    import tempfile
    kind = zest_install_kind()
    tmp = None
    try:
        if kind in ('mac', 'linux'):
            _zest_run_script()
        elif kind == 'flatpak':
            sums = _zest_sums()
            name = _zest_asset(sums, '.flatpak')
            bundle = os.path.join(BASE_DIR, 'zest-install.flatpak')   # under $HOME: the host's flatpak cannot see the sandbox's /tmp
            tmp = bundle
            _zest_download(name, bundle, sums)
            _zest_say('Installing Zest (the first time this can take a few minutes)…')
            res = host_run(['flatpak', 'install', '--user', '-y', '--noninteractive', bundle], capture_output=True, text=True, timeout=1800)
            if res.returncode != 0:
                log.warning('[zest-install] flatpak install failed: %s', res.stderr.strip())
                raise RuntimeError('Flatpak could not install it' + (f' ({res.stderr.strip().splitlines()[-1]})' if res.stderr.strip() else ''))
        elif kind == 'setup':
            sums = _zest_sums()
            tmp = os.path.join(tempfile.gettempdir(), 'Zest-Setup.exe')
            _zest_download('Zest-Setup.exe', tmp, sums)
            _zest_say('Installing Zest…')
            # silent, per user (no administrator); /NOSTART=1: Open Zest starts it, as on every other system
            code = subprocess.call([tmp, '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/NOSTART=1'], timeout=900)
            if code != 0:
                raise RuntimeError(f'the installer stopped (exit code {code})')
        elif kind == 'portable':
            import zipfile
            sums = _zest_sums()
            tmp = os.path.join(tempfile.gettempdir(), 'Zest-Windows-Portable.zip')
            _zest_download('Zest-Windows-Portable.zip', tmp, sums)
            target = os.path.dirname(_zest_program())
            _zest_say('Unpacking Zest…')
            os.makedirs(target, exist_ok=True)
            with zipfile.ZipFile(tmp) as z:
                for member in z.namelist():
                    # the zip holds only the program files at its top level; refuse anything that would land elsewhere
                    if os.path.basename(member) != member or not member:
                        raise RuntimeError('the download has an unexpected layout. Nothing was installed')
                z.extractall(target)
        else:
            raise RuntimeError('this system has no automatic install')
        if not _zest_installed():
            raise RuntimeError('Zest is not where it should be after installing')
        _zest_install['status'] = 'done'
        log.info('[zest-install] Zest installed (%s)', kind)
    except Exception as e:
        log.warning('[zest-install] failed (%s): %s', kind, e)
        msg = str(e)
        if 'ConnectionError' in type(e).__name__ or 'Timeout' in type(e).__name__ or 'HTTPError' in type(e).__name__:
            msg = 'could not download Zest (check your internet connection)'
        _zest_install['error'] = msg
        _zest_install['status'] = 'error'
    finally:
        if tmp and kind != 'setup':
            try:
                os.remove(tmp)
            except OSError:
                pass


@updater_bp.route('/api/zest/install', methods=['POST'])
def zest_install_start():
    if not zest_install_kind():
        return jsonify({'error': 'Not available on this system.'}), 400
    with _zest_install_lock:
        if _zest_install['status'] != 'running':
            _zest_install.update(status='running', lines=[], error=None)
            threading.Thread(target=_run_zest_install, daemon=True).start()
    return jsonify(_zest_install)


@updater_bp.route('/api/zest/install-status')
def zest_install_status():
    installed = _zest_install['status'] == 'done' or (_zest_install['status'] == 'idle' and bool(zest_install_kind()) and _zest_installed())
    from config import _is_steam_deck_session
    # Started by Steam on a Deck (Game Mode): Zest can be installed from here but not opened, since a program PlayDate starts gets
    # no display there (found live: it crashed at once) and Game Mode only shows what Steam launched. Zest has to be added to Steam.
    return jsonify({**_zest_install, 'installed': installed, 'kind': zest_install_kind(), 'steam_only': _is_steam_deck_session()})


@updater_bp.route('/api/zest/open', methods=['POST'])
def zest_open():
    kind = zest_install_kind()
    try:
        if kind == 'flatpak':
            # detached on the host, so Zest outlives this sandbox
            host_popen(['sh', '-c', f'setsid flatpak run {ZEST_FLATPAK_ID} >/dev/null 2>&1 &'])
        elif kind == 'mac':
            subprocess.Popen(['open', _zest_program()])
        elif kind in ('linux', 'setup', 'portable'):
            prog = _zest_program()
            if not os.path.exists(prog):
                return jsonify({'error': 'Zest is not installed.'}), 400
            flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if sys.platform == 'win32' else 0
            subprocess.Popen([prog], cwd=os.path.dirname(prog), creationflags=flags, start_new_session=sys.platform != 'win32',
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            return jsonify({'error': 'Not available on this system.'}), 400
    except Exception as e:
        log.warning('[zest-install] could not open Zest: %s', e)
        return jsonify({'error': 'Could not open Zest.'}), 500
    return jsonify({'status': 'ok'})
