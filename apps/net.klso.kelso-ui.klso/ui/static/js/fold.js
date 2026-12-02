// A button that shows or hides the element it controls: `data-fold` on the
// button, the element's id in `aria-controls`.
(function () {
  document.querySelectorAll("button[data-fold]").forEach(function (button) {
    var folded = document.getElementById(button.getAttribute("aria-controls"));
    if (!folded) return;
    button.addEventListener("click", function () {
      folded.hidden = !folded.hidden;
      button.setAttribute("aria-expanded", String(!folded.hidden));
    });
  });
})();
