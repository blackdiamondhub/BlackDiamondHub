() => {
    // Layout checks for one page as it is now (tests/phone_layout.py).
    // covered: interactive elements a fixed or sticky element paints over at rest
    //          (pointer-events:none overlays such as the scroll hint count too).
    // clipped: header controls outside the screen, cut off by an overflow
    //          ancestor, or smaller than 44x44.
    // hit:     interactive elements that, scrolled to the middle of the screen,
    //          don't get the tap.
    var SEL = 'a[href], button, input:not([type=hidden]), select, textarea, summary, '
        + '[role=button], [role=switch], [role=link], [tabindex]:not([tabindex="-1"])';
    var vw = document.documentElement.clientWidth, vh = innerHeight;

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
        var r = el.getBoundingClientRect();
        return r.width >= 2 && r.height >= 2;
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
    function whole(r) { return r.left >= -0.5 && r.top >= -0.5 && r.right <= vw + 0.5 && r.bottom <= vh + 0.5; }

    var all = Array.prototype.filter.call(document.querySelectorAll(SEL), shown);
    var overlays = Array.prototype.filter.call(document.querySelectorAll('body *'), function (e) {
        var p = getComputedStyle(e).position;
        return (p === 'fixed' || p === 'sticky') && shown(e) && parseFloat(getComputedStyle(e).opacity) >= 0.05;
    });
    var covered = [], clipped = [], hit = [];
    var screen = { left: 0, top: 0, right: vw, bottom: vh };

    // 1. At rest: nothing pinned paints over a control or list row that is wholly
    //    on screen. (A hint over the row the screen cuts off is what it is for.)
    var rows = Array.prototype.filter.call(document.querySelectorAll('.hst-row, .hst-app, [role=listitem], li'), shown);
    all.concat(rows).forEach(function (el) {
        var r = el.getBoundingClientRect(), on = inter(r, screen);
        if (!on || !whole(r)) return;
        overlays.forEach(function (o) {
            if (related(o, el)) return;
            var cut = inter(on, o.getBoundingClientRect());
            if (!cut) return;
            var x = (cut.left + cut.right) / 2, y = (cut.top + cut.bottom) / 2;
            var saved = o.style.pointerEvents;
            o.style.setProperty('pointer-events', 'auto', 'important');
            var stack = document.elementsFromPoint(x, y);
            o.style.pointerEvents = saved;
            var io = stack.findIndex(function (s) { return o === s || o.contains(s); });
            var ie = stack.findIndex(function (s) { return related(s, el); });
            if (io >= 0 && (ie < 0 || io < ie)) covered.push(name(el) + ' under ' + name(o));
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
            if (r.width < 43.5 || r.height < 43.5) clipped.push(name(el) + ' ' + Math.round(r.width) + 'x' + Math.round(r.height));
        });
    }

    // 3. Scrolled to the middle, each control gets the tap. (Scroll position is put back.)
    var sx = scrollX, sy = scrollY, scrolled = [];
    all.forEach(function (el) {
        if (pinned(el)) return;
        var r = el.getBoundingClientRect();
        if (r.height > vh - 140) return;
        el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
        for (var s = el.parentElement; s; s = s.parentElement) if (s.scrollTop) scrolled.push([s, 0]);
        r = el.getBoundingClientRect();
        var x = Math.min(Math.max(r.left + r.width / 2, 1), vw - 1), y = r.top + r.height / 2;
        if (y < 0 || y > vh) return;
        var h = document.elementFromPoint(x, y);
        if (!hitsTarget(h, el)) hit.push(name(el) + ' -> ' + (h ? name(h) : 'nothing'));
    });
    scrolled.forEach(function (p) { p[0].scrollTop = 0; });
    scrollTo({ left: sx, top: sy, behavior: 'instant' });

    return { covered: covered, clipped: clipped, hit: hit, controls: all.length };
}
