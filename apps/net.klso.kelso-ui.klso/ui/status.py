"""What every page's sidebar says about the host: apps running, apps needing
attention, and how full the machine is."""

from api import ApiError, api


def percent(used, total):
  return round(100 * used / total) if total else 0


def in_list(app, name):
  """Whether `kelso list <name>` would print this app; kelsod says, per app."""
  return name in (app.get("lists") or ())


def needs_attention(app):
  return in_list(app, "attention")


def sidebar(apps=None):
  """`apps` is kelsod's /apps list when the page has fetched it for itself."""
  try:
    if apps is None:
      apps = api("/apps").get("apps", [])
    apps = [a for a in apps if a.get("state") == "loaded"]
    host = api("/host")
    # /host has no CPU reading, so that one is the newest sample.
    metrics = api("/metrics?prefix=host_&hours=1").get("metrics") or {}
  except ApiError:
    return {"reachable": False}
  cpu = metrics.get("host_cpu_used_ratio") or []
  disks = [
    (percent(d["used_bytes"], d["total_bytes"]), d["mountpoint"]) for d in host["disks"]
  ]
  fullest = max(disks, default=None)
  return {
    "reachable": True,
    "running": sum(1 for a in apps if in_list(a, "running")),
    "attention": sum(1 for a in apps if needs_attention(a)),
    "meters": [
      ("CPU", round(cpu[-1]["v"] * 100) if cpu else None, ""),
      ("Mem", percent(host["memory_used_bytes"], host["memory_bytes"]), ""),
      ("Disk", fullest[0] if fullest else None, fullest[1] if fullest else ""),
    ],
  }
