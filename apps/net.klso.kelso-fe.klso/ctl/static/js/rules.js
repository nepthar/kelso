// Rules: each rule's hits, asked for every few seconds.
(function () {
  const cells = document.querySelectorAll("[data-hits]");
  if (!cells.length) return;
  async function refresh() {
    try {
      const response = await fetch("/live/stats");
      if (response.status === 401) { location.reload(); return; }
      const { hits } = await response.json();
      for (const td of cells) td.textContent = td.dataset.hits in hits ? String(hits[td.dataset.hits]) : "";
    } catch (e) { /* the next try may answer */ }
    setTimeout(refresh, 3000);
  }
  setTimeout(refresh, 3000);
})();
