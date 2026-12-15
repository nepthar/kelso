# Find what a restricted app needs to reach

Start a new web app with `network_mode = "restrict"`. A local form and
database can work without any external connections. For outbound access
review `kelso net <app>` for saved operator decisions as well as the
manifest's `[connections]`. An optional `desc` explains the purpose of a
connection. It doesn't tell you whether the operator allows it.

To discover destinations for an app the operator agrees to run in `watch`:

1. Run the app in `watch` mode, which lets everything through and counts it:
   `kelso config <app> network.mode=watch`, then `kelso restart <app>`.
2. Use the app, doing what fetches from outside: metadata lookups, plugin
   lists, update checks. Apps cache, so start from a fresh container.
3. Read `kelso net <app>`: one row per domain, with connections and bytes,
   and a `[connections]` line for each domain the manifest does not list.
4. Review which destinations the app actually needs. Declare only those
   under `[connections]` in a bundle with `network_mode = "restrict"`.
   Restore the previous operator setting (`kelso config <app> network.mode=default`
   to follow the manifest). Run `kelso reload <app>` for a same-version
   manifest edit and repeat the exercise in `restrict`.

`restrict` shows traffic that reached the proxy. A name refused at DNS
lookup is absent from the traffic counts. A domain covers its subdomains, so list the root.

Behind kproxy an app sees every client as kproxy's address, and only HTTP and
HTTPS go out. An app that decides things by client IP should stay `open`.
`kelso agent-help manifest` has the details under "Network modes".
