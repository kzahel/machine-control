#!/usr/bin/env bash

# Headless QEMU-on-macOS workspaces. The receipt, claim, limit and retention
# policy is the shared libvirt one; this file replaces its hypervisor calls.
#
# The development VM lives in its configured directory. Every other workspace
# VM, including a separate ready base, lives at STORAGE_PATH/NAME.

# shellcheck source=libvirt-linux.sh
source "$(dirname "${BASH_SOURCE[0]}")/libvirt-linux.sh"

# The shared derive call always passes these; UEFI variables here are a plain
# file inside each VM directory, copied by the provider itself.
LIBVIRT_WORKSPACE_NVRAM_DIRECTORY=""
LIBVIRT_WORKSPACE_NVRAM_TEMPLATE=""

qemu_workspace_vm_dir() {
    if [[ "$1" == "$LIBVIRT_WORKSPACE_DEVELOPMENT_NAME" ]]; then
        printf '%s\n' "$QEMU_WORKSPACE_DEVELOPMENT_VM_DIR"
    else
        printf '%s/%s\n' "$LIBVIRT_WORKSPACE_STORAGE_PATH" "$1"
    fi
}

libvirt_workspace_core_for() {
    local name="$1" identifier="$2"
    shift 2
    MC_QEMU_VM_DIR="$(qemu_workspace_vm_dir "$name")" \
        MC_QEMU_EXPECTED_NAME="$name" MC_QEMU_EXPECTED_UUID="$identifier" \
        "${PYTHON:-python3}" "$LIBVIRT_WORKSPACE_CORE" "$@"
}

libvirt_workspace_domain_for() {
    local name="$1" identifier="$2" operation="$3"
    shift 3
    case "$operation" in
        derive)
            [[ "${1:-}" == --name && -n "${2:-}" ]] || return 2
            libvirt_workspace_core_for "$name" "$identifier" workspace-derive \
                --name "$2" --destination "$LIBVIRT_WORKSPACE_STORAGE_PATH/$2"
            ;;
        *) return 2 ;;
    esac
}

libvirt_workspace_cleanup_derived() {
    local target_name="$1" target_id="$2" source_id="$4"
    libvirt_workspace_core_for "$target_name" "$target_id" workspace-release \
        --source-uuid "$source_id"
}

libvirt_workspace_limits_valid() {
    [[ "$LIBVIRT_WORKSPACE_MIN_FREE_BYTES" =~ ^[0-9]+$ &&
       "$LIBVIRT_WORKSPACE_MAX_TEMPORARY" =~ ^[0-9]+$ &&
       "$LIBVIRT_WORKSPACE_MAX_RETAINED" =~ ^[0-9]+$ &&
       "$LIBVIRT_WORKSPACE_MAX_RETAINED" -ge 1 &&
       "$LIBVIRT_WORKSPACE_CANDIDATE_PREFIX" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]]
}
