#!/usr/bin/env bash

set -euo pipefail

readonly PROVIDER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../../scripts/common.sh
source "$PROVIDER_DIR/../../scripts/common.sh"

readonly QEMU_CORE="$LINUXVM_REPO_DIR/../../providers/qemu-macos/qemu_provider.py"

export MC_QEMU_VM_DIR="$LINUXVM_QEMU_VM_DIR"
export MC_QEMU_EXPECTED_NAME="$LINUXVM_UTM_NAME"
export MC_QEMU_EXPECTED_UUID="$LINUXVM_EXPECTED_UUID"
export MC_QEMU_BIN="$LINUXVM_QEMU_BIN"
export MC_QEMU_RUNTIME_DIR="$LINUXVM_QEMU_RUNTIME_DIR"
export MC_QEMU_SSH_PORT="$LINUXVM_QEMU_SSH_PORT"
export MC_QEMU_BOOT_TIMEOUT="$LINUXVM_BOOT_TIMEOUT"
export MC_QEMU_SHUTDOWN_TIMEOUT="$LINUXVM_SHUTDOWN_TIMEOUT"
export MC_QEMU_EXEC_TIMEOUT="$LINUXVM_EXEC_TIMEOUT"

usage() {
    cat <<'EOF'
Usage: provider.sh COMMAND [ARG...]

Internal headless QEMU/HVF-on-macOS provider. Use bin/linuxvm instead.
EOF
}

core() {
    "${PYTHON:-python3}" "$QEMU_CORE" "$@"
}

role_allows_operation() {
    local operation="$1"
    case "$operation" in
        inspect|status|host-doctor) return 0 ;;
        connect|up|reboot|shutdown|force-stop|capture|input)
            [[ "$LINUXVM_TARGET_ROLE" == candidate ||
                "$LINUXVM_TARGET_ROLE" == disposable ]]
            ;;
        *) return 1 ;;
    esac
}

assert_target() {
    local operation="${1:-inspect}"
    if [[ "$LINUXVM_REQUIRE_MUTATION_GUARD" != true ]]; then
        printf 'The QEMU provider requires the exact mutation guard\n' >&2
        return 1
    fi
    case "$LINUXVM_TARGET_ROLE" in
        candidate|disposable) ;;
        *)
            printf 'Target role is not candidate/disposable\n' >&2
            return 1
            ;;
    esac
    if [[ -z "$LINUXVM_EXPECTED_UUID" ]]; then
        printf 'Target identity is unpinned in private inventory\n' >&2
        return 1
    fi
    if ! role_allows_operation "$operation"; then
        printf 'Target role does not authorize this operation\n' >&2
        return 1
    fi
    # Identity only: storage that broke under a running VM must not stop anyone
    # from shutting it down. `core start` validates storage itself.
    core inspect --identity-only >/dev/null
}

guard_status() {
    local verified=false
    if assert_target inspect >/dev/null 2>&1; then verified=true; fi
    jq -n \
        --argjson outerUIForbidden \
        "$([[ "$LINUXVM_FORBID_OUTER_UI" == true ]] && printf true || printf false)" \
        --argjson mutationTargetVerified "$verified" \
        --arg targetRole "$LINUXVM_TARGET_ROLE" \
        '{outerUIForbidden:$outerUIForbidden,
          mutationGuardRequired:true,
          mutationTargetVerified:$mutationTargetVerified,
          targetRole:$targetRole}'
}

host_state() {
    local host ready
    host="$(core host-doctor 2>/dev/null || true)"
    ready="$(jq -r '.ready // false' <<<"$host" 2>/dev/null || printf false)"
    jq -n --argjson ready "$ready" \
        --argjson outerUIForbidden \
        "$([[ "$LINUXVM_FORBID_OUTER_UI" == true ]] && printf true || printf false)" \
        '{provider:"qemu-macos",hardwareAcceleration:"hvf",
          hostReady:$ready,outerUIForbidden:$outerUIForbidden}'
}

ensure_running() {
    assert_target up
    core start
}

vm_up() {
    ensure_running
    if core agent-ready; then
        core ip
    else
        printf 'started (guest agent unavailable)\n'
    fi
}

require_outer_ui_allowed() {
    if [[ "$LINUXVM_FORBID_OUTER_UI" == true ]]; then
        printf 'Refusing host-side QEMU capture/input: outer UI is forbidden\n' >&2
        return 1
    fi
}

recovery_screenshot() {
    (( $# <= 1 )) || { printf 'Usage: linuxvm screenshot [OUTPUT.png]\n' >&2; return 2; }
    assert_target capture
    local output="${1:-$LINUXVM_REPO_DIR/.artifacts/qemu-recovery.png}"
    core screenshot "$output"
}

recovery_click() {
    (( $# >= 2 && $# <= 3 )) || {
        printf 'Usage: linuxvm click X Y [left|right|middle]\n' >&2
        return 2
    }
    assert_target input
    core input-click "$LINUXVM_DISPLAY_WIDTH" "$LINUXVM_DISPLAY_HEIGHT" \
        "$1" "$2" "${3:-left}"
}

recovery_drag() {
    (( $# >= 4 && $# <= 5 )) || {
        printf 'Usage: linuxvm drag X1 Y1 X2 Y2 [left|right|middle]\n' >&2
        return 2
    }
    assert_target input
    core input-drag "$LINUXVM_DISPLAY_WIDTH" "$LINUXVM_DISPLAY_HEIGHT" \
        "$1" "$2" "$3" "$4" "${5:-left}"
}

recovery_type() {
    (( $# == 1 )) || { printf 'Usage: linuxvm type TEXT\n' >&2; return 2; }
    assert_target input
    core input-text "$1"
}

recovery_key() {
    (( $# == 1 )) || { printf 'Usage: linuxvm key NAME\n' >&2; return 2; }
    assert_target input
    core input-key "$1"
}

command="${1:-}"
if [[ -n "$command" ]]; then shift; fi

case "$command" in
    host-doctor) core host-doctor ;;
    target-id) core resolve-uuid ;;
    status) core status ;;
    guard-status) guard_status ;;
    host-state) host_state ;;
    up) vm_up ;;
    disposable) assert_target up; core start --disposable; core ip ;;
    ip) assert_target inspect; core ip ;;
    ssh-port) assert_target inspect; core ssh-port ;;
    recovery-ready)
        require_outer_ui_allowed
        assert_target inspect
        core recovery-ready
        ;;
    exec)
        assert_target connect
        if [[ "${1:-}" == -- ]]; then shift; fi
        core exec -- "$@"
        ;;
    push)
        assert_target connect
        (( $# == 2 )) || { printf 'Usage: linuxvm push LOCAL REMOTE\n' >&2; exit 2; }
        core push "$1" "$2"
        ;;
    pull)
        assert_target connect
        (( $# >= 1 && $# <= 2 )) || { printf 'Usage: linuxvm pull REMOTE [LOCAL]\n' >&2; exit 2; }
        core pull "$@"
        ;;
    reboot) assert_target reboot; core reboot-linux ;;
    shutdown) assert_target shutdown; core shutdown ;;
    force-stop) assert_target force-stop; core force-stop ;;
    screenshot) require_outer_ui_allowed; recovery_screenshot "$@" ;;
    click) require_outer_ui_allowed; recovery_click "$@" ;;
    drag) require_outer_ui_allowed; recovery_drag "$@" ;;
    type) require_outer_ui_allowed; recovery_type "$@" ;;
    key) require_outer_ui_allowed; recovery_key "$@" ;;
    scan)
        require_outer_ui_allowed
        printf 'Raw scan-code recovery is unavailable; use typed key names.\n' >&2
        exit 1
        ;;
    permissions)
        # QMP recovery needs no macOS privacy permission and has no window.
        printf '{"capture":"provider","input":"provider","status":"not_applicable"}\n'
        ;;
    window-info)
        require_outer_ui_allowed
        printf 'Headless QEMU has no host window.\n' >&2
        exit 1
        ;;
    factory-*) linuxvm_require_factory_provider; exit 1 ;;
    suspend|shell|clone|trust-ssh-host-key|desktop-channel)
        printf 'The qemu-macos provider does not implement %s\n' "$command" >&2
        exit 1
        ;;
    *) usage >&2; exit 2 ;;
esac
