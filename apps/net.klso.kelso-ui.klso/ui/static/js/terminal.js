// Binary frames carry the terminal both ways; a resize goes up as JSON text.
// How the session ended arrives as the close code and reason.
(function () {
  var box = document.getElementById("terminal");
  if (!box) return;
  var status = document.querySelector("#terminal-status .status");
  var size = document.getElementById("terminal-size");
  var again = document.getElementById("terminal-reconnect");
  var pop = document.getElementById("terminal-pop");
  var away = document.getElementById("terminal-away");
  var back = document.getElementById("terminal-back");
  var lead = away && away.querySelector("b");
  var commands = document.getElementById("terminal-commands");
  var list = document.getElementById("shell-commands");
  var url = (location.protocol === "https:" ? "wss://" : "ws://") + location.host +
    box.getAttribute("data-src");
  var IDLE = 4000;

  var ANSI = ["black", "red", "green", "yellow", "blue", "magenta", "cyan", "white",
    "brightBlack", "brightRed", "brightGreen", "brightYellow", "brightBlue",
    "brightMagenta", "brightCyan", "brightWhite"];
  function theme() {
    var c = window.kelso.color;
    var t = {
      background: c("--term-bg"),
      foreground: c("--term-fg"),
      cursor: c("--term-cursor"),
      cursorAccent: c("--term-bg"),
      selectionBackground: c("--term-selection")
    };
    ANSI.forEach(function (name, i) { t[name] = c("--ansi-" + i); });
    return t;
  }

  function say(text, kind) {
    if (!status) return;
    status.className = "status" + (kind ? " " + kind : "");
    status.lastChild.nodeValue = text;
  }

  var style = getComputedStyle(box);
  var term = new Terminal({
    theme: theme(),
    fontFamily: style.fontFamily,
    fontSize: parseFloat(style.fontSize),
    scrollback: 5000,
    cursorBlink: true
  });
  var fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open(box);

  var ws = null;
  var encoder = new TextEncoder();
  function live() { return ws && ws.readyState === WebSocket.OPEN; }
  function sendSize() {
    if (size) size.textContent = term.cols + " × " + term.rows;
    if (live()) ws.send(JSON.stringify({ resize: [term.cols, term.rows] }));
  }
  term.onResize(sendSize);
  fit.fit();
  sendSize();
  new ResizeObserver(function () { if (!box.hidden) fit.fit(); }).observe(box);
  term.onData(function (data) {
    if (live()) ws.send(encoder.encode(data));
    // The bare window has no Reconnect button.
    else if (!again && !ws) { term.write("\r\n"); connect(); }
  });
  term.onBinary(function (data) {
    if (live()) ws.send(Uint8Array.from(data, function (ch) { return ch.charCodeAt(0); }));
  });

  // "\x1b[?25l" / "\x1b[?25h" hide and show xterm's cursor.
  function setLive(on) {
    box.classList.toggle("ended", !on);
    term.write(on ? "\x1b[?25h" : "\x1b[?25l");
    if (!on) term.blur();
    if (commands) {
      commands.disabled = !on;
      if (!on) showCommands(false);
    }
  }

  function showCommands(open) {
    list.hidden = !open;
    commands.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) list.querySelector("[data-cmd]").focus();
  }
  if (commands) {
    commands.addEventListener("click", function () { showCommands(list.hidden); });
    list.addEventListener("click", function (event) {
      var pick = event.target.closest("[data-cmd]");
      if (!pick) return;
      showCommands(false);
      term.paste(pick.getAttribute("data-cmd").replace(/\s+$/, ""));
      term.focus();
    });
    document.addEventListener("click", function (event) {
      if (!list.hidden && !list.contains(event.target) && !commands.contains(event.target))
        showCommands(false);
    });
    list.addEventListener("keydown", function (event) {
      if (event.key === "Escape") { showCommands(false); term.focus(); }
    });
  }

  function connect() {
    say("connecting");
    var socket = ws = new WebSocket(url);
    socket.binaryType = "arraybuffer";
    socket.onopen = function () {
      setLive(true);
      say("connected", "ok");
      sendSize();
      term.focus();
    };
    socket.onmessage = function (event) {
      if (typeof event.data !== "string") term.write(new Uint8Array(event.data));
    };
    socket.onclose = function (event) {
      if (ws !== socket) return;
      ws = null;
      setLive(false);
      say(event.code === IDLE ? "closed: idle" : (event.reason || "disconnected"));
      if (!again) term.write("\r\n[" + (event.reason || "disconnected") + ": press a key to reconnect]");
    };
  }

  function disconnect() {
    var socket = ws;
    ws = null;
    if (socket) socket.close();
    setLive(false);
  }

  if (again) again.addEventListener("click", function () {
    disconnect();
    term.write("\r\n");
    connect();
  });

  // Let go while the window has it, so the two never fight over one session.
  var popup = null;
  function show(here) {
    box.hidden = !here;
    away.hidden = here;
    if (again) again.hidden = !here;
    pop.hidden = !here;
    if (commands) commands.hidden = !here;
  }
  if (pop) pop.addEventListener("click", function () {
    var rect = box.getBoundingClientRect();
    var win = window.open(pop.getAttribute("data-pop"), "kelso-shell-" + location.pathname,
      "popup,width=" + Math.round(rect.width) + ",height=" + Math.round(rect.height));
    if (!win) { say("pop-up blocked", "warning"); return; }
    popup = win;
    disconnect();
    show(false);
    lead.textContent = "Shell is open in another window.";
    say("in another window");
    var watch = setInterval(function () {
      if (popup !== win) return clearInterval(watch);
      if (!win.closed) return;
      clearInterval(watch);
      lead.textContent = "The other window was closed.";
      say("disconnected");
    }, 1000);
  });
  if (back) back.addEventListener("click", function () {
    if (popup && !popup.closed) popup.close();
    popup = null;
    show(true);
    fit.fit();
    term.write("\r\n");
    connect();
  });

  connect();
})();
