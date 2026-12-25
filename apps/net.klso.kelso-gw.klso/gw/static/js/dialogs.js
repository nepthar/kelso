for (const button of document.querySelectorAll("[data-open]")) {
  button.addEventListener("click", () => document.getElementById(button.dataset.open).showModal());
}
for (const button of document.querySelectorAll("dialog [data-close]")) {
  button.addEventListener("click", () => button.closest("dialog").close());
}

for (const dialog of document.querySelectorAll("dialog[data-open-now]")) dialog.showModal();

const details = document.getElementById("status-details");
if (details) document.addEventListener("click", event => {
  const button = event.target.closest("[data-status-details]");
  if (!button) return;
  const content = button.nextElementSibling.content.cloneNode(true);
  content.querySelector("h2").id = "status-heading";
  details.querySelector(".status-info").replaceChildren(content);
  details.showModal();
});

const tip = document.getElementById("matrix-tip");
if (tip) {
  const show = el => {
    tip.textContent = el.dataset.tip;
    tip.style.display = "block";
    const r = el.getBoundingClientRect();
    const tw = tip.offsetWidth, th = tip.offsetHeight;
    const left = Math.min(Math.max(8, r.left + r.width / 2 - tw / 2), window.innerWidth - tw - 8);
    const top = r.top - th - 6 > 8 ? r.top - th - 6 : r.bottom + 6;
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
  };
  const hide = () => { tip.style.display = "none"; };
  for (const el of document.querySelectorAll("[data-tip]")) {
    el.addEventListener("mouseenter", () => show(el));
    el.addEventListener("focus", () => show(el));
    el.addEventListener("mouseleave", hide);
    el.addEventListener("blur", hide);
  }
}
