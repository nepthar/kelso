const graphs = document.querySelector(".graphs");
if (graphs) {
  const since = Number(graphs.dataset.since), until = Number(graphs.dataset.until);
  function whens(text) {
    for (const el of graphs.querySelectorAll(".graph-when")) el.textContent = text;
  }
  window.scrubGraphs(
    graphs,
    (at) => whens(new Date((since + at * (until - since)) * 1000).toLocaleTimeString([], { weekday: "short", hour: "2-digit", minute: "2-digit" })),
    () => whens(""),
  );
}
