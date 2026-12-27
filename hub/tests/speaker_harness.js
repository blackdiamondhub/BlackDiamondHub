// Runs hub/static/hub/speaker.js with a fake clock, fake <audio> elements and a fake kiosk bridge
// (#597; see hub/tests/test_screen_speakers.py SpeakerPageTests).
//
//   node speaker_harness.js <speaker.js> < scenario.json
//
// scenario.json: {"top": true, "kiosk": true, "steps": [...]}; each step is one of
//   {"ticket": "..."}                       wallscreen.js hands over the hub's ticket
//   {"attach": 1}                           alerts.js attaches a (new) socket; {"attach": 0} detaches it
//   {"msg": {...}}                          the hub sends this message on the socket
//   {"at": ms}                              the clock moves to ms after the start (timers run in time order)
//   {"clock": ms}                           the clock moves to ms after the start and no timer runs yet
//                                           (media events delivered before overdue timers)
//   {"audio": i, "ev": "loadedmetadata", "duration": s}   audio element i (in creation order) fires an event;
//   {"audio": i, "ev": "playing"|"timeupdate", "time": s} "time" sets its currentTime first
//   {"busy": {"talk": true}}                what BDHDisplay.audioBusy() answers from now on
//   {"busyEvent": {"conversation": true}}   the kiosk fires bdh-audio-busy with this detail
//   {"reject": i}                           audio element i's play() will reject
//   {"playing": 1}                          records BDHSpeaker.playing()
// Prints {sent: [[socket, msg]...], audio: [{src, volume, played, paused}...], playing: [...], defined}.
'use strict';
const fs = require('fs');
const vm = require('vm');

const scenario = JSON.parse(fs.readFileSync(0, 'utf8'));
let now = 1000000;
const start = now;
const timers = [];
let timerId = 0;

function setTimeout(fn, ms) {
    const t = {fn, next: now + Math.max(0, ms || 0), id: ++timerId};
    timers.push(t);
    return t.id;
}
function clearTimeout(id) {
    const i = timers.findIndex((t) => t.id === id);
    if (i >= 0) timers.splice(i, 1);
}
function advance(to) {
    for (;;) {
        timers.sort((a, b) => a.next - b.next || a.id - b.id);
        const t = timers[0];
        if (!t || t.next > to) break;
        timers.shift();
        now = t.next;
        t.fn();
    }
    now = Math.max(now, to);
}

const audios = [];
const rejects = new Set();
class Audio {
    constructor() {
        this.listeners = {};
        this.paused = true;
        this.currentTime = 0;
        this.duration = NaN;
        this.volume = 1;
        this.played = 0;
        this.index = audios.length;
        this._src = '';
        audios.push(this);
    }
    set src(v) { this._src = v; }
    get src() { return this._src; }
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
    fire(ev) { (this.listeners[ev] || []).slice().forEach((fn) => fn({type: ev})); }
    play() {
        this.played++;
        if (rejects.has(this.index)) {
            return {catch(fn) { fn(new Error('NotAllowedError')); }};
        }
        this.paused = false;
        return {catch() {}};
    }
    pause() { this.paused = true; }
    removeAttribute(k) { if (k === 'src') this._src = ''; }
    load() {}
}

let busy = {talk: false, conversation: false};
const listeners = {};
const window = {
    performance: {now: () => now},
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
};
window.top = scenario.top === false ? {} : window;
if (scenario.kiosk !== false) window.BDHDisplay = {audioBusy: () => JSON.stringify(busy)};

const sent = [];
const out = {sent, playing: []};
const ctx = {window, Audio, setTimeout, clearTimeout, JSON, Math, Number, Array, Date, isFinite, performance: window.performance};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);
out.defined = !!window.BDHSpeaker;

let socket = 0;
for (const step of scenario.steps || []) {
    if (!window.BDHSpeaker) break;
    if ('ticket' in step) window.BDHSpeaker.ticket(step.ticket);
    else if ('attach' in step) {
        if (step.attach) {
            const n = ++socket;
            window.BDHSpeaker.attach((m) => sent.push([n, JSON.parse(JSON.stringify(m))]));
        } else {
            window.BDHSpeaker.attach(null);
        }
    } else if ('msg' in step) window.BDHSpeaker.handle(step.msg);
    else if ('at' in step) advance(start + step.at);
    else if ('clock' in step) now = Math.max(now, start + step.clock);
    else if ('audio' in step) {
        const a = audios[step.audio];
        if ('duration' in step) a.duration = step.duration;
        if ('time' in step) a.currentTime = step.time;
        if (step.ev === 'ended') a.paused = true;
        a.fire(step.ev);
    } else if ('busy' in step) busy = Object.assign({talk: false, conversation: false}, step.busy);
    else if ('busyEvent' in step) (listeners['bdh-audio-busy'] || []).forEach((fn) => fn({detail: step.busyEvent}));
    else if ('reject' in step) rejects.add(step.reject);
    else if ('playing' in step) out.playing.push(window.BDHSpeaker.playing());
}
out.audio = audios.map((a) => ({src: a.src, volume: a.volume, played: a.played, paused: a.paused}));
process.stdout.write(JSON.stringify(out));
