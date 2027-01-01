// Shows the title of a status or hint at once, where the browser's own tooltip
// is slow or missing. The title is put back when the pointer leaves.
const tip = document.createElement("div");
tip.className = "tip";
tip.setAttribute("role", "tooltip");
tip.hidden = true;
document.body.append(tip);
let shown = null;

function hide() {
  if (!shown) return;
  shown.title = tip.textContent;
  shown = null;
  tip.hidden = true;
}

document.addEventListener("mouseover", event => {
  if (shown?.contains(event.target)) return;
  hide();
  const target = event.target.closest?.(".status[title], .hint[title]");
  if (!target || !target.title) return;
  shown = target;
  tip.textContent = target.title;
  target.removeAttribute("title");
  tip.hidden = false;
  const at = target.getBoundingClientRect();
  const size = tip.getBoundingClientRect();
  const below = at.bottom + 6 + size.height <= innerHeight;
  tip.style.top = `${below ? at.bottom + 6 : Math.max(8, at.top - 6 - size.height)}px`;
  tip.style.left = `${Math.max(8, Math.min(at.left, innerWidth - size.width - 8))}px`;
});
// The pointer left the window, or Status replaced the element under it.
document.addEventListener("mouseout", event => {
  if (!event.relatedTarget) hide();
});
addEventListener("blur", hide);
addEventListener("scroll", hide, true);
new MutationObserver(() => {
  if (shown && !shown.isConnected) hide();
}).observe(document.body, { childList: true, subtree: true });
