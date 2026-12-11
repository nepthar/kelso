"""A weather board: one page, the forecast for one place, from Open-Meteo."""

import html
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PLACE = os.environ.get("PLACE", "Kelso Mountains, California")
CELSIUS = os.environ.get("UNITS", "fahrenheit").lower().startswith("c")
PLACE_FILE = Path("/data/place.json")

GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST = "https://api.open-meteo.com/v1/forecast"

# WMO weather codes, as Open-Meteo reports them.
SKIES = {
  0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast",
  45: "Fog", 48: "Freezing fog",
  51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
  56: "Freezing drizzle", 57: "Freezing drizzle",
  61: "Light rain", 63: "Rain", 65: "Heavy rain",
  66: "Freezing rain", 67: "Freezing rain",
  71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains",
  80: "Light showers", 81: "Showers", 82: "Heavy showers",
  85: "Snow showers", 86: "Heavy snow showers",
  95: "Thunderstorm", 96: "Thunderstorm with hail", 99: "Thunderstorm with hail",
}  # fmt: skip


def get(url, params):
  with urllib.request.urlopen(
    f"{url}?{urllib.parse.urlencode(params)}", timeout=10
  ) as r:
    return json.load(r)


def read(path):
  try:
    return json.loads(path.read_text())
  except (OSError, ValueError):
    return None


def place():
  """Where PLACE is. Looked up once and kept in the data volume."""
  saved = read(PLACE_FILE)
  if saved and saved.get("asked") == PLACE:
    return saved
  name, _, region = (part.strip() for part in PLACE.partition(","))
  found = get(GEOCODE, {"name": name, "count": 100}).get("results") or []
  found = [r for r in found if r["name"].lower() == name.lower()]
  if region:
    wanted = region.lower()
    found = [
      r
      for r in found
      if wanted in (r.get("admin1", "").lower(), r.get("country", "").lower())
    ]
  if not found:
    raise LookupError(
      f"Open-Meteo knows no place called {PLACE!r}. Set another with "
      "`kelso config weatherboard place=<Name, Region>`."
    )
  hit = found[0]
  saved = {
    "asked": PLACE,
    "name": ", ".join(p for p in (hit["name"], hit.get("admin1")) if p),
    "latitude": hit["latitude"],
    "longitude": hit["longitude"],
  }
  PLACE_FILE.write_text(json.dumps(saved))
  return saved


def forecast(where):
  """The forecast for `where`, asked for anew each time the page is drawn."""
  return get(FORECAST, {
    "latitude": where["latitude"],
    "longitude": where["longitude"],
    "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m",
    "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
    "temperature_unit": "celsius" if CELSIUS else "fahrenheit",
    "wind_speed_unit": "kmh" if CELSIUS else "mph",
    "timezone": "auto",
    "forecast_days": 5,
  })  # fmt: skip


PAGE = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="900">
<title>{title}</title>
<style>
  :root {{ --bg: #f4f1ea; --ink: #1d1b16; --dim: #6b665b; --line: #d8d2c4; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --bg: #14161a; --ink: #eceae4; --dim: #9a968c; --line: #2c3037; }}
  }}
  body {{ margin: 0; min-height: 100vh; display: grid; place-items: center;
         background: var(--bg); color: var(--ink);
         font: 18px/1.4 system-ui, sans-serif; }}
  main {{ width: min(40rem, 100% - 2rem); padding: 2rem 0; }}
  h1 {{ font-size: 1.1rem; font-weight: 500; color: var(--dim); margin: 0; }}
  .now {{ font-size: clamp(5rem, 22vw, 9rem); font-weight: 200; line-height: 1;
          margin: .5rem 0 0; font-variant-numeric: tabular-nums; }}
  .sky {{ font-size: 1.6rem; margin: .25rem 0; }}
  .dim {{ color: var(--dim); }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 2rem; }}
  td {{ padding: .6rem 0; border-top: 1px solid var(--line); }}
  td.n {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
  .down {{ background: #b3261e; color: #fff; padding: 1.5rem; border-radius: .5rem; }}
  .down h1 {{ color: #fff; font-size: clamp(2rem, 8vw, 3.5rem); font-weight: 700; }}
  .down code {{ display: block; margin-top: 1rem; white-space: pre-wrap; }}
</style>
<main>{body}</main>
"""


def board():
  where = place()
  f = forecast(where)
  now, daily = f["current"], f["daily"]
  wind = "km/h" if CELSIUS else "mph"
  rows = "".join(
    f"<tr><td>{html.escape(time.strftime('%A', time.strptime(day, '%Y-%m-%d')))}</td>"
    f"<td class=dim>{SKIES.get(code, 'Weather')}</td>"
    f"<td class='n dim'>{rain if rain is not None else 0}% precip.</td>"
    f"<td class=n>{round(high)}° / {round(low)}°</td></tr>"
    for day, code, high, low, rain in zip(
      daily["time"],
      daily["weather_code"],
      daily["temperature_2m_max"],
      daily["temperature_2m_min"],
      daily["precipitation_probability_max"],
      strict=True,
    )
  )
  body = (
    f"<h1>{html.escape(where['name'])}</h1>"
    f"<p class=now>{round(now['temperature_2m'])}°</p>"
    f"<p class=sky>{SKIES.get(now['weather_code'], 'Weather')}</p>"
    f"<p class=dim>Feels like {round(now['apparent_temperature'])}°, "
    f"wind {round(now['wind_speed_10m'])} {wind}</p>"
    f"<table>{rows}</table>"
  )
  return PAGE.format(title=html.escape(where["name"]), body=body)


def sorry(error):
  cut_off = isinstance(error, OSError) and not isinstance(error, urllib.error.HTTPError)
  what = "Can't reach open-meteo.com" if cut_off else "No forecast"
  why = "This app has no way out to its weather service." if cut_off else ""
  body = (
    f"<div class=down><h1>{what}</h1><p class=sky>{why}</p>"
    f"<code>{html.escape(str(error))}</code></div>"
  )
  return PAGE.format(title=what, body=body)


class Board(BaseHTTPRequestHandler):
  def do_GET(self):
    if self.path == "/healthz":
      return self.answer(200, "ok\n", "text/plain")
    if self.path != "/":
      return self.answer(404, "not found\n", "text/plain")
    try:
      self.answer(200, board(), "text/html; charset=utf-8")
    except (OSError, LookupError, KeyError, ValueError) as e:
      self.answer(503, sorry(e), "text/html; charset=utf-8")

  def answer(self, status, text, kind):
    body = text.encode()
    self.send_response(status)
    self.send_header("Content-Type", kind)
    self.send_header("Content-Length", str(len(body)))
    self.end_headers()
    self.wfile.write(body)

  def log_message(self, *args):
    pass


if __name__ == "__main__":
  ThreadingHTTPServer(("0.0.0.0", 8080), Board).serve_forever()
