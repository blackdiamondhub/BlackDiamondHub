// Runs hub/static/hub/alerts.js against a stub DOM and replays websocket
// messages at it (see hub/tests/test_alerts.py).
//
//   node alerts_harness.js <alerts.js>  < messages.json
//
// messages.json is a list of messages as the hub would send them; prints
// {src, log}: for each message the src of the alert iframe it opened (or
// null), and the order of the events the page dispatched and frames it opened.
'use strict';
const fs = require('fs');
const vm = require('vm');

const HUB = 'http://hub.local:8000';
let opened = [];
const log = [];

// What the browser has: the page tells other scripts (home screen editing)
// about alerts through document events, so a stub without them breaks it.
class CustomEvent {
    constructor(type, init) { this.type = type; this.detail = (init || {}).detail; }
}

function element(tag) {
    const cache = {};
    return {
        tagName: tag, style: {}, dataset: {}, hidden: false, offsetWidth: 0, textContent: '',
        classList: {add() {}, remove() {}, toggle() {}},
        setAttribute(k, v) { this[k] = v; },
        addEventListener() {},
        appendChild(child) {
            if (child.tagName === 'iframe') { opened.push(child); log.push('frame'); }
            return child;
        },
        querySelector(sel) { return cache[sel] || (cache[sel] = element('q')); },
    };
}

let socket = null;
class WebSocket {
    constructor(url) { this.url = url; socket = this; }
    close() {}
}
const location = {protocol: 'http:', host: 'hub.local:8000', origin: HUB, href: HUB + '/'};
const window = {innerWidth: 1920, location, addEventListener() {}};
const document = {
    body: element('body'), createElement: element, addEventListener() {},
    dispatchEvent(event) { log.push(event.type); return true; },
};

vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), {
    window, document, location, WebSocket, URL, JSON, Math, Date, CustomEvent,
    setTimeout() { return 0; }, clearTimeout() {}, setInterval() { return 0; },
});

const out = [];
for (const msg of JSON.parse(fs.readFileSync(0, 'utf8'))) {
    opened = [];
    socket.onmessage({data: JSON.stringify(msg)});
    out.push(opened.length ? opened[opened.length - 1].src : (window.BDHAlerts.isOpen() ? 'text' : null));
    // Close it so the next message is a new alert, not a repeat.
    window.BDHAlerts.close();
}
process.stdout.write(JSON.stringify({src: out, log}));
