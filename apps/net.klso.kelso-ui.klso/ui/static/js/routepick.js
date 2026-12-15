// Picking no provider posts the field's empty value (data-empty), not a blank,
// which would change nothing.
document.querySelectorAll("tr[data-route-pick]").forEach((row) => {
  const input = row.querySelector("input[data-route-value]");
  const empty = input.dataset.empty || "";
  const boxes = row.querySelectorAll(".multi-pick input[type=checkbox]");
  const summary = row.querySelector(".multi-pick summary");
  const primary = row.querySelector("select[data-route-primary]");

  function picked() {
    return input.value.split(",").map((t) => t.trim())
      .filter((t) => t && t !== empty);
  }
  function show() {
    const on = picked();
    boxes.forEach((b) => { b.checked = on.indexOf(b.value) !== -1; });
    summary.textContent = on.length ? on.join(", ") : "none";
    [...primary.options].forEach((o) => {
      o.hidden = o.disabled = on.indexOf(o.value) === -1;
    });
    primary.disabled = !on.length;
    primary.value = on.length ? on[0] : "";
  }
  function write() {
    let on = [...boxes].filter((b) => b.checked)
      .map((b) => b.value);
    const first = on.indexOf(primary.value) !== -1 ? primary.value : on[0];
    if (first) on = [first].concat(on.filter((t) => t !== first));
    input.value = on.length ? on.join(",") : empty;
    show();
    // configform.js shows Save on an input event.
    input.dispatchEvent(new Event("input", { bubbles: true }));
  }

  boxes.forEach((b) => { b.addEventListener("change", write); });
  primary.addEventListener("change", write);
  // configform.js's Cancel puts the list back and says so.
  input.addEventListener("change", show);
  show();
});

document.querySelectorAll("details.multi-pick").forEach((d) => {
  d.addEventListener("toggle", () => {
    if (!d.open) return;
    const box = d.querySelector("summary").getBoundingClientRect();
    const menu = d.querySelector(".multi-pick-menu");
    menu.style.left = box.left + "px";
    menu.style.top = box.bottom + 2 + "px";
    menu.style.minWidth = box.width + "px";
  });
});
function closeAll(except) {
  document.querySelectorAll("details.multi-pick[open]").forEach((d) => {
    if (d !== except) d.open = false;
  });
}
document.addEventListener("click", (event) => {
  closeAll(event.target.closest && event.target.closest("details.multi-pick"));
});
document.addEventListener("scroll", () => { closeAll(null); }, true);
