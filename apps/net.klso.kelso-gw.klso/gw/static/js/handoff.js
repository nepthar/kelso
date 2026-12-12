const data = JSON.parse(document.getElementById("handoff").textContent);
localStorage.clear();
sessionStorage.clear();
for (const [key, value] of Object.entries(data.storage)) localStorage.setItem(key, value);
location.replace(data.landing);
