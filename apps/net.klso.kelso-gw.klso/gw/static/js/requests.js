// Every string here came from a visitor: it only ever goes in as textContent.
const requests = document.getElementById("requests");
if (requests) {
  const body = requests.tBodies[0], empty = document.getElementById("requests-empty");
  const stamp = document.getElementById("requests-stamp");
  const KEEP = 100;
  let after = null;
  function cell(text, cls) {
    const td = document.createElement("td");
    td.textContent = text;
    if (cls) td.className = cls;
    return td;
  }
  const traffic = document.getElementById("route-traffic").tBodies[0];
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
  function updateTraffic({routes, elapsed_ms, next}) {
    const instance = next.split(":")[0];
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
  function renderTraffic() {
    latest.sort(order);
    traffic.replaceChildren(...latest.map(r => {
      const tr = document.createElement("tr");
      const link = document.createElement("a");
      link.href = "https://" + r.host + "/";
      link.textContent = r.host;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      const host = cell("", "name");
      host.append(link);
      const rate = cell(r.rate == null ? "—" : number.format(r.rate), "mono rate");
      if (!r.rate) rate.classList.add("muted");
      tr.append(host, rate, cell(r.app), cell(r.state || "—"), cell(r.destination, "mono muted"), cell(r.maker || "—"));
      return tr;
    }));
  }
  async function more(signal) {
    const url = requests.dataset.from + (after === null ? "" : `?after=${after}`);
    const response = await fetch(url, { signal });
    if (response.status === 401) { location.reload(); return; }
    if (!response.ok) throw new Error(response.statusText);
    const sample = await response.json();
    updateTraffic(sample);
    const { rows, next } = sample;
    after = next;
    for (const r of rows.slice(-KEEP)) {
      const tr = document.createElement("tr");
      const status = cell(r.status, "mono");
      if (r.status >= 400) status.classList.add(r.status >= 500 ? "bad" : "muted");
      tr.title = r.user_agent;
      const address = cell(r.address, "mono");
      window.shortenAddress(address);
      tr.append(
        cell(r.time ? new Date(r.time).toLocaleTimeString() : "", "mono muted"), address,
        cell(r.from, "muted"), cell(r.host, "name"), cell(`${r.method} ${r.path}`, "mono path"), status, cell(`${r.ms} ms`, "mono muted"),
        cell(r.rule, "mono bad"),
      );
      if (r.blockable) {
        tr.classList.add("pick");
        // A shortened address selects itself even on a single click.
        let down;
        if (address.dataset.short) address.addEventListener("pointerdown", e => { down = e; });
        tr.addEventListener("click", e => {
          const selection = window.getSelection();
          if (selection.toString()) {
            if (!down || !address.contains(e.target) ||
                Math.hypot(e.clientX - down.clientX, e.clientY - down.clientY) > 4) return;
            selection.removeAllRanges();
          }
          document.dispatchEvent(new CustomEvent("block-like", { detail: r }));
        });
      }
      body.prepend(tr);
    }
    while (body.rows.length > KEEP) body.deleteRow(-1);
    requests.hidden = !body.rows.length;
    empty.hidden = !requests.hidden;
    stamp.textContent = "Updated " + new Date().toLocaleTimeString();
  }
  window.poll(async (signal) => {
    if (document.hidden) { previous = null; return; }
    try {
      await more(signal);
    } catch {
      previous = null;
      if (!signal.aborted) {
        stamp.textContent = "Unable to refresh traffic. Retrying…";
        for (const r of latest) r.rate = null;
        renderTraffic();
      }
    }
  }, 1000);
}
