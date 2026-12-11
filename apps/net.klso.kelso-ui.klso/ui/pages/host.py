from datetime import datetime
from urllib.parse import quote

from api import api, where
from fastapi import APIRouter
from status import needs_attention, percent
from web import PageDep, fmt_size

from pages.catalog import bundles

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
  listed = api("/apps").get("apps", [])
  apps = [a for a in listed if a.get("state") == "loaded"]
  body = api(f"/metrics?prefix=&hours={hours}")
  metrics, latest = body["metrics"], body["latest"]
  since, until, step = body["since"], body["until"], body["step"]
  # Volumes are sized hourly, so nothing about a disk is finer than that.
  disk_step = max(step, 3600)
  cpus, memory_bytes = host["cpus"], host["memory_bytes"]

  def buckets(gauge, every=step):
    return _buckets(metrics.get(gauge) or [], every)

  def now(gauge, every=300):
    """A gauge's newest reading, or None when it is too old to call now."""
    reading = latest.get(gauge)
    fresh = reading and until - reading["t"] <= max(2 * every, 900)
    return reading["v"] if fresh else None

  cpu_now = _percent(now(CPU))
  memory_now = percent(host["memory_used_bytes"], memory_bytes)
  swap_now = _percent(now("host_swap_used_ratio"))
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

  # Each graph: what it totals, as shares of the host by time bucket, and how
  # a share reads as a figure.
  graphs = {
    CPU: (buckets(CPU), lambda v: f"{v * 100:.1f}%"),
    MEMORY: (buckets(MEMORY), _sized(memory_bytes)),
    **{d["gauge"]: (buckets(d["gauge"], disk_step), _sized(d["total"])) for d in disks},
  }

  def volumes(app_id, names, on):
    """An app's volume gauges among `names` that sit on one of the disks `on`."""
    mine = f"volume_size_bytes/{app_id}/"
    return [k for k in names if k.startswith(mine) and any(_on(k, d) for d in on)]

  def row(app):
    app_id = app["app_id"]
    cpu, memory = now(f"cpu_used_ratio/{app_id}"), now(f"mem_used_bytes/{app_id}")
    sizes = [now(k, 3600) for k in volumes(app_id, latest, disks)]
    sizes = [v for v in sizes if v is not None]
    threads = now(f"process_count/{app_id}")
    return {
      "id": app_id,
      "name": app.get("display_name") or app_id,
      "href": f"/apps/{quote(app_id)}",
      # Its share of each graph's total, by time bucket.
      "shares": {
        # docker counts one busy CPU as 1.0; the host's graph counts all of them.
        CPU: _scaled(buckets(f"cpu_used_ratio/{app_id}"), cpus),
        MEMORY: _scaled(buckets(f"mem_used_bytes/{app_id}"), memory_bytes),
        **{
          d["gauge"]: _scaled(
            _summed([buckets(k, disk_step) for k in volumes(app_id, metrics, [d])]),
            d["total"],
          )
          for d in disks
        },
      },
      "cpu": None if cpu is None else round(cpu / cpus * 100, 1),
      "memory": memory,
      "memory_share": _share(memory, memory_bytes),
      "disk": sum(sizes) if sizes else None,
      "disk_share": _share(sum(sizes), disk_bytes) if sizes else None,
      "threads": None if threads is None else round(threads),
    }

  # An app with nothing recorded, now or in this time frame, has no row.
  usage = [
    u
    for u in map(row, apps)
    if any(u["shares"].values())
    or any(u[k] is not None for k in ("cpu", "memory", "disk", "threads"))
  ]
  usage.sort(key=lambda u: (-(u["cpu"] or 0), -(u["memory"] or 0), -(u["disk"] or 0)))
  total = {
    "cpu": cpu_now,
    "memory": host["memory_used_bytes"],
    "disk": sum(d["used"] for d in disks),
  }

  def left(key):
    if total[key] is None:
      return None
    return max(total[key] - sum(u[key] or 0 for u in usage), 0)

  # What the host uses that no app accounts for: the system, kelso itself, and
  # anything kelso does not run.
  rest = {
    "id": REST,
    "name": "Everything else",
    "href": "",
    "shares": {
      key: _minus(whole, _summed([u["shares"][key] for u in usage]))
      for key, (whole, _) in graphs.items()
    },
    "cpu": None if cpu_now is None else round(left("cpu"), 1),
    "memory": left("memory"),
    "memory_share": _share(left("memory"), memory_bytes),
    "disk": left("disk"),
    "disk_share": _share(left("disk"), disk_bytes),
    # docker counts an app's threads and the host counts processes: no sum.
    "threads": None,
  }

  def gauge(name, note, key, now, level, facts, holds=""):
    _, figure = graphs[key]
    return {
      "name": name,
      "note": note,
      "now": now,
      "level": level,
      "facts": facts,
      "holds": holds,
      "history": _plot(
        metrics.get(key) or [], since, until, lambda v: f"{_percent(v)}%"
      ),
      "shares": [
        (u["id"], u["name"], plotted)
        for u in [*usage, rest]
        if (plotted := _plot(_points(u["shares"][key]), since, until, figure))
      ],
    }

  memory_level = _level(memory_now, MEMORY_LEVELS)
  gauges = [
    gauge(
      "CPU",
      f"{cpus} CPUs",
      CPU,
      cpu_now,
      "",
      [
        *([("load", "  ".join(f"{n:.2f}" for n in load))] if load else []),
        ("processes", host["processes"]),
      ],
    ),
    gauge(
      "Memory",
      fmt_size(memory_bytes),
      MEMORY,
      memory_now,
      memory_level,
      [
        ("used", fmt_size(host["memory_used_bytes"])),
        ("free", fmt_size(memory_bytes - host["memory_used_bytes"])),
        *([("swap", f"{swap_now}%")] if swap_now is not None else []),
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

  # Apps using no CPU or memory fold into one row, once there are a few.
  idle = [u for u in usage if u["cpu"] is None and u["memory"] is None]
  if len(idle) < 2:
    idle = []
  idle_disk = sum(u["disk"] or 0 for u in idle)
  return page.render(
    "pages/host.html",
    "Overview",
    listed_apps=listed,
    lane=lane,
    since=since,
    until=until,
    columns=LANE_COLUMNS,
    lane_box=f"0 0 {GRAPH_W} {LANE_H}",
    where=where(),
    uptime=_uptime(host.get("uptime_seconds")),
    issues=_issues(host, apps, memory_now, memory_level, disks),
    starters=_starters() if len(apps) <= 1 else [],
    gauges=gauges,
    usage=[u for u in usage if u["cpu"] is not None or u["memory"] is not None]
    if idle
    else usage,
    idle=idle,
    idle_disk=idle_disk,
    idle_disk_share=_share(idle_disk, disk_bytes),
    rest=rest,
    total=total,
    spans=[(key, label) for key, (label, _, _) in SPANS.items()],
    span=span,
    span_start=span_start,
    graph_box=f"0 0 {GRAPH_W} {GRAPH_H}",
  )


def _starters():
  """Apps to offer a host that runs nothing but this one."""
  return [
    b
    for c in bundles()
    for b in c.get("apps") or []
    if b.get("state") == "available" and b.get("configured") is not None
  ]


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


def _buckets(points, every):
  """A gauge's points by the `every`-second bucket each falls in; the last in one wins."""
  return {p["t"] - p["t"] % every: p["v"] for p in points}


def _points(buckets):
  return [{"t": t, "v": v} for t, v in sorted(buckets.items())]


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


def _sized(total):
  return lambda share: fmt_size(share * total)


def _on(volume_gauge, disk):
  """Whether a `volume_size_bytes/<app>/<kind>/<name>` gauge is on this disk."""
  kind = volume_gauge.split("/")[2]
  # An `app` volume is the loaded bundle's own files, under var.
  return ("var" if kind == "app" else kind) in disk["holds"]


def _plot(points, since, until, figure):
  """A series of shares of a whole on its graph, its figures worded by `figure`.

  A point's `min` and `max`, where it has them, are the range its bucket
  covered: the band is the room between them, and the line their average.
  """
  if not points:
    return None
  if len(points) == 1:
    # One point is no line: carry it across to now.
    points = [*points, {**points[0], "t": until}]
  wide = max(until - since, 1)

  def plot(field):
    return [
      f"{min(max(p['t'] - since, 0) / wide, 1) * GRAPH_W:.1f},"
      f"{(1 - min(max(p.get(field, p['v']), 0), 1)) * GRAPH_H:.1f}"
      for p in points
    ]

  line = plot("v")
  lows = [p.get("min", p["v"]) for p in points]
  highs = [p.get("max", p["v"]) for p in points]
  left, right = line[0].split(",")[0], line[-1].split(",")[0]
  return {
    "line": " ".join(line),
    "area": f"{left},{GRAPH_H} {' '.join(line)} {right},{GRAPH_H}",
    "band": " ".join([*plot("max"), *reversed(plot("min"))]) if highs != lows else "",
    "last": figure(points[-1]["v"]),
    "low": figure(min(lows)),
    "mean": figure(sum(p["v"] for p in points) / len(points)),
    "peak": figure(max(highs)),
  }


def _percent(ratio):
  return None if ratio is None else round(min(max(ratio, 0), 1) * 100)


def _share(part, of):
  return round(part / of * 100, 1) if of and part is not None else None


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


def _issues(host, apps, memory_now, memory_level, disks):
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
  if memory_level:
    issues.append(
      {
        "kind": memory_level,
        "lead": f"Memory is {memory_now}% used.",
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
