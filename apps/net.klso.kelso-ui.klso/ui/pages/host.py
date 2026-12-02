from datetime import datetime
from urllib.parse import quote

from api import api, where
from fastapi import APIRouter
from status import needs_attention, percent
from web import PageDep, fmt_size

router = APIRouter()

# A history graph's box, in SVG units: time across, 0-100% up. CSS sizes it.
GRAPH_W, GRAPH_H = 600, 100

# ?span=<key>: its tab label, the hours it covers, and how the graph names its
# left edge.
SPANS = {
  "hour": ("Hour", 1, "1 hour ago"),
  "day": ("Day", 24, "24 hours ago"),
  "week": ("Week", 168, "7 days ago"),
  "month": ("Month", 720, "30 days ago"),
  "year": ("Year", 8760, "1 year ago"),
}

# Percent full at which a meter asks for the operator, and at which it is
# failing.
DISK_LEVELS = (85, 95)
MEMORY_LEVELS = (90, 97)

# The Apps table's row for what no app accounts for. Not a valid app id.
REST = "*"

CPU, MEMORY = "host_cpu_used_ratio", "host_mem_used_ratio"

# The activity lane: how many columns it sorts runs into, its height in SVG
# units, and the longest time frame it is drawn for. kelsod keeps its newest
# 2000 runs, which a busy host fills in days.
LANE_COLUMNS, LANE_H, LANE_HOURS, LANE_RUNS = 120, 10, 24, 2000
FAILED = {"error", "failed", "killed"}


@router.get("/host")
def overview(page: PageDep, span: str = "day"):
  span = span if span in SPANS else "day"
  _, hours, span_start = SPANS[span]
  host = api("/host")
  apps = [a for a in api("/apps").get("apps", []) if a.get("state") == "loaded"]
  body = api(f"/metrics?prefix=&hours={hours}")
  metrics = body.get("metrics") or {}
  since, until = body["since"], body["until"]
  cpus, memory_bytes = host["cpus"], host["memory_bytes"]
  # How far apart kelsod's points are: readings for a week, then hours, then days.
  step = 300 if hours <= 168 else 3600 if hours <= 744 else 86400
  disk_step = max(step, 3600)
  # What a thing uses now is its newest reading, which a span of hourly or
  # daily averages does not hold.
  newest = body if hours <= 168 else api("/metrics?prefix=&hours=1")
  readings = newest.get("metrics") or {}

  def history(gauge):
    return _history(metrics.get(gauge) or [], since, until)

  def buckets(gauge, every=step, source=metrics):
    return _buckets(source.get(gauge) or [], every)

  cpu_now = _history(readings.get(CPU) or [], newest["since"], newest["until"])["last"]
  memory_now = percent(host["memory_used_bytes"], memory_bytes)
  swap = history("host_swap_used_ratio")
  load = host.get("load") or []
  disks = [
    {
      "mount": d["mountpoint"],
      "device": d["device"],
      "gauge": d["gauge"],
      "holds": d["holds"],
      "total": d["total_bytes"],
      "used": d["used_bytes"],
      "free": d["total_bytes"] - d["used_bytes"],
      "full": percent(d["used_bytes"], d["total_bytes"]),
      "level": _level(percent(d["used_bytes"], d["total_bytes"]), DISK_LEVELS),
    }
    # A mount with no size (an automounter's) has nothing to graph.
    for d in host["disks"]
    if d["total_bytes"]
  ]
  disk_bytes = sum(d["total"] for d in disks)
  disk_gauges = {d["gauge"] for d in disks}

  # Each graph: what it totals, as shares of the host by time bucket, how a
  # share reads as a figure, and how far apart its points are.
  graphs = [
    (CPU, buckets(CPU), lambda v: f"{v * 100:.1f}%", step),
    (MEMORY, buckets(MEMORY), _sized(memory_bytes), step),
    *(
      (d["gauge"], buckets(d["gauge"], disk_step), _sized(d["total"]), disk_step)
      for d in disks
    ),
  ]

  def app_shares(app_id, source=metrics, every=step, disk_every=disk_step):
    """One app's share of each graph's total, by time bucket."""
    shares = {
      # docker counts one busy CPU as 1.0; the host's graph counts all of them.
      CPU: _scaled(buckets(f"cpu_used_ratio/{app_id}", every, source), cpus),
      MEMORY: _scaled(buckets(f"mem_used_bytes/{app_id}", every, source), memory_bytes),
    }
    for d in disks:
      volumes = [
        buckets(key, disk_every, source)
        for key in source
        if key.startswith(f"volume_size_bytes/{app_id}/") and _on(key, d["holds"])
      ]
      shares[d["gauge"]] = _scaled(_summed(volumes), d["total"])
    return shares

  def row(row_id, name, shares, href=""):
    latest = app_shares(row_id, readings, 300, 3600)
    now = {
      key: _latest(latest[key], newest["until"], 3600 if key in disk_gauges else 300)
      for key in latest
    }
    on_disk = [
      now[d["gauge"]] * d["total"] for d in disks if now[d["gauge"]] is not None
    ]
    return {
      "id": row_id,
      "name": name,
      "href": href,
      "shares": shares,
      "cpu": None if now[CPU] is None else round(now[CPU] * 100, 1),
      "memory": None if now[MEMORY] is None else now[MEMORY] * memory_bytes,
      "memory_share": None if now[MEMORY] is None else round(now[MEMORY] * 100, 1),
      "disk": sum(on_disk) if on_disk else None,
      "processes": _count(
        _latest(buckets(f"process_count/{row_id}", 300, readings), newest["until"], 300)
      ),
      "disk_share": _share(sum(on_disk), disk_bytes)
      if on_disk and disk_bytes
      else None,
    }

  rows = [
    row(
      a["app_id"],
      a.get("display_name") or a["app_id"],
      app_shares(a["app_id"]),
      f"/apps/{quote(a['app_id'])}",
    )
    for a in apps
  ]
  # An app with nothing recorded, now or in this time frame, has no row.
  usage = [
    u
    for u in rows
    if any(u["shares"].values())
    or any(u[k] is not None for k in ("cpu", "memory", "disk", "processes"))
  ]
  usage.sort(key=lambda u: (-(u["cpu"] or 0), -(u["memory"] or 0), -(u["disk"] or 0)))
  # What the host uses that no app accounts for: the system, kelso itself, and
  # anything kelso does not run.
  rest = row(
    REST,
    "Everything else",
    {
      key: _minus(total, _summed([u["shares"].get(key) or {} for u in usage]))
      for key, total, _, _ in graphs
    },
  )
  # Its figures are the host's as it is now, less the apps'.
  total = {
    "cpu": cpu_now,
    "memory": host["memory_used_bytes"],
    "disk": sum(d["used"] for d in disks),
    # None from a kelsod that does not count them yet.
    "processes": host.get("processes"),
  }
  for key, whole in (
    ("cpu", 100),
    ("memory", memory_bytes),
    ("disk", disk_bytes),
    ("processes", None),
  ):
    left = None
    if total[key] is not None:
      left = max(total[key] - sum(u[key] or 0 for u in usage), 0)
    rest[key] = round(left, 1) if key == "cpu" and left is not None else left
    if key in ("memory", "disk"):
      rest[f"{key}_share"] = _share(left, whole) if left is not None and whole else None

  def gauge(name, note, key, now, level, facts, holds=""):
    _, _, figure, _ = next(g for g in graphs if g[0] == key)
    return {
      "name": name,
      "note": note,
      "now": now,
      "level": level,
      "facts": facts,
      "holds": holds,
      "history": history(key),
      "shares": [
        (u["id"], u["name"], plotted)
        for u in [*usage, rest]
        if (plotted := _plot(u["shares"].get(key) or {}, since, until, figure))
      ],
    }

  gauges = [
    gauge(
      "CPU",
      f"{cpus} CPUs",
      CPU,
      cpu_now,
      "",
      [("load", "  ".join(f"{n:.2f}" for n in load))] if load else [],
    ),
    gauge(
      "Memory",
      fmt_size(memory_bytes),
      MEMORY,
      memory_now,
      _level(memory_now, MEMORY_LEVELS),
      [
        ("used", fmt_size(host["memory_used_bytes"])),
        ("free", fmt_size(memory_bytes - host["memory_used_bytes"])),
        *([("swap", f"{swap['last']}%")] if swap["last"] is not None else []),
      ],
    ),
    *(
      gauge(
        "Disk",
        f"{d['mount']}, {fmt_size(d['total'])}",
        d["gauge"],
        d["full"],
        d["level"],
        [("used", fmt_size(d["used"])), ("free", fmt_size(d["free"]))],
        holds=", ".join(d["holds"]),
      )
      for d in disks
    ),
  ]

  lane = None
  if hours <= LANE_HOURS:
    names = {a["app_id"]: a.get("display_name") or a["app_id"] for a in apps}
    runs = _runs(api(f"/activity?limit={LANE_RUNS}")["activity"], since, until, names)
    lane = {
      "runs": runs,
      "ticks": _ticks(runs, since, until),
      "shares": [
        (u["id"], _ticks([r for r in runs if r["share"] == u["id"]], since, until))
        for u in [*usage, rest]
      ],
    }

  # Apps with nothing running fold into one row, once there are a few of them.
  idle = [u for u in usage if u["cpu"] is None and u["memory"] is None]
  if len(idle) < 2:
    idle = []
  idle_disk = sum(u["disk"] or 0 for u in idle)
  return page.render(
    "pages/host.html",
    "Overview",
    lane=lane,
    since=since,
    until=until,
    lane_box=f"0 0 {GRAPH_W} {LANE_H}",
    where=where(),
    uptime=_uptime(host.get("uptime_seconds")),
    issues=_issues(host, apps, gauges, disks),
    gauges=gauges,
    usage=[u for u in usage if u not in idle],
    idle=idle,
    idle_disk=idle_disk,
    idle_disk_share=_share(idle_disk, disk_bytes) if disk_bytes else None,
    rest=rest,
    total=total,
    spans=[(key, label) for key, (label, _, _) in SPANS.items()],
    span=span,
    span_start=span_start,
    graph_box=f"0 0 {GRAPH_W} {GRAPH_H}",
  )


def _runs(activity, since, until, names):
  """The runs that finished in the time frame, oldest first, as the lane lists them."""
  runs = []
  for run in activity:
    t = int(datetime.fromisoformat(run["ts"]).timestamp())
    if not since <= t <= until:
      continue
    app_id = run.get("app_id")
    job = (run.get("args") or {}).get("job")
    runs.append(
      {
        # kelsod stamps a run when it ends.
        "t": t,
        "ms": run.get("duration_ms") or 0,
        # kelso's own runs belong to no app, so to the Everything else row.
        "share": app_id or REST,
        "name": names.get(app_id, app_id) if app_id else "kelso",
        "what": f"{run['verb']} {job}" if job else run["verb"],
        "status": run.get("status") or "",
        "by": run.get("started_by") or "",
        # An app's own schedule: expected, and far too frequent to mark like the rest.
        "routine": run["verb"] == "cron",
        "failed": run.get("status") in FAILED,
      }
    )
  return runs[::-1]


def _ticks(runs, since, until):
  """One mark a column of the lane with runs in it: `(x, y, width, height, class)`.

  Taller the more runs, up to four; short and dim when all of them were
  routine; `failed` when any of them failed.
  """
  wide = max(until - since, 1)
  columns = {}
  for run in runs:
    column = min(int((run["t"] - since) / wide * LANE_COLUMNS), LANE_COLUMNS - 1)
    columns.setdefault(column, []).append(run)
  across = GRAPH_W / LANE_COLUMNS
  ticks = []
  for column, here in sorted(columns.items()):
    notable = sum(1 for r in here if not r["routine"] or r["failed"])
    high = LANE_H * (min(notable, 4) + 1) // 5 if notable else LANE_H * 3 // 10
    kind = "failed" if any(r["failed"] for r in here) else "" if notable else "routine"
    ticks.append(
      (f"{column * across + 1:g}", LANE_H - high, f"{across - 2:g}", high, kind)
    )
  return ticks


def _buckets(points, step):
  """A gauge's points by the time bucket each falls in; the last in a bucket wins."""
  return {p["t"] - p["t"] % step: p["v"] for p in points}


def _scaled(buckets, whole):
  return {t: v / whole for t, v in buckets.items()} if whole else {}


def _summed(series):
  total = {}
  for buckets in series:
    for t, v in buckets.items():
      total[t] = total.get(t, 0) + v
  return total


def _minus(total, part):
  return {t: max(v - part.get(t, 0), 0) for t, v in total.items()}


def _latest(buckets, until, step):
  """The newest bucket's value, or None when it is too old to call now."""
  if not buckets:
    return None
  newest = max(buckets)
  return buckets[newest] if until - newest <= max(2 * step, 900) else None


def _count(value):
  return None if value is None else round(value)


def _sized(total):
  return lambda share: fmt_size(share * total)


def _on(volume_gauge, holds):
  """Whether a `volume_size_bytes/<app>/<kind>/<name>` gauge is on the disk that holds these."""
  kind = volume_gauge.split("/")[2]
  # An `app` volume is the loaded bundle's own files, under var.
  return ("var" if kind == "app" else kind) in holds


def _plot(buckets, since, until, figure):
  """A share's line and area on the graph, with its newest and highest figures."""
  if not buckets:
    return None
  wide = max(until - since, 1)
  xy = [
    (f"{max(t - since, 0) / wide * GRAPH_W:.1f}", f"{(1 - min(v, 1)) * GRAPH_H:.1f}")
    for t, v in sorted(buckets.items())
  ]
  line = " ".join(f"{x},{y}" for x, y in xy)
  return {
    "line": line,
    "area": f"{xy[0][0]},{GRAPH_H} {line} {xy[-1][0]},{GRAPH_H}",
    "last": figure(buckets[max(buckets)]),
    "peak": figure(max(buckets.values())),
  }


def _history(points, since, until):
  """One gauge over the span: its line, area and band for the graph, and its range in percent.

  Past a week kelsod sends hourly or daily buckets, each with its `min` and
  `max`: the band is the room between them, and the line their average.
  """
  wide = max(until - since, 1)

  def clamp(v):
    return min(max(v, 0), 1)

  def plot(field):
    return [
      f"{(p['t'] - since) / wide * GRAPH_W:.1f},{(1 - clamp(p[field])) * GRAPH_H:.1f}"
      for p in points
    ]

  line = plot("v")
  rolled = bool(points) and "max" in points[0]
  lows = [p["min"] if rolled else p["v"] for p in points]
  highs = [p["max"] if rolled else p["v"] for p in points]
  edges = [line[0].split(",")[0], line[-1].split(",")[0]] if line else []
  return {
    "line": " ".join(line),
    "area": f"{edges[0]},{GRAPH_H} {' '.join(line)} {edges[1]},{GRAPH_H}"
    if line
    else "",
    "band": " ".join([*plot("max"), *reversed(plot("min"))]) if rolled else "",
    "last": round(clamp(points[-1]["v"]) * 100) if points else None,
    "low": round(clamp(min(lows)) * 100) if points else None,
    "mean": round(sum(clamp(p["v"]) for p in points) / len(points) * 100)
    if points
    else None,
    "peak": round(clamp(max(highs)) * 100) if points else None,
  }


def _share(ratio, of):
  return None if ratio is None else round(ratio / of * 100, 1)


def _level(full, levels):
  attention, danger = levels
  if full is None or full < attention:
    return ""
  return "danger" if full >= danger else "attention"


def _uptime(seconds):
  if seconds is None:
    return ""
  days, rest = divmod(int(seconds), 86400)
  hours, rest = divmod(rest, 3600)
  if days:
    return f"{days}d\u00a0{hours}h"
  return f"{hours}h\u00a0{rest // 60}m"


def _issues(host, apps, gauges, disks):
  """What the operator should look at, worst first: `{kind, lead, why, href, link}`."""
  issues = []
  for disk in disks:
    if disk["level"]:
      issues.append(
        {
          "kind": disk["level"],
          "lead": f"Disk {disk['mount']} is {disk['full']}% full.",
          "why": f"{fmt_size(disk['free'])} of {fmt_size(disk['total'])} is free.",
          "href": "/host/cleanup",
          "link": "Cleanup",
        }
      )
  memory = gauges[1]
  if memory["level"]:
    issues.append(
      {
        "kind": memory["level"],
        "lead": f"Memory is {memory['now']}% used.",
        "why": "The apps using the most are listed under Apps.",
        "href": "#usage",
        "link": "Apps",
      }
    )
  load = host.get("load") or []
  if len(load) > 1 and load[1] > host["cpus"]:
    issues.append(
      {
        "kind": "attention",
        "lead": f"Load is {load[1]:.2f} on {host['cpus']} CPUs.",
        "why": "More is waiting to run than the host has CPUs for.",
        "href": "#usage",
        "link": "Apps",
      }
    )
  waiting = sum(1 for a in apps if needs_attention(a))
  if waiting:
    issues.append(
      {
        "kind": "attention",
        "lead": f"{waiting} app{'s need' if waiting != 1 else ' needs'} attention.",
        "why": "An app is waiting on a value, a restart or an update.",
        "href": "/apps?show=attention",
        "link": "Show",
      }
    )
  issues.sort(key=lambda i: i["kind"] != "danger")
  return issues
