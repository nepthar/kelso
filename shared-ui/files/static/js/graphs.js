// A graph says its value at the moment pointed at. Its <svg> carries
// `data-top`, the value at the top of its box, and `data-unit`; the value is
// written in the plot's `.graph-at`. `at` is 0 to 1 across the plot, and
// `only` names the share to read instead of the total; a graph that does not
// draw that share says nothing.
window.graphValues = function (root, at, only) {
  // How far up the line is at `x`, 0 to 1, or null where it has no reading.
  function up(line, x, height) {
    var points = line.points;
    for (var i = 1; i < points.numberOfItems; i++) {
      var a = points.getItem(i - 1), b = points.getItem(i);
      if (x < a.x || x > b.x) continue;
      var y = b.x === a.x ? b.y : a.y + (b.y - a.y) * (x - a.x) / (b.x - a.x);
      return 1 - y / height;
    }
    return null;
  }

  root.querySelectorAll(".graph-plot").forEach(function (plot) {
    var svg = plot.querySelector("svg[data-top]");
    var label = plot.querySelector(".graph-at");
    if (!svg || !label) return;
    var line = svg.querySelector(only ? '.share[data-share="' + CSS.escape(only) + '"] polyline' : "polyline");
    var box = svg.viewBox.baseVal;
    var top = Number(svg.dataset.top);
    var part = line ? up(line, at * box.width, box.height) : null;
    var value = part === null ? "" : top >= 100 ? Math.round(part * top) : Number((part * top).toPrecision(3));
    label.textContent = part === null ? "" : value + (svg.dataset.unit || "");
    label.classList.toggle("before", at > 0.5);
  });
};

// Pointing at a moment in any `.track-plot` under `root` draws the cursor
// through all of them (kelso.css: `--at`, `.pointing`, `--gutter`) and writes
// each graph's value. `onPoint(at)` and `onLeave()` are the page's own.
window.scrubGraphs = function (root, onPoint, onLeave) {
  var gutter = parseFloat(getComputedStyle(root).getPropertyValue("--gutter")) || 0;

  function leave() {
    root.classList.remove("pointing");
    onLeave();
  }

  function point(event) {
    var plot = event.target.closest(".track-plot");
    if (!plot) return leave();
    var box = plot.getBoundingClientRect();
    var at = Math.min(Math.max((event.clientX - box.left) / Math.max(box.width - gutter, 1), 0), 1);
    root.style.setProperty("--at", at);
    root.classList.add("pointing");
    graphValues(root, at, root.dataset.share);
    onPoint(at);
  }

  root.addEventListener("pointermove", point);
  root.addEventListener("pointerdown", point);
  root.addEventListener("pointerleave", leave);
};
