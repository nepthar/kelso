import io
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

from kelso.lib.image_pins import canonical_ref_key, canonical_repo, split_image_ref
from kelso.lib.restic import RESTIC_IMAGE

_YAML = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

try:
  from . import fakerestic
except ImportError:  # As `bin/docker`, with tests/ itself on the path.
  import fakerestic  # type: ignore[no-redef]

DOCKER = "docker"


class FakeDocker:
  def __init__(self, state: Path, log: Path):
    self.state = state
    self.log = log

  def _containers(self) -> list[dict]:
    return json.loads(self.state.read_text()) if self.state.exists() else []

  @property
  def kproxy_path(self) -> Path:
    return self.state.with_name("fake-kproxy.json")

  @property
  def images_path(self) -> Path:
    return self.state.with_name("docker-images")

  @property
  def registry_path(self) -> Path:
    return self.state.with_name("fake-registry.json")

  def _images(self) -> list[dict]:
    path = self.images_path
    return json.loads(path.read_text()) if path.exists() else []

  def _registry(self) -> dict | None:
    path = self.registry_path
    return json.loads(path.read_text()) if path.exists() else None

  def _canon_tag(self, ref: str) -> tuple[str, str] | None:
    repo, tag, _ = split_image_ref(ref)
    return (canonical_repo(repo), tag or "latest") if repo else None

  def _find_image(self, ref: str, *, platform: str | None = None) -> dict | None:
    images = self._images()
    want_key = canonical_ref_key(ref)
    req_canon = self._canon_tag(ref)
    for img in images:
      if platform and img.get("Platform") and img["Platform"] != platform:
        continue
      img_id = img.get("ID", "")
      if img_id and (
        ref == img_id or ref.removeprefix("sha256:") == img_id.removeprefix("sha256:")
      ):
        return img
      if want_key is not None:
        for rd in img.get("RepoDigests") or ():
          if canonical_ref_key(rd) == want_key:
            return img
        repo, digest = img.get("Repository", ""), img.get("Digest", "")
        if repo and digest and canonical_ref_key(f"{repo}@{digest}") == want_key:
          return img
      elif req_canon is not None:
        repo, tag = img.get("Repository", ""), img.get("Tag", "")
        if repo and tag and "<none>" not in (repo, tag):
          if (canonical_repo(repo), tag) == req_canon:
            return img
    return None

  def _record_pulled(
    self, ref: str, digest: str, img_id: str, *, platform: str | None = None
  ) -> None:
    repo, tag, _ = split_image_ref(ref)
    images = self._images()
    if tag is not None:
      want = self._canon_tag(ref)
      for img in images:
        if (
          img.get("Repository")
          and img.get("Tag") not in (None, "", "<none>")
          and (canonical_repo(img["Repository"]), img["Tag"]) == want
          and img.get("ID") != img_id
        ):
          img["Tag"] = "<none>"
    existing = next((i for i in images if i.get("ID") == img_id), None)
    dref = f"{repo}@{digest}"
    if existing is None:
      rec = {
        "ID": img_id,
        "Repository": repo,
        "Tag": tag or "<none>",
        "Digest": digest,
        "RepoDigests": [dref],
        "Size": "10MB",
      }
      if platform:
        rec["Platform"] = platform
      images.append(rec)
    else:
      if tag is not None:
        existing["Repository"] = repo
        existing["Tag"] = tag
      existing["Digest"] = digest
      if platform:
        existing["Platform"] = platform
      rds = list(existing.get("RepoDigests") or [])
      if dref not in rds:
        rds.append(dref)
      existing["RepoDigests"] = rds
    self.images_path.write_text(json.dumps(images))

  def _lookup_registry(self, ref: str, reg: dict) -> tuple[str, str, str | None] | None:
    key = canonical_ref_key(ref)
    if key is not None:
      for k, entry in (reg.get("digests") or {}).items():
        if canonical_ref_key(k) == key:
          return key[1], entry["id"], entry.get("platform")
      return None
    want = self._canon_tag(ref)
    for k, entry in (reg.get("tags") or {}).items():
      if self._canon_tag(k) == want:
        return entry["digest"], entry["id"], entry.get("platform")
    return None

  def call(self, args: list[str], cwd: Path, stdout=None, stderr=None, env=None):
    app_volumes = cwd / "volumes" / "app"
    app_links = (
      {p.name: os.readlink(p) for p in sorted(app_volumes.iterdir())}
      if app_volumes.is_dir()
      else {}
    )
    with self.log.open("a") as f:
      # Resolved, as a child's `os.getcwd()` would report it.
      f.write(
        json.dumps({"args": args, "cwd": os.path.realpath(cwd), "app_links": app_links})
        + "\n"
      )

    containers = self._containers()
    out: list[str] = []
    if args[:3] == ["compose", "up", "-d"]:
      app_id, project, services = _compose_app(cwd)
      containers = [c for c in containers if c["app_id"] != app_id]
      img_ref = services.get("main", {}).get("image", "")
      found_img = self._find_image(img_ref) if img_ref else None
      containers.append(
        {
          "app_id": app_id,
          "run_unit": "main",
          "id": "fake-container",
          "state": "running",
          "project": project,
          "image": img_ref,
          "image_id": found_img["ID"] if found_img else "",
        }
      )
      self.state.write_text(json.dumps(containers))
    elif args[:3] == ["compose", "up", "--exit-code-from"]:
      unit = args[3]
      exits = self.state.with_name("fake-await-exit")
      code = int(exits.read_text()) if exits.exists() else 0
      return code, f"{unit} says hello\n", ""
    elif args[:2] == ["compose", "down"] or (
      args[:2] == ["compose", "-p"] and args[3:] == ["down"]
    ):
      if args[1] == "-p":
        containers = [c for c in containers if c.get("project") != args[2]]
      else:
        app_id, _, _ = _compose_app(cwd)
        # kproxy writes what it saw as it stops; canned under "stats-file".
        canned = (
          json.loads(self.kproxy_path.read_text()) if self.kproxy_path.exists() else {}
        )
        if "stats-file" in canned.get(app_id, {}) and (cwd / "kproxy").is_dir():
          (cwd / "kproxy" / "stats.json").write_text(
            json.dumps(canned[app_id]["stats-file"])
          )
        containers = [c for c in containers if c["app_id"] != app_id]
      if containers:
        self.state.write_text(json.dumps(containers))
      else:
        self.state.unlink(missing_ok=True)
    elif args[:2] == ["compose", "logs"]:
      app_id, _, _ = _compose_app(cwd)
      for container in containers:
        if container["app_id"] == app_id:
          out.append(f"{container['run_unit']}-1  | hello from {container['run_unit']}")
    elif args[0] == "run" and RESTIC_IMAGE in args:
      return fakerestic.run(args, dict(env or os.environ))
    elif args[0] == "run" and "stat" in args:
      # `show_to_docker`: only Docker Desktop's VM has anything to learn from it.
      return 0, "", ""
    elif args[0] == "run":
      # `docker run --rm -v HOST:HOST ... IMAGE sh -c SCRIPT`, kelso's stand-in
      # for sudo (kelso/lib/rootfs.py). Every bind maps a host path
      # to itself, so running the script right here is faithful to what the
      # container would do -- the only thing the real one adds is root, which a
      # test has no way to want. `sh` is cheap to start, and the script's work
      # (tar, cp, rm) is what the test is about.
      if args[-3:-1] != ["sh", "-c"]:
        return 1, "", "fake docker: unexpected `docker run` shape: " + " ".join(args)
      return subprocess.run(["sh", "-c", args[-1]], stdout=stdout, stderr=stderr)
    elif args[:2] == ["ps", "-a"]:
      for c in containers:
        out.append(
          json.dumps(
            {
              "ID": c["id"],
              "Names": f"{c['app_id']}-{c['run_unit']}-1",
              "State": c["state"],
              "Status": c.get("status", ""),
              "Image": c.get("image", ""),
              "Labels": f"kelso.app_id={c['app_id']},kelso.run_unit={c['run_unit']}",
            }
          )
        )
    elif args[:2] == ["image", "ls"]:
      out += [json.dumps(image) for image in self._images()]
    elif args[:2] == ["image", "inspect"]:
      fmt = args[args.index("--format") + 1] if "--format" in args else None
      platform = args[args.index("--platform") + 1] if "--platform" in args else None
      rest = args[2:]
      target = next(
        a
        for i, a in enumerate(rest)
        if a not in ("--format", "--platform")
        and (i == 0 or rest[i - 1] not in ("--format", "--platform"))
      )
      found = self._find_image(target, platform=platform)
      if found is None:
        if fmt in (None, "json") and self._registry() is None:
          return 0, "", ""
        return 1, "", f"Error: No such image: {target}\n"
      if fmt == "{{json .RepoDigests}}":
        return 0, json.dumps(found.get("RepoDigests") or []) + "\n", ""
      if fmt == "{{.Id}}":
        return 0, found["ID"] + "\n", ""
      return 0, json.dumps([found]) + "\n", ""
    elif args[:1] == ["inspect"] and "--format" in args:
      fmt = args[args.index("--format") + 1]
      target = args[-1]
      found_c = next((c for c in containers if c.get("id") == target), None)
      if found_c is None:
        return 1, "", f"Error: No such object: {target}\n"
      if fmt == "{{.Image}}":
        return 0, found_c.get("image_id", "") + "\n", ""
      return 0, json.dumps([found_c]) + "\n", ""
    elif args[:2] == ["buildx", "version"]:
      reg = self._registry()
      if reg is not None and reg.get("buildx", True):
        return 0, "github.com/docker/buildx v0.18.0\n", ""
      return 1, "", "docker: 'buildx' is not a docker command.\n"
    elif args[:3] == ["buildx", "imagetools", "inspect"]:
      reg = self._registry()
      target = args[-1]
      if reg is None or reg.get("offline"):
        return 1, "", f"ERROR: registry unreachable for {target}\n"
      resolved = self._lookup_registry(target, reg)
      if resolved is None:
        return 1, "", f"ERROR: {target}: not found\n"
      return 0, json.dumps(resolved[0]) + "\n", ""
    elif args[:1] == ["pull"]:
      reg = self._registry()
      if reg is None:
        return 0, "", ""
      platform = args[args.index("--platform") + 1] if "--platform" in args else None
      target = args[-1]
      if reg.get("offline"):
        return 1, "", f"Error response from daemon: registry unreachable for {target}\n"
      resolved = self._lookup_registry(target, reg)
      if resolved is None:
        return 1, "", f"Error response from daemon: manifest for {target} not found\n"
      digest, img_id, img_platform = resolved
      self._record_pulled(target, digest, img_id, platform=img_platform or platform)
      return 0, f"Digest: {digest}\nStatus: Downloaded image for {target}\n", ""
    elif args[:2] == ["image", "rm"]:
      names = set(args[2:])
      images = self._images()
      gone = [i for i in images if names & {i["ID"], f"{i['Repository']}:{i['Tag']}"}]
      in_use = {c.get("image") for c in containers}
      if names & in_use:
        return 1, "", "conflict: image is being used by a container"
      kept = [i for i in images if i not in gone]
      self.images_path.write_text(json.dumps(kept))
    elif args[:4] == ["compose", "exec", "-T", "kproxy"]:
      # `/kproxy admin -admin SOCK METHOD PATH [BODY]`. Answers come from
      # `fake-kproxy.json` beside the state: {app_id: {"GET /stats": {...}}}.
      if not any(c["app_id"] == cwd.name for c in containers):
        return 1, "", 'service "kproxy" is not running'
      method, path = args[8], args[9]
      answers = self.kproxy_path
      canned = json.loads(answers.read_text()) if answers.exists() else {}
      answer = canned.get(cwd.name, {}).get(f"{method} {path}")
      if answer is not None:
        out.append(json.dumps(answer))
    elif args[0] == "version":
      out.append(json.dumps({"Server": {"Version": "29.0.0"}}))
    elif args[0] == "stats":
      for c in containers:
        if c.get("state") != "running":
          continue
        out.append(
          json.dumps(
            {
              "ID": c["id"],
              "Name": f"{c['app_id']}-{c['run_unit']}-1",
              "CPUPerc": c.get("cpu_perc", "0.00%"),
              "MemUsage": c.get("mem_usage", "0B / 0B"),
              "PIDs": c.get("pids", "0"),
            }
          )
        )
    return 0, "".join(line + "\n" for line in out), ""


def _compose_app(cwd: Path) -> tuple[str, str, dict]:
  compose = cwd / "compose.yml"
  doc = (
    (yaml.load(compose.read_text(), Loader=_YAML) or {}) if compose.is_file() else {}
  )
  return cwd.name, str(doc.get("name") or ""), dict(doc.get("services") or {})


# Logs each call: with check=False a refusal looks just like "no containers".
class GuardDocker:
  def __init__(self, log: Path):
    self.log = log

  def call(self, args: list[str], cwd: Path, stdout=None, stderr=None, env=None):
    invocation = "docker " + " ".join(args)
    with self.log.open("a") as f:
      f.write(invocation + "\n")
    return (
      1,
      "",
      f"tests must not shell out to the real docker daemon, but one invoked: {invocation}\n",
    )


class _Finished:
  def __init__(self, args, returncode: int, output: str):
    self.args = args
    self.returncode: int | None = None
    self._code = returncode
    self.stdout = io.StringIO(output)

  def wait(self, timeout=None) -> int:
    self.returncode = self._code
    return self._code

  def poll(self) -> int:
    return self.wait()

  def kill(self) -> None:
    pass


class FakeSubprocess:
  PIPE = subprocess.PIPE
  STDOUT = subprocess.STDOUT
  DEVNULL = subprocess.DEVNULL
  CompletedProcess = subprocess.CompletedProcess
  TimeoutExpired = subprocess.TimeoutExpired

  def __init__(self, docker):
    self.docker = docker

  @staticmethod
  def _is_docker(argv) -> bool:
    return bool(argv) and argv[0] == DOCKER

  def run(
    self,
    argv,
    *,
    cwd=None,
    capture_output=False,
    text=False,
    env=None,
    stdout=None,
    stderr=None,
    **kwargs,
  ):
    if not self._is_docker(argv):
      return subprocess.run(
        argv,
        cwd=cwd,
        capture_output=capture_output,
        text=text,
        env=env,
        stdout=stdout,
        stderr=stderr,
        **kwargs,
      )
    where = Path(cwd) if cwd else Path.cwd()
    result = self.docker.call(
      list(argv[1:]), where, stdout=stdout, stderr=stderr, env=env
    )
    if isinstance(result, subprocess.CompletedProcess):
      return result
    code, out, err = result
    if capture_output or stdout == subprocess.PIPE or stderr == subprocess.PIPE:
      if not text:
        out, err = out.encode(), err.encode()
      return subprocess.CompletedProcess(argv, code, out, err)
    # Not captured: a real child would have written to kelso's own stdout and
    # stderr file descriptors, not to whatever `sys.stdout` is rebound to.
    if out:
      os.write(1, out.encode())
    if err:
      os.write(2, err.encode())
    return subprocess.CompletedProcess(argv, code)

  def Popen(
    self, argv, *, cwd=None, stdout=None, stderr=None, text=False, env=None, **kwargs
  ):
    if not self._is_docker(argv):
      return subprocess.Popen(
        argv, cwd=cwd, stdout=stdout, stderr=stderr, text=text, env=env, **kwargs
      )
    # kelso's only Popen shape: stdout piped, stderr merged into it, text.
    assert stdout == subprocess.PIPE and stderr == subprocess.STDOUT and text, (
      "fake docker: unexpected Popen shape"
    )
    code, out, err = self.docker.call(list(argv[1:]), Path(cwd) if cwd else Path.cwd())
    return _Finished(argv, code, out + err)


def main() -> None:
  docker = FakeDocker(
    Path(os.environ["FAKE_DOCKER_STATE"]), Path(os.environ["FAKE_DOCKER_LOG"])
  )
  result = docker.call(sys.argv[1:], Path.cwd())
  if isinstance(result, subprocess.CompletedProcess):
    sys.exit(result.returncode)
  code, out, err = result
  sys.stdout.write(out)
  sys.stderr.write(err)
  sys.exit(code)
