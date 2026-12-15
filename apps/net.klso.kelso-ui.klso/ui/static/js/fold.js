document.querySelectorAll("button[data-fold]").forEach((button) => {
  const folded = document.getElementById(button.getAttribute("aria-controls"));
  if (!folded) return;
  button.addEventListener("click", () => {
    folded.hidden = !folded.hidden;
    button.setAttribute("aria-expanded", String(!folded.hidden));
  });
});
