// The rule being written on Rules. The gateway answers with the latest requests
// from the internet and which of them the fields would block; this only draws
// that. Every string in a row came from a visitor: it goes in as textContent.
const form = document.getElementById("rule-form");
if (form) {
  const go = document.getElementById("rule-go"), says = document.getElementById("rule-says");
  const body = document.getElementById("rule-traffic").tBodies[0];
  const none = document.getElementById("rule-traffic-empty");
  const CONDITIONS = ["addresses", "hosts", "path", "methods", "user_agent"];
  const { cell, requestCells, pickable } = window;
  let timer, asked = 0, drawn = "";

  function plural(n, one, many = one + "s") {
    return `${n} ${n === 1 ? one : many}`;
  }
  function draw(found) {
    const rows = found.rows.map(r => {
      const tr = document.createElement("tr"), met = new Set(r.met), c = requestCells(r);
      // The part of the request each filled condition caught.
      c.address.classList.toggle("met", met.has("addresses"));
      c.host.classList.toggle("met", met.has("hosts"));
      c.request.classList.toggle("met", met.has("path") || met.has("methods"));
      tr.title = r.user_agent;
      const mine = cell(r.match ? "yes" : "", "yes");
      if (met.has("user_agent")) mine.title = "Its user agent matches: " + r.user_agent;
      tr.classList.toggle("would", r.match);
      pickable(tr, r);
      tr.append(c.time, c.address, c.host, c.request, c.status, cell(r.rule, "mono"), mine);
      return tr;
    });
    body.replaceChildren(...rows);
    none.hidden = rows.length > 0;
    body.closest(".scroll").hidden = !rows.length;
  }
  function say(found) {
    says.className = found.error ? "bad" : "muted";
    if (found.error) says.textContent = found.error;
    else if (!found.ready) says.textContent = `Fill in a condition to see what it would block. Showing the last ${plural(found.examined, "request")} from the internet.`;
    else {
      const also = found.rows.filter(r => r.match && r.rule).length;
      says.textContent = `Would block ${found.matched} of the last ${plural(found.examined, "request")} from the internet, from ` +
        `${plural(found.addresses, "address", "addresses")}. ${found.answered} of them were answered` +
        (also ? `; ${also} a rule already blocks.` : ".") + (found.hint ? " " + found.hint : "");
    }
  }

  async function test(signal) {
    const mine = ++asked;
    let found, response;
    try {
      response = await fetch(form.dataset.test, { method: "POST", body: new FormData(form), signal });
      if (response.redirected || response.status === 401) { location.reload(); return; }
      found = await response.json();
    } catch {
      if (signal?.aborted) return;
      found = { error: "The gateway did not answer. Retrying…" };
    }
    if (mine !== asked) return;
    if (!found.rows) {
      says.className = "bad";
      says.textContent = found.error || response?.statusText || "The gateway did not answer.";
      go.disabled = true;
      return;
    }
    const text = JSON.stringify(found.rows);
    if (text !== drawn) { drawn = text; draw(found); }
    say(found);
    summary = found.summary || "";
    go.disabled = !found.ready;
  }
  function soon() {
    go.disabled = true;
    clearTimeout(timer);
    timer = setTimeout(() => { timer = null; test(); }, 200);
  }
  window.pickRows(body, r => like(r));
  form.addEventListener("input", soon);
  form.addEventListener("change", soon);
  // The list is live: new requests show up marked the same way.
  // Not while a change waits to be sent: its answer would be of half a word.
  window.poll(signal => document.hidden || timer ? undefined : test(signal), 2000);

  function mode(id) {
    const keep = form.elements.lasts.querySelector('[value="keep"]');
    keep.hidden = keep.disabled = !id;
    const row = id ? document.getElementById(id) : null, expires = row?.dataset.expires;
    keep.textContent = row && !expires ? "Keep current expiration (never expires)" : "Keep current expiration";
    document.getElementById("rule-expires").textContent = expires ? "Expires " + expires : "";
    form.action = id ? "/admin/rules/" + encodeURIComponent(id) + "/edit" : "/admin/rules";
    document.querySelector("#new-rule h2").textContent = id ? "Change rule " + id : "New rule";
    go.textContent = id ? "Save changes" : "Save & Block";
    for (const old of document.querySelectorAll("#active-rules tr.editing")) old.classList.remove("editing");
    row?.classList.add("editing");
  }
  function fill(id, when, note) {
    mode(id);
    for (const key of CONDITIONS) {
      const value = when[key];
      form.elements[key].value = Array.isArray(value) ? value.join(", ") : value || "";
    }
    form.elements.path_is.value = when.path_is || "exact";
    form.elements.lasts.value = id ? "keep" : "1h";
    form.elements.note.value = note;
    test();
  }
  // A request, here or on Live: a rule on its address and path to start from.
  function like(r) {
    // The frontend records every /.kelso/ path as that.
    fill("", { addresses: r.block, path: r.path, path_is: r.path === "/.kelso/" ? "prefix" : "exact" }, "");
    form.scrollIntoView({ block: "nearest" });
  }
  // Saving asks for the note, with one written already.
  const ask = document.getElementById("note-dialog"), text = document.getElementById("note-text");
  let summary = "";
  form.addEventListener("submit", event => {
    event.preventDefault();
    const now = new Date();
    text.value = form.elements.note.value ||
      `Block rule set up on ${now.toLocaleDateString()} ${now.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
    document.getElementById("note-says").textContent = summary ? summary + "." : "";
    document.getElementById("note-go").textContent = go.textContent;
    ask.returnValue = "";
    ask.showModal();
    text.select();
  });
  ask.addEventListener("close", () => {
    if (ask.returnValue !== "go") return;
    form.elements.note.value = text.value.trim();
    form.submit();
  });
  document.getElementById("rule-clear").addEventListener("click", () => fill("", {}, ""));
  for (const row of document.querySelectorAll("#active-rules tr[data-when]")) {
    row.addEventListener("click", event => {
      if (event.target.closest(".act") || !window.getSelection().isCollapsed) return;
      fill(row.id, JSON.parse(row.dataset.when), row.dataset.note);
      document.getElementById("new-rule").scrollIntoView({ block: "start" });
    });
  }
  mode(form.dataset.edit);
  if (form.dataset.edit && !form.elements.lasts.querySelector("[selected]")) form.elements.lasts.value = "keep";
  const from = sessionStorage.getItem("rule-like");
  if (from) {
    sessionStorage.removeItem("rule-like");
    like(JSON.parse(from));
  }
}
