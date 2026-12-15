const UNITS = [["years", 525600], ["days", 1440], ["hours", 60], ["minutes", 1]];
const SIZES = [[1e12, "trillions"], [1e9, "billions"], [1e6, "millions"], [1e3, "thousands"], [100, "hundreds"], [10, "tens"]];

function guessTime(minutes) {
  if (!Number.isFinite(minutes)) return ["more than trillions", "years"];
  const [unit, size] = UNITS.find(([, size]) => minutes >= size) || ["minutes", 1];
  const n = minutes / size;
  if (n < 1) return ["less than one", "minute"];
  const found = SIZES.find(([at]) => n >= at);
  return [found ? found[1] : String(Math.round(n)), n < 2 && !found ? unit.slice(0, -1) : unit];
}

function showStrength(form, count) {
  const value = form.querySelector("input[name=passcode]").value, box = form.querySelector(".strength");
  const cell = (k) => box.querySelector(`[data-k=${k}]`);
  cell("count").textContent = count;
  if (!value) {
    for (const k of ["chars", "size", "unit"]) cell(k).textContent = "-";
    return;
  }
  const digits = /^[0-9]+$/.test(value);
  const minutes = Math.pow(digits ? 10 : 95, value.length) / count / Number(form.dataset.rate);
  const [size, unit] = guessTime(minutes);
  cell("chars").textContent = value.length + (digits ? " digits" : "");
  cell("size").textContent = size;
  cell("unit").textContent = unit;
}

const addForm = document.querySelector("#add-dialog form");
if (addForm) {
  const app = addForm.querySelector("select[name=app]");
  const strength = () => showStrength(addForm, Number(app.selectedOptions[0].dataset.count));
  app.addEventListener("change", strength);
  addForm.querySelector("input[name=passcode]").addEventListener("input", strength);
  strength();
}

const change = document.getElementById("change-dialog");
if (change) {
  const form = change.querySelector("form"), input = form.querySelector("input[name=passcode]");
  let count = 1;
  input.addEventListener("input", () => showStrength(form, count));
  for (const button of document.querySelectorAll("[data-change]")) {
    button.addEventListener("click", () => {
      form.action = `/admin/passcodes/${button.dataset.change}/change`;
      change.querySelector(".change-name").textContent = button.dataset.name;
      count = Number(button.dataset.count);
      input.value = "";
      showStrength(form, count);
      change.showModal();
    });
  }
}
