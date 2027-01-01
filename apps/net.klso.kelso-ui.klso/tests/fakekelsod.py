import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

from websockets.sync.server import serve

EVIL = '<i data-evil="1">\'"&amp;</i>'


def _field(name, **kw):
  base = {
    "name": name,
    "value": None,
    "default": None,
    "secret": False,
    "secret_set": False,
    "desc": "",
    "section": "config",
    "required": False,
    "choices": None,
    "multi": False,
    "empty_value": None,
    "primary_desc": "",
    "choice_urls": [],
  }
  base.update(kw)
  return base


APPS = [
  {
    "app_id": "kelso-ui",
    "display_name": "Kelso UI",
    "version": "0.6.0",
    "status": "healthy",
    "state": "loaded",
    "containers": {"running": 1, "total": 1},
    "configured": "ready",
    "volume_count": 4,
    "last_action": "started",
    "lists": ["all", "apps", "running"],
  },
  {
    "app_id": "jellyfin",
    "display_name": f"Jellyfin {EVIL}",
    "version": None,
    "status": "down",
    "state": "loaded",
    "containers": {"running": 0, "total": 0},
    "configured": "missing",
    "volume_count": 0,
    "last_action": None,
    "lists": ["all", "apps", "attention", "down", "needs_config"],
  },
  {
    "app_id": "mealie",
    "display_name": "Mealie",
    "version": "1.2.0",
    "status": "stopped",
    "state": "loaded",
    "containers": {"running": 0, "total": 0},
    "configured": "ready",
    "volume_count": 1,
    "last_action": "stopped",
    "lists": ["all", "services", "stopped"],
  },
  {
    "app_id": "immich",
    "display_name": "Immich",
    "version": "3.1.0",
    "update_version": "3.2.0",
    "status": "degraded",
    "state": "loaded",
    "containers": {"running": 3, "total": 4},
    "configured": "ready",
    "volume_count": 3,
    "last_action": "started",
    "lists": ["all", "apps", "running", "attention", "failed", "updateable"],
  },
]

MANIFEST_DIFF = {
  "app": "kelso-ui",
  "changes": [{"path": ["app", "version"], "before": "0.5.0", "after": "0.6.0"}],
}

RESTORE_PREVIEW = {
  "app_id": "kelso-ui",
  "backup_id": "20260923-030000",
  "taken_at": "2026-09-23T03:00:00Z",
  "reason": "scheduled",
  "running_count": 0,
  "current_version": "0.6.0",
  "target_version": "0.5.0",
  "data_volumes": ["tls", "settings"],
  "bulk_volumes": [],
  "kept_data_volumes": [],
  "kept_bulk_volumes": [],
  "safety_backup": "taken",
  "safety_backup_note": "taken before restore",
  "manifest_diff": MANIFEST_DIFF,
  "manifest_diff_note": None,
  "image_changes": [],
  "blockers": [],
  "text": "Restore kelso-ui from 20260923-030000 (2026-09-23T03:00:00Z, scheduled)",
}


APP_DETAIL = {
  **APPS[0],
  "lists": [*APPS[0]["lists"], "attention", "needs_restart", "needs_reload"],
  "description": f"Web interface {EVIL}",
  "backup_note": "Backups include the loaded bundle and app config.",
  "author": f"Jordan {EVIL}",
  "url": "https://example.com/help",
  "access": [
    {
      "category": "Host access",
      "level": "danger",
      "summary": f"admin: gives it {EVIL}",
      "details": [f"socket: {EVIL}"],
    },
    {
      "category": "Host access",
      "level": "caution",
      "summary": f"media: {EVIL} (read/write)",
      "details": [],
      "source": ["volumes", "media"],
    },
    {
      "category": "Outbound",
      "level": "info",
      "summary": "ask — unlisted hosts wait for your approval",
      "details": [],
    },
  ],
  "manifest_text": (
    f'[app]\nversion = "0.6.0"\nnetwork_mode = "ask"\n# {EVIL}\n'
    '[volumes]\nmedia = { kind = "host" }\n'
  ),
  "run_path": "/home/kelso/var/run/kelso-ui",
  "units": [
    {
      "name": "main",
      "image": "ghcr.io/astral-sh/uv:0.9.30-python3.12-bookworm-slim",
      "state": "running",
      "environment": {"PORT": "8080", "EVIL": EVIL, "PASS": "${admin_pass}"},
      "resolved_environment": {"PORT": "8080", "EVIL": EVIL, "PASS": "<secret>"},
      "command": ["/app/start.sh", EVIL],
      "volumes": [
        {"name": "ui", "path": "/app", "kind": "app", "readonly": True, "desc": EVIL},
        {"name": "tls", "path": "/tls", "kind": "data", "readonly": False, "desc": ""},
      ],
    },
    {
      "name": "worker",
      "image": "busybox",
      "state": None,
      "environment": {},
      "command": [],
      "volumes": [],
    },
  ],
  "routes": [
    {
      "name": "main",
      "unit": "main",
      "container_port": 8080,
      "host_port": 10001,
      "url": "https://kelso.example.test",
      "published_url": "https://kelso.example.test",
      "host_url": "http://10.0.0.5:10001",
      "providers": [
        {"tag": "web", "url": "https://kelso.example.test"},
        {"tag": "lan", "url": "https://kelso.lan.test"},
      ],
    },
    {
      "name": "admin",
      "unit": "main",
      "container_port": 9000,
      "host_port": None,
      "url": None,
      "published_url": None,
      "host_url": None,
      "providers": [],
    },
    {
      "name": "console",
      "unit": "main",
      "admin": True,
      "container_port": 9443,
      "host_port": 10002,
      "url": None,
      "published_url": None,
      "host_url": "https://10.0.0.5:10002",
      "providers": [],
    },
  ],
  "ports": [
    {
      "name": "stun",
      "unit": "main",
      "desc": f"STUN {EVIL}",
      "proto": "udp",
      "container_port": 3478,
      "host_port": 3478,
    },
  ],
  "volumes": [
    {
      "name": "ui",
      "kind": "app",
      "readonly": True,
      "backup": True,
      "backup_reason": "Loaded bundle",
      "path": "$app/ui",
      "bytes": 79549702,
      "bind": None,
    },
    {
      "name": "conn",
      "kind": "host",
      "readonly": False,
      "backup": False,
      "backup_reason": "Host folder",
      "path": None,
      "bytes": None,
      "bind": None,
    },
    {
      "name": "media",
      "kind": "host",
      "readonly": False,
      "backup": False,
      "backup_reason": "Host folder",
      "path": "/mnt/media",
      "bytes": 0,
      "bind": "media",
    },
  ],
  "commands": [
    {
      "name": "test",
      "desc": f"Run a test {EVIL}",
      "unit": "main",
      "cmd": f"run-tests {EVIL}",
      "cron": [
        {
          "job": EVIL,
          "schedule": "0 3 * * *",
          "every": "daily at 03:00",
          "enabled": False,
        }
      ],
    },
    {"name": "bare", "desc": "", "unit": "main", "cmd": "true"},
  ],
  "issues": [
    {
      "problem": f"volume conn is not bound {EVIL}",
      "fix": "kelso config kelso-ui admin_pass=-",
    },
    {"problem": "no fix offered"},
  ],
}

# The empty branches.
APP_BARE = {
  **APPS[2],
  "description": "",
  "units": [],
  "routes": [],
  "volumes": [],
  "commands": [],
  "issues": [],
}

# One with an address on the host port alone, one held back by what it needs.
APP_IMMICH = {
  **APPS[3],
  "description": f"Photos {EVIL}",
  "units": [{"name": n, "state": "running"} for n in ("server", "ml", "db")]
  + [{"name": "redis", "state": "exited"}],
  "routes": [
    {"name": "main", "host_url": "http://10.0.0.5:2283", "providers": []},
    {"name": "api", "host_url": None, "providers": []},
  ],
  "issues": [],
}
APP_JELLYFIN = {
  **APPS[1],
  "description": "",
  "units": [{"name": "main", "state": None}],
  "routes": [],
  "issues": [{"problem": "config x is not set"}, {"problem": "config y is not set"}],
}

APP_CONFIG = {
  "title": "kelso-ui",
  "note": "",
  "missing": ["admin_pass", "tuning"],
  "fields": [
    _field("api_address", value=EVIL, default="", desc=f"host:port {EVIL}"),
    _field("admin_pass", secret=True, secret_set=False, desc="password"),
    _field("token", secret=True, secret_set=True),
    _field(
      "subdomain",
      value="kelso",
      default="kelso",
      section="option",
      source="set",
      can_unset=True,
    ),
    _field("volume.conn", value="kelso_conn", choices=["kelso_conn", EVIL]),
    _field(
      "route.main",
      section="route",
      value="web,lan",
      choices=["lan", "web", EVIL],
      multi=True,
      empty_value="none",
      primary_desc=f"Primary route: passed to the app as {EVIL}",
      choice_urls=[
        "https://kelso.lan.test",
        "https://kelso.example.test",
        f"https://kelso.{EVIL}",
      ],
    ),
    _field(
      "route.console",
      section="route",
      choices=["lan", "web", EVIL],
      multi=True,
      empty_value="none",
      choice_urls=[
        "https://console-kelso.lan.test",
        "https://console-kelso.example.test",
        f"https://console-kelso.{EVIL}",
      ],
    ),
    _field("backup.movies", value="on", choices=["on", "off"]),
    _field("tuning", section="advanced"),
    _field("debug", section="advanced", default="0", source="default"),
    _field(
      "run_group",
      section="option",
      default="app",
      choices=["service", "network", "app"],
      labels=[
        "service: what apps or networking depend on",
        "network: gateways, proxies, tunnels",
        "app (default)",
      ],
    ),
    _field(
      "network.mode",
      value="ask",
      default="restrict",
      section="option",
      choices=["open", "restrict", "ask", "watch"],
    ),
  ],
}


def _net_row(domain, **kw):
  base = {
    "domain": domain,
    "verdict": None,
    "decided_as": None,
    "listed": None,
    "waiting": False,
    "hosts": [],
    "conns": 0,
    "allowed": 0,
    "refused": 0,
    "bytes_in": 0,
    "bytes_out": 0,
    "last_seen": "",
  }
  base.update(kw)
  return base


NET = {
  "network_mode": "ask",
  "manifest_mode": "restrict",
  "proxied": True,
  "source": "live",
  "rows": [
    _net_row(
      "api.weather.com",
      verdict="deny",
      decided_as="weather.com",
      listed=EVIL,
      conns=2,
      refused=2,
      last_seen="2026-11-15T20:31:02.5Z",
    ),
    _net_row("tmdb.org", waiting=True, hosts=["image.tmdb.org", EVIL]),
    _net_row(EVIL, verdict="allow", decided_as=EVIL, conns=1, bytes_in=2048),
  ],
}

CATALOG = {
  "contested": {"mealie": ["examples", "github"]},
  "catalogs": [
    {"name": "local", "apps": []},
    {
      "name": "examples",
      "apps": [
        {
          "app_id": "kelso-ui",
          "display_name": "Kelso UI",
          "version": "0.6.0",
          "description": f"Web interface {EVIL}",
          "backup_note": "Backups include the loaded bundle and app config.",
          "repo": "examples",
          "state": "loaded",
          "configured": "ready",
          "manifest": f'[app]\nversion = "0.6.0"\nnetwork_mode = "open"\n# {EVIL}\n',
          "text": f'[app]\nversion = "0.6.0"\nnetwork_mode = "open"\n# {EVIL}\n',
          "markdown": False,
          "manifest_stale": True,
          "access": [
            {
              "category": "Host access",
              "level": "danger",
              "summary": f"main: privileged = true {EVIL} (docker option kelso doesn't check)",
              "details": [],
            },
            {
              "category": "Outbound",
              "level": "caution",
              "summary": "open — reaches any internet or LAN host, unlogged",
              "details": [],
              "source": ["app", "network_mode"],
            },
          ],
        },
        {
          "app_id": "mealie",
          "display_name": "Mealie",
          "version": None,
          "description": "",
          "repo": "examples",
          "state": "available",
          "configured": "missing",
          "manifest": "",
          "manifest_stale": False,
        },
        {
          "app_id": "broken",
          "display_name": None,
          "version": None,
          "error": "manifest broken.klso/manifest.toml: not valid TOML",
          "description": None,
          "repo": "examples",
          "state": "available",
          "configured": None,
          "manifest": None,
          "text": f"\nnot toml {EVIL}",
          "markdown": True,
          "manifest_stale": False,
        },
      ],
    },
    {
      "name": "github",
      "apps": [
        {
          "app_id": "mealie",
          "display_name": "Mealie",
          "version": "2.0",
          "description": "Recipes",
          "repo": "github",
          "state": "unloaded",
          "configured": "ready",
          "manifest": "[app]\n",
          "manifest_stale": False,
        },
      ],
    },
  ],
}

REPOS = {
  "repos": [
    {
      "name": "local",
      "location": "/k/repos/local",
      "url": None,
      "exists": True,
      "removable": False,
      "bound_apps": [],
      "sha": None,
      "updated_at": None,
    },
    {
      "name": "examples",
      "location": f"/code/{EVIL}",
      "url": None,
      "exists": True,
      "removable": True,
      "bound_apps": ["kelso-ui", "mealie"],
      "sha": None,
      "updated_at": None,
    },
    {
      "name": "github",
      "location": "github://u/r/apps@main",
      "url": "github://u/r/apps@main",
      "exists": False,
      "removable": True,
      "bound_apps": [],
      "sha": "0123456789abcdef",
      "updated_at": "2026-09-23T15:03:00Z",
    },
  ]
}

VOLUMES = {
  "volumes": [
    {
      "app_id": "kelso-ui",
      "name": "tls",
      "kind": "data",
      "use": "in use",
      "backup": True,
      "bytes": 864,
    },
    {
      "app_id": "mealie",
      "name": EVIL,
      "kind": "data",
      "use": "orphaned",
      "backup": True,
      "bytes": None,
    },
    {
      "app_id": "jellyfin",
      "name": "cache",
      "kind": "temp",
      "use": "idle",
      "backup": False,
      "bytes": 0,
    },
    {
      "app_id": "jellyfin",
      "name": "config",
      "kind": "data",
      "use": "idle",
      "backup": True,
      "bytes": 601653,
    },
  ],
  "kelso_dirs": [
    {"name": "run", "description": f"Loaded apps {EVIL}", "bytes": 1024**3},
  ],
  "volume_roots": [
    {
      "kind": "data",
      "path": "/k/volumes/data",
      "bytes": 25,
      "device": f"/dev/sda1 {EVIL}",
      "mountpoint": "/",
      "used": 75,
      "available": 25,
    },
    {
      "kind": "bulk",
      "path": "/mnt/gone",
      "bytes": None,
      "device": None,
      "mountpoint": None,
      "used": None,
      "available": None,
    },
  ],
}

HOST_VOLUMES = {
  "host_volumes": [
    {
      "tag": "kelso_conn",
      "path": "/k/var/conn",
      "readonly": False,
      "require_mount": False,
      "exists": True,
      "bytes": 0,
    },
    {
      "tag": "media",
      "path": f"/mnt/{EVIL}",
      "readonly": True,
      "require_mount": True,
      "exists": False,
      "bytes": None,
    },
  ]
}

BACKUPS = {
  "kelso_id": "3fa9c2d18b04e6a7",
  "schedule": "0 3 * * *",
  "keep": {"daily": 3, "weekly": 2, "monthly": 1, "manual": 5},
  "next_at": "2026-09-24T03:00:00Z",
  "overdue": False,
  "last_run": {
    "run": "20260923-090000",
    "time": "2026-09-23T09:00:00Z",
    "reason": "manual",
    "everything": True,
    "finished": True,
    "backed_up": ["kelso-ui", "mealie"],
    "failed": [],
  },
  "last_scheduled": {
    "run": "20260923-030000",
    "time": "2026-09-23T03:00:00Z",
    "reason": "scheduled",
    "everything": True,
    "finished": True,
    "backed_up": ["kelso-ui"],
    "failed": [f"mealie: {EVIL}"],
  },
  "last_scheduled_ok": {
    "run": "20260922-030000",
    "time": "2026-09-22T03:00:00Z",
    "reason": "scheduled",
    "everything": True,
    "finished": True,
    "backed_up": ["kelso-ui", "mealie"],
    "failed": [],
  },
  "scheduled_failures": [f"mealie: {EVIL}"],
  "destination": "/mnt/nas/kelso",
  "problem": None,
  "backups": [
    {
      "id": "20260923-030000",
      "app_id": "kelso-ui",
      "app_version": "0.6.0",
      "reason": "scheduled",
      "taken_at": "2026-09-23T03:00:00Z",
      "size": 48213,
      "includes": "tls, settings",
      "is_latest_pre_restore": False,
    },
    {
      "id": "20260920-120000",
      "app_id": EVIL,
      "app_version": "",
      "reason": "pre-restore",
      "taken_at": "2026-09-20T12:00:00Z",
      "size": 7340032,
      "includes": f"db; bulk: {EVIL}; unloaded",
      "is_latest_pre_restore": True,
    },
  ],
}

GATEWAY_PROVIDERS = {
  "gateway_providers": [
    {"tag": "web", "kind": "cloudflare_tunnel", "domain": "example.test"},
    {"tag": "odd name", "kind": "kelso_gw_remote", "domain": EVIL},
  ],
  "kinds": ["cloudflare_tunnel", "kelso_gw_remote"],
}

PUBLISHED_ROUTES = {
  "routes": [
    {
      "subdomain": "mealie",
      "url": "https://mealie.example.test",
      "destination": "10.0.0.5:41001",
      "app": "mealie",
    },
    {
      "subdomain": "nas",
      "url": f"https://nas.example.test/{EVIL}",
      "destination": EVIL,
      "app": None,
    },
  ]
}

PROVIDER_CONFIG = {
  "title": "gateway provider web (cloudflare_tunnel)",
  "note": f"Check it with `kelso route check web` {EVIL}",
  "missing": ["api_token"],
  "fields": [
    _field("domain", value="example.test", required=True),
    _field("api_token", secret=True, required=True),
  ],
}

NEW_PROVIDER_CONFIG = {
  "title": "gateway provider fresh (kelso_gw_remote)",
  "note": None,
  "missing": [],
  "fields": [],
}

CRON = {
  "cron": [
    {
      "app_id": "mealie",
      "job": "nightly",
      "command": "cleanup",
      "schedule": "0 3 * * *",
      "next_at": "2026-09-24T03:00:00+00:00",
      "status": "scheduled",
      "enabled": True,
    },
    {
      "app_id": "jellyfin",
      "job": EVIL,
      "command": "scan",
      "schedule": "0 4 * * *",
      "next_at": "2026-09-24T04:00:00+00:00",
      "status": "disabled",
      "enabled": False,
    },
  ]
}

CRON_RUNS = {
  "activity": [
    {
      "ts": "2026-09-23T03:00:04Z",
      "app_id": "mealie",
      "verb": "cron",
      "args": {"job": "nightly", "command": "cleanup"},
      "status": "ok",
      "duration_ms": 2100,
      "log": "2026-09-23T030002Z.mealie.cron.log",
      "available": True,
    },
  ]
}

BUILTINS = {
  "builtins": [
    {
      "verb": "host-metrics",
      "description": EVIL,
      "schedule": "*/5 * * * *",
      "every": "every 5 min",
      "enabled": True,
      "can_disable": True,
      "next_at": "2026-09-24T03:05:00+00:00",
      "last": {
        "id": "j1",
        "verb": "host-metrics",
        "state": "failed",
        "error": EVIL,
        "created_at": "2026-09-24T03:00:00+00:00",
        "started_at": "2026-09-24T03:00:00+00:00",
        "finished_at": "2026-09-24T03:00:01+00:00",
        "log": "x.log",
        "started_by": "kelso_ui",
      },
    },
    {
      "verb": "image-check",
      "description": "Check the loaded apps' images for newer builds",
      "schedule": "0 4 * * *",
      "every": "daily at 04:00",
      "enabled": False,
      "can_disable": True,
      "next_at": None,
      "last": None,
    },
    {
      "verb": "scheduled-backup",
      "description": "Back up every app and kelso itself",
      "schedule": None,
      "every": None,
      "enabled": True,
      "can_disable": False,
      "next_at": None,
      "last": None,
    },
  ]
}

CLEANUP_UNUSED = {
  "items": [
    {"kind": "image", "app": None, "detail": EVIL, "size": 30_000_000},
    {
      "kind": "routes",
      "app": "io.example.gone",
      "detail": "port and subdomain",
      "size": None,
    },
  ],
  "size": 30_000_000,
}

CLEANUP = {
  "unused": CLEANUP_UNUSED,
  "temp": {
    "apps": [
      {"app": EVIL, "size": 4_000_000, "running": False},
      {"app": "mealie", "size": 1_000_000, "running": True},
    ],
    "size": 4_000_000,
  },
}

ACTIVITY = {
  "activity": [
    {
      "ts": "2026-09-23T16:00:00Z",
      "app_id": "mealie",
      "verb": "cmd",
      "status": "detached",
      "duration_ms": 300000,
      "log": "2026-09-23T155500Z.mealie.cmd.log",
      "available": True,
      "started_by": "kelso_ui",
    },
    {
      "ts": "2026-09-23T15:03:04Z",
      "app_id": "kelso-ui",
      "verb": "backup",
      "status": "ok",
      "started_by": "kelso_ui",
      "duration_ms": 1505,
      "log": "2026-09-23T150302Z.kelso-ui.backup.log",
      "available": True,
    },
    {
      "ts": "2026-09-23T03:26:05Z",
      "app_id": None,
      "verb": "repo-update",
      "status": "failed",
      "duration_ms": None,
      "log": "x.log",
      "available": False,
    },
    {
      "ts": "2026-09-22T03:26:05Z",
      "app_id": EVIL,
      "verb": EVIL,
      "status": EVIL,
      "duration_ms": 4,
      "log": EVIL,
      "available": True,
    },
  ]
}

METRICS = {
  "since": 1790181950,
  "until": 1790185550,
  "metrics": {
    "host_cpu_used_ratio": [
      {"t": 1790182164, "v": 0.016},
      {"t": 1790182464, "v": 0.5},
      {"t": 1790185500, "v": 0.5},
    ],
    "host_mem_used_ratio": [],
    "host_drive_used_ratio/sda2": [{"t": 1790185550, "v": 0.42}],
    "cpu_used_ratio/immich": [{"t": 1790182250, "v": 1.2}, {"t": 1790185500, "v": 0.6}],
    "mem_used_bytes/immich": [{"t": 1790185500, "v": 2 * 1024**3}],
    "process_count/immich": [{"t": 1790185500, "v": 14}],
    # On sda2, which holds bulk; no disk here holds data.
    "volume_size_bytes/immich/bulk/photos": [{"t": 1790185500, "v": 512 * 1024**3}],
    "volume_size_bytes/immich/data/db": [{"t": 1790185500, "v": 1024**3}],
  },
}

# What kelso did during METRICS' hour, newest first, and one run before it.
LANE = {
  "activity": [
    {
      "ts": "2026-09-23T17:40:00Z",
      "app_id": "jellyfin",
      "verb": "cron",
      "args": {"job": EVIL},
      "status": "ok",
      "duration_ms": 100,
      "log": "x.log",
      "available": False,
      "started_by": "cron",
    },
    {
      "ts": "2026-09-23T17:30:00Z",
      "app_id": None,
      "verb": "scheduled-backup",
      "status": "error",
      "duration_ms": 60000,
      "log": "x.log",
      "available": False,
      "started_by": "kelsod",
    },
    {
      "ts": "2026-09-23T17:00:10Z",
      "app_id": "immich",
      "verb": "cron",
      "args": {"job": "tidy"},
      "status": "ok",
      "duration_ms": 200,
      "log": "x.log",
      "available": False,
      "started_by": "cron",
    },
    {
      "ts": "2026-09-23T17:00:05Z",
      "app_id": "immich",
      "verb": "restart",
      "status": "ok",
      "duration_ms": 4000,
      "log": "x.log",
      "available": False,
      "started_by": "kelso_ui",
    },
    {
      "ts": "2026-09-23T15:00:00Z",
      "app_id": "immich",
      "verb": "start",
      "status": "ok",
      "duration_ms": 900,
      "log": "x.log",
      "available": False,
      "started_by": "cli",
    },
  ]
}

METRICS["step"] = 300
METRICS["latest"] = {
  name: points[-1] for name, points in METRICS["metrics"].items() if points
}

ROLLED = {
  "since": 1790181950,
  "until": 1790185550,
  "step": 86400,
  "latest": METRICS["latest"],
  "metrics": {
    "host_cpu_used_ratio": [
      {"t": 1790182164, "v": 0.2, "min": 0.1, "max": 0.9},
      {"t": 1790182464, "v": 0.4, "min": 0.3, "max": 0.5},
    ],
  },
}

HOST = {
  "cpus": 6,
  "memory_bytes": 8 * 1024**3,
  "memory_used_bytes": 3 * 1024**3,
  "uptime_seconds": 12 * 86400 + 4 * 3600,
  "processes": 214,
  "load": [0.42, 0.38, 0.3],
  "disks": [
    {
      "device": "/dev/sda2",
      "mountpoint": "/",
      "total_bytes": 2 * 1024**4,
      "used_bytes": 1024**4,
      "holds": ["bulk", "backups", EVIL],
      "gauge": "host_drive_used_ratio/sda2",
    }
  ],
}

LOGS = {"app_id": "kelso-ui", "tail": 200, "text": f"main-1  | started\n{EVIL}\n"}


def _listed(app, detail):
  units = detail.get("units") or []
  return {
    **app,
    "description": detail.get("description") or "",
    "run_units": {
      "running": sum(1 for u in units if u.get("state") == "running"),
      "total": len(units),
    },
    "routes": detail.get("routes") or [],
    "issues": detail.get("issues") or [],
  }


DETAILS = {
  "kelso-ui": APP_DETAIL,
  "mealie": APP_BARE,
  "immich": APP_IMMICH,
  "jellyfin": APP_JELLYFIN,
}
APPS = [_listed(a, DETAILS[a["app_id"]]) if a["state"] == "loaded" else a for a in APPS]

GET = {
  "/version": {
    "kelso": "0.1.0",
    "api": 8,
    "hostname": f"tycho {EVIL}",
    "kelso_root": f"/home/kelso {EVIL}",
  },
  "/apps": {"apps": APPS},
  "/apps/kelso-ui": APP_DETAIL,
  "/apps/kelso-ui/config-request": APP_CONFIG,
  "/apps/kelso-ui/logs": LOGS,
  "/apps/kelso-ui/net": NET,
  "/apps/kelso-ui/diff": MANIFEST_DIFF,
  "/apps/kelso-ui@examples/diff": MANIFEST_DIFF,
  "/apps/mealie": APP_BARE,
  "/apps/immich": APP_IMMICH,
  "/apps/jellyfin": APP_JELLYFIN,
  "/apps/mealie/config-request": {"title": "mealie", "fields": [], "missing": []},
  "/catalog": CATALOG,
  "/repos": REPOS,
  "/volumes": VOLUMES,
  "/host-volumes": HOST_VOLUMES,
  "/config": {"text": f'# {EVIL}\n[repo.staples]\npath = "~/apps"\n'},
  "/backups": BACKUPS,
  "/backups/kelso-ui/20260923-030000/preview": RESTORE_PREVIEW,
  "/gateway-providers": GATEWAY_PROVIDERS,
  "/gateway-providers/web/config-request": PROVIDER_CONFIG,
  "/gateway-providers/web/routes": PUBLISHED_ROUTES,
  "/gateway-providers/fresh/config-request?kind=kelso_gw_remote": NEW_PROVIDER_CONFIG,
  "/activity?limit=2000": {
    "activity": sorted(
      LANE["activity"] + ACTIVITY["activity"], key=lambda run: run["ts"], reverse=True
    )
  },
  "/cron": CRON,
  "/builtins": BUILTINS,
  "/cleanup": CLEANUP,
  "/activity?verb=cron&limit=25": CRON_RUNS,
  "/activity/x.log": {"file": "x.log", "state": "ok", "text": "log text"},
  "/metrics?prefix=host_&hours=1": METRICS,
  "/metrics?prefix=&hours=24": METRICS,
  "/metrics?prefix=&hours=168": METRICS,
  "/metrics?prefix=&hours=720": ROLLED,
  "/metrics?prefix=&hours=8760": ROLLED,
  "/host": HOST,
  "/jobs/j1": {"id": "j1", "state": "done", "log": "x.log"},
}


RAW = {}


class FakeKelsod:
  def __init__(self):
    self.posts = []
    self.gets = []
    self.fail = None
    self.api = GET["/version"]["api"]
    fake = self

    class Handler(BaseHTTPRequestHandler):
      def log_message(self, *args):
        pass

      def _send(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

      def do_GET(self):
        if fake.fail:
          return self._send(500, {"error": fake.fail})
        path = unquote(self.path)
        fake.gets.append(path)
        if path == "/version":
          return self._send(200, {**GET["/version"], "api": fake.api})
        if path in GET:
          return self._send(200, GET[path])
        if path in RAW:
          kind, raw = RAW[path]
          self.send_response(200)
          self.send_header("Content-Type", kind)
          self.send_header("Content-Length", str(len(raw)))
          self.end_headers()
          return self.wfile.write(raw)
        return self._send(404, {"error": f"no fixture for {path}"})

      def _write(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"null")
        fake.posts.append((self.command, unquote(self.path), body))
        if fake.fail:
          return self._send(500, {"error": fake.fail})
        if self.path == "/jobs":
          return self._send(202, {"id": "j1", "state": "queued"})
        return self._send(200, {"ok": True})

      do_POST = _write
      do_DELETE = _write

    self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    self.address = f"127.0.0.1:{self.server.server_address[1]}"
    self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

  def start(self):
    self.thread.start()
    return self

  def stop(self):
    self.server.shutdown()


class FakeShell:
  def __init__(self):
    self.paths = []
    fake = self

    def handler(ws):
      path = ws.request.path
      fake.paths.append(path)
      if not path.startswith(("/apps/kelso-ui/shell", "/host/shell")):
        ws.send(b"mealie is not running\r\n")
        ws.close(4001, "mealie is not running")
        return
      for message in ws:
        if message == b"exit\r":
          ws.close(1000, "exited 0")
          return
        ws.send(message if isinstance(message, bytes) else b"ctl:" + message.encode())

    self.server = serve(handler, "127.0.0.1", 0, compression=None)
    self.address = f"127.0.0.1:{self.server.socket.getsockname()[1]}"
    self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

  def start(self):
    self.thread.start()
    return self
