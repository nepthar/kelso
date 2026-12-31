// Every string here came from a visitor: it only ever goes in as textContent.
const requests = document.getElementById("requests");
if (requests) {
  const body = requests.tBodies[0], empty = document.getElementById("requests-empty");
  const stamp = document.getElementById("requests-stamp");
  const { cell, requestCells, pickable } = window;
  let displayed;
  // Rules picks this up and starts a rule from it.
  window.pickRows(body, r => {
    sessionStorage.setItem("rule-like", JSON.stringify(r));
    location.href = "/admin/rules";
  });
  const traffic = document.getElementById("route-traffic").tBodies[0];
  const filters = document.getElementById("requests-filters");
  const only = filters.querySelector("[name=host]");
  const anyHost = document.getElementById("requests-any-host");
  const number = new Intl.NumberFormat();
  let previous, latest = [], key = "rate", direction = -1;
  const compare = new Intl.Collator(undefined, {numeric: true});
  for (const button of document.querySelectorAll("#route-traffic [data-sort]")) {
    button.addEventListener("click", () => {
      const next = button.dataset.sort;
      direction = key === next ? -direction : next === "rate" ? -1 : 1;
      key = next;
      traffic.closest("table").querySelector("[aria-sort]").removeAttribute("aria-sort");
      button.parentElement.setAttribute("aria-sort", direction === 1 ? "ascending" : "descending");
      renderTraffic();
    });
  }
  function order(a, b) {
    // Keep missing samples last. A hostname identifies one route across polls.
    if ((a[key] == null) !== (b[key] == null)) return a[key] == null ? 1 : -1;
    const primary = key === "rate" ? a.rate - b.rate : compare.compare(a[key], b[key]);
    return direction * primary || compare.compare(a.host, b.host);
  }
  function updateTraffic({routes, elapsed_ms, instance}) {
    const seconds = previous && instance === previous.instance ? (elapsed_ms - previous.time) / 1000 : 0;
    const totals = new Map();
    for (const r of routes) {
      totals.set(r.host, r.bytes);
      const before = previous?.totals.get(r.host);
      r.rate = seconds > 0 && before != null && r.bytes != null && r.bytes >= before
        ? Math.round((r.bytes - before) / seconds) : null;
    }
    previous = {instance, time: elapsed_ms, totals};
    latest = routes;
    renderTraffic();
  }
  const byHost = new Map();
  function routeRow(host) {
    const tr = document.createElement("tr");
    const link = document.createElement("a");
    link.href = "https://" + host + "/";
    link.textContent = host;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    const name = cell("", "name");
    name.append(link);
    tr.append(name, cell("", "mono rate"), cell(""), cell(""));
    tr.dataset.host = host;
    tr.classList.toggle("kept", host === only.value);
    byHost.set(host, tr);
    return tr;
  }
  // A row lists only its host's requests; the same row again lists every host's.
  traffic.addEventListener("click", event => {
    const host = event.target.closest("tr")?.dataset.host;
    if (!host || event.target.closest("a") || window.getSelection().toString()) return;
    showHost(host === only.value ? "" : host);
  });
  function showHost(host) {
    if (![...only.options].some(o => o.value === host)) only.add(new Option(host));
    only.value = host;
    only.dispatchEvent(new Event("change", { bubbles: true }));
  }
  anyHost.addEventListener("click", () => showHost(""));
  // The browser can bring a picked host back with the page.
  anyHost.hidden = !only.value;
  function renderTraffic() {
    latest.sort(order);
    const hosts = new Set(latest.map(r => r.host));
    for (const [host, tr] of byHost) {
      if (hosts.has(host)) continue;
      tr.remove();
      byHost.delete(host);
    }
    // Keep links and selections intact while someone uses the table.
    const selection = window.getSelection();
    const interacting = traffic.matches(":focus-within, :active") ||
      (!selection.isCollapsed && traffic.contains(selection.anchorNode));
    latest.forEach((r, i) => {
      const tr = byHost.get(r.host) || routeRow(r.host);
      const values = [r.rate == null ? "—" : number.format(r.rate), r.app, r.state || "—"];
      values.forEach((text, j) => {
        const td = tr.cells[j + 1];
        if (td.textContent !== text) td.textContent = text;
      });
      tr.cells[1].classList.toggle("muted", !r.rate);
      if (interacting) {
        if (!tr.isConnected) traffic.append(tr);
      } else if (traffic.rows[i] !== tr) {
        traffic.insertBefore(tr, traffic.rows[i] || null);
      }
    });
  }
  // Which requests to list; changing one starts the list again.
  function query() {
    return new URLSearchParams([...filters.querySelectorAll("select")].map(s => [s.name, s.value])).toString();
  }
  filters.addEventListener("change", () => {
    anyHost.hidden = !only.value;
    for (const [host, tr] of byHost) tr.classList.toggle("kept", host === only.value);
    displayed = null;
    body.replaceChildren();
    requests.hidden = true;
    empty.hidden = false;
    empty.textContent = "No request like that yet.";
  });
  async function refresh(signal) {
    const mine = query();
    const url = `${requests.dataset.from}?${mine}`;
    const response = await fetch(url, { signal });
    if (response.status === 401) { location.reload(); return; }
    if (!response.ok) throw new Error(response.statusText);
    const sample = await response.json();
    updateTraffic(sample);
    if (mine !== query()) return;
    stamp.hidden = true;
    const snapshot = JSON.stringify(sample.rows);
    if (snapshot === displayed) return;
    const selection = window.getSelection();
    if (body.matches(":active") || (!selection.isCollapsed && body.contains(selection.anchorNode))) return;
    const rows = sample.rows.reverse().map(r => {
      const tr = document.createElement("tr"), c = requestCells(r);
      tr.title = r.user_agent;
      tr.classList.toggle("blocked", Boolean(r.rule));
      tr.append(c.time, c.address, cell(r.from, "muted"), c.host, c.request, c.status, cell(r.ms === null ? "" : `${r.ms} ms`, "mono muted"), cell(r.rule, "mono bad"));
      if (r.blockable) pickable(tr, r);
      return tr;
    });
    body.replaceChildren(...rows);
    displayed = snapshot;
    requests.hidden = !body.rows.length;
    empty.hidden = !requests.hidden;
  }
  window.poll(async (signal) => {
    if (document.hidden) { previous = null; return; }
    try {
      await refresh(signal);
    } catch {
      previous = null;
      if (!signal.aborted) {
        stamp.textContent = "Unable to refresh traffic. Retrying…";
        stamp.hidden = false;
        for (const r of latest) r.rate = null;
        renderTraffic();
      }
    }
  }, 1000);
}
