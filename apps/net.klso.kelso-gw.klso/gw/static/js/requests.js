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
  async function more(signal) {
    const url = requests.dataset.from + (after === null ? "" : `&after=${after}`);
    const response = await fetch(url, { signal });
    if (response.status === 401) { location.reload(); return; }
    if (!response.ok) throw new Error(response.statusText);
    const { rows, next } = await response.json();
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
    if (document.hidden) return;
    try {
      await more(signal);
    } catch {
      if (!signal.aborted) stamp.textContent = "Unable to refresh requests. Retrying…";
    }
  }, 2000);
}
