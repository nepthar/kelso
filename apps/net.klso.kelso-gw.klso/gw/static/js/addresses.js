// Keep the address as selectable text. CSS draws the shorter label.
window.shortenAddress = function (cell) {
  const address = cell.textContent;
  if (!/^[a-f0-9:]+$/i.test(address) || !address.includes(":")) return;
  const [left, right] = address.split("::");
  const groups = left ? left.split(":") : [];
  if (right !== undefined) {
    const tail = right ? right.split(":") : [];
    while (groups.length + tail.length < 8) groups.push("0");
    groups.push(...tail);
  }
  if (groups.length !== 8) return;
  const short = groups.slice(0, 4).join(":") + ":…:" + groups[7];
  if (short.length >= address.length) return;
  const full = document.createElement("span");
  full.textContent = address;
  cell.replaceChildren(full);
  cell.title = address;
  cell.dataset.short = short;
};
document.querySelectorAll("[data-address]").forEach(window.shortenAddress);
