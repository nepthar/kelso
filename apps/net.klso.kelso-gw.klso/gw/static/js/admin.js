for (const button of document.querySelectorAll("[data-open]")) {
  button.addEventListener("click", () => document.getElementById(button.dataset.open).showModal());
}
for (const button of document.querySelectorAll("dialog [data-close]")) {
  button.addEventListener("click", () => button.closest("dialog").close());
}

// A destructive form asks first, in the page's own dialog.
// Only the submit that "Yes, continue" makes gets through; closing the dialog
// any other way, Esc included, leaves the next click asking again.
const ask = document.getElementById("ask-dialog");
let asked = null, confirmed = null;
for (const form of document.querySelectorAll("form[data-confirm]")) {
  form.addEventListener("submit", (e) => {
    if (confirmed === form) { confirmed = null; return; }
    e.preventDefault();
    asked = form;
    document.getElementById("ask-text").textContent = form.dataset.confirm;
    ask.showModal();
  });
}
document.getElementById("ask-close")?.addEventListener("click", () => ask.close());
document.getElementById("ask-go")?.addEventListener("click", () => {
  confirmed = asked;
  ask.close();
  confirmed.requestSubmit();
});

// How long someone guessing at the rate limit takes to hit one of the app's passcodes.
const UNITS = [["years", 525600], ["days", 1440], ["hours", 60], ["minutes", 1]];
const SIZES = [[1e12, "trillions"], [1e9, "billions"], [1e6, "millions"], [1e3, "thousands"], [100, "hundreds"], [10, "tens"]];

function guessTime(minutes) {
  if (!Number.isFinite(minutes)) return ["more than trillions", "years"];
  const [unit, size] = UNITS.find(([, size]) => minutes >= size) || ["minutes", 1];
  const n = minutes / size;
  if (n < 1) return ["less than one", "minute"];
  const found = SIZES.find(([at]) => n >= at);
  return [found ? found[1] : String(Math.round(n)), n < 2 && !found ? unit.slice(0, -1) : unit];
}

function showStrength(form, count) {
  const value = form.querySelector("input[name=passcode]").value, box = form.querySelector(".strength");
  const cell = (k) => box.querySelector(`[data-k=${k}]`);
  cell("count").textContent = count;
  if (!value) {
    for (const k of ["chars", "size", "unit"]) cell(k).textContent = "-";
    return;
  }
  const digits = /^[0-9]+$/.test(value);
  const minutes = Math.pow(digits ? 10 : 95, value.length) / count / Number(form.dataset.rate);
  const [size, unit] = guessTime(minutes);
  cell("chars").textContent = value.length + (digits ? " digits" : "");
  cell("size").textContent = size;
  cell("unit").textContent = unit;
}

// A form that makes an account mapping, a passcode's or a grant's, offers the
// accounts of the app it has chosen.
for (const form of document.querySelectorAll("form[data-mapping]")) {
  const app = form.querySelector("select[name=app]"), account = form.querySelector("input[name=account]");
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

const addForm = document.querySelector("#add-dialog form");
if (addForm) {
  const app = addForm.querySelector("select[name=app]");
  const strength = () => showStrength(addForm, Number(app.selectedOptions[0].dataset.count));
  app.addEventListener("change", strength);
  addForm.querySelector("input[name=passcode]").addEventListener("input", strength);
  strength();
}

const change = document.getElementById("change-dialog");
if (change) {
  const form = change.querySelector("form"), input = form.querySelector("input[name=passcode]");
  let count = 1;
  input.addEventListener("input", () => showStrength(form, count));
  for (const button of document.querySelectorAll("[data-change]")) {
    button.addEventListener("click", () => {
      form.action = `/admin/passcodes/${button.dataset.change}/change`;
      change.querySelector(".change-name").textContent = button.dataset.name;
      count = Number(button.dataset.count);
      input.value = "";
      showStrength(form, count);
      change.showModal();
    });
  }
}

// A table row with data-href opens that page, unless the click was on a control.
for (const row of document.querySelectorAll("tr[data-href]")) {
  row.addEventListener("click", (e) => {
    if (!e.target.closest("a, button, form")) location.href = row.dataset.href;
  });
}

for (const dialog of document.querySelectorAll("dialog[data-open-now]")) dialog.showModal();

// Status: pointing at a History graph draws a line through all of them, and
// says when that was and what each read then (graphs.js).
const graphs = document.querySelector(".graphs");
if (graphs) {
  const DAY = 86400e3, drawn = Date.now();
  function whens(text) {
    for (const el of graphs.querySelectorAll(".graph-when")) el.textContent = text;
  }
  function leave() {
    graphs.classList.remove("pointing");
    whens("");
  }
  function point(e) {
    const plot = e.target.closest(".track-plot");
    if (!plot) return leave();
    const box = plot.getBoundingClientRect();
    const at = Math.min(Math.max((e.clientX - box.left) / box.width, 0), 1);
    graphs.style.setProperty("--at", at);
    graphs.classList.add("pointing");
    graphValues(graphs, at);
    whens(new Date(drawn - (1 - at) * DAY).toLocaleTimeString([], { weekday: "short", hour: "2-digit", minute: "2-digit" }));
  }
  graphs.addEventListener("pointermove", point);
  graphs.addEventListener("pointerdown", point);
  graphs.addEventListener("pointerleave", leave);
}

// Status: the request log asks for what is new every two seconds while the page shows.
const requests = document.getElementById("requests");
if (requests) {
  const body = requests.tBodies[0], empty = document.getElementById("requests-empty");
  const KEEP = 50;
  let after = null;
  function cell(text, cls) {
    const td = document.createElement("td");
    td.textContent = text;
    if (cls) td.className = cls;
    return td;
  }
  async function more() {
    if (document.hidden) return;
    const response = await fetch(requests.dataset.from + (after === null ? "" : `?after=${after}`));
    if (response.status === 401) { location.reload(); return; }
    if (!response.ok) return;
    const { rows, next } = await response.json();
    after = next;
    for (const r of rows) {
      const tr = document.createElement("tr");
      const status = cell(r.status, "mono");
      if (r.status >= 400) status.classList.add(r.status >= 500 ? "bad" : "muted");
      tr.append(
        cell(r.time ? new Date(r.time).toLocaleTimeString() : "", "mono muted"), cell(r.address, "mono"),
        cell(r.host, "name"), cell(`${r.method} ${r.path}`, "mono path"), status, cell(`${r.ms} ms`, "mono muted"),
      );
      body.prepend(tr);
    }
    while (body.rows.length > KEEP) body.deleteRow(-1);
    requests.hidden = !body.rows.length;
    empty.hidden = !requests.hidden;
  }
  // The next asks only once this one has answered, so none overlap.
  async function poll() {
    await more().catch(() => {});
    setTimeout(poll, 2000);
  }
  poll();
}
