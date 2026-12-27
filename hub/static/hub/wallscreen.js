/* Remote sign-in on a wall screen (wallscreens). Loaded on kiosk pages only.

   The hub sends this page's own socket a one-use grant (alerts.js ->
   BDHWallScreen.signin). The page hands it to the kiosk app, which posts it
   natively with the screen's credential and this WebView's session cookie;
   nothing here sees the credential, and the page can't say where it goes.

   The page talks to the app over a message port the app posts to the top
   frame when a hub page finishes loading (WebView.postWebMessage, targeted at
   the hub's origin, so an app's iframe never gets it). A port arriving any
   other way (from a frame: e.source is that frame) is ignored. A new page gets
   a new port; the app drops the old one.

   UI rule 20: a sign-in reloads the page only once the screen is idle; a
   sign-out reloads it at once (waiting only for an open pop-up) and wins over
   a sign-in reload still waiting. Afterwards a neutral toast says what
   happened. A sign-in reload behind the screensaver or a dark screen keeps the
   saver up and says nothing; a sign-out's notice waits until the saver is
   gone, so whoever next uses the screen sees why it's in the guest view. */
(function () {
    'use strict';
    if (window.top !== window) return;
    var GRANT = /^[A-Za-z0-9_-]{20,100}$/;
    var NOTICE = 'bdh-wall-notice';
    var NOTICE_MAX_MS = 12 * 3600 * 1000;
    var port = null;
    var hello = null;          // the app's first message: {enrolled}
    var waiters = [];          // whenReady callbacks
    var queued = null;
    var enrolling = null;
    // What the pending reload is for: null, 'in' (when idle) or 'out' (now).
    var reloading = null;

    // ---- The app's port ----------------------------------------------------------------

    window.addEventListener('message', function (e) {
        if (port || e.data !== 'bdh-wall:v1' || !e.ports || e.ports.length !== 1) return;
        // From the app: no source window. A frame posting the same thing is that frame.
        if (e.source !== null && e.source !== window) return;
        port = e.ports[0];
        port.onmessage = fromApp;
    });

    function send(msg) {
        if (!port) return false;
        try { port.postMessage(JSON.stringify(msg)); return true; } catch (err) { return false; }
    }

    function fromApp(e) {
        var m;
        try { m = JSON.parse(e.data); } catch (err) { return; }
        if (!m || typeof m !== 'object') return;
        if (m.t === 'hello') {
            hello = { enrolled: m.enrolled === true };
            if (queued) redeem(queued);
            var w = waiters; waiters = [];
            w.forEach(function (fn) { try { fn(); } catch (err) { /* ignore */ } });
        } else if (m.t === 'result') {
            api.result(m.r);
        } else if (m.t === 'enrolled') {
            api.enrolled(m.r);
        } else if (m.t === 'checkedIn') {
            api.checkedIn(true);
        } else if (m.t === 'speaker') {
            // The hub's speaker ticket for this page's session (speaker.js).
            if (window.BDHSpeaker) window.BDHSpeaker.ticket(m.ticket);
        }
    }

    // ---- Reloads and what they say -------------------------------------------------------

    function saver() { return window.BDHSaver || null; }
    function saverUp() { var s = saver(); return !!(s && s.isUp && s.isUp()); }
    function asleep() { var s = saver(); return !!(s && s.isAsleep && s.isAsleep()); }

    function leaveNotice(text, signedIn) {
        try {
            sessionStorage.setItem(NOTICE, JSON.stringify({ text: text, signedIn: signedIn, at: Date.now() }));
        } catch (err) { /* private mode: no notice */ }
    }

    // Just before a reload: what the next page says, and whether the saver stays up.
    function beforeReload(kind, text) {
        var s = saver(), hidden = asleep() || saverUp();
        if (hidden && s && s.keepThroughReload) s.keepThroughReload();
        if (kind === 'out') leaveNotice(text, false);          // shown once the saver is gone
        else if (!hidden) leaveNotice(text, true);
        else { try { sessionStorage.removeItem(NOTICE); } catch (err) { /* ignore */ } }
    }

    function idle() {
        var clock = window.bdhClock;
        return !clock || !clock.canReload || clock.canReload();
    }

    function alertOpen() { return !!(window.BDHAlerts && BDHAlerts.isOpen && BDHAlerts.isOpen()); }

    function reloadWhenIdle(text) {
        if (reloading) return;
        reloading = 'in';
        (function wait() {
            if (reloading !== 'in') return;      // a sign-out took over
            if (!idle()) { setTimeout(wait, 5000); return; }
            beforeReload('in', text);
            location.reload();
        })();
    }

    function reloadSoon(text) {
        if (reloading === 'out') return;
        reloading = 'out';
        (function wait() {
            if (alertOpen()) { setTimeout(wait, 1000); return; }
            beforeReload('out', text);
            location.reload();
        })();
    }

    // After a reload: say why, once the screen can be seen. A notice that no longer
    // matches the page (signed out again since a sign-in) is dropped.
    function showNotice() {
        var n = null;
        try { n = JSON.parse(sessionStorage.getItem(NOTICE) || 'null'); } catch (err) { n = null; }
        if (!n || typeof n.text !== 'string') return;
        var admin = !!document.querySelector('nav.is-admin');
        if (Date.now() - (n.at || 0) > NOTICE_MAX_MS || n.signedIn !== admin) {
            try { sessionStorage.removeItem(NOTICE); } catch (err) { /* ignore */ }
            return;
        }
        (function wait() {
            if (!window.BDHUi || saverUp() || asleep()) { setTimeout(wait, 1000); return; }
            try { sessionStorage.removeItem(NOTICE); } catch (err) { /* ignore */ }
            BDHUi.toast(n.text, { ms: n.signedIn ? 4000 : 8000 });
        })();
    }
    if (document.readyState === 'complete') showNotice(); else window.addEventListener('load', showNotice);

    // ---- Sign-in ---------------------------------------------------------------------------

    function redeem(grant) {
        if (!hello) { queued = grant; return; }
        queued = null;
        send({ t: 'redeem', grant: grant });
    }

    var api = {
        // From alerts.js: the hub's grant for this page.
        signin: function (grant) {
            if (typeof grant !== 'string' || !GRANT.test(grant) || reloading) return;
            redeem(grant);
            // The hub withdraws a grant after 15 s; one still waiting for the port is gone.
            setTimeout(function () { if (queued === grant) queued = null; }, 15000);
        },
        // From the app: the hub's answer to the redemption.
        result: function (r) {
            if (!r || r.ok !== true) return;
            // The app installed the new session cookie: say hello again with it.
            if (window.BDHAlerts && BDHAlerts.reconnect) BDHAlerts.reconnect();
            var who = typeof r.name === 'string' ? r.name : '';
            reloadWhenIdle(r.reason === 'stay' ? 'Signed in as ' + who + ' for the admin stay'
                : 'Signed in as ' + who + ' from Settings');
        },
        // From alerts.js: signed out from Settings, by the admin-stay rule or removed.
        // It wins over a sign-in reload still waiting for the screen to be idle.
        signedOut: function (why) {
            queued = null;
            reloadSoon('Signed out. This screen shows the guest view.');
        },
        // From the app: it checked in and the session cookie changed, so the socket must say hello again.
        checkedIn: function (changed) {
            if (changed && window.BDHAlerts && BDHAlerts.reconnect) BDHAlerts.reconnect();
        },
        // Settings -> Wall screens on this screen. whenReady runs fn once the app has said hello
        // (never, on an app without remote sign-in).
        whenReady: function (fn) { if (hello) fn(); else waiters.push(fn); },
        canEnrol: function () { return !!hello; },
        // Set up remote sign-in. Resolves with the app's answer, or {ok:false, error:'timeout'}.
        enrol: function (code, csrf) {
            return new Promise(function (resolve) {
                if (!hello || enrolling) { resolve({ ok: false, error: 'unsupported' }); return; }
                enrolling = resolve;
                if (!send({ t: 'enrol', code: code, csrf: csrf })) { enrolling = null; resolve({ ok: false, error: 'unsupported' }); return; }
                setTimeout(function () { if (enrolling === resolve) { enrolling = null; resolve({ ok: false, error: 'timeout' }); } }, 20000);
            });
        },
        enrolled: function (r) {
            var done = enrolling;
            enrolling = null;
            if (done) done(r && typeof r === 'object' ? r : { ok: false, error: 'bad' });
        },
    };
    window.BDHWallScreen = api;
})();
