/**
 * input.js — Gamepad navigation for PlayDate
 * Loaded globally via base.html. Self-contained IIFE, no exports.
 */
(function () {
    'use strict';

    // ── Crash detection ───────────────────────────────────────────────────────
    window.addEventListener('error', e => {
        console.error('[input.js] Uncaught error:', e.message, 'at', e.filename, e.lineno);
    });
    window.addEventListener('unhandledrejection', e => {
        console.error('[input.js] Unhandled promise rejection:', e.reason);
    });

    // Launched as a Steam shortcut on a Steam Deck (Game Mode / Big Picture).
    // There, WebKitGTK's own gamepad support grabs the built-in controller's
    // hidraw node at startup, disables its firmware "lizard mode" emulation
    // and fights Steam Input over it -- doubled / dropped input in the Steam
    // overlay and library. On that path the hidraw node is blocked
    // (flatpak/libnohidraw.c), this file never touches the Gamepad API (see
    // the poll-loop startup below), and main.py's gamepad_reader.py feeds
    // Steam's virtual pad in as window._pdPad. Every other platform --
    // desktop Linux, Windows, macOS, a Deck app launched outside Steam --
    // keeps the full Gamepad API path unchanged.
    const _DECK_SESSION = window._STEAM_DECK_SESSION === true || window._EVDEV_PAD === true;   // true: read the evdev-fed window._pdPad, never the Gamepad API

    // Steam Deck/gamescope: while PlayDate is backgrounded (the Steam overlay,
    // the Deck home screen, or an install popup is frontmost), Steam Input can
    // still synthesize real keyboard events for controller buttons under some
    // layouts — D-pad -> arrow keys, A -> Enter/Space, etc. Those are trusted
    // DOM KeyboardEvents that never touch the Gamepad API, so _pollLoop's
    // focus guard can't see them: the grid scrolls and buttons activate
    // behind the overlay regardless. window._nativeWindowActive (set from
    // gamescope's real focus atoms, see gamescope_focus.py) tells us when
    // we're backgrounded; swallow navigation keys entirely in that state, in
    // the capture phase before anything else -- including the browser's own
    // default scroll/activation -- can act on them.
    const _BG_SWALLOW_KEYS = new Set([
        'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight',
        'Enter', ' ', 'Spacebar', 'PageUp', 'PageDown', 'Home', 'End', 'Tab',
    ]);
    window.addEventListener('keydown', e => {
        if (window._nativeWindowActive === false && _BG_SWALLOW_KEYS.has(e.key)) {
            e.preventDefault();
            e.stopImmediatePropagation();
        }
    }, true);
    window.addEventListener('keyup', e => {
        if (window._nativeWindowActive === false && _BG_SWALLOW_KEYS.has(e.key)) {
            e.preventDefault();
            e.stopImmediatePropagation();
        }
    }, true);

    document.addEventListener('keydown', e => {
        if (e.key === 'Escape') {
            // While Gamepad Setup's live view is showing it suppresses every button, including B,
            // down to a deliberate hold (see _pollLoop) so buttons can be tested without instantly
            // closing it. Steam Input's default
            // Desktop Mode layout synthesizes a real Escape keydown for some
            // buttons (e.g. Start) independent of the Gamepad API polling that
            // capture mode guards, so it needs its own check here too.
            const gpOpen = id => { const m = document.getElementById(id); return !!m && m.style.display !== 'none' && m.style.display !== ''; };
            if ((window._gpdLive === true && gpOpen('gamepad-diag-modal')) || window._gpwRecording?.() || gpOpen('gamepad-names-modal')) return;
            // A focused text field takes priority over closing the modal
            // underneath it — see the identical check in _handleB() for why:
            // gamescope's on-screen keyboard (Steam Deck) dismisses itself on
            // B, and the same press appears here as a synthesized Escape
            // keydown while a text field has focus, not as a gamepad button
            // press picked up by the RAF poll loop. Without this, that one
            // press both closes the keyboard and the modal underneath it.
            if (_isTextEntryFocused()) {
                document.activeElement.blur();
                return;
            }
            // Close dropdown first — must precede modal checks since the modal is still visible underneath
            if (_state.zone === 'dropdown') {
                _closeAnyOpenModal();
                _syncFocus();
                return;
            }
            // Close edit/filter modals (global close fns, checked first)
            const editModal = document.getElementById('editModal');
            if (editModal && editModal.style.display !== 'none') {
                if (_state.zone === 'modal') _popZone();
                if (typeof closeModal === 'function') closeModal();
                return;
            }
            const filterModal = document.getElementById('filterModal');
            if (filterModal && filterModal.style.display !== 'none') {
                if (_state.zone === 'modal') _popZone();
                if (typeof closeFilterModal === 'function') closeFilterModal();
                return;
            }
            const viewModal = document.getElementById('viewModal');
            if (viewModal && viewModal.style.display !== 'none') {
                if (_state.zone === 'modal') _popZone();
                if (typeof closeViewModal === 'function') closeViewModal();
                return;
            }
            // Close any other open modal (tools page, bulk edit, etc.)
            _closeAnyOpenModal();
            return;
        }
        if (e.key === 'ArrowUp' || e.key === 'ArrowDown' || e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
            // Steam Input's default Desktop Mode controller layout binds the
            // D-pad (not the analog stick) to arrow keys, independent of the
            // Gamepad API polling in _pollLoop() below — which already moves
            // modal focus correctly per zone. Without this, the same D-pad
            // press both navigates the modal (via Gamepad API) and scrolls/
            // moves the page behind it (via the synthetic key's default
            // action), since the browser has no idea a modal is covering it.
            // Skipped while a text field has real focus so actual keyboard
            // users can still move the text cursor normally with arrow keys.
            // The hamburger menu isn't in _anyWatchedOpen()'s registry at all —
            // it's tracked as its own 'dropdown' zone, not a registered modal —
            // so it needs an explicit check here too.
            if ((_anyWatchedOpen() || _state.zone === 'dropdown') && !_isTextEntryFocused()) {
                e.preventDefault();
            }
        }
    });

    // ── Page detection ────────────────────────────────────────────────────────
    const PAGE = (() => {
        const p = window.location.pathname;
        if (p === '/' || p === '') return 'home';
        if (p.startsWith('/library')) return 'library';
        if (p.startsWith('/pick')) return 'pick';
        return 'other';
    })();

    const PAGE_URLS = ['/', '/library', '/pick'];

    function _currentPageIdx() {
        const p = window.location.pathname;
        if (p === '/' || p === '') return 0;
        for (let i = 1; i < PAGE_URLS.length; i++) {
            if (p.startsWith(PAGE_URLS[i])) return i;
        }
        return 0;
    }

    // ── State ─────────────────────────────────────────────────────────────────
    const _state = {
        active:           false,
        zone:             'nav',
        prevZone:         'content',
        prevRow:          null,
        prevCol:          null,
        prevModalFocused: null,  // DOM element saved when pushing sub-zone from modal
        row:              0,
        col:              0,
        savedCol:         0,
        subItem:          -1,
        modalFocused:     null,
        focusedAppid:     null,
        activeInput:      null,
        reorderEl:        null,  // <li> currently held for platform-priority reordering
    };

    // Shelf row currently held for gamepad drag-reorder (separate from _state.reorderEl
    // which is only for modal platform-priority <li> reordering).
    let _shelfGpDragEl = null;

    // Expose focusedAppid so library.html's observeCards can re-apply the class
    window._inputMgr = {
        get focusedAppid() { return _state.focusedAppid; },
        get active() { return _state.active; },
        suppressForGame() {
            _gameSuppressed = true;
            _pgrepsDetected = false;
            safeSession.setItem('pd_game_running', '1');
            _clearGamepadState();
            _watchForGameClose();
            document.dispatchEvent(new CustomEvent('gamepad-suppression-change', { detail: { suppressed: true } }));
        },
        clearSuppression() {
            _gameSuppressed = false;
            safeSession.removeItem('pd_game_running');
            _clearGamepadState();
            document.dispatchEvent(new CustomEvent('gamepad-suppression-change', { detail: { suppressed: false } }));
        },
        // Called by main.py's GTK/Win32 focus handler. Only unsuppresses when
        // pgrep-based detection was never available (non-Steam games on Linux),
        // so Steam games aren't accidentally unsuppressed by launcher gaps.
        focusInUnsuppress() {
            if (!_pgrepsDetected) _unsuppressGamepad('focus-in (no pgrep detection)');
        },
        unsuppressGamepad() {
            _unsuppressGamepad('external call');
        },
        setGamepadEnabled(val) {
            _gamepadEnabled = val;
            if (!val && _state.active) _deactivate();
            _clearGamepadState();
        },
        setButtonRemaps(remaps) {
            _userRemap = {};
            if (remaps && typeof remaps === 'object') {
                for (const [k, v] of Object.entries(remaps))
                    _userRemap[parseInt(k, 10)] = v;
            }
        },
        setCapturing(val) { _capturing = val; },
        // Applied live so the Gamepad settings modal doesn't need a restart.
        setDeadzone(pct) { STICK_DEAD = pct / 100; window._GAMEPAD_DEADZONE = pct; },
        setRepeatTiming(initialMs, rateMs) { REPEAT_INITIAL = initialMs; REPEAT_RATE = rateMs; },
        // Dynamically register a lazily-created modal (e.g. plugin manage modals)
        registerModal(id) {
            if (_MODAL_IDS.includes(id)) return;
            // Insert before plugins-modal so manage modals close innermost-first
            const pluginsIdx = _MODAL_IDS.indexOf('plugins-modal');
            if (pluginsIdx >= 0) _MODAL_IDS.splice(pluginsIdx, 0, id);
            else _MODAL_IDS.push(id);
            _watchModal(id);
        },
    };

    let _gamepadEnabled = window._GAMEPAD_ENABLED !== false;
    let _capturing      = false; // true while remap modal is waiting for a button press

    let _userRemap = {};
    (function() {
        const r = window._BUTTON_REMAPS;
        if (r && typeof r === 'object') {
            for (const [k, v] of Object.entries(r))
                _userRemap[parseInt(k, 10)] = v;
        }
    })();

    // Track whether a gamepad has ever been seen this session (persisted across page loads)
    let _gpEverSeen = safeSession.getItem('pd_gp_seen') === '1';

    // Stamped whenever input.js focuses a text/number input via the gamepad A
    // button. Steam Deck's on-screen keyboard binds its own confirm gesture to
    // A and dismisses/confirms by synthesizing a real, trusted Enter keydown/
    // keyup on the focused element — indistinguishable from the user actually
    // pressing Enter. Any onkeyup="if (e.key==='Enter') ..." handler elsewhere
    // in the app should check window._inputMgr.justGamepadFocusedInput() first
    // so that gaining focus isn't immediately treated as also submitting.
    let _gpTextFocusAt = 0;
    function _stampGpTextFocus() { _gpTextFocusAt = Date.now(); }
    window._inputMgr.justGamepadFocusedInput = () => (Date.now() - _gpTextFocusAt) < 400;

    // ── Game-running suppression ──────────────────────────────────────────────
    // Set when a game launches; persists across the page reload that follows.
    // Cleared only when the user explicitly interacts with PlayDate (click/key).
    // This is the only reliable way to stop gamepad input while a game is running:
    // the gamepad is shared hardware and focus events don't fire in pywebview.
    let _gameSuppressed  = safeSession.getItem('pd_game_running') === '1';
    let _pgrepsDetected  = false; // true once pgrep returns a non-null result this session

    function _clearGamepadState() {
        _gp.prev          = {};
        _gp.heldSince     = {};
        _gp.lastRepeat    = {};
        _gp.stickDir      = null;
        _gp.stickHeld     = 0;
        _gp.stickRepeat   = 0;
        _gp.rStickHeldSince = 0;
        _gp.hatDir        = null;
        _gp.hatHeld       = 0;
        _gp.hatRepeat     = 0;
    }

    function _unsuppressGamepad(reason) {
        if (!_gameSuppressed) return;
        _gameSuppressed = false;
        safeSession.removeItem('pd_game_running');
        document.dispatchEvent(new CustomEvent('gamepad-suppression-change', { detail: { suppressed: false } }));
    }

    // Two-phase watcher: polls /api/game-running (checks Steam's reaper process on
    // Linux) to detect when a launched game actually closes, then unsuppresses the
    // gamepad and raises the PlayDate window regardless of where the window manager
    // sent focus after the game exited.
    function _watchForGameClose() {
        let gameStarted = false;
        let notRunningStreak = 0;
        let attempts = 0;
        const MAX_ATTEMPTS  = 90;   // 3 minutes at 2s intervals
        const CLOSE_CONFIRM = 1;    // consecutive not-running polls to confirm game closed

        function poll() {
            if (!_gameSuppressed) return; // already cleared by click
            if (++attempts > MAX_ATTEMPTS) {
                _unsuppressGamepad('watcher safety timeout');
                return;
            }
            fetch('/api/game-running')
                .then(r => r.json())
                .then(d => {
                    if (d.running === null) return; // unsupported platform — focusInUnsuppress() handles it
                    _pgrepsDetected = true;
                    if (d.running) {
                        gameStarted = true;
                        notRunningStreak = 0;
                        setTimeout(poll, 2000);
                    } else if (gameStarted) {
                        notRunningStreak++;
                        if (notRunningStreak >= CLOSE_CONFIRM) {
                            fetch('/api/raise-window', { method: 'POST' }).catch(() => {});
                            _unsuppressGamepad('watcher confirmed close');
                        } else {
                            setTimeout(poll, 2000);
                        }
                    } else {
                        // Game hasn't started yet (Steam loading), keep waiting
                        setTimeout(poll, 2000);
                    }
                })
                .catch(() => { notRunningStreak = 0; setTimeout(poll, 3000); });
        }

        setTimeout(poll, 1000);
    }

    // Also start watching if we're resuming suppressed state from a page reload
    if (_gameSuppressed) _watchForGameClose();

    document.addEventListener('mousedown', () => _unsuppressGamepad('mousedown'));

    // ── Gamepad polling state ─────────────────────────────────────────────────
    const _gp = {
        prev:        {},   // button index → bool
        heldSince:   {},   // button index → timestamp when first pressed
        lastRepeat:  {},   // button index → timestamp of last repeat fire
        stickDir:    null, // current stick direction or null
        stickHeld:   0,
        stickRepeat: 0,
        rStickHeldSince: 0, // timestamp the right stick (scroll) last crossed the dead zone, or 0 while released
        hatDir:      null, // current raw-axis hat-switch D-pad direction or null (see _pollHatFallback)
        hatHeld:     0,
        hatRepeat:   0,
    };

    // Tunable via Settings -> Gamepad; window._GAMEPAD_* are injected in
    // base.html from state.json (config.DEFAULT_STATE has the shipped
    // defaults). `let` rather than `const` so setDeadzone()/setRepeatTiming()
    // below can apply a change live without a page reload.
    let REPEAT_INITIAL  = window._GAMEPAD_REPEAT_INITIAL_MS ?? 400;
    let REPEAT_RATE     = window._GAMEPAD_REPEAT_RATE_MS ?? 150;
    let STICK_DEAD       = (window._GAMEPAD_DEADZONE ?? 35) / 100;
    // Gamepad Setup's live view exists to show raw button/axis state, so normal
    // app-level dispatch (A clicking the focused element, B closing modals)
    // is suppressed entirely while it's showing — otherwise neither button
    // could ever be observed pressed for more than a single frame. B hides the
    // live view, but only via a hold past this threshold, so a tap is safely just a tap.
    const GP_DIAG_CLOSE_HOLD_MS = 1500;
    // Hat-switch axes (evdev ABS_HAT0X/Y) report discrete -1/0/1, not a
    // continuous range, so a coarser threshold than STICK_DEAD is fine and
    // stays well clear of noise on genuinely analog axes.
    const HAT_DEAD         = 0.5;
    // A pair of axes is only treated as a leaked D-pad hat switch if both
    // values sit within this tolerance of a whole number (-1, 0, or 1) —
    // real analog stick/trigger axes essentially never idle or move through
    // exact integers on both axes at once, so this stays quiet on normal
    // controllers even though it runs unconditionally.
    const HAT_INT_TOLERANCE = 0.05;

    // Right-stick scroll ramp: full speed for the first second (matches the
    // existing feel), then grows exponentially so crossing a 10k+ game
    // library is actually achievable without waiting forever, capped so it
    // never becomes totally uncontrollable.
    const SCROLL_BASE_SPEED  = 20;    // px/frame at full deflection, before ramping
    const SCROLL_RAMP_DELAY  = 1000;  // ms held before speed starts increasing
    const SCROLL_RAMP_GROWTH = 1.8;   // multiplier growth per second of ramp
    const SCROLL_RAMP_MAX    = 12;    // cap on the speed multiplier
    const SCROLL_PREVIEW_MIN = 3;     // only show the position preview once ramped to at least this multiple of base speed

    // ── Standard Xbox/standard-mapping button indices ─────────────────────────
    // x/y follow the W3C Standard Gamepad spec (buttons[2]=X, buttons[3]=Y)
    // except on WebKitGTK/libmanette, which reports them backwards -- see
    // pdGamepadXYSwapped() in playdate.js for which input paths that covers.
    // A single global swap was wrong either way: it fixed WebKitGTK but put X/Y
    // backwards on the Qt renderer and the Deck's Gaming Mode evdev reader.
    const _XY_SWAPPED = pdGamepadXYSwapped();
    const BTN_IDX = { a:0, b:1, x:_XY_SWAPPED ? 3 : 2, y:_XY_SWAPPED ? 2 : 3, lb:4, rb:5, back:8, start:9, up:12, down:13, left:14, right:15 };
    const AXIS_IDX = { lx:0, ly:1, rx:2, ry:3 };

    // ── Platform-specific button overrides ────────────────────────────────────
    // Each entry maps raw button indices to BTN_IDX action names.
    // Steam Deck back paddles (L4=17, R4=18) are not standard-mapping buttons
    // but the Deck exposes them at those indices in desktop mode.
    const PLATFORM_MAPPINGS = [
        {
            detect: id => /valve|steam deck/i.test(id),
            btns: { 17: 'back', 18: 'x' },
        },
    ];
    let _activeMapping = null;
    let _lastGpId = null;

    // ── Focus indicator helpers ───────────────────────────────────────────────
    function _clearFocus() {
        document.querySelectorAll('.gamepad-focus').forEach(el => {
            el.classList.remove('gamepad-focus');
        });
    }

    function _applyFocus(el) {
        if (!el) return;
        _clearFocus();
        el.classList.add('gamepad-focus');
        // Home edit mode: scroll focused edit-bar buttons into view, accounting for the
        // fixed toolbar that blocks the top of the viewport.
        // Gated on zone === 'content' too, not just PAGE === 'home' -- PAGE is fixed
        // per page-load from the URL, so it stays 'home' even once a modal is opened
        // on top of the home page. Without this the modal branch below (and its
        // _animatedScrollIntoView call) was unreachable for any modal opened while
        // sitting on Home, which is the default startup page -- confirmed live via
        // the Library modal not scrolling to off-screen gamepad focus.
        if (PAGE === 'home' && _state.zone === 'content') {
            if (document.body.classList.contains('edit-mode')) {
                const toolbar = document.querySelector('.edit-toolbar');
                const navH = toolbar ? toolbar.getBoundingClientRect().bottom : 0;
                const r = el.getBoundingClientRect();
                if (r.top < navH) {
                    window.scrollBy({ top: r.top - navH - 8, behavior: 'smooth' });
                } else if (r.bottom > window.innerHeight) {
                    window.scrollBy({ top: r.bottom - window.innerHeight + 8, behavior: 'smooth' });
                }
            }
            // In normal mode, capsules are always clipped by shelf overflow so no scroll needed.
            return;
        }
        const scroller = document.querySelector('.container');
        // First content row → scroll to very top
        const isFirst = _state.zone === 'content' &&
            (_state.row === 0 || (PAGE === 'library' && _state.row === -1));
        if (isFirst && scroller?.firstElementChild) {
            scroller.firstElementChild.scrollIntoView({ behavior: 'smooth', block: 'start' });
            return;
        }
        // Last content row → scroll to very bottom
        const isLast = _state.zone === 'content' && (() => {
            switch (PAGE) {
                case 'library': return _state.row === _libraryNavItems().length - 1;
                case 'pick':    return _state.row === _pickRows().length - 1;
                default: return false;
            }
        })();
        if (isLast) {
            el.scrollIntoView({ behavior: 'smooth', block: 'end' });
            return;
        }
        // Modal bodies (and ctx-menu/dropdown lists) scroll via their own
        // nested overflow-y:auto container, not window-level scroll — native
        // el.scrollIntoView() reported unreliable there (confirmed: Library
        // modal), same class of issue the library grid/home shelves above
        // were already moved off native scrollIntoView for. Route through
        // the same renderer-agnostic manual-RAF helper for consistency.
        _animatedScrollIntoView(el, 'nearest');
    }

    // ── Focusable item queries ────────────────────────────────────────────────

    function _navItems() {
        // In edit mode the regular nav bar is hidden; use the edit toolbar instead
        if (document.body.classList.contains('edit-mode')) {
            return [...document.querySelectorAll('.edit-toolbar .nav-btn')]
                .filter(el => el.offsetParent !== null && !el.disabled);
        }
        return [
            ...document.querySelectorAll('.nav-links a, .nav-links button'),
            document.getElementById('fullscreen-button'),
            document.getElementById('exit-button'),
        ].filter(el => el && el.offsetParent !== null);
    }

    // Home: returns array of { el, items[] } per navigable row.
    // Proportional fallback: map sourceCol/sourceTotal → nearest col in targetLen.
    function _proportionalCol(sourceCol, sourceTotal, targetLen) {
        if (targetLen <= 1) return 0;
        if (sourceTotal <= 1) return 0;
        return Math.round((sourceCol / (sourceTotal - 1)) * (targetLen - 1));
    }

    // Given a target row index, find the best {rowIdx, colIdx} to navigate to.
    // If the target row is one side of a split row, candidates include items from BOTH sides
    // so Up/Down can cross between left and right split sides by X proximity.
    function _findNavTarget(rows, targetIdx, srcItem, srcCol, srcTotal) {
        const targetRow = rows[targetIdx];
        if (!targetRow) return { rowIdx: targetIdx, colIdx: 0 };

        const targetEl = targetRow.el;
        const splitParent = targetEl?.classList?.contains('shelf-split-side')
            ? targetEl.closest?.('.shelf-split-row') : null;

        // Collect candidates — both split sides or just the target row
        const candidates = [];
        if (splitParent) {
            for (let ri = 0; ri < rows.length; ri++) {
                if (rows[ri].el.closest?.('.shelf-split-row') === splitParent) {
                    rows[ri].items.forEach((item, ci) => candidates.push({ item, rowIdx: ri, colIdx: ci }));
                }
            }
        } else {
            targetRow.items.forEach((item, ci) => candidates.push({ item, rowIdx: targetIdx, colIdx: ci }));
        }

        if (!candidates.length) return { rowIdx: targetIdx, colIdx: 0 };

        // X-proximity across all candidates
        if (srcItem) {
            const sr = srcItem.getBoundingClientRect();
            if (sr.width > 0 || sr.height > 0) {
                const srcCx = sr.left + sr.width / 2;
                let best = candidates[0], bestDist = Infinity;
                for (const c of candidates) {
                    const r = c.item.getBoundingClientRect();
                    const cx = r.left + r.width / 2;
                    const dist = Math.abs(cx - srcCx);
                    if (dist < bestDist) { bestDist = dist; best = c; }
                }
                return { rowIdx: best.rowIdx, colIdx: best.colIdx };
            }
        }

        // Fallback: proportional within the directly targeted row
        return { rowIdx: targetIdx, colIdx: _proportionalCol(srcCol, srcTotal, targetRow.items.length) };
    }

    // In normal mode: capsule wraps per shelf. In edit mode: edit-bar buttons per shelf.
    // Split rows are always expanded to their individual .shelf-split-side children.
    function _homeRows() {
        const container = document.getElementById('shelf-container');
        if (!container) return [];
        const editMode = document.body.classList.contains('edit-mode');
        const rows = [];

        for (const child of container.children) {
            if (child.classList.contains('add-shelf-btn')) continue;
            if (child.classList.contains('shelf-split-row')) {
                for (const side of child.querySelectorAll('.shelf-split-side')) {
                    const items = editMode ? _editBarButtons(side) : _visibleCapsules(side);
                    if (items.length > 0) rows.push({ el: side, items });
                }
            } else {
                const items = editMode ? _editBarButtons(child) : _visibleCapsules(child);
                if (items.length > 0) rows.push({ el: child, items });
            }
        }

        // In edit mode, append the "+ ADD SHELF" button as a final virtual row
        if (editMode) {
            const addBtn = container.querySelector('.add-shelf-btn');
            if (addBtn && addBtn.offsetParent !== null) {
                rows.push({ el: addBtn, items: [addBtn] });
            }
        }
        return rows;
    }

    function _editBarButtons(shelfEl) {
        const bar = shelfEl.querySelector('.shelf-edit-bar');
        if (!bar) return [];
        return [...bar.querySelectorAll('span.drag-handle, button.shelf-edit-mini-btn, input[type="number"]')]
            .filter(el => !el.disabled);
    }

    // Returns the _homeRows() index of the row whose el is inside containerEl (a direct
    // child of #shelf-container). Used to re-sync _state.row after a gamepad shelf move.
    function _shelfRowIdxAfterMove(containerEl) {
        const rows = _homeRows();
        for (let i = 0; i < rows.length; i++) {
            if (containerEl === rows[i].el || containerEl.contains(rows[i].el)) return i;
        }
        return _state.row;
    }

    function _visibleCapsules(el) {
        return [...el.querySelectorAll('.shelf-capsule-wrap')].filter(c => {
            return c.style.display !== 'none' && c.offsetParent !== null;
        });
    }

    // Library: returns flat array of .game-card elements (or .list-row in list mode).
    // Excludes cards/rows hidden by the live search filter (applyLiveSearch in
    // library.html toggles display:none rather than removing nodes).
    function _libraryCards() {
        if (typeof _artOrientation !== 'undefined' && _artOrientation === 'list') {
            return [...document.querySelectorAll('#game-list .list-row')].filter(el => el.style.display !== 'none');
        }
        return [...document.querySelectorAll('.game-card')].filter(el => el.style.display !== 'none');
    }

    // In grouped mode, returns headers and visible cards interleaved in DOM order.
    // In list/ungrouped mode, delegates to _libraryCards().
    function _libraryNavItems() {
        if (typeof _artOrientation !== 'undefined' && _artOrientation === 'list') {
            return _libraryCards();
        }
        if (typeof _groupBy !== 'undefined' && _groupBy) {
            return [...document.querySelectorAll('#game-grid .group-label, #game-grid .game-card')]
                .filter(el => {
                    const section = el.closest('.group-section');
                    if (section && section.style.display === 'none') return false;
                    if (el.classList.contains('game-card')) {
                        if (el.style.display === 'none') return false;
                        const inner = el.closest('.group-inner-grid');
                        return !inner || inner.style.display !== 'none';
                    }
                    return true;
                });
        }
        return _libraryCards();
    }

    function _isGroupHeader(el) {
        return el?.classList.contains('group-label') ?? false;
    }

    // Returns the index of the first non-header item, or 0 if none.
    function _libraryFirstCardRow() {
        const items = _libraryNavItems();
        const idx = items.findIndex(el => !_isGroupHeader(el));
        return idx >= 0 ? idx : 0;
    }

    // Returns the column count for the group that contains `card`.
    // In grouped mode, counts only the cards inside the same .group-inner-grid so
    // groups with fewer cards than the grid width don't corrupt the count for other groups.
    function _libraryGroupColCount(card) {
        const innerGrid = card.closest?.('.group-inner-grid');
        return _libraryColCount(innerGrid
            ? [...innerGrid.querySelectorAll('.game-card')].filter(el => el.style.display !== 'none')
            : _libraryCards());
    }

    // Step up in _libraryNavItems(): from a header always moves up 1; from a card
    // moves up by cols but lands on any header it crosses instead of skipping it.
    function _libraryStepUp(items, idx) {
        if (_isGroupHeader(items[idx])) return idx - 1; // may be -1 (toolbar)
        const cols = _libraryGroupColCount(items[idx]);
        const target = idx - cols;
        for (let i = idx - 1; i > target && i >= 0; i--) {
            if (_isGroupHeader(items[i])) return i;
        }
        return target; // negative means toolbar
    }

    // Step down in _libraryNavItems(): from a header always moves down 1; from a
    // card moves down by cols but lands on any header it crosses instead of skipping.
    function _libraryStepDown(items, idx) {
        if (_isGroupHeader(items[idx])) return Math.min(idx + 1, items.length - 1);
        const cols = _libraryGroupColCount(items[idx]);
        const target = Math.min(idx + cols, items.length - 1);
        for (let i = idx + 1; i <= target; i++) {
            if (_isGroupHeader(items[i])) return i;
        }
        return target;
    }

    // Library toolbar: search input first, then buttons/selects.
    function _libraryToolbarItems() {
        const search = document.getElementById('library-search');
        const btns = [...document.querySelectorAll(
            '.search-nav-bar button, .search-nav-bar .custom-select'
        )].filter(el => el.offsetParent !== null && !el.disabled);
        return search ? [search, ...btns] : btns;
    }

    function _libraryColCount(cards) {
        // List mode is always single-column
        if (typeof _artOrientation !== 'undefined' && _artOrientation === 'list') return 1;
        // Skip group headers — they span full width and don't represent grid columns
        const gameCards = cards.filter(c => !_isGroupHeader(c));
        if (!gameCards.length) return 1;
        // Use offsetTop which is stable at page load unlike getBoundingClientRect.
        // 10px tolerance handles subpixel rounding differences between cards.
        const firstTop = gameCards[0].offsetTop;
        let cols = 0;
        for (const c of gameCards) {
            if (Math.abs(c.offsetTop - firstTop) < 10) cols++;
            else break;
        }
        return Math.max(cols, 1);
    }

    // Pick: dynamic rows depending on whether weighted panel is open.
    // Returns array of row descriptors: { type, items }
    // type: 'mode' | 'slider' | 'btn' | 'results'
    function _pickRows() {
        const rows = [];

        // Row 0: mode toggle buttons (always present)
        const modeBtns = [...document.querySelectorAll('.mode-toggle button')]
            .filter(el => el.offsetParent !== null);
        if (modeBtns.length) rows.push({ type: 'mode', items: modeBtns });

        // Weighted mode: the panel's collapse/expand header is its own row, so
        // it's reachable even when the panel is collapsed (no slider rows then).
        const panel = document.getElementById('weighted-panel');
        if (panel && panel.classList.contains('open')) {
            const wHeader = panel.querySelector('.weighted-panel-header');
            if (wHeader) rows.push({ type: 'weights-header', items: [wHeader] });
        }

        // Rows 1..N: sliders and their bound inputs (only when weighted panel is open and not collapsed)
        if (panel && panel.classList.contains('open') && !panel.classList.contains('collapsed')) {
            const panelBody = panel.querySelector('.weighted-panel-body');
            [...(panelBody?.children ?? [])].forEach(child => {
                if (child.classList.contains('slider-bound-group')) {
                    const slider = child.querySelector('input[type="range"]');
                    if (slider) rows.push({ type: 'slider', items: [slider] });
                    const boundRow = child.querySelector('.bound-row');
                    const boundInp = boundRow?.querySelector('.bound-input');
                    if (boundInp && boundRow.offsetParent !== null) {
                        rows.push({ type: 'bound', items: [boundInp] });
                    }
                } else if (child.classList.contains('slider-row')) {
                    const slider = child.querySelector('input[type="range"]');
                    if (slider) rows.push({ type: 'slider', items: [slider] });
                }
            });
        }

        // Pick button row (always present)
        const pickBtn = document.querySelector('.pick-btn');

        // Pool toggle row: toggle switch + filter link (always present)
        const poolLabel   = document.querySelector('.toggle-switch');
        const filterLink  = document.getElementById('pick-filter-link');
        const toggleItems = [poolLabel, filterLink].filter(Boolean);
        if (toggleItems.length) rows.push({ type: 'toggle', items: toggleItems });

        // Status filter buttons row
        const statusBtns = [...document.querySelectorAll('.status-btn')];
        if (statusBtns.length) rows.push({ type: 'status', items: statusBtns });

        if (pickBtn) rows.push({ type: 'btn', items: [pickBtn] });

        // Results row (only when visible)
        const resultCards = [...document.querySelectorAll('.result-card')];
        if (resultCards.length && document.querySelector('.result-area.visible')) {
            rows.push({ type: 'results', items: resultCards });
        }

        return rows;
    }

    // Context menu items (excludes labels, disabled, hidden)
    function _ctxItems() {
        return [...document.querySelectorAll('#ctx-menu .ctx-item')].filter(el => {
            return !el.classList.contains('disabled') &&
                   el.offsetParent !== null &&
                   !el.closest('.ctx-sub'); // exclude submenu items from main list
        });
    }

    function _ctxSubItems() {
        return [...document.querySelectorAll('#ctx-completion-sub .ctx-item')].filter(el => {
            return !el.classList.contains('disabled');
        });
    }

    // Returns navigable items in the currently-open dropdown (hamburger menu or custom select panel).
    function _dropdownItems() {
        const hm = document.getElementById('hamburger-menu');
        if (hm?.classList.contains('open')) {
            return [...hm.querySelectorAll('.hamburger-item')].filter(el => el.offsetParent !== null);
        }
        const cs = document.querySelector('.custom-select.open .custom-select-panel');
        if (cs) {
            return [...cs.querySelectorAll('.custom-select-option:not(.disabled)')];
        }
        return [];
    }

    // Modal items: IDs of all modal overlays, checked in priority order.
    // Sub-modals must appear BEFORE their parent so _modalCandidates() hits the innermost first.
    const _MODAL_IDS = [
        '_color-picker-popover', // playdate.js inline color picker — dynamically inserted
        'pd-dialog-overlay',   // base.html confirm/alert — shown via .visible class
        'config-modal',        // first-run required setup (modal_edit.html, needs_config) — no close button, blocks everything else
        'update-confirm-overlay', // base.html install-update confirmation
        'whats-new-modal',     // base.html post-update changelog popup
        'zest-modal',          // base.html "PlayDate is now Zest" (last release)
        'art-crop-modal',      // opened over editModal, so it must come first
        'editModal', 'filterModal', 'viewModal',
        // Library bulk modals
        'bulk-edit-modal', 'bulk-rescrape-modal', 'bulk-delete-modal',
        // Tools page expanding modals
        'blacklist-modal', 'add-game-modal',
        // Sub-modals of hamburger items (before their parents)
        'cardOutlinesModal',   // from appearance-modal
        'cardBadgesModal',     // from appearance-modal
        'bg-modal',            // from appearance-modal
        'theme-modal',         // from appearance-modal
        'theme-picker-modal',  // from appearance-modal
        'dup-entries-modal',   // from library-modal
        'pagywosg-modal',      // from community-modal
        'miam-modal',          // from community-modal
        'santa-modal',         // from community-modal
        'backup-modal',        // from data-modal
        'import-modal',        // from data-modal
        'playnite-modal',      // from data-modal
        'art-source-modal',    // from data-modal
        'filter-io-modal',     // from data-modal
        'gamepad-remap-modal', // from gamepad-modal
        'gamepad-wizard-modal', // from gamepad-diag-modal
        'gamepad-names-modal',  // from gamepad-diag-modal
        'gamepad-diag-modal',  // from gamepad-modal
        'send-log-modal',      // from advanced-modal
        'steam-junk-modal',    // from blacklist-modal
        // Settings hub sub-modals (before settings-modal itself)
        'account-modal',
        'appearance-modal',
        'library-modal',
        'gamepad-modal',
        'tuning-modal',
        'advanced-modal',
        // Top-level hamburger modals
        'hltb-modal',
        'settings-modal',
        'emulators-modal',
        'plugins-modal',
        'community-modal',
        'data-modal',
        'store-names-modal',
        'tutorial-modal',
        // Home page edit mode panels (use style.display)
        'shelf-edit-modal', 'dedup-panel', 'split-picker',
        // List mode detail pane (lowest priority — only active when in list view)
        'detail-content',
    ];

    // Visibility check that handles both inline-style modals and class-toggled ones (.visible)
    function _isModalVisible(el) {
        if (!el) return false;
        if (el.classList.contains('visible')) return true;
        return el.style.display !== 'none' && el.style.display !== '';
    }

    // Returns a flat array of navigable elements in the current modal,
    // sorted top-to-bottom then left-to-right by screen position.
    function _modalCandidates() {
        const picker = document.getElementById('_gp-select-picker');
        if (picker) {
            return [...picker.querySelectorAll('button[data-modal-row]')];
        }
        for (const id of _MODAL_IDS) {
            const el = document.getElementById(id);
            if (el && _isModalVisible(el)) {
                return [...el.querySelectorAll(
                    'button:not(:disabled), a.nav-btn, a.btn-save, a[data-modal-row], input[data-modal-row], textarea[data-modal-row], select[data-modal-row], .custom-select[data-modal-row], div[data-modal-row], li[data-modal-row], span[data-modal-row], label[data-modal-row]'
                )].filter(e => e.offsetParent !== null && !e.disabled && !e.closest('.pill'))
                  // Gamepad Setup's close button is left out of gamepad navigation: B closes
                  // the screen, so a focus stop on the X would only duplicate it.
                  .filter(e => id !== 'gamepad-diag-modal' || !e.hasAttribute('data-gp-diag-close'))
                  .sort((a, b) => {
                      const ar = a.getBoundingClientRect(), br = b.getBoundingClientRect();
                      const ay = ar.top + ar.height / 2, by = br.top + br.height / 2;
                      if (Math.abs(ay - by) > 4) return ay - by;
                      return (ar.left + ar.width / 2) - (br.left + br.width / 2);
                  });
            }
        }
        return [];
    }

    // Returns the nearest scrollable overflow ancestor of el, or null.
    // With no axis, either direction counts (original behavior, still used by
    // _nearestInDir's modal scoping below). Pass 'x' or 'y' to restrict the
    // match to that axis only -- needed once a home shelf's own capsule row
    // (overflow-x, from horizontal shelf scrolling) can sit between a focused
    // capsule and the page's vertical scroller, which _animatedScrollIntoView
    // (a pure scrollTop implementation) must not be handed by mistake.
    function _scrollableAncestor(el, axis) {
        let p = el.parentElement;
        while (p && p !== document.body) {
            const { overflowY, overflowX } = getComputedStyle(p);
            const scrollableX = /(auto|scroll)/.test(overflowX) && p.scrollWidth > p.clientWidth;
            const scrollableY = /(auto|scroll)/.test(overflowY) && p.scrollHeight > p.clientHeight;
            const matches = axis === 'x' ? scrollableX : axis === 'y' ? scrollableY : (scrollableX || scrollableY);
            if (matches) return p;
            p = p.parentElement;
        }
        return null;
    }

    // Returns the nearest candidate strictly in dir from cur, or null.
    //
    // Primary: approaching edge of target (right edge for LEFT, left edge for RIGHT,
    //          bottom edge for UP, top edge for DOWN) — prevents skipping close elements.
    // Secondary: gap on the perpendicular axis (0 when ranges overlap, else the gap size)
    //            — prefers elements that are directly inline over diagonal ones.
    //
    // Passes (tried in order, first non-empty result wins):
    //   If cur is inside a scrollable container: first two passes are container-scoped,
    //   so focus stays within the scroll area before escaping to elements outside it.
    //   Within each container scope: pass A requires perpendicular overlap, pass B does not.
    function _nearestInDir(dir, cur, candidates) {
        const cr = cur.getBoundingClientRect();
        const cx = cr.left + cr.width / 2, cy = cr.top + cr.height / 2;

        const sc = _scrollableAncestor(cur);
        // [containerFilter, requireOverlap]
        const passes = sc
            ? [[el => sc.contains(el), true],
               [el => sc.contains(el), false],
               [() => true, true],
               [() => true, false]]
            : [[() => true, true],
               [() => true, false]];

        for (const [inContainer, requireOverlap] of passes) {
            let best = null, bestScore = Infinity;
            for (const el of candidates) {
                if (el === cur || !inContainer(el)) continue;
                const er = el.getBoundingClientRect();
                const ex = er.left + er.width / 2, ey = er.top + er.height / 2;
                let primary, secondary;

                if (dir === 'up') {
                    if (er.bottom > cy - 4) continue;
                    const xGap = Math.max(0, Math.max(cr.left, er.left) - Math.min(cr.right, er.right));
                    if (requireOverlap && xGap > 0) continue;
                    primary = cy - er.bottom; secondary = xGap;
                } else if (dir === 'down') {
                    if (er.top < cy + 4) continue;
                    const xGap = Math.max(0, Math.max(cr.left, er.left) - Math.min(cr.right, er.right));
                    if (requireOverlap && xGap > 0) continue;
                    primary = er.top - cy; secondary = xGap;
                } else if (dir === 'left') {
                    if (er.right > cx - 4) continue;
                    const yGap = Math.max(0, Math.max(cr.top, er.top) - Math.min(cr.bottom, er.bottom));
                    if (requireOverlap && yGap > 0) continue;
                    primary = cx - er.right; secondary = yGap;
                } else if (dir === 'right') {
                    if (er.left < cx + 4) continue;
                    const yGap = Math.max(0, Math.max(cr.top, er.top) - Math.min(cr.bottom, er.bottom));
                    if (requireOverlap && yGap > 0) continue;
                    primary = er.left - cx; secondary = yGap;
                } else continue;

                const score = primary + secondary * 2;
                if (score < bestScore) { bestScore = score; best = el; }
            }
            if (best) return best;
        }
        return null;
    }

    // ── Get the currently focused element ────────────────────────────────────
    function _focusedEl() {
        return document.querySelector('.gamepad-focus');
    }

    // ── Apply focus to the element at current state coords ───────────────────
    // Manually animates scrolling `el` into view -- QtWebEngine's native
    // scrollIntoView({behavior:'smooth'}) silently doesn't animate at all
    // (confirmed: a known, still-unresolved QtWebEngine/Chromium
    // limitation, same complaint reported by qutebrowser users; WebKitGTK
    // animates the native call fine). Driving the scroll via
    // requestAnimationFrame ourselves sidesteps the native feature
    // entirely, so gamepad/d-pad navigation animates identically on both
    // renderers instead of depending on per-engine behavior. Handles both
    // the library grid (window-level scroll) and list view's nested
    // #list-pane (its own overflow container) via _scrollableAncestor.
    function _animatedScrollIntoView(el, block) {
        // Axis pinned to 'y' -- this function only ever drives scrollTop, so
        // it must never be handed a horizontally-scrolling shelf-grid (see
        // _scrollableAncestor's own comment). _animatedScrollIntoViewX below
        // is the horizontal counterpart for that case.
        const container = _scrollableAncestor(el, 'y');
        const DURATION = 350;
        // A focused item landing flush against the container's edge reads as
        // cut off even when it's technically fully visible -- scroll a few
        // extra px past it so there's a visible gap. Matches the 8px already
        // used by _applyFocus()'s home-edit-mode toolbar scroll below.
        const PAD = 8;
        const rect = el.getBoundingClientRect();
        let startPos, targetPos;
        // .nav-header is position:fixed, always covering the top of the
        // viewport regardless of scroll position. .container (the main
        // scrollable ancestor for both library grid and home) sits at
        // cRect.top === 0 -- it's the fixed header's z-index that visually
        // clears it, not its own box position -- so scrolling can still land
        // an element's top edge underneath the header. Math.max() against a
        // container's own top only actually changes anything when that
        // container starts above the header (.container's case); one like
        // #list-pane that's already sized/positioned below the nav-header
        // (_adjustListHeight()) has cRect.top >= navH already, so this is a
        // no-op there. Same navH pattern _applyFocus()'s edit-mode branch
        // already uses for its own toolbar.
        const navEl = document.querySelector('.nav-header');
        const navH = navEl ? navEl.getBoundingClientRect().bottom : 0;
        if (container) {
            const cRect = container.getBoundingClientRect();
            const topBound = Math.max(cRect.top, navH);
            // Rects are screen px but an element's scrollTop is zoomed px.
            const z = pdZoom();
            startPos = container.scrollTop;
            if (block === 'center') {
                const visibleMid = topBound + (cRect.bottom - topBound) / 2;
                targetPos = startPos + (rect.top - visibleMid + (rect.height / 2)) / z;
            } else if (rect.top < topBound) {
                targetPos = startPos + (rect.top - topBound - PAD) / z;
            } else if (rect.bottom > cRect.bottom) {
                targetPos = startPos + (rect.bottom - cRect.bottom + PAD) / z;
            } else {
                return;
            }
        } else {
            startPos = window.scrollY;
            if (block === 'center') {
                const visibleMid = navH + (window.innerHeight - navH) / 2;
                targetPos = startPos + rect.top - visibleMid + (rect.height / 2);
            } else if (rect.top < navH) {
                targetPos = startPos + (rect.top - navH - PAD);
            } else if (rect.bottom > window.innerHeight) {
                targetPos = startPos + rect.bottom - window.innerHeight + PAD;
            } else {
                return;
            }
        }
        targetPos = Math.max(0, targetPos);
        const delta = targetPos - startPos;
        if (Math.abs(delta) < 1) return;
        const startTime = performance.now();
        const ease = t => t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
        function step(now) {
            const t = Math.min(1, (now - startTime) / DURATION);
            const pos = startPos + delta * ease(t);
            if (container) container.scrollTop = pos; else window.scrollTo(0, pos);
            if (t < 1) requestAnimationFrame(step);
        }
        requestAnimationFrame(step);
    }

    // Horizontal counterpart to _animatedScrollIntoView, for capsules inside
    // a scrollable home shelf (the only horizontally-scrolling container in
    // the app). Always "nearest" -- there's no vertical-style 'center' mode
    // here since capsule-by-capsule movement only ever needs to reveal the
    // next/previous card, never re-center one that's already visible.
    function _animatedScrollIntoViewX(el) {
        const container = _scrollableAncestor(el, 'x');
        if (!container) return;
        const DURATION = 350;
        const rect = el.getBoundingClientRect();
        const cRect = container.getBoundingClientRect();
        const startPos = container.scrollLeft;
        let targetPos;
        const z = pdZoom();   // rects are screen px, scrollLeft is zoomed px
        if (rect.left < cRect.left) {
            targetPos = startPos + (rect.left - cRect.left) / z;
        } else if (rect.right > cRect.right) {
            targetPos = startPos + (rect.right - cRect.right) / z;
        } else {
            return;
        }
        targetPos = Math.max(0, targetPos);
        const delta = targetPos - startPos;
        if (Math.abs(delta) < 1) return;
        const startTime = performance.now();
        const ease = t => t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
        function step(now) {
            const t = Math.min(1, (now - startTime) / DURATION);
            container.scrollLeft = startPos + delta * ease(t);
            if (t < 1) requestAnimationFrame(step);
        }
        requestAnimationFrame(step);
    }

    function _syncFocus() {
        if (!_state.active) return;

        switch (_state.zone) {

            case 'ctx-menu': {
                if (_state.subItem >= 0) {
                    const subs = _ctxSubItems();
                    _applyFocus(subs[Math.min(_state.subItem, subs.length - 1)]);
                } else {
                    const items = _ctxItems();
                    _applyFocus(items[Math.min(_state.col, items.length - 1)]);
                }
                break;
            }

            case 'nav': {
                const items = _navItems();
                _applyFocus(items[Math.min(_state.col, items.length - 1)]);
                break;
            }

            case 'content': {
                switch (PAGE) {

                    case 'home': {
                        const rows = _homeRows();
                        if (!rows.length) break;
                        _state.row = Math.min(_state.row, rows.length - 1);
                        const row  = rows[_state.row];
                        _state.col = Math.min(_state.col, row.items.length - 1);
                        const item = row.items[_state.col];
                        _applyFocus(item);
                        // _applyFocus() intentionally skips scrolling for home in
                        // normal mode, so both axes are driven from here instead:
                        // vertical for moving focus up/down *between* shelf rows
                        // (can land one off-screen with nothing to bring it into
                        // view), and horizontal for shelves whose pool is now
                        // bigger than what's visible, where left/right movement
                        // within the row can walk focus past the scrolled-in
                        // edge. Edit mode already has its own scrollBy handling
                        // in _applyFocus(), so only add this for normal mode.
                        if (!document.body.classList.contains('edit-mode')) {
                            _animatedScrollIntoView(item, 'nearest');
                            _animatedScrollIntoViewX(item);
                        }
                        break;
                    }

                    case 'library': {
                        if (_state.row === -1) {
                            // Toolbar row
                            const items = _libraryToolbarItems();
                            if (!items.length) break;
                            _state.col = Math.min(Math.max(_state.col, 0), items.length - 1);
                            _applyFocus(items[_state.col]);
                        } else {
                            const items = _libraryNavItems();
                            if (!items.length) break;
                            const idx = Math.min(_state.row, items.length - 1);
                            _state.row = idx;
                            const item = items[idx];
                            _state.focusedAppid = parseInt(item.dataset.appid) || null;
                            _applyFocus(item);
                            const block = (typeof _artOrientation !== 'undefined' && _artOrientation === 'list') ? 'nearest' : 'center';
                            _animatedScrollIntoView(item, block);
                        }
                        break;
                    }

                    case 'pick': {
                        const rows = _pickRows();
                        if (!rows.length) break;
                        _state.row = Math.min(_state.row, rows.length - 1);
                        const row  = rows[_state.row];
                        _state.col = Math.min(_state.col, row.items.length - 1);
                        _applyFocus(row.items[_state.col]);
                        break;
                    }

                }
                break;
            }

            case 'modal': {
                const candidates = _modalCandidates();
                if (_state.modalFocused && _state.modalFocused.offsetParent !== null && candidates.includes(_state.modalFocused)) {
                    _applyFocus(_state.modalFocused);
                } else {
                    _state.modalFocused = candidates[0] ?? null;
                    if (_state.modalFocused) _applyFocus(_state.modalFocused);
                    else _clearFocus();
                }
                break;
            }

            case 'dropdown': {
                const items = _dropdownItems();
                if (items.length) {
                    _state.col = Math.min(Math.max(_state.col, 0), items.length - 1);
                    _applyFocus(items[_state.col]);
                }
                break;
            }

            case 'text-input':
            case 'number-input': {
                // Native focus is on the input; just keep the gamepad-focus ring on it.
                if (_state.activeInput) _applyFocus(_state.activeInput);
                break;
            }

            default:
                _state.zone = 'nav'; _state.col = 0;
                _syncFocus();
                break;
        }
    }

    // ── Cursor hiding ─────────────────────────────────────────────────────────
    let _cursorHideStyle = null;
    function _hideCursor() {
        if (_cursorHideStyle) return;
        _cursorHideStyle = document.createElement('style');
        _cursorHideStyle.textContent = [
            '* { cursor: none !important; }',
            '.list-row:hover { background: var(--bg-surface) !important; }',
            '.list-group-header:hover { background: var(--bg-raised) !important; }',
        ].join('\n');
        document.head.appendChild(_cursorHideStyle);
    }
    function _showCursor() {
        if (!_cursorHideStyle) return;
        _cursorHideStyle.remove();
        _cursorHideStyle = null;
    }

    // Hamburger menu / custom-select dropdowns aren't in the modal registry
    // (_anyWatchedOpen()) at all — they're tracked as their own 'dropdown'
    // zone via ad-hoc DOM checks instead. Shared here so both _activate() and
    // the post-A-press check below stay in sync.
    function _dropdownIsOpen() {
        const hm = document.getElementById('hamburger-menu');
        if (hm?.classList.contains('open')) return true;
        return !!document.querySelector('.custom-select.open');
    }

    // ── Activation ────────────────────────────────────────────────────────────
    function _activate() {
        if (_state.active) return;
        _state.active = true;
        _hideCursor();
        if (window._clearGameCardHover) window._clearGameCardHover();
        if (window._cancelTooltipReshow) window._cancelTooltipReshow();
        // A text/number field can already have real DOM focus from a mouse
        // click before the gamepad was ever activated this session (e.g. a
        // filter-builder value box). Steam Deck's STEAM+X on-screen-keyboard
        // chord leaks its X press through as a plain button press here, which
        // would otherwise fall into the modal-zone branch below and steal
        // focus to the first modal candidate -- silently yanking focus out
        // from under the field the user just clicked into and breaking
        // typing. Adopt the already-focused field instead, and remember
        // which zone we'd have activated into so B/Escape still pops back
        // to the right place once the field is exited.
        if (_isTextEntryFocused()) {
            _state.prevZone         = _anyWatchedOpen() ? 'modal' : (_dropdownIsOpen() ? 'dropdown' : 'content');
            _state.prevRow          = _state.row;
            _state.prevCol          = _state.col;
            _state.prevModalFocused = null;
            _state.activeInput      = document.activeElement;
            _state.zone             = (document.activeElement.type === 'number') ? 'number-input' : 'text-input';
            _state.col              = 0;
            _state.subItem          = -1;
            _syncFocus();
            return;
        }
        // If a modal is open, enter modal zone at row 0 regardless of previous state
        if (_anyWatchedOpen()) {
            _state.zone         = 'modal';
            _state.modalFocused = null;
            _syncFocus();
            return;
        }
        // Same idea for a dropdown/hamburger menu opened via mouse before the
        // gamepad was ever activated this session — without this, the first
        // direction press (which only silently activates, per _onButton())
        // would leave zone defaulting to 'content' below, so a second press
        // navigates the page behind the still-open menu instead of moving
        // within it.
        if (_dropdownIsOpen()) {
            if (!_isTextEntryFocused() && document.activeElement && document.activeElement !== document.body) {
                document.activeElement.blur();
            }
            _pushZone('dropdown');
            _state.col = 0;
            _syncFocus();
            return;
        }
        _state.zone = 'content';
        if (PAGE === 'library' && _lastMouseCard) {
            const items = _libraryNavItems();
            const idx = items.indexOf(_lastMouseCard);
            _state.row = idx >= 0 ? idx : _libraryFirstCardRow();
        } else {
            _state.row = (PAGE === 'library') ? _libraryFirstCardRow() : 0;
        }
        _state.col      = 0;
        _state.savedCol = 0;
        _syncFocus();
    }

    function _deactivate() {
        _state.active = false;
        _clearFocus();
        _state.focusedAppid = null;
        _showCursor();
    }

    // Deactivate on mouse click so mouse users don't see a lingering focus ring
    document.addEventListener('mousedown', () => {
        if (_state.active) _deactivate();
    });

    // Show cursor and deactivate on meaningful mouse movement (threshold avoids
    // spurious events from controller vibration or system jitter)
    let _lastMousePos = null;
    document.addEventListener('mousemove', e => {
        if (!_state.active) {
            _lastMousePos = { x: e.clientX, y: e.clientY };
            return;
        }
        if (_lastMousePos) {
            const dx = e.clientX - _lastMousePos.x;
            const dy = e.clientY - _lastMousePos.y;
            if (Math.abs(dx) < 4 && Math.abs(dy) < 4) return;
        }
        _lastMousePos = { x: e.clientX, y: e.clientY };
        _deactivate();
    }, { passive: true });

    // Track last hovered card so gamepad activation can resume from it
    let _lastMouseCard = null;
    document.addEventListener('mouseover', e => {
        const card = e.target.closest('.game-card[data-appid], #game-list .list-row[data-appid]');
        if (card) _lastMouseCard = card;
    }, { passive: true });

    // ── Zone helpers ──────────────────────────────────────────────────────────
    function _pushZone(zone) {
        _state.prevZone         = _state.zone;
        _state.prevRow          = _state.row;
        _state.prevCol          = _state.col;
        _state.prevModalFocused = _state.modalFocused;
        _state.zone          = zone;
        _state.col           = 0;
        _state.subItem       = -1;
        if (zone !== 'dropdown') {
            _state.modalFocused = null;
        }
    }

    function _popZone() {
        const returningToModal = _state.prevZone === 'modal';
        _state.zone    = _state.prevZone;
        _state.row     = _state.prevRow  ?? _state.row;
        _state.col     = _state.prevCol  ?? _state.col;
        if (returningToModal) {
            _state.modalFocused = _state.prevModalFocused ?? _state.modalFocused;
        }
        _state.prevZone         = 'content';
        _state.prevRow          = null;
        _state.prevCol          = null;
        _state.prevModalFocused = null;
        _state.subItem          = -1;
    }

    // ── Direction handlers ────────────────────────────────────────────────────

    function _handleUp() {
        switch (_state.zone) {

            case 'number-input': {
                const inp = _state.activeInput;
                if (!inp) break;
                const step = parseFloat(inp.step) || 1;
                const max  = inp.max !== '' ? parseFloat(inp.max) : Infinity;
                inp.value  = Math.min(max, parseFloat(inp.value || 0) + step);
                inp.dispatchEvent(new Event('input'));
                inp.dispatchEvent(new Event('change'));
                break;
            }

            case 'modal': {
                if (_state.reorderEl) {
                    const prev = _state.reorderEl.previousElementSibling;
                    if (prev) {
                        _state.reorderEl.parentElement.insertBefore(_state.reorderEl, prev);
                        Array.from(_state.reorderEl.parentElement.children).forEach((el, i) => { el.dataset.modalRow = i + 1; });
                        if (typeof _updatePlatRanks === 'function') _updatePlatRanks();
                        _syncFocus();
                    }
                    break;
                }
                const cur = _state.modalFocused;
                if (!cur) break;
                const next = _nearestInDir('up', cur, _modalCandidates());
                if (next) { _state.modalFocused = next; _syncFocus(); }
                break;
            }

            case 'ctx-menu': {
                if (_state.subItem >= 0) {
                    const subs = _ctxSubItems();
                    _state.subItem = (_state.subItem - 1 + subs.length) % subs.length;
                } else {
                    const items = _ctxItems();
                    _state.col = (_state.col - 1 + items.length) % items.length;
                }
                _syncFocus();
                break;
            }

            case 'nav': break; // no-op, already at top

            case 'dropdown': {
                const items = _dropdownItems();
                if (items.length && _state.col > 0) {
                    _state.col--;
                    _syncFocus();
                }
                break;
            }

            case 'content': {
                switch (PAGE) {

                    case 'home': {
                        // Shelf reorder: move held shelf row up one position
                        if (_shelfGpDragEl) {
                            const sc = document.getElementById('shelf-container');
                            const children = Array.from(sc.children).filter(c => !c.classList.contains('add-shelf-btn'));
                            const idx = children.indexOf(_shelfGpDragEl);
                            if (idx > 0) {
                                sc.insertBefore(_shelfGpDragEl, children[idx - 1]);
                                _state.row = _shelfRowIdxAfterMove(_shelfGpDragEl);
                                _syncFocus();
                            }
                            break;
                        }
                        const rows = _homeRows();
                        const editMode = document.body.classList.contains('edit-mode');
                        let prev = _state.row - 1;
                        if (editMode) {
                            // Skip all sibling sides of the same split row
                            const curSplit = rows[_state.row]?.el?.closest?.('.shelf-split-row');
                            if (curSplit) {
                                while (prev >= 0 && rows[prev]?.el?.closest?.('.shelf-split-row') === curSplit) prev--;
                            }
                            // Skip empty rows (don't go below 0)
                            while (prev > 0 && rows[prev]?.items.length === 0) prev--;
                            // If landing in a split row, pick the column closest in X to current item
                            if (prev >= 0) {
                                const prevSplit = rows[prev]?.el?.closest?.('.shelf-split-row');
                                if (prevSplit) {
                                    // Collect all sides of this split row
                                    const srcCx = (() => {
                                        const r = rows[_state.row]?.items[_state.col]?.getBoundingClientRect();
                                        return r ? r.left + r.width / 2 : 0;
                                    })();
                                    let bestRow = prev, bestDist = Infinity;
                                    for (let ri = 0; ri < rows.length; ri++) {
                                        if (rows[ri].el?.closest?.('.shelf-split-row') !== prevSplit) continue;
                                        const item = rows[ri].items[0];
                                        if (!item) continue;
                                        const r = item.getBoundingClientRect();
                                        const cx = r.left + r.width / 2;
                                        const dist = Math.abs(cx - srcCx);
                                        if (dist < bestDist) { bestDist = dist; bestRow = ri; }
                                    }
                                    prev = bestRow;
                                }
                            }
                        } else {
                            // In normal mode, skip the sibling side of the same split row.
                            if (prev >= 0) {
                                const curEl    = rows[_state.row]?.el;
                                const prevEl   = rows[prev]?.el;
                                const curSplit  = curEl?.closest?.('.shelf-split-row');
                                const prevSplit = prevEl?.closest?.('.shelf-split-row');
                                if (curSplit && prevSplit && curSplit === prevSplit) prev--;
                            }
                        }
                        // Skip empty rows (don't go below 0)
                        if (!editMode) while (prev > 0 && rows[prev]?.items.length === 0) prev--;
                        if (prev >= 0 && rows[prev]?.items.length > 0) {
                            if (editMode) {
                                _state.row = prev;
                                _state.col = 0;
                            } else {
                                const srcItem  = rows[_state.row]?.items[_state.col];
                                const srcCol   = _state.col;
                                const srcTotal = rows[_state.row]?.items.length ?? 1;
                                const target   = _findNavTarget(rows, prev, srcItem, srcCol, srcTotal);
                                _state.row = target.rowIdx;
                                _state.col = target.colIdx;
                            }
                        } else {
                            // At top row → go to nav (edit toolbar in edit mode)
                            _state.zone = 'nav';
                            const navItems = _navItems();
                            const activeLink = document.querySelector('.nav-links a.active');
                            _state.col = editMode ? 0 : (activeLink ? navItems.indexOf(activeLink) : 0);
                        }
                        _syncFocus();
                        break;
                    }

                    case 'library': {
                        if (_state.row === -1) {
                            // Toolbar → nav
                            _state.zone = 'nav';
                            const navItems = _navItems();
                            const activeLink = document.querySelector('.nav-links a.active');
                            _state.col = activeLink ? navItems.indexOf(activeLink) : 0;
                        } else {
                            const items = _libraryNavItems();
                            const newIdx = _libraryStepUp(items, _state.row);
                            if (newIdx < 0) {
                                _state.row = -1;
                                _state.col = 0;
                            } else {
                                _state.row = newIdx;
                            }
                        }
                        _syncFocus();
                        break;
                    }

                    case 'pick': {
                        const rows = _pickRows();
                        if (_state.row === 0) {
                            _state.zone = 'nav';
                            const navItems = _navItems();
                            const activeLink = document.querySelector('.nav-links a.active');
                            _state.col = activeLink ? navItems.indexOf(activeLink) : 0;
                        } else {
                            _state.row--;
                            const row = rows[_state.row];
                            _state.col = Math.min(_state.savedCol, row.items.length - 1);
                        }
                        _syncFocus();
                        break;
                    }

                }
                break;
            }
        }
    }

    function _handleDown() {
        switch (_state.zone) {

            case 'number-input': {
                const inp = _state.activeInput;
                if (!inp) break;
                const step = parseFloat(inp.step) || 1;
                const min  = inp.min !== '' ? parseFloat(inp.min) : -Infinity;
                inp.value  = Math.max(min, parseFloat(inp.value || 0) - step);
                inp.dispatchEvent(new Event('input'));
                inp.dispatchEvent(new Event('change'));
                break;
            }

            case 'modal': {
                if (_state.reorderEl) {
                    const next = _state.reorderEl.nextElementSibling;
                    if (next) {
                        _state.reorderEl.parentElement.insertBefore(next, _state.reorderEl);
                        Array.from(_state.reorderEl.parentElement.children).forEach((el, i) => { el.dataset.modalRow = i + 1; });
                        if (typeof _updatePlatRanks === 'function') _updatePlatRanks();
                        _syncFocus();
                    }
                    break;
                }
                const cur = _state.modalFocused;
                if (!cur) break;
                const next = _nearestInDir('down', cur, _modalCandidates());
                if (next) { _state.modalFocused = next; _syncFocus(); }
                break;
            }

            case 'ctx-menu': {
                if (_state.subItem >= 0) {
                    const subs = _ctxSubItems();
                    _state.subItem = (_state.subItem + 1) % subs.length;
                } else {
                    const items = _ctxItems();
                    _state.col = (_state.col + 1) % items.length;
                }
                _syncFocus();
                break;
            }

            case 'nav': {
                // Drop into content — for library, land on toolbar first
                _state.zone     = 'content';
                _state.row      = (PAGE === 'library') ? -1 : 0;
                _state.col      = 0;
                _state.savedCol = 0;
                _syncFocus();
                break;
            }

            case 'dropdown': {
                const items = _dropdownItems();
                if (items.length && _state.col < items.length - 1) {
                    _state.col++;
                    _syncFocus();
                }
                break;
            }

            case 'content': {
                switch (PAGE) {

                    case 'home': {
                        // Shelf reorder: move held shelf row down one position
                        if (_shelfGpDragEl) {
                            const sc = document.getElementById('shelf-container');
                            const children = Array.from(sc.children).filter(c => !c.classList.contains('add-shelf-btn'));
                            const idx = children.indexOf(_shelfGpDragEl);
                            if (idx < children.length - 1) {
                                sc.insertBefore(children[idx + 1], _shelfGpDragEl);
                                _state.row = _shelfRowIdxAfterMove(_shelfGpDragEl);
                                _syncFocus();
                            }
                            break;
                        }
                        const rows = _homeRows();
                        const editMode = document.body.classList.contains('edit-mode');
                        let next = _state.row + 1;
                        if (editMode) {
                            // Skip all sibling sides of the same split row
                            const curSplit = rows[_state.row]?.el?.closest?.('.shelf-split-row');
                            if (curSplit) {
                                while (next < rows.length && rows[next]?.el?.closest?.('.shelf-split-row') === curSplit) next++;
                            }
                        } else {
                            // In normal mode, skip just one sibling side of the same split row.
                            if (next < rows.length) {
                                const curEl  = rows[_state.row]?.el;
                                const nxtEl  = rows[next]?.el;
                                const curSplit = curEl?.closest?.('.shelf-split-row');
                                const nxtSplit = nxtEl?.closest?.('.shelf-split-row');
                                if (curSplit && nxtSplit && curSplit === nxtSplit) next++;
                            }
                        }
                        // Skip empty rows
                        while (next < rows.length && rows[next]?.items.length === 0) next++;
                        if (next < rows.length) {
                            if (editMode) {
                                // If landing in a split row, pick the closest column by X
                                const nxtSplit = rows[next]?.el?.closest?.('.shelf-split-row');
                                if (nxtSplit) {
                                    const srcCx = (() => {
                                        const r = rows[_state.row]?.items[_state.col]?.getBoundingClientRect();
                                        return r ? r.left + r.width / 2 : 0;
                                    })();
                                    let bestRow = next, bestDist = Infinity;
                                    for (let ri = 0; ri < rows.length; ri++) {
                                        if (rows[ri].el?.closest?.('.shelf-split-row') !== nxtSplit) continue;
                                        const item = rows[ri].items[0];
                                        if (!item) continue;
                                        const r = item.getBoundingClientRect();
                                        const cx = r.left + r.width / 2;
                                        const dist = Math.abs(cx - srcCx);
                                        if (dist < bestDist) { bestDist = dist; bestRow = ri; }
                                    }
                                    _state.row = bestRow;
                                } else {
                                    _state.row = next;
                                }
                                _state.col = 0;
                            } else {
                                const srcItem  = rows[_state.row]?.items[_state.col];
                                const srcCol   = _state.col;
                                const srcTotal = rows[_state.row]?.items.length ?? 1;
                                const target   = _findNavTarget(rows, next, srcItem, srcCol, srcTotal);
                                _state.row = target.rowIdx;
                                _state.col = target.colIdx;
                            }
                        }
                        _syncFocus();
                        break;
                    }

                    case 'library': {
                        if (_state.row === -1) {
                            // Toolbar → first grid row
                            _state.row = _libraryFirstCardRow();
                            _state.col = 0;
                        } else {
                            const items = _libraryNavItems();
                            _state.row = _libraryStepDown(items, _state.row);
                        }
                        _syncFocus();
                        break;
                    }

                    case 'pick': {
                        const rows = _pickRows();
                        if (_state.row < rows.length - 1) {
                            _state.row++;
                            const row = rows[_state.row];
                            _state.col = Math.min(_state.savedCol, row.items.length - 1);
                        }
                        _syncFocus();
                        break;
                    }

                }
                break;
            }
        }
    }

    function _handleLeft() {
        switch (_state.zone) {

            case 'modal': {
                const cur = _state.modalFocused;
                if (!cur) break;
                if (cur.tagName === 'INPUT' && cur.type === 'range') {
                    const step = parseFloat(cur.step || 1);
                    const min  = parseFloat(cur.min  ?? 0);
                    cur.value = Math.max(min, parseFloat(cur.value) - step);
                    cur.dispatchEvent(new Event('input'));
                    break;
                }
                const next = _nearestInDir('left', cur, _modalCandidates());
                if (next) { _state.modalFocused = next; _syncFocus(); }
                break;
            }

            case 'ctx-menu': {
                if (_state.subItem >= 0) {
                    // Exit submenu back to parent, remove force-open class
                    document.querySelectorAll('.ctx-sub-open').forEach(el => el.classList.remove('ctx-sub-open'));
                    _state.subItem = -1;
                    _syncFocus();
                }
                break;
            }

            case 'nav': {
                if (_state.col > 0) _state.col--;
                _syncFocus();
                break;
            }

            case 'content': {
                switch (PAGE) {

                    case 'home': {
                        if (_state.col > 0) {
                            _state.col--;
                        } else {
                            // Wrap to end of previous row
                            const rows = _homeRows();
                            let prev = _state.row - 1;
                            while (prev > 0 && rows[prev]?.items.length === 0) prev--;
                            if (prev >= 0 && rows[prev]?.items.length > 0) {
                                _state.row = prev;
                                _state.col = rows[prev].items.length - 1;
                            }
                        }
                        _state.savedCol = _state.col;
                        _syncFocus();
                        break;
                    }

                    case 'library': {
                        if (_state.row === -1) {
                            // Toolbar: move left between toolbar items
                            if (_state.col > 0) _state.col--;
                        } else {
                            const items = _libraryNavItems();
                            // Group headers are full-width; left/right do nothing on them
                            if (!_isGroupHeader(items[_state.row]) && _state.row > 0) {
                                _state.row--;
                            }
                        }
                        _syncFocus();
                        break;
                    }

                    case 'pick': {
                        const rows = _pickRows();
                        const row  = rows[_state.row];
                        if (row?.type === 'slider') {
                            const slider = row.items[0];
                            // Step by 10 to clear the 5-point snap zone around 0
                            slider.value = Math.max(parseInt(slider.min || -100), parseInt(slider.value) - 10);
                            slider.dispatchEvent(new Event('input'));
                        } else if (row?.type === 'bound') {
                            const inp = row.items[0];
                            if (inp) {
                                inp.value = Math.max(parseInt(inp.min ?? 0), parseInt(inp.value || 0) - 1);
                                inp.dispatchEvent(new Event('input'));
                                inp.dispatchEvent(new Event('change'));
                            }
                        } else {
                            if (_state.col > 0) _state.col--;
                            _state.savedCol = _state.col;
                        }
                        _syncFocus();
                        break;
                    }

                }
                break;
            }
        }
    }

    function _handleRight() {
        switch (_state.zone) {

            case 'modal': {
                const cur = _state.modalFocused;
                if (!cur) break;
                if (cur.tagName === 'INPUT' && cur.type === 'range') {
                    const step = parseFloat(cur.step || 1);
                    const max  = parseFloat(cur.max  ?? 100);
                    cur.value = Math.min(max, parseFloat(cur.value) + step);
                    cur.dispatchEvent(new Event('input'));
                    break;
                }
                const next = _nearestInDir('right', cur, _modalCandidates());
                if (next) { _state.modalFocused = next; _syncFocus(); }
                break;
            }

            case 'ctx-menu': {
                // Enter submenu if the focused item has one
                const items = _ctxItems();
                const focused = items[_state.col];
                if (focused && focused.classList.contains('has-sub')) {
                    focused.classList.add('ctx-sub-open');
                    _state.subItem = 0;
                    _syncFocus();
                }
                break;
            }

            case 'nav': {
                const items = _navItems();
                if (_state.col < items.length - 1) _state.col++;
                _syncFocus();
                break;
            }

            case 'content': {
                switch (PAGE) {

                    case 'home': {
                        const rows = _homeRows();
                        const row  = rows[_state.row];
                        if (!row) break;
                        if (_state.col < row.items.length - 1) {
                            _state.col++;
                        } else {
                            // Wrap to start of next row
                            let next = _state.row + 1;
                            while (next < rows.length && rows[next]?.items.length === 0) next++;
                            if (next < rows.length) {
                                _state.row = next;
                                _state.col = 0;
                            }
                        }
                        _state.savedCol = _state.col;
                        _syncFocus();
                        break;
                    }

                    case 'library': {
                        if (_state.row === -1) {
                            // Toolbar: move right between toolbar items
                            const tbItems = _libraryToolbarItems();
                            if (_state.col < tbItems.length - 1) _state.col++;
                        } else if (typeof _artOrientation !== 'undefined' && _artOrientation === 'list') {
                            // List mode: right enters the detail pane
                            const cards = _libraryCards();
                            const card  = cards[_state.row];
                            if (card) {
                                card.click();
                                _pushZone('modal');
                            }
                        } else {
                            const items = _libraryNavItems();
                            // Group headers are full-width; left/right do nothing on them
                            if (!_isGroupHeader(items[_state.row]) && _state.row < items.length - 1) {
                                _state.row++;
                            }
                        }
                        _syncFocus();
                        break;
                    }

                    case 'pick': {
                        const rows = _pickRows();
                        const row  = rows[_state.row];
                        if (row?.type === 'slider') {
                            const slider = row.items[0];
                            // Step by 10 to clear the 5-point snap zone around 0
                            slider.value = Math.min(parseInt(slider.max || 100), parseInt(slider.value) + 10);
                            slider.dispatchEvent(new Event('input'));
                        } else if (row?.type === 'bound') {
                            const inp = row.items[0];
                            if (inp) {
                                inp.value = Math.min(parseInt(inp.max ?? 9999), parseInt(inp.value || 0) + 1);
                                inp.dispatchEvent(new Event('input'));
                                inp.dispatchEvent(new Event('change'));
                            }
                        } else {
                            if (_state.col < row.items.length - 1) _state.col++;
                            _state.savedCol = _state.col;
                        }
                        _syncFocus();
                        break;
                    }

                }
                break;
            }
        }
    }

    // ── Custom SELECT picker (WebKit can't open native <select> programmatically)
    let _selectPickerSource = null;

    function _openSelectPicker(selectEl) {
        if (!selectEl || selectEl.tagName !== 'SELECT') return;

        const overlay = document.createElement('div');
        overlay.id = '_gp-select-picker';
        overlay.className = 'modal-overlay';
        overlay.style.zIndex = '9999';
        overlay.addEventListener('mousedown', e => { if (e.target === overlay) _closeSelectPicker(); });

        const box = document.createElement('div');
        box.style.cssText = [
            'background:var(--bg-surface)',
            'border:1px solid var(--accent)',
            'border-radius:8px',
            'padding:8px',
            'min-width:200px',
            'max-width:360px',
            'max-height:60vh',
            'overflow-y:auto',
            'box-shadow:0 0 20px rgba(102,192,244,0.2)',
        ].join(';');

        const title = document.createElement('div');
        title.style.cssText = 'color:var(--text-secondary);font-size:0.75rem;padding:4px 8px 8px;border-bottom:1px solid var(--border);margin-bottom:6px;';
        title.textContent = selectEl.dataset.pickerTitle || 'Select an option';
        box.appendChild(title);

        Array.from(selectEl.options).forEach((opt, i) => {
            const btn = document.createElement('button');
            btn.className = 'nav-btn';
            btn.dataset.modalRow = i;
            btn.style.cssText = 'width:100%;text-align:left;margin-bottom:4px;justify-content:flex-start;height:auto;padding:8px 12px;';
            btn.textContent = opt.text;
            if (i === selectEl.selectedIndex) {
                btn.style.background = 'var(--accent)';
                btn.style.color = 'var(--on-accent)';
            }
            btn.addEventListener('click', () => {
                selectEl.selectedIndex = i;
                selectEl.dispatchEvent(new Event('change', { bubbles: true }));
                _closeSelectPicker();
            });
            box.appendChild(btn);
        });

        overlay.appendChild(box);
        document.body.appendChild(overlay);
        _selectPickerSource = selectEl;

        _pushZone('modal');
        const pickerBtns = [...overlay.querySelectorAll('button[data-modal-row]')];
        _state.modalFocused = pickerBtns[Math.max(0, selectEl.selectedIndex)] ?? pickerBtns[0] ?? null;
        _syncFocus();
    }

    function _closeSelectPicker() {
        const picker = document.getElementById('_gp-select-picker');
        if (picker) picker.remove();
        _selectPickerSource = null;
        if (_state.zone === 'modal') _popZone();
        _syncFocus();
    }

    // ── Action handlers ───────────────────────────────────────────────────────

    function _handleA() {
        switch (_state.zone) {

            case 'modal': {
                const el = _state.modalFocused;
                if (!el) break;
                if (el.tagName === 'INPUT') {
                    if (el.type === 'checkbox') {
                        el.click();
                    } else if (el.type === 'range') {
                        el.focus();
                    } else if (el.type === 'number') {
                        _state.activeInput = el;
                        _pushZone('number-input');
                        _stampGpTextFocus();
                        el.focus();
                        el.select();
                        _syncFocus();
                    } else {
                        _state.activeInput = el;
                        _pushZone('text-input');
                        _stampGpTextFocus();
                        el.focus();
                        _syncFocus();
                    }
                } else if (el.tagName === 'SELECT') {
                    _openSelectPicker(el);
                } else if (el.tagName === 'TEXTAREA') {
                    _state.activeInput = el;
                    _pushZone('text-input');
                    _stampGpTextFocus();
                    el.focus();
                    _syncFocus();
                } else if (el.classList?.contains('pill-input-box')) {
                    const inp = el.querySelector('.pill-text-input');
                    if (inp) {
                        _state.activeInput = inp;
                        _pushZone('text-input');
                        _stampGpTextFocus();
                        inp.focus();
                        _syncFocus();
                    }
                } else if (el.tagName === 'LI') {
                    const cb = el.querySelector('input[type="checkbox"]');
                    if (cb) {
                        // Dedup toggle and similar checkbox-in-li patterns
                        cb.click();
                    } else if (el.dataset.plat) {
                        // Platform priority reorder: A grabs/drops the item
                        if (_state.reorderEl === el) {
                            el.classList.remove('plat-held');
                            _state.reorderEl = null;
                        } else {
                            if (_state.reorderEl) _state.reorderEl.classList.remove('plat-held');
                            _state.reorderEl = el;
                            el.classList.add('plat-held');
                        }
                    } else {
                        // Generic clickable li (e.g. split-picker list items)
                        el.click();
                        requestAnimationFrame(() => {
                            const candidates = _modalCandidates();
                            if (!_state.modalFocused || _state.modalFocused.offsetParent === null || !candidates.includes(_state.modalFocused)) {
                                const prevRow = _state.modalFocused?.dataset?.modalRow;
                                const sameRow = prevRow != null && candidates.find(c => c.dataset.modalRow === prevRow);
                                _state.modalFocused = sameRow || candidates[0] || null;
                            }
                            _syncFocus();
                        });
                    }
                } else {
                    el.click();
                    // Re-sync in rAF so if the click opened a sub-modal focus lands on its first element.
                    // If the click caused the modal to re-render (removing the focused element), prefer a
                    // candidate with the same data-modal-row before falling back to the first element.
                    requestAnimationFrame(() => {
                        const candidates = _modalCandidates();
                        if (!_state.modalFocused || _state.modalFocused.offsetParent === null || !candidates.includes(_state.modalFocused)) {
                            const prevRow = _state.modalFocused?.dataset?.modalRow;
                            const sameRow = prevRow != null && candidates.find(c => c.dataset.modalRow === prevRow);
                            _state.modalFocused = sameRow || candidates[0] || null;
                        }
                        _syncFocus();
                    });
                }
                break;
            }

            case 'ctx-menu': {
                if (_state.subItem >= 0) {
                    _ctxSubItems()[_state.subItem]?.click();
                } else {
                    const items = _ctxItems();
                    const el = items[_state.col];
                    if (el) {
                        if (el.classList.contains('has-sub')) {
                            // Enter submenu — add class to force it visible via CSS
                            el.classList.add('ctx-sub-open');
                            _state.subItem = 0;
                            _syncFocus();
                        } else {
                            el.click();
                        }
                    }
                }
                break;
            }

            case 'nav': {
                const items = _navItems();
                items[_state.col]?.click();
                break;
            }

            case 'dropdown': {
                const items = _dropdownItems();
                const el = items[_state.col];
                if (el) {
                    if (el.classList.contains('custom-select-option')) {
                        // bubbles:false — prevents bubbling to document mousedown which would deactivate gamepad
                        el.dispatchEvent(new MouseEvent('mousedown', { bubbles: false, cancelable: true }));
                        _popZone();
                        _syncFocus();
                    } else {
                        el.click();
                        // Not every hamburger item closes the menu (e.g. "Check
                        // for Updates" just updates its own label in place) —
                        // only pop back to the underlying page if the dropdown
                        // actually closed as a result of the click, otherwise
                        // stay put so focus doesn't jump to the page behind a
                        // menu that's still open.
                        requestAnimationFrame(() => {
                            // If the click opened a watched modal, its MutationObserver
                            // microtask already fired by now (microtasks drain before
                            // the next animation frame) and moved the zone to 'modal'
                            // via _onModalOpen(), which pops 'dropdown' itself. Popping
                            // again here would undo that and strand focus back on the
                            // page behind the modal, so only act if still in 'dropdown'.
                            if (_state.zone !== 'dropdown') return;
                            if (_dropdownIsOpen()) {
                                const newItems = _dropdownItems();
                                _state.col = Math.min(_state.col, Math.max(0, newItems.length - 1));
                                _syncFocus();
                            } else {
                                _popZone();
                                _syncFocus();
                            }
                        });
                    }
                }
                return; // skip post-A dropdown detection
            }

            case 'content': {
                switch (PAGE) {

                    case 'home': {
                        const rows = _homeRows();
                        const row  = rows[_state.row];
                        if (!row) break;
                        const cap = row.items[_state.col];
                        if (!cap) break;
                        if (document.body.classList.contains('edit-mode')) {
                            if (cap.classList.contains('drag-handle')) {
                                // Find direct child of #shelf-container to use as the drag unit
                                const sc = document.getElementById('shelf-container');
                                let shelfRow = cap;
                                while (shelfRow && shelfRow.parentElement !== sc) shelfRow = shelfRow.parentElement;
                                if (shelfRow && !shelfRow.classList.contains('add-shelf-btn')) {
                                    if (_shelfGpDragEl === shelfRow) {
                                        shelfRow.classList.remove('shelf-gp-held');
                                        _shelfGpDragEl = null;
                                        if (typeof syncShelvesOrderFromDOM === 'function') syncShelvesOrderFromDOM();
                                    } else {
                                        if (_shelfGpDragEl) _shelfGpDragEl.classList.remove('shelf-gp-held');
                                        _shelfGpDragEl = shelfRow;
                                        shelfRow.classList.add('shelf-gp-held');
                                    }
                                }
                            } else if (cap.tagName === 'INPUT' && cap.type === 'number') {
                                _state.activeInput = cap;
                                _pushZone('number-input');
                                _stampGpTextFocus();
                                cap.focus();
                                cap.select();
                                _syncFocus();
                            } else if (cap.tagName === 'BUTTON') {
                                cap.click();
                            }
                        } else {
                            const appid = parseInt(cap.dataset.appid);
                            if (appid) launchGame(appid);
                        }
                        break;
                    }

                    case 'library': {
                        if (_state.row === -1) {
                            const items = _libraryToolbarItems();
                            const el = items[_state.col];
                            if (el) {
                                if (el.tagName === 'INPUT') {
                                    _state.activeInput = el;
                                    _pushZone('text-input');
                                    _stampGpTextFocus();
                                    el.focus();
                                    _syncFocus();
                                } else if (el.tagName === 'SELECT') {
                                    _openSelectPicker(el);
                                } else {
                                    el.click();
                                }
                            }
                        } else {
                            const items = _libraryNavItems();
                            const item  = items[_state.row];
                            if (!item) break;
                            if (_isGroupHeader(item)) {
                                item.click(); // toggles group collapse
                                requestAnimationFrame(() => {
                                    const newItems = _libraryNavItems();
                                    if (_state.row >= newItems.length) {
                                        _state.row = Math.max(0, newItems.length - 1);
                                    }
                                    _syncFocus();
                                });
                                break;
                            }
                            // In list mode: A opens the detail pane
                            if (typeof _artOrientation !== 'undefined' && _artOrientation === 'list') {
                                item.click();
                                _pushZone('modal');
                                _syncFocus();
                                break;
                            }
                            if (document.body.classList.contains('select-mode')) {
                                item.click(); // toggles selection via onCardClick
                            } else {
                                const appid = parseInt(item.dataset.appid);
                                if (appid) launchGame(appid);
                            }
                        }
                        break;
                    }

                    case 'pick': {
                        const rows = _pickRows();
                        const row  = rows[_state.row];
                        if (!row) break;
                        if (row.type === 'slider') {
                            row.items[0]?.focus();
                        } else if (row.type === 'bound') {
                            const inp = row.items[0];
                            if (inp) {
                                _state.activeInput = inp;
                                _pushZone(inp.type === 'number' ? 'number-input' : 'text-input');
                                _stampGpTextFocus();
                                inp.focus();
                                inp.select();
                                _syncFocus();
                            }
                        } else if (row.type === 'toggle') {
                            const item = row.items[_state.col];
                            if (!item) break;
                            if (item.classList.contains('toggle-switch')) {
                                const cb = item.querySelector('input[type="checkbox"]');
                                if (cb) { cb.checked = !cb.checked; cb.dispatchEvent(new Event('change')); }
                            } else {
                                item.click(); // filter link
                            }
                        } else if (row.type === 'results') {
                            const card  = row.items[_state.col];
                            if (!card) break;
                            const appid = parseInt(card.dataset.appid);
                            if (appid) launchGame(appid);
                        } else {
                            row.items[_state.col]?.click();
                        }
                        break;
                    }

                }
                break;
            }
        }

        // After any A press, enter dropdown zone if a dropdown just opened
        requestAnimationFrame(() => {
            if (_state.zone === 'dropdown' || !_state.active) return;
            // Dropdown/hamburger navigation only moves a CSS focus ring
            // (_applyFocus never calls .focus() outside text/number-input
            // zones), so if the menu was ever opened with a real mouse click
            // the hamburger button itself keeps native DOM focus the whole
            // time gamepad navigation runs. A synthesized Enter from Steam
            // Input's A-button mapping would then hit that stale focus and
            // natively re-trigger the hamburger button instead of whatever
            // item the gamepad ring is actually highlighting.
            if (!_isTextEntryFocused() && document.activeElement && document.activeElement !== document.body) {
                document.activeElement.blur();
            }
            if (_dropdownIsOpen()) {
                _pushZone('dropdown');
                _state.col = 0;
                _syncFocus();
            }
        });
    }

    function _closeCtxMenu() {
        // hideMenu() is inside an IIFE and not globally accessible.
        // Dispatching Escape triggers the document keydown listener that calls it.
        document.querySelectorAll('.ctx-sub-open').forEach(el => el.classList.remove('ctx-sub-open'));
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    }

    function _closeAnyOpenModal() {
        // Close hamburger menu if open
        const hamburgerMenu = document.getElementById('hamburger-menu');
        if (hamburgerMenu?.classList.contains('open')) {
            hamburgerMenu.classList.remove('open');
            if (_state.zone === 'dropdown') _popZone();
            return true;
        }

        // Close open custom select panels
        const openSelect = document.querySelector('.custom-select.open');
        if (openSelect) {
            openSelect.classList.remove('open');
            const p = openSelect.querySelector('.custom-select-panel');
            if (p) p.style.display = 'none';
            if (_state.zone === 'dropdown') _popZone();
            return true;
        }

        // Close custom select picker first
        if (document.getElementById('_gp-select-picker')) { _closeSelectPicker(); return true; }

        // pd-dialog-overlay (confirm/alert) — cancel it
        const dlg = document.getElementById('pd-dialog-overlay');
        if (dlg && _isModalVisible(dlg)) {
            document.getElementById('pd-btn-cancel')?.click();
            return true;
        }

        // Dynamic plugin manage sub-modals (lazily created; scan by ID suffix, innermost first)
        for (const el of document.querySelectorAll('[id$="-manage-oauth-modal"]')) {
            if (_isModalVisible(el)) {
                const id = el.id.replace(/-manage-oauth-modal$/, '');
                if (typeof _closeManageOauth === 'function') _closeManageOauth(id);
                return true;
            }
        }
        for (const el of document.querySelectorAll('[id$="-manage-modal"]')) {
            if (_isModalVisible(el)) {
                const id = el.id.replace(/-manage-modal$/, '');
                if (typeof _closeManageModal === 'function') _closeManageModal(id);
                return true;
            }
        }

        // Try every known close function in priority order.
        // Sub-modals are listed before their parent so B closes innermost first.
        const checks = [
            // color picker popover (dynamically created)
            ['_color-picker-popover', 'closeColorPicker'],
            // install-update confirmation (base.html)
            ['update-confirm-overlay', '_closeUpdateConfirm'],
            // library page bulk modals
            ['bulk-edit-modal',       'closeBulkEditModal'],
            ['bulk-rescrape-modal',   'closeBulkRescrapeModal'],
            ['bulk-delete-modal',     'closeBulkDeleteModal'],
            // sub-modals (before their parents)
            ['cardOutlinesModal',     'closeCardOutlinesModal'],
            ['cardBadgesModal',       'closeCardBadgesModal'],
            ['bg-modal',              'closeBgModal'],
            ['theme-modal',           'closeThemeModal'],
            ['theme-picker-modal',    'closeThemePickerModal'],
            ['dup-entries-modal',     'closeDupEntriesModal'],
            ['pagywosg-modal',        'closePagModal'],
            ['miam-modal',            'closeMiamModal'],
            ['santa-modal',           'closeSantaModal'],
            ['backup-modal',          'closeBackupModal'],
            ['import-modal',          'closeImportModal'],
            ['playnite-modal',        'closePlayniteModal'],
            ['art-source-modal',      'closeArtSourceEditor'],
            ['filter-io-modal',       'closeFilterIoModal'],
            ['gamepad-remap-modal',   'closeGamepadRemap'],
            ['gamepad-wizard-modal',  'closeGamepadWizard'],
            ['gamepad-names-modal',   'closeGamepadNames'],
            ['gamepad-diag-modal',    'closeGamepadDiag'],
            ['send-log-modal',        'closeSendLogModal'],
            ['steam-junk-modal',      'closeSteamJunkModal'],
            // settings hub sub-modals (before settings-modal itself)
            ['account-modal',         'closeAccountModal'],
            ['appearance-modal',      'closeAppearanceModal'],
            ['library-modal',         'closeLibraryModal'],
            ['gamepad-modal',         'closeGamepadModal'],
            ['tuning-modal',          'closeTuningModal'],
            ['advanced-modal',        'closeAdvancedModal'],
            // top-level hamburger modals
            ['hltb-modal',            'closeHltbModal'],
            ['settings-modal',        'closeSettingsModal'],
            ['emulators-modal',       'closeEmulatorsModal'],
            ['plugins-modal',         'closePluginsModal'],
            ['community-modal',       'closeCommunityModal'],
            ['data-modal',            'closeDataModal'],
            ['blacklist-modal',       'closeBlacklistModal'],
            ['add-game-modal',        'closeAddGameModal'],
            ['store-names-modal',     'closeStoreNamesModal'],
            ['tutorial-modal',        'closeTutorialModal'],
            // home page edit mode panels
            ['shelf-edit-modal',      'semClose'],
            ['dedup-panel',           'closeDedupPanel'],
            ['split-picker',          'closeSplitPicker'],
        ];
        for (const [id, fn] of checks) {
            const el = document.getElementById(id);
            if (el && _isModalVisible(el)) {
                if (typeof window[fn] === 'function') window[fn]();
                else {
                    // Fallback: click the ✕ button inside the modal
                    el.querySelector('button[onclick*="close"], button.modal-close')?.click();
                }
                return true;
            }
        }
        return false;
    }

    function _isTextEntryFocused() {
        const el = document.activeElement;
        if (!el) return false;
        if (el.tagName === 'TEXTAREA') return true;
        if (el.tagName === 'INPUT') {
            const t = (el.type || 'text').toLowerCase();
            return t === 'text' || t === 'search' || t === 'number' ||
                   t === 'password' || t === 'email' || t === 'url' || t === 'tel';
        }
        return false;
    }

    function _handleB() {
        // Suppress B while the eyedropper subprocess owns the screen, and for a short
        // cooldown after it exits (the B press that dismissed the subprocess is still
        // in the gamepad state when the next RAF fires).
        if (window._cpEyedropperBusy || window._cpEyedropperCooldown) return;

        // Drop held shelf row
        if (_shelfGpDragEl) {
            _shelfGpDragEl.classList.remove('shelf-gp-held');
            if (typeof syncShelvesOrderFromDOM === 'function') syncShelvesOrderFromDOM();
            _shelfGpDragEl = null;
            return;
        }

        // Drop held platform-priority item
        if (_state.reorderEl) {
            _state.reorderEl.classList.remove('plat-held');
            _state.reorderEl = null;
            return;
        }

        // Exit text-input / number-input zone — blur the input and return to previous zone
        if (_state.zone === 'text-input' || _state.zone === 'number-input') {
            if (_state.activeInput) { _state.activeInput.blur(); _state.activeInput = null; }
            _popZone();
            _syncFocus();
            return;
        }

        // A text field can end up focused without ever entering the text-input
        // zone above — e.g. tapped directly via the Steam Deck touchscreen/
        // trackpad instead of selected with A. Gamescope's on-screen keyboard
        // also binds B to dismiss itself, and there's no web API to detect
        // whether it's open, so the same B press both closes the keyboard and
        // (without this check) falls through to close the modal underneath
        // it. Blur the field first; a second B press then closes the modal.
        if (_isTextEntryFocused()) {
            document.activeElement.blur();
            return;
        }

        // If in dropdown zone, close just the dropdown and return to previous zone
        if (_state.zone === 'dropdown') {
            _closeAnyOpenModal();
            _syncFocus();
            return;
        }

        // If in ctx-menu submenu, exit submenu first
        if (_state.zone === 'ctx-menu' && _state.subItem >= 0) {
            _state.subItem = -1;
            document.querySelectorAll('.ctx-sub-open').forEach(el => el.classList.remove('ctx-sub-open'));
            _syncFocus();
            return;
        }

        // Close context menu
        const ctxMenu = document.getElementById('ctx-menu');
        if (ctxMenu?.classList.contains('visible')) {
            if (_state.zone === 'ctx-menu') _popZone();
            _closeCtxMenu();
            return;
        }

        // Close edit/filter modals (these functions are global)
        const editModal = document.getElementById('editModal');
        if (editModal && editModal.style.display !== 'none') {
            if (_state.zone === 'modal') _popZone();
            if (typeof closeModal === 'function') closeModal();
            _syncFocus();
            return;
        }

        const filterModal = document.getElementById('filterModal');
        if (filterModal && filterModal.style.display !== 'none') {
            if (_state.zone === 'modal') _popZone();
            if (typeof closeFilterModal === 'function') closeFilterModal();
            _syncFocus();
            return;
        }

        const viewModal = document.getElementById('viewModal');
        if (viewModal && viewModal.style.display !== 'none') {
            if (_state.zone === 'modal') _popZone();
            if (typeof closeViewModal === 'function') closeViewModal();
            _syncFocus();
            return;
        }

        // Close any other open modal (bulk edit, tools modals, edit-mode panels)
        if (_closeAnyOpenModal()) return;

        // Exit home page edit mode
        if (PAGE === 'home' && document.body.classList.contains('edit-mode')) {
            if (typeof exitEditMode === 'function') exitEditMode();
            return;
        }

        if (typeof isFullscreen === 'function' && isFullscreen()) {
            if (typeof exitFullscreen === 'function') exitFullscreen();
        }
    }

    function _handleX() {
        // Open context menu on the focused game element
        let gameEl = null;

        if (_state.zone === 'content') {
            switch (PAGE) {
                case 'home': {
                    const rows = _homeRows();
                    gameEl = rows[_state.row]?.items[_state.col] || null;
                    break;
                }
                case 'library': {
                    if (_state.row >= 0) {
                        const item = _libraryNavItems()[_state.row] || null;
                        gameEl = (_isGroupHeader(item)) ? null : item;
                    }
                    break;
                }
                case 'pick': {
                    const rows = _pickRows();
                    const row  = rows[_state.row];
                    if (row?.type === 'results') {
                        gameEl = row.items[_state.col] || null;
                    }
                    break;
                }
            }
        }

        if (!gameEl) return;

        // Save the content position NOW before any zone changes.
        // This is the position we want to return to after closing the ctx-menu
        // OR after closing any modal opened from the ctx-menu (e.g. Edit Game).
        const _returnZone = _state.zone;
        const _returnRow  = _state.row;
        const _returnCol  = _state.col;

        // Position menu at top-right of the focused element
        const rect = gameEl.getBoundingClientRect();
        const evt  = new MouseEvent('contextmenu', {
            bubbles:   true,
            cancelable: true,
            clientX:   rect.right,
            clientY:   rect.top,
        });
        gameEl.dispatchEvent(evt);

        // After the menu is built (async due to status fetch), push ctx-menu zone
        // with the correct return position pre-loaded into prevZone/prevRow/prevCol
        requestAnimationFrame(() => {
            const menu = document.getElementById('ctx-menu');
            if (menu?.classList.contains('visible')) {
                // Manually set up zone stack so return target is content, not whatever zone was
                _state.prevZone = _returnZone;
                _state.prevRow  = _returnRow;
                _state.prevCol  = _returnCol;
                _state.zone     = 'ctx-menu';
                _state.subItem  = -1;
                // Find first non-disabled game-section item
                const items = _ctxItems();
                const firstGame = items.findIndex(el => {
                    return el.id === 'ctx-launch' || el.id === 'ctx-install' ||
                           el.id === 'ctx-store'  || el.id === 'ctx-completion' ||
                           el.id === 'ctx-edit';
                });
                _state.col = firstGame >= 0 ? firstGame : 0;
                _syncFocus();
            }
        });
    }

    function _handleY() {
        // Open edit modal for focused game
        let appid = null;

        if (_state.zone === 'content') {
            switch (PAGE) {
                case 'home': {
                    const rows = _homeRows();
                    const cap  = rows[_state.row]?.items[_state.col];
                    appid = cap ? parseInt(cap.dataset.appid) : null;
                    break;
                }
                case 'library': {
                    if (_state.row >= 0) {
                        const item = _libraryNavItems()[_state.row];
                        appid = (item && !_isGroupHeader(item)) ? parseInt(item.dataset.appid) : null;
                    }
                    break;
                }
                case 'pick': {
                    const rows = _pickRows();
                    const row  = rows[_state.row];
                    if (row?.type === 'results') {
                        const card = row.items[_state.col];
                        appid = card ? parseInt(card.dataset.appid) : null;
                    }
                    break;
                }
            }
        }

        if (!appid) return;

        if (typeof openEditModalById === 'function') {
            openEditModalById(appid);
            _pushZone('modal');
            requestAnimationFrame(() => { if (_state.zone === 'modal') _syncFocus(); });
        } else {
            fetch(`/api/game/${appid}`)
                .then(r => r.json())
                .then(data => {
                    if (data.status === 'success' && typeof openEditModal === 'function') {
                        openEditModal(data.game);
                        _pushZone('modal');
                        requestAnimationFrame(() => { if (_state.zone === 'modal') _syncFocus(); });
                    }
                })
                .catch(() => {});
        }
    }

    function _handleBack() {
        // Don't touch the hamburger while any modal is open — let B handle closing.
        if (_anyWatchedOpen()) return;
        const hm = document.getElementById('hamburger-menu');
        if (!hm) return;
        if (hm.classList.contains('open')) {
            hm.classList.remove('open');
            if (_state.zone === 'dropdown') _popZone();
            _syncFocus();
        } else {
            hm.classList.add('open');
            // Activate if not already — _syncFocus() requires _state.active and
            // _activate() would overwrite the zone we're about to push, so we do
            // the activation steps manually here.
            if (!_state.active) {
                _state.active = true;
                _hideCursor();
                if (window._clearGameCardHover) window._clearGameCardHover();
                if (window._cancelTooltipReshow) window._cancelTooltipReshow();
            }
            _pushZone('dropdown');
            _state.col = 0;
            _syncFocus();
        }
    }

    function _handleStart() {
        // Act like A when focused on a game card (launch the game)
        if (!_state.active) return;
        if (_state.zone === 'content') {
            switch (PAGE) {
                case 'home': {
                    const rows = _homeRows();
                    const cap  = rows[_state.row]?.items[_state.col];
                    const appid = cap ? parseInt(cap.dataset.appid) : null;
                    if (appid) launchGame(appid);
                    break;
                }
                case 'library': {
                    if (_state.row >= 0) {
                        const item = _libraryNavItems()[_state.row];
                        const appid = (item && !_isGroupHeader(item)) ? parseInt(item.dataset.appid) : null;
                        if (appid) launchGame(appid);
                    }
                    break;
                }
                case 'pick': {
                    const rows = _pickRows();
                    const row  = rows[_state.row];
                    if (row?.type === 'results') {
                        const card  = row.items[_state.col];
                        const appid = card ? parseInt(card.dataset.appid) : null;
                        if (appid) launchGame(appid);
                    }
                    break;
                }
            }
        }
    }

    // LB/RB switch pages, and the new page's poll loop sees a still-held bumper as a fresh press, so a
    // slightly long press (or switch bounce) skipped two pages. A page change arms a lock that holds
    // until both bumpers have been seen released, plus a short debounce within a page.
    const PAGE_NAV_DEBOUNCE_MS = 100;
    let _pageNavLock = false, _lastPageNav = 0;
    try {
        const t = parseInt(safeSession.getItem('pd_page_nav_at') || '0', 10);
        _pageNavLock = !!t && Date.now() - t < 5000;
    } catch (e) {}

    function _pageNav(step) {
        if (_state.zone === 'modal' || _pageNavLock) return;
        const now = performance.now();
        if (now - _lastPageNav < PAGE_NAV_DEBOUNCE_MS) return;
        const idx = _currentPageIdx();
        const to = idx + step;
        if (to < 0 || to > PAGE_URLS.length - 1) return;
        _lastPageNav = now;
        try { safeSession.setItem('pd_page_nav_at', String(Date.now())); } catch (e) {}
        window.location.href = PAGE_URLS[to];
    }

    function _handleLB() { _pageNav(-1); }
    function _handleRB() { _pageNav(1); }

    // The right stick scrolls the page without touching the focus ring, so after a long scroll the
    // focused card can be pages away. On release, if the focused element is off-screen, move focus to
    // the visible card nearest it horizontally on the first fully visible row (Library) or to the first
    // visible shelf (Home). Focus is applied without scrolling, so the page stays where the user put it.
    function _refocusAfterScroll() {
        if (!_state.active || _state.zone !== 'content') return;
        if (PAGE !== 'home' && PAGE !== 'library') return;
        if (document.body.classList.contains('edit-mode')) return;
        if (PAGE === 'library' && typeof _artOrientation !== 'undefined' && _artOrientation === 'list') return;
        const navEl  = document.querySelector('.nav-header');
        const top    = navEl ? navEl.getBoundingClientRect().bottom : 0;
        const bottom = window.innerHeight;
        const onScreen = r => Math.min(r.bottom, bottom) - Math.max(r.top, top) >= Math.min(r.height, bottom - top) * 0.5;
        const cur = document.querySelector('.gamepad-focus');
        const curRect = cur ? cur.getBoundingClientRect() : null;
        if (curRect && onScreen(curRect)) return;
        const cx = curRect ? curRect.left + curRect.width / 2 : 0;

        if (PAGE === 'library') {
            const items = _libraryNavItems();
            const n = items.length;
            if (!n) return;
            // Tops only increase down the DOM, so binary search for the first item at or below the nav.
            let lo = 0, hi = n;
            while (lo < hi) {
                const mid = (lo + hi) >> 1;
                if (items[mid].getBoundingClientRect().top >= top - 1) hi = mid; else lo = mid + 1;
            }
            let i = Math.min(lo, n - 1);
            while (i < n - 1 && _isGroupHeader(items[i])) i++;
            while (i > 0 && _isGroupHeader(items[i])) i--;
            if (_isGroupHeader(items[i])) return;
            const rowTop = items[i].getBoundingClientRect().top;
            let best = i, bestDist = Infinity;
            for (let j = i; j < n && !_isGroupHeader(items[j]); j++) {
                const r = items[j].getBoundingClientRect();
                if (Math.abs(r.top - rowTop) >= 10) break;
                const d = Math.abs(r.left + r.width / 2 - cx);
                if (d < bestDist) { bestDist = d; best = j; }
            }
            _state.row = best;
            _state.focusedAppid = parseInt(items[best].dataset.appid) || null;
            _applyFocus(items[best]);
        } else {
            const rows = _homeRows();
            if (!rows.length) return;
            let r = rows.findIndex(x => { const b = x.el.getBoundingClientRect(); return b.top >= top - 1 && b.top < bottom; });
            if (r < 0) r = rows.findIndex(x => onScreen(x.el.getBoundingClientRect()));
            if (r < 0) r = rows.length - 1;
            _state.row = r;
            _state.col = Math.min(_state.savedCol, rows[r].items.length - 1);
            _applyFocus(rows[r].items[_state.col]);
        }
    }

    // ── Button/axis dispatch ──────────────────────────────────────────────────

    // Map button index → handler (standard Xbox / standard-mapping layout)
    const _BTN_HANDLERS = {
        [BTN_IDX.a]:     () => _handleA(),
        [BTN_IDX.b]:     () => _handleB(),
        [BTN_IDX.x]:     () => _handleX(),
        [BTN_IDX.y]:     () => _handleY(),
        [BTN_IDX.back]:  () => _handleBack(),
        [BTN_IDX.start]: () => _handleStart(),
        [BTN_IDX.lb]:    () => _handleLB(),
        [BTN_IDX.rb]:    () => _handleRB(),
        [BTN_IDX.up]:    () => _handleUp(),
        [BTN_IDX.down]:  () => _handleDown(),
        [BTN_IDX.left]:  () => _handleLeft(),
        [BTN_IDX.right]: () => _handleRight(),
    };

    // Buttons that use auto-repeat when held
    const _REPEAT_BTNS = new Set([BTN_IDX.up, BTN_IDX.down, BTN_IDX.left, BTN_IDX.right]);

    // Buttons that fire immediately without needing nav activation first
    const _IMMEDIATE_BTNS = new Set([BTN_IDX.lb, BTN_IDX.rb, BTN_IDX.back]);

    // Gamepad shortcuts (Gamepad Controls, unset by default): a button bound to one of these
    // runs a card action on the game under the focus ring, same actions as the mouse rules.
    const _SHORTCUT_ACTIONS = {
        sc_store: 'store', sc_folder: 'open_folder',
        sc_achievements: 'achievements', sc_community_hub: 'community_hub',
    };

    // The card or capsule under the gamepad focus on Home/Library/Pick 6, or null.
    function _focusedGameEl() {
        if (_state.zone !== 'content') return null;
        switch (PAGE) {
            case 'home': {
                const rows = _homeRows();
                return rows[_state.row]?.items[_state.col] || null;
            }
            case 'library': {
                if (_state.row < 0) return null;
                const item = _libraryNavItems()[_state.row] || null;
                return item && !_isGroupHeader(item) ? item : null;
            }
            case 'pick': {
                const row = _pickRows()[_state.row];
                return row?.type === 'results' ? (row.items[_state.col] || null) : null;
            }
        }
        return null;
    }

    function _runShortcut(name) {
        const el = _focusedGameEl();
        const appid = el ? parseInt(el.dataset.appid, 10) : NaN;
        if (isNaN(appid) || typeof window.pdRunCardAction !== 'function') return;
        // Home capsules are the card itself; Library and Pick cards hold the art element.
        const area = el.querySelector('.capsule-container, .result-art') || el;
        window.pdRunCardAction(_SHORTCUT_ACTIONS[name], appid, area);
    }

    // The raw button an action is on now: the user's own pick, else its default unless that button was
    // given another job (or cleared). null when the action has no button.
    // defaultExists false: the pad's layout has no such button (a converted pad then reads it as never pressed).
    function _rawFor(action, defaultExists = true) {
        for (const [k, v] of Object.entries(_userRemap)) if (v === action) return +k;
        const d = BTN_IDX[action];
        return defaultExists && _userRemap[d] === undefined ? d : null;
    }

    function _onButton(rawIdx, isRepeat) {
        const userAction     = _userRemap[rawIdx];
        if (_SHORTCUT_ACTIONS[userAction]) {
            // Only while navigating the page's games; never inside a dialog or text field.
            if (isRepeat) return;
            if (!_state.active) { _activate(); return; }
            _runShortcut(userAction);
            return;
        }
        const platformAction = !userAction && _activeMapping?.btns[rawIdx];
        const resolvedAction = userAction || platformAction;
        const effectiveIdx   = resolvedAction ? BTN_IDX[resolvedAction] : rawIdx;
        // While a text input has focus, only B is handled (to exit); everything else is typed.
        if (_state.zone === 'text-input' && effectiveIdx !== BTN_IDX.b) return;
        // While a number input has focus, only B/up/down are handled.
        if (_state.zone === 'number-input' && effectiveIdx !== BTN_IDX.b && effectiveIdx !== BTN_IDX.up && effectiveIdx !== BTN_IDX.down) return;
        const handler = _BTN_HANDLERS[effectiveIdx];
        if (!handler) return;
        if (_IMMEDIATE_BTNS.has(effectiveIdx)) {
            handler();
            return;
        }
        if (!_state.active) {
            if (!isRepeat) _activate();
            return;
        }
        handler();
    }

    // ── Gamepad polling ───────────────────────────────────────────────────────
    let _pollCount = 0;
    let _rafId = null;
    let _wasUnfocused = false;

    function _pollLoop() {
        _rafId = requestAnimationFrame(_pollLoop);
        _pollCount++;

        // Steam Deck/gamescope: switching to the Deck's own home/library UI
        // (or even a plain install-confirmation popup over some other game)
        // doesn't reliably update WebKit's own document.hasFocus()/hidden --
        // confirmed on real hardware: gamepad input kept driving PlayDate's
        // UI regardless. window._nativeWindowActive, when present, comes
        // straight from GTK's is-active property (gtk4webview.py's
        // notify::is-active handler) -- the compositor's real xdg_toplevel
        // activation state, one level below WebKit's own focus tracking and
        // far more likely to be correct under gamescope. Falls back to the
        // DOM check when that global hasn't been set yet (e.g. very first
        // frames before GTK's first notify fires, or non-GTK4 platforms).
        const unfocused = (typeof window._nativeWindowActive === 'boolean')
            ? !window._nativeWindowActive
            : (document.hidden || !document.hasFocus());
        if (unfocused) {
            if (!_wasUnfocused) {
                _wasUnfocused = true;
                _clearGamepadState();
                // Steam Input can synthesize a real Enter/Space keydown for
                // the A button (same mechanism already noted above for
                // Escape/arrow keys), independent of this poll loop. If a
                // PlayDate button still has DOM focus when that arrives, the
                // browser's own "Enter activates the focused element"
                // behavior fires it directly -- bypassing every focus check
                // here entirely, since it never goes through gamepad state
                // at all. Blurring on the unfocus transition removes the
                // target for that synthesized keypress to land on.
                // Real text/number entry is exempted: this same unfocus
                // transition also fires the instant Steam Deck's on-screen
                // keyboard (STEAM+X) pops open, since that's a separate
                // surface that steals the compositor's real activation state
                // from PlayDate's own window -- blurring here happened
                // before the user ever got to type a character into the
                // field the OSK was opened for. A stray focused button can't
                // be typed into, so it's still safe to blur those.
                if (document.activeElement && document.activeElement !== document.body && !_isTextEntryFocused()) {
                    document.activeElement.blur();
                }
            }
            return;
        }
        _wasUnfocused = false;

        if (!_gamepadEnabled) return;

        let gp = null;
        if (_DECK_SESSION) {
            // Fed by main.py's evdev reader off Steam's virtual pad.
            gp = (window._pdPad && window._pdPad.connected) ? window._pdPad : null;
        } else {
            const gamepads = navigator.getGamepads ? navigator.getGamepads() : [];
            for (const g of gamepads) { if (g) { gp = g; break; } }
            gp = pdStandardizeGamepad(gp);
        }
        if (!gp) return;

        if (_gameSuppressed) {
            if (gp.buttons.some(b => b.pressed || b.value > 0.5))
                document.dispatchEvent(new CustomEvent('gamepad-suppressed-input'));
            return;
        }

        if (!_gpEverSeen) {
            _gpEverSeen = true;
            safeSession.setItem('pd_gp_seen', '1');
        }

        if (gp.id !== _lastGpId) {
            _lastGpId = gp.id;
            _activeMapping = PLATFORM_MAPPINGS.find(m => m.detect(gp.id)) || null;
        }

        const now = performance.now();

        // ── Buttons ───────────────────────────────────────────────────────────
        // When the remap modal is capturing a button press, keep prev state updated
        // so the remap RAF sees clean edges, but suppress all normal dispatch.
        // Safety net: auto-clear if the remap modal is no longer visible.
        if (_capturing) {
            const remapModal = document.getElementById('gamepad-remap-modal');
            if (!remapModal || remapModal.style.display === 'none') {
                _capturing = false;
            } else {
                gp.buttons.forEach((btn, i) => { _gp.prev[i] = btn.pressed || btn.value > 0.5; });
                return;
            }
        }

        // Gamepad Setup: while its live view is showing, or the layout wizard or button-name editor
        // is open, buttons are only reported (they don't navigate), so each one can be watched or
        // recorded. With the live view hidden the pad navigates that screen like any other.
        const isOpen = id => { const m = document.getElementById(id); return !!m && m.style.display !== 'none' && m.style.display !== ''; };
        // The layout wizard only reports buttons while a step is waiting for one; its drawing editor and
        // finished screen are navigated with the pad like any other dialog.
        const recording = !!window._gpwRecording?.() || isOpen('gamepad-names-modal');
        const liveOn = window._gpdLive === true && isOpen('gamepad-diag-modal');
        if (recording || liveOn) {
            gp.buttons.forEach((btn, i) => {
                const pressed    = btn.pressed || btn.value > 0.5;
                const wasPressed = !!_gp.prev[i];
                if (pressed && !wasPressed) _gp.heldSince[i] = now;
                else if (!pressed && wasPressed) delete _gp.heldSince[i];
                _gp.prev[i] = pressed;
            });
            // Holding Back hides the live view, not the modal; a pad with no Back button uses Confirm instead,
            // so the view can always be left. Not while recording: that button may be what is being recorded.
            const layoutMap = gp._pdLayout && gp._pdLayout.map;
            const holdIdx = _rawFor('b', !layoutMap || /(^|,)b:/.test(layoutMap)) ?? _rawFor('a');
            const held = holdIdx != null ? _gp.heldSince[holdIdx] : null;
            if (held && !recording && now - held > GP_DIAG_CLOSE_HOLD_MS) {
                delete _gp.heldSince[holdIdx];
                if (typeof gpdHideLive === 'function') gpdHideLive();
            }
            return;
        }

        if (_pageNavLock) {
            const held = [_rawFor('lb'), _rawFor('rb')].some(i => i != null && gp.buttons[i] && (gp.buttons[i].pressed || gp.buttons[i].value > 0.5));
            if (!held) _pageNavLock = false;
        }

        gp.buttons.forEach((btn, i) => {
            const pressed    = btn.pressed || btn.value > 0.5;
            const wasPressed = !!_gp.prev[i];

            if (pressed && !wasPressed) {
                _gp.heldSince[i]  = now;
                _gp.lastRepeat[i] = now;
                _onButton(i, false);
            } else if (pressed && wasPressed && _REPEAT_BTNS.has(i) && _state.active) {
                if (now - _gp.heldSince[i]  > REPEAT_INITIAL &&
                    now - _gp.lastRepeat[i] > REPEAT_RATE) {
                    _gp.lastRepeat[i] = now;
                    _onButton(i, true);
                }
            } else if (!pressed && wasPressed) {
                delete _gp.heldSince[i];
                delete _gp.lastRepeat[i];
            }
            _gp.prev[i] = pressed;
        });

        // Sticks are suppressed while a text field has real focus — Steam Deck's
        // on-screen keyboard also reads stick input for its own key navigation,
        // and without this both the OSK and the page would move at once.
        // Buttons are unaffected (per-button zone guards, e.g. B's exit-text-
        // input handling, still need to fire normally), only continuous stick
        // movement is skipped here.
        if (_isTextEntryFocused()) {
            _gp.stickDir = null;
            if (_gp.rStickHeldSince && typeof window._scrollPreviewHide === 'function') window._scrollPreviewHide();
            _gp.rStickHeldSince = 0;
            return;
        }

        // ── Right stick (scroll) ──────────────────────────────────────────────
        const rsy = gp.axes[AXIS_IDX.ry] || 0;
        if (Math.abs(rsy) > STICK_DEAD) {
            if (!_gp.rStickHeldSince) _gp.rStickHeldSince = now;
            const heldMs = now - _gp.rStickHeldSince;
            let speedMult = 1;
            if (heldMs > SCROLL_RAMP_DELAY) {
                const rampSeconds = (heldMs - SCROLL_RAMP_DELAY) / 1000;
                speedMult = Math.min(SCROLL_RAMP_MAX, Math.pow(SCROLL_RAMP_GROWTH, rampSeconds));
            }
            window.scrollBy({ top: rsy * SCROLL_BASE_SPEED * speedMult, behavior: 'auto' });
            // Checked against the actual document bounds rather than
            // comparing scrollY before/after — WebKit's elastic overscroll
            // bounce (and sub-pixel rounding near the edges) means scrollY
            // can still wobble slightly even while visually stuck at the
            // top/bottom, so a frame-to-frame equality check unreliably
            // stayed "not at boundary" there.
            const maxScroll = document.documentElement.scrollHeight - window.innerHeight;
            const atScrollBoundary = (rsy < 0 && window.scrollY <= 2) ||
                                      (rsy > 0 && window.scrollY >= maxScroll - 2);
            // Only once actually ramped up — showing it immediately at base
            // speed would clutter ordinary scrolling, which isn't fast enough
            // to need a position preview at all. Also hidden once the page
            // can't scroll any further (top/bottom reached), since holding
            // the stick there no longer does anything worth previewing.
            if (speedMult >= SCROLL_PREVIEW_MIN && !atScrollBoundary) {
                if (typeof window._scrollPreviewShow === 'function') window._scrollPreviewShow();
                if (typeof window._scrollPreviewUpdate === 'function') window._scrollPreviewUpdate();
            } else if (atScrollBoundary) {
                // Called every frame while stuck here (still held past the
                // boundary), so this must hide immediately rather than via
                // _scrollPreviewHide()'s delayed fade — that reschedules its
                // timer on every call and would never actually fire.
                if (typeof window._scrollPreviewHideImmediate === 'function') window._scrollPreviewHideImmediate();
            } else if (typeof window._scrollPreviewHide === 'function') {
                window._scrollPreviewHide();
            }
        } else {
            if (_gp.rStickHeldSince) {
                if (typeof window._scrollPreviewHide === 'function') window._scrollPreviewHide();
                _refocusAfterScroll();
            }
            _gp.rStickHeldSince = 0;
        }

        // ── Left stick ────────────────────────────────────────────────────────
        const ax = gp.axes[AXIS_IDX.lx] || 0;
        const ay = gp.axes[AXIS_IDX.ly] || 0;
        let stickDir = null;
        if      (ay < -STICK_DEAD) stickDir = 'up';
        else if (ay >  STICK_DEAD) stickDir = 'down';
        else if (ax < -STICK_DEAD) stickDir = 'left';
        else if (ax >  STICK_DEAD) stickDir = 'right';

        if (stickDir !== _gp.stickDir) {
            _gp.stickDir    = stickDir;
            _gp.stickHeld   = now;
            _gp.stickRepeat = now;
            if (stickDir) {
                if (!_state.active) _activate();
                else _fireStick(stickDir);
            }
        } else if (stickDir && _state.active) {
            if (now - _gp.stickHeld   > REPEAT_INITIAL &&
                now - _gp.stickRepeat > REPEAT_RATE) {
                _gp.stickRepeat = now;
                _fireStick(stickDir);
            }
        }

        // ── Raw-axis D-pad fallback ──────────────────────────────────────────
        // Some controllers (confirmed: Xbox Elite 2, `045e:0b00`) report the
        // D-pad at the kernel level as a hat switch (ABS_HAT0X/Y — a pair of
        // axes), not four digital buttons. The W3C Standard Gamepad mapping
        // requires libmanette to translate that into buttons[12-15]; when its
        // bundled mapping table has no entry for a given vendor:product, that
        // translation silently never happens and the D-pad produces nothing
        // in gp.buttons at all. Only run this when gp.mapping isn't
        // 'standard' — a standard-mapped pad already has a working D-pad via
        // buttons[12-15], and scanning its axes here risks false triggers.
        if (gp.mapping !== 'standard') _pollHatFallback(gp, now);
    }

    // Scans axes beyond the known stick indices (0-3) for a leaked hat
    // switch and fires D-pad handlers directly, mirroring the left-stick
    // block above (including its repeat timing) so behavior is consistent
    // whether the D-pad arrives as buttons, a stick-style axis pair, or this
    // fallback. Axis position isn't assumed (varies by device/driver): pairs
    // are checked from the *last* axes backward, since evdev reports the hat
    // switch (ABS_HAT0X/Y) as the highest-numbered axis bits, after sticks
    // and any trigger axes (e.g. Xbox-family: LX,LY,LT,RX,RY,RT,HATX,HATY) —
    // checking last-first means the real hat pair is found before an
    // at-rest trigger axis (which can also idle on an exact -1/0/1 value)
    // gets a chance to false-match.
    function _pollHatFallback(gp, now) {
        let hatDir = null;
        let start = gp.axes.length - 2;
        if (start % 2 !== 0) start -= 1; // keep pairs aligned to the (4,5),(6,7)... grid
        for (let i = start; i >= 4 && !hatDir; i -= 2) {
            const hx = gp.axes[i];
            const hy = gp.axes[i + 1];
            const hxWhole = Math.abs(hx - Math.round(hx)) < HAT_INT_TOLERANCE;
            const hyWhole = Math.abs(hy - Math.round(hy)) < HAT_INT_TOLERANCE;
            if (!hxWhole || !hyWhole) continue; // not hat-switch-shaped this frame
            if      (hy < -HAT_DEAD) hatDir = 'up';
            else if (hy >  HAT_DEAD) hatDir = 'down';
            else if (hx < -HAT_DEAD) hatDir = 'left';
            else if (hx >  HAT_DEAD) hatDir = 'right';
            else break; // centered whole-number pair — this is the hat, just idle; stop here
        }

        if (hatDir !== _gp.hatDir) {
            _gp.hatDir    = hatDir;
            _gp.hatHeld   = now;
            _gp.hatRepeat = now;
            if (hatDir) {
                if (!_state.active) _activate();
                else _fireStick(hatDir);
            }
        } else if (hatDir && _state.active) {
            if (now - _gp.hatHeld   > REPEAT_INITIAL &&
                now - _gp.hatRepeat > REPEAT_RATE) {
                _gp.hatRepeat = now;
                _fireStick(hatDir);
            }
        }
    }

    function _fireStick(dir) {
        switch (dir) {
            case 'up':    _handleUp();    break;
            case 'down':  _handleDown();  break;
            case 'left':  _handleLeft();  break;
            case 'right': _handleRight(); break;
        }
    }

    function _onGamepadConnected() {
        if (!_rafId) _rafId = requestAnimationFrame(_pollLoop);
    }
    if (!_DECK_SESSION) {
        // Adding a gamepadconnected listener is itself what starts WebKit's
        // gamepad monitor (and libmanette under it) -- so on a Deck session,
        // where WebKit must not touch the controller, we never add one and
        // read main.py's evdev-fed window._pdPad instead (see _pollLoop).
        window.addEventListener('gamepadconnected', _onGamepadConnected);
    }
    // The poll loop runs either way.
    _rafId = requestAnimationFrame(_pollLoop);

    // ── Pause polling when window loses focus (e.g. a game launched) ─────────
    window.addEventListener('blur', () => {
        if (_rafId) {
            cancelAnimationFrame(_rafId);
            _rafId = null;
        }
        _clearGamepadState();
    });
    window.addEventListener('focus', () => {
        if (!_rafId) _rafId = requestAnimationFrame(_pollLoop);
    });

    // ── Library re-focus hook ─────────────────────────────────────────────────
    // Called by library.html's observeCards after populating a card.
    // Checks if this card is the one the input manager has focused.
    window._inputMgr.onCardPopulated = function (card, appid) {
        if (_state.active && _state.focusedAppid === appid) {
            card.classList.add('gamepad-focus');
        }
    };

    // Move gamepad focus to a specific library card without calling scrollIntoView
    // (used by the dice picker, which handles its own scroll animation).
    window._inputMgr.focusLibraryCard = function (appid) {
        if (!_state.active || PAGE !== 'library') return;
        const items = _libraryNavItems();
        const idx = items.findIndex(el => !_isGroupHeader(el) && parseInt(el.dataset.appid) === appid);
        if (idx < 0) return;
        _state.zone         = 'content';
        _state.row          = idx;
        _state.focusedAppid = appid;
        _clearFocus();
        items[idx].classList.add('gamepad-focus');
    };

    // ── Modal zone cleanup ────────────────────────────────────────────────────
    // Registry of all watched modals — used to decide whether to pop the modal zone
    // when one closes. If any sibling is still open, the zone stays at 'modal'.
    const _watchedEls = [];
    function _anyWatchedOpen() {
        return _watchedEls.some(w => w());
    }

    function _onModalOpen() {
        if (!_state.active) return;
        if (_state.zone !== 'modal') {
            if (_state.zone === 'ctx-menu') {
                document.querySelectorAll('.ctx-sub-open').forEach(el => el.classList.remove('ctx-sub-open'));
                _popZone();
            }
            // Also pop dropdown zone so prevZone is content, not the now-closed hamburger
            if (_state.zone === 'dropdown') _popZone();
            _pushZone('modal');
            requestAnimationFrame(() => { if (_state.zone === 'modal') _syncFocus(); });
        }
    }

    function _onModalClose() {
        if (!_state.active) return;
        if (_state.zone === 'modal') {
            if (!_anyWatchedOpen()) {
                _popZone();
            }
            // Always resync — the just-closed element may have held focus,
            // and a parent modal (if still open) needs its own element focused.
            _syncFocus();
        }
    }

    // Exposed so playdate.js can forcibly re-enter modal zone after eyedropper completes.
    window._gpRefocusModal = function () {
        if (!_state.active) return;
        if (_state.zone !== 'modal') _pushZone('modal');
        _state.modalFocused = null;
        requestAnimationFrame(() => _syncFocus());
    };

    function _watchModal(id) {
        const el = document.getElementById(id);
        if (!el) return;
        const isVisible = () => el.style.display !== 'none' && el.style.display !== '';
        _watchedEls.push(isVisible);
        let _wasVisible = isVisible();
        new MutationObserver(() => {
            const nowVisible = isVisible();
            if (nowVisible === _wasVisible) return;
            _wasVisible = nowVisible;
            if (nowVisible) _onModalOpen(); else _onModalClose();
        }).observe(el, { attributes: true, attributeFilter: ['style'] });
    }

    // Variant for elements shown via CSS class (e.g. pd-dialog-overlay uses .visible)
    function _watchModalByClass(id) {
        const el = document.getElementById(id);
        if (!el) return;
        const isVisible = () => el.classList.contains('visible');
        _watchedEls.push(isVisible);
        let _wasVisible = isVisible();
        new MutationObserver(() => {
            const nowVisible = isVisible();
            if (nowVisible === _wasVisible) return;
            _wasVisible = nowVisible;
            if (nowVisible) _onModalOpen(); else _onModalClose();
        }).observe(el, { attributes: true, attributeFilter: ['class'] });
    }

    // ── DOM-ready observers (modal elements don't exist until DOMContentLoaded) ─
    document.addEventListener('DOMContentLoaded', () => {
        // Context menu zone cleanup
        const _ctxMenuEl = document.getElementById('ctx-menu');
        if (_ctxMenuEl) {
            const _ctxObserver = new MutationObserver(() => {
                if (!_ctxMenuEl.classList.contains('visible') && _state.active) {
                    document.querySelectorAll('.ctx-sub-open').forEach(el => el.classList.remove('ctx-sub-open'));
                    // Always restore to content zone when ctx-menu closes —
                    // even if zone was never pushed (B pressed before rAF fired)
                    if (_state.zone === 'ctx-menu') _popZone();
                    // else zone is already content/nav — just re-sync focus
                    _syncFocus();
                }
            });
            _ctxObserver.observe(_ctxMenuEl, { attributes: true, attributeFilter: ['class'] });
        }

        // pd-dialog-overlay (base.html confirm/alert — visibility via .visible class)
        _watchModalByClass('pd-dialog-overlay');

        // First-run config modal (modal_edit.html, needs_config) — present
        // already-visible via CSS (no JS open/close toggle), so register it
        // even though its inline style never changes after load.
        _watchModal('config-modal');

        // Install-update confirmation (base.html)
        _watchModal('update-confirm-overlay');

        // Post-update changelog popup (base.html)
        _watchModal('whats-new-modal');
        _watchModal('zest-modal');

        // Edit / filter modals (base.html — present on every page)
        _watchModal('editModal');
        _watchModal('filterModal');
        _watchModal('viewModal');

        // Library bulk modals — full zone push/pop so focus enters and returns correctly
        _watchModal('bulk-edit-modal');
        _watchModal('bulk-rescrape-modal');
        _watchModal('bulk-delete-modal');

        // Top-level hamburger modals
        _watchModal('settings-modal');
        _watchModal('tuning-modal');
        _watchModal('account-modal');
        _watchModal('appearance-modal');
        _watchModal('library-modal');
        _watchModal('dup-entries-modal');
        _watchModal('gamepad-modal');
        _watchModal('advanced-modal');
        _watchModal('emulators-modal');
        _watchModal('plugins-modal');
        _watchModal('community-modal');
        _watchModal('data-modal');
        _watchModal('blacklist-modal');
        _watchModal('add-game-modal');
        _watchModal('store-names-modal');
        _watchModal('tutorial-modal');

        // Sub-modals (also registered so _anyWatchedOpen works correctly for nesting)
        _watchModal('gamepad-remap-modal');
        _watchModal('gamepad-wizard-modal');
        _watchModal('gamepad-names-modal');
        _watchModal('gamepad-diag-modal');
        _watchModal('hltb-modal');
        _watchModal('theme-picker-modal');
        _watchModal('santa-modal');
        _watchModal('playnite-modal');
        _watchModal('art-source-modal');
        _watchModal('filter-io-modal');
        _watchModal('backup-modal');
        _watchModal('bg-modal');
        _watchModal('import-modal');
        _watchModal('pagywosg-modal');
        _watchModal('miam-modal');
        _watchModal('steam-junk-modal');
        _watchModal('theme-modal');
        _watchModal('send-log-modal');
        _watchModal('cardOutlinesModal');
        _watchModal('cardBadgesModal');

        // Color picker popover — dynamically inserted/removed from document.body
        const _cpPopVisible = () => !!document.getElementById('_color-picker-popover');
        _watchedEls.push(_cpPopVisible);
        let _cpPopWasVisible = false;
        new MutationObserver(() => {
            const nowVisible = _cpPopVisible();
            if (nowVisible !== _cpPopWasVisible) {
                _cpPopWasVisible = nowVisible;
                if (nowVisible) _onModalOpen(); else _onModalClose();
            }
        }).observe(document.body, { childList: true });

        // Home page edit mode panels
        _watchModal('shelf-edit-modal');
        _watchModal('dedup-panel');
        _watchModal('split-picker');
    });

})();
