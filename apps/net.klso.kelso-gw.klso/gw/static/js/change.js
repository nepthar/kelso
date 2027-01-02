// Says what a change would do before it is saved. The server works it out and
// answers {previews, nothing} or {error}: a form's own path + "/preview" for a
// switch, /admin/grants/test for a grant. Grants are saved through /api/grants.
function el(tag, cls, ...kids) {
  const made = document.createElement(tag);
  if (cls) made.className = cls;
  made.append(...kids);
  return made;
}
const status = (text, tone) => el("span", `status ${tone}`.trim(), el("span", "mark"), text);
const reached = r => [r.text, ...(r.why ? [" ", el("span", "muted", `(${r.why})`)] : [])];

function section(s) {
  const head = el("h3", "", s.network);
  if (s.waits.length) head.append(" ", el("span", "muted", `once ${s.waits.join(" and ")}`));
  const shifts = s.shifts.map(shift => el("li", "",
    status(`${shift.what}: ${shift.names.join(", ")}`, shift.tone),
    " ",
    el("span", "sub", ...(shift.before ? [...reached(shift.before), " → "] : []), ...reached(shift.after))));
  const made = el("section", "change", head, el("ul", "", ...shifts));
  if (s.exposes === "pass") {
    made.append(el("p", "", el("b", "", "Every page opens to the whole internet."),
      " Only the app's own sign-in, if it has one, protects what is behind it."));
  } else if (s.exposes) {
    made.append(el("p", "", "Open to the whole internet, for app clients:"), ...s.paths.map(line => el("p", "", line)));
  }
  made.append(el("p", "muted", `Who can connect then: ${s.who}`));
  return made;
}

function show(into, answer) {
  if (answer.error) {
    into.replaceChildren(el("div", "notice error", el("b", "", answer.error)));
    return;
  }
  const many = answer.previews.length > 1;
  into.replaceChildren(...answer.previews.flatMap(p => [
    ...(many ? [el("h3", "mono", p.host)] : []),
    ...(p.note ? [el("p", "", p.note)] : []),
    ...p.sections.map(section),
  ]));
  if (!answer.previews.length) into.append(el("p", "", answer.nothing));
}

async function preview(url, init, into, go, signal) {
  go.disabled = true;
  try {
    const response = await fetch(url, { ...init, signal });
    if (response.redirected || response.status === 401) { location.reload(); return; }
    const answer = await response.json();
    if (signal.aborted) return;
    if (!response.ok && !answer.error) throw new Error(response.statusText);
    const summary = answer.previews?.[0]?.summary;
    if (summary) into.textContent = summary;
    else show(into, answer);
    go.disabled = !response.ok;
  } catch {
    if (!signal.aborted) into.textContent = "Could not work out what this changes. Reload the page and try again.";
  }
}

// Saved but not yet with the frontend is still saved: the page under the
// dialog is out of date either way.
let stale = false;
async function save(method, url, body, into, go) {
  go.disabled = true;
  let answer = {};
  try {
    const sent = body ? { body: JSON.stringify(body), headers: { "Content-Type": "application/json" } } : {};
    const response = await fetch(url, { method, ...sent });
    if (response.redirected || response.status === 401) { location.reload(); return; }
    answer = await response.json();
    if (response.ok && !answer.problem) { location.reload(); return; }
    stale ||= response.ok;
  } catch { /* Said below. */ }
  show(into, { error: answer.error ?? answer.problem ?? "Could not save this. Reload the page and try again." });
}
const leave = () => { if (stale) location.reload(); };

const dialog = document.getElementById("change-dialog");
if (dialog) {
  const go = document.getElementById("change-go"), into = dialog.querySelector(".preview");
  let confirmed, asked;
  function confirm(title, label, url, init, then) {
    dialog.querySelector("h2").textContent = title;
    go.textContent = label;
    into.replaceChildren();
    confirmed = then;
    dialog.showModal();
    asked = new AbortController();
    preview(url, init, into, go, asked.signal);
  }
  document.addEventListener("submit", event => {
    const form = event.target;
    if (!form.matches("form[data-preview]")) return;
    event.preventDefault();
    confirm(form.dataset.title, form.dataset.go, form.getAttribute("action") + "/preview",
      { method: "POST", body: new URLSearchParams(new FormData(form)) }, () => form.submit());
  });
  document.addEventListener("click", event => {
    const button = event.target.closest("[data-grant-remove]");
    const id = button?.dataset.grantRemove;
    if (!id) return;
    confirm(button.dataset.removal, "Remove", `/admin/grants/test?op=delete&id=${id}`, {},
      () => save("DELETE", `/api/grants/${id}`, null, into, go));
  });
  dialog.addEventListener("close", () => { asked.abort(); leave(); });
  go.addEventListener("click", () => { go.disabled = true; confirmed(); });
}

const editor = document.querySelector("#grant-dialog form");
if (editor) {
  const box = editor.closest("dialog"), into = editor.querySelector(".preview");
  const go = editor.querySelector("button.default");
  const { visitor, target, lan, internet, api, username, known } = editor.elements;
  const link = document.getElementById("grant-link");
  const accountsNote = document.getElementById("grant-accounts-note");
  const person = () => visitor.dataset.name || visitor.selectedOptions?.[0]?.dataset.name;
  const group = () => visitor.value === "all";
  const selfBox = document.getElementById("grant-self");
  const anyone = () => visitor.value === "anyone";
  const route = () => target.selectedOptions[0];
  let id, asked, accountsAsked, timer, account, accountsCache = {};
  const setNote = (text = "") => {
    if (accountsNote) { accountsNote.textContent = text; accountsNote.hidden = !text; }
  };

  function applyAccounts(names, value) {
    known.replaceChildren(new Option("No link", ""), ...names.map(n => new Option(n, n)));
    if (value && !names.includes(value)) known.add(new Option(value + " (unavailable)", value));
    known.hidden = !names.length;
    username.hidden = !known.hidden;
    link.querySelector("label").htmlFor = known.hidden ? username.id : known.id;
    account = known.hidden ? username : known;
    account.value = value;
  }

  async function loadAccounts(selectedTarget) {
    const at = selectedTarget.indexOf("/");
    if (at < 0) return;
    accountsAsked = new AbortController();
    const { signal } = accountsAsked;
    setNote("Loading accounts…");
    try {
      const q = new URLSearchParams({
        app: selectedTarget.slice(0, at),
        host: selectedTarget.slice(at + 1),
      });
      const response = await fetch(`/admin/grants/accounts?${q}`, { signal });
      if (response.redirected || response.status === 401) { location.reload(); return; }
      const data = await response.json();
      if (signal.aborted || target.value !== selectedTarget || anyone()) return;
      if (!response.ok) throw new Error(data.error);
      const list = Array.isArray(data.accounts) ? data.accounts : [];
      if (list.length) {
        accountsCache[selectedTarget] = list;
        const current = account.value.trim();
        const hadFocus = document.activeElement === username;
        if (!hadFocus || !current) {
          applyAccounts(list, current);
          if (hadFocus && !known.hidden) known.focus();
        }
        setNote();
      } else {
        if (!data.note) accountsCache[selectedTarget] = [];
        setNote(data.note || "");
      }
    } catch {
      if (!signal.aborted) setNote("Account list currently not available");
    }
  }

  function fit(value = "", level = "") {
    accountsAsked?.abort();
    setNote();
    const app = route().dataset;
    if (api) api.parentElement.hidden = !anyone() || (!api.checked && !("api" in app));
    if (selfBox) {
      selfBox.hidden = !group() || !("header" in app);
      editor.elements.self.checked = !selfBox.hidden && level === "user";
    }
    if (anyone() || group()) {
      if (link) link.hidden = true;
      return;
    }
    link.hidden = !("signIn" in app) && !value;
    link.open = !!value;
    link.querySelector("summary").textContent = `Link an account in ${app.name} (optional)`;
    const cached = accountsCache[target.value];
    applyAccounts(cached ?? [], value);
    if ("listsAccounts" in app && target.value && !cached) loadAccounts(target.value);
  }

  function grant() {
    const at = target.value.indexOf("/");
    const name = anyone() || group() ? "" : account.value.trim();
    return {
      app: target.value.slice(0, at), host: target.value.slice(at + 1),
      scope: lan.checked ? (internet.checked ? "any" : "lan") : "internet",
      level: name || (group() && editor.elements.self.checked) ? "user" : anyone() && api.checked ? "api" : "pass", app_account: name,
      ...(anyone() ? {} : { account: group() ? "all" : Number(visitor.value) }),
    };
  }

  function ask() {
    clearTimeout(timer);
    asked?.abort();
    go.disabled = true;
    into.replaceChildren();
    if (!visitor.value || !target.value) return;
    if (!lan.checked && !internet.checked) {
      into.textContent = "Choose at least one network.";
      return;
    }
    asked = new AbortController();
    const query = new URLSearchParams({ op: id ? "update" : "create", ...(id && { id }), ...grant() });
    preview(`/admin/grants/test?${query}`, {}, into, go, asked.signal);
  }

  document.addEventListener("click", event => {
    const button = event.target.closest("[data-grant]");
    if (!button) return;
    const wanted = button.dataset;
    id = wanted.id;
    target.value = wanted.target || "";
    if (visitor.type !== "hidden") {
      visitor.value = wanted.person;
      visitor.parentElement.hidden = !!wanted.person;
      target.parentElement.hidden = !!wanted.target;
    }
    lan.checked = wanted.scope !== "internet";
    internet.checked = wanted.scope !== "lan";
    if (api) api.checked = wanted.level === "api";
    fit(wanted.appAccount, wanted.level);
    go.textContent = id ? "Save changes" : "Give access";
    const where = target.parentElement.hidden ? ` to ${route().textContent}` : "";
    box.querySelector("h2").textContent = id ? `Change access for ${person()}${where}`
      : visitor.value ? `Give ${person()} access`
      : target.value ? `Give access to ${route().textContent}` : "Give access";
    ask();
    box.showModal();
  });
  editor.addEventListener("input", event => {
    if (event.target === target || event.target === visitor) {
      if (api) api.checked = false;
      fit();
    }
    if (event.target !== username) return ask();
    asked?.abort();
    go.disabled = true;
    into.replaceChildren();
    clearTimeout(timer);
    timer = setTimeout(ask, 250);
  });
  editor.addEventListener("submit", event => {
    event.preventDefault();
    if (go.disabled) return;
    save(id ? "PUT" : "POST", id ? `/api/grants/${id}` : "/api/grants", grant(), into, go);
  });
  box.addEventListener("close", () => {
    clearTimeout(timer);
    asked?.abort();
    accountsAsked?.abort();
    accountsCache = {};
    leave();
  });
}
