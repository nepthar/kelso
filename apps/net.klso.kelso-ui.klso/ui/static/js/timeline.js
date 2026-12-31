const timeline = document.querySelector(".tracks");
if (timeline) {
  const tip = timeline.querySelector(".lane-tip");
  const lane = timeline.querySelector(".lane");
  const anchor = lane || timeline.querySelector(".track-plot");
  const data = document.getElementById("lane-runs");
  const runs = data ? JSON.parse(data.textContent) : [];
  const since = Number(timeline.dataset.since);
  const until = Number(timeline.dataset.until);
  const COLUMNS = Number(timeline.dataset.columns);
  const MOST = 8;
  // The scale's gutter, at each plot's right edge (kelso.css).
  const GUTTER = parseFloat(getComputedStyle(timeline).getPropertyValue("--gutter"));

  function clock(t) {
    const span = until - since;
    const options = span > 8 * 86400
      ? { month: "short", day: "numeric" }
      : { hour: "2-digit", minute: "2-digit" };
    if (span > 60 * 86400) options.year = "numeric";
    else if (span > 6 * 3600) options.weekday = "short";
    return new Date(t * 1000).toLocaleString([], options);
  }

  function line(text, cls) {
    const el = document.createElement("div");
    el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function seconds(ms) {
    return ms < 60000 ? (ms / 1000).toFixed(1) + "s" : Math.round(ms / 60000) + "m";
  }

  function point(at) {
    const column = Math.min(Math.floor(at * COLUMNS), COLUMNS - 1);
    const only = timeline.dataset.share;
    const here = runs.filter((run) => {
      const c = Math.min(Math.floor((run.t - since) / (until - since) * COLUMNS), COLUMNS - 1);
      return c === column && (!only || run.share === only);
    });
    tip.replaceChildren(line(clock(since + at * (until - since)), "lane-tip-when"));
    here.slice(0, MOST).forEach((run) => {
      const words = [run.what, run.name, run.status];
      if ("ms" in run) words.push(seconds(run.ms));
      if (run.by) words.push("by " + run.by);
      tip.append(line(words.join("  "), run.failed ? "failed" : run.routine ? "routine" : ""));
    });
    if (here.length > MOST) tip.append(line("and " + (here.length - MOST) + " more", "routine"));
    tip.hidden = false;

    const frame = timeline.getBoundingClientRect();
    const box = anchor.getBoundingClientRect();
    const x = box.left - frame.left + at * (box.width - GUTTER);
    const left = at > 0.5 ? x - tip.offsetWidth - 8 : x + 8;
    tip.style.top = (lane ? box.bottom : box.top) - frame.top + 4 + "px";
    tip.style.left = Math.max(left, 4) + "px";
  }

  window.scrubGraphs(timeline, point, () => {
    if (tip) tip.hidden = true;
  });
}
