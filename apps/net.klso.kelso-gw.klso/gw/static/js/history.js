// One ruler for every graph on the page: pointing at one marks the same moment
// on the others.
const roots = [...document.querySelectorAll("[data-since]")];
function whens(text) {
  for (const el of document.querySelectorAll(".graph-when")) el.textContent = text;
}
for (const root of roots) {
  const since = Number(root.dataset.since), until = Number(root.dataset.until);
  const format = until - since > 8 * 86400
    ? { month: "short", day: "numeric" }
    : { weekday: "short", hour: "2-digit", minute: "2-digit" };
  window.scrubGraphs(
    root,
    (at) => {
      for (const other of roots) {
        other.style.setProperty("--at", at);
        other.classList.add("pointing");
      }
      whens(new Date((since + at * (until - since)) * 1000).toLocaleString([], format));
    },
    () => {
      for (const other of roots) other.classList.remove("pointing");
      whens("");
    },
  );
}
