#!/bin/sh
set -eu

if [ "${1:-}" = remove ] &&
   { [ -d /var/lib/machine-control-locked-use ] ||
     [ -f /etc/systemd/system/machine-control-locked-use.service ]; }; then
    /usr/bin/python3 -I -B /usr/lib/machine-control/locked-runtime/locked-credential.py remove
fi

# The observer's own receipt decides what is removed. A refusal leaves it alone
# and does not block removing the package.
if [ "${1:-}" = remove ] &&
   [ -f /usr/local/libexec/machine-control-activity/receipt.json ]; then
    /usr/bin/python3 -I -B "/usr/lib/Machine Control/linux-runtime/activity-install.py" uninstall >/dev/null ||
        echo "machine-control: the physical activity observer was not removed" >&2
fi
