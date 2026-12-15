// A graph's <svg> carries `data-top`, the value at the top of its box, and
// `data-unit`; the value pointed at goes in the plot's `.graph-at`.
function graphValues(root, at, only) {
  function up(line, x, height) {
    const points = line.points;
    for (let i = 1; i < points.numberOfItems; i++) {
      const a = points.getItem(i - 1), b = points.getItem(i);
      if (x < a.x || x > b.x) continue;
      const y = b.x === a.x ? b.y : a.y + (b.y - a.y) * (x - a.x) / (b.x - a.x);
      return 1 - y / height;
    }
    return null;
  }

  root.querySelectorAll(".graph-plot").forEach((plot) => {
    const svg = plot.querySelector("svg[data-top]");
    const label = plot.querySelector(".graph-at");
    if (!svg || !label) return;
    const line = svg.querySelector(only ? '.share[data-share="' + CSS.escape(only) + '"] polyline' : "polyline");
    const box = svg.viewBox.baseVal;
    const top = Number(svg.dataset.top);
    const part = line ? up(line, at * box.width, box.height) : null;
    const value = part === null ? "" : top >= 100 ? Math.round(part * top) : Number((part * top).toPrecision(3));
    label.textContent = part === null ? "" : value + (svg.dataset.unit || "");
    label.classList.toggle("before", at > 0.5);
  });
}

// kelso.css draws the cursor from `--at`, `.pointing` and `--gutter`.
window.scrubGraphs = (root, onPoint, onLeave) => {
  const gutter = parseFloat(getComputedStyle(root).getPropertyValue("--gutter")) || 0;

  function leave() {
    root.classList.remove("pointing");
    onLeave();
  }

  function point(event) {
    const plot = event.target.closest(".track-plot");
    if (!plot) return leave();
    const box = plot.getBoundingClientRect();
    const at = Math.min(Math.max((event.clientX - box.left) / Math.max(box.width - gutter, 1), 0), 1);
    root.style.setProperty("--at", at);
    root.classList.add("pointing");
    graphValues(root, at, root.dataset.share);
    onPoint(at);
  }

  root.addEventListener("pointermove", point);
  root.addEventListener("pointerdown", point);
  root.addEventListener("pointerleave", leave);
};
