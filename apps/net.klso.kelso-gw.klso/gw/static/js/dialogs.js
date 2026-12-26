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

for (const row of document.querySelectorAll(".sharing .expandable")) {
  const button = row.querySelector(".disclosure");
  const list = document.getElementById(button.getAttribute("aria-controls"));
  row.addEventListener("click", event => {
    if (event.target.closest("a, .act")) return;
    list.hidden = !list.hidden;
    button.setAttribute("aria-expanded", String(!list.hidden));
  });
}
