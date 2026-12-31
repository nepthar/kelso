import time
from datetime import datetime

# SVG units; CSS sizes the lane.
WIDTH, HEIGHT, COLUMNS = 600, 10, 120
BOX = f"0 0 {WIDTH} {HEIGHT}"

# kelsod keeps its newest 2000 runs, which a busy host fills in days.
KEPT_RUNS = 2000
FAILED = {"error", "failed", "killed"}

# Not a valid app id.
REST = "*"


def at(ts):
  return int(datetime.fromisoformat(ts).timestamp())


# `rest` is the share of a run that belongs to no app.
def runs(activity, names, rest=REST):
  marks = []
  for run in activity:
    app_id = run.get("app_id")
    job = (run.get("args") or {}).get("job")
    marks.append(
      {
        # kelsod stamps a run when it ends.
        "t": at(run["ts"]),
        "ms": run.get("duration_ms") or 0,
        "share": app_id or rest,
        "name": names.get(app_id, app_id) if app_id else "kelso",
        "what": f"{run['verb']} {job}" if job else run["verb"],
        "status": run.get("status") or "",
        "by": run.get("started_by") or "",
        "routine": run["verb"] == "cron",
        "failed": run.get("status") in FAILED,
      }
    )
  return marks[::-1]


def ticks(marks, since, until):
  wide = max(until - since, 1)
  columns = {}
  for mark in marks:
    column = min(int((mark["t"] - since) / wide * COLUMNS), COLUMNS - 1)
    columns.setdefault(column, []).append(mark)
  across = WIDTH / COLUMNS
  drawn = []
  for column, here in sorted(columns.items()):
    notable = sum(1 for m in here if not m["routine"] or m["failed"])
    high = HEIGHT * (min(notable, 4) + 1) // 5 if notable else HEIGHT * 3 // 10
    kind = "failed" if any(m["failed"] for m in here) else "" if notable else "routine"
    drawn.append(
      (f"{column * across + 1:g}", HEIGHT - high, f"{across - 2:g}", high, kind)
    )
  return drawn


def lane(marks, since, until, shares):
  return {
    "runs": marks,
    "ticks": ticks(marks, since, until),
    "shares": [
      (share, ticks([m for m in marks if m["share"] == share], since, until))
      for share in shares
    ],
    "since": since,
    "until": until,
  }


# A lane with a page to itself: the last week of `marks`. `shown` is the one
# share to draw over the rest.
def week(marks, shown):
  until = int(time.time())
  since = until - 7 * 86400
  recent = [mark for mark in marks if mark["t"] >= since]
  return {**lane(recent, since, until, [shown] if shown else []), "shown": shown}
