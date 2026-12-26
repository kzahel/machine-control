#!/usr/bin/env bash

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly SCRIPT_DIR
# shellcheck source=common.sh
source "$SCRIPT_DIR/common.sh"
readonly LINUXVM="$LINUXVM_REPO_DIR/bin/linuxvm"
PROVIDER="$(linuxvm_provider_path)"
readonly PROVIDER

failures=0

ok() { printf '[ok]   %s\n' "$1"; }
bad() { printf '[fail] %s\n' "$1"; failures=$((failures + 1)); }

# No later check can pass, and several of them wait for a guest.
if unconfigured="$(linuxvm_unconfigured_provider)"; then
    bad "$unconfigured"
    exit "$failures"
fi

case "$LINUXVM_PROVIDER" in
    utm-macos)
        if [[ "$(uname -s)" == Darwin && -x "$LINUXVM_UTMCTL" ]]; then
            ok "UTM $("$LINUXVM_UTMCTL" version) on macOS"
        else
            bad "UTM CLI on macOS"
        fi
        ;;
    libvirt-linux)
        host_doctor="$($PROVIDER host-doctor 2>/dev/null || true)"
        if jq -e '.ready == true and .architecture == "x86_64" and
                .acceleration.required == "kvm"' \
                <<<"$host_doctor" >/dev/null 2>&1; then
            ok "native x86_64 KVM provider on Linux"
        else
            bad "native x86_64 KVM provider on Linux"
        fi
        ;;
    qemu-macos)
        host_doctor="$($PROVIDER host-doctor 2>/dev/null || true)"
        if jq -e '.ready == true and .architecture == "aarch64" and
                .acceleration.required == "hvf"' \
                <<<"$host_doctor" >/dev/null 2>&1; then
            ok "native AArch64 HVF provider on macOS"
        else
            bad "native AArch64 HVF provider on macOS"
        fi
        ;;
    *) bad "supported controller-host provider" ;;
esac

status="$($PROVIDER status 2>/dev/null || true)"
[[ "$status" == "started" ]] && ok "VM state: started" || bad "VM state: $status"

if [[ "$LINUXVM_FORBID_OUTER_UI" == "true" ]]; then
    if $PROVIDER screenshot >/dev/null 2>&1; then
        bad "outer UI guard"
    else
        ok "outer recovery is prohibited by policy"
    fi
elif [[ "$LINUXVM_PROVIDER" == qemu-macos ]]; then
    if $PROVIDER recovery-ready >/dev/null 2>&1; then
        ok "headless outer recovery"
    else
        bad "headless outer recovery"
    fi
else
    permissions="$($PROVIDER permissions 2>/dev/null || true)"
    if [[ "$(jq -r '.screenCapture // false' <<<"$permissions" 2>/dev/null)" == "true" ]]; then
        ok "host Screen Recording access"
    else
        bad "host Screen Recording access"
    fi
    if [[ "$(jq -r '.postEvent // false' <<<"$permissions" 2>/dev/null)" == "true" ]]; then
        ok "host Accessibility input access"
    else
        bad "host Accessibility input access"
    fi
    if $PROVIDER window-info >/dev/null 2>&1; then
        ok "visible UTM window"
    else
        bad "visible UTM window"
    fi
fi

if $PROVIDER exec /usr/bin/id >/dev/null 2>&1; then
    ok "guest administration: $LINUXVM_ADMIN_ROUTE"
else
    bad "guest administration: $LINUXVM_ADMIN_ROUTE"
fi

ip="$($PROVIDER ip 2>/dev/null || true)"
[[ -n "$ip" ]] && ok "guest IPv4: $ip" || bad "guest IPv4"

user=""
session_type=""
for _ in {1..60}; do
    user="$($LINUXVM desktop-user 2>/dev/null || true)"
    session_type="$($PROVIDER exec /usr/bin/bash -lc \
        'pid=$(pgrep -n -x gnome-shell); tr "\0" "\n" < "/proc/$pid/environ" | sed -n "s/^XDG_SESSION_TYPE=//p"' \
        2>/dev/null || true)"
    if [[ -n "$user" && "$session_type" == "wayland" ]]; then
        break
    fi
    sleep 1
done
[[ -n "$user" ]] && ok "active desktop user: $user" || bad "active desktop user"
[[ "$session_type" == "wayland" ]] && ok "GNOME Wayland session" || bad "Wayland session: $session_type"
if [[ -n "$user" ]]; then
    locked_hint="$($PROVIDER exec /usr/bin/bash -lc \
        "session=\$(loginctl show-user '$user' -p Display --value) && loginctl show-session \"\$session\" -p LockedHint --value" \
        2>/dev/null || true)"
    [[ "$locked_hint" == no ]] && ok "desktop session unlocked" ||
        bad "desktop session lock state: ${locked_hint:-unknown}"
fi

if $PROVIDER exec /usr/bin/systemctl is-active --quiet qemu-guest-agent; then
    ok "qemu-guest-agent service"
else
    bad "qemu-guest-agent service"
fi
if $PROVIDER exec /usr/bin/pgrep -x spice-vdagent >/dev/null 2>&1; then
    ok "interactive SPICE agent"
elif [[ "$LINUXVM_PROVIDER" == libvirt-linux ||
        "$LINUXVM_PROVIDER" == qemu-macos ||
        "$LINUXVM_FORBID_OUTER_UI" == true ]]; then
    ok "interactive SPICE agent is optional for headless control"
else
    bad "interactive SPICE agent"
fi

if $PROVIDER exec /usr/bin/test -x "$LINUXVM_UI_REMOTE"; then
    ok "semantic UI helper deployed"
else
    bad "semantic UI helper deployed"
fi
ui_health=""
for _ in {1..30}; do
    if ui_health="$($LINUXVM ui health 2>/dev/null)" &&
       [[ "$(jq -r '.atspiAvailable // false' \
           <<<"$ui_health")" == "true" ]]; then
        break
    fi
    ui_health=""
    sleep 1
done
if [[ -n "$ui_health" ]]; then
    ok "AT-SPI desktop access"
    printf '%s\n' "$ui_health"
else
    bad "AT-SPI desktop access"
fi

resident_status=""
for _ in {1..30}; do
    if resident_status="$($LINUXVM control \
            '{"operation":"status"}' 2>/dev/null)" &&
       [[ "$(jq -r '.accepted // false' <<<"$resident_status")" == true ]] &&
       [[ "$(jq -r '.data.semanticState // ""' \
           <<<"$resident_status")" == ready ]] &&
       [[ "$(jq -r '.data.captureState // ""' \
           <<<"$resident_status")" == ready ]] &&
       [[ "$(jq -r '.data.inputState // ""' \
           <<<"$resident_status")" == ready ]]; then
        break
    fi
    resident_status=""
    sleep 1
done
if [[ -n "$resident_status" ]]; then
    ok "persistent target-native resident"
else
    bad "persistent target-native resident"
fi

if (( failures > 0 )); then
    printf '\n%d LinuxVM access check(s) failed.\n' "$failures" >&2
    exit 1
fi
printf '\nAll Ubuntu VM access checks passed.\n'
