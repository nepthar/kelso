// Puts an app session the gateway started into this origin's storage, then opens the app.
const data = JSON.parse(document.getElementById("handoff").textContent);
localStorage.clear();
sessionStorage.clear();
for (const [key, value] of Object.entries(data.storage)) localStorage.setItem(key, value);
location.replace(data.landing);
