import io
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

from kelso.lib.restic import RESTIC_IMAGE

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

  def _images(self) -> list[dict]:
    path = self.images_path
    return json.loads(path.read_text()) if path.exists() else []

  def call(self, args: list[str], cwd: Path, stdout=None, stderr=None, env=None):
    # Where the `app` volume links pointed at the moment of the call. `kelso dev`
    # swaps them for the duration of one docker command and puts them back, so
    # this is the only way a test can observe the swap from outside.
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
      app_id = cwd.name
      is_dev = False
      dev_source = ""
      project = ""
      compose_file = cwd / "compose.yml"
      if compose_file.is_file():
        doc = yaml.safe_load(compose_file.read_text()) or {}
        project = str(doc.get("name") or "")
        for svc in (doc.get("services") or {}).values():
          labels = svc.get("labels") or {}
          if labels.get("kelso.dev") == "true":
            is_dev = True
            dev_source = str(labels.get("kelso.dev_source") or "")
            break
      containers = [
        c
        for c in containers
        if not (c["app_id"] == app_id and bool(c.get("dev")) == is_dev)
      ]
      containers.append(
        {
          "app_id": app_id,
          "run_unit": "main",
          "id": "fake-dev-container" if is_dev else "fake-container",
          "state": "running",
          "dev": is_dev,
          "dev_source": dev_source,
          "project": project,
        }
      )
      self.state.write_text(json.dumps(containers))
    elif args[:2] == ["compose", "down"] or (
      len(args) == 4 and args[0] == "compose" and args[1] == "-p" and args[3] == "down"
    ):
      if args[1] == "-p":
        project = args[2]
        containers = [c for c in containers if c.get("project") != project]
      else:
        app_id = cwd.name
        is_dev = cwd.parent.name == "dev"
        # kproxy writes what it saw as it stops; canned under "stats-file".
        canned = (
          json.loads(self.kproxy_path.read_text()) if self.kproxy_path.exists() else {}
        )
        if "stats-file" in canned.get(app_id, {}) and (cwd / "kproxy").is_dir():
          (cwd / "kproxy" / "stats.json").write_text(
            json.dumps(canned[app_id]["stats-file"])
          )
        containers = [
          c
          for c in containers
          if not (c["app_id"] == app_id and bool(c.get("dev")) == is_dev)
        ]
      if containers:
        self.state.write_text(json.dumps(containers))
      else:
        self.state.unlink(missing_ok=True)
    elif args[:2] == ["compose", "logs"]:
      is_dev = cwd.parent.name == "dev"
      for container in containers:
        if container["app_id"] == cwd.name and bool(container.get("dev")) == is_dev:
          out.append(f"{container['run_unit']}-1  | hello from {container['run_unit']}")
    elif args[0] == "run" and RESTIC_IMAGE in args:
      return fakerestic.run(args, dict(env or os.environ))
    elif args[0] == "run":
      # `docker run --rm -v HOST:HOST ... IMAGE sh -c SCRIPT`, kelso's stand-in
      # for sudo (kelso/lib/lifecycle/rootfs.py). Every bind maps a host path
      # to itself, so running the script right here is faithful to what the
      # container would do -- the only thing the real one adds is root, which a
      # test has no way to want. `sh` is cheap to start, and the script's work
      # (tar, cp, rm) is what the test is about.
      if args[-3:-1] != ["sh", "-c"]:
        return 1, "", "fake docker: unexpected `docker run` shape: " + " ".join(args)
      return subprocess.run(["sh", "-c", args[-1]], stdout=stdout, stderr=stderr)
    elif args[:2] == ["ps", "-a"]:
      want_dev = "label=kelso.dev=true" in args
      for c in containers:
        if want_dev and not c.get("dev"):
          continue
        label_parts = [
          f"kelso.app_id={c['app_id']}",
          f"kelso.run_unit={c['run_unit']}",
        ]
        if c.get("dev"):
          label_parts.append("kelso.dev=true")
          if c.get("dev_source"):
            label_parts.append(f"kelso.dev_source={c['dev_source']}")
        out.append(
          json.dumps(
            {
              "ID": c["id"],
              "Names": f"{c['app_id']}-{c['run_unit']}-1",
              "State": c["state"],
              "Status": c.get("status", ""),
              "Image": c.get("image", ""),
              "Labels": ",".join(label_parts),
            }
          )
        )
    elif args[:2] == ["image", "ls"]:
      out += [json.dumps(image) for image in self._images()]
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
              "MemPerc": c.get("mem_perc", "0.00%"),
            }
          )
        )
    return 0, "".join(line + "\n" for line in out), ""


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
