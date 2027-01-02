/* The hub side of the iframe contract with container apps (see bdh_sdk's embed.js).
 *
 * Messages are only taken from the app's frame on the app's origin, and only
 * as {bdh: 1, type, ...}: title, resize, activity, navigate, toast, theme, open-overlay,
 * telemetry, alert, bdh.ticket.
 *
 * The hub tells the app, on the app's origin only:
 *   screensaver  {on}  the hub's screensaver came up (true) or went away (false)
 */
(function () {
    'use strict';
    var frame = document.getElementById('bdh-app-frame');
    if (!frame) return;
    var appOrigin = frame.dataset.appOrigin;
    var bare = frame.dataset.bare === '1';
    var navUrl = frame.dataset.navUrl;
    var target = bare ? window.top : window;
    // Same pattern as _theme.html: hex or rgb()/rgba() only, nothing that could
    // close the CSS rule.
    var THEME_COLOR = /^(#[0-9a-fA-F]{3,8}|rgba?\([0-9.,\s%]+\))$/;
    // Where an app may send the hub: home, app pages and its own settings page,
    // nothing else (no admin, other settings, logout...). Keep in step with
    // broker.views.NAV_NAMES.
    var NAV_NAMES = {landing_page: 0, 'broker:shell': 1, 'broker:shell_path': 2, hub_settings_app: 3,
        netroutes_settings: 4};
    // Names an app may only open for itself (args must be exactly [its id]).
    var OWN_ONLY = {hub_settings_app: 1};
    var ALERT_CMDS = {hold: 1, release: 1, hangup: 1};
    // The body each ticket kind sends to /_bdh/tickets/<kind> (broker.ticket_views).
    var TICKET_KINDS = {
        page: function (app, d, rid) {
            return {app_id: app, key: d.key, control: d.control, value: d.value, request_id: rid};
        },
        read: function (app) { return {app_id: app}; },
        action: function (app, d, rid) { return {app_id: app, op: d.op, args: d.args, request_id: rid}; },
    };
    var NAV_PATH = /^\/(apps\/(?!_)[\w-]+(\/(?!_(bare|raw)(\/|$))[^]*)?)?$/;

    var wrapper = frame.closest('.content-wrapper');
    if (wrapper) wrapper.classList.add('bdh-app-host');

    // The fixed title bar's height depends on what it holds (65px with 48px tap targets), so
    // start the frame at the bar's bottom, not base.html's fixed 62px margin.
    var nav = wrapper && !bare ? document.querySelector('nav.navbar') : null;

    function fit() {
        if (bare) return;
        if (nav && getComputedStyle(nav).position === 'fixed') {
            // Screen rects: the burn-in shift (display_tags.BURN_RULES) moves the bar and the wrapper
            // together, so it cancels out here (offsetTop would count the wrapper's half of it only).
            var gap = nav.getBoundingClientRect().bottom - (wrapper.getBoundingClientRect().top + window.scrollY);
            if (gap) wrapper.style.marginTop = (parseFloat(getComputedStyle(wrapper).marginTop) + gap) + 'px';
        }
        var top = frame.getBoundingClientRect().top + window.scrollY;
        frame.style.height = Math.max(200, window.innerHeight - top) + 'px';
    }
    fit();
    window.addEventListener('resize', fit);
    if (nav && window.ResizeObserver) new ResizeObserver(fit).observe(nav);

    // A same-origin hub URL for ``path``, or null. Resolved first so tricks the URL
    // parser strips (tabs, newlines, backslashes) can't point the hub elsewhere,
    // and dot segments (raw or encoded) and '//' are refused outright rather than
    // left for the parser to resolve.
    function hubUrl(path) {
        if (typeof path !== 'string' || path.charAt(0) !== '/' || /[\u0000-\u001f\\]/.test(path)) return null;
        var pathPart = path.split(/[?#]/)[0];
        if (pathPart.indexOf('//') >= 0 || /(^|\/)(\.|%2e){1,2}(\/|$)/i.test(pathPart)) return null;
        var u;
        try { u = new URL(path, target.location.href); } catch (err) { return null; }
        if (u.origin !== target.location.origin || !NAV_PATH.test(u.pathname)) return null;
        return u.pathname + u.search + u.hash;
    }

    // App toasts are drawn by the hub's shared toast (hub/static/hub/ui.js), one at a time.
    function toast(message, level) {
        if (window.bdh && typeof window.bdh.toast === 'function') {
            window.bdh.toast(String(message).slice(0, 300), level);
        }
    }

    var handlers = {
        title: function (d) {
            var t = document.getElementById('bdh-app-title');
            if (t && typeof d.title === 'string' && d.title) t.textContent = d.title.slice(0, 80);
        },
        resize: function () { /* the frame fills the page; the app scrolls itself */ },
        activity: function () {
            // The screensaver and idle timers listen for pointer activity on the document.
            document.dispatchEvent(new Event('pointermove'));
        },
        navigate: function (d) {
            if (typeof d.name === 'string') {
                if (!Object.prototype.hasOwnProperty.call(NAV_NAMES, d.name)) return;
                var args = Array.isArray(d.args) ? d.args.filter(function (a) {
                    return typeof a === 'string' || typeof a === 'number';
                }) : [];
                if (OWN_ONLY[d.name] && !(args.length === 1 && args[0] === frame.dataset.appId)) return;
                target.location.href = navUrl + '?name=' + encodeURIComponent(d.name) +
                    '&args=' + encodeURIComponent(JSON.stringify(args));
            } else {
                var url = hubUrl(d.path);
                if (url) target.location.href = url;
            }
        },
        toast: function (d) {
            if (typeof d.message === 'string' && d.message) toast(d.message, d.level);
        },
        theme: function (d) {
            // Paint the hub page behind the frame in the app's background, and
            // remember it so the next visit starts in it (see _theme.html).
            var c = d.background;
            if (bare) return;  // popup pages stay transparent over the overlay backdrop
            if (typeof c !== 'string' || !THEME_COLOR.test(c) || /^rgba\(.*,\s*0(\.0*)?\s*\)$/.test(c)) return;
            var s = document.getElementById('bdh-app-bg');
            if (!s) {
                s = document.createElement('style');
                s.id = 'bdh-app-bg';
                document.head.appendChild(s);
            }
            s.textContent = 'html,body,.content-wrapper,#bdh-app-frame{background:' + c + ' !important}';
            try { localStorage.setItem('bdh-app-bg:' + frame.dataset.appId, c); } catch (err) { /* storage blocked */ }
        },
        'open-overlay': function (d) {
            if (d.kind === 'feedback') {
                var modal = document.getElementById('feedback-modal');
                if (modal && window.bootstrap) window.bootstrap.Modal.getOrCreateInstance(modal).show();
            }
        },
        // App health numbers (e.g. video decoder stats); the display overlay sends the
        // latest with its 30 s telemetry sample.
        telemetry: function (d) {
            if (!d.data || typeof d.data !== 'object') return;
            window.bdhAppTelemetry = {app: frame.dataset.appId, at: Date.now(), data: d.data};
        },
        // The feedback app's inbox changed: re-read the unread badge from the hub
        // (the count itself comes from the app's state, not from the message).
        'feedback-changed': function () {
            if (frame.dataset.appId === 'feedback' && window.hubRefreshUnreadFeedback) window.hubRefreshUnreadFeedback();
        },
        // An alert pop-up (a bare page in the hub's alert overlay) holds the alert
        // open, releases it, or hangs up; the overlay (alerts.js) only hears its
        // own iframe, which is this page, so pass the command up.
        alert: function (d) {
            if (!bare || window.parent === window
                || !Object.prototype.hasOwnProperty.call(ALERT_CMDS, d.cmd)) return;
            window.parent.postMessage({bdhAlert: d.cmd}, window.location.origin);
        },
        // A ticket (seam S5; M8 plan §2.1): the hub mints it for this frame's app and the signed-in
        // session (broker.ticket_views); the answer goes to this frame only. kind "page" (one exact
        // command, the default), "read" (who is looking) or "action" (one admin action).
        'bdh.ticket': function (d) {
            if (typeof d.request_id !== 'string' || !d.request_id || d.request_id.length > 64) return;
            var kind = d.kind === undefined ? 'page' : d.kind;
            if (!Object.prototype.hasOwnProperty.call(TICKET_KINDS, kind)) return;
            var rid = d.request_id;
            var win = frame.contentWindow;
            function reply(body) {
                body.type = 'bdh.ticket.result';
                body.request_id = rid;
                if (win) win.postMessage(body, appOrigin);
            }
            var url = frame.dataset.ticketUrl;
            if (!url || !window.fetch || !/\/page$/.test(url)) { reply({ok: false, error: 'unavailable'}); return; }
            url = url.replace(/page$/, kind);
            // Not a hold's result (hubReply guard): the app's ticket request; the app reads the JSON error.
            fetch(url, {
                method: 'POST', credentials: 'same-origin', cache: 'no-store',
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': frame.dataset.csrf || ''},
                body: JSON.stringify(TICKET_KINDS[kind](frame.dataset.appId, d, rid)),
            }).then(function (r) {
                return r.json();
            }).then(function (j) {
                if (j && j.ok === true && typeof j.ticket === 'string') {
                    reply({ok: true, ticket: j.ticket, expires_in: j.expires_in});
                } else {
                    var out = {ok: false, error: (j && typeof j.error === 'string') ? j.error : 'unavailable'};
                    if (j && typeof j.retry_after === 'number') out.retry_after = j.retry_after;
                    reply(out);
                }
            }).catch(function () {
                reply({ok: false, error: 'unavailable'});
            });
        },
        // A screen confirmation for one exact command (seam S14): the hub prepares it for this frame's
        // app and the signed-in session (appliances.control.confirm), shows its own hold sheet in the
        // hub's words and, after a full hold, submits the command itself. The answer goes to this frame
        // only: {ok: true, command_id} or {ok: false, error: cancelled|refused|paused|..., message}.
        'bdh.confirm': function (d) {
            if (typeof d.request_id !== 'string' || !d.request_id || d.request_id.length > 64) return;
            var rid = d.request_id;
            var win = frame.contentWindow;
            function reply(body) {
                body.type = 'bdh.confirm.result';
                body.request_id = rid;
                if (win) win.postMessage(body, appOrigin);
            }
            var url = frame.dataset.confirmUrl;
            if (confirmOpen) { reply({ok: false, error: 'busy'}); return; }
            if (!url || !window.fetch || !confirmSheet || !(window.bdh && window.bdh.hold)) {
                reply({ok: false, error: 'unavailable'});
                return;
            }
            confirmOpen = true;
            fetch(url, {
                method: 'POST', credentials: 'same-origin', cache: 'no-store',
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': frame.dataset.csrf || ''},
                body: JSON.stringify({app_id: frame.dataset.appId, key: d.key, control: d.control,
                                      value: d.value, request_id: rid, via: d.via === 'voice' ? 'voice' : ''}),
            }).then(hubReply).then(function (res) {
                var j = res.d;
                if (res.signedOut) j = {ok: false, error: 'signed_out', message: hubReply.SIGN_IN};
                if (res.ok && j.sheet && typeof j.redeem === 'string') {
                    openConfirm(j, reply);
                    return;
                }
                confirmOpen = false;
                var out = {ok: false, error: (j && typeof j.error === 'string') ? j.error : 'unavailable'};
                if (j && typeof j.message === 'string') out.message = j.message;
                if (j && typeof j.retry_after === 'number') out.retry_after = j.retry_after;
                reply(out);
            }).catch(function () {
                confirmOpen = false;
                reply({ok: false, error: 'unavailable'});
            });
        },
    };

    // The S14 sheet (broker/_confirm_sheet.html): one at a time. Cancel, Escape or its time running
    // out closes it unsent; a full hold redeems it once.
    var confirmSheet = document.getElementById('bdh-confirm');
    var confirmOpen = false;

    function postJSON(url) {
        return fetch(url, {
            method: 'POST', credentials: 'same-origin', cache: 'no-store',
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': frame.dataset.csrf || ''}, body: '{}',
        }).then(hubReply);
    }

    function openConfirm(j, reply) {
        var sheet = confirmSheet;
        var hold = sheet.querySelector('.bdh-cf-hold');
        var cancelBtn = sheet.querySelector('.bdh-cf-cancel');
        var err = sheet.querySelector('.bdh-cf-err');
        var answered = false, timer = null;
        var eyebrow = sheet.querySelector('.bdh-cf-eyebrow'), line = sheet.querySelector('.bdh-cf-line');
        eyebrow.textContent = j.sheet.eyebrow || '';
        eyebrow.hidden = !j.sheet.eyebrow;
        sheet.querySelector('.bdh-cf-title').textContent = j.sheet.title || '';
        line.textContent = j.sheet.line || '';
        line.hidden = !j.sheet.line;  // only a known equivalent ("¼ cup"); the amount is on the button
        err.hidden = true;
        hold.setAttribute('data-hold-pending', j.sheet.pending || 'Sending…');
        window.bdh.hold.label(hold, j.sheet.hold || 'Confirm');
        window.bdh.hold.state(hold, 'idle');
        function answer(body) {
            if (answered) return;
            answered = true;
            reply(body);
        }
        function close(body) {
            if (timer) clearTimeout(timer);
            timer = null;
            window.bdh.hold.cancel(hold);
            window.bdh.hold(hold, null);
            cancelBtn.onclick = null;
            document.removeEventListener('keydown', onKey, true);
            sheet.hidden = true;
            confirmOpen = false;
            if (body) answer(body);
        }
        function cancel() {
            if (!answered && typeof j.cancel === 'string') postJSON(j.cancel).catch(function () {});
            close({ok: false, error: 'cancelled'});
        }
        function onKey(e) {
            if (e.key === 'Escape') { e.preventDefault(); cancel(); }
        }
        window.bdh.hold(hold, function () {
            return postJSON(j.redeem).then(function (reply_) {
                var res = reply_.d;
                if (reply_.ok && typeof res.command_id === 'string') {
                    answer({ok: true, command_id: res.command_id});
                    setTimeout(function () { close(null); }, 900);
                    return 'ok';
                }
                if (!res && !reply_.signedOut) {
                    // No answer the hub wrote: it may or may not have been sent. The app reads the result.
                    answer({ok: false, error: 'unavailable'});
                    return {state: 'maybe', reset: 0};
                }
                var msg = reply_.signedOut ? hubReply.SIGN_IN
                    : (typeof res.message === 'string') ? res.message : 'It wasn\u2019t sent.';
                answer({ok: false, error: 'refused', reason: (res && typeof res.reason === 'string') ? res.reason : '',
                        message: msg});
                err.querySelector('span').textContent = msg;
                err.hidden = false;
                cancelBtn.textContent = 'Close';
                return {state: 'err', reset: 0};
            }, function () {
                // No answer: it may or may not have been sent. The app reads the command's result.
                answer({ok: false, error: 'unavailable'});
                return {state: 'maybe', reset: 0};
            });
        });
        cancelBtn.textContent = 'Cancel';
        cancelBtn.onclick = function () { if (answered) close(null); else cancel(); };
        document.addEventListener('keydown', onKey, true);
        sheet.hidden = false;
        timer = setTimeout(cancel, Math.max(5, (typeof j.expires_in === 'number' ? j.expires_in : 60) - 2) * 1000);
        hold.focus();
    }

    // The screensaver (display/static/display/saver.js) came up or went away: tell the app.
    document.addEventListener('bdh:screensaver', function (e) {
        var win = frame.contentWindow;
        if (win && appOrigin) win.postMessage({bdh: 1, type: 'screensaver', on: !!(e.detail && e.detail.on)}, appOrigin);
    });

    window.addEventListener('message', function (e) {
        if (e.origin !== appOrigin || e.source !== frame.contentWindow) return;
        var d = e.data;
        if (!d || typeof d !== 'object' || d.bdh !== 1 || typeof d.type !== 'string') return;
        var fn = Object.prototype.hasOwnProperty.call(handlers, d.type) ? handlers[d.type] : null;
        if (fn) fn(d);
    });
})();
