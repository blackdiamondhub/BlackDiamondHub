// Runs hub/static/hub/alerts.js against a stub DOM, a fake clock and fake
// sockets, and plays a script of steps at it (see AlertQueueJsTests in
// hub/tests/test_alerts.py, #606).
//
//   node alerts_queue_harness.js <alerts.js>  < steps.json
//
// Steps, one key each:
//   {open: true}               the newest socket opens
//   {recv: msg, sock: i}       a message arrives (on socket i, default the newest)
//   {answer: ids, sock: i}     reply to the newest numbered check sent on that socket
//   {reply: ids}               reply to a plain sync (no seq)
//   {advance: ms}              the clock moves on, timers fire
//   {frame: cmd}               the alert's own iframe posts {bdhAlert: cmd}
//   {call: name}               window.BDHAlerts[name]()
//   {drop: true}               the newest socket closes by itself
//   {snap: label}              record what the screen shows (and the frames sent since the last snap)
// Prints the list of snapshots.
'use strict';
const fs = require('fs');
const vm = require('vm');

const HUB = 'http://hub.local:8000';
let now = 1700000000000;
let tid = 0;
const timers = new Map();

function setTimeout(fn, ms) { const id = ++tid; timers.set(id, {at: now + (ms || 0), fn, every: 0}); return id; }
function setInterval(fn, ms) { const id = ++tid; timers.set(id, {at: now + ms, fn, every: ms}); return id; }
function clearTimeout(id) { timers.delete(id); }

function advance(ms) {
    const end = now + ms;
    for (;;) {
        let next = null;
        for (const [id, t] of timers) if (t.at <= end && (!next || t.at < next[1].at)) next = [id, t];
        if (!next) break;
        const [id, t] = next;
        now = t.at;
        if (t.every) t.at += t.every; else timers.delete(id);
        t.fn();
    }
    now = end;
}

class FakeDate extends Date {
    constructor(...a) { super(...(a.length ? a : [now])); }
    static now() { return now; }
}

class CustomEvent {
    constructor(type, init) { this.type = type; this.detail = (init || {}).detail; }
}

let body = null;
function element(tag) {
    const classes = new Set();
    const cache = {};
    let text = '';
    const e = {
        tagName: tag, style: {}, dataset: {}, hidden: false, offsetWidth: 0, children: [], contentWindow: {},
        classList: {
            add(...c) { c.forEach(x => classes.add(x)); },
            remove(...c) { c.forEach(x => classes.delete(x)); },
            toggle(c, on) { if (on === undefined ? !classes.has(c) : on) classes.add(c); else classes.delete(c); },
            contains(c) { return classes.has(c); },
        },
        set className(v) { classes.clear(); String(v).split(/\s+/).filter(Boolean).forEach(x => classes.add(x)); },
        get className() { return [...classes].join(' '); },
        set textContent(v) { text = String(v); e.children = []; },
        get textContent() { return text; },
        setAttribute(k, v) { e[k] = v; },
        addEventListener() {},
        appendChild(child) { e.children.push(child); return child; },
        querySelector(sel) {
            if (sel === '.hub-alert-frame iframe') {
                return e.querySelector('.hub-alert-frame').children.find(c => c.tagName === 'iframe') || null;
            }
            return cache[sel] || (cache[sel] = element('q'));
        },
    };
    return e;
}

const sockets = [];
let sent = [];
class WebSocket {
    constructor(url) { this.url = url; this.readyState = 0; sockets.push(this); }
    send(data) { sent.push(Object.assign({sock: sockets.indexOf(this)}, JSON.parse(data))); }
    close() { this.readyState = 3; }
}

const listeners = {};
const location = {protocol: 'http:', host: 'hub.local:8000', origin: HUB, href: HUB + '/', assign() {}};
const counts = {sounds: 0, wakes: 0, lights: 0};
const window = {
    innerWidth: 1920, innerHeight: 1080, location,
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    BDHChimes: {play() { counts.sounds++; }, say() { counts.sounds++; return () => {}; }},
    BDHSaver: {wake() { counts.wakes++; }, light() { counts.lights++; }, pause() {}, resume() {}, isNight: () => false},
};
window.top = window;
body = element('body');
const document = {
    body, createElement: element, addEventListener() {}, visibilityState: 'visible',
    dispatchEvent() { return true; },
};

vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), {
    window, document, location, WebSocket, URL, Date: FakeDate, CustomEvent,
    setTimeout, clearTimeout, setInterval, clearInterval: clearTimeout,
});

const sock = i => sockets[i === undefined ? sockets.length - 1 : i];
const snaps = [];
for (const step of JSON.parse(fs.readFileSync(0, 'utf8'))) {
    if (step.open) { const s = sock(); s.readyState = 1; s.onopen(); }
    else if (step.recv) sock(step.sock).onmessage({data: JSON.stringify(step.recv)});
    else if (step.answer) {
        const at = step.sock === undefined ? sockets.length - 1 : step.sock;
        const check = snaps.flatMap(s => s.sent).concat(sent).filter(f => f.sock === at && f.seq).pop();
        sock(at).onmessage({data: JSON.stringify({type: 'clear', ids: step.answer, reply: true, seq: check.seq})});
    } else if (step.reply) sock().onmessage({data: JSON.stringify({type: 'clear', ids: step.reply, reply: true})});
    else if (step.advance) advance(step.advance);
    else if (step.frame) {
        const iframe = body.children[0] && body.children[0].querySelector('.hub-alert-frame iframe');
        (listeners.message || []).forEach(fn => fn({source: iframe && iframe.contentWindow, data: {bdhAlert: step.frame}}));
    } else if (step.call) window.BDHAlerts[step.call]();
    else if (step.drop) { const s = sock(); s.readyState = 3; s.onclose(); }
    else if (step.snap) {
        const root = body.children[0];
        const iframe = root && root.querySelector('.hub-alert-frame iframe');
        const bar = root && root.querySelector('.hub-alert-bar span').style.transition;
        const ttl = bar && /^transform (\d+)s linear$/.exec(bar);
        snaps.push({label: step.snap, open: window.BDHAlerts.isOpen(),
                    title: window.BDHAlerts.isOpen() ? root.querySelector('.hub-alert-title').textContent : null,
                    src: window.BDHAlerts.isOpen() && iframe ? iframe.src : null,
                    ttl: window.BDHAlerts.isOpen() && ttl ? Number(ttl[1]) : null,
                    kept: !!root && root.classList.contains('kept'), held: !!root && root.classList.contains('held'),
                    sounds: counts.sounds, wakes: counts.wakes, lights: counts.lights,
                    sent: sent.filter(f => f.type !== 'hello')});
        sent = [];
    }
}
process.stdout.write(JSON.stringify(snaps));
