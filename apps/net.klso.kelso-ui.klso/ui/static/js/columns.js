const MIN = 32;
document.querySelectorAll("table").forEach((table) => {
  const heads = table.querySelectorAll(":scope > thead > tr > th");
  if (heads.length < 2) return;
  heads.forEach((th) => {
    const grip = document.createElement("span");
    grip.className = "col-grip";
    th.appendChild(grip);
    grip.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      if (!table.classList.contains("sized")) {
        const widths = [...heads].map((h) => h.offsetWidth);
        heads.forEach((h, i) => { h.style.width = widths[i] + "px"; });
        table.style.width = table.offsetWidth + "px";
        table.classList.add("sized");
      }
      const x = event.clientX, width = th.offsetWidth, total = table.offsetWidth;
      grip.setPointerCapture(event.pointerId);
      function move(e) {
        const by = Math.max(MIN - width, e.clientX - x);
        th.style.width = width + by + "px";
        table.style.width = total + by + "px";
      }
      function up() {
        grip.removeEventListener("pointermove", move);
        grip.removeEventListener("pointerup", up);
      }
      grip.addEventListener("pointermove", move);
      grip.addEventListener("pointerup", up);
    });
  });
});
