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

The proxy forwards TCP port 5037 on the selected interface to loopback port
5037 by default. It starts a local ADB server only for a loopback upstream.
Use `--bind IP` to select a specific interface address, `--port` or
`--upstream-port` to change the ports, and `--no-ensure-adb` to use an already
managed upstream. Wildcard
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
    {"id": "usb-host", "socket": "tcp:192.0.2.42:5037"}
  ]
}
```

`MC_ADB_REMOTE_HOSTS` appends comma-separated `tcp:IPv4:port` or
`tcp:[IPv6]:port` endpoints, optionally prefixed with `id=`. Use IP literals
for all fleet endpoints so discovery can honor its probe timeout without DNS.
The first entry for a label or endpoint wins. Use `MC_LOCAL_HOST_ID` when the
local inventory label differs from the hostname. Fleet discovery skips entries
for that label, the full and short local hostnames, and loopback addresses.
Set `MC_ADB_NO_FLEET=1` to disable discovery.

Quest and Android check the current ADB server first. A missing configured
serial is sought on the fleet. With no serial, the adapter looks for a
single authorized device of its own profile across the configured hosts
after local selection finds none. An unauthorized local device stops unpinned
fallback. `ADB_SERVER_SOCKET`, `MC_ADB_SERVER_SOCKET`,
`ANDROID_ADB_SERVER_ADDRESS`, and `ANDROID_ADB_SERVER_PORT` all pin server
selection. Automatic discovery uses direct wire probes and selects only servers
with the same protocol version as the local ADB executable. Serial lookups
also recheck the version of the last matching route. The route cache lives at
`$XDG_STATE_HOME/machine-control/adb-routes.json` (defaulting to
`~/.local/state`) or `MC_ADB_ROUTES_FILE`, with mode 0600 on POSIX.

Remote routes appear as `adb_server` in status JSON and under
`extensions.adb_server` in doctor JSON. Quest session children inherit the
server socket and its associated host label. Android PIN unlock requires
running on the USB-attached controller. ADB forward and reverse endpoints on the
server side are on the USB host, so services used by those mappings need
to be reachable there.

Run its unit tests from the repository root:

```bash
python3 -m unittest discover -s providers/adb/tests -v
```
