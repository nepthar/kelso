// Jobs. Any `.job-open` button -- see `job_button` in macros.html -- describes
// a job in its data attributes, and opens it in the #job-dialog dialog
// (modals.html), modal over the page it is on. There, OK posts the job and
// tails its activity log until it ends. Closing the dialog after a run takes
// the page where the button's `data-done` says: by default, itself again,
// since its status and last action have moved.
//
// A button with `data-log` names a finished run instead, and the dialog shows
// that run's output, followed for as long as it is still running.
//
// A run's state sits on one line above its output -- running, finished,
// failed -- and the output is folded under "Output": closed while a job runs,
// opened when it fails or when the button only asked to see a log.
(function () {
  var dialog = document.getElementById("job-dialog");
  if (!dialog) return;
  var titleEl = document.getElementById("job-title");
  var descEl = document.getElementById("job-desc");
  var warnEl = document.getElementById("job-warn");
  var fieldsEl = document.getElementById("job-fields");
  var choicesEl = document.getElementById("job-choices");
  var outEl = document.getElementById("job-out");
  var go = document.getElementById("job-go");
  var close = document.getElementById("job-close");
  var progress = document.getElementById("job-progress");
  var stateEl = document.getElementById("job-state");
  var statusEl = document.getElementById("job-status");
  var wordEl = document.getElementById("job-word");
  var noteEl = document.getElementById("job-note");
  var timeEl = document.getElementById("job-time");
  var fold = document.getElementById("job-fold");
  var timer = null, waiting = null, clock = null, started = 0;
  var spec = null, ran = false;

  // How a run ended: its word, its color, and what it means for the operator.
  var ENDS = {
    ok: ["finished", "ok", ""],
    done: ["finished", "ok", ""],
    failed: ["failed", "danger", "See the output for why."],
    killed: ["killed", "danger", "It was stopped before it finished."],
    detached: ["detached", "", "kelso stopped watching it; it may still be running."]
  };

  function elapsed() {
    var s = Math.round((Date.now() - started) / 1000);
    return s < 60 ? s + "s" : Math.floor(s / 60) + "m " + (s % 60) + "s";
  }

  function setState(word, kind, note) {
    stateEl.hidden = false;
    stateEl.className = "job-state" + (kind ? " " + kind : "");
    statusEl.className = "status" + (kind ? " " + kind : "");
    wordEl.textContent = word;
    noteEl.textContent = note || "";
  }

  function running(word) {
    setState(word, "", "");
    progress.hidden = false;
    if (!clock) {
      started = Date.now();
      timeEl.textContent = "";
      clock = setInterval(function () { timeEl.textContent = elapsed(); }, 1000);
    }
  }

  // The run is over: say how, stop the clock, and make Close the way on.
  function finish(state, out) {
    stopPoll();
    var end = ENDS[state] || ENDS.failed;
    setState(end[0], end[1], end[2]);
    if (started) timeEl.textContent = Date.now() - started < 1000 ? "in under 1s" : "in " + elapsed();
    if (end[1]) outEl.classList.add(end[1] === "ok" ? "ok" : "bad");
    if (end[1] === "danger") fold.open = true;
    if (out !== undefined) showText(out);
    close.classList.add("default");
    close.focus();
  }

  function specOf(btn) {
    return {
      verb: btn.getAttribute("data-verb"),
      title: btn.getAttribute("data-title") || btn.getAttribute("data-verb"),
      desc: btn.getAttribute("data-desc") || "",
      warn: btn.getAttribute("data-warn") || "",
      args: JSON.parse(btn.getAttribute("data-args") || "{}"),
      fields: JSON.parse(btn.getAttribute("data-fields") || "[]"),
      choices: JSON.parse(btn.getAttribute("data-choices") || "[]"),
      done: btn.getAttribute("data-done") || location.pathname + location.search,
      autorun: !!btn.getAttribute("data-autorun"),
      log: btn.getAttribute("data-log")
    };
  }

  function stopPoll() {
    if (timer) { clearInterval(timer); timer = null; }
    if (waiting) { clearTimeout(waiting); waiting = null; }
    if (clock) { clearInterval(clock); clock = null; }
    progress.hidden = true;
  }

  function showText(text) {
    fold.hidden = false;
    outEl.textContent = text || "";
    outEl.scrollTop = outEl.scrollHeight;
  }

  function tail(log) {
    fetch("/activity/" + encodeURIComponent(log)).then(function (r) {
      return r.json().then(function (run) {
        if (!dialog.open) return;
        if (!r.ok) { finish("failed", run.error); return; }
        showText(run.text);
        if (run.state === "running") return;
        finish(run.state);
      });
    }).catch(function () {});
  }

  function follow(log) {
    running("running");
    timer = setInterval(function () { tail(log); }, 1000);
    tail(log);
  }

  // A queued job has no log until kelsod starts it.
  function awaitLog(id) {
    fetch("/jobs/" + encodeURIComponent(id)).then(function (r) {
      return r.json();
    }).then(function (job) {
      if (job.log) {
        follow(job.log);
      } else if (job.state === "failed" || job.state === "done") {
        finish(job.state, job.error || "");
      } else {
        waiting = setTimeout(function () { awaitLog(id); }, 500);
      }
    }).catch(function () { waiting = setTimeout(function () { awaitLog(id); }, 2000); });
  }

  function chosen() {
    if (!spec.choices.length) return { verb: spec.verb, args: spec.args };
    var picked = choicesEl.querySelector("input[name=job-choice]:checked");
    return spec.choices[picked ? Number(picked.value) : 0];
  }

  // Nothing left to cancel.
  function settle() {
    go.hidden = true;
    close.textContent = "Close";
  }

  function submit() {
    var pick = chosen();
    var args = {};
    Object.keys(pick.args || {}).forEach(function (k) { args[k] = pick.args[k]; });
    fieldsEl.querySelectorAll("input").forEach(function (input) {
      if (input.value.trim()) args[input.name] = input.value;
    });
    ran = true;
    fieldsEl.querySelectorAll("input").forEach(function (i) { i.disabled = true; });
    choicesEl.querySelectorAll("input").forEach(function (i) { i.disabled = true; });
    settle();
    showText("");
    running("queued");
    fetch("/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ verb: pick.verb, args: args })
    }).then(function (r) {
      return r.json().then(function (body) { return { ok: r.ok, body: body }; });
    }).then(function (res) {
      if (!res.ok) { finish("failed", res.body.error || "failed"); return; }
      awaitLog(res.body.id);
    }).catch(function (err) { finish("failed", String(err)); });
  }

  function show(s) {
    spec = s;
    ran = false;
    titleEl.textContent = s.title;
    descEl.textContent = s.desc;
    descEl.hidden = !s.desc;
    warnEl.textContent = s.warn || "";
    warnEl.hidden = !s.warn;
    fieldsEl.textContent = "";
    choicesEl.textContent = "";
    stopPoll();
    started = 0;
    stateEl.hidden = true;
    timeEl.textContent = "";
    fold.hidden = true;
    fold.open = !!s.log;
    outEl.textContent = "";
    outEl.classList.remove("ok", "bad");
    go.hidden = false;
    close.textContent = "Cancel";
    close.classList.remove("default");
    s.fields.forEach(function (f) {
      var input = document.createElement("input");
      input.name = f.name;
      input.placeholder = f.placeholder || f.name;
      input.className = "grow";
      input.autocomplete = "off";
      fieldsEl.appendChild(input);
    });
    fieldsEl.hidden = !s.fields.length;
    s.choices.forEach(function (c, i) {
      var label = document.createElement("label");
      label.className = "job-choice";
      var radio = document.createElement("input");
      radio.type = "radio";
      radio.name = "job-choice";
      radio.value = String(i);
      radio.disabled = !!c.disabled;
      var text = document.createElement("span");
      var strong = document.createElement("b");
      strong.textContent = c.label;
      var note = document.createElement("span");
      note.className = "sub";
      note.textContent = c.desc || "";
      text.appendChild(strong);
      text.appendChild(note);
      label.appendChild(radio);
      label.appendChild(text);
      choicesEl.appendChild(label);
    });
    var first = choicesEl.querySelector("input:not(:disabled)");
    if (first) first.checked = true;
    choicesEl.hidden = !s.choices.length;
    go.disabled = s.choices.length > 0 && !first;
    dialog.showModal();
    if (s.log) {
      settle();
      follow(s.log);
    } else if (s.autorun) {
      submit();
    } else if (s.fields.length) {
      fieldsEl.querySelector("input").focus();
    } else {
      go.focus();
    }
  }

  document.querySelectorAll(".job-open").forEach(function (btn) {
    btn.addEventListener("click", function () { show(specOf(btn)); });
  });
  go.addEventListener("click", submit);
  close.addEventListener("click", function () { dialog.close(); });
  // Also what Escape does.
  dialog.addEventListener("close", function () {
    stopPoll();
    if (ran) location.assign(spec.done);
  });
})();
