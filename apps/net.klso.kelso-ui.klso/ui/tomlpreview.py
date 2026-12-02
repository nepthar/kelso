"""Draw TOML files with the Manifest card's Rendered view, as one HTML page.

  uv run python tomlpreview.py FILE.toml [FILE.toml ...] [-o OUT.html] [--mark LEVEL:KEY.PATH ...]

For working on tomlview.py, templates/tomlview.html and the .toml styles
without running kelsod or the UI. Not part of the app.
"""

import argparse
from pathlib import Path

import tomlview
from jinja2 import Environment, FileSystemLoader

HERE = Path(__file__).parent
PAGE = """<!doctype html><meta charset="utf-8"><title>toml preview</title>
<style>{{ css|safe }}</style>
{% from "tomlview.html" import toml_view %}
<body><main class="preview">
{% for name, doc, error, text in files %}
<section class="card"><header class="card-head"><h2>{{ name }}</h2></header>
<div class="preview-pair">
{% if doc %}{{ toml_view(doc) }}{% else %}<p class="empty">Not valid TOML: {{ error }}</p>{% endif %}
<pre class="manifest"><code class="language-toml">{{ text }}</code></pre>
</div></section>
{% endfor %}
</main>
<script>{{ hljs|safe }}</script>
<script>hljs.highlightAll();</script>
<style>
.preview { padding: 10px 14px; display: grid; gap: 10px; }
.preview-pair { display: grid; grid-template-columns: minmax(0, 3fr) minmax(0, 2fr); }
.preview-pair > pre { border-left: 1px solid var(--line); font-size: 11px; }
</style>
"""


def main():
  parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
  parser.add_argument("files", nargs="+", type=Path)
  parser.add_argument("-o", "--out", type=Path, default=Path("toml-preview.html"))
  parser.add_argument("--mark", action="append", default=[], metavar="LEVEL:KEY.PATH")
  args = parser.parse_args()
  env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=True)
  static = HERE / "static"
  sheets = [static / "themes/light.css", static / "kelso.css", static / "skin.css"]
  css = "\n".join(s.read_text() for s in sheets).replace(
    'url("', f'url("{static.resolve().as_uri()}/'
  )
  marks = [
    {"level": level, "source": path.split("."), "summary": f"{level}: {path}"}
    for level, _, path in (m.partition(":") for m in args.mark)
  ]
  files = [
    (f.name, *tomlview.parse(f.read_text(), marks), f.read_text()) for f in args.files
  ]
  hljs = (static / "vendor/highlight-11.11.1/highlight.min.js").read_text()
  page = env.from_string(PAGE).render(css=css, hljs=hljs, files=files)
  args.out.write_text(page)
  print(args.out.resolve())


if __name__ == "__main__":
  main()
