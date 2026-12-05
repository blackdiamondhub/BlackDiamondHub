/* Press and hold to act (UI rule 11: a hold, never a hold plus a confirm).

   BDHHold.attach(button, {ms: 1500, onFire, label, holding: n => text, hint, tapHint, hintEl})
     -> {state(name, text), cancel(), destroy()}

   - Arms only on a new press: a pointer that was already down when the button
     appeared (the finger that opened the menu) never counts, nor anything in
     the first 300 ms, nor a held-down key's auto-repeat.
   - Cancels on release, sliding 16 px or off the button, pointercancel, the
     window losing focus or the page being hidden.
   - States on the button itself: idle, holding, pending, ok, err, maybe.
   - data-armed appears on the button once the 300 ms has passed (for tests;
     it changes nothing: whether a state takes a press is separate). */
(function () {
    'use strict';
    var down = new Set();
    document.addEventListener('pointerdown', function (e) { down.add(e.pointerId); }, true);
    ['pointerup', 'pointercancel'].forEach(function (t) {
        document.addEventListener(t, function (e) { down.delete(e.pointerId); }, true);
    });

    var SLOP = 16, ARM_AFTER = 300;

    function attach(btn, o) {
        var ms = o.ms || 1500;
        var stale = new Set(down);
        var since = performance.now();
        var timer = null, tick = null, pid = null, start = null, startedAt = 0, key = false;
        var label = btn.querySelector('.bdh-hold-label') || btn;
        btn.style.setProperty('--bdh-hold-ms', ms + 'ms');
        btn.setAttribute('data-state', 'idle');
        label.textContent = o.label;
        function hint(text) { if (o.hintEl) o.hintEl.textContent = text; }
        hint(o.hint || '');
        // Mark the button once usable()'s time check passes, from the same clock. The timer only
        // decides when to look again, so an early or late one can't mark it before that.
        var armTimer = null;
        btn.removeAttribute('data-armed');
        function armed() { return performance.now() - since >= ARM_AFTER; }
        (function arm() {
            if (!armed()) { armTimer = setTimeout(arm, ARM_AFTER - (performance.now() - since)); return; }
            armTimer = null;
            btn.setAttribute('data-armed', '');
        })();

        function state(name, text) {
            btn.setAttribute('data-state', name);
            label.textContent = text || o.label;
        }
        function stop(quick) {
            if (!timer) return;
            clearTimeout(timer);
            clearInterval(tick);
            timer = tick = null;
            if (pid !== null) { try { btn.releasePointerCapture(pid); } catch (e) { /* gone */ } }
            pid = null;
            key = false;
            state('idle');
            if (quick && o.tapHint) hint(o.tapHint);
        }
        function begin() {
            startedAt = performance.now();
            state('holding', o.holding ? o.holding(2) : o.label);
            var left = 2;
            tick = setInterval(function () {
                left -= 1;
                if (left >= 1 && o.holding) label.textContent = o.holding(left);
            }, ms / 2);
            timer = setTimeout(function () {
                clearInterval(tick);
                timer = tick = null;
                if (pid !== null) { try { btn.releasePointerCapture(pid); } catch (e) { /* gone */ } }
                pid = null;
                key = false;
                hint(o.hint || '');
                o.onFire();
            }, ms);
        }
        function usable() {
            var s = btn.getAttribute('data-state');
            return !btn.disabled && (s === 'idle' || s === 'err') && armed();
        }

        function onDown(e) {
            if (stale.has(e.pointerId) || !usable() || timer) return;
            if (e.pointerType === 'mouse' && e.button !== 0) return;
            e.preventDefault();
            pid = e.pointerId;
            start = { x: e.clientX, y: e.clientY };
            try { btn.setPointerCapture(pid); } catch (err) { /* not capturable */ }
            begin();
        }
        function onMove(e) {
            if (!timer || e.pointerId !== pid) return;
            var r = btn.getBoundingClientRect();
            var off = e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
            if (off || Math.hypot(e.clientX - start.x, e.clientY - start.y) > SLOP) stop(false);
        }
        function onUp(e) {
            if (e.pointerId === pid) stop(performance.now() - startedAt < ms);
        }
        function onCancel(e) { if (e.pointerId === pid) stop(false); }
        function onKeyDown(e) {
            if ((e.key !== ' ' && e.key !== 'Enter') || e.repeat) return;
            e.preventDefault();
            if (timer || !usable()) return;
            key = true;
            begin();
        }
        function onKeyUp(e) {
            if ((e.key === ' ' || e.key === 'Enter') && key) stop(performance.now() - startedAt < ms);
        }
        function away() { stop(false); }
        function onVis() { if (document.hidden) stop(false); }
        function noClick(e) { e.preventDefault(); }

        var on = [
            [btn, 'pointerdown', onDown], [btn, 'pointermove', onMove], [btn, 'pointerup', onUp],
            [btn, 'pointercancel', onCancel], [btn, 'lostpointercapture', onCancel],
            [btn, 'keydown', onKeyDown], [btn, 'keyup', onKeyUp], [btn, 'blur', away],
            [btn, 'click', noClick], [btn, 'contextmenu', noClick],
            [window, 'blur', away], [document, 'visibilitychange', onVis],
        ];
        on.forEach(function (l) { l[0].addEventListener(l[1], l[2]); });

        return {
            state: state,
            cancel: away,
            hint: hint,
            // Leaves the button as it was before attach(), so it can be attached again.
            destroy: function () {
                stop(false);
                clearTimeout(armTimer);
                btn.removeAttribute('data-armed');
                on.forEach(function (l) { l[0].removeEventListener(l[1], l[2]); });
            },
        };
    }

    window.BDHHold = { attach: attach };
})();
