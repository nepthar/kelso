for (const list of document.querySelectorAll('[role="tablist"]')) {
  const tabs = [...list.querySelectorAll('[role="tab"]')];
  function choose(tab) {
    for (const item of tabs) {
      const selected = item === tab;
      item.setAttribute("aria-selected", String(selected));
      item.tabIndex = selected ? 0 : -1;
      document.getElementById(item.getAttribute("aria-controls")).hidden = !selected;
    }
  }
  function fromHash() {
    const tab = tabs.find((item) => item.hash === location.hash);
    if (!tab) return;
    const fold = tab.closest("details");
    if (fold) fold.open = true;
    choose(tab);
  }
  for (const [index, tab] of tabs.entries()) {
    tab.addEventListener("click", (event) => {
      event.preventDefault();
      history.replaceState(null, "", tab.hash);
      choose(tab);
    });
    tab.addEventListener("keydown", (event) => {
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      let next;
      switch (event.key) {
        case "ArrowLeft": next = tabs.at(index - 1); break;
        case "ArrowRight": next = tabs[(index + 1) % tabs.length]; break;
        case "Home": next = tabs[0]; break;
        case "End": next = tabs.at(-1); break;
        case " ": next = tab; break;
        default: return;
      }
      event.preventDefault();
      next.click();
      next.focus();
    });
  }
  fromHash();
  window.addEventListener("hashchange", fromHash);
}
