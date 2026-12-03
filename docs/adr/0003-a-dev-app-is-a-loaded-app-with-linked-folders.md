# A dev app is a loaded app with linked folders

Developing a bundle means seeing edits in the running app. A dev app gets that
with one difference from any other loaded app: `kelso load --dev <folder>`
copies only the manifest, and links the app's folders to the bundle folder
instead of to a copy. Everything else is the ordinary loaded app, in the
ordinary kelso root, run by the ordinary commands. There is no dev root, no
`kelso dev` command, and no second place config or data can live.

A dev app is not frozen, so a root has to allow it: `--dev` is refused unless
`config.toml` says `dev_mode = true`, and `kelso doctor` warns about any dev
app on a root that does not. A load without `--dev` copies the bundle again.

## Considered Options

- A parallel dev mode under `var/dev/<app_id>`, with its own commands, stores,
  ports and compose rendering: what kelso had. Rejected because every feature
  of a loaded app had to be written twice, and the two drifted.
- A dev root, a second kelso root under `var/dev` driven by the shared load
  and start code through a `KelsoCtx` subclass: built and dropped. It removed
  the duplication but kept a second copy of every app's state, eight override
  points, and a full set of `kelso dev` commands, all to deliver the link.
- Rendering a compose project into `<bundle>/dev/` from a private `dev.toml`,
  for the author to run with docker: rejected because it puts secrets and data
  inside the folder that gets published, and proves the rendering, not the
  load.

## Consequences

A dev app shares its app id, config and data with the loaded app of that id:
there is no isolated copy beside it. Markdown bundles cannot be dev apps, since
they have no folder to link. A backup of a dev app holds its manifest, config
and data, not its code.
