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
