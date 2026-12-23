// Runs hub/static/hub/alerts.js against a stub DOM and replays text-only
// alerts at it (see hub/tests/test_alerts.py). For each message prints what
// the pop-up drew: the message's textContent, the glyph's class, the root's
// classes, the iframes opened, the close timer and how often innerHTML was set.
//
//   node alerts_text_harness.js <alerts.js>  < messages.json
'use strict';
const fs = require('fs');
const vm = require('vm');

const HUB = 'http://hub.local:8000';
let frames = 0, innerHtmlWrites = 0, lastTimer = null;

class CustomEvent {
    constructor(type, init) { this.type = type; this.detail = (init || {}).detail; }
}

function element(tag) {
    const cache = {};
    const classes = new Set();
    let inner = '';
    return {
        tagName: tag, style: {}, dataset: {}, hidden: false, offsetWidth: 0, textContent: '', className: '',
        classList: {
            add(c) { classes.add(c); }, remove(c) { classes.delete(c); },
            toggle(c, on) { if (on === undefined ? !classes.has(c) : on) classes.add(c); else classes.delete(c); },
            list: classes,
        },
        get innerHTML() { return inner; },
        set innerHTML(v) { innerHtmlWrites += 1; inner = v; },
        setAttribute(k, v) { this[k] = v; },
        addEventListener() {},
        appendChild(child) { if (child.tagName === 'iframe') frames += 1; return child; },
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
let root = null;
const document = {
    body: {appendChild(child) { root = child; return child; }},
    createElement: element, addEventListener() {},
    dispatchEvent() { return true; },
};

vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), {
    window, document, location, WebSocket, URL, JSON, Math, Date, CustomEvent, Object,
    setTimeout(fn, ms) { lastTimer = ms; return 1; }, clearTimeout() {}, setInterval() { return 0; },
});

const out = [];
for (const msg of JSON.parse(fs.readFileSync(0, 'utf8'))) {
    frames = 0;
    lastTimer = null;
    socket.onmessage({data: JSON.stringify(msg)});
    out.push({
        message: root.querySelector('.hub-alert-message').textContent,
        glyph: root.querySelector('.hub-alert-glyph').className,
        classes: [...root.classList.list],
        frames,
        ttl_ms: lastTimer,
        inner_html_writes: innerHtmlWrites,
    });
    window.BDHAlerts.close();
}
process.stdout.write(JSON.stringify(out));
