// The block dialog: a condition's fields go with its checkbox, and Block works
// only once the preview has answered for what the form now says.
const dialog = document.getElementById("block-dialog");
if (dialog) {
  const form = dialog.querySelector("form"), go = document.getElementById("block-go");
  const shown = document.getElementById("block-preview");
  const boxes = [...form.querySelectorAll("input[data-use]")];
  // On Live, the preview looks at the same requests as the page.
  const kind = form.dataset.kind ? form.dataset.kind + " " : "";
  const more = document.getElementById("block-more");
  let timer, asked = 0;

  function fields(box) {
    return box.closest(".condition").querySelectorAll("input:not([type=checkbox]), select");
  }
  function line(text, cls) {
    const p = document.createElement("p");
    p.textContent = text;
    if (cls) p.className = cls;
    return p;
  }
  function plural(n, one, many = one + "s") {
    return `${n} ${n === 1 ? one : many}`;
  }
  function show(found) {
    const parts = [line(found.summary + ".")];
    if (found.hint) parts.push(line(found.hint, "sub"));
    const since = found.oldest ? ` since ${new Date(found.oldest).toLocaleTimeString()}` : "";
    parts.push(line(`It matches ${found.matched} of the last ${plural(found.examined, kind + "request")} from the internet${since}, ` +
      `from ${plural(found.addresses, "address", "addresses")}; ${found.answered} of them were answered.`));
    const hosts = Object.entries(found.hosts).map(([host, n]) => `${host} ${n}`).join(", ");
    if (hosts) parts.push(line(hosts, "sub"));
    if (found.sample.length) {
      const list = document.createElement("ul");
      list.className = "sample mono";
      for (const r of found.sample.slice(0, 5)) {
        const li = document.createElement("li");
        li.textContent = `${new Date(r.time).toLocaleTimeString()} ${r.client} ${r.method} ${r.host}${r.path} ${r.status}`;
        list.append(li);
      }
      parts.push(list);
    }
    shown.replaceChildren(...parts);
  }

  async function preview() {
    const mine = ++asked;
    go.disabled = true;
    const filled = (box) => box.checked && document.getElementById(box.dataset.use).value.trim();
    if (!boxes.some(filled)) {
      shown.replaceChildren(line("Give an address, or another condition, to see what it would have blocked.", "muted"));
      return;
    }
    shown.replaceChildren(line("Looking at recent requests…", "muted"));
    let found, response;
    try {
      response = await fetch(form.dataset.preview, { method: "POST", body: new FormData(form) });
      if (response.redirected) { location.reload(); return; }
      found = await response.json();
    } catch {
      found = { error: "The gateway did not answer. Try again." };
    }
    if (mine !== asked) return;
    if (!response?.ok || found.error) {
      shown.replaceChildren(line(found.error || response.statusText, "bad"));
      return;
    }
    show(found);
    go.disabled = false;
  }
  function soon() {
    asked++;
    go.disabled = true;
    clearTimeout(timer);
    timer = setTimeout(preview, 300);
  }

  for (const box of boxes) {
    box.addEventListener("change", () => {
      for (const field of fields(box)) field.disabled = !box.checked;
    });
  }
  form.addEventListener("input", soon);
  form.addEventListener("change", soon);
  dialog.addEventListener("close", () => { asked++; clearTimeout(timer); });
  function mode(id) {
    const keep = form.elements.lasts.querySelector('[value="keep"]');
    keep.hidden = keep.disabled = !id;
    const until = id && document.getElementById(id)?.dataset.until;
    keep.textContent = until ? "Keep current expiration (" + until + ")" : "Keep current expiration";
    form.action = id ? "/admin/rules/" + encodeURIComponent(id) + "/edit" : "/admin/rules";
    document.getElementById("block-title").textContent = id ? "Edit rule " + id : "Block requests";
    go.textContent = id ? "Save changes" : "Block";
  }
  function fill(id, when, note) {
    mode(id);
    dialog.querySelector(".notice")?.remove();
    for (const box of boxes) {
      const field = document.getElementById(box.dataset.use);
      const value = when[field.name];
      box.checked = Boolean(value);
      field.value = Array.isArray(value) ? value.join(", ") : value || "";
      for (const input of fields(box)) input.disabled = !box.checked;
    }
    form.elements.path_is.value = when.path_is || "exact";
    form.elements.lasts.value = id ? "keep" : "1h";
    form.elements.note.value = note;
    if (!id && !Object.keys(when).length) {
      const address = boxes.find((box) => box.dataset.use === "block-addresses");
      address.checked = true;
      for (const input of fields(address)) input.disabled = false;
    }
    unfold();
    preview();
  }
  function unfold() {
    more.open = boxes.some((box) => box.checked && more.contains(box));
  }
  for (const opener of document.querySelectorAll('[data-open="block-dialog"]')) {
    opener.addEventListener("click", () => {
      fill("", {}, "");
      setTimeout(() => document.getElementById("block-addresses").focus());
    });
  }
  for (const row of document.querySelectorAll("#active-rules tr[data-when]")) {
    row.addEventListener("click", event => {
      if (event.target.closest(".act") || !window.getSelection().isCollapsed) return;
      fill(row.id, JSON.parse(row.dataset.when), row.dataset.note);
      dialog.showModal();
    });
  }
  if (dialog.hasAttribute("data-open-now")) {
    mode(form.dataset.edit);
    unfold();
    if (form.dataset.edit && !form.elements.lasts.querySelector("[selected]")) form.elements.lasts.value = "keep";
    preview();
  }

  // A request on Live: its address and path ticked, the rest filled in but not.
  document.addEventListener("block-like", ({ detail: r }) => {
    const values = { addresses: r.block, path: r.path, hosts: r.host, methods: r.method, user_agent: r.user_agent };
    for (const box of boxes) {
      const key = box.dataset.use.replace("block-", "");
      box.checked = key === "addresses" || key === "path";
      for (const field of fields(box)) field.disabled = !box.checked;
      document.getElementById(box.dataset.use).value = values[key] || "";
    }
    // The frontend records every /.kelso/ path as that.
    form.elements.path_is.value = r.path === "/.kelso/" ? "prefix" : "exact";
    form.elements.lasts.value = "1h";
    form.elements.note.value = "";
    unfold();
    dialog.showModal();
    preview();
  });
}
