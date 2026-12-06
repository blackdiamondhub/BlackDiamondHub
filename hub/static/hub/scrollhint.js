/* A bouncing "more below" chevron on everything that can scroll down.
 *
 * Finds scrollers by itself (the page and any overflow-y:auto|scroll box), so
 * apps get it without doing anything. The chevron hides at the end of the
 * content and while something (a dialog, the keyboard, the screensaver)
 * covers the bottom of the scroller. It never lies over text, a control or a
 * list row, even one the edge cuts off: it sits in the side gutter outside
 * every card (the right one by preference, the same side all the way down),
 * else over a shorter fade under the content, else it hides (see fit()).
 * The side is picked once per page and viewport width (gutter()).
 *
 *   data-scroll-hint="off"   on a scroller or an ancestor: no chevron there
 *                            (on <body>: none on the whole page)
 *   --hub-scroll-hint-bg     colour the fade ends in (default: the background
 *   --hub-scroll-hint-fg     behind the scroller) / the chevron colour
 *   window.hubScrollHint.refresh()   rescan now, e.g. after swapping content
 *                                    (it keeps each scroller's side)
 */
(function () {
    var SLACK = 8, MIN_H = 120, MIN_W = 160;
    var SKIP = { TEXTAREA: 1, SELECT: 1, INPUT: 1, IFRAME: 1, VIDEO: 1, CANVAS: 1 };
    var hints = new Map();  // scroller -> hint element
    var queued = false;

    function isPage(el) { return el === document.body || el === document.documentElement; }

    function overflows(el) { return el.scrollHeight - el.clientHeight > SLACK; }

    function pageScroller() {
        var b = document.body, h = document.documentElement;
        if (b.getAttribute('data-scroll-hint') === 'off') return null;
        var by = getComputedStyle(b).overflowY, hy = getComputedStyle(h).overflowY;
        if ((by === 'auto' || by === 'scroll') && hy !== 'visible' && overflows(b)) return b;
        if (hy !== 'hidden' && !(hy === 'visible' && by === 'hidden') && overflows(h)) return h;
        return null;
    }

    function innerScrollers() {
        var out = [], all = document.body.getElementsByTagName('*');
        for (var i = 0; i < all.length; i++) {
            var el = all[i];
            if (SKIP[el.tagName] || el.classList.contains('hub-scroll-hint')) continue;
            if (el.clientHeight < MIN_H || el.clientWidth < MIN_W || !overflows(el)) continue;
            var oy = getComputedStyle(el).overflowY;
            if (oy !== 'auto' && oy !== 'scroll') continue;
            if (el.closest('[data-scroll-hint="off"]')) continue;
            out.push(el);
        }
        return out;
    }

    function rgb(s) {
        var m = (s || '').match(/[\d.]+/g);
        return m && m.length >= 3 ? m.map(Number) : null;
    }

    // The solid colour behind el, or null over an image/gradient.
    function backdrop(el) {
        for (var n = el; n && n.nodeType === 1; n = n.parentElement) {
            var cs = getComputedStyle(n);
            if (cs.backgroundImage !== 'none') return null;
            var c = rgb(cs.backgroundColor);
            if (c && (c.length < 4 || c[3] >= 0.9)) return c;
        }
        return null;
    }

    function make(el) {
        var hint = document.createElement('div');
        hint.className = 'hub-scroll-hint';
        hint.setAttribute('aria-hidden', 'true');
        hint.innerHTML = '<i class="fas fa-chevron-down"></i>';
        var cs = getComputedStyle(el);
        var bg = cs.getPropertyValue('--hub-scroll-hint-bg').trim();
        var fg = cs.getPropertyValue('--hub-scroll-hint-fg').trim();
        if (!bg) {
            var c = backdrop(isPage(el) ? document.body : el);
            if (c) {
                bg = 'rgb(' + c[0] + ',' + c[1] + ',' + c[2] + ')';
                if (!fg && 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2] > 150) fg = 'rgba(0,0,0,.45)';
            }
        }
        if (bg) hint.style.setProperty('--hub-scroll-hint-bg', bg);
        if (fg) hint.style.setProperty('--hub-scroll-hint-fg', fg);
        // A sibling shares the scroller's stacking context, so a scroller in a
        // dialog gets its chevron above the dialog rather than under it.
        (isPage(el) ? document.body : el.parentNode).appendChild(hint);
        return hint;
    }

    function covered(el, x, y) {
        var hit = document.elementFromPoint(x, y);
        if (!hit) return true;
        if (!isPage(el)) return !(hit === el || el.contains(hit));
        if (document.body.classList.contains('modal-open') || document.querySelector('dialog:modal')) return true;
        for (var n = hit; n && n !== document.body; n = n.parentElement) {
            if (getComputedStyle(n).position !== 'fixed') continue;
            var b = n.getBoundingClientRect();
            if (b.height >= 200 && b.width >= window.innerWidth / 2) return true;
        }
        return false;
    }

    // Controls and rows the hint never lies over, even partly on screen. Text is
    // found node by node; these have no text of their own to find (icons, inputs).
    var TARGET = 'a[href], button, input, select, textarea, summary, label, img, svg, [role=button], '
        + '[role=switch], [role=checkbox], [role=link], [role=listitem], li, tr, .hst-row, .hst-app, '
        + 'audio[controls], video[controls]';
    // What you can tap or type in. It is content wherever it is, and so is
    // anything inside it (an icon in a button): this check comes before any
    // decorative one (see decor() below).
    var CONTROL = 'a[href], button, summary, input, select, textarea, label, [role=button], [role=link], '
        + '[role=menuitem], [role=tab], [role=checkbox], [role=switch], [tabindex]:not([tabindex="-1"]), '
        + '[onclick], [contenteditable]:not([contenteditable="false"]), audio[controls], video[controls]';
    var GRAPHIC = 'svg, img, canvas, picture';
    // A gutter chevron's box is GUTTER wide, centred INSET from the content,
    // or the whole gutter when that is narrower, down to MIN_GUTTER (the 24 px
    // chevron with 8 px either side).
    var GUTTER = 64, MIN_GUTTER = 40, INSET = 38, MIN_BAND = 32, PAD = 6;
    // Scroller -> its latched gutter (gutter()). Kept apart from the hint
    // element: turning the hint off and on again keeps the side.
    var sides = new WeakMap();
    // Phones: a row cut off by the screen edge is cue enough, and there is no room beside it.
    // A phone is at most 600 px wide or at most 500 px tall, so one turned sideways counts (UI rule 23).
    var PHONE = window.matchMedia ? window.matchMedia('(max-width: 600px), (max-height: 500px)') : { matches: false };

    function inBand(r, box) {
        return r.width > 0 && r.height > 0 && r.right > box.left && r.left < box.right
            && r.bottom > box.top && r.top < box.bottom;
    }

    // What clipped() needs to know about an element: the box it clips its
    // contents to (or null), its position, and whether it contains fixed boxes.
    // Only real containing-block triggers hold a fixed box; a query container
    // (container-type) does not, so a fixed control escapes it (#105).
    function layout(a, memo) {
        var k = memo.get(a);
        if (k === undefined) {
            var cs = getComputedStyle(a), contain = cs.contain || '';
            k = {
                clip: cs.overflowX !== 'visible' || cs.overflowY !== 'visible' || /paint|strict|content/.test(contain)
                    ? a.getBoundingClientRect() : null,
                pos: cs.position,
                fixedHome: cs.transform !== 'none' || cs.perspective !== 'none' || cs.filter !== 'none'
                    || (!!cs.backdropFilter && cs.backdropFilter !== 'none') || /paint|layout|strict|content/.test(contain)
                    || /transform|perspective|filter/.test(cs.willChange || ''),
            };
            memo.set(a, k);
        }
        return k;
    }

    // r cut down to what n's clipping ancestors (up to scope) let show. Only
    // the ancestors on n's containing-block chain clip it: an absolute box
    // escapes them up to its positioned ancestor, and a fixed one all of them
    // up to a transformed (filtered, contained...) ancestor, if any.
    function clipped(n, r, scope, memo) {
        var c = { left: r.left, top: r.top, right: r.right, bottom: r.bottom };
        var pos = n.nodeType === 1 ? layout(n, memo).pos : 'static';
        for (var a = n.parentElement; a && a !== scope && a !== document.body; a = a.parentElement) {
            var k = layout(a, memo);
            if (pos === 'fixed' && !k.fixedHome) continue;
            if (pos === 'absolute' && k.pos === 'static' && !k.fixedHome) continue;
            pos = k.pos;
            if (!k.clip) continue;
            c.left = Math.max(c.left, k.clip.left); c.right = Math.min(c.right, k.clip.right);
            c.top = Math.max(c.top, k.clip.top); c.bottom = Math.min(c.bottom, k.clip.bottom);
        }
        c.width = c.right - c.left; c.height = c.bottom - c.top;
        return c.width > 0 && c.height > 0 ? c : null;
    }

    // True if n or an ancestor below scope is position:sticky (cached on n's layout).
    function stuck(n, scope, memo) {
        if (!n || n === scope || n === document.body) return false;
        var k = layout(n, memo);
        if (k.stuck === undefined) k.stuck = k.pos === 'sticky' || stuck(n.parentElement, scope, memo);
        return k.stuck;
    }

    function visible(n) {
        if (n.checkVisibility) return n.checkVisibility({ opacityProperty: true, visibilityProperty: true });
        var cs = getComputedStyle(n);
        return cs.visibility !== 'hidden' && cs.display !== 'none';
    }

    // True if n or an ancestor below scope is a control.
    function inControl(n, scope) {
        var c = n.closest(CONTROL);
        return !!c && c !== scope && scope.contains(c);
    }

    // True if a holds nothing to read or tap: no control in or around it, and
    // either a graphic itself or a box with no visible text inside.
    function graphicOnly(a) {
        if (a.matches(CONTROL) || a.querySelector(CONTROL)) return false;
        if (a.matches(GRAPHIC)) return true;
        var t = document.createTreeWalker(a, NodeFilter.SHOW_TEXT);
        for (var x = t.nextNode(); x; x = t.nextNode()) {
            if (/\S/.test(x.nodeValue) && x.parentElement && visible(x.parentElement)) return false;
        }
        return true;
    }

    // True if n lies in decorative art: a layer that is aria-hidden or, when the
    // page scrolls, position:fixed, and that is graphic-only. Art pinned along
    // the bottom (e.g. a mountain silhouette) would otherwise leave the hint
    // nowhere to go. Neither mark alone makes a layer art: text and controls in
    // a fixed footer or under aria-hidden still count, as content always does.
    function decor(n, scope, page, memo) {
        if (!n || n === scope || n === document.body) return false;
        var k = memo.get(n);
        if (k !== undefined) return k;
        var layer = n.getAttribute('aria-hidden') === 'true'
            || (page && getComputedStyle(n).position === 'fixed');
        k = (layer && graphicOnly(n)) || decor(n.parentElement, scope, page, memo);
        memo.set(n, k);
        return k;
    }

    // What lies in the band: content (text, controls, rows) and cards (boxes
    // with a background or border). Decorative art (decor() above) is neither.
    // Text is never art. With no band, everything in the scroller that scrolls
    // with it (not fixed layers), for gutter(), each marked if it is sticky.
    function contents(el, box) {
        var page = isPage(el), scope = page ? document.body : el;
        var memo = new Map(), art = new Map(), content = [], cards = [];
        var seen = function (r) { return box ? inBand(r, box) : r.width > 0 && r.height > 0; };
        var walk = document.createTreeWalker(scope, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, {
            acceptNode: function (n) {
                return n.nodeType === 1 && (n.classList.contains('hub-scroll-hint')
                    || (!box && getComputedStyle(n).position === 'fixed'))
                    ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
            },
        });
        var range = document.createRange();
        for (var n = walk.nextNode(); n; n = walk.nextNode()) {
            if (n.nodeType === 3) {
                if (!/\S/.test(n.nodeValue) || !n.parentElement || !visible(n.parentElement)) continue;
                range.selectNodeContents(n);
                var rs = range.getClientRects();
                for (var i = 0; i < rs.length; i++) {
                    if (!seen(rs[i])) continue;
                    var c = clipped(n, rs[i], scope, memo);
                    if (!c || !seen(c)) continue;
                    if (!box) c.stuck = stuck(n.parentElement, scope, memo);
                    content.push(c);
                }
                continue;
            }
            var r = n.getBoundingClientRect();
            if (!seen(r)) continue;
            if (!visible(n)) continue;
            var cb = clipped(n, r, scope, memo);
            if (!cb || !seen(cb)) continue;
            if (!box) cb.stuck = stuck(n, scope, memo);
            // Controls first: an icon-only button or summary is never art.
            if (inControl(n, scope)) { content.push(cb); continue; }
            if (decor(n, scope, page, art)) continue;
            if (n.matches(TARGET)) { content.push(cb); continue; }
            var cs = getComputedStyle(n);
            if (cs.backgroundImage !== 'none' || (rgb(cs.backgroundColor) || [0, 0, 0, 0])[3] !== 0
                || parseFloat(cs.borderTopWidth) > 0 || parseFloat(cs.borderLeftWidth) > 0
                || parseFloat(cs.borderRightWidth) > 0 || parseFloat(cs.borderBottomWidth) > 0) cards.push(cb);
        }
        return { content: content, cards: cards };
    }

    // The scroller's gutter: the strip outside all its content and cards that
    // can scroll into the bottom band (h high), the whole way down, on the
    // right if it is at least MIN_GUTTER wide, else on the left. One side per
    // page, so the chevron never changes side as the page scrolls, and a gap
    // between pieces of content is never a gutter. What never reaches the
    // band (a toolbar or heading at the top, whose bottom is above the band at
    // scrollTop 0; a sticky one where it is now) doesn't decide the side.
    // A box as wide as the scroller (a page background) has no edge to cross.
    // {x: centre, w: width} or null. Latched: picked once per scroller, then
    // kept until its width (or the chevron's height) changes or the page
    // finishes loading, so scrolling and rescans (sticky content moving in and
    // out of the band) and turning the hint off and on can hide the chevron or
    // fall back to the fade but never move it to the other side (#105). An
    // empty scroller doesn't latch.
    function gutter(el, left, right, h) {
        var k = sides.get(el);
        if (k && Math.abs(k.left - left) < 1 && Math.abs(k.right - right) < 1 && k.h === h) return k.side;
        // The page scroller is <html> (its scrollTop is the viewport's) or a
        // scrolling <body>, whose own scrollTop is what moves.
        var page = isPage(el), y = el.scrollTop;
        var origin = page ? 0 : el.getBoundingClientRect().top + el.clientTop;
        var band = (page ? window.innerHeight : el.clientHeight) - h;
        var reach = function (r) { return r.bottom - origin + (r.stuck ? 0 : y) > band; };
        var found = contents(el, null), lo = Infinity, hi = -Infinity, side = null;
        found.content.forEach(function (r) {
            if (!reach(r) || r.right <= left || r.left >= right) return;
            lo = Math.min(lo, Math.max(r.left, left)); hi = Math.max(hi, Math.min(r.right, right));
        });
        if (hi > lo) {
            found.cards.forEach(function (r) {
                if (!reach(r) || r.right <= left || r.left >= right) return;
                if (r.right < right - 1) hi = Math.max(hi, r.right);
                if (r.left > left + 1) lo = Math.min(lo, r.left);
            });
            var g = right - hi, x;
            if (g < MIN_GUTTER && lo - left >= MIN_GUTTER) {
                g = lo - left; x = lo - Math.min(INSET, g / 2);
            } else {
                x = hi + Math.min(INSET, g / 2);
            }
            if (g >= MIN_GUTTER) {
                side = { x: x, w: Math.min(GUTTER, 2 * Math.min(Math.abs(x - hi), Math.abs(x - lo), x - left, right - x)) };
            }
        }
        if (found.content.length) sides.set(el, { left: left, right: right, h: h, side: side });
        else sides.delete(el);
        return side;
    }

    // Where the hint can go in the band [bottom - h, bottom] without lying over
    // any text, control or row, even one the screen edge cuts off. Worked out
    // from the boxes themselves, not samples:
    //   {gutter: x, width: w}  a bare chevron in the scroller's gutter (gutter()),
    //                          if nothing pinned there (a fixed bar, a card's
    //                          edge) is in the way
    //   {}                     else the full width, if nothing is there
    //   {height: n}            or the full width, but only the n px under the content
    //   null                   nowhere: no hint
    function fit(el, left, right, top, bottom, h) {
        var box = { left: left, right: right, top: bottom - h, bottom: bottom };
        var found = contents(el, box), side = gutter(el, left, right, h);
        if (side) {
            var gl = side.x - side.w / 2, gr = side.x + side.w / 2;
            var apart = function (r) { return r.right <= gl || r.left >= gr; };
            // Inside a card that fills the band and the gutter is fine; across its edge isn't.
            var around = function (r) {
                return r.left <= gl && r.right >= gr && r.top <= box.top + 1 && r.bottom >= box.bottom - 1;
            };
            if (found.content.every(apart) && found.cards.every(function (r) { return apart(r) || around(r); })) {
                return { gutter: side.x, width: side.w };
            }
        }
        if (!found.content.length) return {};
        var lowest = Math.max.apply(null, found.content.map(function (r) { return r.bottom; }));
        var band = bottom - lowest - PAD;
        return band >= MIN_BAND ? { height: Math.min(band, h) } : null;
    }

    function place(el, hint) {
        if (PHONE.matches) return false;
        var vw = window.innerWidth, vh = window.innerHeight, left, right, top, bottom;
        if (isPage(el)) {
            left = 0; right = vw; top = 0; bottom = vh;
        } else {
            var r = el.getBoundingClientRect();
            left = r.left + el.clientLeft; right = left + el.clientWidth;
            top = r.top + el.clientTop; bottom = top + el.clientHeight;
            // Bottom off screen: the page's own chevron covers it.
            if (bottom > vh + 1 || bottom - Math.max(top, 0) < 60) return false;
            left = Math.max(left, 0); right = Math.min(right, vw); top = Math.max(top, 0);
        }
        var small = bottom - top < 300, h = small ? 48 : 80;
        var spot = fit(el, left, right, top, bottom, h);
        if (!spot) return false;
        if (spot.gutter !== undefined) {
            left = spot.gutter - spot.width / 2; right = left + spot.width;
        } else if (spot.height) {
            h = spot.height;
            small = small || h < 80;
        }
        hint.classList.toggle('gutter', spot.gutter !== undefined);
        var s = hint.style;
        s.left = left + 'px'; s.top = (bottom - h) + 'px'; s.width = (right - left) + 'px'; s.height = h + 'px';
        hint.classList.toggle('small', small);
        // position:fixed is relative to a transformed ancestor, if there is one.
        var got = hint.getBoundingClientRect();
        if (Math.abs(got.left - left) > 1 || Math.abs(got.top - (bottom - h)) > 1) {
            s.left = (2 * left - got.left) + 'px';
            s.top = (2 * (bottom - h) - got.top) + 'px';
        }
        return !covered(el, (left + right) / 2, bottom - 10);
    }

    var paused = false;

    function update() {
        queued = false;
        hints.forEach(function (hint, el) {
            var more = !paused && el.scrollHeight - el.clientHeight - el.scrollTop > SLACK;
            hint.classList.toggle('on', more && place(el, hint));
        });
    }

    function schedule() {
        if (!queued) { queued = true; requestAnimationFrame(update); }
    }

    function scan() {
        if (!document.body || document.hidden || paused) return;
        var want = innerScrollers(), page = pageScroller();
        if (page) want.push(page);
        hints.forEach(function (hint, el) {
            if (want.indexOf(el) < 0 || !hint.isConnected) { hint.remove(); hints.delete(el); }
        });
        want.forEach(function (el) { if (!hints.has(el)) hints.set(el, make(el)); });
        update();
    }

    document.addEventListener('scroll', schedule, true);
    document.addEventListener('transitionend', schedule, true);
    window.addEventListener('resize', scan);
    // Late images and fonts move content: pick the sides again once loaded.
    window.addEventListener('load', function () { sides = new WeakMap(); scan(); });
    document.addEventListener('visibilitychange', scan);
    if (document.readyState !== 'loading') scan();
    else document.addEventListener('DOMContentLoaded', scan);
    setInterval(scan, 1000);

    window.hubScrollHint = {
        refresh: scan,
        // Home screen editing hides the hints (they'd sit over the edit bar).
        pause: function () { paused = true; update(); },
        resume: function () { paused = false; scan(); },
    };
})();
