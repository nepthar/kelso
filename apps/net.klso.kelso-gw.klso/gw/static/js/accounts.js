for (const row of document.querySelectorAll("tr[data-href]")) {
  row.addEventListener("click", (e) => {
    if (!e.target.closest("a, button, form")) location.href = row.dataset.href;
  });
}
