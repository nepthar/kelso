const theme = document.getElementById("theme");
theme.addEventListener("change", () => {
  window.kelso.setTheme(theme.selectedOptions[0].getAttribute("data-href"));
});
