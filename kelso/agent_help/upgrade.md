# Upgrade kelso on a host

```bash
cd "$(kelso root)"
tar czf ~/kelso-preupgrade-$(date +%Y%m%d).tgz conf config.toml var/run
kelso system update --human-yes   # only once the operator has said yes
kelso --version           # shows the commit now installed
kelso ps && kelso doctor  # ps must list the apps; see below if it refuses
```

`kelso system update` installs the newest commit of the branch kelso follows
(`latest`: releases; `main`: every change), replaces `repos/staples` with that
kelso's own apps, and restarts kelsod. Without `--human-yes` it asks on the
terminal, and refuses when there is none. It will not replace a
`repos/staples` someone changed: it says so and names what to do. If it stops
after installing, `kelso system update --post` finishes the job. A kelso
installed from a release tag stays on it. To move to another branch or tag
instead:

```bash
uv tool install --force "git+https://github.com/nepthar/kelso@<branch or tag>"
kelso system update --post   # restarts kelsod on the new install
```

Apps keep running when kelsod restarts. Loaded apps keep their versions
until you run `kelso update <app>`.

## If `kelso ps` refuses the config

`Extra inputs are not permitted` names a `config.toml` key this version no
longer has. Known renames: `kelso_address` is now `route_address`;
`repos_root` and `docker_in_vm` are gone, delete the lines. Edit
`config.toml` and run it again.

`unknown kind` names a `[gateway_provider.<tag>]` whose kind this version
no longer has: `pangolin` and `nginx_proxy_manager` were removed. Ask the
operator before deleting the table and a `default_gateway_provider` that
names its tag.

## If an app's id changed in its repo

After `kelso repo update`, an app whose bundle was renamed has no source:
`kelso status <old id>` shows `Bundle: loaded from -`. To move it to the new id,
keeping its data, config and routes:

```bash
cd "$(kelso root)"
kelso unload --yes <old>
for k in data temp bulk logs; do
  [ -e volumes/$k/<old> ] && mv volumes/$k/<old> volumes/$k/<new>; done
mv conf/apps/<old>.logtab conf/apps/<new>.logtab
kelso start --force <new>
```

`--force` is right here and `rm --purge` is not: the message offers both, and
purge deletes the data. The app's host port may change; its route is published
again at the same address. Afterwards `kelso cleanup` lists the old id's
leftover route allocation; `--apply` releases it and also deletes unused
images.

## Going back

`uv tool install --force "git+https://github.com/nepthar/kelso@<old commit>"`,
restore `config.toml` from the archive, and `kelso system update --post`.
