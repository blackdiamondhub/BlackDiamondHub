/* Remote sign-in on a wall screen (wallscreens). Loaded on kiosk pages only.

   The hub sends this page's own socket a one-use grant (alerts.js ->
   BDHWallScreen.signin). The page hands it to the kiosk app, which posts it
   natively with the screen's credential and this WebView's session cookie;
   nothing here sees the credential, and the page can't say where it goes.
   The app accepts calls only from the top-level hub page, which it proves
   with a nonce it gives this page on each load (ready()).

   UI rule 20: a sign-in reloads the page only once the screen is idle; a
   sign-out reloads it at once (waiting only for an open pop-up). Afterwards
   a neutral toast says what happened, unless the screensaver was up (the
   reload happens behind it and it stays up) or the backlight was off. */
(function () {
    'use strict';
    if (window.top !== window) return;
    var kiosk = window.BDHDisplay;
    var GRANT = /^[A-Za-z0-9_-]{20,100}$/;
    var nonce = null;
    var queued = null;
    var enrolling = null;
    var reloading = false;

    function can(name) { return !!(kiosk && typeof kiosk[name] === 'function'); }

    // Just before reloading: keep the saver up behind it, or queue the toast for after.
    function beforeReload(text) {
        var saver = window.BDHSaver;
        if (saver && saver.isAsleep && saver.isAsleep()) return;
        if (saver && saver.isUp && saver.isUp()) {
            if (saver.keepThroughReload) saver.keepThroughReload();
            return;
        }
        if (text && window.BDHUi) BDHUi.toast(text, { afterReload: true });
    }

    function idle() {
        var clock = window.bdhClock;
        return !clock || !clock.canReload || clock.canReload();
    }

    function alertOpen() { return !!(window.BDHAlerts && BDHAlerts.isOpen && BDHAlerts.isOpen()); }

    function reloadWhenIdle(text) {
        if (reloading) return;
        reloading = true;
        (function wait() {
            if (!idle()) { setTimeout(wait, 5000); return; }
            beforeReload(text);
            location.reload();
        })();
    }

    function reloadSoon(text) {
        reloading = true;
        (function wait() {
            if (alertOpen()) { setTimeout(wait, 1000); return; }
            beforeReload(text);
            location.reload();
        })();
    }

    function redeem(grant) {
        if (!nonce || !can('redeemSignin')) { queued = grant; return; }
        queued = null;
        try { kiosk.redeemSignin(grant, nonce); } catch (e) { /* an older app: no remote sign-in */ }
    }

    var api = {
        // From the kiosk app, in the top frame, on each page load.
        ready: function (n) {
            if (typeof n !== 'string' || !/^[A-Za-z0-9_-]{16,64}$/.test(n) || nonce) return;
            nonce = n;
            if (queued) redeem(queued);
        },
        // From alerts.js: the hub's grant for this page.
        signin: function (grant) {
            if (typeof grant !== 'string' || !GRANT.test(grant)) return;
            redeem(grant);
            // A grant is good for 60 s; one that waited longer for the nonce is gone.
            setTimeout(function () { if (queued === grant) queued = null; }, 15000);
        },
        // From the kiosk app: the hub's answer to the redemption.
        result: function (r) {
            if (!r || r.ok !== true) return;
            // The app installed the new session cookie: say hello again with it.
            if (window.BDHAlerts && BDHAlerts.reconnect) BDHAlerts.reconnect();
            var who = typeof r.name === 'string' ? r.name : '';
            reloadWhenIdle(r.reason === 'stay' ? 'Signed in as ' + who + ' for the admin stay'
                : 'Signed in as ' + who + ' from Settings');
        },
        // From alerts.js: signed out from Settings, by the admin-stay rule or removed.
        signedOut: function (why) {
            if (reloading && why !== 'removed') return;
            reloadSoon('Signed out. This screen shows the guest view.');
        },
        // From the kiosk app: it checked in and the session cookie changed, so the socket must say hello again.
        checkedIn: function (changed) {
            if (changed && window.BDHAlerts && BDHAlerts.reconnect) BDHAlerts.reconnect();
        },
        // Settings -> Wall screens on this screen: set up remote sign-in. Resolves with the app's answer.
        canEnrol: function () { return can('enrollScreen'); },
        enrol: function (code, csrf) {
            return new Promise(function (resolve) {
                if (!nonce || !can('enrollScreen')) { resolve({ ok: false, error: 'unsupported' }); return; }
                enrolling = resolve;
                try { kiosk.enrollScreen(code, csrf, nonce); } catch (e) { enrolling = null; resolve({ ok: false, error: 'unsupported' }); }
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
