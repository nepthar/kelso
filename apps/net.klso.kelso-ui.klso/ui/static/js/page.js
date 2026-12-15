const root = document.documentElement;
window.kelso = {
  setTheme(href) {
    const link = document.getElementById("kelso-theme");
    if (link.getAttribute("href") !== href) link.setAttribute("href", href);
  }
};

// Drawn to a pixel: computed style reports color-mix() as color(srgb ...),
// which xterm does not read.
let pixel = null;
function color(name) {
  const probe = document.createElement("span");
  probe.style.color = getComputedStyle(root).getPropertyValue(name).trim();
  document.body.appendChild(probe);
  const computed = getComputedStyle(probe).color;
  probe.remove();
  pixel = pixel || document.createElement("canvas").getContext("2d", { willReadFrequently: true });
  pixel.clearRect(0, 0, 1, 1);
  pixel.fillStyle = computed;
  pixel.fillRect(0, 0, 1, 1);
  const d = pixel.getImageData(0, 0, 1, 1).data;
  return "rgba(" + d[0] + "," + d[1] + "," + d[2] + "," + +(d[3] / 255).toFixed(3) + ")";
}
window.kelso.color = color;

function openFolded() {
  const target = location.hash && document.getElementById(location.hash.slice(1));
  if (target && target.tagName === "DETAILS") target.open = true;
}
openFolded();
window.addEventListener("hashchange", openFolded);

function relTime(then, now) {
  const future = then > now;
  const secs = Math.round(Math.abs(now - then) / 1000);
  if (secs < 45) return future ? "in a moment" : "just now";
  let span;
  const mins = Math.round(secs / 60);
  const hours = Math.round(mins / 60);
  const days = Math.round(hours / 24);
  if (mins < 60) span = mins + "m";
  else if (hours < 24) span = hours + "h";
  else if (days < 30) span = days + "d";
  else return then.toLocaleDateString(undefined,
    { year: "numeric", month: "short", day: "numeric" });
  return future ? "in " + span : span + " ago";
}
document.querySelectorAll("time[datetime]").forEach((el) => {
  const then = new Date(el.getAttribute("datetime"));
  if (isNaN(then.getTime())) return;
  el.textContent = relTime(then, new Date());
  el.title = then.toLocaleString();
});

const cursor = document.querySelector(".now-cursor");
if (cursor) cursor.scrollIntoView({ block: "center" });
