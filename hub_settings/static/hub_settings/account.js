// The account and Machines cards on a connector's Settings page (#592, ux.md §3-4).
// Every tap posts to the card's own URL and swaps both cards for the hub's answer. Nothing here
// stores, logs or resubmits a code; it is never sent on its own (no auto-submit).
(function () {
    'use strict';
    var POLL_MS = 2000, POLL_FOR_MS = 60000;
    var KEEP_CODE = { bad_format: 1, error: 1, not_lan: 1, no_answer: 1 };
    // States a card waits out by polling, never for ever (review r3 hub 2): ``starting`` is another screen's tap.
    var WAITING = { finishing: 1, starting: 1 };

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
    // A card whose challenge can't be tapped any more offers only Refresh (review R1).
    function locked() { var c = document.getElementById('account'); return !!(c && c.hasAttribute('data-locked')); }
    function apply(data, keep, settled) {
        swap('account', data.html);
        swap('machines', data.machines);
        var input = document.getElementById('sq-code');
        if (input && keep && !input.readOnly) {
            input.value = keep;  // a kept code can be tapped again at once
            var sign = document.querySelector('#account [data-acct="mfa_verify"]');
            if (sign && !sign.hasAttribute('data-until')) sign.disabled = locked() || !six(keep);
        }
        tick();
        if (WAITING[data.state] && !settled) poll(null, reveal, data.state);
    }
    // The reload note and button of a sign-in still finishing, once the polling window is over.
    // The spinner stops and the card reads as Code sent again, above them (ux review U1).
    function reveal() {
        document.querySelectorAll('#account [data-after-poll]').forEach(function (el) { el.hidden = false; });
        var row = document.querySelector('#account [data-after-head]');
        if (!row) return;
        var b = row.querySelector('.lbl b'), small = row.querySelector('.lbl small');
        if (b) b.textContent = row.getAttribute('data-after-head');
        if (small) small.textContent = row.getAttribute('data-after-text');
    }
    // A note under the status text (after the last visible note), as the hub draws it (ux review U2).
    function placeNote(card, tone, text) {
        var note = document.createElement('div');
        note.className = 'hst-note ' + tone + ' sq-res';
        note.setAttribute('role', 'status');
        note.innerHTML = '<i class="fas ' + (tone === 'bad' ? 'fa-circle-xmark' : 'fa-circle-info') + '" aria-hidden="true"></i>';
        var span = document.createElement('span');
        span.textContent = text;
        note.appendChild(span);
        var after = card.querySelector('.sq-state');
        card.querySelectorAll('.hst-note').forEach(function (n) { if (!n.hidden) after = n; });
        after.after(note);
        return note;
    }
    // The hub refused a tap before anything was sent (a CSRF failure: the session ended or the page is old;
    // review R3): the card comes back as it was, with a note under the status text.
    function refused(before, typed) {
        var card = swap('account', before);
        if (!card) return;
        var input = document.getElementById('sq-code');
        if (input && typed) { input.readOnly = false; input.value = typed; }
        var note = placeNote(card, 'bad', 'The hub refused that before anything was sent. Reload this page or sign in again.');
        var state = card.querySelector('.sq-state'), ctl = state && state.querySelector('.ctl');
        if (ctl) {  // notes sit above the buttons (ux review U2)
            var row = document.createElement('div');
            row.className = 'hst-row sq-code sq-btnrow';
            while (ctl.firstChild) row.appendChild(ctl.firstChild);
            ctl.remove();
            note.after(row);
        }
        var sign = card.querySelector('[data-acct="mfa_verify"]');
        if (sign && !sign.hasAttribute('data-until')) sign.disabled = locked() || !six(typed);
        tick();
    }
    // What the card says when it can't be redrawn from the hub: ``key`` in its data-lost lines.
    function line(card, key) {
        try { return JSON.parse(card.getAttribute('data-lost') || '{}')[key] || ''; } catch (e) { return ''; }
    }
    // The card can't offer a tap the hub would honour and the hub couldn't redraw it (reviews R1, R2): every
    // tap is disabled, what was typed stays, a note says why and Refresh reads the card again.
    function stranded(tone, text) {
        var card = document.getElementById('account');
        if (!card) return;
        card.setAttribute('data-locked', '');
        card.querySelectorAll('[data-acct]').forEach(function (b) {
            b.disabled = true;
            if (b.hasAttribute('data-until')) {
                b.removeAttribute('data-until');
                b.textContent = b.getAttribute('data-ready') || b.textContent;
            }
        });
        var input = document.getElementById('sq-code');
        if (input) input.readOnly = false;
        var own = card.querySelector('.sq-state .ctl [data-acct], .sq-btnrow [data-acct]');
        if (own) own.closest('.ctl, .sq-btnrow').remove();
        var note = text ? placeNote(card, tone, text) : card.querySelector('.sq-state');
        if (card.querySelector('[data-acct-refresh]')) return;
        var row = document.createElement('div');
        row.className = 'hst-row sq-code sq-btnrow';
        var r = document.createElement('button');
        r.type = 'button';
        r.className = 'hst-btn ghost';
        r.setAttribute('data-acct-refresh', '');
        r.textContent = 'Refresh';
        row.appendChild(r);
        note.after(row);
    }
    // A wait ended after the card's challenge ran out (review R1): read the card again rather than enable a
    // tap the hub would refuse as stale. If that read fails, offer Refresh.
    var renewing = false;
    function renew() {
        if (renewing) return;
        renewing = true;
        var input = document.getElementById('sq-code'), typed = input ? input.value : '';
        var card = document.getElementById('account'), used = card ? line(card, 'used') : '';
        read().then(function (data) {
            renewing = false;
            if (!data.state) { stranded('info', used); return; }
            apply(data, typed);
        }).catch(function () { renewing = false; stranded('info', used); });
    }
    function expired() {
        var card = document.getElementById('account');
        if (!card || !card.getAttribute('data-challenge') || locked()) return false;
        return !(parseFloat(card.getAttribute('data-expires')) > now());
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

    // While a sign-in finishes (or another screen starts one): read the card every 2 s for 60 s. A settled
    // answer redraws at once; at the end of the window ``expired(last)`` runs (review A9: the tapped button
    // stays busy until one of them). ``via``: this page's own tap, for the finishing copy.
    // One window and one tap for the whole wait (review r4 hub 1): moving between starting and finishing
    // redraws the card but keeps the deadline and ``via``; only a settled state ends the wait.
    var polling = null, waitUntil = 0, waitVia = '';
    function poll(last, expired, state, via) {
        if (polling) return;
        state = state || 'finishing';
        if (!waitUntil) {
            waitUntil = Date.now() + (window.bdhAccountPollForMs || POLL_FOR_MS);  // tests shorten both
            waitVia = via || '';
        } else if (via) {
            waitVia = via;
        }
        var every = window.bdhAccountPollMs || POLL_MS;
        function stop() { clearInterval(polling); polling = null; waitUntil = 0; waitVia = ''; }
        polling = setInterval(function () {
            if (Date.now() > waitUntil) {
                stop();
                if (expired) expired(last);
                return;
            }
            read(waitVia ? '&via=' + encodeURIComponent(waitVia) : '').then(function (data) {
                if (!polling) return;
                if (WAITING[data.state]) {
                    if (data.state !== state) {  // still waiting: redraw, same deadline
                        state = data.state;
                        swap('account', data.html);
                        swap('machines', data.machines);
                    }
                    last = data;
                    return;
                }
                stop();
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
        var before = card.outerHTML, text = line(card, action);
        // The tap may have gone out but the hub can't redraw the card from the app: it stays as it was with
        // the action's GE-didn't-answer line, the typed code kept and Refresh; nothing is resent (review R2).
        function hold() {
            var back = swap('account', before);
            var box = document.getElementById('sq-code');
            if (box) { box.readOnly = false; box.value = typed; }
            if (back) stranded('bad', text);
        }
        card.querySelectorAll('[data-acct]').forEach(function (b) { b.disabled = true; });
        busy(btn, action === 'mfa_verify' ? 'Signing in\u2026' : action === 'mfa_send' ? 'Sending\u2026' : 'Saving\u2026');
        post(card.getAttribute('data-url'), fields).then(function (data) {
            if (!data || !data.html) { refused(before, typed); return; }  // a JSON 403 from the CSRF check
            if (!data.state && data.outcome === 'no_answer') { hold(); return; }
            if (data && data.state === 'finishing' && data.outcome !== 'stale') {
                // GE took the code: the tapped button stays busy while the hub finishes, then the card.
                poll(data, function (last) { apply(last, '', true); reveal(); }, 'finishing', action);
                return;
            }
            apply(data, data && KEEP_CODE[data.outcome] ? typed : '');
        }).catch(function () {
            // The hub's answer was lost: the tap may have gone out, so never resend it. Redraw from a read
            // with GE-didn't-answer (review A5), keeping what was typed.
            read('&lost=' + encodeURIComponent(action))
                .then(function (data) { if (!data.state) hold(); else apply(data, typed); })
                .catch(hold);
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
        }).then(function (data) {
            if (!data || !data.machines) throw new Error('refused');  // a JSON 403: nothing changed
            apply(data);
        }).catch(function () {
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
                if (expired()) { b.disabled = true; renew(); return; }  // review R1
                b.removeAttribute('data-until');
                b.textContent = b.getAttribute('data-ready') || b.textContent;
                var input = document.getElementById('sq-code');
                if (b.getAttribute('data-acct') === 'mfa_verify') {
                    if (input) input.readOnly = false;
                    b.disabled = locked() || !(input && six(input.value));
                } else {
                    b.disabled = locked();
                }
            } else if (b.hasAttribute('data-count')) {
                b.textContent = b.getAttribute('data-count') + ' ' + clockLeft(left);
            }
        });
    }

    document.addEventListener('click', function (e) {
        var btn = e.target.closest('#account [data-acct]');
        if (btn) { e.preventDefault(); tap(btn); return; }
        if (e.target.closest('#account [data-acct-reload]')) { e.preventDefault(); location.reload(); return; }
        var fresh = e.target.closest('#account [data-acct-refresh]');
        if (fresh) {
            // A new account read brings a new challenge; what was typed stays (review R1).
            e.preventDefault();
            var input = document.getElementById('sq-code'), typed = input ? input.value : '';
            fresh.disabled = true;
            read().then(function (data) {
                if (!data.state) { fresh.disabled = false; return; }  // still can't read: keep the card and code
                apply(data, typed);
            }).catch(function () { fresh.disabled = false; });
        }
    });
    document.addEventListener('input', function (e) {
        if (e.target.id !== 'sq-code') return;
        var sign = document.querySelector('#account [data-acct="mfa_verify"]');
        if (sign && !sign.hasAttribute('data-until')) sign.disabled = locked() || !six(e.target.value);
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
        if (card && WAITING[card.getAttribute('data-state')]) poll(null, reveal, card.getAttribute('data-state'));
    });
})();
