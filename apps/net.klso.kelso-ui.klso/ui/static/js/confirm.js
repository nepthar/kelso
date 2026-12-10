// The gate on any form carrying `data-confirm`: its text in the #ask-dialog
// dialog (shared.html's ask_dialog), and the form submits only on "Yes, continue".
(function () {
  var dialog = document.getElementById("ask-dialog");
  if (!dialog) return;
  var textEl = document.getElementById("ask-text");
  var go = document.getElementById("ask-go");
  var pending = null;

  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (form.dataset.confirmed) return;
      event.preventDefault();
      pending = form;
      textEl.textContent = form.getAttribute("data-confirm");
      dialog.showModal();
      go.focus();
    });
  });

  go.addEventListener("click", function () {
    if (!pending) return;
    pending.dataset.confirmed = "1";
    pending.submit();
    dialog.close();
  });
  document.getElementById("ask-close").addEventListener("click", function () { dialog.close(); });
  dialog.addEventListener("close", function () { pending = null; });
})();
