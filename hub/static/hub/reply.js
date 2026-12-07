// hubReply(response): how the hub answered a fetch, for anything whose outcome a page shows
// (a hold's result above all). Success is only the hub's own JSON saying ok: true. A 2xx
// alone is not: an expired session can be redirected to the sign-in page, which answers 200
// with HTML, and fetch follows that redirect without a word. More often a post from an ended
// session fails CSRF (the token lives in the session): hub/csrf.py answers a fetch with a 403
// {ok: false, signed_in: false}.
//
//   fetch(url, opts).then(hubReply).then(function (res) {
//       res.ok        true only for a 2xx, not redirected, JSON body with ok === true
//       res.d         the JSON object (null if the body isn't JSON or the request was redirected)
//       res.status    the HTTP status (of the redirect's target, if it was redirected)
//       res.redirected
//       res.signedOut true when the session has ended: the request was redirected (to the sign-in
//                     page), or the hub answered JSON with signed_in: false
//       res.sub       what a hold's failure says under its label: '' when ok, "Sign in again."
//                     when signed out (the hub didn't act on it), else "Try again in a minute."
//                     (hubReply.SIGN_IN, hubReply.RETRY; RETRY also for no reply at all)
//   });
//
// The guard test hub/tests/test_hold_replies.py keeps every fetch on a page with a hold on it.
(function () {
    var SIGN_IN = 'Sign in again.', RETRY = 'Try again in a minute.';
    function finish(res) {
        res.signedOut = res.redirected || (!!res.d && res.d.signed_in === false);
        res.sub = res.ok ? '' : res.signedOut ? SIGN_IN : RETRY;
        return res;
    }
    function hubReply(r) {
        var res = { ok: false, d: null, status: r.status, redirected: !!r.redirected, signedOut: false, sub: '' };
        var type = (r.headers && r.headers.get('Content-Type')) || '';
        if (res.redirected || !/^application\/json\b/i.test(type)) return Promise.resolve(finish(res));
        return r.json().then(function (d) {
            res.d = d && typeof d === 'object' && !Array.isArray(d) ? d : null;
            res.ok = r.status >= 200 && r.status < 300 && !!res.d && res.d.ok === true;
            return finish(res);
        }, function () { return finish(res); });
    }
    hubReply.SIGN_IN = SIGN_IN;
    hubReply.RETRY = RETRY;
    window.hubReply = hubReply;
})();
