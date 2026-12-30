# An app is not running, or not healthy

Start with `kelso ps`, then `kelso doctor`, whose findings each name their
fix.

| `kelso ps` says | Means | Do |
| --- | --- | --- |
| `running (degraded)` | A unit is down or failing its healthcheck | `kelso status <app>`, `kelso logs <app> --tail 50`, then `kelso start <app>` |
| `failed` | The last start or update did not finish, or the app went down by itself | `kelso activity <app> --show` and `kelso logs <app> --tail 50` for why, fix it, `kelso start <app>` |
| `stopped` | Someone ran `kelso stop` | Leave it unless asked; `kelso up` and a reboot leave it too |
| `down` | Not running, and nobody stopped it: `kelso down`, a reboot, or never started | `kelso start <app>`, or `kelso up` for all of them |
| `finished` | Every unit exited cleanly | Normal for a one-shot app; otherwise `kelso start <app>` |

`kelso start` on a partly-up app starts only the units that are down.

## After a reboot

kelsod runs `kelso up`: it starts every loaded app that is not running, in
run_group order. `[kelsod] up_at_boot` in `config.toml` can limit that to
`services`, or to `none`. With either setting, start the operator UI
by hand with `kelso start kelso-ui` if needed. Both `kelso down` and
`kelso down apps` stop the UI.

`kelso up` skips apps stopped with `kelso stop` and apps missing config.
Run `kelso start <app>` to start one or see which settings it needs.

An app whose start failed is tried again at the next `kelso up` or reboot; one
whose update failed is left until it is restored or started by name.
`kelso list failed` and `kelso list down` print which apps are which.

## A route does not answer

If `kelso doctor` says an app is "running, but its routes are not
published", its gateway provider did not answer when the app started. Run
`kelso start <app>` again once the provider is reachable.

1. `kelso status <app>` shows the route as `container port <- host address
   <- public URL`. Fetch the host address from the host itself. If that
   fails, the app is the problem: read its logs.
2. If the host address answers and the public URL does not, the gateway provider
   is the problem: `kelso route check <provider tag>`.

## Docker Desktop only

`bind source path does not exist` for a folder that is there: Docker Desktop
has a stale view of a run directory that was deleted and recreated. Bind its
parent once with `docker run --rm -v <dir>:/x alpine ls /x`, then start again.
