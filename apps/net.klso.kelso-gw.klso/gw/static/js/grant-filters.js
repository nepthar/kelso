const filters = document.getElementById("grant-filters");
const search = filters.querySelector("input");
const network = filters.querySelector('[name="network"]');
const status = filters.querySelector('[name="status"]');
const rows = Array.from(document.querySelectorAll(".all-grants tbody tr"), row => ({
  row,
  text: (row.textContent + " " + row.dataset.app).toLowerCase(),
}));

function filter() {
  const words = search.value.toLowerCase().trim().split(/\s+/);
  let matches = 0;
  for (const { row, text } of rows) {
    const { scope, state } = row.dataset;
    row.hidden = (network.value && scope !== "any" && scope !== network.value) ||
      (status.value && state !== status.value) || !words.every(word => text.includes(word));
    if (!row.hidden) matches++;
  }
  filters.querySelector('[role="status"]').textContent =
    matches === rows.length ? "" : `${matches} of ${rows.length}`;
  document.getElementById("no-matches").hidden = matches > 0;
}

filters.addEventListener("input", filter);
filter();
