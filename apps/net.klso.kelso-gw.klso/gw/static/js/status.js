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
    panel.querySelector(":focus-visible") || !window.getSelection().isCollapsed ||
    panel.querySelector("details[open]");
}
window.poll(async signal => {
  if (busy()) return;
  try {
    const response = await fetch("/admin/status/now", { signal });
    if (response.status === 401) { location.reload(); return; }
    if (!response.ok) throw new Error(response.statusText);
    const html = await response.text();
    if (busy()) return;
    const scroll = Array.from(panel.querySelectorAll(".scroll"), el => [el.scrollLeft, el.scrollTop]);
    panel.innerHTML = html;
    panel.querySelectorAll("[data-address]").forEach(window.shortenAddress);
    panel.querySelectorAll(".scroll").forEach((el, i) => { if (scroll[i]) el.scrollTo(...scroll[i]); });
    stamp.textContent = "Updated " + new Date().toLocaleTimeString();
  } catch {
    stamp.textContent = "Unable to update. Retrying…";
  }
}, 5000, false);
