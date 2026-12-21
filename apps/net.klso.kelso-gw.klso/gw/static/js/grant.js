const form = document.querySelector("#grant-dialog form");
if (form) {
  const app = form.querySelector("select[name=target]"), account = form.querySelector("input[name=app_account]");
  const accounts = form.querySelector("datalist"), note = form.querySelector(".account-note");
  function showAccounts() {
    const chosen = app.selectedOptions[0], names = chosen.dataset.accounts;
    account.disabled = names === "-";
    if (account.disabled) account.value = "";
    note.textContent = account.disabled
      ? `${chosen.text} cannot sign anyone in as an account. The grant just lets them in.`
      : "Empty, the grant just lets them in, on to the app's own sign-in.";
    accounts.replaceChildren(...(account.disabled ? [] : names.split(",").filter(Boolean)).map((n) => new Option(n)));
  }
  app.addEventListener("change", showAccounts);
  showAccounts();
}
