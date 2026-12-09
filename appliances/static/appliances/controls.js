/* The Controls section of an appliance card and its Changes list (plan §7).
   Draws from the section the server built (appliances/control/ui.py): the same dict the page embeds
   and controls.json returns, so a reload or a second screen shows the same thing (UX 3). Every
   sentence comes from the server; this file only builds button labels from its values. */
(function () {
    'use strict';
    var EPS = 1e-3;
    var TOAST = { good: 'success', warn: 'warning', bad: 'error', neutral: 'info', pending: 'info' };
    var PHONE = '(max-width: 600px)';

    function el(tag, attrs, kids) {
        var n = document.createElement(tag);
        Object.keys(attrs || {}).forEach(function (k) {
            var v = attrs[k];
            if (v === null || v === undefined || v === false) return;
            if (k === 'text') n.textContent = v;
            else if (k === 'class') n.className = v;
            else if (k.slice(0, 2) === 'on') n.addEventListener(k.slice(2), v);
            else n.setAttribute(k, v === true ? '' : v);
        });
        (kids || []).forEach(function (c) { if (c) n.appendChild(typeof c === 'string' ? document.createTextNode(c) : c); });
        return n;
    }
    function icon(name, cls) {
        var s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        s.setAttribute('aria-hidden', 'true');
        if (cls) s.setAttribute('class', cls);
        var u = document.createElementNS('http://www.w3.org/2000/svg', 'use');
        u.setAttribute('href', '#' + name);
        s.appendChild(u);
        return s;
    }
    function csrf() {
        var i = document.querySelector('#apc-csrf input[name=csrfmiddlewaretoken]');
        return i ? i.value : '';
    }
    function requestId() {
        // crypto.randomUUID needs a secure context; the hub is often plain http on the LAN.
        var b = new Uint8Array(16);
        (window.crypto || window.msCrypto).getRandomValues(b);
        return Array.prototype.map.call(b, function (x) { return ('0' + x.toString(16)).slice(-2); }).join('');
    }
    function post(url, body) {
        return fetch(url, {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf(), 'Accept': 'application/json' },
            body: JSON.stringify(body),
        }).then(function (r) { return r.ok ? r.json() : Promise.reject(r.status); });
    }

    // Python's round() (half to even), so labels match the server's bdh_sdk.units exactly.
    function pyRound(x) {
        var r = Math.round(x);
        if (Math.abs(x % 1) === 0.5 && r % 2) r -= 1;
        return r;
    }

    // -- the temperature grid (plan §7.3): stepped arithmetically, never listed ----------------------
    function gridUp(g, v) {
        var n = (Math.floor((Math.max(v, g.lo) + EPS) / g.step) + 1) * g.step;
        return n <= g.hi + EPS ? +n.toFixed(6) : null;
    }
    function gridDown(g, v) {
        var c = (Math.ceil((v - EPS) / g.step) - 1) * g.step;
        if (c > g.lo + EPS) return +c.toFixed(6);
        return v > g.lo + EPS ? g.lo : null;
    }
    window.bdhControlsGrid = { up: gridUp, down: gridDown };

    function Section(root) {
        this.root = root;
        this.data = JSON.parse(root.querySelector('script[type="application/json"]').textContent);
        this.raw = '';
        this.stage = {};      // control -> {value, rid}: tapped, not yet Set
        this.busy = {};       // control -> a send in flight
        this.confirm = null;  // the control whose Send anyway confirm is open
        this.seen = {};       // command id -> final, for the toast when one settles (§7.1)
        this.timer = null;
        this.track(this.data, true);
        this.render();
        this.schedule();
        var self = this;
        document.addEventListener('visibilitychange', function () { if (!document.hidden) self.poll(); });
    }

    Section.prototype.track = function (data, quiet) {
        var self = this;
        ((data && data.controls) || []).forEach(function (c) {
            var cmd = c.command;
            if (!cmd || !cmd.command_id) return;
            if (!cmd.final) { self.seen[cmd.command_id] = false; return; }
            if (self.seen[cmd.command_id] === false && !quiet) self.toast(c, cmd);
            self.seen[cmd.command_id] = true;
        });
    };

    Section.prototype.toast = function (c, cmd) {
        if (!window.bdh || !window.bdh.toast) return;
        window.bdh.toast(c.label + ': ' + cmd.words + (cmd.detail ? ' · ' + cmd.detail : ''), TOAST[cmd.tone] || 'info');
    };

    Section.prototype.schedule = function (ms) {
        var self = this;
        clearTimeout(this.timer);
        this.timer = setTimeout(function () { self.poll(); }, ms || (this.data && this.data.poll_ms) || 15000);
    };

    Section.prototype.poll = function () {
        var self = this;
        if (!this.data) return;
        if (this.confirm) { this.schedule(); return; }  // never redraw under an open question
        fetch(this.data.urls.json, { credentials: 'same-origin', cache: 'no-store' })
            .then(function (r) { return r.ok ? r.json() : Promise.reject(r.status); })
            .then(function (j) { self.update(j.controls); })
            .catch(function () { /* offline: try again on the next tick */ })
            .then(function () { if (self.data) self.schedule(); });
    };

    Section.prototype.update = function (data) {
        if (!data) { this.data = null; this.root.remove(); return; }
        var raw = JSON.stringify(data);
        this.track(data, false);
        if (raw === this.raw) return;
        this.raw = raw;
        this.data = data;
        this.render();
    };

    Section.prototype.control = function (name) {
        return this.data.controls.filter(function (c) { return c.name === name; })[0];
    };

    function same(c, a, b) {
        if (c.type === 'num') return a !== null && b !== null && Math.abs(a - b) <= EPS;
        return a === b;
    }

    Section.prototype.shown = function (c) {
        if (this.stage[c.name]) return this.stage[c.name].value;
        if (c.command && !c.command.final) return c.command.value;
        return c.reported;
    };
    Section.prototype.staged = function (c) {
        if (this.stage[c.name]) return true;
        return !!(c.command && !c.command.final && !same(c, c.command.value, c.reported));
    };
    Section.prototype.usable = function (c) {
        return this.data.enabled && !c.locked && !this.busy[c.name];
    };

    Section.prototype.pick = function (c, value) {
        if (same(c, value, c.reported) || (this.stage[c.name] && same(c, value, this.stage[c.name].value))) {
            delete this.stage[c.name];
        } else {
            this.stage[c.name] = { value: value, rid: requestId() };
        }
        this.confirm = null;
        this.render();
    };

    // -- words built from values -----------------------------------------------------------------------
    function optionLabel(c, v) {
        var o = (c.options || []).filter(function (x) { return x.value === v; })[0];
        return o ? o.label : String(v);
    }
    function tempNumber(c, celsius) { return c.imperial ? pyRound(celsius * 9 / 5 + 32) : pyRound(celsius); }
    function tempText(c, celsius) {
        return celsius === null || celsius === undefined ? '—' : tempNumber(c, celsius) + c.temp_unit;
    }
    function tempSpoken(c, celsius) {
        if (celsius === null || celsius === undefined) return 'No reading';
        return tempNumber(c, celsius) + ' degrees ' + (c.imperial ? 'Fahrenheit' : 'Celsius');
    }
    function setLabel(c, v) {
        if (c.type === 'enum') return 'Set to ' + optionLabel(c, v);
        if (c.type === 'num') return 'Set to ' + tempText(c, v);
        return (v ? 'Turn on ' : 'Turn off ') + c.label.toLowerCase();
    }

    // -- drawing ---------------------------------------------------------------------------------------
    Section.prototype.render = function () {
        var focus = document.activeElement && this.root.contains(document.activeElement)
            ? document.activeElement.getAttribute('data-f') : null;
        var d = this.data, self = this;
        var kids = [];
        (d.overrides || []).forEach(function (o) { kids.push(self.banner(o)); });
        var sec = el('div', { class: 'apc-sec' }, [el('h3', { text: 'Controls' })]);
        var paused = d.note && d.note.kind === 'paused';
        if (paused) sec.appendChild(pausedLine(d.note));  // above the dimmed controls, no box
        d.controls.forEach(function (c) { sec.appendChild(self.ctl(c)); });
        if (d.readonly) sec.classList.add('apc-ro', 'apc-ro-' + d.state);
        if (d.note && !paused) sec.appendChild(note(d.note.kind || 'info', d.note));
        kids.push(sec);
        this.root.replaceChildren.apply(this.root, kids);
        this.clock(d.clock);
        if (focus) {
            var f = this.root.querySelector('[data-f="' + focus + '"]');
            if (f && !f.disabled) f.focus({ preventScroll: true });
        }
        this.fit();
    };

    // A button label never wraps (UX rule 45): one that won't fit on one line takes its short form
    // ("Set", "Limit · 1:26 AM") and the full words go on the line under it.
    Section.prototype.fit = function () {
        this.root.querySelectorAll('.apc-act .apc-set[data-short]').forEach(function (b) {
            if (b.scrollWidth <= b.clientWidth + 1) return;
            var full = b.textContent;
            b.textContent = b.getAttribute('data-short');
            b.setAttribute('aria-label', full);
            b.closest('.apc-act').insertAdjacentElement('afterend', el('div', { class: 'apc-sub apc-full', text: full }));
        });
    };

    Section.prototype.clock = function (on) {
        var card = this.root.closest('.ap-card');
        var meta = card && card.querySelector('.ap-top .meta');
        if (!meta) return;
        var have = meta.querySelector('.apc-clock');
        if (on && !have) meta.insertBefore(icon('ap-i-clock', 'apc-clock'), meta.firstChild);
        if (!on && have) have.remove();
    };

    function note(kind, n) {
        var body = el('div', null, [n.text]);
        if (n.link) {
            body.appendChild(document.createTextNode(' '));
            body.appendChild(el('a', { href: n.url, text: n.link }));
        }
        return el('div', { class: 'apc-note ' + kind, role: 'status' },
            [icon(kind === 'warn' ? 'apc-i-amber' : 'apc-i-neutral'), body]);
    }

    // Paused: one plain amber line with a pause icon, like PetKit's disabled Feed. No box, no triangle.
    function pausedLine(n) {
        var i = document.createElement('i');
        i.className = 'fa-solid fa-circle-pause';
        i.setAttribute('aria-hidden', 'true');
        return el('p', { class: 'apc-paused-line', role: 'status' }, [i, el('span', { text: n.text })]);
    }

    Section.prototype.banner = function (o) {
        var self = this, c = this.control(o.control);
        return el('div', { class: 'apc-banner', role: 'status' }, [
            el('p', null, [icon('apc-i-amber'), el('span', { text: o.text })]),
            el('div', { class: 'apc-act' }, [
                el('button', { type: 'button', class: 'apc-set', 'data-f': 'back-' + o.control, text: o.set_back,
                    disabled: !this.data.enabled || (c && c.locked) || this.busy[o.control],
                    onclick: function () { self.send(c, o.value, { set_back: true, rid: requestId() }); } }),
                el('button', { type: 'button', class: 'apc-set ghost', 'data-f': 'keep-' + o.control, text: o.keep,
                    disabled: this.busy[o.control], onclick: function () { self.keep(o); } }),
            ]),
        ]);
    };

    Section.prototype.ctl = function (c) {
        var box = el('div', { class: 'apc-ctl', 'data-control': c.name }, [el('div', { class: 'apc-lbl', id: 'apc-l-' + this.data.key + '-' + c.name, text: c.label })]);
        if (this.data.readonly) return this.result(c, box);  // a connector appliance: its app's page sends
        if (c.type === 'enum') this.mode(c, box);
        else if (c.type === 'num') this.temp(c, box);
        else this.toggle(c, box);
        if (c.budget && this.data.enabled) box.appendChild(note('info', { text: c.budget }));
        this.act(c, box);
        return this.result(c, box);
    };

    Section.prototype.result = function (c, box) {
        var cmd = c.command;
        if (cmd && !(this.stage[c.name] && cmd.final)) {
            box.appendChild(el('div', { class: 'apc-resrow' }, [el('div', { class: 'apc-res t-' + cmd.tone + (cmd.mark === 'outline' ? ' m-outline' : ''), role: 'status' }, [
                icon('apc-i-' + cmd.tone),
                el('div', null, [el('b', { text: cmd.words }), cmd.detail ? el('span', null, [cmd.detail,
                    // §13.6: "Confirmed by <App> · 2:05 PM" on the wall; the time is dropped on phones (CSS).
                    cmd.detail_time ? el('span', { class: 'apc-at', text: ' · ' + cmd.detail_time }) : null]) : null]),
            ])]));
        }
        return box;
    };

    Section.prototype.mode = function (c, box) {
        var self = this, shown = this.shown(c), staged = this.staged(c), usable = this.usable(c);
        var lbl = 'apc-l-' + this.data.key + '-' + c.name;
        var seg = el('div', { class: 'apc-seg', role: 'radiogroup', 'aria-labelledby': lbl });
        var radio = el('div', { class: 'apc-radio', role: 'radiogroup', 'aria-labelledby': lbl });
        c.options.forEach(function (o) {
            var cls = (o.value === c.reported ? 'rep' : '') + (staged && o.value === shown ? ' stg' : '');
            var pick = function () { self.pick(c, o.value); };
            seg.appendChild(el('button', { type: 'button', role: 'radio', class: cls, 'data-f': 'seg-' + c.name + '-' + o.value,
                'aria-checked': String(o.value === shown), disabled: !usable, onclick: pick, text: o.label }));
            radio.appendChild(el('button', { type: 'button', role: 'radio', class: cls, 'data-f': 'rad-' + c.name + '-' + o.value,
                'aria-checked': String(o.value === shown), disabled: !usable, onclick: pick }, [
                el('i'), el('div', null, [o.label, o.value === shown && o.line ? el('small', { text: o.line }) : null]),
            ]));
        });
        box.appendChild(seg);
        box.appendChild(radio);
        var line = (c.options.filter(function (o) { return o.value === shown; })[0] || {}).line;
        if (line) box.appendChild(el('div', { class: 'apc-sub apc-seg-only', text: line }));
    };

    Section.prototype.temp = function (c, box) {
        var self = this, v = this.shown(c), g = c.grid, usable = this.usable(c) && g && v !== null;
        var down = usable ? gridDown(g, v) : null, up = usable ? gridUp(g, v) : null;
        box.appendChild(el('div', { class: 'apc-step' }, [
            el('button', { type: 'button', 'aria-label': 'Lower', 'data-f': 'down-' + c.name, text: '−',
                disabled: down === null, onclick: function () { self.pick(c, down); } }),
            el('div', { class: 'apc-val' + (this.staged(c) ? ' stg' : ''), role: 'status', 'aria-label': tempSpoken(c, v),
                text: tempText(c, v) }),
            el('button', { type: 'button', 'aria-label': 'Higher', 'data-f': 'up-' + c.name, text: '+',
                disabled: up === null, onclick: function () { self.pick(c, up); } }),
        ]));
        if (usable && down === null) box.appendChild(el('div', { class: 'apc-sub', text: 'Lowest: ' + tempText(c, g.lo) }));
        else if (usable && up === null) box.appendChild(el('div', { class: 'apc-sub', text: 'Highest: ' + tempText(c, g.hi) }));
        if (c.scald && v !== null && v > c.scald_c + EPS) {
            box.appendChild(el('div', { class: 'apc-fact' }, [icon('apc-i-amber'), c.scald]));
        }
    };

    Section.prototype.toggle = function (c, box) {
        var self = this, v = this.shown(c), staged = this.staged(c), on = !!v;
        if (v === null || v === undefined) {  // no reading: a neutral track, no knob, "—" (UX)
            box.appendChild(el('button', { type: 'button', role: 'switch', 'aria-checked': 'false', 'data-f': 'sw-' + c.name,
                'aria-label': c.label + ': no reading', class: 'apc-sw none', disabled: true }, [el('i'), el('span', { text: '—' })]));
            return;
        }
        box.appendChild(el('button', { type: 'button', role: 'switch', 'aria-checked': String(on), 'data-f': 'sw-' + c.name,
            'aria-labelledby': 'apc-l-' + this.data.key + '-' + c.name,
            class: 'apc-sw' + (on ? ' on' : '') + (staged ? ' stg' : ''), disabled: !this.usable(c),
            onclick: function () { self.pick(c, !on); } },
            [el('i'), el('span', { text: (on ? 'On' : 'Off') + (staged ? ' (not set yet)' : '') })]));
        // Staged: what it reads now stays in view until Set (UX).
        if (staged) box.appendChild(el('div', { class: 'apc-sub', text: 'Now ' + c.reported_text }));
    };

    Section.prototype.act = function (c, box) {
        var st = this.stage[c.name], self = this;
        if (!st || !this.usable(c)) return;
        var warn = (this.data.warn_on || []).some(function (w) { return w[0] === c.name && w[1] === st.value; });
        if (warn && this.data.stay) box.appendChild(note('warn', { text: this.data.stay }));
        var main;
        if (c.cap) {
            main = el('button', { type: 'button', class: 'apc-set', disabled: true, text: c.cap, 'data-short': c.cap_short });
        } else if (c.budget) {
            main = el('button', { type: 'button', class: 'apc-set ghost', 'data-f': 'force-' + c.name, text: 'Send anyway',
                disabled: this.confirm === c.name, onclick: function () { self.ask(c); } });
        } else {
            main = el('button', { type: 'button', class: 'apc-set', 'data-f': 'set-' + c.name, text: setLabel(c, st.value),
                'data-short': 'Set', onclick: function () { self.send(c, st.value, { rid: st.rid }); } });
        }
        box.appendChild(el('div', { class: 'apc-act' }, [main,
            el('button', { type: 'button', class: 'apc-txt', 'data-f': 'cancel-' + c.name, text: 'Cancel',
                onclick: function () { delete self.stage[c.name]; self.confirm = null; self.render(); } })]));
        if (this.confirm === c.name && !window.matchMedia(PHONE).matches) {
            var pop = el('div', { class: 'apc-pop', role: 'dialog', 'aria-label': 'Send anyway?' }, [
                el('p', { text: this.data.force_text }),
                el('div', { class: 'apc-act' }, [
                    el('button', { type: 'button', class: 'apc-set', 'data-f': 'pop-send-' + c.name, text: 'Send anyway',
                        onclick: function () { self.confirm = null; self.send(c, st.value, { force: true, rid: st.rid }); } }),
                    el('button', { type: 'button', class: 'apc-set ghost', 'data-f': 'pop-wait-' + c.name, text: 'Wait',
                        onclick: function () { self.wait(c); } }),
                ]),
            ]);
            pop.addEventListener('keydown', function (e) { if (e.key === 'Escape') { e.preventDefault(); self.wait(c); } });
            box.appendChild(pop);
        }
    };

    // -- Send anyway: a popover on the wall screen, a modal bottom sheet on a phone (UX 14) -----------
    Section.prototype.ask = function (c) {
        var self = this, st = this.stage[c.name];
        this.confirm = c.name;
        if (!window.matchMedia(PHONE).matches) {
            this.render();
            var w = this.root.querySelector('[data-f="pop-wait-' + c.name + '"]');
            if (w) w.focus({ preventScroll: true });
            return;
        }
        this.render();
        var answered = false;
        var dlg = el('dialog', { class: 'apc-sheet', 'aria-label': 'Send anyway?' }, [
            el('p', { text: this.data.force_text }),
            el('div', { class: 'apc-act' }, [
                el('button', { type: 'button', class: 'apc-set', text: 'Send anyway', onclick: function () {
                    answered = true; dlg.close(); self.confirm = null; self.send(c, st.value, { force: true, rid: st.rid });
                } }),
                el('button', { type: 'button', class: 'apc-set ghost', text: 'Wait', onclick: function () { dlg.close(); } }),
            ]),
        ]);
        // Esc (the cancel event) and a tap on the backdrop (the dialog itself) mean Wait.
        dlg.addEventListener('click', function (e) { if (e.target === dlg) dlg.close(); });
        dlg.addEventListener('close', function () {
            dlg.remove();
            if (!answered) self.wait(c);
        });
        document.body.appendChild(dlg);
        dlg.showModal();
        dlg.querySelectorAll('button')[1].focus();
    };

    Section.prototype.wait = function (c) {
        this.confirm = null;
        this.render();
        var b = this.root.querySelector('[data-f="force-' + c.name + '"]');
        if (b) b.focus({ preventScroll: true });
    };

    // -- sending ---------------------------------------------------------------------------------------
    Section.prototype.send = function (c, value, opts) {
        var self = this;
        if (!c || this.busy[c.name]) return;
        this.busy[c.name] = true;
        this.render();
        post(this.data.urls.send, { control: c.name, value: value, request_id: opts.rid, force: !!opts.force,
                                    set_back: !!opts.set_back })
            .then(function (j) {
                delete self.busy[c.name];
                delete self.stage[c.name];
                var cmd = j.command;
                if (cmd && cmd.command_id) self.seen[cmd.command_id] = cmd.final;
                if (cmd && cmd.final) self.toast(c, cmd);
                self.raw = '';
                self.update(j.controls);
                self.schedule();
            })
            .catch(function () {
                // The stage keeps its request id: trying again can't make a second command.
                delete self.busy[c.name];
                self.render();
                if (window.bdh && window.bdh.toast) window.bdh.toast("Couldn't reach the hub. Try again.", 'error');
            });
    };

    Section.prototype.keep = function (o) {
        var self = this, control = o.control;
        this.busy[control] = true;
        this.render();
        // The override this banner showed: if another screen acted first, the hub changes nothing.
        post(this.data.urls.keep, { control: control, override: o.id, reported: o.reported })
            .then(function (j) { delete self.busy[control]; self.raw = ''; self.update(j.controls); })
            .catch(function () {
                delete self.busy[control];
                self.render();
                if (window.bdh && window.bdh.toast) window.bdh.toast("Couldn't reach the hub. Try again.", 'error');
            });
    };

    // -- Changes: Show more ----------------------------------------------------------------------------
    function changeRow(r) {
        var res = el('span', { class: 'apc-r t-' + r.tone }, [icon('apc-i-' + r.tone), r.words]);
        var what = el('td', null, [r.what, r.forced ? ' ' : null, r.forced ? el('span', { class: 'apc-tag', text: 'sent anyway' }) : null]);
        return el('tr', null, [el('td', { text: r.when }), what, el('td', { text: r.who }), el('td', null, [res])]);
    }
    function changeCard(r) {
        var res = el('span', { class: 'apc-r t-' + r.tone }, [icon('apc-i-' + r.tone), r.words]);
        return el('div', { class: 'c' }, [el('div', { class: 'w', text: r.when + ' · ' + r.who }),
            el('div', null, [r.what, r.forced ? ' ' : null, r.forced ? el('span', { class: 'apc-tag', text: 'sent anyway' }) : null]), res]);
    }
    function more(btn) {
        var box = btn.closest('.apc-chg'), offset = +btn.getAttribute('data-offset');
        btn.disabled = true;
        fetch(box.getAttribute('data-changes') + '?offset=' + offset, { credentials: 'same-origin' })
            .then(function (r) { return r.ok ? r.json() : Promise.reject(r.status); })
            .then(function (j) {
                var body = box.querySelector('tbody'), cards = box.querySelector('.apc-chg-c');
                j.rows.forEach(function (r) { body.appendChild(changeRow(r)); cards.appendChild(changeCard(r)); });
                btn.setAttribute('data-offset', offset + j.rows.length);
                btn.disabled = false;
                if (!j.more) btn.remove();
            })
            .catch(function () { btn.disabled = false; });
    }

    function start() {
        document.querySelectorAll('[data-apc]').forEach(function (root) { root._apc = new Section(root); });
        document.querySelectorAll('.apc-more').forEach(function (b) {
            b.addEventListener('click', function () { more(b); });
        });
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
    else start();
})();
