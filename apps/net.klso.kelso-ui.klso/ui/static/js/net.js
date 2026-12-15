const box = document.querySelector("[data-net-src]");
if (box) {
  const url = box.getAttribute("data-net-src");
  const mode = box.getAttribute("data-net-mode");
  const rowsEl = box.querySelector("[data-net-rows]");
  const stamp = document.querySelector("[data-net-stamp]");
  const actions = box.querySelector(".net-actions");
  const save = box.querySelector("[data-net-save]");
  const buttons = box.querySelector("[data-net-buttons]");
  const initial = document.getElementById("net-data");

  const DEFAULT = { ask: "asks you", restrict: "refused", watch: "allowed" };
  const PAST = { allow: "allowed", deny: "denied" };
  let view = initial ? JSON.parse(initial.textContent) : null;
  // `base`: the saved verdict a click was made against.
  let held = {};
  let drawn = "";


  function size(n) {
    const units = ["B", "KB", "MB", "GB", "TB"];
    let v = n || 0;
    for (let i = 0; i < units.length; i++) {
      if (v < 1024) return v.toFixed(1) + " " + units[i];
      v /= 1024;
    }
    return v.toFixed(1) + " PB";
  }

  function when(ts) {
    if (!ts) return "—";
    const d = new Date(ts);
    return isNaN(d) ? ts : d.toLocaleString();
  }

  function rule(row) {
    if (row.verdict) {
      const t = PAST[row.verdict] + " by you";
      return row.decided_as !== row.domain ? t + " (" + row.decided_as + ")" : t;
    }
    if (row.waiting) return "waiting for you";
    if (row.listed) return "listed (" + row.listed + ")";
    return DEFAULT[mode] || "";
  }

  function effective(row) {
    const h = held[row.domain];
    return h ? h.verdict : row.verdict;
  }

  function cell(tr, text, cls) {
    const td = document.createElement("td");
    if (cls) td.className = cls;
    td.textContent = text;
    tr.appendChild(td);
    return td;
  }

  function sub(td, text, cls) {
    const span = document.createElement("span");
    span.className = "sub" + (cls ? " " + cls : "");
    span.textContent = text;
    td.appendChild(span);
  }

  function forgetTitle(row) {
    const h = held[row.domain];
    if (h && h.verdict && !row.verdict) return "Drop the unsaved " + h.verdict;
    if (!row.verdict) return "Nothing to forget";
    const back = row.listed ? "the manifest's " + row.listed : DEFAULT[mode];
    return "Forget your " + row.verdict + " of " + row.decided_as + "; back to " + back;
  }

  function actionCell(tr, row) {
    const td = cell(tr, "", "act");
    td.appendChild(buttons.content.cloneNode(true));
    const b = td.querySelectorAll("button");
    const now = effective(row);
    [["allow", b[0]], ["deny", b[1]]].forEach((pair) => {
      const btn = pair[1];
      btn.classList.add("toggle");
      btn.setAttribute("aria-pressed", String(now === pair[0]));
      const label = (pair[0] === "allow" ? "Allow " : "Deny ") + row.domain;
      btn.title = label;
      btn.setAttribute("aria-label", label);
      btn.addEventListener("click", () => { pick(row, pair[0]); });
    });
    const forget = b[2];
    forget.disabled = !now;
    forget.title = forgetTitle(row);
    forget.setAttribute("aria-label", forget.title);
    forget.addEventListener("click", () => { pick(row, null); });
  }

  function pick(row, verdict) {
    const h = held[row.domain];
    if (verdict === null && h && h.verdict && !row.verdict) {
      delete held[row.domain];
    } else if (verdict === row.verdict) {
      delete held[row.domain];
    } else {
      const name = verdict === null ? row.decided_as : row.domain;
      held[row.domain] = { verdict, base: row.verdict, name };
    }
    draw(true);
  }

  function draw(force) {
    const key = JSON.stringify([view, held]);
    if (!force && key === drawn) return;
    drawn = key;
    rowsEl.textContent = "";
    const rows = view ? view.rows : [];
    if (!rows.length) {
      const tr = document.createElement("tr");
      const td = cell(tr, "Nothing yet.", "muted");
      td.colSpan = 8;
      rowsEl.appendChild(tr);
    }
    rows.forEach((row) => {
      const tr = document.createElement("tr");
      const h = held[row.domain];
      if (h) tr.className = "net-held";
      const name = cell(tr, row.domain, "key mono");
      if (row.waiting && row.hosts.length) sub(name, row.hosts.join(", "));
      const r = cell(tr, rule(row), row.waiting && !row.verdict ? "warnish" : "");
      if (row.verdict && row.listed) sub(r, "over the manifest's " + row.listed);
      if (h) sub(r, "unsaved: " + (h.verdict || "forget " + h.name), "warnish");
      cell(tr, String(row.conns), "muted");
      cell(tr, String(row.refused), "muted");
      cell(tr, size(row.bytes_in), "muted");
      cell(tr, size(row.bytes_out), "muted");
      cell(tr, when(row.last_seen), "muted");
      actionCell(tr, row);
      rowsEl.appendChild(tr);
    });
    actions.hidden = !Object.keys(held).length;
  }

  function note() {
    if (!view) return "";
    if (view.source === "live") return "Live, updated " + new Date().toLocaleTimeString();
    if (view.source === "last_run") return "Not running. Traffic from its last run.";
    return "Not running, and nothing counted yet.";
  }

  // A save made elsewhere since the click wins over it.
  function settle() {
    const saved = {};
    view.rows.forEach((row) => { saved[row.domain] = row.verdict; });
    Object.keys(held).forEach((domain) => {
      const now = saved.hasOwnProperty(domain) ? saved[domain] : null;
      const h = held[domain];
      if (now !== h.base || now === h.verdict) delete held[domain];
    });
  }

  function accept(body) {
    view = body;
    settle();
    draw(false);
    stamp.textContent = note();
  }

  async function refresh(signal) {
    if (document.hidden) return;
    try {
      const response = await fetch(url, { signal, headers: { Accept: "application/json" } });
      const body = await response.json();
      if (signal.aborted) return;
      if (response.ok) accept(body);
      else stamp.textContent = body.error || "unavailable";
    } catch {
      if (!signal.aborted) stamp.textContent = "kelsod unreachable";
    }
  }

  let stop = window.poll(refresh, 3000, false);
  save.addEventListener("click", async () => {
    const sent = Object.entries(held);
    const decisions = Object.fromEntries(sent.map(([, item]) => [item.name, item.verdict]));
    save.disabled = true;
    stop();
    try {
      const response = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ decisions })
      });
      const body = await response.json();
      if (!response.ok) {
        stamp.textContent = body.error || "not saved";
        return;
      }
      for (const [domain, item] of sent) {
        if (held[domain] === item) delete held[domain];
      }
      accept(body);
    } catch {
      stamp.textContent = "kelsod unreachable; not saved";
    } finally {
      save.disabled = false;
      stop = window.poll(refresh, 3000, false);
    }
  });

  box.querySelector("[data-net-cancel]").addEventListener("click", () => {
    held = {};
    draw(true);
  });

  if (view) { draw(true); stamp.textContent = note(); }
}
