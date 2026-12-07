// hubReply(response): how the hub answered a fetch, for anything whose outcome a page shows
// (a hold's result above all). Success is only the hub's own JSON saying ok: true. A 2xx
// alone is not: an expired session is redirected to the sign-in page, which answers 200
// with HTML, and fetch follows that redirect without a word.
//
//   fetch(url, opts).then(hubReply).then(function (res) {
//       res.ok        true only for a 2xx, not redirected, JSON body with ok === true
//       res.d         the JSON object (null if the body isn't JSON or the request was redirected)
//       res.status    the HTTP status (of the redirect's target, if it was redirected)
//       res.redirected
//   });
//
// The guard test hub/tests/test_hold_replies.py keeps every fetch on a page with a hold on it.
(function () {
    function hubReply(r) {
        var res = { ok: false, d: null, status: r.status, redirected: !!r.redirected };
        var type = (r.headers && r.headers.get('Content-Type')) || '';
        if (res.redirected || !/^application\/json\b/i.test(type)) return Promise.resolve(res);
        return r.json().then(function (d) {
            res.d = d && typeof d === 'object' && !Array.isArray(d) ? d : null;
            res.ok = r.status >= 200 && r.status < 300 && !!res.d && res.d.ok === true;
            return res;
        }, function () { return res; });
    }
    window.hubReply = hubReply;
})();
