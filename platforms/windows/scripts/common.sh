#!/usr/bin/env bash

# Shared configuration for host commands. Keep this file safe to source from
# scripts that enable either `set -e` or `set -u`.

WINVM_ENVIRONMENT_OVERRIDES=()
while IFS= read -r winvm_environment_name; do
    WINVM_ENVIRONMENT_OVERRIDES+=(
        "$(declare -p "$winvm_environment_name")")
done < <(compgen -e WINVM_)

WINVM_REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WINVM_CONFIG_FILE="${WINVM_CONFIG_FILE:-$WINVM_REPO_DIR/config.local}"
WINVM_COMMON_LOADED="${WINVM_COMMON_LOADED:-0}"

if [[ "$WINVM_COMMON_LOADED" != "1" && -f "$WINVM_CONFIG_FILE" ]]; then
    # shellcheck source=/dev/null
    source "$WINVM_CONFIG_FILE"
fi
# Bash 3.2 treats "${array[@]}" as unbound when the array is empty, so a plain
# expansion aborts every caller under `set -u` when no WINVM_ variable is set.
# The `+` form keeps this file safe under `set -u` on both 3.2 and 5.x.
for winvm_environment_declaration in \
    ${WINVM_ENVIRONMENT_OVERRIDES[@]+"${WINVM_ENVIRONMENT_OVERRIDES[@]}"}; do
    eval "$winvm_environment_declaration"
done
unset WINVM_ENVIRONMENT_OVERRIDES winvm_environment_declaration
unset winvm_environment_name

WINVM_CONFIGURED_UTM_NAME="${WINVM_CONFIGURED_UTM_NAME:-${WINVM_UTM_NAME:-Windows}}"

WINVM_TARGET_FILE="${WINVM_TARGET_FILE:-$WINVM_REPO_DIR/.target.local}"
if [[ "$WINVM_COMMON_LOADED" != "1" && -f "$WINVM_TARGET_FILE" &&
    -z "${WINVM_EXPECTED_UTM_ID:-}" &&
    "${WINVM_TARGET_ROLE:-unclassified}" == "unclassified" ]]; then
    # shellcheck source=/dev/null
    source "$WINVM_TARGET_FILE"
fi

WINVM_PROVIDER="${WINVM_PROVIDER:-qemu-macos}"
WINVM_GUEST_DRIVER="${WINVM_GUEST_DRIVER:-windows}"
WINVM_SSH_HOST="${WINVM_SSH_HOST:-winvm}"
WINVM_SSH_PORT="${WINVM_SSH_PORT:-22}"
WINVM_UTM_NAME="${WINVM_UTM_NAME:-Windows}"
WINVM_EXPECTED_UTM_ID="${WINVM_EXPECTED_UTM_ID:-}"
WINVM_TARGET_ROLE="${WINVM_TARGET_ROLE:-unclassified}"
WINVM_UTM_BUNDLE="${WINVM_UTM_BUNDLE:-$HOME/Library/Containers/com.utmapp.UTM/Data/Documents/$WINVM_UTM_NAME.utm}"
# Every appliance's current login password lives in a controller-local mode-0600
# file keyed by the exact provider identity, so a cold boot can always sign in.
WINVM_LOGIN_SECRET_FILE="${WINVM_LOGIN_SECRET_FILE:-${XDG_DATA_HOME:-$HOME/.local/share}/machine-control/secrets/windows/${WINVM_EXPECTED_UTM_ID:-unpinned}/login-password.secret}"
WINVM_ALLOW_SOURCE_MUTATION="${WINVM_ALLOW_SOURCE_MUTATION:-0}"
WINVM_ALLOW_PERSISTENT_SEAL_BOOT="${WINVM_ALLOW_PERSISTENT_SEAL_BOOT:-0}"
WINVM_UTMCTL="${WINVM_UTMCTL:-/Applications/UTM.app/Contents/MacOS/utmctl}"
WINVM_LIBVIRT_URI="${WINVM_LIBVIRT_URI:-qemu:///system}"
WINVM_LIBVIRT_DOMAIN_NAME="${WINVM_LIBVIRT_DOMAIN_NAME:-$WINVM_UTM_NAME}"
WINVM_LIBVIRT_VIRSH="${WINVM_LIBVIRT_VIRSH:-virsh}"
WINVM_LIBVIRT_QEMU="${WINVM_LIBVIRT_QEMU:-qemu-system-x86_64}"
WINVM_LIBVIRT_NETWORK="${WINVM_LIBVIRT_NETWORK:-default}"
WINVM_LIBVIRT_POOL="${WINVM_LIBVIRT_POOL:-default}"
WINVM_LIBVIRT_MIN_FREE_BYTES="${WINVM_LIBVIRT_MIN_FREE_BYTES:-68719476736}"
WINVM_LIBVIRT_NVRAM_DIRECTORY="${WINVM_LIBVIRT_NVRAM_DIRECTORY:-/var/lib/libvirt/qemu/nvram}"
WINVM_LIBVIRT_NVRAM_TEMPLATE="${WINVM_LIBVIRT_NVRAM_TEMPLATE:-/usr/share/OVMF/OVMF_VARS_4M.ms.fd}"
WINVM_QEMU_VM_DIR="${WINVM_QEMU_VM_DIR:-}"
WINVM_QEMU_BIN="${WINVM_QEMU_BIN:-qemu-system-aarch64}"
WINVM_QEMU_SSH_PORT="${WINVM_QEMU_SSH_PORT:-}"
WINVM_QEMU_RUNTIME_DIR="${WINVM_QEMU_RUNTIME_DIR:-}"
WINVM_OSASCRIPT="${WINVM_OSASCRIPT:-/usr/bin/osascript}"
WINVM_OPEN="${WINVM_OPEN:-/usr/bin/open}"
WINVM_PLUTIL="${WINVM_PLUTIL:-/usr/bin/plutil}"
WINVM_DISPLAY_WIDTH="${WINVM_DISPLAY_WIDTH:-}"
WINVM_DISPLAY_HEIGHT="${WINVM_DISPLAY_HEIGHT:-}"
WINVM_UTM_TITLEBAR_HEIGHT="${WINVM_UTM_TITLEBAR_HEIGHT:-40}"
WINVM_BOOT_TIMEOUT="${WINVM_BOOT_TIMEOUT:-600}"
WINVM_SHUTDOWN_TIMEOUT="${WINVM_SHUTDOWN_TIMEOUT:-120}"
WINVM_GUEST_SHUTDOWN_GRACE="${WINVM_GUEST_SHUTDOWN_GRACE:-30}"
WINVM_POST_UPDATE_REPORT_TIMEOUT="${WINVM_POST_UPDATE_REPORT_TIMEOUT:-45}"
WINVM_CERTIFY_CHECK_TIMEOUT="${WINVM_CERTIFY_CHECK_TIMEOUT:-1200}"
WINVM_DOCTOR_GUEST_TIMEOUT="${WINVM_DOCTOR_GUEST_TIMEOUT:-60}"
WINVM_SUSPEND_POLICY="${WINVM_SUSPEND_POLICY:-auto}"
WINVM_FORBID_OUTER_UI="${WINVM_FORBID_OUTER_UI:-false}"
WINVM_SSH_BIN="${WINVM_SSH_BIN:-ssh}"
WINVM_SCP_BIN="${WINVM_SCP_BIN:-scp}"
WINVM_NC_BIN="${WINVM_NC_BIN:-nc}"
WINVM_SSH_ALLOW_START="${WINVM_SSH_ALLOW_START:-true}"
WINVM_UI_PIPE_NAME="${WINVM_UI_PIPE_NAME:-winvm-ui}"
WINVM_UI_TASK_NAME="${WINVM_UI_TASK_NAME:-WinVM UI Relay}"
WINVM_UI_REMOTE_RELATIVE="${WINVM_UI_REMOTE_RELATIVE:-AppData/Local/winvm-testbed}"
WINVM_WORKSPACE_STATE_DIR="${WINVM_WORKSPACE_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/machine-control/windows-workspaces}"
WINVM_CLAIM_STATE_DIR="${WINVM_CLAIM_STATE_DIR:-$WINVM_WORKSPACE_STATE_DIR/claims}"
WINVM_WORKSPACE_DEVELOPMENT_NAME="${WINVM_WORKSPACE_DEVELOPMENT_NAME:-$WINVM_UTM_NAME}"
WINVM_WORKSPACE_DEVELOPMENT_ID="${WINVM_WORKSPACE_DEVELOPMENT_ID:-$WINVM_EXPECTED_UTM_ID}"
WINVM_WORKSPACE_DEVELOPMENT_PROVEN="${WINVM_WORKSPACE_DEVELOPMENT_PROVEN:-false}"
WINVM_WORKSPACE_READY_BASE_NAME="${WINVM_WORKSPACE_READY_BASE_NAME:-}"
WINVM_WORKSPACE_READY_BASE_ID="${WINVM_WORKSPACE_READY_BASE_ID:-}"
WINVM_WORKSPACE_READY_BASE_PROVEN="${WINVM_WORKSPACE_READY_BASE_PROVEN:-false}"
WINVM_WORKSPACE_ALLOW_SHARED_BASE="${WINVM_WORKSPACE_ALLOW_SHARED_BASE:-false}"
WINVM_WORKSPACE_STORAGE_PATH="${WINVM_WORKSPACE_STORAGE_PATH:-}"
WINVM_WORKSPACE_MIN_FREE_BYTES="${WINVM_WORKSPACE_MIN_FREE_BYTES:-68719476736}"
WINVM_WORKSPACE_MAX_TEMPORARY="${WINVM_WORKSPACE_MAX_TEMPORARY:-1}"
WINVM_WORKSPACE_MAX_RETAINED="${WINVM_WORKSPACE_MAX_RETAINED:-2}"
WINVM_WORKSPACE_FULL_COPY_FALLBACK="${WINVM_WORKSPACE_FULL_COPY_FALLBACK:-prohibited}"
WINVM_WORKSPACE_ALLOW_FULL_COPY_ONCE="${WINVM_WORKSPACE_ALLOW_FULL_COPY_ONCE:-0}"
WINVM_WORKSPACE_CANDIDATE_PREFIX="${WINVM_WORKSPACE_CANDIDATE_PREFIX:-machine-control-windows}"

winvm_apply_workspace_selection() {
    local handle="${MACHINE_CONTROL_WORKSPACE_HANDLE:-}"
    [[ -n "$handle" ]] || return 0
    # shellcheck source=../../../providers/workspaces/common.sh
    source "$WINVM_REPO_DIR/../../providers/workspaces/common.sh"
    workspace_require_tools || return
    local provider target_name target_id intent
    provider="$(workspace_receipt_field \
        "$WINVM_WORKSPACE_STATE_DIR" "$handle" provider)" || return
    if [[ "$provider" != "$WINVM_PROVIDER-windows" ]]; then
        printf 'Workspace receipt belongs to a different provider\n' >&2
        return 1
    fi
    target_name="$(workspace_receipt_field \
        "$WINVM_WORKSPACE_STATE_DIR" "$handle" target.name)" || return
    target_id="$(workspace_receipt_field \
        "$WINVM_WORKSPACE_STATE_DIR" "$handle" target.id)" || return
    intent="$(workspace_receipt_field \
        "$WINVM_WORKSPACE_STATE_DIR" "$handle" intent)" || return
    WINVM_UTM_NAME="$target_name"
    WINVM_LIBVIRT_DOMAIN_NAME="$target_name"
    WINVM_EXPECTED_UTM_ID="$target_id"
    if [[ "$WINVM_PROVIDER" == qemu-macos && "$intent" != persistent ]]; then
        WINVM_QEMU_VM_DIR="$WINVM_WORKSPACE_STORAGE_PATH/$target_name"
        # A fixed port belongs to the configured VM, which may be running.
        WINVM_QEMU_SSH_PORT=""
    fi
    case "$intent" in
        persistent|candidate) WINVM_TARGET_ROLE=candidate ;;
        isolated) WINVM_TARGET_ROLE=seal ;;
        *) printf 'Workspace receipt intent is invalid\n' >&2; return 1 ;;
    esac
}

winvm_apply_workspace_selection
WINVM_COMMON_LOADED=1

export WINVM_REPO_DIR WINVM_CONFIG_FILE WINVM_PROVIDER WINVM_GUEST_DRIVER
export WINVM_COMMON_LOADED
export WINVM_TARGET_FILE
export WINVM_CONFIGURED_UTM_NAME
export WINVM_SSH_HOST WINVM_SSH_PORT WINVM_UTM_NAME WINVM_UTMCTL
export WINVM_LIBVIRT_URI WINVM_LIBVIRT_DOMAIN_NAME
export WINVM_LIBVIRT_VIRSH WINVM_LIBVIRT_QEMU
export WINVM_LIBVIRT_NETWORK WINVM_LIBVIRT_POOL WINVM_LIBVIRT_MIN_FREE_BYTES
export WINVM_LIBVIRT_NVRAM_DIRECTORY WINVM_LIBVIRT_NVRAM_TEMPLATE
export WINVM_QEMU_VM_DIR WINVM_QEMU_BIN WINVM_QEMU_SSH_PORT WINVM_QEMU_RUNTIME_DIR
export WINVM_UTM_BUNDLE WINVM_OPEN WINVM_PLUTIL
export WINVM_EXPECTED_UTM_ID WINVM_TARGET_ROLE
export WINVM_ALLOW_SOURCE_MUTATION WINVM_ALLOW_PERSISTENT_SEAL_BOOT
export WINVM_OSASCRIPT WINVM_DISPLAY_WIDTH WINVM_DISPLAY_HEIGHT
export WINVM_UTM_TITLEBAR_HEIGHT
export WINVM_BOOT_TIMEOUT WINVM_SHUTDOWN_TIMEOUT
export WINVM_GUEST_SHUTDOWN_GRACE WINVM_SUSPEND_POLICY WINVM_SSH_BIN
export WINVM_SCP_BIN WINVM_NC_BIN WINVM_SSH_ALLOW_START
export WINVM_POST_UPDATE_REPORT_TIMEOUT
export WINVM_CERTIFY_CHECK_TIMEOUT
export WINVM_DOCTOR_GUEST_TIMEOUT
export WINVM_FORBID_OUTER_UI
export WINVM_UI_PIPE_NAME WINVM_UI_TASK_NAME
export WINVM_UI_REMOTE_RELATIVE
export WINVM_WORKSPACE_STATE_DIR WINVM_WORKSPACE_DEVELOPMENT_NAME
export WINVM_CLAIM_STATE_DIR
export WINVM_WORKSPACE_DEVELOPMENT_ID WINVM_WORKSPACE_DEVELOPMENT_PROVEN
export WINVM_WORKSPACE_READY_BASE_NAME WINVM_WORKSPACE_READY_BASE_ID
export WINVM_WORKSPACE_READY_BASE_PROVEN WINVM_WORKSPACE_STORAGE_PATH
export WINVM_WORKSPACE_ALLOW_SHARED_BASE
export WINVM_WORKSPACE_MIN_FREE_BYTES WINVM_WORKSPACE_MAX_TEMPORARY
export WINVM_WORKSPACE_MAX_RETAINED WINVM_WORKSPACE_FULL_COPY_FALLBACK
export WINVM_WORKSPACE_ALLOW_FULL_COPY_ONCE WINVM_WORKSPACE_CANDIDATE_PREFIX
export MACHINE_CONTROL_WORKSPACE_HANDLE

winvm_provider_path() {
    printf '%s/providers/%s/provider.sh\n' "$WINVM_REPO_DIR" "$WINVM_PROVIDER"
}

# Providers whose exact claimed target resolves its own address, so SSH and SCP
# can bypass any proxy in the controller user's SSH configuration.
winvm_owned_provider() {
    case "$WINVM_PROVIDER" in
        libvirt-linux|utm-macos|qemu-macos) return 0 ;;
        *) return 1 ;;
    esac
}

# A configuration that relied on an earlier default names no VM directory. Say so
# instead of reporting an unknown target.
winvm_unconfigured_provider() {
    [[ "$WINVM_PROVIDER" == qemu-macos && -z "$WINVM_QEMU_VM_DIR" ]] || return 1
    printf '%s\n' \
        'WINVM_QEMU_VM_DIR is not set for qemu-macos, the default provider. Set it, or select utm-macos or libvirt-linux with WINVM_PROVIDER'
}

winvm_require_factory_provider() {
    [[ "$WINVM_PROVIDER" == qemu-macos ]] || return 0
    printf '%s\n' \
        'The qemu-macos provider has no image factory. Build with WINVM_PROVIDER=utm-macos on a Mac, or libvirt-linux on x86_64 Linux.' \
        'A finished UTM VM can be imported: see providers/qemu-macos/README.md' >&2
    return 1
}

# An SSH configuration entry names one provider's proxy. After the selection
# changes, a stale entry would resolve another provider's address and port.
winvm_require_proxy_provider() {
    [[ "$WINVM_PROVIDER" != "$1" ]] || return 0
    printf '%s\n' \
        "This SSH entry uses the $1 proxy, but the selected provider is $WINVM_PROVIDER." \
        "To use $WINVM_PROVIDER, regenerate the entry: winvm ssh-config USER" \
        "To use $1, set WINVM_PROVIDER=$1 in config.local or in the entry's ProxyCommand (env WINVM_PROVIDER=$1 ...)." >&2
    return 1
}

winvm_require_command() {
    if ! command -v "$1" >/dev/null 2>&1; then
        printf 'Required command not found: %s\n' "$1" >&2
        return 1
    fi
}

# Guest text crosses SSH as UTF-8. PowerShell otherwise encodes text piped to a
# program with $OutputEncoding (ASCII in 5.1), and decodes program output and
# writes its own with the console's OEM code page. Windows PowerShell throws
# when it has no console to change. [Console]::InputEncoding stays unchanged:
# 5.1 would then send a byte-order mark to every program it starts.
WINVM_POWERSHELL_UTF8='$OutputEncoding = New-Object System.Text.UTF8Encoding $false
try { [Console]::OutputEncoding = $OutputEncoding } catch { }'

winvm_encode_powershell() {
    { printf '%s\n' "$WINVM_POWERSHELL_UTF8"; cat; } |
        iconv -f UTF-8 -t UTF-16LE | base64 | tr -d '\n'
}

winvm_powershell() {
    local powershell_script="$1"
    local encoded_command
    encoded_command="$(printf '%s' "$powershell_script" | winvm_encode_powershell)"
    winvm_ssh \
        "& ([ScriptBlock]::Create([Text.Encoding]::Unicode.GetString([Convert]::FromBase64String('$encoded_command'))))"
}

winvm_ssh() {
    "$(winvm_provider_path)" ssh-exec "$@"
}

winvm_ssh_host_key_alias() {
    printf '%s\n' "${WINVM_SSH_HOST##*@}"
}

winvm_doctor_appliance_ready() {
    jq -e '
        .schema == "machine-control-doctor/v0" and
        (
            .ready == true or
            (
                .ready == false and
                .states.administration == "ready" and
                .states.desktop == "locked" and
                .states.resident == "ready" and
                .states.semantic == "ready" and
                .states.capture == "ready" and
                .states.input == "ready" and
                .states.outer == "prohibited"
            )
        )
    '
}

winvm_run_bounded() {
    local timeout="$1"
    shift
    if [[ ! "$timeout" =~ ^[1-9][0-9]*$ ]]; then
        printf 'Timeout must be a positive integer: %s\n' "$timeout" >&2
        return 2
    fi

    "$@" &
    local pid=$! deadline=$((SECONDS + timeout))
    while kill -0 "$pid" >/dev/null 2>&1; do
        if (( SECONDS >= deadline )); then
            kill -TERM "$pid" >/dev/null 2>&1 || true
            wait "$pid" >/dev/null 2>&1 || true
            return 124
        fi
        sleep 0.1
    done
    wait "$pid"
}

winvm_powershell_bounded() {
    local timeout="$1" powershell_script="$2"
    local encoded_command
    encoded_command="$(printf '%s' "$powershell_script" | winvm_encode_powershell)"
    winvm_run_bounded "$timeout" \
        "$(winvm_provider_path)" ssh-exec \
        "& ([ScriptBlock]::Create([Text.Encoding]::Unicode.GetString([Convert]::FromBase64String('$encoded_command'))))"
}

winvm_tcp_check() {
    local host="$1" port="$2" timeout="${3:-2}"
    if [[ "$(uname -s)" == "Darwin" ]]; then
        "$WINVM_NC_BIN" -G "$timeout" -z "$host" "$port" >/dev/null 2>&1
    else
        "$WINVM_NC_BIN" -w "$timeout" -z "$host" "$port" >/dev/null 2>&1
    fi
}

# The controller-side port that reaches the guest's sshd. Headless QEMU forwards
# a loopback port chosen at start; every other provider has a routable guest.
winvm_ssh_port() {
    if [[ "$WINVM_PROVIDER" == qemu-macos ]]; then
        "$(winvm_provider_path)" ssh-port
    else
        printf '%s\n' "$WINVM_SSH_PORT"
    fi
}

winvm_ssh_endpoint_check() {
    if [[ "$WINVM_PROVIDER" == qemu-macos ]]; then
        # QEMU accepts the TCP connection itself; only a banner proves sshd.
        "$(winvm_provider_path)" ssh-ready
    else
        winvm_tcp_check "$@"
    fi
}

# Inventory health must not be inferred from a failed per-VM status command:
# an unavailable Apple-event endpoint can make utmctl itself abort.
winvm_utm_automation_state() {
    "${PYTHON:-python3}" "$WINVM_REPO_DIR/../../providers/utm/automation.py" \
        "$WINVM_UTMCTL"
}

winvm_utm_library_unloaded() {
    WINVM_UTM_AUTOMATION_STATE=not_applicable
    [[ "$WINVM_PROVIDER" == utm-macos && -e "$WINVM_UTM_BUNDLE" ]] || return 1
    WINVM_UTM_AUTOMATION_STATE="$(winvm_utm_automation_state)" || \
        WINVM_UTM_AUTOMATION_STATE=unavailable
    case "$WINVM_UTM_AUTOMATION_STATE" in
        empty|not_running|library_unready) return 0 ;;
        *) return 1 ;;
    esac
}

# Apple Events launch a closed UTM without showing its window. UTM 4.7 then
# throws when it starts a VM and never answers, so open it normally first.
winvm_open_closed_utm() {
    [[ "$(winvm_utm_automation_state)" == not_running ]] || return 0
    /usr/bin/open -g -a UTM >/dev/null 2>&1 || return 1
    local remaining=20
    while (( remaining > 0 )); do
        remaining=$((remaining - 1))
        sleep 1
        [[ "$(winvm_utm_automation_state)" != ready ]] || return 0
    done
}

winvm_load_utm_library() {
    if ! winvm_utm_library_unloaded; then
        if [[ "$WINVM_UTM_AUTOMATION_STATE" == unavailable ]]; then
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
        if ! winvm_utm_library_unloaded; then
            if [[ "$WINVM_UTM_AUTOMATION_STATE" == unavailable ]]; then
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
