// The Settings page: picking a theme previews it here, before Save.
(function () {
  var theme = document.getElementById("theme");
  theme.addEventListener("change", function () {
    window.kelso.setTheme(theme.selectedOptions[0].getAttribute("data-href"));
  });
})();
