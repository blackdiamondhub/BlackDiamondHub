// The account and Machines cards on a connector's Settings page (#592, ux.md §3-4).
// Every tap posts to the card's own URL and swaps both cards for the hub's answer. Nothing here
// stores, logs or resubmits a code; it is never sent on its own (no auto-submit).
(function () {
    'use strict';
    var POLL_MS = 2000, POLL_FOR_MS = 60000;
    var KEEP_CODE = { bad_format: 1, error: 1, not_lan: 1, no_answer: 1 };

    function csrf() {
        var el = document.querySelector('input[name="csrfmiddlewaretoken"]');
        return el ? el.value : '';
    }
    // As bdh_sdk.appliances.normalize_code: whitespace, hyphens and en dashes are dropped (review A13).
    function digits(v) { return (v || '').replace(/[\s\-\u2013]/g, ''); }
    function six(v) { return /^[0-9]{6}$/.test(digits(v)); }
    function now() { return Date.now() / 1000; }

    function swap(id, html) {
        var old = document.getElementById(id);
        if (!old || !html) return null;
        var box = document.createElement('div');
        box.innerHTML = html.trim();
        var fresh = box.firstElementChild;
        old.replaceWith(fresh);
        return fresh;
    }
    function apply(data, keep, settled) {
        swap('account', data.html);
        swap('machines', data.machines);
        var input = document.getElementById('sq-code');
        if (input && keep && !input.readOnly) {
            input.value = keep;  // a kept code can be tapped again at once
            var sign = document.querySelector('#account [data-acct="mfa_verify"]');
            if (sign && !sign.hasAttribute('data-until')) sign.disabled = !six(keep);
        }
        tick();
        if (data.state === 'finishing' && !settled) poll(null, reveal);
    }
    // The reload note and button of a sign-in still finishing, once the polling window is over.
    function reveal() {
        document.querySelectorAll('#account [data-after-poll]').forEach(function (el) { el.hidden = false; });
    }
    function read(extra) {
        return fetch(location.pathname + '?account=1' + (extra || ''),
                     { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
            .then(function (r) { if (!r.ok) throw new Error(String(r.status)); return r.json(); });
    }

    function post(url, fields) {
        var body = new URLSearchParams(fields);
        return fetch(url, {
            method: 'POST', credentials: 'same-origin', body: body,
            headers: { 'X-CSRFToken': csrf(), 'Accept': 'application/json' },
        }).then(function (r) {
            if (!r.ok && r.status !== 403) throw new Error(String(r.status));
            return r.json();
        });
    }

    // While a sign-in finishes: read the card every 2 s for 60 s. A settled answer redraws at once; at the
    // end of the window ``expired(last)`` runs (review A9: the tapped button stays busy until one of them).
    var polling = null;
    function poll(last, expired) {
        if (polling) return;
        var started = Date.now(), every = window.bdhAccountPollMs || POLL_MS,
            window_ = window.bdhAccountPollForMs || POLL_FOR_MS;  // tests shorten both
        polling = setInterval(function () {
            if (Date.now() - started > window_) {
                clearInterval(polling); polling = null;
                if (expired) expired(last);
                return;
            }
            read().then(function (data) {
                if (!polling) return;
                if (data.state === 'finishing') { last = data; return; }
                clearInterval(polling); polling = null;
                apply(data);
            }).catch(function () {});
        }, every);
    }

    function busy(btn, label) {
        btn.disabled = true;
        btn.textContent = '';
        var i = document.createElement('i');
        i.className = 'fas fa-spinner fa-spin';
        i.setAttribute('aria-hidden', 'true');
        btn.appendChild(i);
        btn.appendChild(document.createTextNode(' ' + label));
    }

    function tap(btn) {
        var card = document.getElementById('account');
        var action = btn.getAttribute('data-acct');
        if (!card || !action || btn.disabled) return;
        var fields = { action: action, challenge: card.getAttribute('data-challenge') || '' };
        var input = document.getElementById('sq-code');
        var typed = '';
        if (action === 'mfa_verify') {
            typed = input ? input.value : '';
            if (!six(typed)) return;
            fields.code = digits(typed);
            input.readOnly = true;
        }
        card.querySelectorAll('[data-acct]').forEach(function (b) { b.disabled = true; });
        busy(btn, action === 'mfa_verify' ? 'Signing in\u2026' : action === 'mfa_send' ? 'Sending\u2026' : 'Saving\u2026');
        post(card.getAttribute('data-url'), fields).then(function (data) {
            if (data && data.state === 'finishing' && data.outcome !== 'stale') {
                // GE took the code: the tapped button stays busy while the hub finishes, then the card.
                poll(data, function (last) { apply(last, '', true); reveal(); });
                return;
            }
            apply(data, data && KEEP_CODE[data.outcome] ? typed : '');
        }).catch(function () {
            // The hub's answer was lost: the tap may have gone out, so never resend it. Redraw from a read
            // with GE-didn't-answer (review A5), keeping what was typed.
            read('&lost=' + encodeURIComponent(action))
                .then(function (data) { apply(data, typed); })
                .catch(function () { location.reload(); });
        });
        fields = null;
    }

    function toggle(input) {
        var card = document.getElementById('machines');
        if (!card) return;
        var on = input.checked;
        card.querySelectorAll('input[data-row]').forEach(function (x) { x.disabled = true; });
        post(card.getAttribute('data-url'), {
            row: input.getAttribute('data-row'), on: on ? '1' : '0',
            gen: input.getAttribute('data-gen') || '', stamp: input.getAttribute('data-stamp') || '',
        }).then(function (data) { apply(data); }).catch(function () {
            input.checked = !on;
            card.querySelectorAll('input[data-row]').forEach(function (x) { x.disabled = false; });
        });
    }

    function clockLeft(s) {
        s = Math.max(0, Math.ceil(s));
        return Math.floor(s / 60) + ':' + ('0' + (s % 60)).slice(-2);
    }
    // Buttons with data-until come back at that time without a reload; a countdown shows the time left.
    function tick() {
        document.querySelectorAll('#account [data-until]').forEach(function (b) {
            var left = parseFloat(b.getAttribute('data-until')) - now();
            if (left <= 0) {
                b.removeAttribute('data-until');
                b.textContent = b.getAttribute('data-ready') || b.textContent;
                var input = document.getElementById('sq-code');
                if (b.getAttribute('data-acct') === 'mfa_verify') {
                    if (input) input.readOnly = false;
                    b.disabled = !(input && six(input.value));
                } else {
                    b.disabled = false;
                }
            } else if (b.hasAttribute('data-count')) {
                b.textContent = b.getAttribute('data-count') + ' ' + clockLeft(left);
            }
        });
    }

    document.addEventListener('click', function (e) {
        var btn = e.target.closest('#account [data-acct]');
        if (btn) { e.preventDefault(); tap(btn); return; }
        if (e.target.closest('#account [data-acct-reload]')) { e.preventDefault(); location.reload(); }
    });
    document.addEventListener('input', function (e) {
        if (e.target.id !== 'sq-code') return;
        var sign = document.querySelector('#account [data-acct="mfa_verify"]');
        if (sign && !sign.hasAttribute('data-until')) sign.disabled = !six(e.target.value);
    });
    document.addEventListener('keydown', function (e) {
        if (e.target.id !== 'sq-code' || e.key !== 'Enter') return;
        // Enter signs in (the user's own tap); it never submits the page's settings form.
        e.preventDefault();
        var sign = document.querySelector('#account [data-acct="mfa_verify"]');
        if (sign && !sign.disabled) tap(sign);
    });
    document.addEventListener('change', function (e) {
        if (e.target.matches && e.target.matches('#machines input[data-row]')) { e.stopPropagation(); toggle(e.target); }
    }, true);
    document.addEventListener('DOMContentLoaded', function () {
        tick();
        setInterval(tick, 1000);
        var card = document.getElementById('account');
        if (card && card.getAttribute('data-state') === 'finishing') poll(null, reveal);
    });
})();
