#!/usr/bin/env bash

# Shared configuration. Keep this safe to source under `set -e` and `set -u`.

LINUXVM_REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LINUXVM_CONFIG_FILE="${LINUXVM_CONFIG_FILE:-$LINUXVM_REPO_DIR/config.local}"

# Preserve non-empty process-environment values so callers can tighten local
# configuration for one command, especially the fail-closed outer-UI guard.
linuxvm_config_names=(
    MACHINE_CONTROL_LINUX_INSTANCE
    LINUXVM_PROVIDER
    LINUXVM_UTM_NAME
    LINUXVM_UTMCTL
    LINUXVM_LIBVIRT_URI
    LINUXVM_LIBVIRT_DOMAIN_NAME
    LINUXVM_LIBVIRT_VIRSH
    LINUXVM_LIBVIRT_QEMU
    LINUXVM_LIBVIRT_NETWORK
    LINUXVM_LIBVIRT_POOL
    LINUXVM_LIBVIRT_MIN_FREE_BYTES
    LINUXVM_LIBVIRT_NVRAM_DIRECTORY
    LINUXVM_LIBVIRT_NVRAM_TEMPLATE
    LINUXVM_QEMU_VM_DIR
    LINUXVM_QEMU_BIN
    LINUXVM_QEMU_SSH_PORT
    LINUXVM_QEMU_RUNTIME_DIR
    LINUXVM_DESKTOP_USER
    LINUXVM_CREDENTIAL_PROFILE
    LINUXVM_LOGIN_SECRET_FILE
    LINUXVM_SETUP_SSH_KEY_FILE
    LINUXVM_SETUP_SSH_KNOWN_HOSTS_FILE
    LINUXVM_ADMIN_TRANSPORT
    LINUXVM_CREDENTIAL_STATE_DIR
    LINUXVM_DISPLAY_WIDTH
    LINUXVM_DISPLAY_HEIGHT
    LINUXVM_BOOT_TIMEOUT
    LINUXVM_SHUTDOWN_TIMEOUT
    LINUXVM_EXEC_TIMEOUT
    LINUXVM_REMOTE_ROOT
    LINUXVM_UI_REMOTE
    LINUXVM_REQUIRE_MUTATION_GUARD
    LINUXVM_TARGET_ROLE
    LINUXVM_EXPECTED_NAME
    LINUXVM_EXPECTED_UUID
    LINUXVM_FORBID_OUTER_UI
    LINUXVM_WORKSPACE_STATE_DIR
    LINUXVM_CLAIM_STATE_DIR
    LINUXVM_WORKSPACE_DEVELOPMENT_NAME
    LINUXVM_WORKSPACE_DEVELOPMENT_ID
    LINUXVM_WORKSPACE_DEVELOPMENT_PROVEN
    LINUXVM_WORKSPACE_READY_BASE_NAME
    LINUXVM_WORKSPACE_READY_BASE_ID
    LINUXVM_WORKSPACE_READY_BASE_PROVEN
    LINUXVM_WORKSPACE_ALLOW_SHARED_BASE
    LINUXVM_WORKSPACE_STORAGE_PATH
    LINUXVM_WORKSPACE_MIN_FREE_BYTES
    LINUXVM_WORKSPACE_MAX_TEMPORARY
    LINUXVM_WORKSPACE_MAX_RETAINED
    LINUXVM_WORKSPACE_FULL_COPY_FALLBACK
    LINUXVM_WORKSPACE_ALLOW_FULL_COPY_ONCE
    LINUXVM_WORKSPACE_CANDIDATE_PREFIX
)
linuxvm_environment_values=()
for linuxvm_config_name in "${linuxvm_config_names[@]}"; do
    linuxvm_environment_values+=(
        "$(printenv "$linuxvm_config_name" 2>/dev/null || true)"
    )
done

if [[ -f "$LINUXVM_CONFIG_FILE" ]]; then
    # shellcheck source=/dev/null
    source "$LINUXVM_CONFIG_FILE"
fi

for linuxvm_config_index in "${!linuxvm_config_names[@]}"; do
    linuxvm_environment_value="${linuxvm_environment_values[$linuxvm_config_index]}"
    if [[ -n "$linuxvm_environment_value" ]]; then
        printf -v "${linuxvm_config_names[$linuxvm_config_index]}" \
            '%s' "$linuxvm_environment_value"
    fi
done
unset linuxvm_config_index linuxvm_config_name linuxvm_config_names
unset linuxvm_environment_value linuxvm_environment_values

LINUXVM_PROVIDER="${LINUXVM_PROVIDER:-qemu-macos}"
LINUXVM_ADMIN_TRANSPORT="${LINUXVM_ADMIN_TRANSPORT:-qga}"
case "$LINUXVM_ADMIN_TRANSPORT" in
    qga) ;;
    ssh)
        if [[ "$LINUXVM_PROVIDER" != utm-macos ]]; then
            printf '%s\n' \
                'LINUXVM_ADMIN_TRANSPORT=ssh requires LINUXVM_PROVIDER=utm-macos. Other providers, including the default qemu-macos, use the guest agent: remove the setting.' >&2
            return 2
        fi
        ;;
    *) printf 'Invalid Linux administration transport.\n' >&2; return 2 ;;
esac
LINUXVM_ADMIN_ROUTE=qemu_guest_agent
if [[ "$LINUXVM_ADMIN_TRANSPORT" == ssh ]]; then
    LINUXVM_ADMIN_ROUTE=key_only_ssh_sudo
fi
LINUXVM_UTM_NAME="${LINUXVM_UTM_NAME:-Linux}"
LINUXVM_UTMCTL="${LINUXVM_UTMCTL:-/Applications/UTM.app/Contents/MacOS/utmctl}"
LINUXVM_UTM_BUNDLE="${LINUXVM_UTM_BUNDLE:-$HOME/Library/Containers/com.utmapp.UTM/Data/Documents/$LINUXVM_UTM_NAME.utm}"
LINUXVM_LIBVIRT_URI="${LINUXVM_LIBVIRT_URI:-qemu:///system}"
LINUXVM_LIBVIRT_DOMAIN_NAME="${LINUXVM_LIBVIRT_DOMAIN_NAME:-$LINUXVM_UTM_NAME}"
LINUXVM_LIBVIRT_VIRSH="${LINUXVM_LIBVIRT_VIRSH:-virsh}"
LINUXVM_LIBVIRT_QEMU="${LINUXVM_LIBVIRT_QEMU:-qemu-system-x86_64}"
LINUXVM_LIBVIRT_NETWORK="${LINUXVM_LIBVIRT_NETWORK:-default}"
LINUXVM_LIBVIRT_POOL="${LINUXVM_LIBVIRT_POOL:-default}"
LINUXVM_LIBVIRT_MIN_FREE_BYTES="${LINUXVM_LIBVIRT_MIN_FREE_BYTES:-34359738368}"
LINUXVM_LIBVIRT_NVRAM_DIRECTORY="${LINUXVM_LIBVIRT_NVRAM_DIRECTORY:-/var/lib/libvirt/qemu/nvram}"
LINUXVM_LIBVIRT_NVRAM_TEMPLATE="${LINUXVM_LIBVIRT_NVRAM_TEMPLATE:-/usr/share/OVMF/OVMF_VARS_4M.ms.fd}"
LINUXVM_QEMU_VM_DIR="${LINUXVM_QEMU_VM_DIR:-}"
LINUXVM_QEMU_BIN="${LINUXVM_QEMU_BIN:-qemu-system-aarch64}"
LINUXVM_QEMU_SSH_PORT="${LINUXVM_QEMU_SSH_PORT:-}"
LINUXVM_QEMU_RUNTIME_DIR="${LINUXVM_QEMU_RUNTIME_DIR:-}"
LINUXVM_DESKTOP_USER="${LINUXVM_DESKTOP_USER:-}"
LINUXVM_DISPLAY_WIDTH="${LINUXVM_DISPLAY_WIDTH:-1280}"
LINUXVM_DISPLAY_HEIGHT="${LINUXVM_DISPLAY_HEIGHT:-800}"
LINUXVM_BOOT_TIMEOUT="${LINUXVM_BOOT_TIMEOUT:-120}"
LINUXVM_SHUTDOWN_TIMEOUT="${LINUXVM_SHUTDOWN_TIMEOUT:-120}"
LINUXVM_EXEC_TIMEOUT="${LINUXVM_EXEC_TIMEOUT:-300}"
LINUXVM_REMOTE_ROOT="${LINUXVM_REMOTE_ROOT:-/var/tmp/linuxvm-testbed}"
LINUXVM_UI_REMOTE="${LINUXVM_UI_REMOTE:-/usr/local/libexec/linuxvm-testbed/linuxui.py}"
MACHINE_CONTROL_LINUX_INSTANCE="${MACHINE_CONTROL_LINUX_INSTANCE:-appliance}"
case "$MACHINE_CONTROL_LINUX_INSTANCE" in
    appliance|desktop) ;;
    *) printf 'Unknown Linux resident instance\n' >&2; return 2 ;;
esac
export MACHINE_CONTROL_LINUX_INSTANCE
LINUXVM_REQUIRE_MUTATION_GUARD="${LINUXVM_REQUIRE_MUTATION_GUARD:-true}"
LINUXVM_TARGET_ROLE="${LINUXVM_TARGET_ROLE:-unspecified}"
LINUXVM_EXPECTED_NAME="${LINUXVM_EXPECTED_NAME:-}"
LINUXVM_EXPECTED_UUID="${LINUXVM_EXPECTED_UUID:-}"
LINUXVM_FORBID_OUTER_UI="${LINUXVM_FORBID_OUTER_UI:-false}"
LINUXVM_WORKSPACE_STATE_DIR="${LINUXVM_WORKSPACE_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/machine-control/linux-workspaces}"
LINUXVM_CLAIM_STATE_DIR="${LINUXVM_CLAIM_STATE_DIR:-$LINUXVM_WORKSPACE_STATE_DIR/claims}"
LINUXVM_WORKSPACE_DEVELOPMENT_NAME="${LINUXVM_WORKSPACE_DEVELOPMENT_NAME:-$LINUXVM_UTM_NAME}"
LINUXVM_WORKSPACE_DEVELOPMENT_ID="${LINUXVM_WORKSPACE_DEVELOPMENT_ID:-$LINUXVM_EXPECTED_UUID}"
LINUXVM_WORKSPACE_DEVELOPMENT_PROVEN="${LINUXVM_WORKSPACE_DEVELOPMENT_PROVEN:-false}"
LINUXVM_WORKSPACE_READY_BASE_NAME="${LINUXVM_WORKSPACE_READY_BASE_NAME:-}"
LINUXVM_WORKSPACE_READY_BASE_ID="${LINUXVM_WORKSPACE_READY_BASE_ID:-}"
LINUXVM_WORKSPACE_READY_BASE_PROVEN="${LINUXVM_WORKSPACE_READY_BASE_PROVEN:-false}"
LINUXVM_WORKSPACE_ALLOW_SHARED_BASE="${LINUXVM_WORKSPACE_ALLOW_SHARED_BASE:-false}"
LINUXVM_WORKSPACE_STORAGE_PATH="${LINUXVM_WORKSPACE_STORAGE_PATH:-}"
LINUXVM_WORKSPACE_MIN_FREE_BYTES="${LINUXVM_WORKSPACE_MIN_FREE_BYTES:-34359738368}"
LINUXVM_WORKSPACE_MAX_TEMPORARY="${LINUXVM_WORKSPACE_MAX_TEMPORARY:-1}"
LINUXVM_WORKSPACE_MAX_RETAINED="${LINUXVM_WORKSPACE_MAX_RETAINED:-2}"
LINUXVM_WORKSPACE_FULL_COPY_FALLBACK="${LINUXVM_WORKSPACE_FULL_COPY_FALLBACK:-prohibited}"
LINUXVM_WORKSPACE_ALLOW_FULL_COPY_ONCE="${LINUXVM_WORKSPACE_ALLOW_FULL_COPY_ONCE:-0}"
LINUXVM_WORKSPACE_CANDIDATE_PREFIX="${LINUXVM_WORKSPACE_CANDIDATE_PREFIX:-machine-control-linux}"

linuxvm_apply_workspace_selection() {
    local handle="${MACHINE_CONTROL_WORKSPACE_HANDLE:-}"
    [[ -n "$handle" ]] || return 0
    # shellcheck source=../../../providers/workspaces/common.sh
    source "$LINUXVM_REPO_DIR/../../providers/workspaces/common.sh"
    workspace_require_tools || return
    local provider target_name target_id intent
    provider="$(workspace_receipt_field \
        "$LINUXVM_WORKSPACE_STATE_DIR" "$handle" provider)" || return
    if [[ "$provider" != "$LINUXVM_PROVIDER-linux" ]]; then
        printf 'Workspace receipt belongs to a different provider\n' >&2
        return 1
    fi
    target_name="$(workspace_receipt_field \
        "$LINUXVM_WORKSPACE_STATE_DIR" "$handle" target.name)" || return
    target_id="$(workspace_receipt_field \
        "$LINUXVM_WORKSPACE_STATE_DIR" "$handle" target.id)" || return
    intent="$(workspace_receipt_field \
        "$LINUXVM_WORKSPACE_STATE_DIR" "$handle" intent)" || return
    LINUXVM_UTM_NAME="$target_name"
    LINUXVM_LIBVIRT_DOMAIN_NAME="$target_name"
    LINUXVM_EXPECTED_NAME="$target_name"
    LINUXVM_EXPECTED_UUID="$target_id"
    LINUXVM_REQUIRE_MUTATION_GUARD=true
    if [[ "$LINUXVM_PROVIDER" == qemu-macos && "$intent" != persistent ]]; then
        LINUXVM_QEMU_VM_DIR="$LINUXVM_WORKSPACE_STORAGE_PATH/$target_name"
        # A fixed port belongs to the configured VM, which may be running.
        LINUXVM_QEMU_SSH_PORT=""
    fi
    case "$intent" in
        persistent|candidate) LINUXVM_TARGET_ROLE=candidate ;;
        isolated) LINUXVM_TARGET_ROLE=disposable ;;
        *) printf 'Workspace receipt intent is invalid\n' >&2; return 1 ;;
    esac
}

linuxvm_apply_workspace_selection

export LINUXVM_REPO_DIR LINUXVM_CONFIG_FILE LINUXVM_PROVIDER
export LINUXVM_UTM_NAME LINUXVM_UTMCTL LINUXVM_DESKTOP_USER
export LINUXVM_CREDENTIAL_PROFILE LINUXVM_LOGIN_SECRET_FILE
export LINUXVM_SETUP_SSH_KEY_FILE LINUXVM_SETUP_SSH_KNOWN_HOSTS_FILE
export LINUXVM_ADMIN_TRANSPORT
export LINUXVM_CREDENTIAL_STATE_DIR
export LINUXVM_LIBVIRT_URI LINUXVM_LIBVIRT_DOMAIN_NAME
export LINUXVM_LIBVIRT_VIRSH LINUXVM_LIBVIRT_QEMU
export LINUXVM_LIBVIRT_NETWORK LINUXVM_LIBVIRT_POOL
export LINUXVM_LIBVIRT_MIN_FREE_BYTES
export LINUXVM_LIBVIRT_NVRAM_DIRECTORY LINUXVM_LIBVIRT_NVRAM_TEMPLATE
export LINUXVM_QEMU_VM_DIR LINUXVM_QEMU_BIN LINUXVM_QEMU_SSH_PORT LINUXVM_QEMU_RUNTIME_DIR
export LINUXVM_DISPLAY_WIDTH LINUXVM_DISPLAY_HEIGHT
export LINUXVM_BOOT_TIMEOUT LINUXVM_SHUTDOWN_TIMEOUT LINUXVM_EXEC_TIMEOUT
export LINUXVM_REMOTE_ROOT LINUXVM_UI_REMOTE
export LINUXVM_REQUIRE_MUTATION_GUARD LINUXVM_TARGET_ROLE
export LINUXVM_EXPECTED_NAME LINUXVM_EXPECTED_UUID LINUXVM_FORBID_OUTER_UI
export LINUXVM_WORKSPACE_STATE_DIR LINUXVM_WORKSPACE_DEVELOPMENT_NAME
export LINUXVM_CLAIM_STATE_DIR
export LINUXVM_WORKSPACE_DEVELOPMENT_ID LINUXVM_WORKSPACE_DEVELOPMENT_PROVEN
export LINUXVM_WORKSPACE_READY_BASE_NAME LINUXVM_WORKSPACE_READY_BASE_ID
export LINUXVM_WORKSPACE_READY_BASE_PROVEN LINUXVM_WORKSPACE_STORAGE_PATH
export LINUXVM_WORKSPACE_ALLOW_SHARED_BASE
export LINUXVM_WORKSPACE_MIN_FREE_BYTES LINUXVM_WORKSPACE_MAX_TEMPORARY
export LINUXVM_WORKSPACE_MAX_RETAINED LINUXVM_WORKSPACE_FULL_COPY_FALLBACK
export LINUXVM_WORKSPACE_ALLOW_FULL_COPY_ONCE LINUXVM_WORKSPACE_CANDIDATE_PREFIX
export MACHINE_CONTROL_WORKSPACE_HANDLE

linuxvm_provider_path() {
    printf '%s/providers/%s/provider.sh\n' "$LINUXVM_REPO_DIR" "$LINUXVM_PROVIDER"
}

# A configuration that relied on an earlier default names no VM directory. Say so
# instead of reporting an unknown target.
linuxvm_unconfigured_provider() {
    [[ "$LINUXVM_PROVIDER" == qemu-macos && -z "$LINUXVM_QEMU_VM_DIR" ]] || return 1
    printf '%s\n' \
        'LINUXVM_QEMU_VM_DIR is not set for qemu-macos, the default provider. Set it, or select utm-macos or libvirt-linux with LINUXVM_PROVIDER'
}

linuxvm_require_factory_provider() {
    [[ "$LINUXVM_PROVIDER" == qemu-macos ]] || return 0
    printf '%s\n' \
        'The qemu-macos provider has no image factory. Build with LINUXVM_PROVIDER=utm-macos on a Mac, or libvirt-linux on x86_64 Linux.' \
        'A finished UTM VM can be imported: see providers/qemu-macos/README.md' >&2
    return 1
}

linuxvm_require_command() {
    if ! command -v "$1" >/dev/null 2>&1; then
        printf 'Required command not found: %s\n' "$1" >&2
        return 1
    fi
}

linuxvm_selected_uuid() {
    if [[ "$LINUXVM_PROVIDER" == utm-macos ]]; then
        "$LINUXVM_UTMCTL" list | /usr/bin/awk -v expected="$LINUXVM_UTM_NAME" '
            NR > 1 {
                uuid = $1
                $1 = ""
                $2 = ""
                sub(/^[[:space:]]+/, "")
                if ($0 == expected) {
                    print uuid
                    exit
                }
            }'
        return
    fi
    "$(linuxvm_provider_path)" target-id
}

linuxvm_assert_mutation_target() {
    if [[ "$LINUXVM_REQUIRE_MUTATION_GUARD" != "true" ]]; then
        return 0
    fi
    if [[ -z "$LINUXVM_EXPECTED_NAME" ||
          "$LINUXVM_UTM_NAME" != "$LINUXVM_EXPECTED_NAME" ]]; then
        printf 'Refusing mutation: selected VM does not match the expected name\n' >&2
        return 1
    fi
    if [[ -z "$LINUXVM_EXPECTED_UUID" ||
          "$(linuxvm_selected_uuid)" != "$LINUXVM_EXPECTED_UUID" ]]; then
        printf 'Refusing mutation: selected VM does not match the expected UUID\n' >&2
        return 1
    fi
    case "$LINUXVM_TARGET_ROLE" in
        candidate|disposable) ;;
        *)
            printf 'Refusing mutation: target role is not candidate/disposable\n' >&2
            return 1
            ;;
    esac
}

linuxvm_assert_candidate_target() {
    linuxvm_assert_mutation_target || return
    if [[ "$LINUXVM_TARGET_ROLE" != candidate ]]; then
        printf 'Refusing operation: exact target role is not candidate\n' >&2
        return 1
    fi
}

linuxvm_assert_outer_ui_allowed() {
    if [[ "$LINUXVM_FORBID_OUTER_UI" == "true" ]]; then
        printf 'Outer UTM capture/input is prohibited for this operation\n' >&2
        return 1
    fi
}

# Inventory health must not be inferred from a failed per-VM status command:
# an unavailable Apple-event endpoint can make utmctl itself abort.
linuxvm_utm_automation_state() {
    "${PYTHON:-python3}" "$LINUXVM_REPO_DIR/../../providers/utm/automation.py" \
        "$LINUXVM_UTMCTL"
}

linuxvm_utm_library_unloaded() {
    LINUXVM_UTM_AUTOMATION_STATE=not_applicable
    [[ "$LINUXVM_PROVIDER" == utm-macos && -e "$LINUXVM_UTM_BUNDLE" ]] || return 1
    LINUXVM_UTM_AUTOMATION_STATE="$(linuxvm_utm_automation_state)" || \
        LINUXVM_UTM_AUTOMATION_STATE=unavailable
    case "$LINUXVM_UTM_AUTOMATION_STATE" in
        empty|not_running|library_unready) return 0 ;;
        *) return 1 ;;
    esac
}

# Apple Events launch a closed UTM without showing its window. UTM 4.7 then
# throws when it starts a VM and never answers, so open it normally first.
linuxvm_open_closed_utm() {
    [[ "$(linuxvm_utm_automation_state)" == not_running ]] || return 0
    /usr/bin/open -g -a UTM >/dev/null 2>&1 || return 1
    local remaining=20
    while (( remaining > 0 )); do
        remaining=$((remaining - 1))
        sleep 1
        [[ "$(linuxvm_utm_automation_state)" != ready ]] || return 0
    done
}

linuxvm_load_utm_library() {
    if ! linuxvm_utm_library_unloaded; then
        if [[ "$LINUXVM_UTM_AUTOMATION_STATE" == unavailable ]]; then
            printf 'UTM automation is unavailable; refusing library recovery and CLI retries\n' >&2
            return 1
        fi
        return 0
    fi
    /usr/bin/open -g -a UTM >/dev/null 2>&1 || return 1
    local remaining=20
    while (( remaining > 0 )); do
        remaining=$((remaining - 1))
        sleep 1
        if ! linuxvm_utm_library_unloaded; then
            if [[ "$LINUXVM_UTM_AUTOMATION_STATE" == unavailable ]]; then
                printf 'UTM automation became unavailable during library recovery\n' >&2
                return 1
            fi
            return 0
        fi
    done
    printf '%s\n' \
        'UTM has not loaded its virtual machine library; open UTM once (open -a UTM) and retry' >&2
    return 1
}
