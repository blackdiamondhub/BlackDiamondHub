/* The hub's shared toast and confirm sheet (window.BDHUi). Hub pages use these
   instead of building their own; there's no native alert/confirm anywhere.

   BDHUi.toast(text, {tone: 'amber', ms, action: {label, run}, persist})
     A short message above the bottom of the screen. `persist` keeps it across
     one page reload (sessionStorage); `afterReload` only shows it after the
     reload the caller is about to do, for messages about why the page reloaded.
   BDHUi.sheet({title, body, buttons: [{label, value, kind: 'primary'|'danger'}],
                focus, dismiss}) -> {close(value), done: Promise<value>}
     A modal sheet that never blocks the page's scripts. `dismiss` (a value)
     lets Esc and a tap outside close it with that value; without it they do nothing. */
(function () {
    'use strict';
    var KEY = 'bdh-ui-toast';
    var box = null;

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

    function toast(text, opts) {
        opts = opts || {};
        var ms = opts.ms || (opts.action ? 6000 : 4000);
        if (opts.afterReload) {
            // Only after the reload the caller is about to do.
            try {
                sessionStorage.setItem(KEY, JSON.stringify({ text: text, tone: opts.tone || '', ms: ms, at: Date.now() }));
            } catch (e) { /* lost with the reload */ }
            return null;
        }
        if (opts.persist) {
            try {
                sessionStorage.setItem(KEY, JSON.stringify({ text: text, tone: opts.tone || '', ms: ms, at: Date.now() }));
            } catch (e) { /* private mode: shown now only */ }
        }
        var t = document.createElement('div');
        t.className = 'bdh-toast' + (opts.tone ? ' tone-' + opts.tone : '');
        var span = document.createElement('span');
        span.className = 'bdh-toast-text';
        span.textContent = text;
        t.appendChild(span);
        var timer = null;
        function close() {
            clearTimeout(timer);
            if (opts.persist) { try { sessionStorage.removeItem(KEY); } catch (e) { /* ignore */ } }
            t.classList.remove('is-in');
            setTimeout(function () { t.remove(); }, 220);
        }
        if (opts.action) {
            var b = document.createElement('button');
            b.type = 'button';
            b.className = 'bdh-toast-act';
            b.textContent = opts.action.label;
            b.addEventListener('click', function () { close(); opts.action.run(); });
            t.appendChild(b);
        }
        stack().appendChild(t);
        requestAnimationFrame(function () { t.classList.add('is-in'); });
        timer = setTimeout(close, ms);
        return { close: close, el: t };
    }

    function sheet(opts) {
        var scrim = document.createElement('div');
        scrim.className = 'bdh-sheet-scrim';
        var s = document.createElement('div');
        s.className = 'bdh-sheet';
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
        var resolve, closed = false;
        var done = new Promise(function (r) { resolve = r; });
        function close(value) {
            if (closed) return;
            closed = true;
            document.removeEventListener('keydown', onKey, true);
            scrim.remove();
            resolve(value);
        }
        var buttons = (opts.buttons || []).map(function (spec) {
            var b = document.createElement('button');
            b.type = 'button';
            b.className = 'bdh-sheet-btn' + (spec.kind ? ' is-' + spec.kind : '');
            b.textContent = spec.label;
            b.addEventListener('click', function () { close(spec.value); });
            row.appendChild(b);
            return b;
        });
        s.appendChild(row);
        scrim.appendChild(s);
        function onKey(e) {
            if (e.key === 'Escape') {
                e.stopPropagation();
                e.preventDefault();
                if ('dismiss' in opts) close(opts.dismiss);
            }
        }
        document.addEventListener('keydown', onKey, true);
        scrim.addEventListener('click', function (e) {
            if (e.target === scrim && 'dismiss' in opts) close(opts.dismiss);
        });
        document.body.appendChild(scrim);
        var focus = buttons[opts.focus || 0];
        if (focus) focus.focus({ preventScroll: true });
        return { close: close, done: done, el: scrim };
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

    window.BDHUi = { toast: toast, sheet: sheet };
})();
