// The Overview's tracks share one time axis. Pointing at a moment in any of
// them draws a line through all of them and, while the activity lane is
// there, lists the runs that ended in that column of it.
(function () {
  var tracks = document.querySelector(".tracks");
  if (!tracks) return;
  var tip = tracks.querySelector(".lane-tip");
  var lane = tracks.querySelector(".lane");
  var data = document.getElementById("lane-runs");
  var runs = data ? JSON.parse(data.textContent) : [];
  var since = Number(tracks.dataset.since);
  var until = Number(tracks.dataset.until);
  var COLUMNS = 120;
  var MOST = 8;
  // The scale's gutter, at each plot's right edge (kelso.css).
  var GUTTER = 34;

  function clock(t) {
    var options = { hour: "2-digit", minute: "2-digit" };
    if (until - since > 6 * 3600) { options.weekday = "short"; }
    return new Date(t * 1000).toLocaleString([], options);
  }

  function line(text, cls) {
    var el = document.createElement("div");
    el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function seconds(ms) {
    return ms < 60000 ? (ms / 1000).toFixed(1) + "s" : Math.round(ms / 60000) + "m";
  }

  function point(event) {
    var plot = event.target.closest(".track-plot");
    if (!plot) return leave();
    var box = plot.getBoundingClientRect();
    var across = Math.max(box.width - GUTTER, 1);
    var at = Math.min(Math.max((event.clientX - box.left) / across, 0), 1);
    tracks.style.setProperty("--at", at);
    tracks.classList.add("pointing");
    if (!lane) return;

    var column = Math.min(Math.floor(at * COLUMNS), COLUMNS - 1);
    var only = tracks.dataset.share;
    var here = runs.filter(function (run) {
      var c = Math.min(Math.floor((run.t - since) / (until - since) * COLUMNS), COLUMNS - 1);
      return c === column && (!only || run.share === only);
    });
    tip.replaceChildren(line(clock(since + at * (until - since)), "lane-tip-when"));
    here.slice(0, MOST).forEach(function (run) {
      var words = [run.what, run.name, run.status, seconds(run.ms)];
      if (run.by) words.push("by " + run.by);
      tip.append(line(words.join("  "), run.failed ? "failed" : run.routine ? "routine" : ""));
    });
    if (here.length > MOST) tip.append(line("and " + (here.length - MOST) + " more", "routine"));
    tip.hidden = false;

    var frame = tracks.getBoundingClientRect();
    var laneBox = lane.getBoundingClientRect();
    // Beside the line, on whichever side has the room, so it covers neither
    // the moment pointed at nor what comes just after it.
    var x = laneBox.left - frame.left + at * (laneBox.width - GUTTER);
    var left = at > 0.5 ? x - tip.offsetWidth - 8 : x + 8;
    tip.style.top = laneBox.bottom - frame.top + 4 + "px";
    tip.style.left = Math.max(left, 4) + "px";
  }

  function leave() {
    tracks.classList.remove("pointing");
    if (tip) tip.hidden = true;
  }

  tracks.addEventListener("pointermove", point);
  tracks.addEventListener("pointerdown", point);
  tracks.addEventListener("pointerleave", leave);
})();
