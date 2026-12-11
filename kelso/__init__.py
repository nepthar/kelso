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
RELEASE = distribution("kelso").version
_VCS = _source().get("vcs_info", {})
# When kelso came from git: the repository, the tag or branch `uv tool install`
# was given, and the commit that was then.
INSTALLED_FROM: str | None = _source().get("url") if _VCS else None
INSTALLED_REF: str | None = _VCS.get("requested_revision")
INSTALLED_COMMIT: str | None = _VCS.get("commit_id")
