// One ruler for every graph on the page: pointing at one marks the same moment
// on the others.
const roots = [...document.querySelectorAll("[data-since]")];
for (const root of roots) {
  const since = Number(root.dataset.since), until = Number(root.dataset.until);
  function whens(text) {
    for (const el of document.querySelectorAll(".graph-when")) el.textContent = text;
  }
  window.scrubGraphs(
    root,
    (at) => {
      for (const other of roots) {
        other.style.setProperty("--at", at);
        other.classList.add("pointing");
      }
      whens(new Date((since + at * (until - since)) * 1000).toLocaleTimeString([], { weekday: "short", hour: "2-digit", minute: "2-digit" }));
    },
    () => {
      for (const other of roots) other.classList.remove("pointing");
      whens("");
    },
  );
}
