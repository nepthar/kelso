const ask = document.getElementById("ask-dialog");
const accept = document.getElementById("ask-go");
let pending;
for (const form of document.querySelectorAll("form[data-confirm]")) {
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    pending = form;
    const button = event.submitter;
    accept.textContent = form.dataset.action || button?.getAttribute("aria-label") ||
      button?.textContent.trim() || "Continue";
    document.getElementById("ask-text").textContent = form.dataset.confirm;
    ask.showModal();
  });
}
accept.addEventListener("click", () => {
  pending.submit();
  ask.close();
});
document.getElementById("ask-close").addEventListener("click", () => ask.close());
