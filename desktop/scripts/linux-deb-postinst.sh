#!/bin/sh
set -eu

# Refresh the root activity observer only where a person already installed it
# and left it enabled. A refused refresh keeps the old observer and never fails
# the package.
if [ "${1:-}" = configure ] &&
   [ -f /usr/local/libexec/machine-control-activity/receipt.json ] &&
   [ -d /run/systemd/system ] &&
   /usr/bin/systemctl --quiet is-enabled machine-control-activity.service 2>/dev/null; then
    /usr/bin/python3 -I -B "/usr/lib/Machine Control/linux-runtime/activity-install.py" install >/dev/null ||
        echo "machine-control: the physical activity observer was not updated; set it up again in Permissions" >&2
fi
