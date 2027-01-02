import json
import re

import fakekelsod
import pytest
import web
from fakekelsod import EVIL
from page_checks import check_page

PAGES = [
  "/apps",
  "/host",
  "/logs",
  "/apps/kelso-ui",
  "/apps/mealie",
  "/apps/kelso-ui/logs",
  "/apps/kelso-ui/manifest",
  "/apps/kelso-ui/shell",
  "/apps/mealie/shell",
  "/host/shell",
  "/host/shell?pop=1",
  "/apps/kelso-ui/shell?pop=1",
  "/catalog",
  "/catalog/examples/kelso-ui",
  "/catalog/examples/broken",
  "/volumes",
  "/backups",
  "/routes",
  "/routes/web",
  "/routes/fresh?kind=kelso_gw_remote",
  "/routes/new",
  "/volumes/new",
  "/settings",
  "/cron",
  "/cron/kelso",
  "/host/cleanup",
  "/activity",
  "/login",
]


@pytest.mark.parametrize("path", PAGES)
def test_page_renders_escaped(client, fake, path):
  text = check_page(client, path).text
  assert EVIL not in text
  assert "<i data-evil" not in text
  for tab, panel in re.findall(
    r'role="tab" id="([^"]+)" aria-controls="([^"]+)"', text
  ):
    assert f'id="{panel}" aria-labelledby="{tab}"' in text


def test_a_klso_md_card_shows_as_markdown(client, fake):
  text = client.get("/catalog/examples/broken").text
  assert 'class="language-markdown"' in text
  assert '<a href="#manifest-bundle" role="tab"' not in text
  assert "Not valid TOML" not in text and "manifest could not be read" in text


def test_a_manifest_card_sets_the_manifest_out_for_reading(client, fake):
  text = client.get("/catalog/examples/kelso-ui").text
  assert '<span class="toml-k">version</span>' in text
  assert '<span class="toml-c"># &lt;i data-evil' in text
  assert "manifest-bundle" not in text
  assert '<span class="toml-mark caution" title="open — reaches any' in text


def test_routes_page_lists_published_routes(client, fake):
  text = client.get("/routes").text
  assert "https://mealie.example.test" in text
  assert text.count('name="subdomain"') == 1
  assert "Could not list the routes at odd name" in text


@pytest.mark.parametrize(
  "path, location",
  [
    ("/", "/apps"),
    (
      "/routes/new?tag=fresh&kind=kelso_gw_remote",
      "/routes/fresh?kind=kelso_gw_remote",
    ),
  ],
)
def test_old_and_indirect_paths_redirect(client, path, location):
  response = client.get(path)
  assert response.status_code == 303
  assert response.headers["location"] == location


def test_unknown_path_is_a_framed_404(client):
  response = client.get("/nope/x")
  assert response.status_code == 404
  assert "No such page." in response.text
  assert '<nav class="side"' in response.text


def test_a_fact_with_nothing_to_show_is_left_out(client, fake):
  card = _tiles(client.get("/apps").text)["jellyfin"]
  assert "version</span>" not in card and 'class="tile-desc"' not in card
  assert "—" not in card and "None" not in card


def test_kelsod_down_renders_inside_the_frame(client, fake):
  fake.fail = "kelsod said <b>no</b>"
  response = client.get("/apps/kelso-ui")
  assert response.status_code == 502
  assert "Trouble talking to kelsod" in response.text
  assert "kelsod said &lt;b&gt;no&lt;/b&gt;" in response.text
  assert "<h1>kelso-ui</h1>" in response.text
  assert '<span class="mark danger"></span>kelsod unreachable' in response.text
  assert 'href="/host/shell"' in response.text


def test_kelsod_down_is_json_for_fetch(client, fake):
  fake.fail = "down"
  response = client.get("/apps/kelso-ui/logs.json", headers={"accept": "*/*"})
  assert response.status_code == 502
  assert response.json() == {"error": "down"}


def test_version_skew_is_announced(client, fake):
  assert "Version mismatch" not in client.get("/volumes").text
  fake.api = 18
  assert "but kelsod speaks 18" in client.get("/volumes").text


def test_notice_banner_escapes(client, fake):
  text = client.get("/routes?err=bad+%3Cb%3E").text
  assert '<div class="notice error"><b>bad &lt;b&gt;</b></div>' in text
  assert '<div class="notice">Added x</div>' in client.get("/volumes?ok=Added+x").text


def _row(text, href):
  return text.split(f'<a class="side-row" href="{href}"')[1].split("</a>")[0]


def test_the_sidebar_lists_every_section_and_marks_where_you_are(client, fake):
  text = client.get("/apps/kelso-ui/logs").text
  manage, host = (
    text.index('<div class="side-label">Manage</div>'),
    text.index('<div class="side-label">Host</div>'),
  )
  assert manage < host
  rows = re.findall(r'<a class="side-row" href="([^"]+)"', text)
  assert rows == [item.href for section in web.NAV for item in section.items]
  assert text.index('href="/cron"') < host < text.index('href="/host"')
  assert _row(text, "/apps").startswith(' aria-current="page">')
  assert text.count('aria-current="page"') == 1
  shell = client.get("/host/shell").text
  assert _row(shell, "/host/shell").startswith(' aria-current="page">')
  assert "aria-current" not in _row(shell, "/host")


@pytest.mark.parametrize("path", ["/apps", "/logs", "/host", "/volumes"])
def test_a_page_asks_kelsod_for_the_apps_once(client, fake, path):
  for _ in range(2):
    fake.gets.clear()
    assert client.get(path).status_code == 200
    assert fake.gets.count("/apps") == 1


def test_the_sidebar_names_the_host_the_version_and_the_instance(
  client, fake, monkeypatch
):
  monkeypatch.setitem(web.templates.globals, "INSTANCE_ID", "1a2b")
  text = client.get("/volumes").text
  assert '<span class="side-host">tycho &lt;i' in text
  assert 'title="1a2b"><span class="mark ok"></span>kelso 0.1.0</span>' in text


def test_the_sidebar_foot_counts_apps_and_meters_the_host(client, fake):
  text = client.get("/volumes").text
  foot = text.split('<div class="side-foot">')[1].split("</nav>")[0]
  # kelso-ui and immich run; jellyfin needs config and immich has an update.
  assert '<span class="mono">2</span> running' in foot
  assert '<span class="mark"></span>2 need attention' in foot
  assert '<span class="badge" title="2 need attention">2</span>' in _row(text, "/apps")
  meters = re.findall(
    r"<span>(\w+)</span>\s*<svg[^>]*><rect width=\"(\d+)\"[^>]*/></svg>\s*"
    r'<span class="mono">(\d+)%</span>',
    foot,
  )
  assert meters == [("CPU", "50", "50"), ("Mem", "38", "38"), ("Disk", "50", "50")]
  assert 'action="/logout"' in foot


def test_no_badge_when_nothing_needs_attention(client, fake, monkeypatch):
  calm = [a for a in fakekelsod.APPS if a["app_id"] == "kelso-ui"]
  monkeypatch.setitem(fakekelsod.GET, "/apps", {"apps": calm})
  side = client.get("/volumes").text.split('<nav class="side"')[1].split("</nav>")[0]
  assert 'class="badge"' not in side and "attention" not in side
  assert '<span class="mono">1</span> running' in side


def test_apps_can_start_everything_without_offering_to_stop_itself(client, fake):
  verbs = {b["verb"] for b in _job_buttons(client.get("/apps").text)}
  assert "up" in verbs
  assert "down" not in verbs
  assert not _job_buttons(client.get("/host").text)


def test_nothing_may_frame_a_page(client, fake):
  headers = client.get("/volumes").headers
  assert "frame-ancestors 'none'" in headers["content-security-policy"]
  assert "frame-src 'none'" in headers["content-security-policy"]
  assert headers["x-frame-options"] == "DENY"


def _job_buttons(text):
  buttons = re.findall(r"<button[^>]*class=\"job-open[^>]*>", text, re.S)
  return [
    {
      name: json.loads(value.replace("&#34;", '"'))
      for name, value in re.findall(r"data-(args|fields|choices)='([^']*)'", b)
    }
    | dict(re.findall(r'data-(verb|title)="([^"]*)"', b))
    for b in buttons
  ]


def test_job_buttons_carry_parseable_json(client, fake):
  buttons = _job_buttons(client.get("/apps/kelso-ui").text)
  remove = next(b for b in buttons if b["title"].startswith("Remove"))
  assert [c["verb"] for c in remove["choices"]] == ["rm", "rm", "rm"]
  assert remove["choices"][0]["args"] == {"app": "kelso-ui"}
  assert remove["choices"][2]["args"] == {"app": "kelso-ui", "tier": "purge"}
  stop = next(b for b in buttons if b["verb"] == "stop")
  assert stop["args"] == {"app": "kelso-ui"}
  assert not any(b["verb"] == "start" for b in buttons)


def test_catalog_is_a_table_per_repo(client, fake):
  text = client.get("/catalog").text
  repos = text.split('<section class="card repo">')[1:]
  names = [r.split("<h2>")[1].split("</h2>")[0] for r in repos]
  assert "examples" in names and "local" in names
  examples = repos[names.index("examples")]
  assert examples.count('<td class="name">') == 3
  assert 'href="/catalog/examples/kelso-ui">' in examples
  assert 'data-verb="repo-remove"' in text
  assert "No apps in local." in repos[names.index("local")]


def test_catalog_row_offers_load_or_reload(client, fake):
  text = client.get("/catalog").text
  examples = next(
    r for r in text.split('<section class="card repo">')[1:] if "<h2>examples</h2>" in r
  )
  kelso_ui, mealie, broken = examples.split("<tr>")[2:]
  assert 'title="Reload" aria-label="Reload"' in kelso_ui
  assert "marks something DANGER" in kelso_ui
  assert (
    '<span class="status attention" title="The manifest has changed since this '
    'app was loaded. Reload to pick up the changes."><span class="mark"></span>'
    "changes</span>" in kelso_ui
  )
  assert "changes</span>" not in mealie and "has changed since" not in mealie
  assert (
    '<span class="status attention" title="Also carried by github. Loading from '
    'here binds it to examples."><span class="mark"></span>also in github</span>'
    in mealie
  )
  assert 'title="Load" aria-label="Load"' in mealie
  assert 'data-verb="load"' not in broken and 'class="bundle-error"' in broken


def test_catalog_details_page(client, fake):
  text = client.get("/catalog/examples/kelso-ui").text
  assert '<a class="back" href="/catalog"' in text
  bar = text.split('<div class="bar-actions">')[1].split("</div>")[0]
  assert 'class="job-open default"' in bar and "Reload" in bar
  assert '<pre class="manifest toml">' in text and 'class="access-card"' in text
  assert client.get("/catalog/examples/nope").status_code == 404


@pytest.mark.parametrize(
  ("hostname", "expected"),
  [
    ("Neptune.local", "Neptune"),
    ("box.home.arpa", "box.home"),
    ("tycho", "tycho"),
    ("", "Kelso 1a2b"),
  ],
)
def test_brand_drops_the_last_dot_and_falls_back_to_the_instance_id(
  monkeypatch, hostname, expected
):
  monkeypatch.setattr(web, "INSTANCE_ID", "1a2b")
  assert web.brand(hostname) == expected


def test_sign_in_is_titled_with_the_daemons_hostname(client, fake):
  assert '<span class="side-host">tycho &lt;i' in client.get("/login").text


def test_sign_in_uses_the_hostname_kelsod_already_gave(client, fake):
  client.get("/volumes")
  fake.fail = "down"
  assert '<span class="side-host">tycho &lt;i' in client.get("/login").text


def test_sign_in_still_works_when_kelsod_does_not_answer(client, fake):
  fake.fail = "down"
  response = client.get("/login")
  assert response.status_code == 200
  assert '<span class="side-host">Kelso' in response.text


def test_every_page_has_the_dune_favicon(client, fake):
  for path in ("/apps", "/login"):
    icon = re.search(
      r'<link rel="icon" type="image/svg\+xml" href="([^"]+)">', client.get(path).text
    )
    assert icon and icon[1].startswith("data:image/svg+xml,"), path


def test_byline_links_only_an_http_url(client, fake, monkeypatch):
  text = client.get("/apps/kelso-ui").text
  assert "by Jordan " in text
  assert '<a href="https://example.com/help" rel="noopener noreferrer"' in text

  monkeypatch.setitem(fakekelsod.APP_DETAIL, "url", "javascript:alert(1)")
  text = client.get("/apps/kelso-ui").text
  assert "javascript:" not in text
  assert "by Jordan " in text


def test_config_form(client, fake):
  text = client.get("/apps/kelso-ui").text
  form = text.split('class="card cfg-form"')[1].split("</form>")[0]
  assert "<h2>Configuration</h2>" in form, "the tabs sit in the card's title strip"
  assert '<a href="#cfg-params" role="tab"' in form
  assert not re.search(r'<div role="tabpanel"[^>]*tabindex=', form)
  basic = form.split('id="cfg-params"')[1].split('role="tabpanel"')[0]
  options = form.split('id="cfg-options"')[1].split('role="tabpanel"')[0]
  advanced = form.split('id="cfg-advanced"')[1]
  for name in ("tuning", "debug", "admin_pass", "run_group"):
    assert f'<label for="field-{name}">{name}</label>' in form
    assert f'id="field-{name}"' in form
  assert 'name="set.tuning"' in basic
  assert 'name="set.debug"' in advanced
  assert 'placeholder="0 (default)"' in advanced
  assert 'name="set.run_group"' in options
  assert 'name="set.subdomain"' in options
  assert '<input type="password" name="set.token" placeholder="••••••••"' in form
  assert '<input type="password" name="set.admin_pass" placeholder=""' in basic
  assert '<span class="sub">secret</span>' not in form
  assert '<button type="button" class="cfg-cancel">Cancel</button>' in form
  assert '<option value="kelso_conn" selected>' in basic
  run_group = options.split('name="set.run_group"')[1].split("</select>")[0]
  assert '<option value=""' not in run_group
  conn = basic.split('name="set.volume.conn"')[1].split("</select>")[0]
  assert '<option value=""' not in conn
  assert 'name="set.route.main"' not in basic
  assert '<input type="hidden" name="action" value="config">' in form
  subdomain = options.split('name="set.subdomain"')[1].split("</tr>")[0]
  assert '<label class="unset" title="Unset">' in subdomain
  assert '<input type="checkbox" name="unset" value="subdomain"' in subdomain
  debug = advanced.split('name="set.debug"')[1].split("</tr>")[0]
  assert '<span class="unset" title="Default"' in debug and 'name="unset"' not in debug


def test_routes_tab_picks_providers_and_a_primary_url(client, fake):
  text = client.get("/apps/kelso-ui").text
  routes = text.split('id="cfg-routes"')[1].split('role="tabpanel"')[0]
  assert "<th>Providers</th><th>Primary URL</th>" in routes
  row = routes.split('<td class="key">main</td>')[1].split("</tr>")[0]
  assert (
    "route.main" not in routes.split("<tbody>")[1].split('name="set.route.main"')[0]
  )
  assert (
    '<input type="hidden" name="set.route.main" value="web,lan" data-route-value '
    'data-empty="none">' in row
  )
  boxes = re.findall(r'<input type="checkbox" value="([^"]*)" data-ui( checked)?>', row)
  assert boxes[:2] == [("lan", " checked"), ("web", " checked")]
  assert boxes[2][1] == ""
  assert "name=" not in row.split("data-route-value")[1]
  primary = row.split("<select")[1].split("</select>")[0]
  assert 'title="Primary route: passed to the app as &lt;i' in primary
  assert '<option value="web" title="https://kelso.example.test">' in primary
  assert "&lt;i" in primary


def test_routes_tab_with_no_providers_says_so(client, fake, monkeypatch):
  fields = [
    {**f, "choices": [], "choice_urls": []} if f["name"].startswith("route.") else f
    for f in fakekelsod.APP_CONFIG["fields"]
  ]
  monkeypatch.setitem(fakekelsod.APP_CONFIG, "fields", fields)
  text = client.get("/apps/kelso-ui").text
  routes = text.split('id="cfg-routes"')[1].split('role="tabpanel"')[0]
  assert "No gateway providers are set up" in routes
  assert "set.route." not in routes


def test_ports_lists_every_published_port_with_every_address(client, fake):
  text = client.get("/apps/kelso-ui").text
  ports = text.split("<h2>Ports</h2>")[1].split("</details>")[0]
  rows = ports.split("<tr>")[2:]
  assert [r.split("</td>")[0] for r in rows] == [
    '<td class="key">main:8080',
    '<td class="key">main:9443',
    '<td class="key">main:3478',
  ]
  main, console, stun = rows
  vias = re.findall(
    r'<span class="via">([^<]*)</span><a class="out" href="([^"]+)"', main
  )
  assert vias == [
    ("web", "https://kelso.example.test"),
    ("lan", "https://kelso.lan.test"),
    ("host port", "http://10.0.0.5:10001"),
  ]
  assert '<td class="mono">https</td>' in console and ">admin</span>" in console
  assert '<td class="mono">udp</td>' in stun and "&lt;i" in stun
  assert '<td class="links"></td>' in stun
  info = text.split("<h2>Info</h2>")[1].split("</section>")[0]
  assert "stun" not in info


def test_route_address_picks_one_address_per_route():
  from pages.apps import route_address

  host = {"host_url": "http://h:1"}
  assert route_address({**host, "published_url": "https://a"}) == "https://a"
  assert route_address({**host, "published_url": None}) == "http://h:1"
  assert route_address(host) == "http://h:1"
  assert route_address({"providers": [], "host_url": None}) is None


def test_port_rows_merge_routes_and_ports_and_skip_what_is_not_published():
  from pages.apps import port_rows

  rows = port_rows(
    {
      "routes": [
        {
          "name": "web",
          "unit": "u",
          "container_port": 80,
          "scheme": "http",
          "published_url": "https://a",
          "providers": [
            {"tag": "a", "url": "https://a"},
            {"tag": "b", "url": "https://b"},
          ],
          "host_url": "http://h:1",
        },
        {"name": "off", "unit": "u", "container_port": 81, "providers": []},
      ],
      "ports": [
        {
          "name": "dns",
          "unit": "u",
          "container_port": 53,
          "proto": "udp",
          "host_port": 53,
        },
        {
          "name": "idle",
          "unit": "u",
          "container_port": 54,
          "proto": "tcp",
          "host_port": None,
        },
      ],
    }
  )
  assert [(r["where"], r["proto"], r["name"]) for r in rows] == [
    ("u:80", "http", "web"),
    ("u:53", "udp", "dns"),
  ]
  assert rows[0]["links"] == [
    ("a", "https://a"),
    ("b", "https://b"),
    ("host port", "http://h:1"),
  ]
  assert rows[1]["links"] == []


def test_app_volumes_biggest_first(client, fake):
  text = client.get("/volumes").text
  table = text.split("<h2>App volumes</h2>")[1].split("<h2>")[0]
  sizes = re.findall(r'<td class="muted">([^<]*)</td>\s*<td class="act">', table)
  # 601653 B, 864 B, 0 B, then the one not measured yet.
  assert sizes == ["587.6 KB", "864.0 B", "0.0 B", ""]
  assert "<th>Backed Up?</th>" in table
  assert re.findall(r"<td>(yes|)</td>", table) == ["yes", "yes", "", "yes"]


def test_only_an_orphaned_volume_is_flagged_and_deletable(client, fake):
  table = client.get("/volumes").text.split("<h2>App volumes</h2>")[1].split("<h2>")[0]
  rows = table.split("<tr>")[2:]
  orphaned = [row for row in rows if "orphaned" in row]
  assert len(orphaned) == 1
  assert 'class="status attention"' in orphaned[0]
  assert 'value="delete-volume"' in orphaned[0]
  assert 'name="app_id" value="mealie"' in orphaned[0]
  assert not [row for row in rows if row not in orphaned and "delete-volume" in row]


def test_volume_disks_split_the_disk_into_volume_other_and_free(client, fake):
  text = client.get("/volumes").text
  section = text.split("<h2>Volume disks</h2>")[1].split("<h2>")[0]
  data, bulk = section.split("<tr>")[2:4]
  assert '<rect class="mine" x="0" width="25.0"' in data
  assert '<rect class="other" x="25.0" width="50.0"' in data
  assert "/dev/sda1" in data
  assert "path is missing" in bulk


def test_dev_mode_pauses_the_schedule_and_dev_apps_cannot_be_backed_up(
  client, fake, monkeypatch
):
  monkeypatch.setitem(fakekelsod.BACKUPS, "dev_mode", True)
  assert "Paused by dev_mode" in client.get("/backups").text
  monkeypatch.setitem(
    fakekelsod.APP_DETAIL, "lists", [*fakekelsod.APP_DETAIL["lists"], "dev"]
  )
  monkeypatch.setitem(
    fakekelsod.APP_DETAIL, "backup_note", "Development apps are skipped."
  )
  text = client.get("/apps/kelso-ui").text
  assert "Load the bundle without --dev" in text
  assert re.search(r'<button[^>]*disabled[^>]*data-verb="backup"', text)


def test_backups_page_shows_the_last_run_and_each_backup(client, fake):
  text = client.get("/backups").text
  assert "/mnt/nas/kelso" in text
  plain = re.sub(r"<[^>]+>", "", text)
  assert "3 daily, 2 weekly, 1 monthly, 5 manual" in plain
  assert "next 2026-09-24T03:00:00Z" in plain
  assert '<span class="status ok"><span class="mark"></span>ok</span>' in text
  assert '<span class="status danger"><span class="mark"></span>1 failed</span>' in text
  assert "last ok 2026-09-22T03:00:00Z" in plain
  assert "scheduled: mealie: " in plain
  assert "overdue" not in plain
  rows = text.split("<tbody>")[-1].split("<tr>")[1:]
  assert len(rows) == 2
  assert '"backup": "20260923-030000"' in rows[0] or "20260923-030000" in rows[0]


def test_backups_page_says_once_that_a_run_did_not_finish(client, fake, monkeypatch):
  cut = {**fakekelsod.BACKUPS["last_scheduled"], "finished": False, "failed": []}
  monkeypatch.setitem(fakekelsod.BACKUPS, "last_run", cut)
  monkeypatch.setitem(fakekelsod.BACKUPS, "last_scheduled", cut)
  monkeypatch.setitem(fakekelsod.BACKUPS, "scheduled_failures", ["it did not finish"])
  text = client.get("/backups").text
  last_run = text.split("Last run</td>")[1].split("</tr>")[0]
  assert '<span class="tag">scheduled</span>' in last_run
  assert "did not finish</span>" in last_run
  assert "it did not finish" not in text
  assert text.count("Kelso stopped before a run ended") == 1


def test_backups_page_marks_an_overdue_schedule(client, fake, monkeypatch):
  monkeypatch.setitem(fakekelsod.BACKUPS, "overdue", True)
  assert "overdue</span>" in client.get("/backups").text


def test_backups_page_says_why_they_cannot_run(client, fake, monkeypatch):
  from fakekelsod import BACKUPS, GET

  monkeypatch.setitem(
    GET, "/backups", {**BACKUPS, "problem": "backups/ links to nothing"}
  )
  text = client.get("/backups").text
  assert "Backups cannot run" in text
  assert "backups/ links to nothing" in text


def test_a_detached_run_says_why(client, fake):
  rows = client.get("/activity").text.split("<tr>")
  detached = next(row for row in rows if ">cmd<" in row)
  assert "detached" in detached
  assert "ran for longer than 5 minutes and kelso stopped monitoring" in detached


def test_activity_says_who_started_each_run(client, fake):
  rows = client.get("/activity").text.split("<tr>")
  backup = next(row for row in rows if ">backup<" in row)
  assert ">kelso_ui<" in backup
  # Recorded before `started_by` existed.
  older = next(row for row in rows if ">repo-update<" in row)
  assert '<td class="muted"></td>' in older


# An hour after the newest fixture run, so the last week holds them all.
@pytest.fixture
def late_september(monkeypatch):
  monkeypatch.setattr("timeline.time.time", lambda: 1790190000)


def test_activity_filters_by_app_and_keeps_kelso_runs_under_all(
  client, fake, late_september
):
  everything = client.get("/activity").text
  bar = everything.split('<form method="get" action="/activity"')[1].split("</form>")[0]
  assert '<option value="">all</option>' in bar
  assert "<option>immich</option>" in bar and "<option>kelso</option>" in bar
  assert ">repo-update<" in everything and ">restart<" in everything
  assert '<span class="mono">9</span> runs' in _track(everything, "Activity")
  assert '<div class="tracks" data-since="1789585200"' in everything
  assert "<span>7 days ago</span><span>now</span>" in everything
  assert 'src="/static/js/filters.js' in everything

  immich = client.get("/activity?app=immich").text
  assert "<option selected>immich</option>" in immich
  rows = immich.split("<tbody>")[-1].split("<tr>")[1:]
  assert [re.search(r'class="name">([^<]*)<', row)[1] for row in rows] == [
    "cron",
    "restart",
    "start",
  ]
  lane = _track(immich, "Activity")
  assert '<span class="mono">3</span> runs' in lane
  assert '<g class="share shown" data-share="immich"><rect' in lane
  assert 'class="tracks sharing"' in immich and 'data-share="immich"' in immich

  kelso = client.get("/activity?app=kelso").text
  assert kelso.split("<tbody>")[-1].count("<tr>") == 2
  assert '<g class="share shown" data-share="kelso">' in _track(kelso, "Activity")
  # Overview's name for runs that belong to no app is no app here.
  star = client.get("/activity?app=*").text
  assert "Nothing recorded for * yet." in star
  assert '<span class="mono">0</span> runs' in _track(star, "Activity")
  missing = client.get("/activity?app=mealie2").text
  assert "Nothing recorded for mealie2 yet." in missing
  assert "<option selected>mealie2</option>" in missing


@pytest.mark.parametrize(
  "path,fixture,key",
  [
    ("/activity?app=mealie", "/activity?limit=2000", "activity"),
    ("/backups?app=mealie", "/backups", "backups"),
  ],
)
def test_an_empty_list_has_no_timeline_or_filter(
  client, fake, monkeypatch, path, fixture, key
):
  monkeypatch.setitem(fakekelsod.GET, fixture, {**fakekelsod.GET[fixture], key: []})
  text = client.get(path).text
  assert 'class="tracks' not in text and '<form method="get"' not in text


def test_activity_lists_the_newest_hundred_and_marks_only_the_last_week(
  client, fake, monkeypatch
):
  run = fakekelsod.ACTIVITY["activity"][1]
  monkeypatch.setitem(fakekelsod.GET, "/activity?limit=2000", {"activity": [run] * 130})
  text = client.get("/activity").text
  assert "The newest 100 of 130" in text
  assert text.split("<tbody>")[-1].count("<tr>") == 100
  assert '<span class="mono">0</span> runs' in _track(text, "Activity")


def test_cron_page_puts_upcoming_runs_above_now_and_finished_ones_below(client, fake):
  table = client.get("/cron").text.split("<tbody>")[1].split("</tbody>")[0]
  above, below = table.split('<tr class="now-cursor">')
  assert above.index("jellyfin") < above.index("mealie")
  assert 'class="status ok"><span class="mark"></span>scheduled' in above
  assert 'class="status"><span class="mark"></span>disabled' in above
  assert "nightly" in below
  assert 'class="status ok"><span class="mark"></span>ok' in below
  assert "2.1s" in below


def test_app_page_order_and_one_address_per_route_in_the_info_box(client, fake):
  text = client.get("/apps/kelso-ui").text
  # visual-direction.md's order.
  headings = re.findall(r"<h2>([^<]+)</h2>", text)
  assert headings == [
    "Info",
    "Access card",
    "Configuration",
    "Connections",
    "Ports",
    "Commands",
    "Volumes",
    "Run units",
  ]
  assert '<details class="card fold-card" id="ports">' in text
  assert '<details class="card fold-card" id="volumes">' in text
  assert '<details class="card fold-card units" id="units">' in text
  info = text.split("<h2>Info</h2>")[1].split("</section>")[0]
  assert "One address per route" not in info
  rows = re.findall(
    r'<td class="key">([^<]+)</td><td><a class="out" href="([^"]+)"', info
  )
  assert rows == [
    ("main", "https://kelso.example.test"),
    ("console", "https://10.0.0.5:10002"),
  ]
  assert info.count("An admin route") == 1
  assert 'target="_blank"' in info


def test_app_header_names_its_status_containers_version_and_id(client, fake):
  text = client.get("/apps/kelso-ui").text
  bar = text.split('<header class="bar">')[1].split("</header>")[0]
  assert '<img class="app-icon" src="/icons/kelso-ui"' in bar
  assert '<span class="mono">1/1 containers · v0.6.0</span>' in bar
  assert '<div class="bar-actions"><span class="mono muted">kelso-ui</span>' in bar


def test_the_shell_button_is_a_link_for_one_unit_and_a_menu_for_several(
  client, fake, monkeypatch
):
  text = client.get("/apps/kelso-ui").text
  assert '<a class="btn ribbon" href="/apps/kelso-ui/shell?unit=main">' in text
  assert 'class="menu"' not in text

  units = [dict(u, state="running") for u in fakekelsod.APP_DETAIL["units"]]
  monkeypatch.setitem(fakekelsod.APP_DETAIL, "units", units)
  text = client.get("/apps/kelso-ui").text
  menu = text.split('<details class="menu">')[1].split("</details>")[0]
  assert "Shell ▾</span></summary>" in menu
  assert re.findall(r'href="([^"]+)"', menu) == [
    "/apps/kelso-ui/shell?unit=main",
    "/apps/kelso-ui/shell?unit=worker",
  ]

  stopped = [dict(u, state=None) for u in units]
  monkeypatch.setitem(fakekelsod.APP_DETAIL, "units", stopped)
  assert "/apps/kelso-ui/shell" not in client.get("/apps/kelso-ui").text


def test_app_environment_shows_the_manifest_and_what_it_resolves_to(client, fake):
  text = client.get("/apps/kelso-ui").text
  env = text.split("<h3>Environment</h3>")[1].split("</table>")[0]
  assert "<th>Variable</th><th>In the manifest</th><th>Value</th>" in env
  row = env.split('<td class="key">PASS</td>')[1].split("</tr>")[0]
  assert "${admin_pass}" in row
  assert "&lt;secret&gt;" in row


def _track(text, name):
  [track] = [
    t
    for t in text.split('<div class="track">')[1:]
    if t.lstrip().startswith(f'<div class="track-head"><h3>{name}</h3>')
  ]
  return track


def test_overview_offers_apps_to_a_host_that_runs_only_this_one(
  client, fake, monkeypatch
):
  assert "Start an app" not in client.get("/host").text

  only = [a for a in fakekelsod.APPS if a["state"] == "loaded"][:1]
  monkeypatch.setitem(fakekelsod.GET, "/apps", {"apps": only})
  text = client.get("/host").text
  card = text.split("<h2>Start an app</h2>")[1].split("</section>")[0]
  available = [
    b
    for c in fakekelsod.CATALOG["catalogs"]
    for b in c["apps"]
    if b["state"] == "available" and b.get("configured") is not None
  ]
  assert available
  assert card.count("<tr>") == len(available) + 1
  assert len(_job_buttons(card)) == len(available)


def test_overview_marks_when_kelso_did_things(client, fake):
  text = client.get("/host").text
  lane = _track(text, "Activity")
  assert '<span class="mono">4</span> runs' in lane
  # Three columns have runs: one plain, one that failed, one of only cron runs.
  total = lane.split('<g class="total">')[1].split("</g>")[0]
  assert re.findall(r"<rect( class=\"\w+\")? ", total) == [
    "",
    ' class="failed"',
    ' class="routine"',
  ]
  assert '<g class="share" data-share="immich"><rect x=' in lane
  assert '<g class="share" data-share="*"><rect class="failed"' in lane
  runs = json.loads(text.split('id="lane-runs">')[1].split("</script>")[0])
  assert [r["what"] for r in runs][:2] == ["restart", "cron tidy"]
  assert runs[2] == {
    "t": 1790184600,
    "ms": 60000,
    "share": "*",
    "name": "kelso",
    "what": "scheduled-backup",
    "status": "error",
    "by": "kelsod",
    "routine": False,
    "failed": True,
  }
  assert "<i" not in text.split('id="lane-runs">')[1].split("</script>")[0]
  assert 'src="/static/js/timeline.js' in text


def test_overview_marks_activity_only_up_to_a_day(client, fake):
  week = client.get("/host?span=week").text
  assert "<h3>Activity</h3>" not in week and 'id="lane-runs"' not in week
  assert "<h3>CPU</h3>" in week


def test_overview_graphs_cpu_and_memory_over_the_time_frame(client, fake):
  text = client.get("/host").text
  cpu, memory = _track(text, "CPU"), _track(text, "Memory")
  assert '<h3>CPU</h3><span class="card-note">6 CPUs</span>' in cpu
  assert '<span class="gauge-value">50%</span>' in cpu
  assert 'load <span class="mono">0.42  0.38  0.30</span>' in cpu
  # 1.6% at 214s into the hour, 50% at 514s and at 3550s, on a 600x100 box.
  assert '<polyline points="35.7,98.4 85.7,50.0 591.7,50.0"/>' in cpu
  assert 'low <span class="mono">2%</span>' in cpu
  assert 'peak <span class="mono">50%</span>' in cpu
  assert "<span>24 hours ago</span><span>now</span>" in text
  assert '<h3>Memory</h3><span class="card-note">8.0 GB</span>' in memory
  assert "no samples yet" in memory
  assert '<span class="gauge-value">38%</span>' in memory
  assert 'free <span class="mono">5.0 GB</span>' in memory


def test_overview_time_frame_is_a_tab(client, fake):
  day, week = client.get("/host").text, client.get("/host?span=week").text
  assert '<a href="/host" aria-current="page">Day</a>' in day
  assert '<a href="/host?span=week" aria-current="page">Week</a>' in week
  assert "<span>7 days ago</span>" in week
  assert '<a href="/host" aria-current="page">Day</a>' in (
    client.get("/host?span=forever").text
  )


def test_overview_past_a_week_draws_each_buckets_low_and_high(client, fake):
  month = client.get("/host?span=month").text
  cpu = _track(month, "CPU")
  assert '<polygon class="band" points="' in cpu
  assert 'low <span class="mono">10%</span>' in cpu
  assert 'peak <span class="mono">90%</span>' in cpu
  assert "<span>30 days ago</span>" in month
  assert 'class="band"' not in client.get("/host").text


def test_overview_past_a_week_still_says_what_is_used_now(client, fake):
  text = client.get("/host?span=year").text
  # The newest readings, not the last day's average of 40%.
  assert '<span class="gauge-value">50%</span>' in _track(text, "CPU")
  apps = text.split('id="usage"')[1]
  assert (
    '<td class="num mono">10.0%</td>' in apps and '<td class="num mono">14</td>' in apps
  )


def test_overview_graphs_each_disk(client, fake):
  disk = _track(client.get("/host").text, "Disk")
  assert '<h3>Disk</h3><span class="card-note">/, 2.0 TB</span>' in disk
  assert '<span class="gauge-value">50%</span>' in disk
  assert 'free <span class="mono">1.0 TB</span>' in disk
  assert '<g class="total"><polygon' in disk
  assert "Holds bulk, backups, &lt;i" in disk


def test_overview_leaves_out_a_disk_with_no_size(client, fake, monkeypatch):
  automount = {**fakekelsod.HOST["disks"][0], "total_bytes": 0, "used_bytes": 0}
  host = {**fakekelsod.HOST, "disks": [*fakekelsod.HOST["disks"], automount]}
  monkeypatch.setitem(fakekelsod.GET, "/host", host)
  assert client.get("/host").text.count("<h3>Disk</h3>") == 1


def test_overview_says_what_each_app_uses(client, fake):
  text = client.get("/host").text
  apps = text.split('id="usage"')[1].split("</section>")[0]
  immich, rest = re.findall(
    r'<tr data-share="([^"]*)" tabindex="0">(.*?)</tr>', apps, re.S
  )
  assert immich[0] == "immich" and 'href="/apps/immich"' in immich[1]
  # docker's 60% of one CPU is a tenth of six; 2 GB of memory; 512 GB on a disk.
  assert '<td class="num mono">10.0%</td>' in immich[1]
  assert '<td class="num mono">2.0 GB</td>' in immich[1]
  assert '<td class="num mono">512.0 GB</td>' in immich[1]
  assert '<td class="num mono">14</td>' in immich[1]
  # What the host uses that immich does not: 50% less 10%, 3 GB less 2, 1 TB less 512 GB.
  assert rest[0] == "*" and "Everything else" in rest[1] and "<a" not in rest[1]
  assert '<td class="num mono">40.0%</td>' in rest[1]
  assert '<td class="num mono">1.0 GB</td>' in rest[1]
  assert '<td class="num mono">512.0 GB</td>' in rest[1]
  assert rest[1].rstrip().endswith('<td class="num mono"></td>')
  foot = apps.split("<tfoot>")[1]
  assert '<td class="num mono">50%</td>' in foot
  assert '<td class="num mono">3.0 GB</td>' in foot
  assert '<td class="num mono">1.0 TB</td>' in foot
  assert 'processes <span class="mono">214</span>' in _track(text, "CPU")


def test_overview_draws_each_rows_share_in_every_graph(client, fake):
  text = client.get("/host").text
  cpu, memory, disk = (_track(text, name) for name in ("CPU", "Memory", "Disk"))
  # 1.2 of six CPUs in the 5 minutes from 250s into the hour, 0.6 in those from 3550s.
  assert '<g class="share" data-share="immich"><polygon points="' in cpu
  assert (
    'data-share="immich">Immich <span class="mono">10.0%</span> peak <span class="mono">20.0%</span>'
    in cpu
  )
  assert 'data-share="*">Everything else' in cpu
  assert 'data-share="immich">Immich <span class="mono">2.0 GB</span>' in memory
  assert 'data-share="immich">Immich <span class="mono">512.0 GB</span>' in disk
  assert 'src="/static/js/usage.js' in text


def test_overview_leads_with_what_needs_the_operator(client, fake, monkeypatch):
  text = client.get("/host").text
  assert (
    '<span class="status attention"><span class="mark"></span>2 need attention' in text
  )
  assert "<b>2 apps need attention.</b>" in text
  assert 'href="/apps?show=attention"' in text

  calm = [a for a in fakekelsod.APPS if a["app_id"] == "kelso-ui"]
  monkeypatch.setitem(fakekelsod.GET, "/apps", {"apps": calm})
  full = {**fakekelsod.HOST["disks"][0], "used_bytes": int(1.92 * 1024**4)}
  monkeypatch.setitem(fakekelsod.GET, "/host", {**fakekelsod.HOST, "disks": [full]})
  text = client.get("/host").text
  assert (
    '<span class="status danger"><span class="mark"></span>1 needs attention' in text
  )
  assert '<div class="notice error"><b>Disk / is 96% full.</b>' in text
  assert '<span class="gauge-value danger">96%</span>' in text

  monkeypatch.setitem(fakekelsod.GET, "/host", fakekelsod.HOST)
  text = client.get("/host").text
  assert '<span class="status ok"><span class="mark"></span>healthy' in text
  assert 'class="notice' not in text.split("<main>")[1].split("</main>")[0]


def test_overview_folds_the_apps_that_are_not_running(client, fake, monkeypatch):
  assert "data-fold" not in client.get("/host").text
  sizes = {
    f"volume_size_bytes/{app}/bulk/media": [{"t": 1790185500, "v": 1024**3}]
    for app in ("jellyfin", "kelso-ui")
  }
  body = {
    **fakekelsod.METRICS,
    "metrics": {**fakekelsod.METRICS["metrics"], **sizes},
    "latest": {**fakekelsod.METRICS["latest"], **{k: v[-1] for k, v in sizes.items()}},
  }
  monkeypatch.setitem(fakekelsod.GET, "/metrics?prefix=&hours=24", body)
  apps = client.get("/host").text.split('id="usage"')[1].split("</section>")[0]
  shown, folded = apps.split('<tbody id="usage-idle" hidden>')
  assert 'aria-controls="usage-idle">2 idle apps</button>' in shown
  assert '<td class="num mono">2.0 GB</td>' in shown.split("usage-fold")[1]
  assert 'data-share="immich"' in shown and 'data-share="jellyfin"' not in shown
  folded, rest = folded.split("</tbody>", 1)
  assert 'data-share="jellyfin"' in folded and 'data-share="kelso-ui"' in folded
  assert 'data-share="*"' in rest


def test_apps_and_the_host_overview_are_pages_of_their_own(client, fake):
  apps, host = client.get("/apps").text, client.get("/host").text
  assert "<h1>Loaded apps</h1>" in apps and 'class="tile' in apps
  assert 'class="gauge-value' not in apps
  assert "<h1>Overview</h1>" in host and 'class="tile' not in host
  assert 'role="tablist"' not in host


def test_an_app_row_shows_the_apps_own_icon(client, fake):
  assert (
    '<img class="app-icon" src="/icons/kelso-ui" alt="">' in client.get("/apps").text
  )
  assert '<img class="app-icon" src="/icons/kelso-ui" alt=""><h1>' in (
    client.get("/apps/kelso-ui").text
  )


def test_volume_roots_name_their_disk_by_mount_point(client, fake):
  text = client.get("/volumes").text
  assert '<td class="muted path grow" title="/dev/sda1 &lt;i' in text
  assert ">/</td>" in text


def _tiles(text):
  return {
    card.split('href="/apps/')[1].split('"')[0]: card
    for card in text.split('<article class="card tile">')[1:]
  }


def test_an_app_card_status_folds_in_needs_config(client, fake):
  cards = _tiles(client.get("/apps").text)
  assert 'class="status ok"><span class="mark"></span>healthy' in cards["kelso-ui"]
  assert 'class="status warning"><span class="mark"></span>degraded' in cards["immich"]
  assert (
    'class="status attention"><span class="mark"></span>needs config'
    in cards["jellyfin"]
  )
  assert 'class="status"><span class="mark"></span>stopped' in cards["mealie"]


def test_an_app_card_offers_an_update_on_its_version(client, fake):
  cards = _tiles(client.get("/apps").text)
  update = cards["immich"].split('<span class="tile-label">version</span>')[1]
  assert update.startswith(' <button type="button" class="job-open tile-update"')
  assert 'data-action="Update"' in update
  assert 'data-verb="update"' in update and ">3.1.0 → 3.2.0</button>" in update
  assert 'data-verb="update"' not in cards["kelso-ui"]
  assert '<span class="mono">0.6.0</span>' in cards["kelso-ui"]


def test_an_app_card_says_when_a_restart_is_required(client, fake, monkeypatch):
  (ui,) = [a for a in fakekelsod.APPS if a["app_id"] == "kelso-ui"]
  assert ">restart required</button>" not in client.get("/apps").text
  monkeypatch.setitem(ui, "lists", [*ui["lists"], "attention", "needs_restart"])
  cards = _tiles(client.get("/apps").text)
  note = (
    cards["kelso-ui"].split(">restart required</button>")[0].rsplit("<button", 1)[1]
  )
  assert 'class="job-open tile-update"' in note
  assert 'data-action="Restart"' in note and 'data-verb="restart"' in note
  assert ">restart required</button>" not in cards["immich"]


def test_an_app_card_offers_a_newer_image_and_needs_attention(
  client, fake, monkeypatch
):
  (ui,) = [a for a in fakekelsod.APPS if a["app_id"] == "kelso-ui"]
  newer = {
    **ui,
    "newer_images": [f"ghcr.io/example/ui:latest{EVIL}"],
    "lists": [*ui["lists"], "attention", "updateable"],
  }
  monkeypatch.setitem(fakekelsod.GET, "/apps", {"apps": [newer]})
  text = client.get("/apps").text
  update = _tiles(text)["kelso-ui"].split('<span class="tile-label">version</span>')[1]
  assert 'data-action="Update"' in update
  assert 'data-verb="update"' in update and ">0.6.0 → newer image</button>" in update
  assert "1 need" in text.split('<nav class="side"')[1].split("</nav>")[0]


def test_an_app_card_states_its_facts(client, fake):
  cards = _tiles(client.get("/apps").text)
  assert 'units</span> <span class="mono">3/4</span>' in cards["immich"]
  assert 'units</span> <span class="mono">0/1</span>' in cards["jellyfin"]
  assert 'volumes</span> <span class="mono">3</span>' in cards["immich"]
  assert '<p class="tile-desc">Photos &lt;i' in cards["immich"]


def test_failed_publication_keeps_the_host_link_and_explains_why(
  client, fake, monkeypatch
):
  for app in (fakekelsod.APP_DETAIL, fakekelsod.APPS[0]):
    monkeypatch.setitem(app, "publication_error", "no answer.")
    monkeypatch.setitem(app["routes"][0], "published_url", None)
  card = _tiles(client.get("/apps").text)["kelso-ui"]
  assert "Route publication failed" in card
  detail = client.get("/apps/kelso-ui").text
  assert "no answer. After fixing the problem, use Restart" in detail
  assert "kelso start kelso-ui" in detail
  assert 'href="http://10.0.0.5:10001"' in detail
  for page in (card, detail):
    assert 'href="https://kelso.example.test"' not in page
    assert 'href="https://kelso.lan.test"' not in page


def test_an_app_card_foot_links_its_main_address(client, fake):
  cards = _tiles(client.get("/apps").text)
  assert 'href="https://kelso.example.test" target="_blank"' in cards["kelso-ui"]
  assert ">kelso.example.test<svg" in cards["kelso-ui"]
  assert '<span class="tile-note">+2 routes</span>' in cards["kelso-ui"]
  assert 'href="http://10.0.0.5:2283"' in cards["immich"]
  assert "+1 route<" in cards["immich"]
  assert '<span class="tile-note">Fix 2 issues to start</span>' in cards["jellyfin"]
  assert '<span class="tile-note">Not running</span>' in cards["mealie"]


def test_an_app_card_offers_logs_shell_and_start_or_stop(client, fake):
  cards = _tiles(client.get("/apps").text)
  running, stopped = cards["kelso-ui"], cards["jellyfin"]
  assert 'href="/apps/kelso-ui/logs" title="Logs"' in running
  assert 'href="/apps/kelso-ui/shell" title="Shell"' in running
  assert 'data-verb="stop"' in running and 'data-verb="start"' not in running
  assert 'href="/apps/jellyfin/shell"' not in stopped
  assert 'data-verb="start"' in stopped and 'data-verb="stop"' not in stopped


@pytest.mark.parametrize(
  "show, apps",
  [
    ("", ["immich", "jellyfin", "kelso-ui", "mealie"]),
    ("apps", ["immich", "jellyfin", "kelso-ui"]),
    ("services", ["mealie"]),
    ("running", ["immich", "kelso-ui"]),
    # Stopped with `kelso stop`; jellyfin is merely down.
    ("stopped", ["mealie"]),
    ("attention", ["immich", "jellyfin"]),
    ("nonsense", ["immich", "jellyfin", "kelso-ui", "mealie"]),
  ],
)
def test_the_apps_tabs_are_kelso_list_filters(client, fake, show, apps):
  text = client.get(f"/apps?show={show}").text
  assert list(_tiles(text)) == apps
  tabs = text.split('<nav class="linetabs"')[1].split("</nav>")[0]
  assert re.findall(r'>([\w ]+) <span class="mono">(\d+)</span>', tabs) == [
    ("All", "4"),
    ("Apps", "3"),
    ("Services", "1"),
    ("Running", "2"),
    ("Stopped", "1"),
    ("Needs attention", "2"),
  ]
  selected = re.findall(r'<a href="([^"]+)" aria-current="page">', tabs)
  tabbed = ("apps", "services", "running", "stopped", "attention")
  assert selected == [f"/apps?show={show}" if show in tabbed else "/apps"]


@pytest.mark.parametrize("says", ["down", "stopped", "failed"])
def test_a_card_tells_stopped_down_and_failed_apart(client, fake, monkeypatch, says):
  (immich,) = [a for a in fakekelsod.APPS if a["app_id"] == "immich"]
  idle = {
    **immich,
    "status": says,
    "containers": {"running": 0, "total": 0},
    "lists": ["all", "apps"],
  }
  monkeypatch.setitem(fakekelsod.GET, "/apps", {"apps": [idle]})

  head = _tiles(client.get("/apps").text)["immich"].split('class="tile-main"')[1]

  assert f"</span>{says}</span>" in head.split("</div>")[1]


def test_stopping_this_app_warns_that_the_page_goes_with_it(client, fake, monkeypatch):
  import web

  monkeypatch.setattr(web, "SELF_ID", "kelso-ui")
  warning = "stop the web interface you're currently using"
  text = client.get("/apps/kelso-ui").text
  assert text.count(warning) == 3, "stop, restart and reload"
  assert warning not in client.get("/apps/mealie").text
  assert client.get("/apps").text.count(warning) == 1


def test_an_empty_filter_says_so(client, fake, monkeypatch):
  calm = [a for a in fakekelsod.APPS if a["app_id"] == "kelso-ui"]
  monkeypatch.setitem(fakekelsod.GET, "/apps", {"apps": calm})
  assert "Nothing needs attention." in client.get("/apps?show=attention").text


def test_no_apps_is_one_card_pointing_at_repos(client, fake, monkeypatch):
  monkeypatch.setitem(fakekelsod.GET, "/apps", {"apps": []})
  text = client.get("/apps").text
  assert 'No apps loaded yet. Pick one from <a href="/catalog">Repos</a>' in text
  assert "linetabs" not in text and "card tile" not in text


def test_catalog_marks_a_bundle_that_does_not_parse(client, fake):
  page = client.get("/catalog").text
  assert 'title="manifest broken.klso/manifest.toml: not valid TOML"' in page


@pytest.mark.parametrize(
  ("name", "notice"),
  [
    ("needs_restart", "Restart to apply configuration changes."),
    ("needs_reload", "The repo manifest has changed."),
    ("exited", "Its units exited outside Kelso."),
  ],
)
def test_app_page_gives_a_notice_for_each_list_it_is_in(
  client, fake, monkeypatch, name, notice
):
  from fakekelsod import APP_DETAIL, GET

  rest = [n for n in APP_DETAIL["lists"] if n != name]
  monkeypatch.setitem(GET, "/apps/kelso-ui", {**APP_DETAIL, "lists": [*rest, name]})
  assert notice in client.get("/apps/kelso-ui").text

  monkeypatch.setitem(GET, "/apps/kelso-ui", {**APP_DETAIL, "lists": rest})
  assert notice not in client.get("/apps/kelso-ui").text


def test_a_bulk_volume_backup_is_a_checkbox(client, fake):
  text = client.get("/apps/kelso-ui").text
  row = next(r for r in text.split("<tr>") if "backup.movies" in r)
  # Unchecked posts the hidden "off" alone; checked posts "on" after it.
  assert row.index('type="hidden" name="set.backup.movies" value="off"') < row.index(
    'type="checkbox" name="set.backup.movies" value="on" checked'
  )


@pytest.mark.parametrize("value", ["//evil.test", "/\\evil.test", "/\t/evil.test", "x"])
def test_sign_in_next_stays_on_this_server(value):
  from pages import session

  assert session.safe_next(value) == "/"


def test_app_volumes_say_their_access_in_a_column(client, fake):
  text = client.get("/apps/kelso-ui").text
  assert "read-only" not in text
  volumes = text.split("<h2>Volumes</h2>")[1].split("</table>")[0]
  assert "<th>Access</th>" in volumes
  rows = volumes.split("<tr>")[2:]
  assert '<td class="muted">read</td>' in rows[0]
  assert '<td class="muted">read/write</td>' in rows[1]


def test_a_page_reached_from_another_has_a_back_arrow(client, fake):
  assert '<a class="back" href="/apps"' in client.get("/apps/kelso-ui").text
  for path in ("/logs", "/shell", "/manifest"):
    assert '<a class="back" href="/apps/kelso-ui"' in (
      client.get(f"/apps/kelso-ui{path}").text
    )
  assert '<a class="back" href="/routes"' in client.get("/routes/new").text
  assert '<a class="back" href="/volumes"' in client.get("/volumes/new").text
  assert 'class="back"' not in client.get("/volumes").text


def _sign_in_rows(client, monkeypatch, main=(), console=(), access=()):
  routes = [
    r | {"sign_in": list({"main": main, "console": console}.get(r["name"], ()))}
    for r in fakekelsod.APP_DETAIL["routes"]
  ]
  monkeypatch.setitem(fakekelsod.APP_DETAIL, "routes", routes)
  monkeypatch.setitem(
    fakekelsod.APP_DETAIL, "access", [*fakekelsod.APP_DETAIL["access"], *access]
  )
  text = client.get("/apps/kelso-ui").text
  info = text.split("<h2>Info</h2>")[1].split("</section>")[0]
  rows = {r.split("</td>")[0]: r for r in info.split('<tr><td class="key">')[1:]}
  card = text.split("<h2>Access card</h2>")[1].split("</section>")[0]
  return rows, card


GRAY = '<span class="status"><span class="mark"></span>Sign in not supported'


def test_sign_in_is_one_status_per_route_on_the_info_card(client, fake, monkeypatch):
  assert client.get("/apps/kelso-ui").text.count(GRAY) == 2
  rows, _ = _sign_in_rows(
    client,
    monkeypatch,
    main=["web", "client", "login_paths", "open_paths"],
    console=["client"],
  )
  full = (
    "This route supports:\n- signing in with linked accounts via web\n"
    "- API clients with a token the app accepts\n"
    "- the app&#39;s own sign-in paths, rate-limited by the gateway"
  )
  assert f'class="status ok" title="{full}"' in rows["main"]
  only_client = "This route supports:\n- API clients with a token the app accepts"
  assert f'class="status ok" title="{only_client}"' in rows["console"]


def test_paths_past_the_gateway_alone_are_not_sign_in_support(
  client, fake, monkeypatch
):
  rows, _ = _sign_in_rows(client, monkeypatch, main=["login_paths", "open_paths"])
  assert 'class="status ok"' not in rows["main"]
  skips = 'title="Some of its paths skip gateway sign-in. See the Access card."'
  assert f'<span class="status" {skips}>' in rows["main"]
  assert "Sign in not supported" in rows["main"] and GRAY in rows["console"]


def test_the_access_card_folds_ways_past_gateway_sign_in_into_one_item(
  client, fake, monkeypatch
):
  def item(level, summary, *source):
    return {
      "category": "Sign-in",
      "level": level,
      "summary": summary,
      "details": [],
      "source": ["sign_in", *source],
    }

  access = [
    item("caution", "open without gateway sign-in: /public", "admin", "open_paths"),
    item("caution", "a gateway lets through a token", "admin", "check"),
    item("info", "kind header — a gateway names the app account", "main"),
  ]
  _, card = _sign_in_rows(client, monkeypatch, access=access)
  assert card.count('<span class="access-cat">Sign-in</span>') == 1
  assert "Some requests skip gateway sign-in" in card
  # admin has no address, so the card is the only place its paths show.
  assert "open without gateway sign-in: /public" in card
  assert "a gateway lets through a token" in card
  assert "kind header" not in card and "Host access" in card


def test_a_proxied_app_lists_its_connections(client, fake):
  text = client.get("/apps/kelso-ui").text
  access = text.split("<h2>Access card</h2>")[1].split("</section>")[0]
  assert "The manifest asks for network" in access and "overridden to" in access
  assert 'data-net-src="/apps/kelso-ui/net.json"' in text
  assert 'id="net-data"' in text and "js/net.js" in text
  assert client.get("/apps/kelso-ui/net.json").json()["rows"][1]["waiting"] is True


def test_an_open_app_has_no_table(client, fake, monkeypatch):
  fields = [
    {**f, "value": "open"} if f["name"] == "network.mode" else f
    for f in fakekelsod.APP_CONFIG["fields"]
  ]
  monkeypatch.setitem(
    fakekelsod.GET,
    "/apps/kelso-ui/config-request",
    {**fakekelsod.APP_CONFIG, "fields": fields},
  )
  text = client.get("/apps/kelso-ui").text
  assert "<h2>Connections</h2>" not in text and "<h2>Network</h2>" not in text
  assert "data-net-src" not in text and "js/net.js" not in text


def test_a_labelled_choice_shows_its_label_and_picks_the_default_when_unset(
  client, fake
):
  text = client.get("/apps/kelso-ui").text
  assert '<option value="network">network: gateways, proxies, tunnels</option>' in text
  assert '<option value="app" selected>app (default)</option>' in text


def test_remove_is_disabled_while_the_app_runs(client, fake):
  text = client.get("/apps/kelso-ui").text
  remove = next(b for b in _job_buttons(text) if b["title"].startswith("Remove"))
  choices = [c["label"] for c in remove["choices"]]
  assert choices == ["Clear temp and logs", "Reset data", "Delete everything"]
  assert not any(c.get("disabled") for c in remove["choices"])
  button = re.search(r'<button[^>]*data-title="Remove[^>]*>', text).group(0)
  assert " disabled" in button and 'title="Stop it first"' in button
  backup = re.search(r'<button[^>]*data-title="Back up[^>]*>', text).group(0)
  assert " disabled" not in backup


def test_a_manifest_that_is_not_toml_is_shown_as_written(client, fake, monkeypatch):
  monkeypatch.setitem(fakekelsod.APP_DETAIL, "manifest_text", f"[app\n{EVIL}")
  text = client.get("/apps/kelso-ui/manifest").text
  notice = text.index("Not valid TOML, so shown as written.")
  assert notice < text.index('<pre class="manifest">[app\n&lt;i data-evil')


def test_settings_shows_kelsos_config_to_read(client, fake):
  text = client.get("/settings").text
  card = text.split("<h2>Kelso config</h2>")[1]
  assert "$kelso/config.toml" in card and "<form" not in card
  assert '<span class="toml-h">repo.staples</span>' in card
  assert '<span class="toml-c"># &lt;i data-evil' in card


def test_the_manifest_page_shows_the_loaded_text(client, fake):
  text = client.get("/apps/kelso-ui/manifest").text
  assert '<pre class="manifest toml">' in text
  assert '<span class="toml-c"># &lt;i data-evil' in text
  assert '<span class="toml-mark caution" title="media: ' in text
  assert "$kelso/var/run/kelso-ui/app_bundle/manifest.toml" in text
  assert '<a class="btn ribbon" href="/apps/kelso-ui/manifest">' in (
    client.get("/apps/kelso-ui").text
  )


def test_a_job_runs_in_a_dialog_over_the_page_that_started_it(client, fake):
  text = client.get("/activity").text
  assert '<dialog id="job-dialog"' in text and '<dialog id="ask-dialog"' in text
  assert '<button type="button" class="job-open icon" title="Output"' in text
  assert 'data-log="' in text
  dialog = text.split('<dialog id="job-dialog"')[1].split("</dialog>")[0]
  assert 'id="job-state" role="status" hidden' in dialog
  assert (
    '<details class="job-fold" id="job-fold" hidden><summary>Output</summary>' in dialog
  )
  new = client.get("/volumes/new").text
  assert '<a class="btn" href="/volumes">Cancel</a>' in new
  assert "data-close" not in new and "data-dialog" not in client.get("/routes").text
  for gone in ("/job", "/job/x.log", "/done", "/desktop/icons"):
    assert client.get(gone).status_code == 404, gone


def test_the_app_page_keeps_its_many_verbs_in_a_toolbar(client, fake):
  text = client.get("/apps/kelso-ui").text
  toolbar = text.split('<div class="toolbar" role="toolbar">')[1].split("</div>")[0]
  labels = re.findall(r"</svg><span>([^<>]+)</span>", toolbar)
  assert [label.strip() for label in labels] == [
    "Logs",
    "Shell",
    "Manifest",
    "Stop",
    "Restart",
    "Reload",
    "Back up",
    "Restore",
    "Remove…",
  ]
  assert 'class="job-open ribbon tone-stop"' in toolbar
  assert 'class="job-open ribbon danger"' in toolbar
  assert 'data-action="Remove"' in toolbar


def test_list_pages_put_their_verbs_in_a_ribbon(client, fake):
  for path, labels in (
    ("/apps", ["Start all", "Load app…"]),
    ("/catalog", ["Add repo"]),
    ("/routes", ["New gateway provider"]),
    ("/host/cleanup", ["Clean unused", "Clean temp &amp; logs"]),
    ("/volumes", ["New host volume"]),
  ):
    text = client.get(path).text
    toolbar = text.split('<div class="toolbar" role="toolbar">')[1].split("</div>")[0]
    assert re.findall(r"</svg><span>([^<>]+)</span>", toolbar) == labels, path


def test_an_unpicked_select_has_a_placeholder_it_cannot_go_back_to(
  client, fake, monkeypatch
):
  fields = [
    *fakekelsod.APP_CONFIG["fields"],
    fakekelsod._field("flavor", choices=["a", "b"]),
  ]
  monkeypatch.setitem(fakekelsod.APP_CONFIG, "fields", fields)
  text = client.get("/apps/kelso-ui").text
  flavor = text.split('name="set.flavor"')[1].split("</select>")[0]
  assert '<option value="" disabled selected hidden>choose one</option>' in flavor
  assert " selected>" not in flavor.split("</option>", 1)[1]


def test_an_app_with_no_commands_has_no_commands_card(client, fake, monkeypatch):
  monkeypatch.setitem(fakekelsod.APP_DETAIL, "commands", [])
  assert "<h2>Commands</h2>" not in client.get("/apps/kelso-ui").text


def test_the_volumes_card_says_where_each_unit_mounts_a_volume(client, fake):
  text = client.get("/apps/kelso-ui").text
  card = text.split("<h2>Volumes</h2>")[1].split("</details>")[0]
  assert "<th>Mounted at</th>" in card and "<th>Description</th>" in card
  rows = {
    r.split("</td>")[0].removeprefix('<td class="key">'): r
    for r in card.split("<tr>")[2:]
  }
  assert "<div>main:/app</div>" in rows["ui"] and "&lt;i" in rows["ui"]
  assert "<div>main:/tls</div>" in rows["tls"]
  assert "not bound" in rows["conn"]
  assert "<th>Backed Up?</th>" in card
  assert '<td title="Loaded bundle">yes</td>' in rows["ui"]
  assert ">yes<" not in rows["media"] and "Host folder" in rows["media"]
  assert ">yes<" not in rows["tls"]
  assert fakekelsod.APP_DETAIL["backup_note"] in card
  units = text.split('id="units">')[1].split("</details>")[0]
  assert "<h3>Volumes</h3>" not in units


def test_cleanup_has_one_button_for_each_half(client, fake):
  text = client.get("/host/cleanup").text
  unused, temp = _job_buttons(text)
  assert (unused["verb"], unused["args"]) == ("cleanup", {})
  assert (temp["verb"], temp["args"]) == ("cleanup", {"temp": "yes"})
  assert "Running apps cannot have their temp and log folders cleaned" in text
  assert "3.8 MB" in text and "running</span>" in text


def test_commands_say_when_cron_runs_them(client, fake):
  text = client.get("/apps/kelso-ui").text
  assert "daily at 03:00</a>" in text
  assert "disabled</span>" in text


def test_kelso_cron_offers_to_run_each_builtin(client, fake):
  verbs = [
    b["verb"] for b in _job_buttons(client.get("/cron/kelso").text) if "verb" in b
  ]
  assert verbs == ["host-metrics", "image-check", "scheduled-backup"]


def test_cron_offers_a_toggle_but_no_run_for_each_app_job(client, fake):
  text = client.get("/cron").text
  assert not [b for b in _job_buttons(text) if "verb" in b]
  assert text.count('aria-checked="true"') == 1
  assert text.count('aria-checked="false"') == 1


def test_kelso_cron_marks_a_disabled_builtin(client, fake):
  text = client.get("/cron/kelso").text
  assert text.count('aria-checked="false"') == 1
  assert text.count('aria-checked="true"') == 1
  assert "disabled</span>" in text and "not scheduled</span>" in text


def test_manifest_preview_uses_the_selected_source(client, fake):
  from fakekelsod import MANIFEST_DIFF

  for path, target in [
    ("/apps/kelso-ui", "kelso-ui"),
    ("/catalog/examples/kelso-ui", "kelso-ui@examples"),
    ("/catalog", "kelso-ui@examples"),
  ]:
    text = client.get(path).text
    assert "View changes" in text
    assert re.search(r'data-preview="1"[^>]*data-verb=""', text)
    assert re.search(r'data-preview="1"[^>]*data-verb="load"', text)
    assert any(
      not b["verb"] and b["args"].get("app") == target for b in _job_buttons(text)
    )
    response = client.get(f"/apps/{target}/diff.json")
    assert response.json() == MANIFEST_DIFF
    assert "no-store" in response.headers["cache-control"]
  assert re.search(r'data-preview="1"[^>]*data-verb="update"', client.get("/apps").text)


def test_backups_filter_and_restore_preview_ui(client, fake, late_september):
  from fakekelsod import RESTORE_PREVIEW

  app_page = client.get("/apps/kelso-ui").text
  assert 'href="/backups?app=kelso-ui"' in app_page

  all_page = client.get("/backups").text
  bar = all_page.split('<form method="get" action="/backups"')[1].split("</form>")[0]
  assert "<option>kelso-ui</option>" in bar
  assert "tls, settings" in all_page
  assert "unloaded" in all_page
  assert 'class="tag"' in all_page and "undo</span>" in all_page
  assert re.search(r'data-preview="restore"[^>]*data-verb="restore"', all_page)

  filtered = client.get("/backups?app=kelso-ui").text
  rows = filtered.split("<tbody>")[-1].split("<tr>")[1:]
  assert len(rows) == 1
  assert "20260923-030000" in rows[0]
  assert 'href="/apps/kelso-ui"' in filtered

  assert '<span class="mono">2</span> backups' in _track(all_page, "Backups")
  lane = _track(filtered, "Backups")
  assert '<span class="mono">1</span> backup<' in lane
  assert '<g class="share shown" data-share="kelso-ui"><rect' in lane
  marks = json.loads(filtered.split('id="lane-runs">')[1].split("</script>")[0])
  assert marks[1] == {
    "t": 1790132400,
    "share": "kelso-ui",
    "name": "kelso-ui",
    "what": "scheduled",
    "status": "47.1 KB",
    "routine": False,
    "failed": False,
  }

  empty = client.get("/backups?app=mealie").text
  assert "No backups of mealie yet." in empty

  response = client.get("/backups/kelso-ui/20260923-030000/preview.json")
  assert response.status_code == 200
  assert response.json() == RESTORE_PREVIEW
  assert "no-store" in response.headers["cache-control"]

  # Encoded slashes in path params stay quoted instead of traversing kelsod routes.
  fake.gets.clear()
  client.get("/backups/a%2Fb/c%2Fd/preview.json")
  assert all("/backups/a/b" not in path for path in fake.gets)

  fake.fail = "preview down"
  failed = client.get("/backups/kelso-ui/20260923-030000/preview.json")
  assert failed.status_code == 502
  assert failed.json() == {"error": "preview down"}
