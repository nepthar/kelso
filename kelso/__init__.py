import json
from importlib.metadata import distribution


def _source() -> dict:
  return json.loads(distribution("kelso").read_text("direct_url.json") or "{}")


def _version() -> str:
  dist = distribution("kelso")
  source = _source()
  commit = source.get("vcs_info", {}).get("commit_id")
  if commit:
    return f"{dist.version} ({commit[:7]})"
  if source.get("dir_info", {}).get("editable"):
    return f"{dist.version} (dev)"
  return dist.version


VERSION = _version()
# The commit kelso was built from and the repository it is in, when kelso was
# installed from git.
INSTALLED_COMMIT: str | None = _source().get("vcs_info", {}).get("commit_id")
INSTALLED_URL: str | None = _source().get("url") if INSTALLED_COMMIT else None
