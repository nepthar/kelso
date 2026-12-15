import sys

sys.path.insert(0, sys.argv[1])
import yaml
from apps import App, Route, SignIn
from db import Access
from traefik import traefik_config

ECHO = "http://echo:9000"
apps_ = {
  "gated": (Access(auth=True, internet=True),
            SignIn(level="header", header_names=("Remote-User", "Remote-Email")), ECHO),
  "open": (Access(auth=False, internet=True), SignIn(), ECHO),
  "lanonly": (Access(auth=False, internet=False), SignIn(), ECHO),
  "paused": (Access(paused=True), SignIn(), ECHO),
  "down": (Access(auth=False, internet=True), SignIn(), "http://echo:1"),
  "tlsapp": (Access(auth=False, internet=True), SignIn(), "https://echo:9443"),
}
loaded = {
  i: App(i, {f"{i}.example.com": Route(f"{i}.example.com", "main", up, "test", s)})
  for i, (_, s, up) in apps_.items()
}
cfg = traefik_config(loaded, lambda i: apps_[i][0], "example.com", "home.example.com",
                     "test-admin-key")
print(yaml.safe_dump(cfg, sort_keys=False))
