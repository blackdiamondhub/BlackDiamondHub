/* The hub's shared toast and confirm sheet (window.BDHUi, and the same calls
   app pages have: bdh.toast, bdh.confirm, bdh.alert, data-bdh-confirm). Hub
   pages use these instead of building their own; there's no native
   alert/confirm/prompt anywhere (hub/tests/test_no_native_dialogs.py).

   BDHUi.toast(text, {tone: 'info'|'success'|'warning'|'error', ms, action: {label, run, below}, persist})
     A short message above the bottom of the screen; a new one replaces the one
     showing. `persist` keeps it across one page reload (sessionStorage);
     `afterReload` only shows it after the reload the caller is about to do, for
     messages about why the page reloaded. ('amber' is the old name of 'warning'.)
     It sits above any showing [data-bdh-toast-clear] panel it would cover (a
     phone's bottom sheet); call BDHUi.clearToast() after such a panel opens,
     closes or changes size.
   BDHUi.sheet({title, body, buttons: [{label, value, kind: 'primary'|'danger'}],
                focus, dismiss}) -> {close(value), done: Promise<value>}
     A modal sheet that never blocks the page's scripts. `dismiss` (a value)
     lets Esc and a tap outside close it with that value; without it they do nothing.
     One sheet shows at a time: a second one (from here or bdh.confirm) waits until
     the first is answered; close() on a waiting one takes it out of the queue.

   bdh.toast(message, level)                      BDHUi.toast with tone = level
   bdh.confirm(message, {title, ok, cancel, danger}) -> Promise<bool>
   bdh.alert(message, {title, ok})                -> Promise<true>
   <button data-bdh-confirm="Remove this?" data-bdh-confirm-ok="Remove"
           data-bdh-confirm-danger="0">          asks, then repeats the click */
(function () {
    'use strict';
    var KEY = 'bdh-ui-toast';
    var TONES = { info: 1, success: 1, warning: 1, error: 1 };
    var ICONS = {
        success: '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
        warning: '<path d="M12 5v9.5"/><path d="M12 19v.01"/>',
        error: '<path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/>'
    };
    var box = null, current = null, seq = 0;
    // Sheets open now; a data-bdh-confirm click while one is up is swallowed.
    var openSheets = 0;

    function tone(name) {
        if (name === 'amber') return 'warning';
        return Object.prototype.hasOwnProperty.call(TONES, name) ? name : 'info';
    }

    function stack() {
        if (!box || !box.isConnected) {
            box = document.createElement('div');
            box.className = 'bdh-toasts';
            box.setAttribute('role', 'status');
            box.setAttribute('aria-live', 'polite');
            document.body.appendChild(box);
        }
        return box;
    }

    // A toast never covers what the user is working in: an open panel marked
    // data-bdh-toast-clear (the home tile menu, a confirm sheet, Settings' save
    // bar), the top bar, or any control that shows (a switch, a button, a field),
    // even where only part of it shows. It stays in its spot at the bottom when
    // that is clear, else it moves up to the lowest place on the screen that is.
    // With no such place (a crowded screen) it still never covers the panels, the
    // top bar or the focused control, and a tap on it dismisses it. Placed again
    // when the page scrolls, the screen changes size, or anything on the page
    // changes while it shows (a panel opening under it).
    var CONTROLS = 'a[href], button, input:not([type=hidden]), select, textarea, summary, label, '
        + '[role=button], [role=switch], [role=link], [role=checkbox], [role=tab], [role=menuitem], '
        + '[tabindex]:not([tabindex="-1"]), [contenteditable=""], [contenteditable="true"], [data-bdh-hold]';
    var GAP = 8;
    // The part of el that shows: its box cut by the screen and by every box
    // around it that clips (overflow other than visible).
    function shows(el, vw, vh) {
        var q = el.getBoundingClientRect();
        var v = { left: Math.max(q.left, 0), top: Math.max(q.top, 0), right: Math.min(q.right, vw), bottom: Math.min(q.bottom, vh) };
        for (var a = el.parentElement; a && a !== document.body && a !== document.documentElement; a = a.parentElement) {
            if (v.right - v.left < 1 || v.bottom - v.top < 1) return null;
            var s = getComputedStyle(a);
            if (s.position === 'fixed') break;  // nothing further out clips a fixed box's content
            if (s.overflowX === 'visible' && s.overflowY === 'visible') continue;
            var r = a.getBoundingClientRect();
            var l = r.left + a.clientLeft, t = r.top + a.clientTop;
            if (s.overflowX !== 'visible') { v.left = Math.max(v.left, l); v.right = Math.min(v.right, l + a.clientWidth); }
            if (s.overflowY !== 'visible') { v.top = Math.max(v.top, t); v.bottom = Math.min(v.bottom, t + a.clientHeight); }
        }
        return v.right - v.left >= 1 && v.bottom - v.top >= 1 ? v : null;
    }
    // Something of el paints in its showing part: tried across it (a 3x3 grid),
    // not only at the middle, so a control mostly behind a sheet's scrim or
    // scrolled under the top bar isn't in the way, and one partly cut off is.
    function onTop(el, v) {
        for (var i = 0; i < 3; i++) {
            for (var j = 0; j < 3; j++) {
                var x = v.left + (v.right - v.left) * (1 + 2 * i) / 6, y = v.top + (v.bottom - v.top) * (1 + 2 * j) / 6;
                var hit = document.elementFromPoint(x, y);
                if (hit && (el === hit || el.contains(hit))) return true;
            }
        }
        return false;
    }
    // The lowest bottom edge at or above `from` for a toast `h` high that clears
    // every box in `list` (each in the toast's columns), or null when none does.
    function band(list, from, h) {
        var y = from;
        for (;;) {
            var hitTop = Infinity;
            list.forEach(function (q) {
                if (q.top < y + GAP && q.bottom > y - h - GAP) hitTop = Math.min(hitTop, q.top);
            });
            if (hitTop === Infinity) return y;
            y = hitTop - GAP;
            if (y - h < GAP) return null;
        }
    }
    function clear() {
        if (!box || !box.isConnected) return;
        box.style.bottom = '';
        box.classList.remove('is-crowded');
        if (!box.firstChild) return;
        var vw = window.innerWidth, vh = window.innerHeight, r = box.getBoundingClientRect();
        var panels = [], blocks = [], keep = [];
        var focused = document.activeElement;
        if (focused === document.body || focused === document.documentElement || box.contains(focused)) focused = null;
        // Hidden while it looks, so the toast itself is never what is hit.
        box.style.visibility = 'hidden';
        try {
            document.querySelectorAll('[data-bdh-toast-clear], nav.navbar, ' + CONTROLS).forEach(function (el) {
                if (box.contains(el) || !el.getClientRects().length) return;
                var v = shows(el, vw, vh);
                if (!v || v.right <= r.left || v.left >= r.right) return;
                if (el.hasAttribute('data-bdh-toast-clear')) panels.push(v);
                else if (el.matches('nav.navbar')) { if (getComputedStyle(el).position === 'fixed') keep.push(v); }
                else if (onTop(el, v)) blocks.push(v);
            });
            if (focused) {
                var fv = shows(focused, vw, vh);
                if (fv && fv.right > r.left && fv.left < r.right) keep.push(fv);
            }
        } finally { box.style.visibility = ''; }
        var y = band(panels.concat(keep, blocks), r.bottom, r.height);
        if (y === null) {
            // A crowded screen: nowhere clears every control. Still never over the
            // panels (the save bar), the top bar or the focused control, the lowest
            // place that clears those; then a tap dismisses it.
            box.classList.add('is-crowded');
            y = band(panels.concat(keep), r.bottom, r.height);
            if (y === null) {
                var top = 0;
                keep.concat(panels).forEach(function (q) { if (q.top < vh / 3) top = Math.max(top, q.bottom); });
                y = Math.min(r.bottom, top + GAP + r.height);
            }
        }
        if (y < r.bottom - 0.5) box.style.bottom = (vh - y) + 'px';
    }
    var placing = false;
    function later() {
        if (placing || !box || !box.firstChild) return;
        placing = true;
        requestAnimationFrame(function () { placing = false; clear(); });
    }
    window.addEventListener('resize', clear);
    // Capture: an inner scroller's scroll moves its controls too.
    document.addEventListener('scroll', later, { capture: true, passive: true });
    // A panel that opens, or slides in, under a showing toast (Settings' save bar),
    // and focus moving to another control: placed again.
    document.addEventListener('transitionend', function (e) { if (!box || !box.contains(e.target)) later(); }, true);
    document.addEventListener('focusin', later, true);
    // (At most every 100 ms: a page that changes all the time, a clock, doesn't keep it busy.)
    var soon = null;
    var watch = typeof MutationObserver === 'function' ? new MutationObserver(function (list) {
        if (soon) return;
        for (var i = 0; i < list.length; i++) {
            if (!box || !box.contains(list[i].target)) { soon = setTimeout(function () { soon = null; later(); }, 100); return; }
        }
    }) : null;
    function watching(on) {
        if (!watch) return;
        watch.disconnect();
        if (on) watch.observe(document.body, { subtree: true, childList: true, attributes: true,
                                               attributeFilter: ['class', 'style', 'hidden', 'open', 'aria-hidden'] });
    }

    function toast(text, opts) {
        opts = opts || {};
        var ms = opts.ms || (opts.action ? 6000 : 4000);
        // A saved message carries an id, so closing a toast only ever clears its
        // own entry, never the one a newer toast (or an afterReload) saved since.
        var id = null;
        if (opts.afterReload || opts.persist) {
            id = Date.now() + '-' + (++seq);
            try {
                sessionStorage.setItem(KEY, JSON.stringify({ id: id, text: text, tone: opts.tone || '', ms: ms, at: Date.now() }));
            } catch (e) { /* private mode: lost with the reload, or shown now only */ }
        }
        // Only after the reload the caller is about to do.
        if (opts.afterReload) return null;
        var level = tone(opts.tone);
        var t = document.createElement('div');
        t.className = 'bdh-toast tone-' + level;
        if (ICONS[level]) {
            t.insertAdjacentHTML('afterbegin', '<svg class="bdh-toast-ico" viewBox="0 0 24 24" aria-hidden="true" ' +
                'focusable="false" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" ' +
                'stroke-linejoin="round">' + ICONS[level] + '</svg>');
        }
        var span = document.createElement('span');
        span.className = 'bdh-toast-text';
        span.textContent = text;
        t.appendChild(span);
        var timer = null, closed = false;
        function close(now) {
            if (closed) return;
            closed = true;
            clearTimeout(timer);
            if (current && current.el === t) current = null;
            if (opts.persist) {
                try {
                    var saved = JSON.parse(sessionStorage.getItem(KEY) || 'null');
                    if (saved && saved.id === id) sessionStorage.removeItem(KEY);
                } catch (e) { /* ignore */ }
            }
            if (!current) watching(false);
            if (now === true) { t.remove(); return; }
            t.classList.remove('is-in');
            setTimeout(function () { t.remove(); }, 220);
        }
        if (opts.action) {
            var b = document.createElement('button');
            b.type = 'button';
            b.className = 'bdh-toast-act';
            t.classList.add('has-act');  // the button's own side is narrower (ui.css)
            if (opts.action.below) t.classList.add('act-below');  // on a phone, under the text
            b.textContent = opts.action.label;
            b.addEventListener('click', function () { close(); opts.action.run(); });
            t.appendChild(b);
        }
        // One toast at a time: the newest message replaces the one showing, and
        // any still fading out goes now, so two are never on screen together.
        if (current) current.close(true);
        var holder = stack();
        while (holder.firstChild) holder.removeChild(holder.firstChild);
        holder.appendChild(t);
        // On a crowded screen (no free place; is-crowded) a tap on the toast dismisses it.
        t.addEventListener('click', function (e) {
            if (holder.classList.contains('is-crowded') && !(e.target.closest && e.target.closest('.bdh-toast-act'))) close();
        });
        clear();
        watching(true);
        requestAnimationFrame(function () { t.classList.add('is-in'); });
        timer = setTimeout(close, ms);
        current = { close: close, el: t };
        return current;
    }

    // One sheet at a time on the page, whoever asks (bdh.confirm, data-bdh-confirm,
    // BDHUi.sheet): a second request waits until the one showing is answered.
    var waiting = [], showing = null;
    function sheet(opts) {
        var req = { opts: opts, close: null };
        var h = { el: null };
        h.done = new Promise(function (r) { req.resolve = r; });
        h.close = function (value) {
            if (req.close) { req.close(value); return; }
            var i = waiting.indexOf(req);
            if (i >= 0) { waiting.splice(i, 1); req.resolve(value); }
        };
        req.h = h;
        waiting.push(req);
        next();
        return h;
    }
    function next() {
        if (showing || !waiting.length) return;
        showing = waiting.shift();
        show(showing);
    }

    // A sheet's button takes only a press or a key that began while the sheet was up:
    // not the rest of the press or key that opened it (Enter held on a button that asks,
    // its key repeats, a Space let go on the new sheet). Each press and key gets a number;
    // a sheet remembers the last number given out before it opened.
    var inputs = 0, pointerAt = 0, keysAt = {}, keysUp = {};
    document.addEventListener('pointerdown', function () { pointerAt = ++inputs; }, true);
    document.addEventListener('keydown', function (e) {
        if ((e.key === 'Enter' || e.key === ' ') && !e.repeat && !keysAt[e.key]) keysAt[e.key] = ++inputs;
    }, true);
    document.addEventListener('keyup', function (e) {
        // The click a key makes comes after its keyup: keep its number until then.
        if (keysAt[e.key]) {
            var k = e.key;
            keysUp[k] = keysAt[k];
            setTimeout(function () { delete keysUp[k]; }, 0);
        }
        delete keysAt[e.key];
    }, true);
    window.addEventListener('blur', function () { keysAt = {}; });
    function startedBefore(at, e) {
        if (e.detail > 0) return pointerAt <= at;  // a pointer's click
        var k;
        for (k in keysAt) if (keysAt[k] <= at) return true;
        for (k in keysUp) if (keysUp[k] <= at) return true;
        return false;
    }

    function show(req) {
        var opts = req.opts;
        var opened = inputs;
        var scrim = document.createElement('div');
        scrim.className = 'bdh-sheet-scrim';
        var s = document.createElement('div');
        s.className = 'bdh-sheet';
        s.setAttribute('data-bdh-toast-clear', '');
        s.setAttribute('role', 'alertdialog');
        s.setAttribute('aria-modal', 'true');
        var h = document.createElement('h2');
        h.id = 'bdh-sheet-' + Date.now();
        h.textContent = opts.title;
        s.setAttribute('aria-labelledby', h.id);
        s.appendChild(h);
        if (opts.body) {
            var p = document.createElement('p');
            p.textContent = opts.body;
            s.appendChild(p);
        }
        var row = document.createElement('div');
        row.className = 'bdh-sheet-btns';
        var closed = false;
        // Focus goes back where it was when the sheet closes, if that is still on the page.
        var before = document.activeElement;
        openSheets++;
        function close(value) {
            if (closed) return;
            closed = true;
            openSheets--;
            document.removeEventListener('keydown', onKey, true);
            document.removeEventListener('focusin', onFocus, true);
            scrim.remove();
            clear();
            if (before && before !== document.body && before.isConnected && typeof before.focus === 'function') {
                try { before.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
            }
            if (showing === req) showing = null;
            req.resolve(value);
            next();
        }
        req.close = close;
        var buttons = (opts.buttons || []).map(function (spec) {
            var b = document.createElement('button');
            b.type = 'button';
            b.className = 'bdh-sheet-btn' + (spec.kind ? ' is-' + spec.kind : '');
            b.textContent = spec.label;
            b.addEventListener('click', function (e) {
                if (startedBefore(opened, e)) return;
                close(spec.value);
            });
            row.appendChild(b);
            return b;
        });
        s.appendChild(row);
        scrim.appendChild(s);
        req.h.el = scrim;
        function onKey(e) {
            if (e.repeat && (e.key === 'Enter' || e.key === ' ')) {
                // A key held down: its repeats never press a button here.
                e.preventDefault();
                e.stopPropagation();
            } else if (e.key === 'Escape') {
                e.stopPropagation();
                e.preventDefault();
                if ('dismiss' in opts) close(opts.dismiss);
            } else if (e.key === 'Tab' && buttons.length) {
                // Tab and Shift+Tab go round the sheet's buttons, never out to the page.
                e.preventDefault();
                e.stopPropagation();
                var i = buttons.indexOf(document.activeElement);
                var next = i < 0 ? 0 : (i + (e.shiftKey ? buttons.length - 1 : 1)) % buttons.length;
                buttons[next].focus({ preventScroll: true });
            }
        }
        // Anything else that moves focus out (a script, a click on the page) brings it back.
        function onFocus(e) {
            if (!closed && buttons.length && !s.contains(e.target)) buttons[0].focus({ preventScroll: true });
        }
        document.addEventListener('keydown', onKey, true);
        document.addEventListener('focusin', onFocus, true);
        scrim.addEventListener('click', function (e) {
            if (e.target === scrim && 'dismiss' in opts) close(opts.dismiss);
        });
        document.body.appendChild(scrim);
        clear();
        var focus = buttons[opts.focus || 0];
        if (focus) focus.focus({ preventScroll: true });
    }

    // A toast that was meant to outlive the reload that followed it.
    function replay() {
        var raw = null;
        try { raw = sessionStorage.getItem(KEY); sessionStorage.removeItem(KEY); } catch (e) { return; }
        if (!raw) return;
        try {
            var t = JSON.parse(raw);
            if (Date.now() - t.at < 60000) toast(t.text, { tone: t.tone, ms: t.ms });
        } catch (e) { /* ignore a bad entry */ }
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', replay);
    else replay();

    // The app-page API (bdh_sdk embed.js) on hub pages, drawn with the hub's own toast and sheet.
    // One question at a time: a second call waits for the first to be answered (sheet()).
    function confirmSheet(message, opts) {
        opts = opts || {};
        var danger = !!opts.danger;
        var buttons = [];
        if (opts.cancel !== null) buttons.push({ label: opts.cancel || 'Cancel', value: false });
        buttons.push({ label: opts.ok || 'OK', value: true, kind: danger ? 'danger' : 'primary' });
        var s = sheet({
            title: opts.title || String(message),
            body: opts.title ? String(message) : '',
            buttons: buttons,
            // A removal starts on Cancel; anything else on OK.
            focus: danger || buttons.length === 1 ? 0 : buttons.length - 1,
            dismiss: opts.cancel === null ? true : false,
        });
        return s.done;
    }

    var bdh = window.bdh = window.bdh || {};
    bdh.toast = function (message, level) { return toast(String(message), { tone: level }); };
    bdh.confirm = confirmSheet;
    bdh.alert = function (message, opts) {
        opts = opts || {};
        return confirmSheet(message, { title: opts.title, ok: opts.ok || 'OK', cancel: null });
    };

    /* data-bdh-confirm on anything clickable: asks first, then repeats the click,
       so a submit button still sends its name and value. */
    document.addEventListener('click', function (e) {
        var el = e.target.closest && e.target.closest('[data-bdh-confirm]');
        if (!el) return;
        if (el._bdhConfirmed) return;  // the answered click, repeated below
        e.preventDefault();
        e.stopImmediatePropagation();
        // Already asking (a double tap, a key held down): one question, not a pile of them.
        if (openSheets || el._bdhAsking) return;
        el._bdhAsking = true;
        confirmSheet(el.getAttribute('data-bdh-confirm'), {
            ok: el.getAttribute('data-bdh-confirm-ok') || 'OK',
            danger: el.getAttribute('data-bdh-confirm-danger') !== '0',
        }).then(function (yes) {
            el._bdhAsking = false;
            // Gone or disabled while we asked: there's nothing left to do.
            if (!yes || !el.isConnected || el.disabled || (el.closest && el.closest('fieldset:disabled'))) return;
            // The pass lasts for this one synchronous click only, whatever happens to it.
            el._bdhConfirmed = true;
            try { el.click(); } finally { el._bdhConfirmed = false; }
        });
    }, true);

    // Settings' compact holds keep their idle width as their least, so a shorter result
    // ("Removing…") never shrinks the button under the finger; on a phone they fill
    // their row instead (ui.css). Measured again when the screen changes size.
    function holdWidths() {
        var phone = window.matchMedia && window.matchMedia('(max-width: 600px)').matches;
        document.querySelectorAll('.hst .bdh-hold[data-hold-variant="compact"]').forEach(function (b) {
            var st = b.getAttribute('data-hold');
            if (st && st !== 'idle') return;
            b.style.minWidth = '';
            if (!phone) b.style.minWidth = Math.ceil(b.getBoundingClientRect().width) + 'px';
        });
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', holdWidths);
    else holdWidths();
    window.addEventListener('load', holdWidths);
    window.addEventListener('resize', holdWidths);
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(holdWidths);

    window.BDHUi = { toast: toast, sheet: sheet, confirm: confirmSheet, clearToast: clear, holdWidths: holdWidths };
})();
