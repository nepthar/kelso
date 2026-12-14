from fastapi.testclient import TestClient

from kelso.daemon.api import create_app
from kelso.jobs import JobRunner
from kelso.lib.kelsod_access import Realm


def kelsod_client(
  ctx_factory, realm: Realm | None = Realm.ADMIN, jobs: JobRunner | None = None, **kw
) -> TestClient:
  app = create_app(ctx_factory, jobs or JobRunner(ctx_factory))
  if realm is not None:
    # A TestClient request arrives on port 80 of whichever host its URL names.
    app.state.realms[80] = realm
  return TestClient(app, **kw)
