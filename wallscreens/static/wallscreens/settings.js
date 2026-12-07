/* Settings -> Wall screens: the screens list (refreshed every 5 s), sign in
   (a blue hold) and out (a tap), Edit (rename, remove with a red hold), and
   setting up the screen this page is on. Wording: design-ux.md. */
(function () {
    'use strict';
    var card = document.getElementById('wsc');
    if (!card) return;
    var list = document.getElementById('wsc-rows');
    var empty = document.getElementById('wsc-empty');
    var stale = document.getElementById('wsc-stale');
    var csrf = card.querySelector('input[name=csrfmiddlewaretoken]').value;
    var me = card.dataset.me;
    var base = card.dataset.base;
    var phone = window.matchMedia('(max-width: 760px)');

    function toast(text, tone) { if (window.BDHUi) BDHUi.toast(text, tone ? { tone: tone } : {}); }

    function post(url, data) {
        var body = new URLSearchParams(data || {});
        return fetch(url, {
            method: 'POST', credentials: 'same-origin', body: body,
            headers: { 'X-CSRFToken': csrf, 'Accept': 'application/json' },
        }).then(hubReply).then(function (res) {
            // _status 200 only for the hub's own ok: a signed-out session's sign-in page is 0.
            var j = res.d || {};
            j._status = res.ok ? 200 : (res.d && res.status !== 200 ? res.status : 0);
            j._redirected = res.signedOut;   // signed out: the hub didn't act (res.sub says "Sign in again.")
            j._sub = res.sub;
            return j;
        });
    }
    function get(url) {
        // Not a hold's result (hubReply guard): the rows poll; a signed-out reply isn't JSON and throws.
        return fetch(url, { credentials: 'same-origin', headers: { 'Accept': 'application/json' }, cache: 'no-store' })
            .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); });
    }
    function url(id, act) { return base + encodeURIComponent(id) + '/' + act + '/'; }

    // ---- Rows ------------------------------------------------------------------------------

    var rows = {};   // id -> controller

    function el(tag, cls, text) {
        var e = document.createElement(tag);
        if (cls) e.className = cls;
        if (text != null) e.textContent = text;
        return e;
    }

    // A 1.5 s compact hold (the shared bdh/hold.js), the same markup as _row.html.
    function holdBtn(cls, act, label, pending, danger) {
        var b = el('button', 'bdh-hold ' + cls);
        b.type = 'button';
        b.dataset.act = act;
        b.setAttribute('data-bdh-hold', '');
        b.setAttribute('data-hold-variant', 'compact');
        b.setAttribute('data-hold-ms', '1500');
        b.setAttribute('data-hold-pending', pending);
        if (danger) b.setAttribute('data-hold-tone', 'danger');
        b.appendChild(el('span', 'lbl', label));
        return b;
    }

    // A row the page didn't render (a screen set up since): the same structure as _row.html.
    function build(r) {
        var row = el('div', 'hst-row scr');
        row.dataset.id = r.id;
        var ico = el('span', 'ico');
        ico.setAttribute('aria-hidden', 'true');
        ico.innerHTML = '<i class="fas fa-desktop"></i>';
        var lbl = el('div', 'lbl');
        var b = el('b');
        var nm = el('span', null, r.name); nm.setAttribute('data-name', '');
        b.appendChild(nm);
        if (r.this) b.appendChild(el('span', 'tag', 'This screen'));
        var st = el('span', 'state'); st.setAttribute('data-state', '');
        st.appendChild(el('span', 'dot'));
        var tx = el('span'); tx.setAttribute('data-text', ''); st.appendChild(tx);
        var meta = el('span', 'meta'); meta.setAttribute('data-meta', '');
        var res = el('span', 'res-line'); res.setAttribute('data-res', '');
        [b, st, meta, res].forEach(function (x) { lbl.appendChild(x); });
        var ctl = el('div', 'ctl');
        var edit = el('button', 'wsc-edit', 'Edit');
        edit.type = 'button'; edit.dataset.act = 'edit'; edit.setAttribute('aria-expanded', 'false');
        ctl.appendChild(edit);
        var panel = el('div', 'wsc-panel'); panel.setAttribute('data-panel', ''); panel.hidden = true;
        var pn = el('div', 'wsc-panel-name');
        var lab = el('label', null, 'Name'); lab.htmlFor = 'wsc-n-' + r.id;
        var inp = el('input', 'hst-in'); inp.id = lab.htmlFor; inp.maxLength = 40; inp.value = r.name;
        inp.autocomplete = 'off'; inp.setAttribute('data-rename', '');
        var nl = el('div', 'wsc-name-line');
        var save = el('button', 'hst-btn', 'Save name'); save.type = 'button'; save.dataset.act = 'save';
        save.disabled = true;
        nl.appendChild(inp); nl.appendChild(save);
        pn.appendChild(lab); pn.appendChild(nl);
        var div = el('hr', 'wsc-panel-div');
        var say = el('p', 'wsc-panel-say'); say.setAttribute('data-say', '');
        var acts = el('div', 'wsc-panel-acts');
        var back = el('button', 'hst-btn ghost', 'Back'); back.type = 'button'; back.dataset.act = 'back';
        var rm = holdBtn('wsc-remove', 'remove', 'Remove ' + r.name, 'Removing\u2026', true);
        acts.appendChild(back); acts.appendChild(rm);
        [pn, div, say, acts].forEach(function (x) { panel.appendChild(x); });
        [ico, lbl, ctl, panel].forEach(function (x) { row.appendChild(x); });
        return row;
    }

    // Until the pointer leaves it, a button that took the place of the one pressed has no hover look.
    function noHover(btn) {
        btn.classList.add('wsc-nohover');
        btn.addEventListener('pointerleave', function () { btn.classList.remove('wsc-nohover'); }, { once: true });
    }

    var FAILED = 'The screen hit an error and stayed in the guest view. Try again.';

    function Row(node) {
        var self = this;
        this.node = node;
        this.id = node.dataset.id;
        this.r = { id: this.id, name: node.dataset.name || node.querySelector('[data-name]').textContent,
            signed_in: node.dataset['in'] === '1', online: node.dataset.online === '1' };
        this.busy = false;
        this.ctl = node.querySelector('.ctl');
        this.res = node.querySelector('[data-res]');
        this.panel = node.querySelector('[data-panel]');
        this.editBtn = node.querySelector('[data-act=edit]');
        this.nameIn = node.querySelector('[data-rename]');
        this.saveBtn = node.querySelector('[data-act=save]');
        this.removeBtn = node.querySelector('[data-act=remove]');
        this.editBtn.addEventListener('click', function () { self.openEdit(); });
        node.querySelector('[data-act=back]').addEventListener('click', function () { self.closeEdit(); });
        this.nameIn.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); self.rename(); } });
        this.nameIn.addEventListener('input', function () { self.saveState(); });
        this.saveBtn.addEventListener('click', function () { self.rename(); });
        this.removeName = this.r.name;
        bdh.hold(this.removeBtn, function () { return self.remove(); });
        this.control(true);
    }

    Row.prototype.control = function (first) {
        // The sign-in hold or the sign-out button, whichever the state needs.
        var r = this.r;
        var want = r.signed_in ? 'out' : 'in';
        var cur = this.ctl.querySelector('[data-act=in],[data-act=out]');
        if (cur && cur.dataset.act === want) {
            if (want === 'in') {
                var off = !r.online;
                if (first || cur.disabled !== off) { cur.disabled = off; this.attachHold(cur); }
            } else if (first) {
                this.attachOut(cur);
            }
            return;
        }
        if (cur) cur.remove();
        var btn;
        // The button that replaces the one just pressed doesn't take on its hover look.
        if (want === 'out') {
            btn = el('button', 'hst-btn ghost wsc-out', 'Sign out');
            btn.type = 'button'; btn.dataset.act = 'out';
        } else {
            btn = holdBtn('wsc-hold', 'in', '', 'Signing in\u2026');
            btn.disabled = !r.online;
        }
        if (!first) noHover(btn);
        this.ctl.insertBefore(btn, this.editBtn);
        if (want === 'in') this.attachHold(btn); else this.attachOut(btn);
    };

    Row.prototype.attachHold = function (btn) {
        var self = this;
        // A disabled hold takes no press (bdh/hold.js); it says why.
        bdh.hold.label(btn, btn.disabled ? 'Offline' : 'Sign in as ' + me);
        bdh.hold(btn, btn.disabled ? null : function () { return self.signIn(); });
    };

    Row.prototype.attachOut = function (btn) {
        var self = this;
        if (btn._wsc) return;
        btn._wsc = true;
        btn.addEventListener('click', function () { self.signOut(btn); });
    };

    // The hold shows "Signing in…" while this runs, then its outcome, then goes back to idle.
    Row.prototype.signIn = function () {
        var self = this, name = this.r.name;
        this.busy = true;
        this.res.textContent = '';
        return new Promise(function (resolve) {
            function done(state, line, toastText, tone) {
                var ms = state === 'ok' ? 3000 : 5000;
                self.res.textContent = line || '';
                if (toastText) toast(toastText, tone);
                resolve({ state: state, label: state === 'ok' ? 'Signed in' : 'Not signed in as ' + me, reset: ms });
                refresh();   // the row's state lines catch up with the outcome now
                setTimeout(function () { self.busy = false; refresh(); }, ms);
            }
            function settle(j) {
                switch (j.state) {
                case 'pending':
                    setTimeout(function () {
                        get(card.dataset.op.replace('OP', encodeURIComponent(j.op))).then(settle, function () {
                            // Lost the hub: the hub cancels the grant itself, so the screen ends up as the list shows.
                            done('err', 'Couldn\u2019t reach the hub. The list shows what happened.', null);
                        });
                    }, 1000);
                    return;
                case 'redeemed':
                    done('ok', '', (j.name || name) + ' is signed in as ' + (j.as || me), 'success');
                    return;
                case 'no_reply':
                    done('err', 'No reply from the screen. Tap it to wake it, then try again.',
                        (j.name || name) + ' didn\u2019t answer. It\u2019s still in the guest view.', 'error');
                    return;
                case 'offline':
                    done('err', 'The screen went offline.', null);
                    return;
                case 'already':
                    done('err', 'It\u2019s already signed in as ' + (j.already || 'someone else') + '.', null);
                    return;
                default:
                    done('err', FAILED, null);
                }
            }
            post(url(self.id, 'sign-in')).then(function (j) {
                if (j._status !== 200) { done('err', j._redirected ? j._sub : FAILED, null); return; }
                settle(j);
            }, function () { done('err', 'Couldn\u2019t reach the hub. Try again.', null); });
        });
    };

    Row.prototype.signOut = function (btn) {
        var self = this;
        btn.disabled = true;
        this.busy = true;
        this.res.textContent = '';
        var mine = card.dataset['this'] === this.id;
        post(url(this.id, 'sign-out')).then(function (j) {
            self.busy = false;
            btn.disabled = false;
            if (j._status !== 200) { toast('Couldn\u2019t sign ' + self.r.name + ' out. Try again.', 'error'); return; }
            if (mine) {
                // This page's own session just ended: the screen shows the guest view.
                BDHUi.toast('Signed out. This screen shows the guest view.', { afterReload: true });
                location.assign('/');
                return;
            }
            toast(j.online ? j.name + ' is signed out'
                : j.name + ' is signed out. It shows the guest view when it\u2019s back on.', 'success');
            refresh();
        }, function () {
            self.busy = false;
            btn.disabled = false;
            toast('Couldn\u2019t reach the hub. Try again.', 'error');
        });
    };

    Row.prototype.sayRemove = function () {
        var n = this.r.name;
        this.panel.querySelector('[data-say]').textContent = n + ' leaves this list and can\u2019t be signed in from here. '
            + 'Set it up again at the screen itself.' + (this.r.signed_in ? ' It signs out now.' : '');
        // Only when the name changed: changing a hold's label cancels a hold in progress.
        if (this.removeName !== n) {
            this.removeName = n;
            bdh.hold.label(this.removeBtn, 'Remove ' + n);
        }
    };

    Row.prototype.saveState = function () {
        var name = this.nameIn.value.trim();
        this.saveBtn.disabled = !name || name === this.r.name || this.renaming === name;
    };

    Row.prototype.openEdit = function () {
        this.panel.hidden = false;
        this.editBtn.setAttribute('aria-expanded', 'true');
        this.nameIn.value = this.r.name;
        this.saveState();
        this.sayRemove();
        this.nameIn.focus();
    };

    Row.prototype.closeEdit = function () {
        this.rename();
        this.panel.hidden = true;   // hiding it cancels a hold in progress (bdh/hold.js)
        this.editBtn.setAttribute('aria-expanded', 'false');
        this.editBtn.focus();
    };

    Row.prototype.rename = function () {
        var self = this;
        var name = this.nameIn.value.trim();
        if (!name || name === this.r.name || this.renaming === name) return;
        this.renaming = name;
        this.saveState();
        post(url(this.id, 'rename'), { name: name }).then(function (j) {
            self.renaming = null;
            if (j._status !== 200) { toast(j.error || 'Couldn\u2019t rename it. Try again.', 'error'); self.saveState(); return; }
            self.update(Object.assign({}, self.r, { name: j.name }));
            self.saveState();
            toast('Saved \u2713');
        }, function () { self.renaming = null; self.saveState(); toast('Couldn\u2019t reach the hub. Try again.', 'error'); });
    };

    // The hold shows "Removing…", then the outcome. A lost reply may still have removed it.
    Row.prototype.remove = function () {
        var self = this, mine = card.dataset['this'] === this.id;
        return post(url(this.id, 'remove')).then(function (j) {
            if (j._redirected) return { state: 'err', label: 'Not removed', sub: j._sub, reset: 5000 };
            if (j._status !== 200) return { state: 'err', label: 'Not removed', reset: 5000 };
            var text = j.was_in ? j.name + ' is removed and signed out' : j.name + ' is removed';
            if (mine) {
                BDHUi.toast(text, { tone: 'success', afterReload: true });
                location.assign(j.was_in ? '/' : location.pathname);
                return new Promise(function () {});   // stays "Removing…" until the page goes
            }
            toast(text, 'success');
            self.drop();
            return 'ok';
        }, function () {
            toast('No reply from the hub. It may have been removed. Reload the page to check.', 'warning');
            refresh();
            return { state: 'maybe', label: 'No reply', reset: 5000 };
        });
    };

    Row.prototype.drop = function () {
        this.node.remove();
        delete rows[this.id];
        empty.hidden = Object.keys(rows).length > 0;
    };

    Row.prototype.update = function (r) {
        var n = this.node;
        this.r = r;
        n.dataset.name = r.name;
        n.classList.toggle('offline', !r.online);
        n.querySelector('[data-name]').textContent = r.name;
        // The state lines are always live (an outcome like "went offline" must agree with them);
        // only the button keeps showing the outcome until it's done.
        var st = n.querySelector('[data-state]');
        st.className = 'state st-' + r.state;
        n.querySelector('[data-text]').textContent = r.text;
        n.querySelector('[data-meta]').textContent = r.meta;
        if (this.busy) return;
        if (!this.panel.hidden) this.sayRemove();
        this.control();
    };

    // base.html loads the shared hold (bdh/hold.js) after this page's own scripts.
    function start() {
        Array.prototype.forEach.call(list.querySelectorAll('.scr[data-id]'), function (node) {
            rows[node.dataset.id] = new Row(node);
        });
        timer = setTimeout(refresh, 5000);
    }

    function apply(data) {
        var seen = {};
        data.rows.forEach(function (r, i) {
            seen[r.id] = true;
            var c = rows[r.id];
            if (!c) {
                var node = build(r);
                node.dataset['in'] = r.signed_in ? '1' : '';
                node.dataset.online = r.online ? '1' : '';
                node.dataset.name = r.name;
                list.insertBefore(node, list.children[i] || null);
                c = rows[r.id] = new Row(node);
            }
            c.update(r);
        });
        Object.keys(rows).forEach(function (id) { if (!seen[id] && !rows[id].busy) rows[id].drop(); });
        empty.hidden = data.rows.length > 0;
    }

    var timer = null;
    function refresh() {
        clearTimeout(timer);
        if (document.hidden) return;
        get(card.dataset.rows).then(function (data) {
            stale.hidden = true;
            apply(data);
        }, function () {
            stale.hidden = false;   // rows keep full contrast (UI rule 18)
        }).then(function () { timer = setTimeout(refresh, 5000); });
    }
    document.addEventListener('visibilitychange', function () { if (!document.hidden) refresh(); });
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();

    // ---- Set up this screen -------------------------------------------------------------------

    var setup = document.getElementById('wsc-setup');
    if (setup) {
        var bridge = null;
        var go = document.getElementById('wsc-setup-go');
        var nameIn = document.getElementById('wsc-setup-name');
        var line = setup.querySelector('[data-res]');
        // base.html loads wallscreen.js after this page's own scripts: look for it once the page is parsed.
        // The row shows once the kiosk app has offered this page its bridge (never on a phone).
        var offer = function () {
            bridge = window.BDHWallScreen;
            if (!bridge) return;
            bridge.whenReady(function () { if (bridge.canEnrol() && !phone.matches) setup.hidden = false; });
        };
        if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', offer); else offer();
        var working = false;
        var ready = function () { go.disabled = working || !nameIn.value.trim(); };
        nameIn.addEventListener('input', ready);
        nameIn.addEventListener('keydown', function (e) { if (e.key === 'Enter' && !go.disabled) { e.preventDefault(); go.click(); } });
        ready();
        go.addEventListener('click', function () {
            var name = nameIn.value.trim();
            if (!name || working) return;
            working = true;
            ready();
            line.textContent = '';
            post(card.dataset.enrol, { name: name }).then(function (j) {
                if (j._status !== 200 || !j.code) throw new Error(j.error || 'refused');
                return bridge.enrol(j.code, csrf).then(function (r) {
                    if (!r || r.ok !== true) throw new Error(r && r.error === 'timeout' ? 'timeout' : 'failed');
                    BDHUi.toast((r.name || j.name) + ' can now be signed in from Settings', { tone: 'success', afterReload: true });
                    location.reload();
                });
            }).catch(function (e) {
                working = false;
                ready();
                var noReply = !!(e && e.message === 'timeout');
                // No reply is unknown, not a failure: amber like the other "No reply" states.
                line.classList.toggle('is-warn', noReply);
                line.textContent = noReply
                    ? 'No reply from the screen\u2019s app. Reload the page to check if it\u2019s set up.'
                    : 'Couldn\u2019t set up this screen. Try again.';
            });
        });
    }

    // ---- Admin stays --------------------------------------------------------------------------

    var on = document.getElementById('wsc-on');
    var as = document.getElementById('wsc-as');
    if (on && as) {
        on.addEventListener('change', function () {
            as.disabled = !on.checked;
            document.getElementById('wsc-as-l').classList.toggle('dis', !on.checked);
        });
    }
})();
