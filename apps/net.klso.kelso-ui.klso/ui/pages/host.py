from api import api, where
from fastapi import APIRouter
from status import percent
from web import PageDep, fmt_size

router = APIRouter()

# A history graph's box, in SVG units: time across, 0-100% up. CSS sizes it
# and draws the grid behind it.
GRAPH_W, GRAPH_H = 600, 100


@router.get("/host")
def overview(page: PageDep):
  host = api("/host")
  body = api("/metrics?prefix=host_&hours=1")
  metrics = body.get("metrics") or {}

  def resource(name, gauge, total, current, notes="", title="", mount=""):
    return {
      "name": name,
      "title": title,
      "mount": mount,
      "line": _line(metrics.get(gauge) or [], body["since"], body["until"]),
      "current": current,
      "total": total,
      "notes": notes,
    }

  # /host has no CPU reading, so that one is the newest sample.
  cpu = metrics.get("host_cpu_used_ratio") or []
  resources = [
    resource(
      "CPU",
      "host_cpu_used_ratio",
      f"{host['cpus']} CPUs",
      round(cpu[-1]["v"] * 100) if cpu else None,
    ),
    resource(
      "Memory",
      "host_mem_used_ratio",
      fmt_size(host["memory_bytes"]),
      percent(host["memory_used_bytes"], host["memory_bytes"]),
    ),
    *(
      resource(
        "Disk",
        disk["gauge"],
        fmt_size(disk["total_bytes"]),
        percent(disk["used_bytes"], disk["total_bytes"]),
        ", ".join(disk["holds"]),
        title=disk["device"],
        mount=disk["mountpoint"],
      )
      for disk in host["disks"]
    ),
  ]
  return page.render(
    "pages/host.html",
    "Overview",
    where=where(),
    resources=resources,
    graph_box=f"0 0 {GRAPH_W} {GRAPH_H}",
  )


def _line(points, since, until):
  span = max(until - since, 1)
  return " ".join(
    f"{(p['t'] - since) / span * GRAPH_W:.1f},{(1 - min(max(p['v'], 0), 1)) * GRAPH_H:.1f}"
    for p in points
  )
