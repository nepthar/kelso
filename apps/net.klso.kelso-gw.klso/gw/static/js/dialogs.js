for (const button of document.querySelectorAll("[data-open]")) {
  button.addEventListener("click", () => document.getElementById(button.dataset.open).showModal());
}
for (const button of document.querySelectorAll("dialog [data-close]")) {
  button.addEventListener("click", () => button.closest("dialog").close());
}

for (const dialog of document.querySelectorAll("dialog[data-open-now]")) dialog.showModal();

const details = document.getElementById("route-details");
if (details) document.addEventListener("click", event => {
  const button = event.target.closest("[data-route-status]");
  if (!button) return;
  const content = button.nextElementSibling.content.cloneNode(true);
  content.querySelector("h2").id = "route-heading";
  details.querySelector(".route-info").replaceChildren(content);
  details.showModal();
});
