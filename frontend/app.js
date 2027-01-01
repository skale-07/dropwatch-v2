/* Dropwatch dashboard — vanilla ES module-free script, no dependencies.
 * Reads the dataset published by the scheduled Python scanner at data/jobs.json.
 * The browser never contacts GitHub or employer sites.
 */
(function () {
  "use strict";

  var DATA_URL = "data/jobs.json";
  var TRACK_KEY = "dropwatch:tracking:v1";
  var PAGE_SIZE = 100;
  var AUTO_REFRESH_MS = 15 * 60 * 1000;
  var REFRESH_COOLDOWN_MS = 10 * 1000;
  var TRACK_STATES = ["saved", "applied", "interested", "dismissed"];

  var $ = function (id) { return document.getElementById(id); };

  var state = {
    data: null,
    jobs: [],
    filtered: [],
    rendered: 0,
    sortKey: "default",
    sortDir: -1,
    tracking: {},
    fetching: false,
    lastFetch: 0,
    chip: ""
  };

  /* ---------- helpers ---------- */

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function parseTime(s) {
    if (!s) return NaN;
    var t = Date.parse(s);
    return isNaN(t) ? NaN : t;
  }

  function relTime(iso, now) {
    var t = parseTime(iso);
    if (isNaN(t)) return "—";
    var diff = Math.round(((now || Date.now()) - t) / 1000);
    var future = diff < 0;
    var d = Math.abs(diff);
    var out;
    if (d < 45) out = "just now";
    else if (d < 90) out = "a minute";
    else if (d < 3600) out = Math.round(d / 60) + " minutes";
    else if (d < 7200) out = "an hour";
    else if (d < 86400) out = Math.round(d / 3600) + " hours";
    else if (d < 172800) out = "a day";
    else if (d < 2592000) out = Math.round(d / 86400) + " days";
    else if (d < 5184000) out = "a month";
    else out = Math.round(d / 2592000) + " months";
    if (out === "just now") return out;
    return future ? "in " + out : out + " ago";
  }

  function absTime(iso) {
    var t = parseTime(iso);
    if (isNaN(t)) return "unknown";
    try { return new Date(t).toLocaleString(); } catch (e) { return iso; }
  }

  function num(n) {
    return typeof n === "number" && isFinite(n) ? n.toLocaleString() : "—";
  }

  /* ---------- tracking ---------- */

  function loadTracking() {
    try {
      var raw = window.localStorage.getItem(TRACK_KEY);
      if (!raw) return {};
      var parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object") return {};
      var clean = {};
      Object.keys(parsed).forEach(function (k) {
        if (TRACK_STATES.indexOf(parsed[k]) !== -1) clean[k] = parsed[k];
      });
      return clean;
    } catch (e) { return {}; }
  }

  function saveTracking() {
    try { window.localStorage.setItem(TRACK_KEY, JSON.stringify(state.tracking)); }
    catch (e) { /* storage full or disabled — tracking stays in-memory */ }
  }

  function setTrack(id, value) {
    if (state.tracking[id] === value) delete state.tracking[id];
    else state.tracking[id] = value;
    saveTracking();
  }

  /* ---------- dataset ---------- */

  function indexJobs(data) {
    var jobs = Array.isArray(data.jobs) ? data.jobs : [];
    for (var i = 0; i < jobs.length; i++) {
      var j = jobs[i];
      var locs = Array.isArray(j.locations) ? j.locations : [];
      j._loc = locs.join(", ");
      j._locLower = j._loc.toLowerCase();
      j._hay = ((j.company || "") + " " + (j.title || "") + " " + j._loc + " " +
                (j.category || "")).toLowerCase();
      j._seen = parseTime(j.first_seen);
      j._posted = parseTime(j.posted);
      j._termRank = j.term === "fall_2027" ? 0 : j.term === "summer_2027" ? 1 :
                    j.term === "unknown" ? 2 : 3;
      j._sources = Array.isArray(j.sources) ? j.sources : [];
    }
    return jobs;
  }

  function fillSelect(sel, values, keepValue) {
    var prev = keepValue ? sel.value : "";
    var first = sel.options[0];
    sel.innerHTML = "";
    sel.appendChild(first);
    values.forEach(function (v) {
      var o = document.createElement("option");
      o.value = v.value; o.textContent = v.label;
      sel.appendChild(o);
    });
    if (prev) sel.value = prev;
  }

  function populateFilterOptions() {
    var companies = Object.create(null), cats = Object.create(null), repos = Object.create(null);
    state.jobs.forEach(function (j) {
      if (j.company) companies[j.company] = (companies[j.company] || 0) + 1;
      if (j.category) cats[j.category] = true;
      j._sources.forEach(function (s) { repos[s] = (repos[s] || 0) + 1; });
    });
    fillSelect($("f-company"), Object.keys(companies).sort(function (a, b) {
      return a.localeCompare(b);
    }).map(function (c) { return { value: c, label: c + " (" + companies[c] + ")" }; }), true);
    fillSelect($("f-category"), Object.keys(cats).sort().map(function (c) {
      return { value: c, label: c };
    }), true);
    fillSelect($("f-repo"), Object.keys(repos).sort().map(function (r) {
      return { value: r, label: r + " (" + repos[r] + ")" };
    }), true);
  }

  /* ---------- cards ---------- */

  function card(label, value, sub, cls, title, small) {
    return '<div class="card' + (cls ? " " + cls : "") + '"' +
      (title ? ' title="' + esc(title) + '"' : "") + '>' +
      '<div class="label">' + esc(label) + "</div>" +
      '<div class="value' + (small ? " sm" : "") + '">' + esc(value) + "</div>" +
      (sub ? '<div class="sub">' + esc(sub) + "</div>" : "") +
      "</div>";
  }

  function renderCards() {
    var s = (state.data && state.data.summary) || {};
    var feeds = (state.data && state.data.feeds) || [];
    var healthy = typeof s.feeds_healthy === "number"
      ? s.feeds_healthy
      : feeds.filter(function (f) { return f.healthy; }).length;
    var totalFeeds = typeof s.feeds === "number" ? s.feeds : feeds.length;
    var repoCount = typeof s.repositories === "number"
      ? s.repositories
      : Object.keys(feeds.reduce(function (a, f) { a[f.repo] = 1; return a; }, {})).length;

    var scanRel = s.last_scan_at ? relTime(s.last_scan_at) : "never";
    var healthClass = healthy === totalFeeds ? "is-ok" : (healthy === 0 ? "is-warn" : "is-warn");

    $("cards").innerHTML =
      card("Active relevant", num(s.total_active), "deduplicated across sources") +
      card("Fall 2027", num(s.fall_2027), "primary target", "is-accent") +
      card("Summer 2027", num(s.summer_2027), "secondary target") +
      card("Priority employers", num(s.priority), (state.data.priority_companies || []).length + " tracked companies") +
      card("New in 24h", num(s.new_24h), "first seen by the scanner") +
      card("Last update", scanRel,
           s.last_scan_ok === false ? "last scan reported an error" : "background scan",
           s.last_scan_ok === false ? "is-warn" : "is-ok",
           "Last successful background scan: " + absTime(s.last_scan_at), true) +
      card("Feed health", healthy + "/" + totalFeeds + " feeds healthy",
           repoCount + " repositories · " + totalFeeds + " feed paths",
           healthClass,
           repoCount + " repositories monitored across " + totalFeeds + " feed paths", true);
  }

  function renderStamp() {
    var g = state.data ? state.data.generated_at : null;
    var el = $("generated-stamp");
    el.innerHTML = "Dataset generated <strong>" + esc(relTime(g)) + "</strong>";
    el.title = "Dataset generated_at: " + absTime(g);
  }

  function renderFeeds() {
    var feeds = (state.data && state.data.feeds) || [];
    var healthy = feeds.filter(function (f) { return f.healthy; }).length;
    $("feed-summary").textContent = "(" + healthy + "/" + feeds.length + " healthy)";
    var html = feeds.map(function (f) {
      return "<tr>" +
        '<td class="' + (f.healthy ? "feed-ok" : "feed-bad") + '">' +
          (f.healthy ? "OK" : "FAIL") +
          (f.failures ? " (" + esc(f.failures) + ")" : "") + "</td>" +
        "<td>" + esc(f.repo) + "</td>" +
        "<td><code>" + esc(f.path) + "</code></td>" +
        "<td>" + esc(f.branch || "—") + "</td>" +
        "<td><code>" + esc(f.commit || "—") + "</code></td>" +
        "<td>" + num(f.records) + "</td>" +
        '<td title="' + esc(absTime(f.last_ok)) + '">' + esc(f.last_ok ? relTime(f.last_ok) : "—") + "</td>" +
        "<td>" + esc(f.error || "—") + "</td>" +
        "</tr>";
    }).join("");
    $("feed-body").innerHTML = html;
  }

  /* ---------- filtering ---------- */

  function currentFilters() {
    return {
      q: $("f-search").value.trim().toLowerCase(),
      term: $("f-term").value,
      company: $("f-company").value,
      category: $("f-category").value,
      location: $("f-location").value.trim().toLowerCase(),
      elig: $("f-elig").value,
      days: $("f-discovered").value ? parseFloat($("f-discovered").value) : 0,
      status: $("f-status").value,
      repo: $("f-repo").value,
      priority: $("f-priority").checked,
      showDismissed: $("f-dismissed").checked,
      chip: state.chip
    };
  }

  function applyFilters() {
    var f = currentFilters();
    var now = Date.now();
    var cutoff = f.days ? now - f.days * 86400000 : 0;
    var words = f.q ? f.q.split(/\s+/) : [];
    var out = [];
    var jobs = state.jobs;

    for (var i = 0; i < jobs.length; i++) {
      var j = jobs[i];
      var track = state.tracking[j.id];

      if (track === "dismissed" && !f.showDismissed) continue;
      if (f.chip && track !== f.chip) continue;
      if (f.status && j.status !== f.status) continue;
      if (f.term && j.term !== f.term) continue;
      if (f.company && j.company !== f.company) continue;
      if (f.category && j.category !== f.category) continue;
      if (f.elig && j.eligibility !== f.elig) continue;
      if (f.priority && !j.priority) continue;
      if (f.location && j._locLower.indexOf(f.location) === -1) continue;
      if (cutoff && !(j._seen >= cutoff)) continue;
      if (f.repo && j._sources.indexOf(f.repo) === -1) continue;

      if (words.length) {
        var ok = true;
        for (var w = 0; w < words.length; w++) {
          if (j._hay.indexOf(words[w]) === -1) { ok = false; break; }
        }
        if (!ok) continue;
      }
      out.push(j);
    }

    sortJobs(out);
    state.filtered = out;
    state.rendered = 0;
    $("result-count").textContent = out.length.toLocaleString();
    $("jobs-body").innerHTML = "";
    $("empty-state").hidden = out.length !== 0;
    renderMore();
  }

  function sortJobs(arr) {
    var key = state.sortKey, dir = state.sortDir;
    if (key === "default") {
      arr.sort(function (a, b) {
        if (a._termRank !== b._termRank) return a._termRank - b._termRank;
        var as = isNaN(a._seen) ? 0 : a._seen, bs = isNaN(b._seen) ? 0 : b._seen;
        if (as !== bs) return bs - as;
        return (a.company || "").localeCompare(b.company || "");
      });
      return;
    }
    arr.sort(function (a, b) {
      var av, bv;
      switch (key) {
        case "company": av = (a.company || "").toLowerCase(); bv = (b.company || "").toLowerCase(); break;
        case "title": av = (a.title || "").toLowerCase(); bv = (b.title || "").toLowerCase(); break;
        case "first_seen": av = isNaN(a._seen) ? 0 : a._seen; bv = isNaN(b._seen) ? 0 : b._seen; break;
        case "posted": av = isNaN(a._posted) ? 0 : a._posted; bv = isNaN(b._posted) ? 0 : b._posted; break;
        case "source_count": av = a.source_count || 0; bv = b.source_count || 0; break;
        case "priority": av = a.priority ? 1 : 0; bv = b.priority ? 1 : 0; break;
        default: av = 0; bv = 0;
      }
      if (av < bv) return -dir;
      if (av > bv) return dir;
      return (a.company || "").localeCompare(b.company || "");
    });
  }

  /* ---------- row rendering ---------- */

  function termPill(j) {
    var cls = j.term === "fall_2027" ? "fall" : j.term === "summer_2027" ? "summer" : "";
    var label = j.term_label || (j.term === "unknown" ? "Unknown" : j.term || "Unknown");
    return '<span class="pill ' + cls + '" title="Term evidence: ' +
      esc(j.term_evidence || "none") + '">' + esc(label) + "</span>";
  }

  function eligPill(j) {
    var e = j.eligibility || "unknown";
    var cls = (e === "eligible" || e === "likely_eligible") ? "elig" : "elig-unknown";
    var label = e === "likely_eligible" ? "Likely" : e.charAt(0).toUpperCase() + e.slice(1);
    return '<span class="pill ' + cls + '" title="' + esc(j.eligibility_reason || e) + '">' +
      esc(label) + "</span>";
  }

  function rowHtml(j) {
    var track = state.tracking[j.id] || "";
    var trackBtns = TRACK_STATES.map(function (s) {
      return '<button type="button" data-track="' + s + '" data-id="' + esc(j.id) + '"' +
        ' aria-pressed="' + (track === s ? "true" : "false") + '"' +
        ' title="Mark as ' + s + '">' + s.charAt(0).toUpperCase() + s.slice(1) + "</button>";
    }).join("");

    var degrees = j.degrees ? '<span class="sub-note">' + esc(j.degrees) + "</span>" : "";
    var closed = j.status === "closed" ? ' <span class="pill closed">Closed</span>' : "";
    var verified = j.verification === "verified_open"
      ? ' <span class="pill elig" title="Employer page checked and open">Verified open</span>' : "";

    return '<tr data-id="' + esc(j.id) + '"' + (track === "dismissed" ? ' class="is-dismissed"' : "") + ">" +
      '<td class="c-company">' + esc(j.company || "Unknown") + "</td>" +
      '<td class="c-role">' + esc(j.title || "") + closed + verified + degrees + "</td>" +
      '<td class="c-loc" title="' + esc(j._loc) + '">' +
        esc(j._loc.length > 60 ? j._loc.slice(0, 57) + "…" : (j._loc || "—")) + "</td>" +
      "<td>" + termPill(j) + "</td>" +
      "<td>" + esc(j.category || "—") + "</td>" +
      '<td class="c-when" title="First seen: ' + esc(absTime(j.first_seen)) +
        (j.posted ? " · Posted: " + esc(j.posted) : "") + '">' + esc(relTime(j.first_seen)) + "</td>" +
      "<td>" + eligPill(j) + "</td>" +
      '<td class="c-num">' + (j.priority
        ? '<span class="star" title="Priority employer" role="img" aria-label="Priority employer">\u2605</span>'
        : '<span class="star-off" aria-hidden="true">\u2606</span><span class="sr-only">Not priority</span>') + "</td>" +
      '<td class="c-num" title="' + esc(j._sources.join("\n")) + '">' + (j.source_count || j._sources.length) + "</td>" +
      '<td class="c-track"><div class="track">' + trackBtns + "</div></td>" +
      '<td class="c-apply">' + (j.url
        ? '<a class="apply-btn" href="' + esc(j.url) + '" target="_blank" rel="noopener noreferrer">Apply</a>'
        : '<span class="sub-note">no link</span>') + "</td>" +
      "</tr>";
  }

  function renderMore() {
    var total = state.filtered.length;
    var end = Math.min(state.rendered + PAGE_SIZE, total);
    var html = [];
    for (var i = state.rendered; i < end; i++) html.push(rowHtml(state.filtered[i]));
    if (html.length) {
      var tpl = document.createElement("tbody");
      tpl.innerHTML = html.join("");
      var body = $("jobs-body"), frag = document.createDocumentFragment();
      while (tpl.firstChild) frag.appendChild(tpl.firstChild);
      body.appendChild(frag);
    }
    state.rendered = end;
    $("more-bar").hidden = total === 0;
    $("more-btn").hidden = end >= total;
    $("shown-count").textContent = total
      ? "Showing " + end.toLocaleString() + " of " + total.toLocaleString()
      : "";
  }

  /* ---------- fetching ---------- */

  function setBanner(msg) {
    var b = $("banner");
    if (!msg) { b.hidden = true; b.textContent = ""; return; }
    b.hidden = false;
    b.textContent = msg;
  }

  function fetchData(isManual) {
    if (state.fetching) return Promise.resolve();
    state.fetching = true;
    var btn = $("refresh-btn");
    btn.disabled = true;
    btn.textContent = "Refreshing…";
    return fetch(DATA_URL, { cache: "no-cache" })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (data) {
        state.data = data;
        state.jobs = indexJobs(data);
        setBanner("");
        populateFilterOptions();
        renderCards();
        renderStamp();
        renderFeeds();
        applyFilters();
      })
      .catch(function (err) {
        setBanner("Could not load data/jobs.json (" + err.message +
          "). The dashboard shows the last data it loaded, if any.");
      })
      .then(function () {
        state.fetching = false;
        state.lastFetch = Date.now();
        btn.textContent = "Refresh";
        var wait = isManual ? REFRESH_COOLDOWN_MS : 0;
        if (wait) {
          window.setTimeout(function () { btn.disabled = false; }, wait);
        } else {
          btn.disabled = false;
        }
      });
  }

  /* ---------- wiring ---------- */

  function debounce(fn, ms) {
    var t;
    return function () {
      window.clearTimeout(t);
      t = window.setTimeout(fn, ms);
    };
  }

  function wire() {
    var debounced = debounce(applyFilters, 120);
    ["f-search", "f-location"].forEach(function (id) {
      $(id).addEventListener("input", debounced);
    });
    ["f-term", "f-company", "f-category", "f-elig", "f-discovered", "f-status", "f-repo"]
      .forEach(function (id) { $(id).addEventListener("change", applyFilters); });
    ["f-priority", "f-dismissed"].forEach(function (id) {
      $(id).addEventListener("change", applyFilters);
    });

    $("f-sort").addEventListener("change", function () {
      state.sortKey = this.value;
      state.sortDir = (this.value === "company" || this.value === "title") ? 1 : -1;
      syncSortHeaders();
      applyFilters();
    });

    Array.prototype.forEach.call(document.querySelectorAll(".sorter"), function (b) {
      b.addEventListener("click", function () {
        var k = b.getAttribute("data-sort");
        if (state.sortKey === k) state.sortDir = -state.sortDir;
        else { state.sortKey = k; state.sortDir = (k === "company" || k === "title") ? 1 : -1; }
        $("f-sort").value = k;
        syncSortHeaders();
        applyFilters();
      });
    });

    ["saved", "applied", "interested"].forEach(function (s) {
      $("chip-" + s).addEventListener("click", function () {
        state.chip = state.chip === s ? "" : s;
        ["saved", "applied", "interested"].forEach(function (x) {
          $("chip-" + x).setAttribute("aria-pressed", state.chip === x ? "true" : "false");
        });
        applyFilters();
      });
    });

    $("jobs-body").addEventListener("click", function (ev) {
      var btn = ev.target.closest ? ev.target.closest("button[data-track]") : null;
      if (!btn) return;
      var id = btn.getAttribute("data-id");
      var val = btn.getAttribute("data-track");
      setTrack(id, val);
      var row = btn.closest("tr");
      var now = state.tracking[id] || "";
      Array.prototype.forEach.call(row.querySelectorAll("button[data-track]"), function (b) {
        b.setAttribute("aria-pressed", b.getAttribute("data-track") === now ? "true" : "false");
      });
      if (now === "dismissed" && !$("f-dismissed").checked) {
        row.remove();
        state.filtered = state.filtered.filter(function (j) { return j.id !== id; });
        state.rendered = Math.max(0, state.rendered - 1);
        $("result-count").textContent = state.filtered.length.toLocaleString();
        $("shown-count").textContent = "Showing " + state.rendered.toLocaleString() +
          " of " + state.filtered.length.toLocaleString();
        $("empty-state").hidden = state.filtered.length !== 0;
      } else {
        row.classList.toggle("is-dismissed", now === "dismissed");
        if (state.chip && now !== state.chip) applyFilters();
      }
    });

    $("more-btn").addEventListener("click", renderMore);
    $("refresh-btn").addEventListener("click", function () { fetchData(true); });
    $("reset-btn").addEventListener("click", function () {
      $("f-search").value = ""; $("f-location").value = "";
      $("f-term").value = ""; $("f-company").value = ""; $("f-category").value = "";
      $("f-elig").value = ""; $("f-discovered").value = ""; $("f-status").value = "active";
      $("f-repo").value = ""; $("f-priority").checked = false; $("f-dismissed").checked = false;
      $("f-sort").value = "default";
      state.sortKey = "default"; state.sortDir = -1; state.chip = "";
      ["saved", "applied", "interested"].forEach(function (x) {
        $("chip-" + x).setAttribute("aria-pressed", "false");
      });
      syncSortHeaders();
      applyFilters();
    });

    $("export-btn").addEventListener("click", function () {
      var payload = {
        exported_at: new Date().toISOString(),
        key: TRACK_KEY,
        tracking: state.tracking
      };
      var blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
      var url = URL.createObjectURL(blob);
      var a = document.createElement("a");
      a.href = url;
      a.download = "dropwatch-tracking.json";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      window.setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
    });

    window.setInterval(function () { fetchData(false); }, AUTO_REFRESH_MS);
    window.setInterval(function () {
      if (state.data) { renderStamp(); renderCards(); }
    }, 60 * 1000);
  }

  function syncSortHeaders() {
    Array.prototype.forEach.call(document.querySelectorAll("thead th"), function (th) {
      var b = th.querySelector(".sorter");
      if (!b) return;
      if (b.getAttribute("data-sort") === state.sortKey) {
        th.setAttribute("aria-sort", state.sortDir === 1 ? "ascending" : "descending");
      } else {
        th.removeAttribute("aria-sort");
      }
    });
  }

  state.tracking = loadTracking();
  wire();
  fetchData(false);
})();
