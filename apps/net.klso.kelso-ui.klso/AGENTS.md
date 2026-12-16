# Kelso UI

An ordinary multi-page admin console: a sidebar, a header bar per page, and
content made of cards. Server-rendered HTML over the kelsod admin socket. No
client framework, no build step. Read the root `AGENTS.md` first — everything
there applies.

**How it looks is `visual-direction.md`.** It is the spec: colors, type, sizes,
the frame, cards, tables, status, buttons, notices, and what each page holds.
Follow it literally, and when a page needs something it does not cover, copy
the nearest thing it does. Nothing here restates it.

**Kelso's words stay.** Apps, Repos, Routes, Volumes, Backups, Cron, Host: a
section is named for the kelso thing it shows (`CONTEXT.md`).

## Where things go

**No HTML in Python.** Markup lives in `ui/templates/`, which Jinja
autoescapes; Python gathers data and names a template. A page is a router in
`ui/pages/<feature>.py` whose GET handlers take `page: PageDep` and return
`page.render("pages/<name>.html", title, **data)`, and whose POST handlers
return `see(path, ok=..., err=...)`. An `ApiError` needs no handling in a GET:
it renders as the error page inside the frame. Set `page.title` before the
first `api()` call if the nav label is the wrong name for that error page. A
new section is a page plus a `NAV` entry in `web.py` and a line icon in
`icons.LINE`.

**`templates/frame.html` fills the shared `layout.html`.** A page extends it and fills blocks:

| Block | Holds |
|---|---|
| `content` | The page's cards |
| `headnote` | A short remark after the title: a status, a count, one sentence |
| `commands` | The page's verbs as header buttons: `command`, `job_button(bar=true)` |
| `actions` | Anything else at the header's right end |
| `toolbar` | A row of its own under the header, for a page with many verbs |
| `subnav` | A row of underline tabs (`.linetabs`) under the header |
| `page_title` | The `<h1>`, for a page that puts something before it |
| `head`, `scripts` | Stylesheets and scripts |

A page reached from another page passes `back="/where/it/came/from"` to
`page.render`, which draws the back arrow. The sidebar's foot (apps running,
apps needing attention, CPU, memory, disk) is `status.sidebar()`, asked on
every framed page.

**Pages without a frame.** Sign-in and refusals use `box.html`, which extends
the shared `centered.html`. A page that can be popped out into a bare
browser window writes `{% extends layout %}` and its
handler passes `poppable=True`; `?pop=1` then draws it on `solo.html`.

**Components are macros.** `templates/macros.html` holds the console's own,
`templates/configform.html` the config form, and `templates/shared.html` the ones
kelso-gw draws with too: `card`, `card_head`, `status`, `notice`, `command`,
`icon_button` and `empty`. `shared.html` is a synced copy, so edit it in
`shared-ui/files/` (below). Reach for one before writing the markup again, and
add one when a second page needs the same thing.

| Macro | Draws |
|---|---|
| `card(title, note, tabs, id, cls)` | A card, called as a block. A table in `div.scroll` runs to its edges; anything else goes in `div.card-body` |
| `card_head(title, note, tabs)` | A title strip alone, for a card written by hand. `tabs` are `(panel id, label)` pairs, drawn in the strip; each panel is `role="tabpanel"` with that id (`js/tabs.js`) |
| `status(text, kind)` | A square and its words. `kind`: `ok`, `attention`, `warning`, `danger`, or nothing for stopped |
| `notice(lead, why, kind)` | A notice box; `kind="error"` for something that failed |
| `job_button(label, verb, ...)` | A button that runs a job. `bar=true` in a header or toolbar (with `icon=` too, a ribbon entry: the icon over its label), `icon=` alone for a row action, `tone` for Start's and Stop's glyph, `default` for the page's one primary button, `danger` for a destructive one |
| `command(label, href, default, icon)` | A header or toolbar button that goes somewhere; `icon=` makes it a ribbon entry |
| `log_button(label, log, title)` | Opens a finished run's output |
| `icon_button`, `tag`, `sub`, `when`, `empty` | Row actions and small text |
| `meter(percent, level)` | A 4px bar; `level`: `attention` or `danger` when what it measures is running out |
| `manifest_card(doc, text, error, bundle, note)` | The Manifest card, wherever a manifest is shown. `doc, error = tomlview.parse(text, access)`: the text set out for reading, with the lines the app's access items come from marked, or shown as written under why it could not be |
| `config_form(request, action, hidden, title, cancel)` | A kelsod ConfigRequest as a card with its groups as tabs |

**No inline script, no inline style.** The Content-Security-Policy refuses
both. Behaviour goes in `ui/static/js/<name>.js`, one native browser module per behaviour,
hooked to elements by class or `data-*` attribute, and a page loads it from its
`scripts` block with `asset('js/<name>.js')`. Scripts set only positions, sizes
and custom properties, through the CSSOM. Third-party code is vendored under
`static/vendor/` at a pinned version, never loaded from a CDN: kelso-ui must
work on a host with no internet access. Data a script needs goes in a
`<script type="application/json">` block, which the policy allows. The shell
page is the one exception on styles: xterm.js writes its layout into `<style>`
elements, so that page alone sends `TERMINAL_CSP`, which allows inline styles
and never inline script.

**Stylesheets.** `static/themes/<id>.css` is one `:root`
rule of color tokens and nothing else, listed in `themes.THEMES`;
`tests/test_themes.py` holds every theme to the token list and a contrast
floor, and the light theme to the values in `visual-direction.md`.
`static/skin.css` is the look: type, borders and color, from the tokens only.
`static/kelso.css` is layout and holds no color; a property skin.css sets is
not set there too. `static/ui.css` holds the console-specific rules.
No per-page `<style>`. The dark theme uses the same tokens with dark values.

**The racing stripes' colors come from `/stripes.css`,** three custom
properties worked out from the kelso id in `stripes.colors`. A
stylesheet of its own because nothing inline is allowed. They are used nowhere
else.

**A job runs in a dialog over the page that started it.** The shared layout
includes the confirmation dialog and `templates/modals.html` adds the job
dialog. A `job_button` opens the job dialog (`js/jobs.js`), which posts
the job and tails its log. Closing it
after a run takes the page to the button's `done`, by default a reload. A form
with `data-confirm` asks the other first (`js/confirm.js`). Something that
needs a form of its own is an ordinary page with a back arrow and a Cancel
link, whose POST answers `see(path, ok=...)`.

**A websocket route calls `frontdoor.socket_refusal` first.** The front door
is HTTP middleware and never sees a websocket, so the route has to ask for the
rate limit, origin and session checks itself.

**Nothing frames a page and a page frames nothing.** `frontdoor.py` says so in
every response.

**Some files here are copies shared with kelso-gw.** `shared-ui/files/` at the
top of the repo holds the shared templates, presentation helpers, styles,
themes, icons, fonts and scripts for confirmation, polling and graphs at
their paths under `ui/`. Edit them there, run `shared-ui/sync.py`, and look at both apps:
a change to one of them changes kelso-gw too. An edit made to a copy fails
`tests/test_shared_ui.py`. Share a file only when it means the same in both.

**Tests** are in `../tests`, against a fake kelsod: `cd ui && uv run pytest`.
They plant hostile strings in every fixture field, so a missing escape
fails a test. A new page goes in `PAGES` in `test_pages.py`, and a new
kelsod endpoint gets a fixture in `fakekelsod.py`.

## Working on it

Run it against your real kelso rather than guessing; it takes two commands.
With no kelso running, `tests/preview.py` serves the pages over the fake
kelsod. The real one serves TCP when that root's `config.toml` has
`port = 9797` under `[kelsod]`:

```
KELSO_ROOT=$HOME/kelso uv run kelsod
cd apps/net.klso.kelso-ui.klso/ui && KELSO_API=127.0.0.1:9797 KELSO_UI_NO_AUTH=1 \
  uv run uvicorn server:app --port 9798 --reload
```

`KELSO_UI_NO_AUTH=1` signs every request in, so an agent can drive the UI
without typing a password. Without it, `ADMIN_PASSWORD` is required —
`auth.py` refuses to import without one.
Plain http is fine here: the session cookie only asks to be `Secure` when the
request that minted it arrived over TLS, which in the container it does.

Run this app's tests (an exception to the root file's token-budget rule), then
look at every page you touched against the checklist that ends
`visual-direction.md`. Then try what that checklist leaves out: one job dialog,
one confirmation, the theme switch, and phone width, where the sidebar is one
line that opens into a menu and a wide table scrolls inside its card. Layout
regressions here are invisible in a diff and obvious on screen.
