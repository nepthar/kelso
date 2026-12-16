# Volumes

A volume is a directory an app keeps something in. The manifest says what
*kind* each one is; kelso puts every app's volumes of a kind under one root,
so where a kind lives is decided once for every app.

## Check the next backup

Open **Volumes** on the app page or run `kelso status <app> --all`.
Each row shows whether the next backup includes that volume and why.
To see which backups have finished, open **Backup history** or run
`kelso backup list <app>`.

The table shows the volumes the app declares today. If you remove a volume
from the manifest, Kelso still looks for its folder when taking a backup.
It includes retained `data` folders and any retained `bulk` folders you
selected for backup.

## The kinds

| Kind | Holds | Lives in | Backed up |
| --- | --- | --- | --- |
| `data` | State the app must not lose | `volumes/data/<app>/` | Always |
| `bulk` | Large files: media libraries, archives, photo originals | `volumes/bulk/<app>/` | Off by default; turn it on per volume |
| `temp` | Caches and scratch space | `volumes/temp/<app>/` | Never |
| `logs` | Output that can be rotated away | `volumes/logs/<app>/` | Never |
| `host` | A directory you already have, bound by you | wherever you bound it | Never |
| `app` | Files the app's bundle ships | inside the loaded bundle | With the app itself |

### `data`

The app's database, settings, users. It changes while the app runs, so a
backup stops the app while it reads it, then starts it again: a database read
mid-write can come back corrupt.

Keep `data` on your fastest, most reliable disk. The default, inside the kelso
root, is usually right. Some apps, such as kelso-gw, run a program they
compiled into `data`, so don't put it on a filesystem mounted `noexec`.

### `bulk`

Big, mostly write-once files, often already somewhere safe such as a NAS.
Not backed up unless you turn it on per volume, with the checkbox on the app's
page or `kelso config <app> backup.<volume>=on`. This applies to the next
backup without a restart. Kelso can read bulk files while the app runs.

`volumes/bulk` is the kind most worth moving to a big disk; see
[Volume storage locations](install.md#volume-storage-locations).

### `temp`

Anything the app can make again: transcodes, thumbnails, caches. Kelso may
clear it while the app is stopped. An app that puts something here it cannot
rebuild has declared the wrong kind.

### `logs`

What the app writes about itself. Never backed up.

### `host`

A directory you already have, such as a media share. The manifest asks for one
by name and you bind it to a host volume you declared:

```
kelso config <app> volume.media=photos
```

Kelso never backs it up; back it up with the rest of that disk.

### `app`

Files inside the app's bundle, such as an init script, mounted read-only. A
backup keeps the loaded copy, so these files come back with the app.

Kelso skips apps loaded with `--dev` entirely, including their settings,
working folders and data. Keep your own copy of anything you want to save.
Load the folder without `--dev` to include the app in backups again.
On a workstation, `dev_mode = true` also pauses the host's
[backup schedule](install.md#backups).

## What a backup holds

An app backup includes its `data` volumes, the bulk volumes you turned on,
the loaded copy and its configuration and secrets. A restore puts these
back together as they were at the chosen time.

Kelso also backs up its own configuration, kelsodb and your apps in the
`local` repo as part of the host backup.

Secrets stay encrypted in the backup. Reading them anywhere but this machine
takes your recovery phrase (`kelso secret recovery-phrase`).
