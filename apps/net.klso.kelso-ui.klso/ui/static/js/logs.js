const out = document.getElementById("logs-out");
const stamp = document.getElementById("logs-stamp");
const toggle = document.getElementById("logs-auto");

async function refresh(signal) {
  if (document.hidden) return;
  try {
    const response = await fetch(out.dataset.src, { signal, headers: { Accept: "application/json" } });
    const body = await response.json();
    if (signal.aborted) return;
    if (!response.ok) {
      stamp.textContent = body.error || "unavailable";
      return;
    }
    const pinned = out.scrollHeight - out.scrollTop - out.clientHeight < 24;
    const keep = out.scrollTop;
    out.textContent = body.text || "";
    out.scrollTop = pinned ? out.scrollHeight : keep;
    stamp.textContent = "updated " + new Date().toLocaleTimeString();
  } catch {
    if (!signal.aborted) stamp.textContent = "kelsod unreachable";
  }
}

out.scrollTop = out.scrollHeight;
let stopLogs = window.poll(refresh, 2000, false);
toggle.addEventListener("click", () => {
  if (stopLogs) {
    stopLogs();
    stopLogs = null;
  } else {
    stopLogs = window.poll(refresh, 2000);
  }
  toggle.setAttribute("aria-pressed", String(!!stopLogs));
  stamp.textContent = stopLogs ? "live" : "paused";
});
