const response = await fetch("/.kelso/handoff.json", { cache: "no-store" });
if (response.ok) {
  const data = await response.json();
  localStorage.clear();
  sessionStorage.clear();
  for (const [key, value] of Object.entries(data.storage)) localStorage.setItem(key, value);
  location.replace(data.landing);
} else {
  location.replace("/");
}
