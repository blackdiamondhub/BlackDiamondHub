/* This wall screen as an announcement speaker (hub/screen_speakers.py, #597). Kiosk pages only.

   The kiosk app checks in natively on every hub page load and hands the top-level page the
   hub's speaker ticket over its main-frame-only port (wallscreen.js -> BDHSpeaker.ticket).
   alerts.js gives this script its socket (BDHSpeaker.attach) after every (re)connect, and the
   ticket goes out on it as {type: 'speaker', ticket, audio: 1}. Only a top-level page of a
   kiosk app that reports its audio state (BDHDisplay.audioBusy, BDH Display 1.24) claims.

   A 'speak' plays its parts (signed same-origin clip paths) one after another at the volume
   the hub sent (Pop-up sound volume, read by the hub just now; the page's own config may be
   stale) and answers 'spoke' once:
     started  the part with the speech is playing at or past its speech_from;
     busy     talk-back or a voice conversation is on before the speech started;
     quiet    the speech couldn't start before quiet hours begin (quiet_in_ms; sent only when the
              announcement respects quiet hours, from the same window as every other speaker);
     error    a clip failed, or the speech didn't start within start_within.
   Nothing starts late: past start_within, after a 'speak_cancel' or once the socket is gone,
   the request is dropped. The deadlines are rechecked against the clock at every step (before
   a part plays, when the speech is seen playing, before 'started' goes out), not only by their
   timers, which a busy page may run after the media events. Speech inside a joined clip can't be
   stopped at an exact instant, so it only starts with JOIN_MARGIN_MS to spare. Busy after 'started' stops the audio and sends nothing more. The
   page never logs a clip path. */
(function () {
    'use strict';
    if (window.top !== window) return;
    var TICKET = /^[A-Za-z0-9_.:-]{20,512}$/;
    var ID = /^[A-Za-z0-9_-]{8,64}$/;
    var CLIP = /^\/speech\/clip\/[0-9a-f]{64}\.(mp3|wav)\?exp=\d{1,12}&sig=[0-9a-f]{64}$/;
    var GAP_MS = 300;          // between a chime and speech played as two clips (speakers.GAP)
    var MAX_PARTS = 4;
    var JOIN_MARGIN_MS = 1000; // a joined clip's speech must be due this long before a deadline
    var ticket = null, send = null, cur = null;

    function clock() { return window.performance && performance.now ? performance.now() : Date.now(); }

    function kiosk() { return window.BDHDisplay && typeof window.BDHDisplay.audioBusy === 'function'; }

    function busyNow() {
        if (!kiosk()) return false;
        try {
            var b = JSON.parse(window.BDHDisplay.audioBusy());
            return !!(b && (b.talk === true || b.conversation === true));
        } catch (err) { return false; }
    }

    function claim() {
        if (ticket && send && kiosk()) send({ type: 'speaker', ticket: ticket, audio: 1 });
    }

    function answer(req, result) {
        if (req.answered) return;
        req.answered = true;
        if (send && req.send === send) send({ type: 'spoke', id: req.id, result: result });
    }

    function stop(req) {
        if (!req || req.stopped) return;
        req.stopped = true;
        req.timers.forEach(function (t) { clearTimeout(t); });
        req.timers = [];
        req.audios.forEach(function (a) {
            try { a.pause(); a.removeAttribute('src'); a.load(); } catch (err) { /* gone */ }
        });
        if (cur === req) cur = null;
    }

    // End a request that hasn't started the speech: stop it and say why.
    function fail(req, result) {
        if (req.started) { stop(req); return; }
        stop(req);
        answer(req, result);
    }

    function parse(msg) {
        if (typeof msg.id !== 'string' || !ID.test(msg.id)) return null;
        var vol = Number(msg.volume), within = Number(msg.start_within);
        if (!isFinite(vol) || !isFinite(within) || within < 0) return null;
        if (!Array.isArray(msg.parts) || !msg.parts.length || msg.parts.length > MAX_PARTS) return null;
        var parts = [], speech = -1;
        for (var i = 0; i < msg.parts.length; i++) {
            var p = msg.parts[i];
            if (!p || typeof p.clip !== 'string' || !CLIP.test(p.clip)) return null;
            var from = p.speech_from;
            if (from !== null && (typeof from !== 'number' || !isFinite(from) || from < 0)) return null;
            if (from !== null && speech < 0) speech = i;
            parts.push({ clip: p.clip, from: from });
        }
        if (speech < 0) return null;
        var quiet = msg.quiet_in_ms;
        return {
            id: msg.id, volume: Math.max(0, Math.min(1, vol / 100)), within: within, parts: parts, speech: speech,
            quietIn: typeof quiet === 'number' && isFinite(quiet) && quiet >= 0 ? quiet : null,
        };
    }

    // Milliseconds from starting part `first` to the speech (the parts before it are loaded), plus
    // the margin when the speech sits inside a joined clip.
    function ahead(req, first) {
        var s = 0;
        for (var i = first; i < req.speech; i++) {
            var d = req.audios[i].duration;
            s += (isFinite(d) ? d : 0) + GAP_MS / 1000;
        }
        var from = req.parts[req.speech].from;
        return (s + from) * 1000 + (from > 0 ? JOIN_MARGIN_MS : 0);
    }

    // Why the speech may not start `due` ms from now: 'quiet' once quiet hours have
    // begun, 'error' past start_within; null if it still may.
    function overdue(req, due) {
        var t = clock() + (due || 0);
        if (req.quietAt !== null && t >= req.quietAt) return 'quiet';
        if (t >= req.deadline) return 'error';
        return null;
    }

    function watchSpeech(req, a) {
        var from = req.parts[req.speech].from;
        function check() {
            if (req.stopped || req.started) return;
            if (!a.paused && a.currentTime >= from) {
                // Media events can run before an overdue timer: the clock decides, not the timers.
                var why = overdue(req, 0);
                if (why) { fail(req, why); return; }
                req.started = true;
                answer(req, 'started');
            }
        }
        a.addEventListener('playing', check);
        a.addEventListener('timeupdate', check);
    }

    function playPart(req, i) {
        if (req.stopped) return;
        if (busyNow()) { fail(req, 'busy'); return; }
        if (i <= req.speech) {
            var why = overdue(req, ahead(req, i));
            if (why) { fail(req, why); return; }
        }
        var a = req.audios[i];
        a.addEventListener('ended', function () {
            if (req.stopped) return;
            if (i + 1 < req.audios.length) req.timers.push(setTimeout(function () { playPart(req, i + 1); }, GAP_MS));
            else stop(req);
        });
        var p;
        try { p = a.play(); } catch (err) { fail(req, 'error'); return; }
        if (p && typeof p.catch === 'function') p.catch(function () { if (!req.stopped) fail(req, 'error'); });
    }

    function begin(req) {
        if (req.stopped) return;
        if (busyNow()) { fail(req, 'busy'); return; }
        playPart(req, 0);   // checks the deadlines against the whole way to the speech
    }

    function speak(msg) {
        var req = parse(msg);
        if (!req) {
            if (typeof msg.id === 'string' && ID.test(msg.id) && send) send({ type: 'spoke', id: msg.id, result: 'error' });
            return;
        }
        if (cur) fail(cur, 'error');   // a newer request replaces one still waiting to start
        var now = clock();
        req.send = send;
        req.timers = [];
        req.audios = [];
        req.quietAt = req.quietIn === null ? null : now + req.quietIn;
        req.deadline = now + req.within;
        cur = req;
        if (busyNow()) { fail(req, 'busy'); return; }
        if (req.volume <= 0) { fail(req, 'error'); return; }
        // No late start: the speech starts within start_within, or never.
        req.timers.push(setTimeout(function () { if (!req.started) fail(req, 'error'); }, req.within));
        // Quiet hours begin: a chime still playing stops, and the speech never starts.
        if (req.quietAt !== null) {
            req.timers.push(setTimeout(function () { if (!req.started) fail(req, 'quiet'); }, req.quietIn));
        }
        var waiting = 0;
        req.parts.forEach(function (p, i) {
            var a = new Audio();
            a.preload = 'auto';
            a.volume = req.volume;
            a.addEventListener('error', function () { if (!req.stopped) fail(req, 'error'); });
            if (i < req.speech) {
                // The speech's start depends on these lengths: start once they're known.
                waiting++;
                a.addEventListener('loadedmetadata', function () { if (--waiting === 0) begin(req); });
            }
            if (i === req.speech) watchSpeech(req, a);
            a.src = p.clip;
            req.audios.push(a);
        });
        if (waiting === 0) begin(req);
    }

    function cancel(msg) {
        if (cur && msg && cur.id === msg.id) { cur.answered = true; stop(cur); }
    }

    // Talk-back or a conversation started: stop whatever is playing.
    window.addEventListener('bdh-audio-busy', function (e) {
        var d = e && e.detail;
        if (cur && d && (d.talk === true || d.conversation === true)) fail(cur, 'busy');
    });

    window.BDHSpeaker = {
        // From wallscreen.js: the hub's ticket for this page's session (a new one after every check-in).
        ticket: function (t) {
            if (typeof t !== 'string' || !TICKET.test(t)) return;
            ticket = t;
            claim();
        },
        // From alerts.js: the socket's send function on (re)connect, null when it closes. A request that
        // hasn't started is dropped with its socket: the hub has already given up on it.
        attach: function (fn) {
            send = typeof fn === 'function' ? fn : null;
            if (!send && cur && !cur.started) { cur.answered = true; stop(cur); }
            claim();
        },
        // From alerts.js: speak, speak_cancel and the hub's answer to the claim.
        handle: function (msg) {
            if (!msg || typeof msg !== 'object') return;
            if (msg.type === 'speak') speak(msg);
            else if (msg.type === 'speak_cancel') cancel(msg);
        },
        playing: function () { return !!cur; },
    };
})();
