// A graph says its value at the moment pointed at. Its <svg> carries
// `data-top`, the value at the top of its box, and `data-unit`; the value is
// written in the plot's `.graph-at`. `at` is 0 to 1 across the plot, and
// `only` names the share to read instead of the total, where one is drawn.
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
    var share = only && svg.querySelector('.share[data-share="' + CSS.escape(only) + '"] polyline');
    var line = share || svg.querySelector("polyline");
    var box = svg.viewBox.baseVal;
    var top = Number(svg.dataset.top);
    var part = line ? up(line, at * box.width, box.height) : null;
    var value = part === null ? "" : top >= 100 ? Math.round(part * top) : Number((part * top).toPrecision(3));
    label.textContent = part === null ? "" : value + (svg.dataset.unit || "");
    label.classList.toggle("before", at > 0.5);
  });
};
