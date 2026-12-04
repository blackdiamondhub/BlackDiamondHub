/* The app shell's guest check (#469).
 *
 * When an admin hides an app from guests, an open /apps/<id>/ page has to go
 * too: the proxy refuses the app's requests at once, but a page that is
 * already loaded (a live camera, say) keeps showing what it has. So the shell
 * watches the hub's view signature (/hub/api/view/, every 20 s) and asks
 * /apps/<id>/_access again when it changes, and whenever the page comes back
 * to the foreground. Only a 404 from that check tears the frame down; the
 * page is then replaced in place by "Not available here". Anything else
 * (204, an error, no network) leaves the page alone; after an error the same
 * change is checked again at the next poll.
 *
 * This is a mitigation for foreground pages. Requests and sockets are gated
 * on the server; media a client already holds can't be recalled from here.
 */
(function () {
  'use strict';
  var me = document.currentScript;
  var accessUrl = me && me.getAttribute('data-access-url');
  var viewUrl = me && me.getAttribute('data-view-url');
  var POLL_MS = 20000;
  var sig = null;
  var checking = false;
  var done = false;
  var timer = null;

  function get(url) {
    return fetch(url, { credentials: 'same-origin', cache: 'no-store',
                        headers: { 'X-Requested-With': 'fetch' } });
  }

  function teardown() {
    if (done) return;
    done = true;
    if (timer) clearInterval(timer);
    var frame = document.getElementById('bdh-app-frame');
    if (frame) {
      // Unload the app first: that closes its sockets and any WebRTC peer.
      try { frame.src = 'about:blank'; } catch (e) { /* gone already */ }
      var parent = frame.parentNode;
      var tpl = document.getElementById('bdh-not-available');
      var box = tpl ? document.importNode(tpl.content, true) : null;
      frame.remove();
      if (box && parent) parent.appendChild(box);
    }
    document.documentElement.classList.add('na-page');
    document.body.classList.add('na-page');
    var bg = document.getElementById('bdh-app-bg');
    if (bg) bg.remove();
    var title = document.getElementById('bdh-app-title');
    if (title) title.textContent = '';
    document.title = 'Not available';
    var c = window.bdhClock;
    if (c) {
      var h = c.hours();
      var night = h >= 18 || h < 6;
      document.body.classList.toggle('theme-night', night);
      document.documentElement.classList.toggle('theme-night', night);
    }
  }

  // Resolves true once the hub answered for this app (204 or 404), false
  // otherwise (an error, no network, or a check already running).
  function check() {
    if (done || checking || !accessUrl) return Promise.resolve(done);
    checking = true;
    return get(accessUrl).then(function (r) {
      if (r.status === 404) teardown();
      return r.status === 404 || r.status === 204;
    }).catch(function () { return false; /* offline: keep the page, ask again later */ })
      .then(function (answered) { checking = false; return answered; });
  }

  function poll() {
    if (done || !viewUrl) return;
    get(viewUrl).then(function (r) { return r.ok ? r.json() : null; }).then(function (d) {
      if (!d || typeof d.sig !== 'string' || d.sig === sig) return;
      // The first answer is checked too: the view may have changed since this page was served.
      // The new view is remembered only once the hub answered for this app, so a failed
      // check is asked again at the next poll, not only at the next change.
      var next = d.sig;
      return check().then(function (answered) { if (answered) sig = next; });
    }).catch(function () { /* keep the last view */ });
  }

  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'visible') { check(); poll(); }
  });
  window.addEventListener('pageshow', function (e) { if (e.persisted) check(); });
  poll();
  timer = setInterval(poll, POLL_MS);
  window.BDHShellGuard = { check: check, poll: poll };
})();
