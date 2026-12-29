from functools import cache, partial
from hashlib import blake2s
from pathlib import Path

import stripes
from icons import glyph, line_icon, mdi
from jinja2 import Environment, FileSystemLoader, StrictUndefined

HERE = Path(__file__).parent
STATIC = HERE / "static"


@cache
def asset(name: str, under: str = "") -> str:
  version = blake2s((STATIC / name).read_bytes(), digest_size=6).hexdigest()
  return f"{under}/static/{name}?v={version}"


def environment(theme, instance_id: str, under: str = "") -> Environment:
  """`under` is the path the app serves its assets below, if not the root."""
  env = Environment(
    loader=FileSystemLoader(HERE / "templates"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    extensions=["jinja2.ext.do"],
  )
  env.globals.update(
    asset=partial(asset, under=under),
    mdi=mdi,
    glyph=glyph,
    line_icon=line_icon,
    stripes_url=f"{under}/stripes.css?v={stripes.version(instance_id)}",
    theme_name=theme,
    theme_url=lambda name=None: asset(f"themes/{name or theme()}.css", under),
  )
  return env
