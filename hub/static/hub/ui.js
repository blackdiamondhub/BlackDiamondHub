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
    // bar), the top bar, or any control that shows (a switch, a button, a field).
    // It stays in its spot at the bottom when that is clear, else it moves up to
    // the lowest place on the screen that is. With no such place it only clears
    // the panels. Placed again when the page scrolls or the screen changes size.
    var CONTROLS = 'a[href], button, input:not([type=hidden]), select, textarea, summary, label, '
        + '[role=button], [role=switch], [role=link], [role=checkbox], [role=tab], [role=menuitem], '
        + '[tabindex]:not([tabindex="-1"]), [contenteditable=""], [contenteditable="true"], [data-bdh-hold]';
    var GAP = 8;
    // What paints at the middle of its showing part is it (or inside it): a control
    // behind a sheet's scrim, or scrolled under the top bar, isn't in the way.
    function onTop(el, q, vw, vh) {
        var x = (Math.max(q.left, 0) + Math.min(q.right, vw)) / 2, y = (Math.max(q.top, 0) + Math.min(q.bottom, vh)) / 2;
        var hit = document.elementFromPoint(x, y);
        return !!hit && (el === hit || el.contains(hit));
    }
    function clear() {
        if (!box || !box.isConnected) return;
        box.style.bottom = '';
        if (!box.firstChild) return;
        var vw = window.innerWidth, vh = window.innerHeight, r = box.getBoundingClientRect();
        var panels = [], blocks = [];
        // Hidden while it looks, so the toast itself is never what is hit.
        box.style.visibility = 'hidden';
        try {
            document.querySelectorAll('[data-bdh-toast-clear], nav.navbar, ' + CONTROLS).forEach(function (el) {
                if (box.contains(el) || !el.getClientRects().length) return;
                var q = el.getBoundingClientRect();
                if (q.width < 1 || q.height < 1 || q.right <= r.left || q.left >= r.right || q.bottom <= 0 || q.top >= vh) return;
                if (el.hasAttribute('data-bdh-toast-clear')) panels.push(q);
                else if (el.matches('nav.navbar')) { if (getComputedStyle(el).position === 'fixed') blocks.push(q); }
                else if (onTop(el, q, vw, vh)) blocks.push(q);
            });
        } finally { box.style.visibility = ''; }
        var all = panels.concat(blocks), h = r.height, y = r.bottom;
        // The lowest free band at or above the toast's own spot: anything in the
        // way moves it to just above the highest of what's in the way, then look again.
        for (;;) {
            var hitTop = Infinity;
            all.forEach(function (q) {
                if (q.top < y + GAP && q.bottom > y - h - GAP) hitTop = Math.min(hitTop, q.top);
            });
            if (hitTop === Infinity) break;
            y = hitTop - GAP;
            if (y - h < GAP) { y = null; break; }
        }
        if (y === null) {
            // Nowhere is clear of every control: at least clear the open panels.
            var top = vh;
            panels.forEach(function (q) {
                if (q.bottom > r.top && q.top < r.bottom) top = Math.min(top, q.top);
            });
            if (top < vh) box.style.bottom = Math.max(8, vh - top + 12) + 'px';
        } else if (y < r.bottom - 0.5) {
            box.style.bottom = (vh - y) + 'px';
        }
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
        clear();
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
