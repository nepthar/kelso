if (window.hljs) {
  document.querySelectorAll("pre.manifest code.language-markdown").forEach(highlightBundle);
}

function escapeText(text) {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function highlight(text, language) {
  if (!hljs.getLanguage(language)) return escapeText(text);
  return hljs.highlight(text, { language, ignoreIllegals: true }).value;
}

// hljs's markdown mode leaves a fenced block as one plain span.
function highlightBundle(el) {
  const out = [];
  let prose = [], body = [], language = null;
  function flush(lines, as) {
    if (lines.length) out.push(highlight(lines.join("\n"), as));
  }
  function fence(line) {
    out.push('<span class="hljs-meta">' + escapeText(line) + "</span>");
  }
  el.textContent.split("\n").forEach((line) => {
    if (language === null) {
      const open = line.match(/^```(\S*)/);
      if (!open) { prose.push(line); return; }
      flush(prose, "markdown");
      prose = [];
      fence(line);
      language = open[1];
      body = [];
    } else if (/^```\s*$/.test(line)) {
      flush(body, language);
      fence(line);
      language = null;
    } else {
      body.push(line);
    }
  });
  flush(language === null ? prose : body, language === null ? "markdown" : language);
  el.innerHTML = out.join("\n");
  el.classList.add("hljs");
  el.dataset.highlighted = "yes";
}
