/* Pop-up alerts pushed by apps through bdh_sdk.alerts (see hub/alerts.py).
 * One alert at a time: the newest replaces the current one, and a repeat of the
 * same key just restarts its countdown (unless "Keep open" was tapped). A new
 * alert plays its sound (chimes.js), then reads out `speak`, unless it's the
 * night window; a repeat with `resound` plays them again. A "dismiss" message
 * closes the alert wherever it is showing. Only the hub's own display listens.
 * The alert's own iframe can post {bdhAlert: 'hold'} (e.g. while the doorbell
 * mic is open) to pause the countdown, 'release' to resume with a short grace
 * period, and 'hangup' to close the alert.
 *
 * The socket also names the screen (hub/screens.py): the page says hello with
 * the id it had for this tab and keeps the one it gets back, handing it to the
 * kiosk app (BDHDisplay.screenId) for the voice assistant. The assistant's
 * pages come only to this connection, as single-use tickets: "show" pops the
 * page up like an alert, "open" goes to it (hub/assist.py). While the kiosk
 * says a conversation is on, the screensaver stays off.
 *
 * On a kiosk the socket also carries announcements for this screen (speaker.js,
 * hub/screen_speakers.py): it hands BDHSpeaker its send function on every open
 * and passes it speak and speak_cancel.
 *
 * Who may see a pop-up is checked again after it shows (hub/alerts.py, #469):
 * the page sends {type: 'sync', ids} every 20 s, when it (re)connects and when
 * it comes back to the foreground, and closes any id the reply ('clear') names.
 * Only a reply to a sync (reply: true) counts as one; a clear the hub pushes by
 * itself closes what it names but doesn't move the deadline. Without a reply,
 * a restricted pop-up (guest_ok false) closes 60 s after the later of the last
 * reply and its own delivery, and any pop-up at 90 s: a timer set for exactly
 * then (re-set on each show, reply and return to the foreground), with a 1 s
 * check as a backstop. These closes are silent and nothing re-opens by itself.
 *
 * A pop-up from another app never replaces one that is held (a live doorbell
 * call) or kept open (#606). It waits in a queue for this screen, newest per
 * app and key, and is dropped when it is dismissed, cleared, signed out or its
 * ttl runs out (an assistant page also when its ticket can no longer load or
 * its conversation ends). The queue drains, oldest first and one at a time,
 * when the open pop-up closes for any reason, or when it is released and not
 * kept. Before a queued pop-up paints, the page asks the hub about that exact
 * id ({type: 'sync', ids: [id], seq}) on the same socket and paints only if
 * the numbered reply leaves it standing and nothing protected opened meanwhile.
 * A queued pop-up shows for what is left of its ttl, silently: the queue never
 * replays sound or speech.
 *
 * A pop-up that really shows (not a repeat, not queued) wakes the screen: the
 * saver steps aside and, on a UniFi Connect screen slept for the night, the
 * backlight comes back on (BDHSaver.light), unless the alert says wake: false. */
(function () {
    'use strict';
    const isDisplay = () => window.innerWidth >= 1280;
    let ws = null, backoff = 1000, retry = null, resizeTimer = null;
    const KEEP_MAX_S = 600, RELEASE_GRACE_S = 30;
    let root = null, current = null, closeTimer = null, closesAt = 0, kept = false, held = false, stopVoice = null;
    let talking = false;
    const SCREEN_KEY = 'bdh.screen', TICKET = /^[A-Za-z0-9_-]{16,64}$/;
    const SYNC_MS = 20000, RESTRICTED_MS = 60000, ALL_MS = 90000;
    let lastSync = Date.now(), deadlineTimer = null;
    // The queue (see the header): entries {k, msg, id, expiresAt, loadBy}; pending is the one check in flight.
    const QUEUE_MAX = 15, CHECK_MS = 10000, TICKET_MARGIN_MS = 2000;
    let queue = [], pending = null, seqN = 0;

    function el(tag, cls) {
        const e = document.createElement(tag);
        if (cls) e.className = cls;
        return e;
    }

    function build() {
        root = el('div', 'hub-alert');
        root.setAttribute('role', 'dialog');
        root.setAttribute('aria-modal', 'true');
        root.innerHTML =
            '<div class="hub-alert-card">' +
            '<div class="hub-alert-head"><div class="hub-alert-text">' +
            '<div class="hub-alert-title"></div><div class="hub-alert-body"></div></div>' +
            '<button type="button" class="hub-alert-keep" aria-pressed="false">' +
            '<i class="fas fa-thumbtack"></i><span>Keep open</span></button>' +
            '<button type="button" class="hub-alert-close" aria-label="Close">' +
            '<i class="fas fa-times"></i></button></div>' +
            '<div class="hub-alert-frame"></div>' +
            '<div class="hub-alert-textonly"><i class="hub-alert-glyph fas" aria-hidden="true"></i>' +
            '<div class="hub-alert-message"></div>' +
            '<button type="button" class="hub-alert-dismiss">Dismiss</button></div>' +
            '<div class="hub-alert-bar"><span></span></div></div>';
        root.addEventListener('click', e => {
            if (e.target.closest('.hub-alert-keep')) keepOpen();
            else if (e.target === root || e.target.closest('.hub-alert-close')
                || e.target.closest('.hub-alert-dismiss')) close();
        });
        document.body.appendChild(root);
    }

    function setKept(on) {
        kept = on;
        root.classList.toggle('kept', on);
        const btn = root.querySelector('.hub-alert-keep');
        btn.setAttribute('aria-pressed', String(on));
        btn.querySelector('span').textContent = on ? 'Kept open' : 'Keep open';
    }

    /* Stop the countdown; the alert stays until closed, up to a safety cap so a
     * forgotten live feed doesn't stream (and hold off the screensaver) forever. */
    function keepOpen() {
        if (!current || kept || textOnly(current)) return;
        setKept(true);
        clearTimeout(closeTimer);
        closeTimer = setTimeout(close, KEEP_MAX_S * 1000);
    }

    /* While held the alert behaves as kept open (with the same safety cap); on
     * release a not-kept alert gets a fresh short countdown. */
    function hold(on) {
        if (!current || held === on || textOnly(current)) return;
        held = on;
        root.classList.toggle('held', on);
        if (kept) return;
        clearTimeout(closeTimer);
        closeTimer = null;
        if (on) closeTimer = setTimeout(close, KEEP_MAX_S * 1000);
        else { startTimer(RELEASE_GRACE_S, false); drain(); }
    }

    function startTimer(ttl, repeat) {
        const ends = Date.now() + ttl * 1000;
        // A repeat that ends when the running countdown does (e.g. a timer's
        // second chime) keeps the bar going instead of refilling it.
        if (repeat && closeTimer && Math.abs(ends - closesAt) < 1500) return;
        closesAt = ends;
        clearTimeout(closeTimer);
        closeTimer = setTimeout(close, ttl * 1000);
        const bar = root.querySelector('.hub-alert-bar span');
        bar.style.transition = 'none';
        bar.style.transform = 'scaleX(1)';
        void bar.offsetWidth;
        bar.style.transition = 'transform ' + ttl + 's linear';
        bar.style.transform = 'scaleX(0)';
    }

    /* A text-only alert (bdh_sdk.alerts.Alert.message): no app page, so the hub
     * draws it. Every field from the payload goes in with textContent, and the
     * tone only picks from these fixed maps. */
    const TONE_CLASS = {'': '', warn: 'tone-warn'};
    const TONE_GLYPH = {'': 'fa-bell', warn: 'fa-triangle-exclamation'};
    const MAX_MESSAGE = 400;

    function textOnly(msg) {
        return !!msg && (msg.embed_url === undefined || msg.embed_url === null || msg.embed_url === '')
            && typeof msg.message === 'string' && msg.message.length > 0 && Array.from(msg.message).length <= MAX_MESSAGE;
    }

    function toneOf(msg) {
        return typeof msg.tone === 'string' && Object.prototype.hasOwnProperty.call(TONE_CLASS, msg.tone)
            ? msg.tone : '';
    }

    function drawText(alert) {
        // Leaving an embedded alert: drop its iframe so a live feed stops.
        root.querySelector('.hub-alert-frame').textContent = '';
        const tone = toneOf(alert);
        Object.keys(TONE_CLASS).forEach(t => { if (TONE_CLASS[t]) root.classList.remove(TONE_CLASS[t]); });
        if (TONE_CLASS[tone]) root.classList.add(TONE_CLASS[tone]);
        root.querySelector('.hub-alert-glyph').className = 'hub-alert-glyph fas ' + TONE_GLYPH[tone];
        root.querySelector('.hub-alert-message').textContent = alert.message;
    }

    function hush() {
        if (stopVoice) stopVoice();
        stopVoice = null;
    }

    function sound(alert) {
        const chimes = window.BDHChimes;
        if (!chimes) return;
        hush();
        if (alert.speak && chimes.say) stopVoice = chimes.say(alert.speak, alert.sound);
        else chimes.play(alert.sound);
    }

    function show(alert) {
        if (!root) build();
        // Before anything paints: home screen editing saves and steps aside.
        document.dispatchEvent(new CustomEvent('bdh:alert-show', {detail: {key: alert.key}}));
        const text = textOnly(alert);
        const same = current && current.key === alert.key && current.embed_url === alert.embed_url
            && textOnly(current) === text;
        const saver = window.BDHSaver;
        if (saver) {
            if (alert.wake !== false) {
                if (saver.wake) saver.wake();
                // A new pop-up turns a Connect screen's backlight back on (a no-op unless it was slept).
                if (!same && saver.light) saver.light();
            }
            if (saver.pause) saver.pause();
        }
        // Showing now: a queued copy of the same pop-up is stale.
        unqueue(e => e.k === qkey(alert));
        current = alert;
        // Delivered just now, so the hub checked its audience just now.
        current.checked = Date.now();
        // A new alert chimes; repeats (another ring) stay quiet unless they ask to
        // resound, and the night window is always quiet.
        if ((!same || alert.resound) && !alert.quiet && !(saver && saver.isNight && saver.isNight())) sound(alert);
        root.classList.toggle('text-only', text);
        if (text) drawText(alert);
        if (!same && !text) {
            const frame = root.querySelector('.hub-alert-frame');
            frame.textContent = '';
            const iframe = el('iframe');
            iframe.setAttribute('allow', 'autoplay; fullscreen');
            iframe.setAttribute('title', alert.title || 'Alert');
            iframe.src = alert.embed_url;
            frame.appendChild(iframe);
        }
        root.querySelector('.hub-alert-title').textContent = alert.title || '';
        const body = root.querySelector('.hub-alert-body');
        body.textContent = alert.body || '';
        body.hidden = !alert.body;
        root.classList.add('on');
        if (!same) { setKept(false); held = false; root.classList.remove('held'); }
        // A repeat of a kept or held alert (e.g. another ring) leaves it open.
        if (!kept && !held) startTimer(Math.max(1, Math.min(600, alert.ttl || 60)), same);
        armDeadline();
    }

    function shut() {
        if (!root || !current) return;
        clearTimeout(closeTimer);
        closeTimer = null;
        clearTimeout(deadlineTimer);
        deadlineTimer = null;
        hush();
        current = null;
        setKept(false);
        held = false;
        root.classList.remove('on', 'held');
        // Drop the iframe so live video stops streaming.
        root.querySelector('.hub-alert-frame').textContent = '';
        const saver = window.BDHSaver;
        if (saver && saver.resume && !talking) saver.resume();
        document.dispatchEvent(new CustomEvent('bdh:alert-close'));
    }

    /* Close the open pop-up for any reason, then show what waited behind it. */
    function close() {
        if (!root || !current) return;
        shut();
        drain();
    }

    /* ---------- the queue (see the header) ---------- */
    const protectedNow = () => !!current && (kept || held);
    const qkey = a => String(a.app || '') + '\n' + String(a.key || '');
    const ttlOf = a => Math.max(1, Math.min(600, a.ttl || 60));
    const alive = (e, now) => e.expiresAt - now >= 1000 && (!e.loadBy || now < e.loadBy);

    function unqueue(drop) { queue = queue.filter(e => !drop(e)); }
    function prune() { const now = Date.now(); unqueue(e => !alive(e, now)); }

    /* A new arrival: shown, unless a held or kept pop-up from another app is open. */
    function deliver(alert, loadS) {
        if (!(protectedNow() && alert.app !== current.app)) { show(alert); return; }
        const now = Date.now();
        const entry = {k: qkey(alert), msg: alert, id: typeof alert.id === 'string' ? alert.id : null,
                       expiresAt: now + ttlOf(alert) * 1000, loadBy: loadS ? now + loadS * 1000 - TICKET_MARGIN_MS : 0};
        // The newest per app and key, in the place the first one took.
        const at = queue.findIndex(e => e.k === entry.k);
        if (at >= 0) queue[at] = entry; else queue.push(entry);
        while (queue.length > QUEUE_MAX) queue.shift();
    }

    /* Show a queued pop-up for what's left of its ttl, silently. */
    function paint(e) {
        show(Object.assign({}, e.msg, {ttl: Math.ceil((e.expiresAt - Date.now()) / 1000), quiet: true,
                                       resound: false}));
    }

    /* Next in the queue, once nothing protected is open: checked with the hub first (its id, on this socket). */
    function drain() {
        prune();
        if (pending || !queue.length || protectedNow()) return;
        const head = queue[0];
        if (!head.id) { queue.shift(); paint(head); return; }  // BDHAlerts.show(): nothing to ask
        if (!ws || ws.readyState !== 1) return;  // the socket's open drains again
        seqN = seqN % 2000000000 + 1;
        pending = {seq: seqN, k: head.k, id: head.id, sock: ws, base: current, at: Date.now()};
        try { ws.send(JSON.stringify({type: 'sync', ids: [head.id], seq: seqN})); } catch (err) { pending = null; }
    }

    /* The hub answered the check: paint only that same entry, still standing, with nothing new in the way. */
    function settle(p, ids) {
        prune();
        const free = () => !protectedNow() && (!current || current === p.base);
        const at = queue.findIndex(e => e.k === p.k);
        const e = at >= 0 ? queue[at] : null;
        if (e && e.id === p.id && ids.indexOf(p.id) < 0 && free()) {
            queue.splice(at, 1);
            paint(e);
        } else if (free()) drain();
    }

    /* A check that can't be answered any more (its socket went, or no reply): ask again. */
    function abandon() {
        const p = pending;
        pending = null;
        if (p && !protectedNow() && (!current || current === p.base)) drain();
    }

    function tickQueue() {
        prune();
        if (pending && (pending.sock !== ws || Date.now() - pending.at > CHECK_MS)) abandon();
        else if (!pending && !current && queue.length) drain();
    }

    function dismissed(msg) {
        unqueue(e => e.msg.app === msg.app && e.msg.key === msg.key);
        if (current && current.app === msg.app && current.key === msg.key) close();
    }

    /* A conversation at this screen: keep it awake until it ends. */
    function conversation(on) {
        if (talking === on) return;
        talking = on;
        const saver = window.BDHSaver;
        if (!saver) return;
        if (on) {
            if (saver.wake) saver.wake();
            if (saver.pause) saver.pause();
        } else if (!current && saver.resume) saver.resume();
    }

    function storedScreen() {
        try { return sessionStorage.getItem(SCREEN_KEY); } catch (err) { return null; }
    }

    function named(id) {
        if (typeof id !== 'string' || !/^[A-Za-z0-9_:.-]{1,200}$/.test(id)) return;
        try { sessionStorage.setItem(SCREEN_KEY, id); } catch (err) { /* private mode */ }
        const kiosk = window.BDHDisplay;
        if (kiosk && typeof kiosk.screenId === 'function') {
            try { kiosk.screenId(id); } catch (err) { /* older kiosk */ }
        }
    }

    function assist(msg) {
        if (typeof msg.ticket !== 'string' || !TICKET.test(msg.ticket)) return;
        const url = '/hub/api/assist/' + msg.ticket + '/';
        if (msg.action === 'open') {
            location.assign(url + '?nav=1');
        } else if (msg.action === 'show') {
            // Its ticket is single use and short-lived: a queued page that can't load any more is dropped.
            const loadS = typeof msg.ticket_s === 'number' && msg.ticket_s > 0 ? Math.min(msg.ticket_s, 600) : 30;
            deliver({app: 'hub', key: 'assist:' + String(msg.sid || ''), title: String(msg.title || ''),
                     embed_url: url, ttl: msg.ttl || 120, quiet: true,
                     id: typeof msg.id === 'string' ? msg.id : undefined, guest_ok: msg.guest_ok === true}, loadS);
        }
    }

    /* The conversation is over: its pages can't load any more, so none of them waits in the queue. */
    function assistEnd(msg) {
        const k = qkey({app: 'hub', key: 'assist:' + String(msg.sid || '')});
        unqueue(e => e.k === k);
        conversation(false);
    }

    /* The alert's page as a same-origin path, or null. It is resolved first and
     * must come out exactly as sent, so nothing the URL parser normalises (dot
     * segments, encoded dots, backslashes, tabs) can move it, and an app page
     * must be one of the sending app's own popup pages. */
    function alertUrl(msg) {
        const p = msg.embed_url;
        if (typeof p !== 'string' || p.length > 1024 || p[0] !== '/' || p[1] === '/'
            || /[^\x21-\x7e]|[\\#]/.test(p)) return null;
        let u;
        try { u = new URL(p, location.href); } catch (err) { return null; }
        if (u.origin !== location.origin || u.pathname + u.search !== p) return null;
        if (/%(?![0-9a-f]{2})|%(2e|2f|5c|25|[01][0-9a-f]|7f)/i.test(u.pathname) || u.pathname.indexOf('//') >= 0) return null;
        if (u.pathname.indexOf('/apps/') === 0
            && (typeof msg.app !== 'string' || u.pathname.indexOf('/apps/' + msg.app + '/_bare/') !== 0
                || u.pathname.charAt(('/apps/' + msg.app + '/_bare/').length) === '_')) return null;
        return p;
    }

    /* Ask whether the open pop-up, and every queued one, may still show (see the header). */
    function sync() {
        if (!ws || ws.readyState !== 1) return;
        const ids = current && typeof current.id === 'string' ? [current.id] : [];
        queue.forEach(e => { if (e.id && ids.length < 16) ids.push(e.id); });
        try { ws.send(JSON.stringify({type: 'sync', ids: ids})); } catch (err) { /* closing */ }
    }

    function cleared(msg, sock) {
        if (msg.reply === true) lastSync = Date.now();
        const ids = Array.isArray(msg.ids) ? msg.ids.filter(i => typeof i === 'string') : [];
        // Every revocation in the reply first: the queue, then the open pop-up (closed without draining yet).
        unqueue(e => !!e.id && ids.indexOf(e.id) >= 0);
        if (current && typeof current.id === 'string' && ids.indexOf(current.id) >= 0) shut();
        const p = pending;
        if (p && msg.reply === true && msg.seq === p.seq && p.sock === sock && sock === ws) {
            pending = null;
            settle(p, ids);
        } else if (!pending && !current) drain();
        armDeadline();
    }

    /* When the open pop-up must close without a sync reply (see the header). */
    function dueAt() {
        if (!current || typeof current.id !== 'string') return null;
        const since = Math.max(lastSync, current.checked || 0);
        return since + (current.guest_ok === true ? ALL_MS : RESTRICTED_MS);
    }

    /* No sync reply for a while: close what may not be ours to show any more. */
    function deadline() {
        const due = dueAt();
        if (due !== null && Date.now() >= due) close();
    }

    function armDeadline() {
        clearTimeout(deadlineTimer);
        deadlineTimer = null;
        const due = dueAt();
        if (due !== null) deadlineTimer = setTimeout(deadline, Math.max(0, due - Date.now()));
    }

    function speaker(fn) {
        if (window.BDHSpeaker) window.BDHSpeaker.attach(fn);
    }

    function connect() {
        clearTimeout(retry);
        if (ws || !isDisplay()) return;
        const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
        const sock = ws = new WebSocket(proto + '//' + location.host + '/ws/hub/alerts/');
        ws.onopen = () => {
            backoff = 1000;
            ws.send(JSON.stringify({type: 'hello', screen: storedScreen(), kiosk: !!window.BDHDisplay,
                                    w: window.innerWidth, h: window.innerHeight}));
            sync();
            speaker(m => {
                if (ws !== sock || sock.readyState !== 1) return;
                try { sock.send(JSON.stringify(m)); } catch (err) { /* closing */ }
            });
            // A check sent on an older socket will never be answered here.
            if (pending && pending.sock !== sock) abandon();
            else if (!current) drain();
        };
        ws.onmessage = e => {
            let msg;
            try { msg = JSON.parse(e.data); } catch (err) { return; }
            if (msg && msg.type === 'screen') named(msg.id);
            else if (msg && msg.type === 'assist') assist(msg);
            else if (msg && msg.type === 'assist_end') assistEnd(msg);
            else if (msg && msg.type === 'alert' && (textOnly(msg) || (!msg.message && alertUrl(msg)))) deliver(msg);
            else if (msg && msg.type === 'clear') cleared(msg, sock);
            else if (msg && (msg.type === 'speak' || msg.type === 'speak_cancel') && window.BDHSpeaker)
                window.BDHSpeaker.handle(msg);
            else if (msg && msg.type === 'dismiss') dismissed(msg);
            // Wall screens (wallscreens): only the top-level hub page acts on these.
            else if (msg && msg.type === 'wall_signin' && window.top === window && window.BDHWallScreen)
                BDHWallScreen.signin(msg.grant);
            else if (msg && msg.type === 'wall_signout' && window.top === window && window.BDHWallScreen)
                BDHWallScreen.signedOut(msg.why);
        };
        ws.onclose = () => {
            ws = null;
            speaker(null);
            if (pending && pending.sock === sock) abandon();
            if (!isDisplay()) return;
            retry = setTimeout(connect, backoff);
            backoff = Math.min(backoff * 2, 30000);
        };
    }

    function disconnect() {
        clearTimeout(retry);
        if (ws) { ws.onclose = null; ws.close(); ws = null; speaker(null); }
        // Not a display any more: nothing waits to show here.
        queue = [];
        pending = null;
        close();
    }

    window.addEventListener('resize', () => {
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => (isDisplay() ? connect() : disconnect()), 500);
    });
    window.addEventListener('message', e => {
        const iframe = root && current && root.querySelector('.hub-alert-frame iframe');
        if (!iframe || e.source !== iframe.contentWindow || !e.data) return;
        const cmd = e.data.bdhAlert;
        if (cmd === 'hold' || cmd === 'release') hold(cmd === 'hold');
        else if (cmd === 'hangup') close();
    });
    document.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
    // The kiosk app's voice assistant events (bdh-display).
    window.addEventListener('bdh-assistant', e => {
        const d = e.detail || {};
        if (d.type === 'state' && typeof d.state === 'string') conversation(d.state !== 'idle');
        else if (d.type === 'conversation_end') conversation(false);
    });
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') { sync(); deadline(); armDeadline(); }
    });
    setInterval(sync, SYNC_MS);
    setInterval(deadline, 1000);
    setInterval(tickQueue, 1000);
    // isOpen: base.html holds an update reload while a pop-up is showing.
    // reconnect: the kiosk app changed this page's session cookie (wallscreens), so say hello again with it.
    function reconnect() {
        clearTimeout(retry);
        if (ws) { ws.onclose = null; ws.close(); ws = null; speaker(null); }
        connect();  // the new socket's open asks again for a check still waiting on this one
    }
    // show: a hub page's own pop-up (no id); it queues behind a held or kept one like any other.
    window.BDHAlerts = {show: a => deliver(a), close, keepOpen, isOpen: () => !!current, reconnect};
    connect();
})();
