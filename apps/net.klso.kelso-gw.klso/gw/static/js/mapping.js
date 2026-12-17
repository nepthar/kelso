for (const form of document.querySelectorAll("form[data-mapping]")) {
  const app = form.querySelector("select[name=app]"), account = form.querySelector("input[name=app_account]");
  const accounts = form.querySelector("datalist"), note = form.querySelector(".account-note");
  function showAccounts() {
    const chosen = app.selectedOptions[0], names = chosen.dataset.accounts;
    account.disabled = names === "-";
    if (account.disabled) account.value = "";
    note.textContent = account.disabled
      ? `${chosen.text} cannot sign anyone in as an account. The ${form.dataset.mapping} just lets them in.`
      : `Empty, the ${form.dataset.mapping} just lets them in, on to the app's own sign-in.`;
    accounts.replaceChildren(...(account.disabled ? [] : names.split(",").filter(Boolean)).map((n) => new Option(n)));
  }
  app.addEventListener("change", showAccounts);
  showAccounts();
}
