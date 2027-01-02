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
    // cut:     hold labels or second lines cut off ("..." or running out of the button).
    // small:   controls whose tap box is under 48x48 (not in the default checks;
    //          ask for it with problems(report, ("small",))).
    // "Shown" means two things here: what paints here now (covered, header) and
    // what scrolling, the page's or an inner scroller's, can bring into view
    // (controls to tap, missing, cut).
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
    // `reach`: what scrolling can bring into view, so a scroller (overflow auto or
    // scroll, the page's or an inner one) doesn't cut; hidden and clip still do.
    // Without it: what paints here now.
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
    function scrolls(v) { return v === 'auto' || v === 'scroll'; }
    // How far a scroller can still move its content along one axis to bring
    // [lo, hi] into its scrollport [plo, phi]: `back` toward the start (its
    // scroll position), `on` toward the end (what is left to scroll).
    function shiftBy(lo, hi, plo, phi, back, on) {
        var d = 0;
        if (hi > phi) d = Math.max(phi - hi, Math.min(0, plo - lo));
        else if (lo < plo) d = Math.min(plo - lo, Math.max(0, phi - hi));
        return Math.max(-on, Math.min(back, d));
    }
    // `start`: a box inside el to begin with instead of its border box (a line of
    // its text); el's own overflow and clip-path then cut it too.
    function paintable(el, reach, start) {
        var r = start || el.getBoundingClientRect(), v = { left: r.left, top: r.top, right: r.right, bottom: r.bottom }, c;
        // In reach mode a scroller doesn't cut: it moves what is inside it as far
        // as it can still scroll toward its scrollport, which then cuts it; the
        // clips outside it apply to where it has moved. moved: [scroller, dx, dy].
        var moved = [];
        for (var a = el; a; a = cbOf(a)) {
            var ar = a.getBoundingClientRect();
            if ((a === el && !start) || a === document.documentElement || a === document.body) {
                c = clipRectBox(a, ar);
                if (c) v = cut(v, c);
                continue;
            }
            var s = getComputedStyle(a), pad = {
                left: ar.left + a.clientLeft, top: ar.top + a.clientTop,
                right: ar.left + a.clientLeft + a.clientWidth, bottom: ar.top + a.clientTop + a.clientHeight };
            if (reach && a !== el && (scrolls(s.overflowX) || scrolls(s.overflowY))) {
                var dx = scrolls(s.overflowX) ? shiftBy(v.left, v.right, pad.left, pad.right,
                    a.scrollLeft, a.scrollWidth - a.clientWidth - a.scrollLeft) : 0;
                var dy = scrolls(s.overflowY) ? shiftBy(v.top, v.bottom, pad.top, pad.bottom,
                    a.scrollTop, a.scrollHeight - a.clientHeight - a.scrollTop) : 0;
                v = { left: v.left + dx, right: v.right + dx, top: v.top + dy, bottom: v.bottom + dy };
                if (dx || dy) moved.push([a, dx, dy]);
            }
            c = clipRectBox(a, ar);
            if (c) v = cut(v, c);
            if (s.overflowX !== 'visible') v = cut(v, { left: pad.left, right: pad.right, top: -Infinity, bottom: Infinity });
            if (s.overflowY !== 'visible') v = cut(v, { top: pad.top, bottom: pad.bottom, left: -Infinity, right: Infinity });
        }
        // A clip-path cuts all of an element's descendants, wherever the scrollers
        // around it have moved it.
        for (var e = el; e && e.nodeType === 1; e = e.parentElement) {
            var er = e.getBoundingClientRect(), ox = 0, oy = 0;
            moved.forEach(function (m) { if (m[0] !== e && m[0].contains(e)) { ox += m[1]; oy += m[2]; } });
            c = clipPathBox(e, { left: er.left + ox, top: er.top + oy, right: er.right + ox, bottom: er.bottom + oy,
                                 width: er.width, height: er.height });
            if (c) v = cut(v, c);
        }
        return v;
    }
    // Hidden for sight by style alone (not by size: see shown()).
    function styled(el) {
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
        return true;
    }
    function shown(el, reach) {
        if (!styled(el)) return false;
        // Screen-reader-only by any technique (clipped to nothing, or inside a box
        // too small to show it) leaves less than 2 px that can paint.
        var v = paintable(el, reach);
        return v.right - v.left >= 2 && v.bottom - v.top >= 2;
    }
    function now(el) { return shown(el, false); }
    // The scrollers that can move el (innermost first), the page's own excluded:
    // paintable() doesn't cut to the screen, so the page's scroll never decides.
    function scrollersOf(el) {
        var out = [];
        for (var a = el.parentElement; a && a !== document.body && a !== document.documentElement; a = a.parentElement) {
            var s = getComputedStyle(a);
            if ((scrolls(s.overflowY) && a.scrollHeight > a.clientHeight + 1)
                || (scrolls(s.overflowX) && a.scrollWidth > a.clientWidth + 1)) out.push(a);
        }
        return out;
    }
    // All of el paints here now (no clip cuts any of it).
    function whole(el) {
        if (!styled(el)) return false;
        var v = paintable(el, false), r = el.getBoundingClientRect();
        return v.left <= r.left + 1 && v.top <= r.top + 1 && v.right >= r.right - 1 && v.bottom >= r.bottom - 1;
    }
    // Runs fn with el scrolled to where it paints now (all of it, with `all`),
    // then puts every scroll back.
    // paintable(el, true) moves each scroller only as far as its own scrollport,
    // which a clipping panel around a scroller taller than the panel still cuts;
    // so this really scrolls: el into view, then each scroller from its start to
    // its end in steps, until el paints or there is no more scroll. Returns
    // fn's result, or undefined when nothing brings el into view.
    function atReach(el, fn, all) {
        var ok = all ? whole : now;
        if (ok(el)) return fn();
        if (!styled(el)) return undefined;
        var sc = scrollersOf(el);
        if (!sc.length) return undefined;
        var saved = sc.map(function (s) { return [s, s.scrollLeft, s.scrollTop]; }), wx = scrollX, wy = scrollY;
        try {
            // Centred in each scroller, innermost first. Not scrollIntoView: that also
            // scrolls overflow:hidden boxes, which no one can scroll by hand.
            sc.forEach(function (s) {
                var er = el.getBoundingClientRect(), sr = s.getBoundingClientRect();
                s.scrollTo({ behavior: 'instant',
                    top: s.scrollTop + (er.top + er.height / 2) - (sr.top + s.clientTop + s.clientHeight / 2),
                    left: s.scrollLeft + (er.left + er.width / 2) - (sr.left + s.clientLeft + s.clientWidth / 2) });
            });
            if (ok(el)) return fn();
            var r = el.getBoundingClientRect();
            for (var i = 0; i < sc.length; i++) {
                var s = sc[i];
                var axes = [['scrollTop', s.scrollHeight - s.clientHeight, s.clientHeight, r.height],
                            ['scrollLeft', s.scrollWidth - s.clientWidth, s.clientWidth, r.width]];
                for (var k = 0; k < 2; k++) {
                    var prop = axes[k][0], end = axes[k][1], was = s[prop];
                    if (end < 1) continue;
                    var step = Math.max(8, Math.min(axes[k][3] || 8, axes[k][2] / 2));
                    for (var p = 0; ; p += step) {
                        var o = {}; o[prop === 'scrollTop' ? 'top' : 'left'] = Math.min(p, end); o.behavior = 'instant';
                        s.scrollTo(o);
                        if (ok(el)) return fn();
                        if (p >= end) break;
                    }
                    s[prop] = was;
                }
            }
            return undefined;
        } finally {
            saved.forEach(function (v) { v[0].scrollLeft = v[1]; v[0].scrollTop = v[2]; });
            scrollTo({ left: wx, top: wy, behavior: 'instant' });
        }
    }
    function reachable(el) { return shown(el, true) || atReach(el, function () { return true; }) === true; }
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

    // The check reads the page; it never moves it. Every scroll position (the window's and each
    // scroller's) is the same afterwards, or the check fails: a caller that measured a control
    // before the check presses it where it was (test_holds_ui).
    function scrollState() {
        return [Math.round(scrollX), Math.round(scrollY)].concat(boxes().map(function (e, i) {
            return Math.round(e.scrollTop) || Math.round(e.scrollLeft) ? i + ':' + Math.round(e.scrollLeft) + ',' + Math.round(e.scrollTop) : '';
        }).filter(Boolean)).join(' ');
    }
    var startState = scrollState();

    // 0. What the page must show.
    var missing = (expect || []).filter(function (sel) {
        return !Array.prototype.some.call(document.querySelectorAll(sel), reachable);
    });

    // Controls count where scrolling (the page's or an inner scroller's) can bring them.
    var all = Array.prototype.filter.call(document.querySelectorAll(SEL), reachable);
    var overlays = Array.prototype.filter.call(document.querySelectorAll('body *'), function (e) {
        var p = getComputedStyle(e).position;
        return (p === 'fixed' || p === 'sticky') && now(e) && parseFloat(getComputedStyle(e).opacity) >= 0.05;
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
    //    Only what paints here now: a control scrolled out of an inner scroller
    //    can't be covered where it isn't (step 4 still taps it once scrolled in).
    var targets = all.filter(now).concat(Array.prototype.filter.call(
        document.querySelectorAll('.hst-row, .hst-app, [role=listitem], li'), now)).map(function (el) {
        return { el: el, r: cut(el.getBoundingClientRect(), paintable(el, false)), label: null };
    });
    var walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT), range = document.createRange();
    for (var n = walk.nextNode(); n; n = walk.nextNode()) {
        // Only style hides the text here: a line can run out of its parent's box
        // (overflow visible) and still paint, so each line is cut only by the clips
        // that really apply to it, its parent's own overflow among them.
        if (!/\S/.test(n.nodeValue) || !n.parentElement || !styled(n.parentElement)) continue;
        range.selectNodeContents(n);
        Array.prototype.forEach.call(range.getClientRects(), function (r) {
            var line = paintable(n.parentElement, false, r);
            if (line.right - line.left < 2 || line.bottom - line.top < 2) return;
            targets.push({ el: n.parentElement, r: line, label: 'text "' + n.nodeValue.trim().slice(0, 40) + '"' });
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
        Array.prototype.filter.call(bar.querySelectorAll(SEL), now).forEach(function (el) {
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

    // 2b. Every control's tap box (the control, or its <label> when that is
    //     bigger) is at least 48x48. A link inside running text is exempt
    //     (it is as tall as its line). Reported as `small`, which callers ask for.
    var small = [];
    all.forEach(function (el) {
        // Any one box that is big enough takes the tap: the control's own, or a label's.
        var boxes = [el.getBoundingClientRect()];
        Array.prototype.forEach.call(el.labels || [], function (l) {
            if (styled(l)) boxes.push(l.getBoundingClientRect());
        });
        // A ::after hit area (absolutely positioned, as a.ap-msg-link does)
        // widens the tap box without growing the line. It is measured by
        // hit-testing, not by reading the CSS: points 23 px above, below,
        // left and right of the control's centre must all land on it. Measured where it paints
        // (atReach puts every scroll position back: the check never moves the page).
        var pa = getComputedStyle(el, '::after');
        if (!boxes.some(function (b) { return b.width >= MIN - 0.5 && b.height >= MIN - 0.5; })
                && pa.content && pa.content !== 'none' && pa.position === 'absolute') {
            var ok = atReach(el, function () {
                var c = el.getBoundingClientRect(), cx = (c.left + c.right) / 2, cy = (c.top + c.bottom) / 2;
                var d = MIN / 2 - 1, hw = Math.max(c.width / 2 - 1, d);
                return [[cx - hw, cy], [cx + hw, cy], [cx, cy - d], [cx, cy + d]].every(function (p) {
                    var h = document.elementFromPoint(p[0], p[1]);
                    return !!h && (h === el || el.contains(h));
                });
            }, true);
            if (ok === true) { var c = el.getBoundingClientRect(); boxes.push({ width: Math.max(c.width, MIN), height: MIN }); }
        }
        if (boxes.some(function (b) { return b.width >= MIN - 0.5 && b.height >= MIN - 0.5; })) return;
        if (el.tagName === 'A' && getComputedStyle(el).display === 'inline' && el.parentElement
            && Array.prototype.some.call(el.parentElement.childNodes, function (c) { return c.nodeType === 3 && /\S/.test(c.nodeValue); })) return;
        small.push(name(el) + ' ' + boxes.map(function (b) { return Math.round(b.width) + 'x' + Math.round(b.height); }).join(' / '));
    });

    // 3. Hold text is never cut: a hold's label and second line wrap, they never
    //    end in "..." or run out of the button.
    //    Everything in the label is measured where it paints, with one exception: a
    //    text-free box turning in place. The pending spinner (#528) caught between 0
    //    and 90 degrees sticks out of the label as a turned box, which counts in
    //    scrollWidth/scrollHeight and in the label's range rects, though it moves no
    //    text and paints inside its own circle. holdTurns() holds off the turn
    //    (inline !important beats a running animation) only for a descendant that
    //    - has no text: no DOM text and no ::before/::after content, its own or inside;
    //    - has no translate or scale, and a transform that is a pure 2D rotation
    //      (no translation, scale, skew, flip or 3D) and/or a plain `rotate` angle;
    //    - keeps its centre with the turn held off, so it turns about its middle;
    //    - turns as one piece: nothing inside it has a transform, translate, rotate or
    //      scale of its own or is positioned, and all of it lies within its own box,
    //      so the turn can only swing its content within its own circle, never off
    //      somewhere a child's offset would carry it.
    //    A moved or scaled icon, generated text, an off-centre turn, a turned box
    //    whose content is moved or sticks out, and turned text all still count.
    //    putTurnsBack() restores the inline styles, also when the measuring throws
    //    (the shared text is also used by test_holds_ui.py).
    // turns-in-place: start
    function pseudoText(e) {
        return [e].concat(Array.prototype.slice.call(e.querySelectorAll('*'))).some(function (n) {
            return ['::before', '::after'].some(function (p) {
                return !/^(none|normal|""|'')$/.test(getComputedStyle(n, p).content);
            });
        });
    }
    function turnsInPlace(e) {
        var s = getComputedStyle(e), t = null;
        if ((s.translate && s.translate !== 'none') || (s.scale && s.scale !== 'none')) return false;
        var turned = s.rotate && s.rotate !== 'none';
        if (turned && !/^-?[\d.]+(e-?\d+)?deg$/.test(s.rotate)) return false;
        if (s.transform !== 'none') {
            var m = /^matrix\(([^)]*)\)$/.exec(s.transform);
            if (!m) return false;
            t = m[1].split(',').map(parseFloat);
            var ok = function (v, want) { return Math.abs(v - want) < 1e-3; };
            if (!(ok(t[0] * t[0] + t[1] * t[1], 1) && ok(t[2] * t[2] + t[3] * t[3], 1) && ok(t[0] * t[2] + t[1] * t[3], 0)
                && ok(t[0] * t[3] - t[1] * t[2], 1) && Math.abs(t[4]) < 0.01 && Math.abs(t[5]) < 0.01)) return false;
        }
        return !!t || turned;
    }
    var TURN = ['transform', 'rotate'], MOVES = ['transform', 'translate', 'rotate', 'scale'];
    function onePiece(e) {
        // Measured with e's own turn held off.
        var box = e.getBoundingClientRect();
        return Array.prototype.every.call(e.querySelectorAll('*'), function (d) {
            var s = getComputedStyle(d);
            if (s.position !== 'static' || MOVES.some(function (p) { return s[p] && s[p] !== 'none'; })) return false;
            var r = d.getBoundingClientRect();
            return (!r.width && !r.height) || (r.left >= box.left - 0.5 && r.right <= box.right + 0.5
                && r.top >= box.top - 0.5 && r.bottom <= box.bottom + 0.5);
        });
    }
    function putTurnsBack(held) {
        held.forEach(function (h) {
            h[1].forEach(function (v) { if (v[1]) h[0].style.setProperty(v[0], v[1], v[2]); else h[0].style.removeProperty(v[0]); });
        });
        held.length = 0;
    }
    function holdTurns(root, held) {
        Array.prototype.forEach.call(root.querySelectorAll('*'), function (e) {
            if (/\S/.test(e.textContent) || pseudoText(e) || !turnsInPlace(e)) return;
            var r1 = e.getBoundingClientRect();
            held.push([e, TURN.map(function (p) { return [p, e.style.getPropertyValue(p), e.style.getPropertyPriority(p)]; })]);
            TURN.forEach(function (p) { e.style.setProperty(p, 'none', 'important'); });
            var r0 = e.getBoundingClientRect();
            if (Math.abs(r1.left + r1.right - r0.left - r0.right) > 1 || Math.abs(r1.top + r1.bottom - r0.top - r0.bottom) > 1
                || !onePiece(e))
                putTurnsBack([held.pop()]);  // turned off its middle, or its content moves on its own: it counts
        });
    }
    // turns-in-place: end
    var holdCut = [];
    Array.prototype.forEach.call(document.querySelectorAll('[data-bdh-hold], .bdh-hold'), function (b) {
        if (!reachable(b)) return;
        // Measured where the hold paints (scrolled there if it must be), so the
        // text and the box it must stay in are at the same scroll position.
        atReach(b, function () {
            var bb = b.getBoundingClientRect();
            Array.prototype.forEach.call(b.querySelectorAll('.lbl, .sub'), function (s) {
                if (!/\S/.test(s.textContent) || !now(s)) return;
                var why = null, held = [];
                try {
                    holdTurns(s, held);
                    if (s.scrollWidth > s.clientWidth + 1 || s.scrollHeight > s.clientHeight + 1) why = 'overflows its box';
                    else {
                        range.selectNodeContents(s);
                        var box = cut(paintable(s, false), { left: bb.left, top: bb.top, right: bb.right, bottom: bb.bottom });
                        Array.prototype.some.call(range.getClientRects(), function (r) {
                            if (r.width < 1) return false;
                            if (r.left < box.left - 1 || r.right > box.right + 1 || r.top < box.top - 1 || r.bottom > box.bottom + 1) { why = 'runs out of the button'; return true; }
                            return false;
                        });
                    }
                } finally {
                    putTurnsBack(held);
                }
                if (why) holdCut.push(name(b) + ' ' + (s.classList.contains('sub') ? 'second line' : 'label') + ' ' + why);
            });
        }, true);
    });

    // 4. Each control takes the tap. Pinned ones are tried where they are; the
    //    rest scrolled to the middle of the screen. (Scroll positions are put back.)
    var sx = scrollX, sy = scrollY, inner = [];
    boxes().forEach(function (e) { if (e.scrollTop || e.scrollLeft) inner.push([e, e.scrollTop, e.scrollLeft]); });
    function tap(el) {
        var r = el.getBoundingClientRect();
        var x = Math.min(Math.max(r.left + r.width / 2, 1), vw - 1), y = r.top + r.height / 2;
        if (y < 0 || y > vh) return;
        var h = document.elementFromPoint(x, y);
        if (!hitsTarget(h, el)) hit.push(name(el) + ' -> ' + (h ? name(h) : 'nothing'));
    }
    all.filter(pinned).forEach(function (el) {
        // A pinned panel that scrolls on its own (the Settings nav at the wall size, once it's
        // longer than the screen) is tapped where its own scroller brings the control in, as
        // the page's controls are below. Step 1 still checks it where it paints now.
        var p = pinned(el), r = el.getBoundingClientRect(), pr = p.getBoundingClientRect();
        if (p !== el && /(auto|scroll)/.test(getComputedStyle(p).overflowY) && p.scrollHeight > p.clientHeight + 1
                && (r.top < pr.top || r.bottom > pr.bottom)) {
            el.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'instant' });
        }
        tap(el);
    });
    all.forEach(function (el) {
        if (pinned(el)) return;
        if (el.getBoundingClientRect().height > vh - 140) return;
        el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
        tap(el);
    });
    boxes().forEach(function (e) { if (e.scrollTop) e.scrollTop = 0; if (e.scrollLeft) e.scrollLeft = 0; });
    inner.forEach(function (p) { p[0].scrollTop = p[1]; p[0].scrollLeft = p[2]; });
    scrollTo({ left: sx, top: sy, behavior: 'instant' });

    var endState = scrollState();
    if (endState !== startState) throw new Error('phone_layout moved the page: ' + startState + ' -> ' + endState);
    return { covered: covered, clipped: clipped, hit: hit, missing: missing, cut: holdCut, small: small, controls: all.length };
}
