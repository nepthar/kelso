const rows = document.querySelectorAll("tr[data-share]");
const tracks = document.querySelector(".tracks");
if (rows.length && tracks) {
  let kept = null;

  function draw(id) {
    tracks.classList.toggle("sharing", id !== null);
    // js/timeline.js lists only this row's runs.
    if (id === null) delete tracks.dataset.share;
    else tracks.dataset.share = id;
    document.querySelectorAll("[data-share]").forEach((el) => {
      if (el !== tracks) el.classList.toggle("shown", el.dataset.share === id);
    });
    rows.forEach((row) => {
      row.classList.toggle("kept", row.dataset.share === kept);
    });
  }

  rows.forEach((row) => {
    const id = row.dataset.share;
    row.addEventListener("mouseenter", () => { draw(id); });
    row.addEventListener("focus", () => { draw(id); });
    row.addEventListener("mouseleave", () => { draw(kept); });
    row.addEventListener("blur", () => { draw(kept); });
    row.addEventListener("click", (event) => {
      if (event.target.closest("a")) return;
      kept = kept === id ? null : id;
      draw(kept === null ? id : kept);
    });
  });
}
