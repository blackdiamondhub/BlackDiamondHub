(expect) => {
    // Layout checks for one page as it is now (tests/phone_layout.py).
    // covered: text, controls or list rows that a fixed or sticky element paints
    //          over, even where the screen edge cuts them off (pointer-events:none
    //          overlays such as the scroll hint count too). Once the page has been
    //          scrolled, what passes under a full-width bar pinned to the top is
    //          scrolled away, not covered.
    // clipped: header controls outside the screen, cut off by an overflow
    //          ancestor, or smaller than 48x48.
    // hit:     each control takes a tap at its middle: pinned ones where they
    //          are, the rest scrolled to the middle of the screen.
    // missing: selectors in `expect` with no element on the page to see.
    var SEL = 'a[href], button, input:not([type=hidden]), select, textarea, summary, '
        + '[role=button], [role=switch], [role=link], [tabindex]:not([tabindex="-1"])';
    var MIN = 48;
    var vw = document.documentElement.clientWidth, vh = innerHeight;
    // <body> scrolls itself when html and body are 100% high with overflow set.
    function boxes() { return [document.documentElement, document.body].concat(Array.prototype.slice.call(document.querySelectorAll('body *'))); }

    // The part of an element's box that can paint: its border box cut by every
    // clip that really applies to it. A clip-path clips all of an element's
    // descendants; `clip` and overflow only clip what has the element in its
    // containing-block chain (an absolute child of a static box escapes it).
    function cbOf(e) {
        var pos = getComputedStyle(e).position;
        if (pos !== 'absolute' && pos !== 'fixed') return e.parentElement;
        for (var a = e.parentElement; a; a = a.parentElement) {
            var s = getComputedStyle(a);
            if (s.transform !== 'none' || s.perspective !== 'none' || s.filter !== 'none'
                || /paint|layout|strict|content/.test(s.contain || '')) return a;
            if (pos === 'absolute' && s.position !== 'static') return a;
        }
        return null;  // the viewport
    }
    function len(v, size) {
        var m = /^(-?[\d.]+)(px|%)?$/.exec(v);
        if (!m) return null;
        return m[2] === '%' ? size * parseFloat(m[1]) / 100 : parseFloat(m[1]);
    }
    function clipPathBox(e, r) {
        var m = /^inset\(([^)]*)\)/.exec(getComputedStyle(e).clipPath);
        if (!m) return null;  // none, or a shape we don't measure: treated as not clipping
        var v = m[1].split(/\s+round\s+/)[0].trim().split(/\s+/);
        v = [v[0], v[1] || v[0], v[2] || v[0], v[3] || v[1] || v[0]];
        var t = len(v[0], r.height), rt = len(v[1], r.width), b = len(v[2], r.height), l = len(v[3], r.width);
        if ([t, rt, b, l].indexOf(null) >= 0) return null;
        return { left: r.left + l, top: r.top + t, right: r.right - rt, bottom: r.bottom - b };
    }
    function clipRectBox(e, r) {
        var s = getComputedStyle(e);
        if (s.position !== 'absolute' && s.position !== 'fixed') return null;
        var m = /^rect\(([^)]*)\)/.exec(s.clip);
        if (!m) return null;
        var v = m[1].split(/[\s,]+/).filter(Boolean);
        function at(i, auto) { return v[i] === 'auto' ? auto : len(v[i], 0); }
        var t = at(0, 0), rt = at(1, r.width), b = at(2, r.height), l = at(3, 0);
        if ([t, rt, b, l].indexOf(null) >= 0) return null;
        return { left: r.left + l, top: r.top + t, right: r.left + rt, bottom: r.top + b };
    }
    function cut(a, b) {
        return { left: Math.max(a.left, b.left), top: Math.max(a.top, b.top),
                 right: Math.min(a.right, b.right), bottom: Math.min(a.bottom, b.bottom) };
    }
    function paintable(el) {
        var r = el.getBoundingClientRect(), v = { left: r.left, top: r.top, right: r.right, bottom: r.bottom }, c;
        for (var e = el; e && e.nodeType === 1; e = e.parentElement) {
            c = clipPathBox(e, e.getBoundingClientRect());
            if (c) v = cut(v, c);
        }
        for (var a = el; a; a = cbOf(a)) {
            var ar = a.getBoundingClientRect();
            c = clipRectBox(a, ar);
            if (c) v = cut(v, c);
            if (a === el || a === document.documentElement || a === document.body) continue;
            var s = getComputedStyle(a), pad = {
                left: ar.left + a.clientLeft, top: ar.top + a.clientTop,
                right: ar.left + a.clientLeft + a.clientWidth, bottom: ar.top + a.clientTop + a.clientHeight };
            if (s.overflowX !== 'visible') v = cut(v, { left: pad.left, right: pad.right, top: -Infinity, bottom: Infinity });
            if (s.overflowY !== 'visible') v = cut(v, { top: pad.top, bottom: pad.bottom, left: -Infinity, right: Infinity });
        }
        return v;
    }
    function shown(el) {
        if (el.closest('[aria-hidden="true"], [inert], .visually-hidden, .sr-only')) return false;
        // Inside a closed <details>, only its summary is on the page.
        for (var d = el.closest('details:not([open])'); d; d = d.parentElement && d.parentElement.closest('details:not([open])')) {
            var sum = d.querySelector(':scope > summary');
            if (!sum || !sum.contains(el)) return false;
        }
        for (var e = el; e && e.nodeType === 1; e = e.parentElement) {
            var cs = getComputedStyle(e);
            if (cs.display === 'none' || cs.visibility === 'hidden' || cs.visibility === 'collapse') return false;
            if (e !== el && parseFloat(cs.opacity) < 0.05) return false;
        }
        // Screen-reader-only by any technique (clipped to nothing, or inside a box
        // too small to show it) leaves less than 2 px that can paint.
        var v = paintable(el);
        return v.right - v.left >= 2 && v.bottom - v.top >= 2;
    }
    function name(el) {
        var s = el.tagName.toLowerCase();
        if (el.id) s += '#' + el.id;
        else if (el.className && typeof el.className === 'string') s += '.' + el.className.trim().split(/\s+/).slice(0, 2).join('.');
        var t = (el.getAttribute('aria-label') || el.textContent || el.value || '').replace(/\s+/g, ' ').trim();
        return s + (t ? ' "' + t.slice(0, 40) + '"' : '');
    }
    function inter(a, b) {
        var l = Math.max(a.left, b.left), t = Math.max(a.top, b.top);
        var r = Math.min(a.right, b.right), btm = Math.min(a.bottom, b.bottom);
        return r - l >= 2 && btm - t >= 2 ? { left: l, top: t, right: r, bottom: btm } : null;
    }
    function pinned(el) {
        for (var e = el; e && e.nodeType === 1; e = e.parentElement) {
            var p = getComputedStyle(e).position;
            if (p === 'fixed' || p === 'sticky') return e;
        }
        return null;
    }
    function related(a, b) { return a === b || a.contains(b) || b.contains(a); }
    function hitsTarget(hit, el) {
        if (!hit) return false;
        if (el.contains(hit) || hit === el) return true;
        var lbl = hit.closest('label');
        if (lbl && (lbl.control === el || lbl.contains(el))) return true;
        return el.tagName === 'LABEL' && !!el.control && (el.control === hit || el.control.contains(hit));
    }

    // 0. What the page must show.
    var missing = (expect || []).filter(function (sel) {
        return !Array.prototype.some.call(document.querySelectorAll(sel), shown);
    });

    var all = Array.prototype.filter.call(document.querySelectorAll(SEL), shown);
    var overlays = Array.prototype.filter.call(document.querySelectorAll('body *'), function (e) {
        var p = getComputedStyle(e).position;
        return (p === 'fixed' || p === 'sticky') && shown(e) && parseFloat(getComputedStyle(e).opacity) >= 0.05;
    });
    var scrolled = scrollY > 0 || boxes().some(function (e) { return e.scrollTop > 0; });
    var view = { left: 0, top: 0, right: vw, bottom: vh };
    if (scrolled) {
        overlays.forEach(function (o) {
            var r = o.getBoundingClientRect();
            if (r.top <= 0.5 && r.width >= vw * 0.9 && r.bottom < vh / 3) view.top = Math.max(view.top, r.bottom);
        });
    }
    var covered = [], clipped = [], hit = [], seen = {};

    // 1. Nothing pinned paints over text, a control or a row, whole or cut off.
    var targets = all.concat(Array.prototype.filter.call(
        document.querySelectorAll('.hst-row, .hst-app, [role=listitem], li'), shown)).map(function (el) {
        return { el: el, r: el.getBoundingClientRect(), label: null };
    });
    var walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT), range = document.createRange();
    for (var n = walk.nextNode(); n; n = walk.nextNode()) {
        if (!/\S/.test(n.nodeValue) || !n.parentElement || !shown(n.parentElement)) continue;
        range.selectNodeContents(n);
        Array.prototype.forEach.call(range.getClientRects(), function (r) {
            targets.push({ el: n.parentElement, r: r, label: 'text "' + n.nodeValue.trim().slice(0, 40) + '"' });
        });
    }
    targets.forEach(function (t) {
        var on = inter(t.r, view);
        if (!on) return;
        overlays.forEach(function (o) {
            if (related(o, t.el)) return;
            var cut = inter(on, o.getBoundingClientRect());
            if (!cut) return;
            var x = (cut.left + cut.right) / 2, y = (cut.top + cut.bottom) / 2;
            var saved = o.style.pointerEvents;
            o.style.setProperty('pointer-events', 'auto', 'important');
            var stack = document.elementsFromPoint(x, y);
            o.style.pointerEvents = saved;
            var io = stack.findIndex(function (s) { return o === s || o.contains(s); });
            var ie = stack.findIndex(function (s) { return related(s, t.el); });
            if (io >= 0 && (ie < 0 || io < ie)) {
                var msg = (t.label || name(t.el)) + ' under ' + name(o);
                if (!seen[msg]) { seen[msg] = 1; covered.push(msg); }
            }
        });
    });

    // 2. Header controls: whole, on screen, not cut off, big enough to tap.
    var bar = document.querySelector('nav.navbar');
    if (bar) {
        Array.prototype.filter.call(bar.querySelectorAll(SEL), shown).forEach(function (el) {
            if (el.closest('.dropdown-menu, .hub-menu')) return;
            var r = el.getBoundingClientRect();
            if (r.left < -0.5 || r.right > vw + 0.5 || r.top < -0.5) clipped.push(name(el) + ' off screen');
            for (var a = el.parentElement; a && a !== document.body; a = a.parentElement) {
                var cs = getComputedStyle(a);
                if (cs.overflowX !== 'visible' || cs.overflowY !== 'visible' || cs.clipPath !== 'none') {
                    var ar = a.getBoundingClientRect();
                    if (r.left < ar.left - 0.5 || r.right > ar.right + 0.5 || r.top < ar.top - 0.5 || r.bottom > ar.bottom + 0.5) {
                        clipped.push(name(el) + ' cut off by ' + name(a));
                        break;
                    }
                }
            }
            if (r.width < MIN - 0.5 || r.height < MIN - 0.5) clipped.push(name(el) + ' ' + Math.round(r.width) + 'x' + Math.round(r.height));
        });
    }

    // 3. Each control takes the tap. Pinned ones are tried where they are; the
    //    rest scrolled to the middle of the screen. (Scroll positions are put back.)
    var sx = scrollX, sy = scrollY, inner = [];
    boxes().forEach(function (e) { if (e.scrollTop) inner.push([e, e.scrollTop]); });
    function tap(el) {
        var r = el.getBoundingClientRect();
        var x = Math.min(Math.max(r.left + r.width / 2, 1), vw - 1), y = r.top + r.height / 2;
        if (y < 0 || y > vh) return;
        var h = document.elementFromPoint(x, y);
        if (!hitsTarget(h, el)) hit.push(name(el) + ' -> ' + (h ? name(h) : 'nothing'));
    }
    all.filter(pinned).forEach(tap);
    all.forEach(function (el) {
        if (pinned(el)) return;
        if (el.getBoundingClientRect().height > vh - 140) return;
        el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
        tap(el);
    });
    boxes().forEach(function (e) { if (e.scrollTop) e.scrollTop = 0; });
    inner.forEach(function (p) { p[0].scrollTop = p[1]; });
    scrollTo({ left: sx, top: sy, behavior: 'instant' });

    return { covered: covered, clipped: clipped, hit: hit, missing: missing, controls: all.length };
}
