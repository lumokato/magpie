# Named egress routes for Magpie

Magpie keeps a named proxy (`@id`) per participating provider. A separate local Mihomo profile owns destinations, paths and failover. Existing providers, global proxy and desktop TUN stay as they are. The same local ingress can be used by native HTTP, a CLI that needs a fixed proxy URL, and a plugin host that picked its proxy when starting. A path switch does not change that URL or require a Magpie restart.

## Traffic and failure boundaries

| Ingress | Allowed targets | Path |
| --- | --- | --- |
| `lan-in` | One authorized relay IPv4 and TCP port | Direct from the Mac's routing table, including any existing private overlay; no public failover |
| `public-in` | Explicit public upstream FQDNs | Local SSH forward → remote SOCKS → its selected egress; fallback to the existing desktop rule engine |
| Either | Anything else | Rejected |

`DIRECT` means no additional application proxy, not a physical-interface bind. The desktop SOCKS entry reuses the existing rules without enabling another TUN. In a deployment with independently reachable second-hop proxies, add another Mihomo proxy with `dialer-proxy: <first-hop-name>` to dial that proxy through the first hop and put the resulting path in the fallback group. The existing SSH local forward already composes multiple legs; do not add a second proxy to it unless the second hop and its route have actually been verified. Only add `DIRECT` to a public fallback group with an explicit decision to allow that route.

The sample's public allowlist contains only the credential-free HTTPS probe, not provider endpoints. Add only observed vendor and required OAuth/RPC domains before a model pilot; keep the last `MATCH,REJECT`. Verify that the desktop fallback domain does not resolve back to the same failed path. Where possible use a credential-free HTTPS probe on the vendor's path with an expected response status. A generic probe measures establishment and HTTPS through the route, not vendor quota, availability of every domain, or ability to stream. Watch the SSH listener, each fallback member's independent HTTPS probe, and the remote SOCKS/egress on its owning host; a healthy local listener alone is insufficient. Only new connections move; a stream already sent upstream is not replayed by this router.

## Verification without touching the existing gateway

- Use the installed Mihomo binary; `mihomo -t -d <private-dir> -f <profile>` validates the profile. Keep the runtime directory and controller secret private. The sample has the TUN/DNS disabled and all listeners on loopback; the mixed ports are available to local processes.
- Run `EGRESS_LAN_HOST=<authorized-relay-ip> EGRESS_PRIMARY_PORT=<existing-local-ssh-forward> python3 verify-egress.py` from this directory. The script starts an isolated instance on ephemeral ports, revokes only its own first hop, tests both directions of route isolation, records failed HTTPS requests and first confirmed successful backup, then exercises authenticated config reload and rollback in the same PID. It never terminates the active SSH tunnel or desktop proxy.
- For a real-model A/B: use an isolated Magpie HOME and config with only the selected provider entries and approved access to those existing providers. Do not start a second account refresh owner for a subscription with rotating authentication. Use the same model, request, existing credentials and output check on baseline and candidate. `python3 model-probe.py 127.0.0.1:<port> <lan-provider/model> <public-provider/model>` records first text, complete latency and stream integrity. Verify the candidate router log selected the expected path, including the LAN target; compare paired samples before any migration. A probe success or baseline generation success alone does not pass this gate.

## Pilot, migration and rollback

1. In Magpie Settings, save two proxies pointing at the two loopback listeners. Keep IDs stable (for example `egress-lan` and `egress-public`); the provider proxy value is `@egress-lan` or `@egress-public`. Record the provider's old `proxy` field, including absent vs explicit `direct`, and inventory account/model overrides before selecting a pilot. Leave the global setting alone. A named ID must resolve to the saved proxy; never delete it while a provider still references it.
2. Start with CliRelay and one public provider in isolation. Keep existing production paths for agy and Kiro. Do not expose the LAN ingress on another interface or add LAN to the public allowlist. If the old app picks a new proxy only on worker creation, check actual traffic for that worker before counting it as migrated.
3. After paired tests and review, migrate in small batches: private relay first, then one healthy public provider, then other providers only when their allowlist and fallback are known. Keep the previous config and each provider's prior field. Unexpected auth failures, leaks, stream truncation, or material paired regression stop the batch.
4. Roll back route edits by loading the previous validated profile via the isolated Mihomo controller's `PUT /configs?force=true` with its private bearer and JSON `path`; validate effective route and new connections. To remove the mechanism, restore only the migrated providers' original `proxy` fields, verify real traffic no longer uses the local listeners, then stop the dedicated router. Do not reload the global MeshDeck profile or restore an entire shared provider file over unrelated edits.

References: [Mihomo dialer-proxy](https://wiki.metacubex.one/en/config/proxies/dialer-proxy/), [Mihomo fallback](https://wiki.metacubex.one/en/config/proxy-groups/fallback/). This is an opt-in configuration; no change to Magpie's gateway implementation or defaults is needed.
