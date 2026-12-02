// The Overview's Apps table: pointing at a row, or moving to it with the
// keyboard, draws that row's share in every graph and leaves only its runs in
// the activity lane. Clicking a row keeps it drawn until it is clicked again.
(function () {
  var rows = document.querySelectorAll("tr[data-share]");
  var tracks = document.querySelector(".tracks");
  if (!rows.length || !tracks) return;
  var kept = null;

  function draw(id) {
    tracks.classList.toggle("sharing", id !== null);
    // js/timeline.js lists only this row's runs.
    if (id === null) delete tracks.dataset.share;
    else tracks.dataset.share = id;
    document.querySelectorAll("[data-share]").forEach(function (el) {
      if (el !== tracks) el.classList.toggle("shown", el.dataset.share === id);
    });
    rows.forEach(function (row) {
      row.classList.toggle("kept", row.dataset.share === kept);
    });
  }

  rows.forEach(function (row) {
    var id = row.dataset.share;
    row.addEventListener("mouseenter", function () { draw(id); });
    row.addEventListener("focus", function () { draw(id); });
    row.addEventListener("mouseleave", function () { draw(kept); });
    row.addEventListener("blur", function () { draw(kept); });
    row.addEventListener("click", function (event) {
      if (event.target.closest("a")) return;
      kept = kept === id ? null : id;
      draw(kept === null ? id : kept);
    });
  });
})();
