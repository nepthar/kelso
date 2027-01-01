for (const button of document.querySelectorAll("[data-open]")) {
  button.addEventListener("click", () => document.getElementById(button.dataset.open).showModal());
}
for (const button of document.querySelectorAll("dialog [data-close]")) {
  button.addEventListener("click", () => button.closest("dialog").close());
}

for (const dialog of document.querySelectorAll("dialog[data-open-now]")) dialog.showModal();
for (const dialog of document.querySelectorAll("dialog[data-leave]")) {
  dialog.addEventListener("close", () => location.assign(dialog.dataset.leave));
}

const details = document.getElementById("status-details");
if (details) document.addEventListener("click", event => {
  const button = event.target.closest("[data-status-details]");
  if (!button) return;
  const content = button.nextElementSibling.content.cloneNode(true);
  content.querySelector("h2").id = "status-heading";
  details.querySelector(".status-info").replaceChildren(content);
  details.showModal();
});
