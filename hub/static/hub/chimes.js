/* Built-in pop-up chimes: the same leveled MP3s the speakers play
 * (hub_settings/speakers/chimes/), served by /hub/api/tts/?chime=<id>.
 * The ids match bdh_sdk.alerts.CHIMES. Pages use BDHChimes.play(id) to preview;
 * alerts.js plays an alert's sound. A path on the hub plays an audio file instead.
 * BDHChimes.say(text, sound) plays the chime and the speech, joined into one MP3
 * by the hub for built-in chimes. */
(function () {
    'use strict';
    const TTS = '/hub/api/tts/';
    const CHIMES = [
        ['ding-dong', 'Ding-dong'],
        ['soft-bell', 'Soft bell'],
        ['rising-trio', 'Rising trio'],
        ['notify', 'Notify'],
        ['westminster', 'Westminster'],
        ['glass-ping', 'Glass ping'],
        ['low-pulse', 'Low pulse'],
        ['knock-knock', 'Knock-knock'],
        ['ding-dong-ding', 'Ding-dong-ding'],
        ['harp-sweep', 'Harp sweep'],
        ['kalimba', 'Kalimba'],
        ['single-ding', 'Single ding'],
    ];
    const IDS = new Set(CHIMES.map(([id]) => id));
    const DEFAULT = 'ding-dong';

    // Settings → Display → Pop-up volume, passed in the screensaver's config.
    function defaultVolume() {
        try {
            const v = JSON.parse(document.getElementById('bdh-saver-cfg').textContent).chime_volume;
            if (Number.isFinite(v)) return Math.max(0, Math.min(100, v)) / 100;
        } catch (err) { /* no display app */ }
        return .7;
    }

    const isPath = s => typeof s === 'string' && s[0] === '/' && s[1] !== '/' && !s.includes('\\');
    const level = volume => volume == null ? defaultVolume() : Math.max(0, Math.min(1, Number(volume) || 0));
    const chimeUrl = (id, text) => TTS + '?' + new URLSearchParams(text ? {text, chime: id} : {chime: id});

    function start(url, vol) {
        const a = new Audio(url);
        a.volume = vol;
        a.play().catch(() => {});
        return a;
    }

    function stopper(a) {
        return () => { a.pause(); a.removeAttribute('src'); a.load(); };
    }

    /* Play `sound` (a chime id, null/undefined for the default, or a path on the
     * hub) at `volume` 0-1. "none" and unknown ids are silent. */
    function play(sound, volume) {
        const vol = level(volume);
        if (sound == null || sound === '') sound = DEFAULT;
        if (vol <= 0) return false;
        if (isPath(sound)) { start(sound, vol); return true; }
        if (!IDS.has(sound)) return false;
        start(chimeUrl(sound), vol);
        return true;
    }

    /* Play `sound` (as play()), then `text` spoken via /hub/api/tts/. Returns a
     * function that stops it, or null if nothing will play. */
    function say(text, sound, volume) {
        const vol = level(volume);
        if (!text || vol <= 0) return play(sound, volume) ? () => {} : null;
        const id = sound == null || sound === '' ? DEFAULT : sound;
        if (IDS.has(id)) {
            // One MP3, chime then speech, as the speakers play it; if the speech
            // can't be made, at least the chime.
            const a = new Audio(chimeUrl(id, text));
            a.preload = 'auto';
            a.volume = vol;
            let fallback = null;
            a.onerror = () => { if (a.getAttribute('src')) fallback = start(chimeUrl(id), vol); };
            a.play().catch(() => {});
            return () => { stopper(a)(); if (fallback) stopper(fallback)(); };
        }
        const voice = new Audio(TTS + '?' + new URLSearchParams({text}));
        voice.preload = 'auto';
        voice.volume = vol;
        const chimed = play(sound, vol);
        const timer = setTimeout(() => voice.play().catch(() => {}), chimed ? 2500 : 0);
        return () => { clearTimeout(timer); stopper(voice)(); };
    }

    window.BDHChimes = {
        play,
        say,
        DEFAULT,
        list: CHIMES.map(([id, label]) => ({id, label})),
    };
})();