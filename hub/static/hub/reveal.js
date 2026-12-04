/* Show/hide eye button on every password field of every hub page.
 *
 * Wraps each <input type="password"> (unless it or an ancestor has
 * data-no-reveal) and keeps the icon in step with the field's type, which the
 * on-screen keyboard also changes. Fields added later are picked up too.
 */
(function () {
    'use strict';

    function sync(input, btn) {
        const shown = input.getAttribute('type') === 'text';
        btn.setAttribute('aria-pressed', shown ? 'true' : 'false');
        btn.setAttribute('aria-label', shown ? 'Hide password' : 'Show password');
        btn.title = shown ? 'Hide password' : 'Show password';
        btn.firstChild.className = shown ? 'fas fa-eye-slash' : 'fas fa-eye';
    }

    function attach(input) {
        if (input.dataset.reveal || input.closest('[data-no-reveal]')) return;
        input.dataset.reveal = '1';
        const wrap = document.createElement('span');
        wrap.className = 'hub-reveal';
        if (getComputedStyle(input).display === 'block') wrap.classList.add('block');
        input.parentNode.insertBefore(wrap, input);
        wrap.appendChild(input);
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'hub-reveal-btn';
        btn.appendChild(document.createElement('i'));
        wrap.appendChild(btn);
        // Keep focus (and the on-screen keyboard) on the field.
        btn.addEventListener('mousedown', (e) => e.preventDefault());
        btn.addEventListener('click', () => {
            const shown = input.getAttribute('type') === 'text';
            input.setAttribute('type', shown ? 'password' : 'text');
        });
        new MutationObserver(() => sync(input, btn)).observe(input, { attributes: true, attributeFilter: ['type'] });
        sync(input, btn);
    }

    function scan(root) {
        if (root.matches && root.matches('input[type="password"]')) attach(root);
        (root.querySelectorAll ? root.querySelectorAll('input[type="password"]') : []).forEach(attach);
    }

    function init() {
        scan(document);
        new MutationObserver((muts) => muts.forEach((m) => m.addedNodes.forEach((n) => {
            if (n.nodeType === 1) scan(n);
        }))).observe(document.body, { childList: true, subtree: true });
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
