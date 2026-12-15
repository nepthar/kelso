import json, re, sys

data = json.load(open(sys.argv[1]))
addresses = data.pop("addresses")
raw = json.dumps(data)
for found, name in sorted(addresses.items(), key=lambda a: -len(a[0])):
  raw = raw.replace(found, name)
raw = re.sub(r"< content-length: \d+", "< content-length: <n>", raw)
raw = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", "<time>", raw)
raw = re.sub(r"[A-Z][a-z]{2}, \d\d [A-Z][a-z]{2} \d{4} \d\d:\d\d:\d\d GMT", "<date>", raw)
data = json.loads(raw)


def tidy(x):
  if isinstance(x, dict):
    if "Duration" in x:
      x["Duration"] = "<ns>"
    for k, v in list(x.items()):
      if k == "headers" and isinstance(v, list):
        x[k] = [f"{n}: {val}" if isinstance(n, str) else n for n, val in v]
      else:
        tidy(v)
  elif isinstance(x, list):
    for v in x:
      tidy(v)


tidy(data)
out = {
  "about": "What the Traefik pinned by kelso-gw does, case by case. Made by fe/testdata/baseline/run.sh; see fe/testdata/README.md.",
  "traefik_image": "traefik:v3.8@sha256:00c9734983e74ae35a1fc18eaee9e9da13f3dde95c4e45b3b8c3b60e0dbd2d17",
  "ports": {"web": "18000 (80 in production)", "websecure": "14430 (443)", "admin": "18443 (8443)"},
  "names": {"<client>": "the Docker network's gateway: every probe came from the host through Docker's port mapping",
            "<proxy>": "Traefik's container address", "<main>": "the forward-auth stand-in", "<echo>": "the app"},
  **data,
}
json.dump(out, sys.stdout, indent=1, ensure_ascii=False)
print()
