import asyncio
import socket
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import HTTPConnection

from kelso import VERSION
from kelso.daemon import shell
from kelso.jobs import JobRunner
from kelso.jobs.runner import set_builtin_enabled
from kelso.lib import views
from kelso.lib.apps import AppID
from kelso.lib.config import load_config_file
from kelso.lib.config_edit import (
  add_host_volume,
  remove_host_volume,
  set_host_volume,
)
from kelso.lib.configflow import ConfigResponse
from kelso.lib.configflow.app import app_config_request, apply_app_config
from kelso.lib.configflow.gateway_provider import (
  apply_gateway_provider_config,
  configurable_kinds,
  gateway_provider_config_request,
  resolve_gateway_provider,
)
from kelso.lib.icon import app_icon
from kelso.lib.kelso import KelsoCtx
from kelso.lib.kelsod_access import CALLER, CALLER_FORMS, Grant, Realm, check
from kelso.lib.lifecycle.cron import set_cron_enabled
from kelso.lib.lifecycle.routes import remove_published_route
from kelso.lib.lifecycle.shell import shell_command
from kelso.lib.lifecycle.volumes import remove_orphaned_volume
from kelso.lib.net import decide_many, net_view
from kelso.lib.sign_in import HostAddress, answer, ask_host
from kelso.lib.util import Identifier, validate_identifier

# Bumped when a response shape changes in a way a client would notice: the web
# UI ships separately from the daemon, and checks it.
API_VERSION = 5

CtxFactory = Callable[[], KelsoCtx]

# The logs page polls, so an uncapped `tail` would ask docker for an app's
# whole history every couple of seconds.
DEFAULT_TAIL = 200
MAX_TAIL = 2000

# What an app sends may not run in kelsod's origin, which on TCP is the admin realm.
ICON_HEADERS = {
  "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
  "X-Content-Type-Options": "nosniff",
}


class HostVolumeBody(BaseModel):
  model_config = ConfigDict(extra="forbid")

  path: str
  readonly: bool = False
  require_mount: bool = False


class NewHostVolume(HostVolumeBody):
  tag: str


class ConfigValues(BaseModel):
  model_config = ConfigDict(extra="forbid")

  values: dict[str, str] = Field(default_factory=dict)


class AppConfigValues(ConfigValues):
  unset: list[str] = Field(default_factory=list)


class NetDecisions(BaseModel):
  model_config = ConfigDict(extra="forbid")

  decisions: dict[str, str | None]


class Enabled(BaseModel):
  model_config = ConfigDict(extra="forbid")

  enabled: bool


class JobSubmission(BaseModel):
  model_config = ConfigDict(extra="forbid")

  verb: str
  args: dict[str, str] = Field(default_factory=dict)
  # kelso-ui sends `kelso_ui`.
  started_by: Identifier


def _ctx(request: Request) -> KelsoCtx:
  return request.app.state.ctx_factory()


def _runner(request: Request) -> JobRunner:
  return request.app.state.jobs


Ctx = Annotated[KelsoCtx, Depends(_ctx)]
Jobs = Annotated[JobRunner, Depends(_runner)]


def _started_by_refusal(started_by: str) -> str | None:
  if not started_by:
    return "started_by is required, e.g. ?started_by=kelso_ui"
  try:
    validate_identifier(started_by)
  except ValueError as e:
    return f"started_by: {e}"
  return None


def _ctx_again(ctx: KelsoCtx) -> KelsoCtx:
  return KelsoCtx(load_config_file(ctx.config.config_path))


def _listener(server: tuple[str, int | None] | None) -> str | int | None:
  # uvicorn gives a unix socket's path and no port. A TCP listener is its port:
  # on 0.0.0.0 the address is whichever one the caller reached.
  if server is None:
    return None
  return server[0] if server[1] is None else server[1]


async def _grant(conn: HTTPConnection, realm: Realm) -> Grant:
  kind, _, token = conn.headers.get("authorization", "").partition(" ")
  ctx_factory = conn.app.state.ctx_factory
  grant = None
  if kind.lower() == "bearer" and token.strip():
    grant = await run_in_threadpool(lambda: check(ctx_factory().config, token.strip()))
  if grant is None:
    raise HTTPException(
      401,
      "kelsod over HTTPS takes Authorization: Bearer <token>; "
      f"`kelso access new {realm} <caller>` makes a token",
    )
  return grant


def _reaching(realm: Realm):
  async def reaches(conn: HTTPConnection) -> None:
    caller = conn.headers.get("kelso-caller")
    if caller is not None and not CALLER.fullmatch(caller):
      raise HTTPException(400, f"Kelso-Caller is {CALLER_FORMS}; got {caller!r}")
    if conn.url.scheme in ("https", "wss"):
      grant = await _grant(conn, realm)
      if caller not in (None, grant.caller):
        raise HTTPException(
          403, f"This token was issued to {grant.caller}, not {caller}"
        )
      held, caller = grant.realm, grant.caller
    else:
      held = conn.app.state.realms.get(_listener(conn.scope.get("server")))
      if held is None:
        raise HTTPException(
          403, "This connection came in on no kelsod socket or port: it reaches nothing"
        )
    if not held.grants(realm):
      raise HTTPException(
        403,
        f"{conn.url.path} is in the {realm} realm, which this {held} access "
        "does not reach",
      )
    conn.state.realm = held
    conn.state.caller = caller

  return Depends(reaches)


def create_app(ctx_factory: CtxFactory, jobs: JobRunner) -> FastAPI:
  app = FastAPI(
    title="Kelso admin API",
    version=f"{VERSION} (api {API_VERSION})",
    description="Read kelso state, and run kelso verbs as jobs.",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
  )
  app.state.ctx_factory = ctx_factory
  app.state.jobs = jobs
  # Listener (unix socket path or TCP port) to the realm it proves; the server
  # fills it in.
  app.state.realms = {}
  routers = {realm: APIRouter(dependencies=[_reaching(realm)]) for realm in Realm}
  admin = routers[Realm.ADMIN]

  @app.exception_handler(StarletteHTTPException)
  def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

  @app.exception_handler(RequestValidationError)
  def _bad_body(request: Request, exc: RequestValidationError) -> JSONResponse:
    problems = "; ".join(
      f"{'.'.join(str(p) for p in error['loc'] if p != 'body') or 'body'}: "
      f"{error['msg']}"
      for error in exc.errors()
    )
    return JSONResponse({"error": f"Invalid request body: {problems}"}, 400)

  @admin.get("/openapi.json", include_in_schema=False)
  def get_openapi() -> dict:
    return app.openapi()

  @admin.get("/docs", include_in_schema=False)
  def get_docs() -> HTMLResponse:
    return get_swagger_ui_html(openapi_url="/openapi.json", title=app.title)

  @admin.get("/redoc", include_in_schema=False)
  def get_redoc() -> HTMLResponse:
    return get_redoc_html(openapi_url="/openapi.json", title=app.title)

  @admin.get("/", tags=["meta"])
  @admin.get("/version", tags=["meta"])
  def get_version(ctx: Ctx) -> dict:
    return {
      "kelso": VERSION,
      "api": API_VERSION,
      "hostname": socket.gethostname(),
      "kelso_root": str(ctx.config.kelso_root),
    }

  @admin.get("/apps", tags=["apps"])
  def list_apps(ctx: Ctx) -> dict:
    return {"apps": views.apps_view(ctx)}

  @admin.get("/catalog", tags=["catalog"])
  def list_catalog(ctx: Ctx) -> dict:
    return {
      "catalogs": views.catalog_view(ctx),
      "contested": views.contested_view(ctx),
    }

  @admin.get("/repos", tags=["catalog"])
  def list_repos(ctx: Ctx) -> dict:
    return {"repos": views.repos_view(ctx)}

  @admin.get("/apps/{app_id}", tags=["apps"])
  def get_app(app_id: str, ctx: Ctx) -> dict:
    try:
      resolved = AppID(app_id)
    except ValueError:
      raise HTTPException(404, f"No app {app_id!r}") from None
    try:
      return views.app_view(resolved, ctx)
    except (ValueError, RuntimeError) as e:
      raise HTTPException(404, str(e)) from e

  @admin.get("/apps/{app_id}/logs", tags=["apps"])
  def get_app_logs(app_id: str, ctx: Ctx, tail: int = DEFAULT_TAIL) -> dict:
    if not 1 <= tail <= MAX_TAIL:
      raise HTTPException(400, f"tail must be between 1 and {MAX_TAIL}")
    try:
      return views.app_logs_view(ctx.resolve_app_id(app_id), ctx, tail=tail)
    except (ValueError, RuntimeError) as e:
      raise HTTPException(404, str(e)) from e

  @admin.get("/apps/{app_id}/net", tags=["apps"])
  def get_app_net(app_id: str, ctx: Ctx) -> dict:
    try:
      spec = ctx.require_loaded_spec(ctx.resolve_app_id(app_id))
    except (ValueError, RuntimeError) as e:
      raise HTTPException(404, str(e)) from e
    try:
      return net_view(spec, ctx)
    except RuntimeError as e:
      raise HTTPException(502, str(e)) from e

  @admin.post("/apps/{app_id}/net", tags=["apps"])
  def post_app_net(app_id: str, body: NetDecisions, ctx: Ctx) -> dict:
    try:
      resolved = ctx.resolve_app_id(app_id)
      with ctx.locked(f"net {resolved}", resolved):
        spec = ctx.require_loaded_spec(resolved)
        decide_many(spec, body.decisions, ctx)
        return net_view(spec, ctx)
    except (ValueError, RuntimeError) as e:
      raise HTTPException(400, str(e)) from e

  @admin.websocket("/apps/{app_id}/shell")
  async def app_shell(
    websocket: WebSocket, app_id: str, started_by: str = "", unit: str = "main"
  ):
    refusal = shell.network_refusal(websocket) or _started_by_refusal(started_by)
    if refusal:
      await shell.refuse(websocket, refusal)
      return
    try:
      ctx = await asyncio.to_thread(ctx_factory)
      cmd = await asyncio.to_thread(
        lambda: shell_command(app_id, unit, ctx, announce_pid=True)
      )
    except (ValueError, RuntimeError) as e:
      await shell.refuse(websocket, str(e))
      return
    await shell.serve(websocket, cmd, ctx, started_by=started_by)

  @admin.websocket("/host/shell")
  async def host_shell(websocket: WebSocket, started_by: str = ""):
    refusal = shell.network_refusal(websocket) or _started_by_refusal(started_by)
    if refusal:
      await shell.refuse(websocket, refusal)
      return
    ctx = await asyncio.to_thread(ctx_factory)
    await shell.serve_host(websocket, ctx, started_by=started_by)

  @admin.get("/apps/{app_id}/config-request", tags=["config"])
  def get_app_config_request(app_id: str, ctx: Ctx) -> dict:
    try:
      resolved = ctx.resolve_app_id(app_id)
      spec = ctx.loaded_spec(resolved) or ctx.bundle_spec(resolved)
    except (ValueError, RuntimeError) as e:
      raise HTTPException(404, str(e)) from e
    return views.config_request_view(app_config_request(spec, ctx))

  @admin.post("/apps/{app_id}/config-response", tags=["config"])
  def apply_app_config_response(app_id: str, body: AppConfigValues, ctx: Ctx) -> dict:
    try:
      resolved = ctx.resolve_app_id(app_id)
      with ctx.locked(f"config {resolved}", resolved):
        spec = ctx.loaded_spec(resolved) or ctx.bundle_spec(resolved)
        response = ConfigResponse(body.values, tuple(body.unset))
        apply_app_config(spec, response, ctx)
    except (ValueError, RuntimeError) as e:
      raise HTTPException(400, str(e)) from e
    return views.config_request_view(app_config_request(spec, _ctx_again(ctx)))

  @admin.get("/gateway-providers", tags=["config"])
  def list_gateway_providers(ctx: Ctx) -> dict:
    return {
      "gateway_providers": views.gateway_providers_view(ctx),
      "kinds": configurable_kinds(),
    }

  @admin.get("/gateway-providers/{tag}/config-request", tags=["config"])
  def get_gateway_provider_config_request(tag: str, ctx: Ctx, kind: str = "") -> dict:
    try:
      provider = resolve_gateway_provider(tag, ctx, kind)
    except ValueError as e:
      raise HTTPException(400, str(e)) from e
    return views.config_request_view(
      gateway_provider_config_request(tag, provider, ctx)
    )

  @admin.post("/gateway-providers/{tag}/config-response", tags=["config"])
  def apply_gateway_provider_config_response(
    tag: str, body: ConfigValues, ctx: Ctx, kind: str = ""
  ) -> dict:
    try:
      with ctx.kelso_lock(f"gateway-provider {tag}"):
        provider = resolve_gateway_provider(tag, ctx, kind)
        apply_gateway_provider_config(
          tag, provider, ConfigResponse(values=body.values), ctx
        )
    except (ValueError, RuntimeError) as e:
      raise HTTPException(400, str(e)) from e
    return {"gateway_providers": views.gateway_providers_view(_ctx_again(ctx))}

  @admin.get("/gateway-providers/{tag}/routes", tags=["routes"])
  def list_published_routes(tag: str, ctx: Ctx) -> dict:
    if tag not in ctx.config.gateway_providers:
      raise HTTPException(404, f"No gateway provider {tag!r}")
    try:
      return {"routes": views.published_routes_view(ctx, tag)}
    except (ValueError, RuntimeError) as e:
      raise HTTPException(502, str(e)) from e

  @admin.delete("/gateway-providers/{tag}/routes/{subdomain}", tags=["routes"])
  def delete_published_route(tag: str, subdomain: str, ctx: Ctx) -> dict:
    if tag not in ctx.config.gateway_providers:
      raise HTTPException(404, f"No gateway provider {tag!r}")
    try:
      with ctx.kelso_lock(f"route remove {subdomain} {tag}"):
        remove_published_route(tag, subdomain, ctx)
    except (ValueError, RuntimeError) as e:
      raise HTTPException(400, str(e)) from e
    return {"removed": subdomain}

  @admin.get("/host", tags=["host"])
  def get_host(ctx: Ctx) -> dict:
    return views.host_view(ctx)

  @admin.get("/config", tags=["host"])
  def get_config(ctx: Ctx) -> dict:
    return {"text": ctx.config.config_path.read_text()}

  @admin.get("/volumes", tags=["volumes"])
  def list_volumes(ctx: Ctx) -> dict:
    return {
      "volumes": views.volumes_view(ctx),
      "kelso_dirs": views.kelso_dirs_view(ctx),
      "volume_roots": views.volume_roots_view(ctx),
    }

  @admin.delete("/volumes/{app_id}/{name}", tags=["volumes"])
  def delete_orphaned_volume(app_id: str, name: str, ctx: Ctx) -> dict:
    try:
      app = AppID(app_id)
      with ctx.locked(f"volume rm {app} {name}", app):
        remove_orphaned_volume(app, name, ctx)
    except (ValueError, RuntimeError) as e:
      raise HTTPException(400, str(e)) from e
    return {"volumes": views.volumes_view(ctx)}

  @admin.get("/host-volumes", tags=["host volumes"])
  def list_host_volumes(ctx: Ctx) -> dict:
    return {"host_volumes": views.host_volumes_view(ctx)}

  @admin.get("/backups", tags=["backups"])
  def list_backups(ctx: Ctx) -> dict:
    return views.backups_view(ctx)

  @admin.post("/host-volumes", status_code=201, tags=["host volumes"])
  def create_host_volume(body: NewHostVolume, ctx: Ctx) -> dict:
    try:
      with ctx.kelso_lock(f"host-volume add {body.tag}"):
        add_host_volume(
          ctx,
          body.tag,
          body.path,
          readonly=body.readonly,
          require_mount=body.require_mount,
        )
    except (ValueError, RuntimeError) as e:
      raise HTTPException(400, str(e)) from e
    return {"host_volumes": views.host_volumes_view(_ctx_again(ctx))}

  @admin.put("/host-volumes/{tag}", tags=["host volumes"])
  def replace_host_volume(tag: str, body: HostVolumeBody, ctx: Ctx) -> dict:
    if tag not in ctx.config.host_volumes:
      raise HTTPException(404, f"No host volume {tag!r}")
    try:
      with ctx.kelso_lock(f"host-volume set {tag}"):
        set_host_volume(
          ctx,
          tag,
          body.path,
          readonly=body.readonly,
          require_mount=body.require_mount,
        )
    except (ValueError, RuntimeError) as e:
      raise HTTPException(400, str(e)) from e
    return {"host_volumes": views.host_volumes_view(_ctx_again(ctx))}

  @admin.delete("/host-volumes/{tag}", tags=["host volumes"])
  def delete_host_volume(tag: str, ctx: Ctx) -> dict:
    if tag not in ctx.config.host_volumes:
      raise HTTPException(404, f"No host volume {tag!r}")
    try:
      with ctx.kelso_lock(f"host-volume rm {tag}"):
        remove_host_volume(ctx, tag)
    except (ValueError, RuntimeError) as e:
      raise HTTPException(400, str(e)) from e
    return {"host_volumes": views.host_volumes_view(_ctx_again(ctx))}

  @admin.get("/cron", tags=["cron"])
  def list_cron(ctx: Ctx) -> dict:
    return {"cron": views.cron_view(ctx)}

  @admin.post("/cron/{app_id}/{job}", tags=["cron"])
  def enable_cron(app_id: str, job: str, body: Enabled, ctx: Ctx) -> dict:
    try:
      app = ctx.resolve_app_id(app_id)
      with ctx.app_lock(app, f"cron {app} {job}"):
        set_cron_enabled(ctx, app, job, body.enabled)
    except (ValueError, RuntimeError) as e:
      raise HTTPException(400, str(e)) from e
    return {}

  @admin.get("/builtins", tags=["cron"])
  def list_builtins(ctx: Ctx, jobs: Jobs) -> dict:
    return {"builtins": jobs.builtins(ctx)}

  @admin.post("/builtins/{verb}", tags=["cron"])
  def enable_builtin(verb: str, body: Enabled, ctx: Ctx) -> dict:
    try:
      with ctx.kelso_lock(f"cron {verb}"):
        set_builtin_enabled(ctx, verb, body.enabled)
    except (ValueError, RuntimeError) as e:
      raise HTTPException(400, str(e)) from e
    return {}

  @admin.get("/cleanup", tags=["host"])
  def get_cleanup(ctx: Ctx) -> dict:
    return views.cleanup_view(ctx)

  @admin.get("/activity", tags=["activity"])
  def list_activity(
    ctx: Ctx, app: str | None = None, verb: str | None = None, limit: int = 20
  ) -> dict:
    try:
      return {"activity": views.activity_view(ctx, app=app, verb=verb, limit=limit)}
    except ValueError as e:
      raise HTTPException(400, str(e)) from e

  @admin.get("/activity/{filename}", tags=["activity"])
  def get_activity_log(filename: str, ctx: Ctx) -> dict:
    try:
      return views.activity_log_view(ctx, filename)
    except ValueError as e:
      raise HTTPException(404, str(e)) from e

  @admin.get("/jobs", tags=["jobs"])
  def list_jobs(jobs: Jobs) -> dict:
    return {"jobs": jobs.list()}

  @admin.post("/jobs", status_code=202, tags=["jobs"])
  def submit_job(submission: JobSubmission, ctx: Ctx, jobs: Jobs) -> dict:
    try:
      return jobs.submit(
        submission.verb, submission.args, ctx, started_by=submission.started_by
      )
    except (ValueError, RuntimeError) as e:
      raise HTTPException(400, str(e)) from e

  @admin.get("/jobs/{job_id}", tags=["jobs"])
  def get_job(job_id: str, jobs: Jobs) -> dict:
    job = jobs.get(job_id)
    if job is None:
      raise HTTPException(404, f"No job {job_id!r}")
    return job

  @routers[Realm.APP].get("/metrics", tags=["metrics"])
  def get_metrics(ctx: Ctx, prefix: str = "", hours: int = 1) -> dict:
    if hours < 1:
      raise HTTPException(400, "hours must be >= 1")
    try:
      return views.metrics_view(ctx, prefix, hours)
    except ValueError as e:
      raise HTTPException(400, str(e)) from e

  @routers[Realm.APP].get("/apps/{app_id}/icon", tags=["apps"])
  def get_app_icon(app_id: str, ctx: Ctx) -> Response:
    try:
      found = app_icon(AppID(app_id), ctx)
    except ValueError:
      found = None
    if found is None:
      raise HTTPException(404, f"No icon for {app_id!r}")
    kind, body = found
    return Response(body, media_type=kind, headers=ICON_HEADERS)

  @routers[Realm.SIGN_IN].post("/sign-in", tags=["sign-in"])
  def sign_in(request: dict[str, Any]) -> dict:
    try:
      if "host" not in request:
        return answer(request, ctx_factory())
      address = HostAddress(request.pop("host"), request.pop("user", None))
    except ValueError as e:
      raise HTTPException(400, str(e)) from None
    except RuntimeError as e:
      raise HTTPException(502, str(e)) from None
    try:
      return ask_host(address, request)
    except RuntimeError as e:
      raise HTTPException(502, str(e)) from None

  for router in routers.values():
    app.include_router(router)
  return app
