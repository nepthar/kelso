// A request's row, for Live and Rules. Every string in it came from a
// visitor: it only ever goes in as textContent.
window.cell = (text, cls) => {
  const td = document.createElement("td");
  td.textContent = text;
  if (cls) td.className = cls;
  return td;
};
window.requestCells = r => {
  const status = window.cell(r.status, "mono"), address = window.cell(r.address, "mono");
  if (r.status >= 400) status.classList.add(r.status >= 500 ? "bad" : "muted");
  window.shortenAddress(address);
  return {
    time: window.cell(r.time ? new Date(r.time).toLocaleTimeString() : "", "mono muted"), address,
    host: window.cell(r.host, "name"), request: window.cell(`${r.method} ${r.path}`, "mono path"), status,
  };
};
// One listener for a whole table: a click on a row marked with pickable hands
// its request to go, unless the click was selecting text.
const picked = new WeakMap();
window.pickable = (tr, r) => { tr.classList.add("pick"); picked.set(tr, r); };
window.pickRows = (body, go) => {
  let down;
  body.addEventListener("pointerdown", e => { down = e; });
  body.addEventListener("click", e => {
    const r = picked.get(e.target.closest("tr"));
    if (!r) return;
    const selection = window.getSelection();
    if (selection.toString()) {
      // A shortened address selects itself even on a single click.
      if (!down || !e.target.closest("[data-short]") ||
          Math.hypot(e.clientX - down.clientX, e.clientY - down.clientY) > 4) return;
      selection.removeAllRanges();
    }
    go(r);
  });
};
