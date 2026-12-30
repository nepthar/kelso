// `.job-open` buttons (`job_button` in macros.html) open #job-dialog
// (modals.html). `data-done` says where closing goes after a run; `data-log`
// shows a finished run instead.
const dialog = document.getElementById("job-dialog");
if (dialog) {
  const titleEl = document.getElementById("job-title");
  const descEl = document.getElementById("job-desc");
  const diffEl = document.getElementById("job-diff");
  const warnEl = document.getElementById("job-warn");
  const fieldsEl = document.getElementById("job-fields");
  const choicesEl = document.getElementById("job-choices");
  const outEl = document.getElementById("job-out");
  const go = document.getElementById("job-go");
  const close = document.getElementById("job-close");
  const progress = document.getElementById("job-progress");
  const stateEl = document.getElementById("job-state");
  const statusEl = document.getElementById("job-status");
  const wordEl = document.getElementById("job-word");
  const noteEl = document.getElementById("job-note");
  const timeEl = document.getElementById("job-time");
  const fold = document.getElementById("job-fold");
  let stop = null, clock = null, started = 0;
  let spec = null, ran = false;

  const ENDS = {
    ok: ["finished", "ok", ""],
    done: ["finished", "ok", ""],
    failed: ["failed", "danger", "See the output for why."],
    killed: ["killed", "danger", "It was stopped before it finished."],
    detached: ["detached", "", "kelso stopped watching it; it may still be running."]
  };

  function elapsed() {
    const s = Math.round((Date.now() - started) / 1000);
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
      clock = setInterval(() => { timeEl.textContent = elapsed(); }, 1000);
    }
  }

  function finish(state, out) {
    stopPoll();
    const end = ENDS[state] || ENDS.failed;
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
      preview: btn.dataset.preview || "",
      verb: btn.getAttribute("data-verb"),
      title: btn.getAttribute("data-title") || btn.getAttribute("data-verb"),
      desc: btn.getAttribute("data-desc") || "",
      warn: btn.getAttribute("data-warn") || "",
      args: JSON.parse(btn.getAttribute("data-args") || "{}"),
      fields: JSON.parse(btn.getAttribute("data-fields") || "[]"),
      choices: JSON.parse(btn.getAttribute("data-choices") || "[]"),
      done: btn.getAttribute("data-done") || location.pathname + location.search,
      danger: btn.classList.contains("danger"),
      label: btn.dataset.action || btn.getAttribute("aria-label") || btn.textContent.trim(),
      autorun: !!btn.getAttribute("data-autorun"),
      log: btn.getAttribute("data-log")
    };
  }

  function stopPoll() {
    stop?.();
    stop = null;
    if (clock) { clearInterval(clock); clock = null; }
    progress.hidden = true;
  }

  function showText(text) {
    fold.hidden = false;
    outEl.textContent = text || "";
    outEl.scrollTop = outEl.scrollHeight;
  }

  function follow(log) {
    running("running");
    stop = window.poll(async (signal) => {
      try {
        const response = await fetch("/activity/" + encodeURIComponent(log), { signal });
        const run = await response.json();
        if (signal.aborted || !dialog.open) return;
        if (!response.ok) return finish("failed", run.error);
        noteEl.textContent = "";
        showText(run.text);
        if (run.state !== "running") finish(run.state);
      } catch {
        if (!signal.aborted) noteEl.textContent = "Unable to refresh output. Retrying…";
      }
    }, 1000);
  }

  // A queued job has no log until kelsod starts it.
  function awaitLog(id) {
    stop = window.poll(async (signal) => {
      try {
        const response = await fetch("/jobs/" + encodeURIComponent(id), { signal });
        const job = await response.json();
        if (signal.aborted || !dialog.open) return;
        if (!response.ok) return finish("failed", job.error);
        noteEl.textContent = "";
        if (job.log) {
          stop();
          follow(job.log);
        } else if (job.state === "failed" || job.state === "done") {
          finish(job.state, job.error || "");
        }
      } catch {
        if (!signal.aborted) noteEl.textContent = "Unable to refresh job. Retrying…";
      }
    }, 500);
  }

  function chosen() {
    if (!spec.choices.length) return { verb: spec.verb, args: spec.args };
    const picked = choicesEl.querySelector("input[name=job-choice]:checked");
    return spec.choices[picked ? Number(picked.value) : 0];
  }

  function settle() {
    go.hidden = true;
    close.textContent = "Close";
  }

  async function submit() {
    const current = spec;
    const pick = chosen();
    const args = {};
    Object.keys(pick.args || {}).forEach((k) => { args[k] = pick.args[k]; });
    fieldsEl.querySelectorAll("input").forEach((input) => {
      if (input.value.trim()) args[input.name] = input.value;
    });
    ran = true;
    fieldsEl.querySelectorAll("input").forEach((i) => { i.disabled = true; });
    choicesEl.querySelectorAll("input").forEach((i) => { i.disabled = true; });
    settle();
    showText("");
    running("queued");
    try {
      const response = await fetch("/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ verb: pick.verb, args })
      });
      const body = await response.json();
      if (spec !== current || !dialog.open) return;
      if (!response.ok) return finish("failed", body.error || "failed");
      awaitLog(body.id);
    } catch (error) {
      if (spec === current && dialog.open) finish("failed", String(error));
    }
  }

  function changeLine(row) {
    const path = row.path.map(k => /^[a-zA-Z0-9_-]+$/.test(k) ? k : JSON.stringify(k)).join(".");
    const before = JSON.stringify(row.before);
    const after = JSON.stringify(row.after);
    if (!("before" in row)) return `+ ${path} = ${after}`;
    if (!("after" in row)) return `- ${path} = ${before}`;
    return `~ ${path} = ${before} → ${after}`;
  }

  function restoreVersion(r) {
    if (!r.backup_loaded) return r.current_version ? `${r.current_version} → unloaded` : "unloaded";
    if (r.current_version && r.target_version) {
      return r.current_version !== r.target_version
        ? `${r.current_version} → ${r.target_version}`
        : `${r.target_version} (unchanged)`;
    }
    if (r.target_version) return `${r.target_version} (not currently loaded)`;
    return "unknown";
  }

  function volumeSummary(replaced, kept) {
    const base = replaced && replaced.length ? replaced.join(", ") : "none in backup";
    return kept && kept.length ? `${base} (kept: ${kept.join(", ")})` : base;
  }

  function formatRestorePreview(r) {
    const reason = r.reason ? `, ${r.reason}` : "";
    const rows = [
      ["Version", restoreVersion(r)],
      ["State", r.running_count ? `running (${r.running_count} container(s); stop first)` : "stopped"],
      ["Data", volumeSummary(r.data_volumes, r.kept_data_volumes)],
      ["Bulk", volumeSummary(r.bulk_volumes, r.kept_bulk_volumes)],
      ["Host folders", "unchanged (temp and logs untouched)"],
      ["Configuration", r.backup_has_config ? "replaced (including secrets)" : "missing in backup (cannot restore)"],
      ["Safety backup", r.safety_backup_note || ""]
    ];
    if (r.mutable_images && r.mutable_images.length) {
      rows.push(["Images", `unpinned (${r.mutable_images.join(", ")}); may differ from original build`]);
    }
    const lines = [
      `Restore ${r.app_id} from ${r.backup_id} (${r.taken_at}${reason})`,
      "",
      ...rows.map(([k, v]) => `${k.padEnd(15)} ${v}`),
      ""
    ];
    if (r.manifest_diff) {
      const changes = r.manifest_diff.changes.map(changeLine);
      if (changes.length) {
        lines.push("Manifest changes", ...changes.map(c => `  ${c}`));
      } else {
        lines.push("Manifest changes: none (comments, formatting and table order are ignored)");
      }
    } else if (r.manifest_diff_note) {
      lines.push(`Manifest changes: ${r.manifest_diff_note}`);
    }
    if (r.backup_error && r.backup_error !== r.manifest_diff_note) {
      lines.push(`Warning: ${r.backup_error}`);
    }
    return lines.join("\n");
  }

  async function previewRestore(s) {
    go.disabled = true;
    diffEl.hidden = false;
    diffEl.textContent = "Loading restore preview…";
    try {
      const url = "/backups/" + encodeURIComponent(s.args.app) + "/" + encodeURIComponent(s.args.backup) + "/preview.json";
      const response = await fetch(url);
      const result = await response.json();
      if (spec !== s || !dialog.open) return;
      if (!response.ok) throw new Error(result.error || response.statusText);
      diffEl.textContent = formatRestorePreview(result);
      const warnings = [];
      if (result.running_count) warnings.push(`Stop ${result.app_id} before restoring.`);
      if (result.safety_backup === "blocked") warnings.push(result.safety_backup_note);
      if (result.backup_error) warnings.push(result.backup_error);
      if (warnings.length) {
        warnEl.textContent = warnings.join(" ");
        warnEl.hidden = false;
      }
    } catch (error) {
      if (spec !== s || !dialog.open) return;
      diffEl.textContent = "Could not preview restore. " + error.message;
    }
    go.disabled = false;
  }

  async function preview(s) {
    if (s.preview === "restore") return previewRestore(s);
    const readOnly = !s.verb;
    if (readOnly) settle();
    go.disabled = true;
    diffEl.hidden = false;
    diffEl.textContent = "Comparing manifests…";
    try {
      const response = await fetch("/apps/" + encodeURIComponent(s.args.app) + "/diff.json");
      const result = await response.json();
      if (spec !== s || !dialog.open) return;
      if (!response.ok) throw new Error(result.error || response.statusText);
      const lines = result.changes.map(changeLine);
      if (lines.length && !readOnly) lines.unshift("Manifest changes");
      diffEl.textContent = lines.join("\n") || "No manifest properties changed. Comments, formatting and table order are ignored.";
      diffEl.hidden = !readOnly && !lines.length;
    } catch (error) {
      if (spec !== s || !dialog.open) return;
      diffEl.textContent = "Could not compare manifests. " + error.message;
    }
    go.disabled = readOnly;
  }

  function show(s) {
    spec = s;
    ran = false;
    titleEl.textContent = s.title;
    descEl.textContent = s.desc;
    descEl.hidden = !s.desc;
    diffEl.hidden = true;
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
    go.classList.toggle("default", !s.danger);
    go.classList.toggle("danger", s.danger);
    go.textContent = s.label || "Run";
    close.textContent = "Cancel";
    close.classList.remove("default");
    s.fields.forEach((f) => {
      const input = document.createElement("input");
      input.name = f.name;
      input.placeholder = f.placeholder || f.name;
      const label = document.createElement("label");
      label.className = "grow";
      label.textContent = f.label || f.name;
      input.autocomplete = "off";
      label.append(input);
      fieldsEl.append(label);
    });
    fieldsEl.hidden = !s.fields.length;
    s.choices.forEach((c, i) => {
      const label = document.createElement("label");
      label.className = "job-choice";
      const radio = document.createElement("input");
      radio.type = "radio";
      radio.name = "job-choice";
      radio.value = String(i);
      radio.disabled = !!c.disabled;
      const text = document.createElement("span");
      const strong = document.createElement("b");
      strong.textContent = c.label;
      const note = document.createElement("span");
      note.className = "sub";
      note.textContent = c.desc || "";
      text.appendChild(strong);
      text.appendChild(note);
      label.appendChild(radio);
      label.appendChild(text);
      choicesEl.appendChild(label);
    });
    const first = choicesEl.querySelector("input:not(:disabled)");
    if (first) first.checked = true;
    choicesEl.hidden = !s.choices.length;
    go.disabled = s.choices.length > 0 && !first;
    dialog.showModal();
    if (s.preview) {
      preview(s);
    } else if (s.log) {
      settle();
      follow(s.log);
    } else if (s.autorun) {
      submit();
    } else if (s.fields.length) {
      fieldsEl.querySelector("input").focus();
    } else {
      (s.danger ? close : go).focus();
    }
  }

  document.querySelectorAll(".job-open").forEach((btn) => {
    btn.addEventListener("click", () => { show(specOf(btn)); });
  });
  go.addEventListener("click", submit);
  close.addEventListener("click", () => { dialog.close(); });
  dialog.addEventListener("close", () => {
    stopPoll();
    if (ran) location.assign(spec.done);
  });
}
