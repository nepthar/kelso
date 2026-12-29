const panel = document.getElementById("status-now");
const stamp = document.getElementById("refresh-stamp");
const end = document.getElementById("end-session");
panel.addEventListener("click", event => {
  const button = event.target.closest("[data-end]");
  if (button) {
    end.action = button.dataset.end;
    end.dataset.confirm = button.dataset.question;
    end.requestSubmit();
  }
  if (event.target.closest('a[href="#certificates"]')) document.getElementById("certificates").open = true;
});

function busy() {
  return document.hidden || document.querySelector("dialog[open]") ||
    panel.querySelector(":focus-visible:not(summary)") || !window.getSelection().isCollapsed;
}
window.poll(async signal => {
  if (busy()) return;
  try {
    const response = await fetch("/admin/status/now", { signal });
    if (response.status === 401) { location.reload(); return; }
    if (!response.ok) throw new Error(response.statusText);
    const html = await response.text();
    if (busy()) return;
    const scroll = new Map(Array.from(panel.querySelectorAll(".scroll"), el => [el.id, [el.scrollLeft, el.scrollTop]]));
    const open = Array.from(panel.querySelectorAll("details[open]"), el => el.id);
    const focused = panel.querySelector("summary:focus")?.parentElement.id;
    panel.innerHTML = html;
    panel.querySelectorAll("[data-address]").forEach(window.shortenAddress);
    for (const id of open) {
      const section = document.getElementById(id);
      if (section) section.open = true;
    }
    if (focused) document.getElementById(focused)?.querySelector("summary").focus({preventScroll: true});
    for (const [id, position] of scroll) document.getElementById(id)?.scrollTo(...position);
    stamp.textContent = "Updated " + new Date().toLocaleTimeString();
  } catch {
    if (!signal.aborted) stamp.textContent = "Unable to update. Retrying…";
  }
}, 5000, false);
