// Runs hub/static/hub/alerts.js with a fake clock to check the pop-up
// deadlines when no sync reply comes (#469; see hub/tests/test_guest_alerts.py).
//
//   node alerts_deadline_harness.js <alerts.js>  < steps.json
//
// steps.json: a list of steps, each one of
//   {"msg": {...}}   the hub sends this message
//   {"at": ms}       the clock moves to ms after the start (timers and intervals run in time order)
//   {"sync": true}   the page's sync timer fires now (what it sends is recorded)
//   {"open": true}   records whether a pop-up is open now, and the sounds so far
// Prints the recorded values, the sync messages the page sent and the sounds
// (chimes, speech, any toast) it made.
'use strict';
const fs = require('fs');
const vm = require('vm');

const HUB = 'http://hub.local:8000';
let now = 1000000;
const start = now;
const timers = [];   // {fn, ms, next, repeat, id}
let timerId = 0;

function element(tag) {
    const cache = {};
    return {
        tagName: tag, style: {}, dataset: {}, hidden: false, offsetWidth: 0, textContent: '',
        classList: {add() {}, remove() {}, toggle() {}},
        setAttribute(k, v) { this[k] = v; },
        addEventListener() {},
        appendChild(child) { return child; },
        remove() {},
        querySelector(sel) { return cache[sel] || (cache[sel] = element('q')); },
    };
}

let socket = null;
const sent = [];
class WebSocket {
    constructor(url) { this.url = url; this.readyState = 1; socket = this; }
    send(data) { sent.push(JSON.parse(data)); }
    close() {}
}
function FakeDate(...args) { return new Date(...args); }
FakeDate.now = () => now;
const location = {protocol: 'http:', host: 'hub.local:8000', origin: HUB, href: HUB + '/'};
const sounds = [];
const window = {
    innerWidth: 1920, location, addEventListener() {},
    BDHChimes: {play(s) { sounds.push(['play', s]); }, say(t) { sounds.push(['say', t]); return () => {}; }},
    bdh: {toast(t) { sounds.push(['toast', t]); }},
};
// The page tells other scripts about alerts through document events.
class CustomEvent {
    constructor(type, init) { this.type = type; this.detail = (init || {}).detail; }
}
const events = [];
const document = {
    body: element('body'), createElement: element, addEventListener() {}, visibilityState: 'visible',
    dispatchEvent(event) { events.push(event.type); return true; },
};

vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), {
    window, document, location, WebSocket, URL, JSON, Math, Date: FakeDate, CustomEvent,
    setTimeout(fn, ms) { timers.push({fn, ms: 0, next: now + Math.max(0, ms || 0), repeat: false, id: ++timerId}); return timerId; },
    clearTimeout(id) { const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1); },
    setInterval(fn, ms) { timers.push({fn, ms, next: now + ms, repeat: true, id: ++timerId}); return timerId; },
});
if (socket.onopen) socket.onopen();

const out = [];
const heard = [];
for (const step of JSON.parse(fs.readFileSync(0, 'utf8'))) {
    if (step.msg) socket.onmessage({data: JSON.stringify(step.msg)});
    if (typeof step.at === 'number') {
        const until = start + step.at;
        for (;;) {
            const due = timers.filter(t => t.next <= until).sort((a, b) => a.next - b.next || a.id - b.id)[0];
            if (!due) break;
            now = due.next;
            if (due.repeat) due.next += due.ms;
            else timers.splice(timers.indexOf(due), 1);
            due.fn();
        }
        now = until;
    }
    if (step.open) { out.push(window.BDHAlerts.isOpen()); heard.push(sounds.length); }
}
process.stdout.write(JSON.stringify({open: out, sent, heard}));
