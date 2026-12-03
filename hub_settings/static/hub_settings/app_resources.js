(function () {
    "use strict";
    var panel = document.querySelector(".ap-resources");
    if (!panel) return;

    function mb(value) { return Number(value).toLocaleString() + " MB"; }
    function capacity(value) {
        return value >= 1024 ? (value / 1024).toFixed(1) + " GB" : mb(value);
    }
    function bar(id, used, total, text, over) {
        var card = document.getElementById(id), progress = card.querySelector("progress");
        card.querySelector(".ap-reading").textContent = text;
        progress.hidden = total === null;
        if (total !== null) {
            progress.value = total > 0 ? Math.min(100, 100 * used / total) : 0;
            progress.setAttribute("aria-valuetext", text);
        }
        card.classList.toggle("over", !!over);
    }
    function render(data) {
        ["ram", "disk"].forEach(function (key) {
            var value = data[key];
            bar("ap-" + key, value ? value.used_mb : 0, value ? value.total_mb : null,
                value ? capacity(value.used_mb) + " used of " + capacity(value.total_mb) +
                    " · " + capacity(value.available_mb) + " available" : "Reading unavailable");
        });
        var a = data.allocation;
        bar("ap-allocation", a.allocated_mb, a.budget_mb,
            mb(a.allocated_mb) + " allocated of " + mb(a.budget_mb) + " · " +
            (a.over_mb ? mb(a.over_mb) + " over budget" : mb(a.remaining_mb) + " left"), a.over_mb);
        var input = document.getElementById("ap-budget");
        input.min = Math.max(1, a.allocated_mb);
        input.max = a.maximum_mb === null ? 0 : a.maximum_mb;
        input.disabled = !a.maximum_mb;
        input.form.querySelector("button").disabled = input.disabled;
        document.getElementById("ap-budget-bounds").textContent = a.maximum_mb ?
            "Maximum " + mb(a.maximum_mb) + ". Keeps at least " + mb(a.reserved_mb) +
            " (1 GB or one-third of RAM, whichever is larger) outside the app budget for the hub and system services. " :
            "RAM capacity is unavailable; budget changes are disabled. ";
    }
    function each(sel, id, fn) {
        document.querySelectorAll(sel + '[data-app="' + id + '"]').forEach(fn);
    }
    function refresh() {
        fetch(panel.dataset.liveUrl, {credentials: "same-origin", headers: {"Accept": "application/json"}})
            .then(function (r) { if (!r.ok || r.redirected) throw new Error("Live readings unavailable"); return r.json(); })
            .then(function (d) {
                render(d.resources);
                document.getElementById("ap-resources-error").hidden = true;
                Object.keys(d.apps).forEach(function (id) {
                    var a = d.apps[id];
                    each(".ap-st", id, function (el) {
                        el.querySelector(".ap-dot").className = "ap-dot " + a.dot;
                        el.querySelector(".t").textContent = a.status;
                    });
                    each(".ap-mem", id, function (el) {
                        if (a.used_mb !== null && a.limit_mb) {
                            el.textContent = mb(a.used_mb) + " / " + mb(a.limit_mb);
                            var track = document.createElement("div"), fill = document.createElement("i");
                            track.className = "ap-bar"; fill.style.width = a.pct + "%";
                            track.appendChild(fill); el.appendChild(track);
                        } else {
                            el.textContent = a.limit_mb ? "up to " + mb(a.limit_mb) : "";
                        }
                    });
                });
            })
            .catch(function () {
                var error = document.getElementById("ap-resources-error");
                error.textContent = "Live readings couldn't refresh. Showing the last readings; they'll retry in 30 seconds.";
                error.hidden = false;
                document.querySelectorAll('.ap-st[data-app]:not([data-job]) .t').forEach(function (t) {
                    t.textContent = "Unavailable";
                });
            });
    }
    render(JSON.parse(document.getElementById("ap-resources-data").textContent));
    refresh();
    window.setInterval(function () { if (!document.hidden) refresh(); }, 30000);
})();
