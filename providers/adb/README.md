# Shared ADB Provider

This dependency-free Python package owns neutral Android Debug Bridge
executable discovery, device enumeration, exact serial transport, shell
execution, bounded shell commands (`run_bounded_shell`), launcher-activity
resolution, raw screen capture with controller-side PNG encoding and
blank-frame detection (`capture_screen`), and common battery/wake-state
parsing. It is reused by the Android handheld and Quest platform adapters.

Commands detach standard input by default. A caller must explicitly supply
`input_data` to send bytes; ordinary discovery and shell preflight cannot
consume a parent's dedicated credential channel.

It deliberately does not select a device class, decide lifecycle policy,
inspect a phone keyguard, manage Quest proximity, inject credentials, or expose
a generic Android semantic interface. Those responsibilities remain in the
platform profile that can state and test their safety constraints honestly.

## Fleet ADB discovery

On the machine with the USB device, authorize its local ADB server on the
device and start the proxy on that machine's Tailscale interface.

```bash
providers/adb/bin/adb-proxy --bind-tailscale
# Equivalent: python3 -m providers.adb.proxy --bind-tailscale
```

The proxy starts the local ADB server by default and forwards TCP port 5037
on the selected interface to loopback port 5037. Use `--bind IP` to
select a specific interface address, `--port` or `--upstream-port` to change
the ports, and `--no-ensure-adb` to use an already managed upstream. Wildcard
binds require `--allow-wildcard`. The ADB server socket gives callers control
over every device authorized on that server. Restrict access to trusted
controllers with Tailnet grants or ACLs.

On each controller, put the host endpoints in a private
`~/.config/machine-control/adb-hosts.json` file. `$XDG_CONFIG_HOME` replaces
`~/.config` when set. Use `MC_ADB_HOSTS_FILE` for a different file.

```json
{
  "schema_version": 1,
  "hosts": [
    {"id": "usb-host", "socket": "tcp:usb-host.example:5037"}
  ]
}
```

`MC_ADB_REMOTE_HOSTS` appends comma-separated `id=tcp:host:port` or
`tcp:host:port` entries. The first entry for a label or endpoint wins. Use
`MC_LOCAL_HOST_ID` when the local inventory label differs from the
hostname. Fleet discovery skips entries for that label, the local hostname,
and loopback addresses. Set `MC_ADB_NO_FLEET=1` to disable discovery.

Quest and Android check the current ADB server first. A missing configured
serial is sought on the fleet. With no serial, the adapter looks for a
single authorized device of its own profile across the configured hosts
after local selection finds none. An explicit `ADB_SERVER_SOCKET` or
`MC_ADB_SERVER_SOCKET` pins all operations to that server. Device probes use
the ADB wire protocol directly. Serial lookups recheck the last matching
route, cached in `~/.local/state/machine-control/adb-routes.json` or
`MC_ADB_ROUTES_FILE`, with mode 0600 on POSIX.

Remote routes appear as `adb_server` in status JSON and under
`extensions.adb_server` in doctor JSON. Quest session children inherit the
server socket and host label. ADB forward and reverse endpoints on the
server side are on the USB host, so services used by those mappings need
to be reachable there.

Run its unit tests from the repository root:

```bash
python3 -m unittest discover -s providers/adb/tests -v
```
