// Live: puts new requests on top as kelso-fe records them, keeps the newest
// KEEP, and updates the figures. Every string from
// kelso-fe is attacker-controlled, so it only ever goes in through textContent.
(function () {
  const feed = document.getElementById("feed");
  if (!feed) return;
  const body = feed.tBodies[0], empty = document.getElementById("feed-empty");
  const pause = document.getElementById("pause"), state = document.getElementById("feed-state");
  const KEEP = 200, WAVE = 10, WAIT = 10, GAP = 250, BACKOFF = 2000, STATS_EVERY = 3000;
  let after = null, startedAt = null, paused = false;

  function cell(text, cls) {
    const td = document.createElement("td");
    td.textContent = text;
    if (cls) td.className = cls;
    return td;
  }

  function mark(text, kind, title) {
    const span = document.createElement("span"), square = document.createElement("span");
    span.className = "status" + (kind ? " " + kind : "");
    square.className = "mark";
    span.append(square, text);
    if (title) span.title = title;
    return span;
  }

  function say(text, kind) {
    state.replaceChildren(...mark(text, kind).childNodes);
    state.className = "status" + (kind ? " " + kind : "");
  }

  // What makes a wall of requests one wall: method, path and the sender's /24 (or /48).
  function shape(e) {
    const net = e.ip.includes(":") ? e.ip.split(":").slice(0, 3).join(":") : e.ip.split(".").slice(0, 3).join(".");
    return `${e.method} ${e.path} ${net}`;
  }

  function row(e) {
    const tr = document.createElement("tr");
    tr.dataset.seq = e.seq;
    tr.dataset.shape = shape(e);
    tr.title = e.user_agent;
    const status = cell(e.status === 0 ? "closed" : String(e.status), "mono");
    if (e.status === 0 || e.status >= 500) status.classList.add("bad");
    else if (e.status >= 400) status.classList.add("muted");
    const rule = cell("");
    if (e.rule_id) {
      rule.append(e.rule_mode === "enforce"
        ? mark(`${e.rule_action} ${e.rule_id}`, e.rule_action === "allow" ? "ok" : "danger", "enforced")
        : mark(`would ${e.rule_action} ${e.rule_id}`, "attention", "log only"));
    }
    const ms = e.duration_ms;
    tr.append(
      cell(e.time ? new Date(e.time).toLocaleTimeString() : "", "mono muted"),
      cell(e.ip, "mono"), cell(e.host, "mono"),
      cell(`${e.method} ${e.path}${e.query ? "?" + e.query : ""}`, "path"),
      status, cell(`${ms < 10 ? ms.toFixed(1) : Math.round(ms)} ms`, "num mono muted"),
      cell(e.browser), rule, cell("", "num mono muted same"),
    );
    return tr;
  }

  function markWaves() {
    const counts = new Map();
    for (const tr of body.rows) counts.set(tr.dataset.shape, (counts.get(tr.dataset.shape) || 0) + 1);
    for (const tr of body.rows) {
      const n = counts.get(tr.dataset.shape);
      tr.lastChild.textContent = n > 1 ? `×${n}` : "";
      tr.classList.toggle("wave", n >= WAVE);
    }
  }

  function showTiles(tiles) {
    for (const el of document.querySelectorAll("[data-tile]")) el.textContent = tiles[el.dataset.tile]?.[0] ?? "";
    for (const el of document.querySelectorAll("[data-tile-note]")) el.textContent = tiles[el.dataset.tileNote]?.[1] ?? "";
  }

  // While the pointer is on the feed, new rows wait, so the one under it stays put.
  let held = [];
  function add(entries) {
    const fresh = after === null ? entries.slice(-KEEP) : entries;
    if (entries.length) after = entries[entries.length - 1].seq;
    else if (after === null) after = 0;
    held.push(...fresh);
    if (!feed.matches(":hover")) show();
  }

  function show() {
    for (const e of held.slice(-KEEP)) body.prepend(row(e));
    held = [];
    while (body.rows.length > KEEP) body.deleteRow(-1);
    markWaves();
    feed.hidden = !body.rows.length;
    empty.hidden = !feed.hidden;
  }
  feed.addEventListener("mouseleave", show);

  // Long-polls: kelso-fe holds each ask until a request is recorded, and the
  // next goes out as soon as one answers, but never sooner than GAP after the last.
  let asking = null, round = 0;
  async function ask() {
    const started = Date.now(), mine = round;
    let wait = GAP;
    asking = new AbortController();
    try {
      const since = after === null ? "" : `?after=${after}&wait=${WAIT}&started=${encodeURIComponent(startedAt)}`;
      const response = await fetch(feed.dataset.from + since, { signal: asking.signal });
      if (response.status === 401) { location.reload(); return; }
      const { entries, started_at, reset, error } = await response.json();
      if (error || !response.ok) throw new Error(error);
      // A restarted kelso-fe counts from 1 again: start the feed over.
      if (reset) { after = null; held = []; body.replaceChildren(); }
      startedAt = started_at;
      add(entries);
      say("live", "ok");
    } catch (e) {
      if (e.name === "AbortError") wait = 0;
      else { say("kelso-fe unreachable", "danger"); wait = BACKOFF; }
    }
    if (mine !== round) return;
    asking = null;
    if (!paused) setTimeout(ask, Math.max(0, wait - (Date.now() - started)));
  }

  // The figures change slowly; they have their own, slower ask.
  async function figures() {
    try {
      const response = await fetch(feed.dataset.stats);
      if (response.status === 401) { location.reload(); return; }
      const { tiles, error } = await response.json();
      showTiles(tiles);
      if (error) say("kelso-fe unreachable", "danger");
    } catch (e) {
      say("no answer", "warning");
    }
    setTimeout(figures, STATS_EVERY);
  }

  pause.addEventListener("click", () => {
    paused = !paused;
    pause.setAttribute("aria-pressed", String(paused));
    pause.textContent = paused ? "Resume" : "Pause";
    if (paused) {
      round++;
      if (asking) asking.abort();
      say("paused");
    } else ask();
  });

  body.addEventListener("click", (e) => {
    const tr = e.target.closest("tr");
    if (tr && !window.getSelection().toString()) location.href = `/rules/new?seq=${tr.dataset.seq}`;
  });

  ask();
  setTimeout(figures, STATS_EVERY);
})();
