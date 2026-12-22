// Says what a change would do before it is saved. The server works it out from
// the form that would save it, at the form's own path + "/preview".
async function preview(form, into, go, signal) {
  go.disabled = true;
  try {
    const response = await fetch(form.getAttribute("action") + "/preview", {
      method: "POST", body: new URLSearchParams(new FormData(form)), signal,
    });
    if (response.redirected) { location.reload(); return; }
    const html = await response.text();
    if (signal.aborted) return;
    if (!response.ok && response.status !== 400) throw new Error(response.statusText);
    into.innerHTML = html;
    go.disabled = !response.ok;
  } catch {
    if (!signal.aborted) into.textContent = "Could not work out what this changes. Reload the page and try again.";
  }
}

const dialog = document.getElementById("change-dialog");
if (dialog) {
  const go = document.getElementById("change-go"), into = dialog.querySelector(".preview");
  let form, asked;
  document.addEventListener("submit", event => {
    if (!event.target.matches("form[data-preview]")) return;
    event.preventDefault();
    form = event.target;
    dialog.querySelector("h2").textContent = form.dataset.title;
    go.textContent = form.dataset.go;
    into.replaceChildren();
    dialog.showModal();
    asked = new AbortController();
    preview(form, into, go, asked.signal);
  });
  dialog.addEventListener("close", () => asked.abort());
  go.addEventListener("click", () => { go.disabled = true; form.submit(); });
}

const editor = document.querySelector("#grant-dialog form");
if (editor) {
  const box = editor.closest("dialog"), into = editor.querySelector(".preview");
  const go = editor.querySelector("button.default"), note = document.getElementById("grant-note");
  const { visitor, target, scope, access, app_account: name, replaces } = editor.elements;
  const as = document.getElementById("grant-as"), names = document.getElementById("grant-accounts");
  let asked, timer;

  function ask() {
    clearTimeout(timer);
    asked?.abort();
    go.disabled = true;
    if (access.value === "user" && !name.value.trim()) {
      into.textContent = "Enter the app account to sign them in as.";
      return;
    }
    asked = new AbortController();
    preview(editor, into, go, asked.signal);
  }
  function fit() {
    const anyone = visitor.value === "anyone", route = target.selectedOptions[0];
    const accounts = route?.dataset.accounts, api = route && "api" in route.dataset;
    const allowed = { pass: true, user: !anyone && accounts !== undefined, api: anyone && api };
    for (const option of access.options) option.hidden = option.disabled = !allowed[option.value];
    if (!allowed[access.value]) access.value = "pass";
    note.textContent = anyone
      ? (api ? "" : "This app declares nothing for its own clients, so App only is not offered.")
      : (allowed.user ? "" : "This app cannot be told who is visiting, so it asks them itself.");
    as.hidden = name.disabled = access.value !== "user";
    names.replaceChildren(...(accounts ?? "").split(",").filter(Boolean).map(n => new Option(n)));
  }
  document.addEventListener("click", event => {
    const button = event.target.closest("[data-grant]");
    if (!button) return;
    const wanted = button.dataset;
    if (wanted.target) target.value = wanted.target;
    scope.value = wanted.scope;
    access.value = wanted.access;
    name.value = wanted.appAccount;
    replaces.value = wanted.replaces;
    fit();
    box.showModal();
    ask();
  });
  // The app account asks as it is typed. Its change comes with the click that
  // leaves it, and would turn off the button being clicked.
  editor.addEventListener("change", event => {
    if (event.target === name) return;
    fit();
    ask();
  });
  name.addEventListener("input", () => {
    go.disabled = true;
    clearTimeout(timer);
    timer = setTimeout(ask, 250);
  });
  editor.addEventListener("submit", event => { if (go.disabled) event.preventDefault(); });
  box.addEventListener("close", () => { clearTimeout(timer); asked?.abort(); });
}
