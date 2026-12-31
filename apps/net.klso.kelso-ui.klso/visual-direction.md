# kelso-ui visual direction

How every kelso-ui page should look. Follow it literally. If a page needs
something this file does not cover, copy the nearest thing that is covered;
do not invent a new pattern.

## The idea in one paragraph

A compact, light, slightly warm admin console, closer to Proxmox than to a
modern SaaS dashboard. Bordered cards on a tinted ground. Small type, short
rows, square corners. Grey ink for almost everything; color only when it tells
the operator something. The one decoration is three racing stripes in the
sidebar corner, which identify the host.

## Colors

Use these values and no others. They live in `static/themes/light.css`.

| Token | Value | Use |
|---|---|---|
| ground | `#F3F2EE` | The page behind the cards |
| panel | `#FCFBF8` | Cards, the sidebar, header bars, buttons, inputs |
| strip | `#EAE8E2` | A card's title strip; the selected sidebar row; hairlines between rows |
| foot | `#F7F5F1` | The foot row of an app card |
| line | `#DAD7D0` | Card borders, bar borders, button borders |
| line-strong | `#C4C0B8` | Input borders |
| ink | `#1F2328` | Text, icons |
| ink-2 | `#4A4E54` | Descriptions, unselected tabs |
| ink-3 | `#62666C` | Labels, ids, metadata. Never lighter than this for text |
| link | `#0B5CC0` | Links, and the primary button's border and label |
| primary-wash | `#EEF3FA` | The primary button's face |
| ok | `#1A7F37` | Healthy, running, connected |
| attention | `#E2B33C` | Needs config, restart pending, update available, waiting on the operator |
| attention-wash | `#F3DE9A` | Highlight behind a value that needs attention |
| notice | `#FFF6D6` with border `#E3CF8A` | Notice banners |
| warning | `#C2570C` | A unit is unhealthy or restarting |
| danger | `#C7332B` | Failed, and destructive actions |
| danger-wash | `#F9DFDB` | Highlight behind a line of a manifest that is a danger |
| caution-wash | `#F5E4AB` | Highlight behind a line of a manifest that is a caution |
| off | `#9A9C9F` | The mark for stopped. Its text is ink-3 |
| well | `#1E1F22`, text `#E6E4DF`, dim `#A3A19B` | Terminals and log views |
| code-key | `#6F42A6` | A key in a manifest's text |
| code-comment | `#486F35` | A comment in a manifest's text |
| code-number | `#0F7175` | A number or boolean in a manifest's text |
| code-ref | `#A6397A` | A `${reference}` inside a string in a manifest's text |

Rules:

- Whites are never pure `#FFFFFF`. White text on a filled button is the only
  exception.
- Greys are neutral with a touch of yellow-brown. Never blue-tinted.
- Attention yellow is a fill, never a text color: it is unreadable as text on
  a light panel. Show attention as a yellow square beside ink text, a yellow
  badge with ink text, or the attention-wash behind a value.
- Green, warning and danger may be used as text.
- A healthy app shows green. Do not grey out normal states.
- No gradients, no shadows, no translucency, no blur.

A dark theme is not designed yet. Do not write one from this file.

## Type

- UI text: IBM Plex Sans, 13px, weight 400. Bold is 600. No other weights
  except 500 for status words and ids that need a little emphasis.
- Data: IBM Plex Mono, 12px. Use it for every app id, version, address, URL
  shown as data, port, path, size, count, timestamp, config key and command
  name. Set `font-variant-numeric: tabular-nums` on the page root.
- Page title: 16px, 600.
- Card title: 11px, 600, uppercase, letter-spacing 0.05em, color ink-2.
- Sidebar section label: the same as a card title, color ink-3.
- Everything is left-aligned. Numbers in a table column may be right-aligned.
- Never Inter. Never a type size above 16px.

## Sizes

Rows are short. When in doubt, make it shorter.

| Thing | Size |
|---|---|
| Corner radius | 3px. Small tags 2px. Nothing larger |
| Button | 23px high, 9px side padding |
| Input | 24px high, 10px side padding |
| Small button inside a table row | 21px high |
| Sidebar row | 25px high |
| Table row, list row | 3px top and bottom padding |
| Card title strip | 3px top and bottom padding, 12px sides |
| Card body | 7px top and bottom, 12px sides |
| Gap between cards | 10px |
| Page padding around the cards | 10px top, 14px sides |
| Header bar | 6px top and bottom, 14px sides |
| Status mark | a 7px square. Not a circle, not a pill |

## Page frame

Every page is the same three parts:

1. **Sidebar**, about 210px wide, panel color, a line on its right edge.
2. **Header bar**, panel color, a line under it: the page title on the left,
   the page's actions as buttons on the right. There is no global top bar and
   no search box.
3. **Content**, on the ground color, holding cards.

A page reached from another page (an app, an app's shell) puts a back arrow
before its title.

### Sidebar

Top to bottom:

- The racing stripes in the top-left corner (below).
- The kelso mark, the host's name in 15px bold, and under it a green square
  and `kelso <version>` in mono 11px.
- Section **Manage**: Apps, Repos, Routes, Volumes, Backups, Cron.
- Section **Host**: Overview, Activity, Logs, Shell, Cleanup, Settings.
- Pinned to the bottom, above a line: how many apps are running and how many
  need attention; CPU, Mem and Disk as 4px bars with a mono percentage; then
  the theme and Sign out buttons.

Each row is a 15px one-color line icon and a label. The selected row has the
strip color behind it, a 2px ink edge on its left, and a bold label. A count
that needs attention is a yellow badge with ink text at the row's right end.

At phone width (720px and under) the sidebar is one line across the top of
the page: a menu button, the kelso mark, the host's name and the status
square. The button opens `kelso <version>` (or "kelsod unreachable"), the
sections and the foot under it, pushing the page down.
The racing stripes stay in the top-left corner, scaled down to fit beside the menu button.

### Racing stripes

Three diagonal bands across the sidebar's top-left corner. They are the only
decoration in the interface and the only use of color without a status
meaning: they tell hosts apart.

- The three colors come from the host's instance id, worked out in
  `ui/stripes.py`. Do not pick them by hand and do not change the recipe
  without redrawing a sheet of samples.
- The id is hashed. Its first bytes pick the first stripe's hue; the next
  picks a harmony, which places the other two hues (analogous either way
  round, a neighbor plus the complement, split complementary, or triadic);
  one more byte per stripe nudges its lightness and sets its chroma.
- The colors are built in OKLCH, not HSL, so every host's stripes are equally
  strong whatever its hue.
- The three stripes always have three different lightnesses, and the hue
  nearest yellow is always the lightest. Warm hues are drawn a little lighter
  still, because a dark yellow or orange reads as brown.
- Draw them in a 72px square at the corner with one background:
  `linear-gradient(135deg, transparent 0 9px, C1 9px 17px, transparent 17px
  20px, C2 20px 28px, transparent 28px 31px, C3 31px 39px, transparent 39px)`.
- Do not use the host's colors anywhere else.

## Cards

A card is a panel-colored box with a 1px line border and 3px corners. Cards
are separate, with a 10px gap. Do not merge cards into one ruled grid, and do
not drop the borders to make flat bands: both were tried and read as a
spreadsheet.

A card on a detail page has a **title strip**: a strip-colored bar across its
top holding the card's title, with a line under it.

**Card with tabs.** When a card has several views, the tabs sit in the title
strip, straight after the title: `CONFIGURATION | Values | Routes | Volumes |
Options`. The selected tab is panel-colored with a line on its left and right,
so it looks cut out of the strip and joined to the body. The others are plain
ink-2 text on the strip. Use this for any card with tabs.

A short remark about the card (a mode tag, one sentence) may follow the title
in the strip, in 12px ink-2.

## Tables and lists

- A table lives inside a card and runs to the card's edges.
- Header cells: 12px, weight 500, ink-3, a line under them.
- Rows are separated by a strip-colored hairline, and every other row has
  the ground color behind it.
- The first column is the row's name, in mono, weight 500.
- A cell with nothing to show is left empty. Do not write "none" or a dash.
- Row actions are 21px buttons at the right end.

## Status

A status is a 7px square followed by one or two lowercase words, 12px, weight
500.

| State | Square | Text |
|---|---|---|
| healthy, running, connected | ok | ok |
| needs config, restart pending, waiting on you | attention | ink |
| unhealthy, restarting | warning | warning |
| failed | danger | danger |
| stopped | off | ink-3 |

Never a rounded pill, never a tinted background behind the words.

## Buttons and links

- A button is 23px high, panel-colored, with a line border and ink text.
- Start and Stop carry a small filled icon: a green triangle, a red square.
- A destructive button has danger-colored text. It always opens a
  confirmation; it never acts on the first click.
- The default action of a form or page is the primary button: a link-blue
  border and bold link-blue label on the primary-wash face. Never a solid
  fill, and never black or near-black.
- At most one primary button on a page.
- Links are link-blue. Only links and the primary button are blue. A link that leaves kelso-ui
  opens a new tab and carries a small arrow.
- Icons are one-color line icons in ink. No icon sits in a tinted box. An
  app's own icon (from `/icons/<app_id>`) is shown as it is, at 24px.

## Notices

A notice is a full-width box above the cards it concerns: notice color, its
border, 3px corners, a bold sentence saying what to do, then a plain sentence
saying why. One line where it fits.

## Jobs

A job (Start, Stop, Restart, a command) runs in a dialog over the page that
started it. Under the dialog's description is one state bar: a bordered box
whose 3px left edge takes the state's color, holding the status (running,
finished, failed, killed), a short note, and the elapsed time at the right.
The console output is folded under an "Output" toggle, closed while the job
runs and when it finishes, and opened when it fails. When the job ends, Close
becomes the primary button.

## Pages

**Loaded apps.** Under the header bar, a row of underline tabs with counts:
All, Apps, Services, Running, Stopped, Needs attention: each a `kelso list` filter. Then a grid of app cards, each at
least 320px wide. An app card has, top to bottom:

1. The app's icon, its name in 14px bold over its app id in mono 11px, and
   its status at the right.
2. Its description, one or two lines, ink-2.
3. One line of facts: `units 4/4  version 1.2.0  volumes 5  group 3`, each
   label in ink-3 and each value in mono. A pending update shows as
   `0.1.0 → 0.2.0` on the attention-wash.
4. A foot row in the foot color: the app's main address as a link on the
   left, and icon buttons for Logs, Shell and Start or Stop on the right.

**Single app.** Header bar: back arrow, icon, name, status, units and
version, and the app id at the far right. Under it a toolbar, always in this
order: Logs, Shell, Manifest | Stop or Start, Restart, Reload | Back up,
Remove. It is a ribbon, as in a Windows 9x Explorer window: each verb a
borderless 22px icon over an 11px label, with a strip-colored hover, Start's
icon green and Stop's and Remove's red. Apps, Repos, Routes, Volumes,
Backups and Cleanup put their verbs in the same ribbon. Then, in this order: Info beside Access card; any notices;
Configuration; Connections; Ports; Commands; Volumes; Run units.

- Ports, Volumes and Run units are folded cards, closed by default: only
  their title strip shows, with a short summary after the title (`1 port`,
  `4 volumes, 119.5 MB`, `1 of 1 running`). A link to one opens it.
- An app with no commands has no Commands card. Do not show a card only to
  say it is empty.
- The network mode is not a card of its own: the Access card's Outbound row
  already names it, and a manifest that asked for another mode is noted at
  the Access card's foot. Only a proxied app (restrict, ask, watch) has a
  Connections card, which holds the domains to allow or deny.
- Volumes is the one place volumes are listed: name, kind, `yes` under Backed Up? when
  the next backup includes it, access, where each run unit mounts it
  (`unit:path` when there are several units), host path,
  size and description. Run units show only the image, the command and the
  folded environment.

- Info lists one address per route: the default gateway provider's if the route
  is published there, otherwise the next provider's, otherwise the host port.
  An admin route carries an `admin` tag.
- Ports lists every published port: `unit:port`, protocol, name, description,
  and one link per gateway provider plus the host port. A port with no web
  address has an empty links cell.

**Shell.** The terminal fills everything under the header bar and its ribbon,
edge to edge,
in the well colors. The title is "Shell on <host>" from the sidebar, or
"Shell on <app> / <run unit>" from an app, which also has a back arrow. The
ribbon holds Reconnect and Pop out, and Commands when the run unit has
manifest commands. Pop out moves the terminal to a
bare browser window. Commands drops a card over the terminal's top edge,
like a menu: one row per command, its name and description and a Paste to
terminal button, which pastes the command into the shell without pressing
Enter.
Escape or a click elsewhere closes it. There is no control for switching to another run unit;
an app with several running units offers them in its Shell button's menu.

**Repos.** One card per repo, each holding one table of that repo's apps.
The repo's name is the card's title, its location follows in the strip, and
its Update and Remove buttons sit at the strip's right end. An app's name
opens its own page, with its access card and manifest.

**Overview.** Underline tabs pick the time frame: Hour, Day, Week, Month,
Year. Then two cards.

- Usage is a stack of **tracks** on one time axis: Activity (Hour and Day
  only), CPU, Memory, and one per disk. A track has its name, its figure now
  and a line of facts on the left, and its plot on the right, full width.
  The figure now is the one place data is set at 16px mono.
- A graph is a 1.25px ink line over a strip-colored area, ruled at 0% and
  100% with a hairline at 50%, and a scale in mono 11px in a gutter at the
  right. Where a point covers a range (a rolled-up hour or day), a darker
  band shows its lowest to its highest. Under the graph, one fixed-height
  line gives low, mean and peak.
- The Activity lane is one mark a column of time: taller the more kelso did,
  red if anything failed, dim when it was only an app's own schedule.
- Pointing at a moment in any track draws a 1px line through all of them
  and, while the lane is there, a small bordered tip beside it listing what
  ran. The tip is the panel color with a line-strong border: no shadow.
- Apps is one table: a 4px meter and a figure for each of CPU, memory and
  disk, then threads. Pointing at a row dims every graph's total and draws
  that row's share in ink-3; clicking keeps it. Rows using no CPU or memory
  fold into one row once there are two. "Everything else" is the host less
  the apps, and the foot row is the host.

**A manifest** is one card, Manifest, holding its text set out again for
reading: keys aligned, inline tables that share keys lined up as columns, and
a line past 100 columns broken over several. It is the one place color marks
kinds of text: keys, comments, numbers and `${references}` each take their
code token, strings are ink, and the punctuation around them (`=`, brackets,
commas, quotes) is ink-3. A manifest that is not valid TOML is shown
as written, under a notice saying why. A line an access card item comes from
is marked: a 3px left edge and a wash across the card, danger red for a
danger and attention yellow for a caution, with the item's sentence as its
tooltip. An info item marks nothing. A `.klso.md` adds a Bundle tab with
the whole file.

**Every other list page** (Routes, Volumes, Backups, Cron, Activity, Cleanup)
is the header bar and one card holding one table. Backups and Activity have
an underline tab for each app, after All, and a Timeline card above the
table: the Overview's Activity lane alone, from the oldest entry to now.
With an app picked, every mark dims and that app's are drawn in ink. Cron has two underline
tabs: Apps, the manifests' `[cron]` jobs, and Kelso, kelsod's own schedule.
Cleanup is two cards, Unused and Temp & logs (one row per app with its size
and whether it is running), under a toolbar with a Clean button for each.

A long section that is rarely read, such as a run unit's environment, is
folded behind its heading and closed by default. A whole card that is rarely
read is a **folded card** (`fold_card` in macros.html): a bordered card that
shows only its title strip, with a triangle before the title and a one-line
summary after it, until it is opened. Its tabs appear only while it is open.

## Do not

- Remove card borders or the gaps between cards.
- Use rounded pills, corners above 3px, shadows, gradients, glows or blur. The
  one exception is a scheduled job's on/off switch on the Cron page: a rounded
  track, grey when off and green when on, with a round knob.
- Use color as decoration, or blue for anything but links and the primary
  button.
- Use pure white, pure black, or blue-tinted greys.
- Use a black or near-black filled button.
- Center a layout, or leave large empty padding inside a card.
- Add a global top bar, a search box, floating windows or a desktop.
- Add badges, sparklines or icons that tell the operator nothing.
- Add a second decoration. The stripes are the only one.

## Before you finish a page

1. Is every box a bordered card with a 10px gap, on the ground color?
2. Is every button 23px high and every input 24px high, and every row as short as the table
   above says?
3. Is every id, address, version, path, size and count in mono?
4. Is every color on the page one of the tokens, used for its stated purpose?
5. Is attention yellow used only as a fill?
6. Does the page use only patterns described here?
