// Says what a change would do before it is saved. The server works it out and
// answers {previews, nothing} or {error}: a form's own path + "/preview" for a
// switch, /api/grants/test for a grant. Grants are saved through /api/grants.
function el(tag, cls, ...kids) {
  const made = document.createElement(tag);
  if (cls) made.className = cls;
  made.append(...kids);
  return made;
}
const status = (text, tone) => el("span", `status ${tone}`.trim(), el("span", "mark"), text);
const reached = r => [r.text, ...(r.why ? [" ", el("span", "muted", `(${r.why})`)] : [])];
const counted = (list, what) => `${list.length} ${what}${list.length === 1 ? "" : "s"}: ${list.join(", ")}`;

function section(s) {
  const head = el("h3", "", s.network);
  if (s.waits.length) head.append(" ", el("span", "muted", `once ${s.waits.join(" and ")}`));
  const shifts = s.shifts.map(shift => el("li", "",
    status(`${shift.what}: ${shift.names.join(", ")}`, s.exposes && shift.names.includes("Anyone") ? "warning" : shift.tone),
    " ",
    el("span", "sub", ...(shift.what === "Unchanged" ? [] : [...reached(shift.before), " → "]), ...reached(shift.after))));
  const made = el("section", "change", head, el("ul", "", ...shifts));
  if (s.exposes === "pass") {
    made.append(el("p", "", el("b", "", "Every page opens to the whole internet."),
      " Only the app's own sign-in, if it has one, protects what is behind it."));
  } else if (s.exposes) {
    made.append(el("p", "", "Open to the whole internet, for app clients:"));
    if (s.paths.open.length) made.append(el("p", "", counted(s.paths.open, "public endpoint")));
    if (s.paths.login.length) made.append(el("p", "", counted(s.paths.login, "sign-in endpoint")));
    if (s.paths.check) made.append(el("p", "", `Accepts the app's own tokens via ${s.paths.check}`));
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
    show(into, answer);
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
    answer = await response.json();
    if (response.ok && !answer.problem) { location.reload(); return; }
    stale = response.ok;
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
    const id = event.target.closest("[data-grant-remove]")?.dataset.grantRemove;
    if (!id) return;
    confirm("Remove this grant", "Remove", `/api/grants/test?op=delete&id=${id}`, {},
      () => save("DELETE", `/api/grants/${id}`, null, into, go));
  });
  dialog.addEventListener("close", () => { asked.abort(); leave(); });
  go.addEventListener("click", () => { go.disabled = true; confirmed(); });
}

const editor = document.querySelector("#grant-dialog form");
if (editor) {
  const box = editor.closest("dialog"), into = editor.querySelector(".preview");
  const go = editor.querySelector("button.default"), note = document.getElementById("grant-note");
  const { visitor, target, scope, level, app_account: name } = editor.elements;
  const as = document.getElementById("grant-as"), names = document.getElementById("grant-accounts");
  // The id of the grant being edited. Empty for a new one.
  let id, asked, timer;

  function grant() {
    const at = target.value.indexOf("/");
    return {
      app: target.value.slice(0, at), host: target.value.slice(at + 1),
      scope: scope.value, level: level.value, app_account: name.value.trim(),
      ...(visitor.value === "anyone" ? {} : { account: Number(visitor.value) }),
    };
  }
  function ask() {
    clearTimeout(timer);
    asked?.abort();
    go.disabled = true;
    if (level.value === "user" && !name.value.trim()) {
      into.textContent = "Enter the app account to sign them in as.";
      return;
    }
    asked = new AbortController();
    const query = new URLSearchParams({ op: id ? "update" : "create", ...(id && { id }), ...grant() });
    preview(`/api/grants/test?${query}`, {}, into, go, asked.signal);
  }
  function fit() {
    const anyone = visitor.value === "anyone", route = target.selectedOptions[0];
    const accounts = route?.dataset.accounts, api = route && "api" in route.dataset;
    const allowed = { pass: true, user: !anyone && accounts !== undefined, api: anyone && api };
    for (const option of level.options) option.hidden = option.disabled = !allowed[option.value];
    if (!allowed[level.value]) level.value = "pass";
    note.textContent = anyone
      ? (api ? "" : "This app declares nothing for its own clients, so App only is not offered.")
      : (allowed.user ? "" : "This app cannot be told who is visiting, so it asks them itself.");
    as.hidden = name.disabled = level.value !== "user";
    names.replaceChildren(...(accounts ?? "").split(",").filter(Boolean).map(n => new Option(n)));
  }
  document.addEventListener("click", event => {
    const button = event.target.closest("[data-grant]");
    if (!button) return;
    const wanted = button.dataset;
    id = wanted.id;
    if (wanted.target) target.value = wanted.target;
    scope.value = wanted.scope;
    level.value = wanted.level;
    name.value = wanted.appAccount;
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
  editor.addEventListener("submit", event => {
    event.preventDefault();
    if (go.disabled) return;
    save(id ? "PUT" : "POST", id ? `/api/grants/${id}` : "/api/grants", grant(), into, go);
  });
  box.addEventListener("close", () => { clearTimeout(timer); asked?.abort(); leave(); });
}
