#!/usr/bin/env bash

set -euo pipefail

readonly SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=common.sh
source "$SCRIPT_DIR/common.sh"
source "$SCRIPT_DIR/resident-profile.sh"
resident_configuration="$(resident_profile_powershell)"

if [[ $# -ne 1 ]]; then
    printf 'Usage: winvm control JSON\n' >&2
    exit 2
fi
request="$1"
if ! jq -e 'type == "object" and (.operation | type == "string") and
        (.operation | length > 0)' <<<"$request" >/dev/null 2>&1; then
    printf 'Control request must be a JSON object with operation\n' >&2
    exit 2
fi
# JSON escapes keep the request intact for installed residents that still read
# standard input with the console code page. Invalid UTF-8 is refused here, and
# the text is not reparsed, so numbers and key order stay exact.
if ! request="$(printf '%s' "$request" | "${PYTHON:-python3}" -c '
import json, sys
text = sys.stdin.buffer.read().decode("utf-8")
print("".join(c if c.isascii() else json.dumps(c)[1:-1] for c in text), end="")
' 2>/dev/null)"; then
    printf 'Control request must be valid UTF-8 (python3 is required)\n' >&2
    exit 2
fi
request_base64="$(printf '%s' "$request" | base64 | tr -d '\n')"

read -r -d '' powershell_script <<POWERSHELL || true
\$ErrorActionPreference = 'Stop'
\$ProgressPreference = 'SilentlyContinue'
$resident_configuration
if (-not (Test-Path -LiteralPath \$executable -PathType Leaf)) {
    throw 'MachineControl resident client is not installed'
}
\$json = [Text.Encoding]::UTF8.GetString(
    [Convert]::FromBase64String('$request_base64'))
\$json | & \$executable @callArguments
if (\$LASTEXITCODE -ne 0) { exit \$LASTEXITCODE }
POWERSHELL

winvm_powershell "$powershell_script"
