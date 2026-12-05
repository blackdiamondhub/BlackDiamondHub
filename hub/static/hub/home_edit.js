/* Press and hold a tile to edit the home screen (admins only; guests never load this).

   - Hold a tile 500 ms: its menu (size, edit home screen, quick actions, app
     settings, uninstall). Keep holding (12 px or 1.2 s): edit mode with the
     tile picked up.
   - Edit mode: the tiles wiggle; drag to move (the others slide aside), tap
     for size or Move to section. Done, a tap on empty space or 60 s idle
     saves; Cancel/Esc discards (asking first if anything changed).
   - Sections: in edit mode tap a section's name to rename it in place, add
     one with + New section, and remove an empty one you made. Empty sections
     show only in edit mode. Hold a section's name outside edit mode for its
     menu. The rules (names, at most 12, built-ins stay) are hub/sections.py's;
     the server checks them again.
   - Saves go to the one hub-wide layout against the revision the page was
     drawn from; the server answers 409 with what it has now if it changed.
   - A pop-up (bdh:alert-show) ends editing at once and saves without asking;
     if that fails the page reloads to the saved layout after the pop-up.
   - Losing admin rights mid-edit drops the changes and reloads the page.

   window.hubEdit = {active(), busy(), statusSeen(status), requestReload(), debug} */
(function () {
    'use strict';
    var dataEl = document.getElementById('hub-edit-data');
    var CFG = dataEl && JSON.parse(dataEl.textContent);
    if (!CFG) return;

    var HOLD_MS = 500, KEEP_MS = 1200, CANCEL_PX = 10, PICK_PX = 12, IDLE_MS = 60000;
    var SAVE_TIMEOUT_MS = 10000, VERIFY_TIMEOUT_MS = 5000, RELOAD_BOUND_MS = 30000, ALERT_HOLD_MS = 30000;
    var FLIP_MS = 200, REORDER_MS = 150, PILL_MS = 400, CLICK_EAT_MS = 400, FRAME_BUDGET_MS = 32;
    var SIZE_NAMES = { s: 'Small', m: 'Medium', l: 'Large' };
    var T = {
        edit: 'Edit home screen', size: 'Size', quick: 'Quick actions', uninstallRow: 'Uninstall app',
        tip: 'Tip: keep holding a tile to start moving tiles.',
        barTitle: 'Editing the home screen',
        barLong: 'Drag tiles to move them. Tap a tile or a section name to change it.',
        barShort: 'Drag to move. Tap a tile or a name to change it.',
        empty: 'Drag apps here',
        emptyBuiltin: 'New apps go here, so this section stays.',
        emptyMine: 'Or tap an app and pick ', moveRow: 'Move to section',
        newSection: 'New section', removeSection: 'Remove section', renameSection: 'Rename section',
        sectionName: 'Section name', keepName: 'Keep this name', back: 'Back', hereNow: 'Here now',
        headTip: 'Tip: in edit mode, tap a section name to rename it.',
        blank: 'Give this section a name.',
        tooMany: 'There can be at most ' + (CFG.max_sections || 12) + ' sections.',
        atMost: 'At most ' + (CFG.max_sections || 12) + ' sections',
        keptDup: function (old, other) { return 'Kept the name \u201c' + old + '\u201d: there\u2019s already a section called \u201c' + other + '\u201d.'; },
        keptBlank: function (old) { return 'Kept the name \u201c' + old + '\u201d: a section needs a name.'; },
        discardTitle: 'Discard your changes?', discardBody: 'The home screen goes back to how it was.',
        keepEditing: 'Keep editing', discard: 'Discard',
        notSaved: 'Your home screen changes weren\u2019t saved.',
        notSaved409: 'Your home screen changes weren\u2019t saved because it was changed somewhere else.',
        saved: 'Home screen saved',
        saveFailed: 'Couldn\u2019t save. Check the connection and tap Done again.',
        conflictTitle: 'The home screen was changed somewhere else',
        conflictBody: 'It was changed on another screen or in Settings while you were editing. Keep your layout to replace those changes, or use the new one and lose yours.',
        conflictGroupsBody: 'Its sections were changed somewhere else while you were editing, so your changes can\u2019t be saved. Use the new layout and make them again.',
        useNew: 'Use the new layout', keepMine: 'Keep my layout',
        sizeConflict: 'The home screen was changed somewhere else. Try again.',
    };
    function dupText(name) { return 'There\u2019s already a section called \u201c' + name + '\u201d.'; }
    var BUILTIN = CFG.builtin || ['mountain', 'lodge', 'more'];
    var MAX_SECTIONS = CFG.max_sections || 12, MAX_NAME = CFG.max_name || 40;

    var body = document.body;
    var view = document.getElementById('hub-view');
    var sections = document.getElementById('hub-sections');
    var phoneMenu = window.matchMedia('(max-width: 600px)');
    var narrow = window.matchMedia('(max-width: 1100px)');
    var reduced = window.matchMedia('(prefers-reduced-motion: reduce)');

    var base = { rev: CFG.rev, known: CFG.known, layout: CFG.layout };
    // Tiles any saved layout has had (a page tile that leaves the layout was
    // removed), and the layout's tiles this page left out when it was drawn.
    var everSaved = {}, undrawn = {};
    function noteLayout(layout) {
        (layout ? layout.groups : []).forEach(function (g) { g.tiles.forEach(function (t) { everSaved[t.id] = 1; }); });
    }
    var gen = 0, dead = false;
    // Which draft's result may still change the screen: bumped by every new
    // attended save and by every way into or out of edit mode.
    var epoch = 0;
    var editing = false, menu = null, sheet = null, drag = null, press = null, hold = null;
    var start = null, undo = [], idleTimer = null, bar = null, edges = null, removedNames = [];
    // The draft's sections in order ({key, title}); the server's until edit mode changes them.
    var secs = secsOf(base.layout), rename = null, addBtn = null;
    var debug = { holdPath: null, frameAvg: null, staticFallback: false, saves: 0 };

    function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }
    function el(tag, cls, text) {
        var e = document.createElement(tag);
        if (cls) e.className = cls;
        if (text) e.textContent = text;
        return e;
    }
    function icon(cls) { var i = el('i', cls); i.setAttribute('aria-hidden', 'true'); return i; }
    function alertOpen() { return !!(window.BDHAlerts && BDHAlerts.isOpen && BDHAlerts.isOpen()); }
    function toast(text, opts) { if (window.BDHUi) return BDHUi.toast(text, opts); }
    function cookie(name) {
        var m = document.cookie.match('(?:^|; )' + name + '=([^;]*)');
        if (m) return decodeURIComponent(m[1]);
        var input = document.querySelector('[name=csrfmiddlewaretoken]');
        return input ? input.value : '';
    }

    // --- Tiles and groups ---------------------------------------------------

    function cells() { return $$('.hub-pane .hub-cell[data-tile-id]'); }
    function cellOf(node) { return node && node.closest ? node.closest('.hub-cell[data-tile-id]') : null; }
    function cellById(id) { return cells().filter(function (c) { return c.getAttribute('data-tile-id') === id; })[0]; }
    function sizeOf(cell) { return cell.getAttribute('data-size'); }
    function paneKey(pane) { return pane.getAttribute('data-group'); }
    function gridOf(key) { var p = document.getElementById('hub-pane-' + key); return p && p.querySelector('.hub-tiles'); }
    function appOf(cell) {
        var plugin = cell.getAttribute('data-plugin') || '';
        var app = CFG.apps[plugin];
        var title = cell.querySelector('.hub-tile-title');
        if (cell.getAttribute('data-tile-id') === 'hub:lodge') return { name: 'Lodge status', lodge: true };
        return {
            plugin: plugin, lodge: false,
            name: (app && app.name) || (title ? title.textContent : plugin),
            info: app || {},
        };
    }
    function nameOfId(id) {
        var plugin = id.split(':')[0];
        return (CFG.apps[plugin] && CFG.apps[plugin].name) || plugin;
    }

    // The draft on screen, section by section: each section's key, name and tiles.
    function snapshot() {
        return secs.map(function (g) {
            var grid = gridOf(g.key);
            var tiles = grid ? $$('.hub-cell[data-tile-id]:not(.he-drag), .he-ph', grid).map(function (c) {
                var cell = c.classList.contains('he-ph') ? drag.cell : c;
                return { id: cell.getAttribute('data-tile-id'), size: sizeOf(cell) };
            }) : [];
            return { key: g.key, title: g.title, tiles: tiles };
        });
    }
    function same(a, b) { return JSON.stringify(a) === JSON.stringify(b); }
    function secsOf(layout) { return layout.groups.map(function (g) { return { key: g.key, title: g.title }; }); }
    function builtin(key) { return BUILTIN.indexOf(key) >= 0; }
    // Names compare the way the server does (hub/sections.py): whitespace tidied, ignoring case.
    function tidy(s) { return String(s || '').replace(/\s+/g, ' ').trim(); }
    function sameName(a, b) { return tidy(a).toLowerCase() === tidy(b).toLowerCase(); }
    function secByKey(key) { return secs.filter(function (g) { return g.key === key; })[0]; }

    // The draft to save: what's on screen, plus the layout's tiles this page
    // doesn't draw (another mode's, a hidden lodge card) at their old index in
    // the section with the same key. A removed section's undrawn tiles go back
    // to their default section (the server puts unplaced tiles there).
    function draftGroups(layout) {
        layout = layout || base.layout;
        var shown = snapshot();
        var onPage = {}, theirs = {};
        shown.forEach(function (g) { g.tiles.forEach(function (t) { onPage[t.id] = 1; }); });
        layout.groups.forEach(function (g) { theirs[g.key] = g; });
        return shown.map(function (s) {
            var tiles = s.tiles.slice();
            (theirs[s.key] ? theirs[s.key].tiles : []).forEach(function (t, index) {
                if (!onPage[t.id]) tiles.splice(Math.min(index, tiles.length), 0, { id: t.id, size: t.size });
            });
            return { key: s.key, title: s.title, tiles: tiles };
        });
    }
    function shape(groups) {
        return groups.map(function (g) { return [g.key, g.title, g.tiles.map(function (t) { return [t.id, t.size]; })]; });
    }
    function tilesEqual(groups, layout) { return same(shape(groups), shape(layout.groups)); }
    // Mine onto the server's layout: tiles it no longer has are dropped, tiles
    // new to it go where it put them (or to my last section if I don't have
    // that one). Sections are matched by key.
    function rebase(groups, layout) {
        var theirs = {}, mine = {}, keys = {};
        layout.groups.forEach(function (g) { g.tiles.forEach(function (t) { theirs[t.id] = 1; }); });
        groups.forEach(function (g) { keys[g.key] = 1; g.tiles.forEach(function (t) { mine[t.id] = 1; }); });
        var out = groups.map(function (g) {
            return { key: g.key, title: g.title, tiles: g.tiles.filter(function (t) { return theirs[t.id]; }) };
        });
        layout.groups.forEach(function (g) {
            var into = keys[g.key] ? out.filter(function (o) { return o.key === g.key; })[0] : out[out.length - 1];
            g.tiles.forEach(function (t, index) {
                if (!mine[t.id]) into.tiles.splice(Math.min(index, into.tiles.length), 0, { id: t.id, size: t.size });
            });
        });
        return out;
    }

    function setSize(cell, size) {
        ['s', 'm', 'l'].forEach(function (s) { cell.classList.toggle('hub-tile-' + s, s === size); });
        cell.setAttribute('data-size', size);
        if (window.hubHome && cell.classList.contains('hub-tile')) hubHome.rerender(cell);
    }

    // Put the page in a snapshot's sections, order and sizes.
    function restore(snap) {
        closeRename(false);
        secs = secsOf({ groups: snap });
        flip(function () {
            syncPanes();
            snap.forEach(function (g) {
                var grid = gridOf(g.key);
                if (!grid) return;
                g.tiles.forEach(function (t) {
                    var cell = cellById(t.id);
                    if (!cell) return;
                    if (sizeOf(cell) !== t.size) setSize(cell, t.size);
                    grid.appendChild(cell);
                });
            });
            syncEmpties();
        });
        renderPills();
    }

    function titleOf(pane) {
        var h = pane.querySelector('h2');
        var t = h && h.querySelector('.hub-pane-title');
        if (!t && h) {
            // A pane drawn before section names were editable: wrap its name.
            t = el('span', 'hub-pane-title', h.firstChild && h.firstChild.nodeType === 3 ? h.firstChild.textContent.trim() : '');
            if (h.firstChild && h.firstChild.nodeType === 3) h.removeChild(h.firstChild);
            h.insertBefore(t, h.firstChild);
        }
        return t;
    }
    function setTitle(pane, title) {
        pane.setAttribute('data-label', title);
        var t = titleOf(pane);
        if (t && t.textContent !== title) t.textContent = title;
        if (t && editing) {
            t.setAttribute('aria-label', T.renameSection + ': ' + title);
            if (!t.querySelector('.he-pen')) t.appendChild(icon('fa-solid fa-pen he-pen'));
        }
    }
    // The section headings are buttons while editing: tap one to rename it.
    function decorate(pane, on) {
        var t = titleOf(pane);
        if (!t) return;
        if (on) {
            t.classList.add('he-ui');
            t.setAttribute('role', 'button');
            t.setAttribute('tabindex', '0');
            t.setAttribute('aria-label', T.renameSection + ': ' + pane.getAttribute('data-label'));
            if (!t.querySelector('.he-pen')) t.appendChild(icon('fa-solid fa-pen he-pen'));
        } else {
            t.classList.remove('he-ui');
            ['role', 'tabindex', 'aria-label'].forEach(function (a) { t.removeAttribute(a); });
            var pen = t.querySelector('.he-pen');
            if (pen) pen.remove();
        }
    }
    function makePane(g) {
        var pane = el('section', 'hub-pane hub-section-' + g.key);
        pane.id = 'hub-pane-' + g.key;
        pane.setAttribute('data-group', g.key);
        pane.setAttribute('data-label', g.title);
        pane.setAttribute('data-created', '');
        var h = el('h2');
        h.appendChild(el('span', 'hub-pane-title', g.title));
        pane.appendChild(h);
        pane.appendChild(el('div', 'hub-tiles'));
        return pane;
    }

    // The panes follow the draft's sections: one per section, in order, with
    // its name. While editing every one shows (tiles can go to empty ones);
    // a pane whose section is gone leaves the page.
    function syncPanes() {
        var want = {};
        secs.forEach(function (g) { want[g.key] = 1; });
        $$('.hub-pane[data-group]', sections).forEach(function (pane) {
            if (want[paneKey(pane)]) return;
            // Hidden tiles (a lodge card) aren't lost with their pane.
            var home = gridOf('lodge') || gridOf(secs[secs.length - 1].key);
            $$('.hub-cell[data-tile-id]', pane).forEach(function (c) { if (home && !pane.contains(home)) home.appendChild(c); });
            pane.remove();
        });
        var prev = null;
        secs.forEach(function (g) {
            var pane = document.getElementById('hub-pane-' + g.key) || makePane(g);
            var next = prev ? prev.nextElementSibling : sections.firstElementChild;
            if (pane !== next) sections.insertBefore(pane, next);
            setTitle(pane, g.title);
            if (editing) { pane.hidden = false; decorate(pane, true); }
            prev = pane;
        });
        if (addBtn) sections.appendChild(addBtn);
        syncEmpties();
    }
    function ensurePanes() { syncPanes(); }
    function visibleCells(grid) {
        return $$('.hub-cell[data-tile-id]:not([hidden]):not(.he-drag), .he-ph', grid);
    }
    // An empty section, while editing: a drop box. One a person made can be
    // removed from there; a built-in one can't (new apps land in it).
    function emptyBox(key) {
        var box = el('div', 'he-empty');
        box.setAttribute('data-key', key);
        box.appendChild(el('div', 'he-empty-title', T.empty));
        if (builtin(key)) {
            box.appendChild(el('div', 'he-empty-sub', T.emptyBuiltin));
            return box;
        }
        var sub = el('div', 'he-empty-sub', T.emptyMine);
        sub.appendChild(el('b', '', T.moveRow));
        sub.appendChild(document.createTextNode('.'));
        box.appendChild(sub);
        var rm = el('button', 'he-rm he-ui');
        rm.type = 'button';
        rm.appendChild(icon('fa-solid fa-trash-can'));
        rm.appendChild(el('span', '', T.removeSection));
        rm.addEventListener('click', function () { removeSection(key); });
        box.appendChild(rm);
        return box;
    }
    function syncEmpties() {
        $$('.hub-pane .hub-tiles').forEach(function (grid) {
            var empty = grid.querySelector('.he-empty');
            var want = editing && !visibleCells(grid).length;
            if (want && !empty) grid.appendChild(emptyBox(paneKey(grid.closest('.hub-pane'))));
            if (!want && empty) empty.remove();
        });
        $$('.he-rm').forEach(function (b) { b.disabled = locked(); });
    }
    // Out of edit mode: empty sections are kept (they're in the layout) but hidden.
    function tidyPanes() {
        $$('.he-empty').forEach(function (n) { n.remove(); });
        $$('.hub-pane').forEach(function (pane) {
            var has = $$('.hub-cell[data-tile-id]', pane).some(function (c) { return !c.classList.contains('hub-lodge'); });
            pane.hidden = !has;
            decorate(pane, false);
        });
        if (window.hubPanorama) hubPanorama.rebuild();
    }

    // Slide tiles from where they were to where a change puts them.
    function flip(mutate) {
        var list = cells().filter(function (c) { return !c.classList.contains('he-drag') && !c.hidden; });
        var first = list.map(function (c) { return c.getBoundingClientRect(); });
        mutate();
        // Measure the new places without any slide still running.
        list.forEach(function (c) { c.style.transition = 'none'; c.style.transform = ''; });
        var moved = [];
        list.forEach(function (c, i) {
            if (!c.isConnected) return;
            var r = c.getBoundingClientRect();
            var dx = first[i].left - r.left, dy = first[i].top - r.top;
            if (Math.abs(dx) < 1 && Math.abs(dy) < 1) { c.style.transition = ''; return; }
            c.style.transform = 'translate(' + dx + 'px,' + dy + 'px)';
            moved.push(c);
        });
        if (!moved.length) return;
        void body.offsetWidth;
        moved.forEach(function (c) {
            c.style.transition = 'transform ' + FLIP_MS + 'ms ease';
            c.style.transform = '';
            setTimeout(function () { if (!c.style.transform) c.style.transition = ''; }, FLIP_MS + 50);
        });
    }

    // --- Saving ---------------------------------------------------------------
    // One request in flight and at most one waiting (the newest draft). A
    // request outlives a timeout only as far as one check of what's saved.

    var saving = { inflight: null, queued: null };

    function adoptState(d) {
        base = { rev: d.rev, known: d.known, layout: d.layout };
        noteLayout(d.layout);
        (d.removed || []).forEach(function (id) {
            var cell = cellById(id);
            if (cell) cell.remove();
            removedNames.push(nameOfId(id));
        });
        if (d.removed && d.removed.length) syncEmpties();
    }
    function withRemoved(text) {
        if (!removedNames.length) return text;
        var extra = removedNames.map(function (n) { return n + ' was uninstalled, so it\u2019s no longer on the home screen.'; });
        removedNames = [];
        return text.replace(/\.?$/, '.') + ' ' + extra.join(' ');
    }

    function timed(url, opts, ms) {
        var ctrl = new AbortController();
        var timer = setTimeout(function () { ctrl.abort(); }, ms);
        opts.signal = ctrl.signal;
        opts.credentials = 'same-origin';
        var p = fetch(url, opts).then(function (r) {
            // A body that doesn't arrive (or isn't JSON) is unread, never an
            // empty answer: callers treat it as not knowing what happened.
            return r.json().then(function (d) {
                return { status: r.status, d: d && typeof d === 'object' ? d : {}, unread: !d || typeof d !== 'object' };
            }, function () { return { status: r.status, d: {}, unread: true }; });
        });
        p.abort = function () { ctrl.abort(); };
        p.then(function () { clearTimeout(timer); }, function () { clearTimeout(timer); });
        return p;
    }

    function verify(job) {
        // The POST timed out or broke: it may still have landed. Ask once.
        return timed(CFG.save_url, { method: 'GET' }, VERIFY_TIMEOUT_MS).then(function (res) {
            if (job.gen !== gen) return { kind: 'stale' };
            if (res.status === 403 && res.d.code === 'not_staff') { demote(); return { kind: 'stale' }; }
            if (res.status === 200 && !res.unread && res.d.layout && tilesEqual(job.groups, res.d.layout)) { adoptState(res.d); return { kind: 'ok', data: res.d }; }
            return { kind: 'fail', data: res.unread ? undefined : res.d };
        }, function () { return { kind: 'fail' }; });
    }

    function post(job) {
        debug.saves += 1;
        var req = timed(CFG.save_url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': cookie('csrftoken') },
            body: JSON.stringify({ rev: base.rev, known: base.known, groups: job.groups, undrawn: Object.keys(undrawn) }),
        }, SAVE_TIMEOUT_MS);
        job.abort = req.abort;
        return req.then(function (res) {
            if (job.gen !== gen) return { kind: 'stale' };
            // A 200 whose body never arrived: the save may or may not have
            // landed. Ask the server, as for a lost request; never adopt it.
            if (res.unread || (res.status === 200 && !(res.d.layout && res.d.rev))) return verify(job);
            var d = res.d;
            if (res.status === 200) { adoptState(d); return { kind: 'ok', data: d }; }
            if (res.status === 409 && d.code === 'conflict') {
                if (tilesEqual(job.groups, d.layout)) { adoptState(d); return { kind: 'ok', data: d }; }
                return { kind: 'conflict', data: d };
            }
            if (res.status === 403 && d.code === 'not_staff') { demote(); return { kind: 'stale' }; }
            return { kind: 'fail', data: d };
        }, function () {
            return job.gen === gen ? verify(job) : { kind: 'stale' };
        });
    }

    function send(job) {
        saving.inflight = job;
        syncLock();
        job.promise = post(job).then(function (res) {
            res.who = job.who;
            if (saving.inflight === job) saving.inflight = null;
            var next = saving.queued;
            saving.queued = null;
            if (next) {
                if (res.kind === 'ok') {
                    // Waiting drafts were made against the old layout.
                    var groups = rebase(next.groups, base.layout);
                    next.groups = groups; next.json = JSON.stringify(groups);
                    send(next).then(next.resolve);
                } else {
                    // Never retried against a conflict's revision: that's the conflict path's call.
                    next.resolve({ kind: res.kind, data: res.data, who: next.who });
                }
            }
            syncLock();
            settled();
            return res;
        });
        return job.promise;
    }

    // While a save is out, nothing may change the draft it carries: no drag,
    // no size change, no Undo or Cancel (they would be lost, or undo a layout
    // the server is saving).
    function locked() { return !!(saving.inflight || saving.queued); }
    function syncLock() {
        var on = locked();
        body.classList.toggle('he-saving', editing && on);
        if (bar) { bar.undo.disabled = on || !undo.length; bar.cancel.disabled = on; }
        $$('.he-menu .he-seg button').forEach(function (b) { b.disabled = on; });
        $$('.he-pill-add, .he-addsec').forEach(function (b) { b.disabled = on || full(); });
        $$('.he-rm').forEach(function (b) { b.disabled = on; });
    }

    function save(groups, who) {
        var job = { groups: groups, json: JSON.stringify(groups), who: who, gen: gen };
        var cur = saving.inflight;
        if (cur && !saving.queued && cur.json === job.json) {
            if (who === 'unattended') cur.who = 'unattended';
            return cur.promise;
        }
        if (cur) {
            if (saving.queued) {
                saving.queued.groups = groups;
                saving.queued.json = job.json;
                if (who === 'unattended') saving.queued.who = 'unattended';
                return saving.queued.promise;
            }
            job.promise = new Promise(function (r) { job.resolve = r; });
            saving.queued = job;
            syncLock();
            return job.promise;
        }
        return send(job);
    }

    // The result handler for a new attended draft. A result that arrives after
    // a newer draft, or after edit mode began or ended, changes nothing on
    // screen (the save itself has already updated the base revision).
    function owned(fn) {
        var mine = ++epoch;
        return function (res) {
            if (res.who === 'unattended') return unattended(res);
            if (mine !== epoch || dead) return;
            return fn(res);
        };
    }

    // Put the page in the saved layout: its order and sizes (they can differ
    // from the draft: Keep mine merged in new tiles, the server dropped removed
    // ones) and which tiles it has. A saved tile this page doesn't draw, and
    // didn't leave out on purpose when it was drawn, needs a fresh page; a tile
    // on the page that the saved layout no longer has goes.
    function reconcile(d) {
        if (!d || !d.layout || dead) return;
        var reload = !!(d.added && d.added.length), inLayout = {};
        d.layout.groups.forEach(function (g) {
            g.tiles.forEach(function (t) {
                inLayout[t.id] = 1;
                if (!cellById(t.id) && !undrawn[t.id]) reload = true;
            });
        });
        var gone = cells().filter(function (c) {
            var id = c.getAttribute('data-tile-id');
            return everSaved[id] && !inLayout[id];
        });
        restore(d.layout.groups);
        if (gone.length) flip(function () { gone.forEach(function (c) { c.remove(); }); syncEmpties(); });
        if (!editing) tidyPanes();
        if (reload) requestReload();
    }

    // Nobody is there to answer: keep the server's layout and say so afterwards.
    function unattended(res) {
        if (res.handled) return;
        res.handled = true;
        if (res.kind === 'ok') {
            reconcile(res.data);
            if (removedNames.length) toast(withRemoved(T.saved));
            return;
        }
        if (res.kind === 'stale') return;
        toast(res.kind === 'conflict' ? T.notSaved409 : T.notSaved, { afterReload: true, tone: 'warning', ms: 8000 });
        requestReload();
    }

    // --- Deferred reloads -------------------------------------------------------

    var reloadAt = 0, reloadTimer = null, saveWaitUntil = 0;
    function requestReload() {
        if (!reloadAt) reloadAt = Date.now();
        tryReload();
    }
    // An unattended save (idle, pop-up) gets its own window to finish before a
    // waiting reload runs, however long ago that reload was asked for.
    function waitForSave() { saveWaitUntil = Date.now() + RELOAD_BOUND_MS; }
    function tryReload() {
        clearTimeout(reloadTimer);
        if (!reloadAt) return;
        var waitingOnSave = saving.inflight || saving.queued, now = Date.now();
        var blocked = alertOpen() || now < takeoverUntil || (!dead && (editing || menu || sheet))
                      || (waitingOnSave && (now - reloadAt < RELOAD_BOUND_MS || now < saveWaitUntil));
        if (blocked) { reloadTimer = setTimeout(tryReload, 1000); return; }
        editing = false;
        window.location.reload();
    }
    function settled() { if (reloadAt) tryReload(); }
    // From bdh:alert-show until its pop-up closes (at most ALERT_HOLD_MS, in
    // case it never opens), nothing reloads the page from under it.
    var takeoverUntil = 0;
    document.addEventListener('bdh:alert-close', function () {
        takeoverUntil = 0;
        if (reloadAt) tryReload();
    });

    // --- Losing admin rights ------------------------------------------------------

    var renderSnap = null;
    function demote() {
        if (dead) return;
        dead = true;
        gen += 1;
        [saving.inflight, saving.queued].forEach(function (job) { if (job && job.abort) job.abort(); });
        saving.inflight = saving.queued = null;
        clearHold();
        closeMenu();
        if (sheet) { sheet.ui.close(null); sheet = null; }
        if (drag) endDrag(true);
        if (editing) leave();
        syncLock();
        // Back to the last layout the server confirmed, whatever was on screen
        // (a draft, or one a pop-up took over): a result that arrives late is
        // dropped (gen), and the page reloads as soon as nothing holds it off.
        restore(base.layout.groups);
        tidyPanes();
        detach();
        requestReload();
    }

    // --- The tile menu ------------------------------------------------------------

    function closeMenu() {
        if (!menu) return;
        var m = menu;
        menu = null;
        if (m.hold) m.hold.destroy();
        m.scrim.remove();
        m.box.remove();
        m.cell.classList.remove('he-lift', 'he-lift-head');
        document.removeEventListener('keydown', m.onKey, true);
        if (window.BDHUi && BDHUi.clearToast) BDHUi.clearToast();
        settled();
    }

    function place(box, cell) {
        // A toast moves above the menu where they'd meet (the phone's bottom sheet).
        if (window.BDHUi && BDHUi.clearToast) requestAnimationFrame(BDHUi.clearToast);
        if (phoneMenu.matches) return;
        var r = cell.getBoundingClientRect();
        var w = box.offsetWidth, h = box.offsetHeight, gap = 14;
        var left = r.right + gap + w <= window.innerWidth - 8 ? r.right + gap
                 : r.left - gap - w >= 8 ? r.left - gap - w
                 : Math.max(8, Math.min(r.left, window.innerWidth - w - 8));
        var top = Math.max(8, Math.min(r.top, window.innerHeight - h - 8));
        box.style.left = left + 'px';
        box.style.top = top + 'px';
    }

    function header(cell, app) {
        var h = el('div', 'he-head');
        var img = cell.querySelector('.hub-tile-in img');
        if (img) { var i = el('img'); i.src = img.src; i.alt = ''; h.appendChild(i); }
        else h.appendChild(icon('fa-solid fa-house-chimney'));
        h.appendChild(el('div', 'he-head-name', app.name));
        return h;
    }

    function row(iconCls, text, opts) {
        opts = opts || {};
        var r = el(opts.href ? 'a' : 'button', 'he-row' + (opts.danger ? ' is-danger' : ''));
        if (opts.href) r.href = opts.href; else r.type = 'button';
        r.setAttribute('role', 'menuitem');
        r.appendChild(icon(iconCls));
        r.appendChild(el('span', '', text));
        if (opts.go) r.appendChild(icon('fa-solid fa-chevron-right he-go'));
        if (opts.run) r.addEventListener('click', opts.run);
        return r;
    }

    function sizeRow(cell, app, inEdit) {
        var wrap = el('div', 'he-size');
        var label = el('span');
        label.appendChild(icon('fa-solid fa-up-right-and-down-left-from-center'));
        label.appendChild(document.createTextNode(T.size));
        wrap.appendChild(label);
        var seg = el('div', 'he-seg');
        seg.setAttribute('role', 'group');
        seg.setAttribute('aria-label', T.size);
        ['s', 'm', 'l'].forEach(function (s) {
            var b = el('button', '', s.toUpperCase());
            b.type = 'button';
            b.setAttribute('aria-label', SIZE_NAMES[s]);
            b.setAttribute('aria-pressed', sizeOf(cell) === s ? 'true' : 'false');
            b.disabled = locked();
            b.addEventListener('click', function () {
                if (sizeOf(cell) === s || locked()) return;
                $$('button', seg).forEach(function (x) { x.setAttribute('aria-pressed', x === b ? 'true' : 'false'); });
                if (inEdit) {
                    pushUndo();
                    flip(function () { setSize(cell, s); });
                    bump();
                } else {
                    closeMenu();
                    changeSize(cell, app, s);
                }
            });
            seg.appendChild(b);
        });
        wrap.appendChild(seg);
        return wrap;
    }

    function openMenu(cell, inEdit) {
        closeMenu();
        var app = appOf(cell);
        var scrim = el('div', 'he-scrim');
        var box = el('div', 'he-menu');
        box.setAttribute('role', 'menu');
        box.setAttribute('data-bdh-toast-clear', '');
        box.setAttribute('aria-label', app.name);
        menu = { cell: cell, scrim: scrim, box: box, hold: null, app: app };

        function main() {
            if (menu && menu.hold) { menu.hold.destroy(); menu.hold = null; }
            box.textContent = '';
            box.appendChild(header(cell, app));
            if (!inEdit) box.appendChild(row('fa-solid fa-pen-to-square', T.edit, {
                run: function () { closeMenu(); enter(); },
            }));
            box.appendChild(sizeRow(cell, app, inEdit));
            if (inEdit) box.appendChild(row('fa-solid fa-arrow-right-to-bracket', T.moveRow, { go: true, run: movePanel }));
            if (!inEdit && !app.lodge) {
                if (app.info.quick_url) box.appendChild(row('fa-solid fa-bolt', T.quick, { href: app.info.quick_url, go: true }));
                if (app.info.settings_url) box.appendChild(row('fa-solid fa-gear', app.name + ' settings', { href: app.info.settings_url, go: true }));
                if (app.info.uninstall) {
                    box.appendChild(el('div', 'he-sep'));
                    box.appendChild(row('fa-solid fa-trash-can', T.uninstallRow, { danger: true, go: true, run: panel }));
                }
            }
            if (!inEdit && !narrow.matches) box.appendChild(el('div', 'he-foot', T.tip));
            place(box, cell);
        }

        function panel() {
            box.textContent = '';
            var back = row('fa-solid fa-chevron-left', 'Back', { run: main });
            box.appendChild(back);
            var p = el('div', 'he-un');
            p.appendChild(el('h3', '', 'Uninstall ' + app.name));
            p.appendChild(el('p', '', 'This removes ' + app.name + ' from the hub and deletes its data and settings. This can\u2019t be undone.'));
            if (app.info.read_by && app.info.read_by.length) {
                var ul = el('ul');
                app.info.read_by.forEach(function (line) { ul.appendChild(el('li', '', line)); });
                p.appendChild(ul);
            }
            var note = null;
            if (app.info.manage_url) {
                note = el('div', 'he-note', 'To keep its data, uninstall it from ');
                var a = el('a', '', 'Settings \u2192 Apps');
                a.href = app.info.manage_url;
                note.appendChild(a);
                note.appendChild(document.createTextNode('\u00a0instead.'));
                p.appendChild(note);
            }
            // The shared hold (bdh/hold.js), last in the panel: nothing renders under it.
            var btn = el('button', 'bdh-hold');
            btn.type = 'button';
            btn.setAttribute('data-bdh-hold', '');
            btn.setAttribute('data-hold-tone', 'danger');
            btn.setAttribute('data-hold-variant', 'bar');
            btn.setAttribute('data-hold-ms', '1500');
            btn.setAttribute('data-hold-pending', 'Uninstalling\u2026');
            btn.setAttribute('aria-label', 'Press and hold to uninstall ' + app.name);
            btn.appendChild(el('span', 'lbl', 'Uninstall ' + app.name));
            p.appendChild(btn);
            box.appendChild(p);
            var view = { btn: btn, note: note, destroy: function () { bdh.hold.cancel(btn); } };
            menu.hold = view;
            bdh.hold(btn, function () {
                uninstall(cell, app, view);
                return new Promise(function () { /* the uninstall sets the result */ });
            });
            if (unJobs[app.plugin]) {
                // Already uninstalling (the menu was closed and opened again): show that one.
                uninstall(cell, app, view);
            } else {
                // Disabled before the hold when the app is already being changed.
                timed(CFG.uninstall_url.replace('__app__', encodeURIComponent(app.plugin)), { method: 'GET' }, 5000)
                    .then(function (res) {
                        if (res.status === 200 && res.d.busy && menu && menu.hold === view && !unJobs[app.plugin]) {
                            // Short on the button (it would wrap at 28 px); the full name for screen readers.
                            bdh.hold.label(btn, 'Updating', 'Try again in a minute.');
                            btn.setAttribute('aria-label', app.name + ' is updating');
                            btn.disabled = true;
                        }
                    }, function () { /* the server checks again anyway */ });
            }
            place(box, cell);
            back.focus({ preventScroll: true });
        }

        function movePanel() {
            if (locked()) return;
            box.textContent = '';
            box.classList.add('is-move');
            var back = row('fa-solid fa-chevron-left', T.back, { run: function () { box.classList.remove('is-move'); main(); } });
            box.appendChild(back);
            box.appendChild(el('div', 'he-move-title', 'Move ' + app.name + ' to'));
            var here = paneKey(cell.closest('.hub-pane'));
            secs.forEach(function (g) {
                var r = row(g.key === here ? 'fa-solid fa-check' : 'he-blank', g.title, {
                    run: function () { moveTo(cell, g.key); },
                });
                r.setAttribute('data-key', g.key);
                if (g.key === here) {
                    r.classList.add('is-here');
                    r.setAttribute('aria-current', 'true');
                    r.appendChild(el('span', 'he-here', T.hereNow));
                }
                box.appendChild(r);
            });
            box.appendChild(el('div', 'he-sep'));
            var add = row('fa-solid fa-plus', full() ? T.atMost : T.newSection, { run: function () { moveToNew(cell); } });
            add.classList.add('he-row-add');
            add.disabled = full();
            box.appendChild(add);
            place(box, cell);
            back.focus({ preventScroll: true });
        }

        scrim.addEventListener('pointerdown', function (e) {
            // The finger that opened the menu lifting doesn't close it.
            if (hold && hold.pid === e.pointerId) return;
            e.preventDefault();
            closeMenu();
        });
        menu.onKey = function (e) {
            if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeMenu(); }
        };
        document.addEventListener('keydown', menu.onKey, true);
        document.body.appendChild(scrim);
        document.body.appendChild(box);
        main();
        var first = box.querySelector('.he-row, .he-seg button');
        if (first && !hold) first.focus({ preventScroll: true });
    }

    // The size the server has for a tile (what a failed change goes back to).
    function savedSize(cell, fallback) {
        var id = cell.getAttribute('data-tile-id'), size = fallback;
        base.layout.groups.forEach(function (g) { g.tiles.forEach(function (t) { if (t.id === id) size = t.size; }); });
        return size;
    }
    function sizeFailed(cell, app, was) {
        var back = savedSize(cell, was);
        flip(function () { setSize(cell, back); });
        toast('Couldn\u2019t save the new size, so ' + app.name + ' is back to ' + SIZE_NAMES[back] + '. Check the connection and try again.', { tone: 'warning', ms: 8000 });
    }
    function changeSize(cell, app, size) {
        var was = sizeOf(cell);
        flip(function () { setSize(cell, size); });
        save(draftGroups(), 'attended').then(owned(function (res) {
            if (res.kind === 'ok') {
                reconcile(res.data);
                toast(withRemoved(app.name + ' is now ' + SIZE_NAMES[size] + '.'), {
                    ms: 6000,
                    action: { label: 'Undo', run: function () { undoSize(cell, app, was, size); } },
                });
            } else if (res.kind === 'fail') {
                sizeFailed(cell, app, was);
            } else if (res.kind === 'conflict') {
                toast(T.sizeConflict, { afterReload: true, tone: 'warning', ms: 8000 });
                requestReload();
            }
        }));
    }
    function undoSize(cell, app, was, now) {
        if (dead || editing || !cell.isConnected || locked()) return;
        flip(function () { setSize(cell, was); });
        save(draftGroups(), 'attended').then(owned(function (res) {
            if (res.kind === 'ok') reconcile(res.data);
            else if (res.kind === 'fail') sizeFailed(cell, app, now);
            else if (res.kind === 'conflict') {
                toast(T.sizeConflict, { afterReload: true, tone: 'warning', ms: 8000 });
                requestReload();
            }
        }));
    }

    // Uninstalls in progress, per app, outside any panel: closing the menu and
    // opening it again shows the same uninstall, never starts a second one.
    var unJobs = {};
    // A result shows this long before the panel closes (ok, or uninstalled with the data kept).
    var RESULT_MS = 600;
    // A failure shows this long, then the button is back to "Uninstall <App>" with the note.
    var ERR_RESET_MS = 5000;
    function unView(job) {
        // The panel showing this uninstall now, if one is open.
        var v = job.view;
        return v && menu && menu.hold === v ? v : null;
    }
    // The button shows the state; the keep-data note only while the choice is open.
    function unShow(v, state, opts) {
        bdh.hold.state(v.btn, state, opts);
        if (v.note) v.note.hidden = !(state === 'idle' || state === 'err');
        if (window.BDHUi && BDHUi.clearToast) requestAnimationFrame(BDHUi.clearToast);
    }
    function uninstall(cell, app, view) {
        var job = unJobs[app.plugin];
        if (job) { job.view = view; unShow(view, 'pending'); return; }
        job = unJobs[app.plugin] = { view: view };
        unShow(view, 'pending');
        var myGen = gen;
        function failed(sub, text) {
            toast(text, { tone: 'error', ms: 8000 });
            var v = unView(job);
            if (v) unShow(v, 'err', { label: 'Not uninstalled', sub: sub, reset: ERR_RESET_MS });
        }
        var url = CFG.uninstall_url.replace('__app__', encodeURIComponent(app.plugin));
        timed(url, { method: 'POST', headers: { 'X-CSRFToken': cookie('csrftoken') } }, 180000).then(function (res) {
            delete unJobs[app.plugin];
            if (myGen !== gen) return;
            var d = res.d || {}, v = unView(job);
            if (res.status === 200 && d.ok) {
                gone(cell, app);
                var purged = !!d.purged_data;
                if (v) {
                    unShow(v, purged ? 'ok' : 'maybe', purged ? { label: 'Uninstalled', reset: 0 }
                        : { label: 'Uninstalled', sub: 'Its data is still on the hub', reset: 0 });
                }
                // Both results show briefly, then the panel closes; the toast stays with the detail.
                setTimeout(function () { if (unView(job)) closeMenu(); fade(cell); }, RESULT_MS);
                if (purged) toast(app.name + ' uninstalled', { tone: 'success' });
                else {
                    // Its data stayed: when Settings → Apps lists it under Leftover data, the toast goes there.
                    var where = d.leftover_url;
                    toast(app.name + ' was uninstalled, but its data couldn\u2019t be deleted, so it\u2019s still on the hub.',
                          where ? { tone: 'warning', ms: 10000, action: { label: 'Leftover data', below: true, run: function () { location.assign(where); } } }
                                : { tone: 'warning', ms: 10000 });
                }
                return;
            }
            if (res.status === 403 && d.code === 'not_staff') { demote(); return; }
            if (res.status === 409 && d.code === 'busy') {
                if (v) unShow(v, 'err', { label: 'Not uninstalled', sub: 'It\u2019s updating. Try again soon.', reset: ERR_RESET_MS });
                return;
            }
            if (res.status === 404) failed('It isn\u2019t installed any more.', 'Couldn\u2019t uninstall ' + app.name + '. It isn\u2019t installed any more.');
            else failed('Try again in a minute.', 'Couldn\u2019t uninstall ' + app.name + '. Try again in a minute.');
        }, function () {
            delete unJobs[app.plugin];
            if (myGen !== gen) return;
            failed('Check the connection.', 'Couldn\u2019t uninstall ' + app.name + '. Check the connection and try again.');
        });
    }
    // The app is gone from the hub: its tiles leave the layout we edit against.
    function gone(cell, app) {
        base.layout = { groups: base.layout.groups.map(function (g) {
            return { key: g.key, title: g.title, tiles: g.tiles.filter(function (t) { return t.id.split(':')[0] !== app.plugin; }) };
        }) };
        delete CFG.apps[app.plugin];
    }
    function fade(cell) {
        cell.style.transition = 'opacity .25s ease, scale .25s ease';
        cell.style.opacity = '0';
        cell.style.scale = '.9';
        setTimeout(function () {
            flip(function () {
                $$('.hub-cell[data-plugin="' + cell.getAttribute('data-plugin') + '"]').forEach(function (c) { c.remove(); });
            });
            tidyPanes();
        }, 260);
    }

    // --- Press and hold (outside edit mode) ------------------------------------------

    var fingers = new Set();
    var eat = null;

    function eatClick(cell) {
        // The click that ends a hold mustn't open the app.
        if (eat) eat.stop();
        function onClick(e) {
            if (cell.contains(e.target) || (menu && e.target === menu.scrim)) { e.preventDefault(); e.stopPropagation(); }
            stop();
        }
        var timer = null;
        function stop() {
            clearTimeout(timer);
            document.removeEventListener('click', onClick, true);
            if (eat && eat.stop === stop) eat = null;
        }
        document.addEventListener('click', onClick, true);
        eat = { stop: stop, arm: function () { clearTimeout(timer); timer = setTimeout(stop, CLICK_EAT_MS); } };
    }

    function clearHold() {
        if (!hold) return;
        clearTimeout(hold.timer);
        clearTimeout(hold.keep);
        hold = null;
    }

    function onDown(e) {
        if (dead) return;
        fingers.add(e.pointerId);
        if (eat && !hold) eat.stop();
        if (editing) return editDown(e);
        if (fingers.size > 1) { clearHold(); return; }
        if (e.pointerType === 'mouse' && e.button !== 0) return;
        var cell = cellOf(e.target);
        if (!cell && !menu && !sheet) {
            // A section's name: hold for its menu.
            var head = headOf(e.target);
            if (head) {
                hold = { head: head, pid: e.pointerId, type: e.pointerType, x: e.clientX, y: e.clientY, fired: false, lastX: e.clientX, lastY: e.clientY };
                hold.timer = setTimeout(fire, HOLD_MS);
            }
            return;
        }
        if (!cell || cell.hidden || menu || sheet) return;
        hold = {
            cell: cell, pid: e.pointerId, type: e.pointerType, x: e.clientX, y: e.clientY, t0: performance.now(),
            fired: false, lost: false, fx: 0, fy: 0, lastX: e.clientX, lastY: e.clientY,
        };
        hold.timer = setTimeout(fire, HOLD_MS);
    }

    function fire() {
        var h = hold;
        if (!h) return;
        h.fired = true;
        if (h.head) {
            openHeadMenu(h.head);
            if (navigator.vibrate) { try { navigator.vibrate(10); } catch (err) { /* no motor */ } }
            return;
        }
        h.fx = h.lastX;
        h.fy = h.lastY;
        eatClick(h.cell);
        try { h.cell.setPointerCapture(h.pid); } catch (err) { h.lost = true; }
        openMenu(h.cell, false);
        h.cell.classList.add('he-lift');
        if (navigator.vibrate) { try { navigator.vibrate(10); } catch (err) { /* no motor */ } }
        h.keep = setTimeout(function () {
            if (hold !== h) return;
            if (!h.lost) { debug.holdPath = 'keep-holding: picked up (1.2 s)'; pickUpFromHold(h); }
            else { debug.holdPath = 'fallback: edit mode, nothing picked up'; clearHold(); closeMenu(); enter(); }
        }, KEEP_MS - HOLD_MS);
    }

    function pickUpFromHold(h) {
        clearHold();
        closeMenu();
        enter();
        startDrag(h.cell, h.lastX, h.lastY, h.pid);
    }

    function onMove(e) {
        if (dead) return;
        if (drag && e.pointerId === drag.pid) { drag.x = e.clientX; drag.y = e.clientY; return; }
        if (press && e.pointerId === press.pid) return editMove(e);
        if (!hold || e.pointerId !== hold.pid) return;
        hold.lastX = e.clientX;
        hold.lastY = e.clientY;
        if (!hold.fired) {
            if (Math.hypot(e.clientX - hold.x, e.clientY - hold.y) > CANCEL_PX) clearHold();
        } else if (!hold.head && Math.hypot(e.clientX - hold.fx, e.clientY - hold.fy) > PICK_PX) {
            debug.holdPath = 'keep-holding: picked up (moved)';
            pickUpFromHold(hold);
        }
    }

    function onUp(e) {
        fingers.delete(e.pointerId);
        if (dead) return;
        if (drag && e.pointerId === drag.pid) { endDrag(false); return; }
        if (press && e.pointerId === press.pid) return editUp(e);
        if (!hold || e.pointerId !== hold.pid) return;
        if (hold.fired) {
            debug.holdPath = 'menu: lifted before 1.2 s';
            if (eat) eat.arm();
        }
        clearHold();
    }

    function onCancel(e) {
        fingers.delete(e.pointerId);
        if (dead) return;
        if (drag && e.pointerId === drag.pid) { endDrag(false); return; }
        if (press && e.pointerId === press.pid) { clearTimeout(press.timer); press = null; return; }
        if (!hold || e.pointerId !== hold.pid) return;
        // The browser took the touch (to scroll). Before the menu that ends the
        // hold; after it, the touch events still say where the finger is.
        if (!hold.fired) clearHold(); else hold.lost = true;
    }

    // Touch events keep coming after pointercancel; they tell us about the
    // finger once the browser has taken it, and let us claim it once the hold
    // has fired (so the page doesn't scroll under the menu).
    function onTouchMove(e) {
        // A tile picked up by keeping holding started as a scrollable touch.
        if (drag) { if (e.cancelable) e.preventDefault(); return; }
        if (!hold || !hold.fired) return;
        var t = e.touches[0];
        if (e.cancelable) e.preventDefault();
        if (hold.lost && t && Math.hypot(t.clientX - hold.fx, t.clientY - hold.fy) > PICK_PX) {
            debug.holdPath = 'fallback: browser scrolled, menu closed';
            clearHold();
            closeMenu();
        }
    }
    function onTouchStart(e) { if (e.touches.length > 1) clearHold(); }
    function onTouchEnd(e) {
        // Every touch on the page ends here, most with no hold at all.
        if (hold && hold.lost && !e.touches.length) {
            debug.holdPath = 'menu: lifted before 1.2 s (browser had the touch)';
            if (eat) eat.arm();
            clearHold();
        }
    }
    function onScroll() { if (hold && !hold.fired) clearHold(); }

    function headOf(node) {
        var h = node && node.closest ? node.closest('.hub-pane h2') : null;
        return h && !h.closest('.hub-pane').hidden ? h.closest('.hub-pane') : null;
    }
    function onContextMenu(e) {
        var cell = cellOf(e.target);
        var head = !cell && headOf(e.target);
        if (!cell && !head) return;
        e.preventDefault();
        if (dead || editing || menu || hold || sheet) return;
        // Touch long-presses are ours already; this is a right-click or the Menu key.
        if (head) openHeadMenu(head); else openMenu(cell, false);
    }

    // --- Sections: rename, add, remove ------------------------------------------------

    function paneOf(key) { return document.getElementById('hub-pane-' + key); }
    function nameProblem(key, value) {
        var v = tidy(value);
        if (!v) return T.blank;
        var dup = secs.filter(function (g) { return g.key !== key && sameName(g.title, v); })[0];
        return dup ? dupText(dup.title) : '';
    }
    function freshName() {
        for (var n = 1; ; n += 1) {
            var name = n === 1 ? T.newSection : T.newSection + ' ' + n;
            if (!secs.some(function (g) { return sameName(g.title, name); })) return name;
        }
    }
    function freshKey() {
        var key;
        do { key = 'g-' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6); } while (secByKey(key));
        return key;
    }
    function full() { return secs.length >= MAX_SECTIONS; }

    // The section pills in the edit bar (wall), then + New section; the phone
    // has its own full-width button after the last section instead.
    function renderPills() {
        if (bar && bar.pills) {
            var pills = bar.pills;
            pills.textContent = '';
            secs.forEach(function (g) {
                var p = el('button', '', g.title);
                p.type = 'button';
                p.setAttribute('data-key', g.key);
                p.addEventListener('click', function () { goTo(g.key); });
                pills.appendChild(p);
            });
            var add = el('button', 'he-pill-add he-ui');
            add.type = 'button';
            add.appendChild(icon('fa-solid fa-plus'));
            add.appendChild(el('span', '', full() ? T.atMost : T.newSection));
            add.disabled = full() || locked();
            if (full()) add.title = T.tooMany;
            add.addEventListener('click', function () { addSection(); });
            pills.appendChild(add);
            markPill();
        }
        if (addBtn) {
            addBtn.disabled = full() || locked();
            addBtn.querySelector('span').textContent = full() ? T.atMost : T.newSection;
            sections.appendChild(addBtn);
        }
    }
    function makeAddBtn() {
        var b = el('button', 'he-addsec he-ui');
        b.type = 'button';
        b.appendChild(icon('fa-solid fa-plus'));
        b.appendChild(el('span', '', T.newSection));
        b.addEventListener('click', function () { addSection(); });
        return b;
    }

    // A new, empty section at the end, scrolled into view with its name open.
    // skipUndo: the caller already saved the step to undo (Move to + New section).
    function addSection(skipUndo) {
        if (!editing || locked()) return null;
        closeRename(true);
        if (full()) { toast(T.tooMany, { tone: 'info' }); return null; }
        if (!skipUndo) pushUndo();
        var g = { key: freshKey(), title: freshName() };
        secs.push(g);
        syncPanes();
        renderPills();
        bump();
        if (!skipUndo) { if (!narrow.matches) goTo(g.key); startRename(g.key); }
        return g.key;
    }

    // Only a section a person made, and only while it's empty (the button is
    // in its empty box). Undo and Cancel bring it back.
    function removeSection(key) {
        if (!editing || locked() || builtin(key) || !secByKey(key)) return;
        var pane = paneOf(key);
        if (pane && visibleCells(pane.querySelector('.hub-tiles')).length) return;
        closeRename(true);
        pushUndo();
        secs = secs.filter(function (g) { return g.key !== key; });
        flip(function () { syncPanes(); });
        renderPills();
        bump();
    }

    // Rename in place: a card over the section's name with the field, a check
    // button and the reason a name can't be used. The hub keyboard opens with it
    // on the wall screen. Keyboard Done, the check, Enter or a tap outside keep
    // the name (a tap outside with a name that can't be used puts it back); Esc
    // puts it back.
    function startRename(key) {
        if (!editing || locked() || sheet) return;
        if (rename && rename.key === key) return;
        closeRename(true);
        closeMenu();
        var g = secByKey(key), pane = paneOf(key);
        if (!g || !pane) return;
        var h = pane.querySelector('h2');
        var card = el('div', 'he-rename he-ui');
        card.setAttribute('role', 'group');
        card.setAttribute('aria-label', T.renameSection);
        var line = el('div', 'he-rename-row');
        var input = el('input', 'he-rename-in');
        input.type = 'text';
        input.value = g.title;
        input.maxLength = MAX_NAME;
        input.setAttribute('aria-label', T.sectionName);
        input.setAttribute('autocomplete', 'off');
        input.setAttribute('autocapitalize', 'sentences');
        input.setAttribute('enterkeyhint', 'done');
        input.spellcheck = false;
        var ok = el('button', 'he-rename-ok');
        ok.type = 'button';
        ok.setAttribute('aria-label', T.keepName);
        ok.appendChild(icon('fa-solid fa-check'));
        line.appendChild(input);
        line.appendChild(ok);
        card.appendChild(line);
        var err = el('p', 'he-rename-err');
        err.setAttribute('role', 'alert');
        err.hidden = true;
        err.appendChild(icon('fa-solid fa-triangle-exclamation'));
        var errText = el('span');
        err.appendChild(errText);
        card.appendChild(err);
        input.setAttribute('aria-describedby', (err.id = 'he-rename-err'));

        function check() {
            var why = nameProblem(key, input.value);
            errText.textContent = why;
            err.hidden = !why;
            ok.disabled = !!why;
            input.setAttribute('aria-invalid', why ? 'true' : 'false');
            if (window.hubKeyboard && hubKeyboard.refresh) hubKeyboard.refresh();
            return !why;
        }
        input.addEventListener('input', function () { check(); bump(); });
        input.addEventListener('keydown', function (e) {
            if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); if (check()) closeRename(true); }
            else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeRename(false); }
        });
        ok.addEventListener('click', function () { if (check()) closeRename(true); });
        function outside(e) {
            if (card.contains(e.target) || (e.target.closest && e.target.closest('.hub-kb'))) return;
            // The bar's buttons work as tapped (Done keeps the name, Cancel discards everything).
            // Close as the tap lands (its click), not on the way down: closing hides the
            // wall keyboard, the frame grows and the bar moves from under the finger.
            if (e.target.closest && e.target.closest('.he-bar')) { closeOnClick(rename); return; }
            e.preventDefault();
            e.stopPropagation();
            swallowClick();
            closeRename(true);
        }
        window.addEventListener('pointerdown', outside, true);
        // Opening the wall keyboard shortens the frame and the sections with it:
        // fit the card again once they've moved (and on any other resize).
        var ro = window.ResizeObserver ? new ResizeObserver(function () {
            if (rename && rename.card === card) fitRename(card, pane);
        }) : null;
        rename = { key: key, card: card, input: input, h: h, outside: outside, check: check, ro: ro };
        pane.classList.add('he-renaming');
        pane.insertBefore(card, h);
        fitRename(card, pane);
        if (ro) ro.observe(pane);
        check();
        input.focus({ preventScroll: true });
        input.select();
        if (window.hubKeyboard) hubKeyboard.open(input);
        // Under the wall keyboard the tiles are small: the empty sections drop their hint.
        document.body.classList.toggle('he-kb', !!(window.hubKeyboard && hubKeyboard.isOpen && hubKeyboard.isOpen()));
        bump();
    }
    function closeOnClick(r) {
        var t = 0;
        function go() {
            clearTimeout(t);
            window.removeEventListener('click', go, true);
            window.removeEventListener('pointercancel', go, true);
            if (rename === r) closeRename(true);
        }
        window.addEventListener('click', go, true);
        window.addEventListener('pointercancel', go, true);
        t = setTimeout(go, CLICK_EAT_MS);
    }
    function swallowClick() {
        function onClick(e) { e.preventDefault(); e.stopPropagation(); stop(); }
        function stop() { clearTimeout(t); window.removeEventListener('click', onClick, true); }
        var t = setTimeout(stop, CLICK_EAT_MS);
        window.addEventListener('click', onClick, true);
    }
    // keep: use the name typed if it can be used (else put the old one back).
    function closeRename(keep) {
        if (!rename) return;
        var r = rename;
        rename = null;
        window.removeEventListener('pointerdown', r.outside, true);
        if (r.ro) r.ro.disconnect();
        var name = tidy(r.input.value);
        var problem = keep ? nameProblem(r.key, name) : '';
        var use = keep && !problem;
        if (window.hubKeyboard && hubKeyboard.isOpen()) hubKeyboard.close();
        document.body.classList.remove('he-kb');
        if (document.activeElement === r.input) r.input.blur();
        r.card.remove();
        unfitPhone();
        var pane = paneOf(r.key);
        if (pane) pane.classList.remove('he-renaming');
        var g = secByKey(r.key);
        if (use && g && name !== g.title) {
            pushUndo();
            g.title = name;
            if (pane) setTitle(pane, name);
            renderPills();
        } else if (problem && g) {
            // A tap outside, Done, the idle timer or a pop-up ended it with a name
            // that can't be used: the old one stays, and the toast says why (Esc is silent).
            toast(keptText(g.title, r.key, name), { tone: 'info', ms: 6000 });
        }
        bump();
    }
    function keptText(old, key, name) {
        var dup = name && secs.filter(function (s) { return s.key !== key && sameName(s.title, name); })[0];
        return dup ? T.keptDup(old, dup.title) : T.keptBlank(old);
    }

    // The tile menu's Move to section panel: every section, the tile's own
    // ticked, then + New section (one Undo step for both).
    function moveTo(cell, key) {
        if (!editing || locked()) return;
        var grid = gridOf(key);
        closeMenu();
        if (!grid || cell.parentNode === grid) return;
        pushUndo();
        flip(function () { grid.appendChild(cell); syncEmpties(); });
        bump();
        goTo(key);
    }
    function moveToNew(cell) {
        if (!editing || locked() || full()) return;
        closeMenu();
        pushUndo();
        var key = addSection(true);
        if (!key) { undo.pop(); return; }
        flip(function () { gridOf(key).appendChild(cell); syncEmpties(); });
        if (!narrow.matches) goTo(key);
        startRename(key);
    }

    // Hold a section's name outside edit mode: its menu (Rename, Edit home screen).
    function openHeadMenu(pane) {
        closeMenu();
        var key = paneKey(pane), h = pane.querySelector('h2');
        var scrim = el('div', 'he-scrim');
        var box = el('div', 'he-menu he-head-menu');
        box.setAttribute('role', 'menu');
        box.setAttribute('data-bdh-toast-clear', '');
        box.setAttribute('aria-label', pane.getAttribute('data-label'));
        menu = { cell: h, scrim: scrim, box: box, hold: null, app: null };
        var head = el('div', 'he-head');
        head.appendChild(el('div', 'he-head-name', pane.getAttribute('data-label')));
        box.appendChild(head);
        box.appendChild(row('fa-solid fa-pen', T.renameSection, {
            run: function () { closeMenu(); enter(); goTo(key); startRename(key); },
        }));
        box.appendChild(row('fa-solid fa-table-cells-large', T.edit, { run: function () { closeMenu(); enter(); } }));
        box.appendChild(el('div', 'he-foot', T.headTip));
        scrim.addEventListener('pointerdown', function (e) {
            if (hold && hold.pid === e.pointerId) return;
            e.preventDefault();
            closeMenu();
        });
        menu.onKey = function (e) {
            if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeMenu(); }
        };
        document.addEventListener('keydown', menu.onKey, true);
        document.body.appendChild(scrim);
        document.body.appendChild(box);
        // Under the name it belongs to (a bottom sheet on phones).
        if (!phoneMenu.matches) {
            var r = (titleOf(pane) || h).getBoundingClientRect();
            box.style.left = Math.max(8, Math.min(r.left, window.innerWidth - box.offsetWidth - 8)) + 'px';
            box.style.top = Math.max(8, Math.min(r.bottom + 12, window.innerHeight - box.offsetHeight - 8)) + 'px';
        }
        if (window.BDHUi && BDHUi.clearToast) requestAnimationFrame(BDHUi.clearToast);
        h.classList.add('he-lift-head');
        var first = box.querySelector('.he-row');
        if (first && !hold) first.focus({ preventScroll: true });
    }

    // --- Edit mode -----------------------------------------------------------------

    function bump() {
        if (!editing) return;
        clearTimeout(idleTimer);
        idleTimer = setTimeout(onIdle, IDLE_MS);
        if (bar) bar.undo.disabled = !undo.length || locked();
    }
    function pushUndo() { undo.push(snapshot()); if (bar) bar.undo.disabled = locked(); }
    function dirty() { return !!start && !same(snapshot(), start); }

    function buildBar() {
        var b = el('div', 'he-bar');
        b.setAttribute('role', 'toolbar');
        b.setAttribute('aria-label', T.barTitle);
        b.appendChild(icon('fa-solid fa-pen-to-square he-bar-icon'));
        var txt = el('div', 'he-bar-txt');
        txt.appendChild(el('span', 'he-bar-title', T.barTitle));
        txt.appendChild(el('span', 'he-bar-sub is-long', T.barLong));
        txt.appendChild(el('span', 'he-bar-sub is-short', T.barShort));
        b.appendChild(txt);
        var pills = el('div', 'he-pills');
        b.appendChild(pills);
        b.pills = pills;
        var btns = el('div', 'he-btns');
        function btn(label, cls, run, ico) {
            var x = el('button', 'he-btn' + (cls ? ' ' + cls : ''));
            x.type = 'button';
            if (ico) x.appendChild(icon(ico + ' he-btn-ico'));
            x.appendChild(el('span', 'he-btn-txt', label));
            x.addEventListener('click', run);
            btns.appendChild(x);
            return x;
        }
        b.undo = btn('Undo', 'is-undo', onUndo, 'fa-solid fa-rotate-left');
        b.undo.setAttribute('aria-label', 'Undo');
        b.undo.disabled = true;
        b.cancel = btn('Cancel', '', onCancelEdit);
        b.done = btn('Done', 'is-primary', function () { onDone(); });
        b.appendChild(btns);
        return b;
    }
    var viewGoal = null;  // where goTo is scrolling the wall's section row, while it does
    function goTo(key) {
        var pane = document.getElementById('hub-pane-' + key);
        if (!pane) return;
        if (narrow.matches) { pane.scrollIntoView({ behavior: 'smooth', block: 'start' }); return; }
        var x = Math.max(0, Math.min(view.scrollWidth - view.clientWidth, pane.offsetLeft - 40));
        viewGoal = { x: x, t: performance.now() };
        view.scrollTo({ left: x, behavior: 'smooth' });
    }
    // The rename card is wider than a small section: on the wall, keep all of it
    // on screen (bring the section into view, then slide the card left if its end
    // would still be past the edge, as for the last section in the row).
    function fitRename(card, pane) {
        card.style.left = '';
        if (narrow.matches) { fitPhone(pane); return; }
        var cw = view.clientWidth, max = Math.max(0, view.scrollWidth - cw);
        var x = viewGoal && performance.now() - viewGoal.t < 1500 ? viewGoal.x : view.scrollLeft;
        var start = pane.offsetLeft + card.offsetLeft, w = card.offsetWidth;
        if (start < x + 8 || start > x + cw - 200) {
            x = Math.max(0, Math.min(max, pane.offsetLeft - 40));
            viewGoal = { x: x, t: performance.now() };
            view.scrollTo({ left: x, behavior: 'smooth' });
        }
        var over = start + w - (x + cw - 24);
        if (over > 0) card.style.left = (card.offsetLeft - over) + 'px';
    }
    // On a phone the section's name goes just under the top bar before the
    // field takes focus, so the card stays clear of the keyboard; the last
    // sections get room below them to get there (taken away when it closes).
    function fitPhone(pane) {
        var se = scrollerOf(pane);
        var nav = document.querySelector('nav.fixed-top, .navbar.fixed-top');
        var top = nav ? nav.getBoundingClientRect().bottom : 62;
        var box = se === document.scrollingElement ? 0 : se.getBoundingClientRect().top;
        sections.style.paddingBottom = '';
        var want = Math.max(0, se.scrollTop + pane.getBoundingClientRect().top - Math.max(top, box) - 8);
        var max = se.scrollHeight - se.clientHeight;
        if (want > max) {
            var pad = parseFloat(getComputedStyle(sections).paddingBottom) || 0;
            sections.style.paddingBottom = Math.ceil(pad + want - max) + 'px';
        }
        se.scrollTop = want;
    }
    // What scrolls the page: base.html makes the body the scroller (html and
    // body are 100% high with overflow-x hidden), so the window never moves.
    function scrollerOf(node) {
        for (var e = node.parentElement; e && e !== document.documentElement; e = e.parentElement) {
            var oy = getComputedStyle(e).overflowY;
            if (oy === 'auto' || oy === 'scroll') return e;
        }
        return document.scrollingElement || document.documentElement;
    }
    function unfitPhone() { sections.style.paddingBottom = ''; }
    // Light the pill of the section in view (the same rule as the page's own
    // section switcher).
    var pillsQueued = false;
    function markPill() {
        pillsQueued = false;
        if (!bar || !bar.pills) return;
        var x = view.scrollLeft, active = null;
        var buttons = $$('button[data-key]', bar.pills);
        var panes = buttons.map(function (p) { return document.getElementById('hub-pane-' + p.getAttribute('data-key')); });
        if (x + view.clientWidth >= view.scrollWidth - 4) active = buttons.length - 1;
        else panes.forEach(function (pane, i) { if (pane && !pane.hidden && pane.offsetLeft - 40 <= x + view.clientWidth / 3) active = i; });
        if (active === null) active = 0;
        buttons.forEach(function (p, i) { p.classList.toggle('is-active', i === active); });
    }
    function onViewScroll() { if (!pillsQueued) { pillsQueued = true; requestAnimationFrame(markPill); } }

    function enter() {
        if (editing || dead) return;
        editing = true;
        epoch += 1;
        undo = [];
        secs = secsOf(base.layout);
        addBtn = makeAddBtn();
        ensurePanes();
        $$('.hub-pane[data-group]', sections).forEach(function (p) { decorate(p, true); });
        start = snapshot();
        cells().forEach(function (c) {
            c.style.setProperty('--he-d', (-Math.random() * 0.3).toFixed(3) + 's');
            if (!c.querySelector('.he-glyph')) c.appendChild(icon('fa-solid fa-up-down-left-right he-glyph'));
        });
        if (reduced.matches) body.classList.add('he-static');
        body.classList.add('hub-editing');
        if (window.hubMarquee && hubMarquee.pause) hubMarquee.pause();
        if (window.BDHSaver && BDHSaver.pause) BDHSaver.pause('home-edit');
        if (window.hubScrollHint && hubScrollHint.pause) hubScrollHint.pause();
        if (window.hubHome) hubHome.hold(true);
        bar = buildBar();
        var hubBar = document.querySelector('.hub-bar');
        hubBar.parentNode.insertBefore(bar, hubBar.nextSibling);
        renderPills();
        var h = bar.offsetHeight;
        body.style.setProperty('--he-bar-h', (h + 16) + 'px');
        body.style.setProperty('--bdh-toast-lift', (narrow.matches ? h : h + 10) + 'px');
        edges = ['l', 'r', 't', 'b'].map(function (s) {
            var e = el('div', 'he-edge he-edge-' + s);
            e.appendChild(icon('fa-solid fa-chevron-' + { l: 'left', r: 'right', t: 'up', b: 'down' }[s]));
            body.appendChild(e);
            return e;
        });
        bump();
        syncLock();
        view.addEventListener('scroll', onViewScroll, { passive: true });
        markPill();
        if (!body.classList.contains('he-static')) budget();
    }

    // Too slow to wiggle (over 32 ms a frame in the first second): go still.
    function budget() {
        var n = 0, first = 0, last = 0;
        function frame(t) {
            if (!editing) return;
            if (!first) first = t;
            last = t;
            n += 1;
            if (t - first < 1000) { requestAnimationFrame(frame); return; }
            var avg = (last - first) / Math.max(1, n - 1);
            debug.frameAvg = Math.round(avg * 10) / 10;
            if (avg > FRAME_BUDGET_MS) {
                body.classList.add('he-static');
                if (!debug.staticFallback) {
                    debug.staticFallback = true;
                    console.info('[home-edit] frames averaged ' + debug.frameAvg + ' ms in the first second; using the still edit mode');
                }
            }
        }
        requestAnimationFrame(frame);
    }

    // Out of edit mode (the caller has saved, discarded or handed off the draft).
    function leave() {
        if (!editing) return;
        if (drag) endDrag(true);
        closeMenu();
        closeRename(false);
        editing = false;
        clearTimeout(idleTimer);
        clearTimeout(press && press.timer);
        press = null;
        start = null;
        undo = [];
        body.classList.remove('hub-editing', 'he-dragging', 'he-saving');
        if (!debug.staticFallback && !reduced.matches) body.classList.remove('he-static');
        cells().forEach(function (c) {
            c.style.removeProperty('--he-d');
            var g = c.querySelector('.he-glyph');
            if (g) g.remove();
        });
        if (bar) { bar.remove(); bar = null; }
        if (addBtn) { addBtn.remove(); addBtn = null; }
        view.removeEventListener('scroll', onViewScroll);
        (edges || []).forEach(function (e) { e.remove(); });
        edges = null;
        body.style.removeProperty('--he-bar-h');
        body.style.removeProperty('--bdh-toast-lift');
        tidyPanes();
        if (window.hubMarquee && hubMarquee.resume) hubMarquee.resume();
        if (window.BDHSaver && BDHSaver.resume) BDHSaver.resume('home-edit');
        if (window.hubScrollHint && hubScrollHint.resume) hubScrollHint.resume();
        if (window.hubHome) hubHome.hold(false);
        settled();
    }

    function onUndo() {
        if (!undo.length || locked()) return;
        restore(undo.pop());
        bump();
    }

    function onDone() {
        if (!editing || sheet || drag) return;
        if (bar && bar.done.getAttribute('aria-busy') === 'true') return;
        closeRename(true);
        if (!dirty()) { leave(); return; }
        var groups = draftGroups();
        if (bar) bar.done.setAttribute('aria-busy', 'true');
        save(groups, 'attended').then(owned(attendedResult));
    }
    function attendedResult(res) {
        if (bar) bar.done.removeAttribute('aria-busy');
        if (res.who === 'unattended') return unattended(res);
        if (res.kind === 'stale') return;
        if (res.kind === 'ok') { reconcile(res.data); leave(); toast(withRemoved(T.saved), reloadAt ? { persist: true } : undefined); return; }
        if (res.kind === 'fail') {
            // The server's section rules (hub/sections.py) can refuse what this
            // page let through (it compares names more loosely, e.g. ß and SS):
            // say what's wrong with the sections, not the connection.
            var d = res.data;
            var why = d && d.code === 'sections' && typeof d.detail === 'string' && d.detail ? d.detail : T.saveFailed;
            toast(why, { tone: 'warning', ms: 8000 });
            bump();
            return;
        }
        conflictSheet(res.data);
    }

    function conflictSheet(d) {
        var mine = rebase(draftGroups(), d.layout);
        var groupsChanged = !same(secsOf(base.layout), secsOf(d.layout));
        var buttons = groupsChanged
            ? [{ label: T.useNew, value: 'theirs', kind: 'primary' }]
            : [{ label: T.useNew, value: 'theirs' }, { label: T.keepMine, value: 'mine', kind: 'primary' }];
        openSheet({
            title: T.conflictTitle,
            body: groupsChanged ? T.conflictGroupsBody : T.conflictBody,
            buttons: buttons, focus: groupsChanged ? 0 : 1, safe: 'theirs',
        }).then(function (value) {
            if (value === null || dead) return;
            if (value === 'mine' && !groupsChanged) {
                base = { rev: d.rev, known: d.known, layout: d.layout };
                if (bar) bar.done.setAttribute('aria-busy', 'true');
                save(mine, 'attended').then(owned(attendedResult));
                return;
            }
            useServer();
        });
    }
    // The server's layout wins: drop the draft and draw the page afresh.
    function useServer() {
        leave();
        requestReload();
    }

    function onCancelEdit() {
        if (!editing || sheet || locked()) return;
        closeRename(false);
        if (!dirty()) { leave(); return; }
        openSheet({
            title: T.discardTitle, body: T.discardBody,
            buttons: [{ label: T.keepEditing, value: 'keep' }, { label: T.discard, value: 'discard', kind: 'danger' }],
            focus: 0, dismiss: 'keep', safe: 'keep',
        }).then(function (value) {
            if (value === 'discard' && editing) { epoch += 1; restore(start); leave(); }
        });
    }

    // Sheets: the idle timer waits for them, then picks the safe answer.
    function openSheet(opts) {
        clearTimeout(idleTimer);
        var spec = { title: opts.title, body: opts.body, buttons: opts.buttons, focus: opts.focus };
        if ('dismiss' in opts) spec.dismiss = opts.dismiss;
        var ui = BDHUi.sheet(spec);
        var s = { ui: ui, safe: opts.safe };
        sheet = s;
        var timer = setTimeout(function () { ui.close(opts.safe); }, IDLE_MS);
        return ui.done.then(function (value) {
            clearTimeout(timer);
            if (sheet === s) sheet = null;
            bump();
            settled();
            return value;
        });
    }

    // Nobody touched it for a minute: save what's there, without asking. The
    // save is registered before leaving edit mode, because leaving is a point
    // where a waiting reload runs (and it must wait for this save).
    function onIdle() {
        if (!editing || dead) return;
        if (sheet) return;
        closeMenu();
        closeRename(true);
        var groups = dirty() ? draftGroups() : null;
        epoch += 1;
        var pending = groups ? save(groups, 'unattended') : null;
        if (pending) waitForSave();
        leave();
        if (pending) pending.then(unattended);
    }

    // A pop-up takes the screen: end editing at once (before it paints) and
    // save without asking; nothing here may delay it. Everything that could
    // act on a result or reload the page is claimed before the teardown runs,
    // because leaving edit mode is itself a point where a deferred reload fires.
    function onAlert() {
        if (dead) return;
        takeoverUntil = Date.now() + ALERT_HOLD_MS;
        epoch += 1;
        if (editing) closeRename(true);
        var groups = editing && dirty() ? draftGroups() : null;
        // A save already carrying this draft (Done was just tapped) is adopted:
        // its result is handled as unattended, and nothing is posted twice.
        var cur = saving.inflight;
        var adopted = groups && cur && !saving.queued && cur.json === JSON.stringify(groups);
        if (cur) cur.who = 'unattended';
        if (saving.queued) saving.queued.who = 'unattended';
        var pending = groups && !adopted ? save(groups, 'unattended') : null;
        if (pending || adopted) waitForSave();
        clearHold();
        closeMenu();
        if (sheet) { var s = sheet; sheet = null; s.ui.close(null); }
        if (editing) leave();
        if (pending) pending.then(unattended);
    }

    function editDown(e) {
        bump();
        var cell = cellOf(e.target);
        if (locked()) { if (cell) e.preventDefault(); return; }
        if (!cell || drag || menu || sheet) {
            if (cell || drag || menu || sheet || rename) return;
            var title = e.target.closest('.hub-pane-title');
            if (title) {
                // A tap on a section's name renames it (a drag from it does nothing).
                press = { pid: e.pointerId, x: e.clientX, y: e.clientY, t0: performance.now(), title: paneKey(title.closest('.hub-pane')) };
            } else if (!e.target.closest('.he-bar, .bdh-toasts, .he-menu, .he-ui, .hub-kb')) {
                press = { pid: e.pointerId, x: e.clientX, y: e.clientY, t0: performance.now(), empty: true };
            }
            return;
        }
        if (e.pointerType === 'mouse' && e.button !== 0) return;
        e.preventDefault();
        press = { cell: cell, pid: e.pointerId, x: e.clientX, y: e.clientY, t0: performance.now() };
        press.timer = setTimeout(function () {
            if (press && press.cell === cell) { var p = press; press = null; startDrag(cell, p.lastX || p.x, p.lastY || p.y, p.pid); }
        }, HOLD_MS);
    }
    function editMove(e) {
        press.lastX = e.clientX;
        press.lastY = e.clientY;
        if (Math.hypot(e.clientX - press.x, e.clientY - press.y) <= PICK_PX) return;
        var p = press;
        press = null;
        clearTimeout(p.timer);
        if (p.cell) startDrag(p.cell, e.clientX, e.clientY, p.pid);
    }
    function editUp(e) {
        var p = press;
        press = null;
        clearTimeout(p.timer);
        if (p.title) { startRename(p.title); return; }
        if (performance.now() - p.t0 >= HOLD_MS) return;
        if (p.empty) { onDone(); return; }
        openMenu(p.cell, true);
    }

    // --- Dragging ----------------------------------------------------------------------

    function startDrag(cell, x, y, pid) {
        if (drag || !editing || locked()) return;
        var r = cell.getBoundingClientRect();
        var ph = el('div', 'he-ph hub-tile-' + sizeOf(cell));
        drag = {
            cell: cell, ph: ph, pid: pid, x: x, y: y, dx: x - r.left, dy: y - r.top,
            over: null, overAt: 0, done: null, before: snapshot(), raf: 0, pill: null, pillAt: 0,
        };
        cell.parentNode.insertBefore(ph, cell);
        cell.classList.remove('he-lift');
        cell.classList.add('he-drag');
        cell.style.width = r.width + 'px';
        cell.style.height = r.height + 'px';
        cell.style.left = '0px';
        cell.style.top = '0px';
        cell.style.transition = 'none';
        cell.style.transform = 'translate(' + r.left + 'px,' + r.top + 'px)';
        try { cell.setPointerCapture(pid); } catch (err) { /* already released: the next touch drags */ }
        body.classList.add('he-dragging');
        syncEmpties();
        drag.raf = requestAnimationFrame(dragFrame);
    }

    function dragFrame(now) {
        if (!drag) return;
        var d = drag;
        d.cell.style.transform = 'translate(' + (d.x - d.dx) + 'px,' + (d.y - d.dy) + 'px)';
        autoScroll(d);
        hitTest(d, now);
        d.raf = requestAnimationFrame(dragFrame);
    }

    function autoScroll(d) {
        var on = { l: false, r: false, t: false, b: false };
        if (!narrow.matches) {
            if (d.x < 120) { view.scrollLeft -= Math.ceil((120 - d.x) / 6); on.l = true; }
            else if (d.x > window.innerWidth - 120) { view.scrollLeft += Math.ceil((d.x - window.innerWidth + 120) / 6); on.r = true; }
        } else {
            var bottom = window.innerHeight - (bar ? bar.offsetHeight : 0), sc = yScroller();
            if (d.y < 80) { sc.scrollTop -= Math.ceil((80 - d.y) / 5); on.t = true; }
            else if (d.y > bottom - 80) { sc.scrollTop += Math.ceil((d.y - bottom + 80) / 5); on.b = true; }
        }
        if (edges) edges.forEach(function (e, i) { e.classList.toggle('is-on', on['lrtb'[i]]); });
    }

    // On a phone the home page scrolls the body, not the window (both html and
    // body are overflow:auto), so window.scrollBy does nothing there.
    function yScroller() {
        var s = getComputedStyle(body).overflowY;
        if ((s === 'auto' || s === 'scroll') && body.scrollHeight > body.clientHeight) return body;
        return document.scrollingElement || document.documentElement;
    }

    function hitTest(d, now) {
        var target = document.elementFromPoint(d.x, d.y);
        if (!target) return;
        var pill = target.closest('.he-pills button[data-key]');
        if (pill) {
            if (d.pill !== pill) { if (d.pill) d.pill.classList.remove('is-over'); d.pill = pill; d.pillAt = now; pill.classList.add('is-over'); }
            else if (now - d.pillAt >= PILL_MS && d.pillAt) { d.pillAt = 0; goTo(pill.getAttribute('data-key')); }
            return;
        }
        if (d.pill) { d.pill.classList.remove('is-over'); d.pill = null; }
        var over = cellOf(target) || target.closest('.he-empty') || target.closest('.he-ph') || target.closest('.hub-tiles');
        if (over && over.classList.contains('hub-cell') && over.hidden) over = null;
        if (over !== d.over) { d.over = over; d.overAt = now; return; }
        if (!over || over === d.done || over.classList.contains('he-ph') || now - d.overAt < REORDER_MS) return;
        d.done = over;
        var ph = d.ph;
        if (over.classList.contains('he-empty')) {
            flip(function () { over.parentNode.insertBefore(ph, over); syncEmpties(); });
        } else if (over.classList.contains('hub-tiles')) {
            if (ph.parentNode === over && !ph.nextElementSibling) return;
            if (ph.parentNode === over) return;
            flip(function () { over.appendChild(ph); syncEmpties(); });
        } else {
            var grid = over.parentNode;
            var list = Array.prototype.slice.call(grid.children);
            var after = ph.parentNode === grid && list.indexOf(ph) < list.indexOf(over);
            flip(function () {
                grid.insertBefore(ph, after ? over.nextSibling : over);
                syncEmpties();
            });
        }
    }

    function endDrag(instant) {
        var d = drag;
        if (!d) return;
        drag = null;
        cancelAnimationFrame(d.raf);
        if (d.pill) d.pill.classList.remove('is-over');
        if (edges) edges.forEach(function (e) { e.classList.remove('is-on'); });
        var from = d.cell.getBoundingClientRect();
        try { d.cell.releasePointerCapture(d.pid); } catch (err) { /* gone */ }
        d.ph.parentNode.insertBefore(d.cell, d.ph);
        d.ph.remove();
        d.cell.classList.remove('he-drag');
        ['width', 'height', 'left', 'top', 'transform', 'transition'].forEach(function (p) { d.cell.style[p] = ''; });
        body.classList.remove('he-dragging');
        syncEmpties();
        var now = snapshot();
        if (!same(now, d.before)) { undo.push(d.before); if (bar) bar.undo.disabled = false; }
        bump();
        if (instant) return;
        var to = d.cell.getBoundingClientRect();
        var dx = from.left - to.left, dy = from.top - to.top;
        if (Math.abs(dx) < 1 && Math.abs(dy) < 1) return;
        d.cell.style.transition = 'none';
        d.cell.style.transform = 'translate(' + dx + 'px,' + dy + 'px)';
        void d.cell.offsetWidth;
        d.cell.style.transition = 'transform ' + FLIP_MS + 'ms ease';
        d.cell.style.transform = '';
        setTimeout(function () { if (!d.cell.style.transform) d.cell.style.transition = ''; }, FLIP_MS + 50);
    }

    function onKey(e) {
        if (dead || !editing || menu || sheet || rename) return;
        var title = e.target.closest && e.target.closest('.hub-pane-title.he-ui');
        if (title && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); startRename(paneKey(title.closest('.hub-pane'))); return; }
        if (e.key === 'Escape') { e.preventDefault(); onCancelEdit(); }
        else if (e.key === 'Enter' && !(e.target.closest && e.target.closest('button, a, input'))) { e.preventDefault(); onDone(); }
        else bump();
    }

    // --- Wiring --------------------------------------------------------------------------

    var listeners = [
        [sections, 'pointerdown', onDown],
        [document, 'pointerdown', function (e) { if (editing && !sections.contains(e.target)) onDown(e); }],
        [document, 'pointermove', onMove],
        [document, 'pointerup', onUp],
        [document, 'pointercancel', onCancel],
        [sections, 'contextmenu', onContextMenu],
        [sections, 'touchmove', onTouchMove, { passive: false }],
        [sections, 'touchstart', onTouchStart, { passive: true }],
        [document, 'touchend', onTouchEnd, { passive: true }],
        [view, 'scroll', onScroll, { passive: true }],
        [window, 'scroll', onScroll, { passive: true }],
        [document, 'keydown', onKey],
        [document, 'click', function (e) {
            // In edit mode a tile is something to move, not a link.
            if (editing && cellOf(e.target)) { e.preventDefault(); e.stopPropagation(); }
        }, true],
        [document, 'bdh:alert-show', onAlert],
    ];
    listeners.forEach(function (l) { l[0].addEventListener(l[1], l[2], l[3]); });
    function detach() { listeners.forEach(function (l) { l[0].removeEventListener(l[1], l[2], l[3]); }); }

    renderSnap = snapshot();
    noteLayout(base.layout);
    base.layout.groups.forEach(function (g) { g.tiles.forEach(function (t) { if (!cellById(t.id)) undrawn[t.id] = 1; }); });

    window.hubEdit = {
        active: function () { return editing; },
        busy: function () { return editing || !!menu || !!sheet || !!saving.inflight || !!saving.queued; },
        statusSeen: function (d) { if (d && d.can_edit === false) demote(); },
        requestReload: requestReload,
        debug: debug,
        // For the touch and performance checks on a real screen.
        _enter: enter,
        _leave: function () { if (editing) { restore(start); leave(); } },
        _drag: function (cell, x, y) { startDrag(cell, x, y, -1); },
        _move: function (x, y) { if (drag) { drag.x = x; drag.y = y; } },
        _drop: function () { endDrag(false); },
        _idle: function () { onIdle(); },
        _saving: function () { return [!!saving.inflight, !!saving.queued]; },
        // Tests only: shorter request timeouts, and a reload asked for ms ago.
        _timeouts: function (save, verify) { SAVE_TIMEOUT_MS = save; VERIFY_TIMEOUT_MS = verify; },
        _ageReload: function (ms) { reloadAt = Date.now() - ms; },
        _draft: function () { return draftGroups(); },
        _save: function (groups, who) { return save(groups, who || 'attended'); },
        _sections: function () { return secs.map(function (g) { return { key: g.key, title: g.title }; }); },
    };
})();
