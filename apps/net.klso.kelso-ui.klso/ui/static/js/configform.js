document.querySelectorAll(".cfg-form").forEach((form) => {
  // A redirect with no fragment keeps the request's. Not `form.action`: the
  // hidden input named "action" shadows it.
  form.addEventListener("submit", () => {
    const tab = form.querySelector('a[aria-selected="true"]');
    const action = (form.getAttribute("action") || "").split("#")[0];
    if (tab) form.setAttribute("action", action + tab.getAttribute("href"));
  });
  // js/routepick.js sets a route's hidden input from its `data-ui` controls.
  const controls = form.querySelectorAll(
    "input:not([type=hidden]):not([data-ui]), input[data-route-value], select:not([data-ui])"
  );
  const save = form.querySelector(".cfg-save");
  if (!controls.length || !save || save.closest(".form-buttons")) return;
  function state(c) { return c.type === "checkbox" ? String(c.checked) : c.value; }
  const initial = [...controls].map(state);
  function dirty() {
    const on = [...controls].some((c, i) => state(c) !== initial[i]);
    form.classList.toggle("is-dirty", on);
    save.disabled = !on;
  }
  controls.forEach((c) => {
    c.addEventListener("input", dirty);
    c.addEventListener("change", dirty);
  });
  const cancel = form.querySelector(".cfg-cancel");
  if (cancel) {
    cancel.addEventListener("click", () => {
      controls.forEach((c, i) => {
        if (c.type === "checkbox") c.checked = initial[i] === "true";
        else c.value = initial[i];
        // routepick.js redraws a route's controls from its hidden list on change.
        c.dispatchEvent(new Event("change", { bubbles: true }));
      });
    });
  }
});
