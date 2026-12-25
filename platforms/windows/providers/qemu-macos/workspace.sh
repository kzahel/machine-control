#!/usr/bin/env bash

set -euo pipefail

readonly PROVIDER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../../scripts/common.sh
source "$PROVIDER_DIR/../../scripts/common.sh"
# shellcheck source=../../../../providers/workspaces/common.sh
source "$WINVM_REPO_DIR/../../providers/workspaces/common.sh"

workspace_require_tools
if [[ "$(uname -s)" != Darwin ]]; then
    printf 'The QEMU workspace provider requires macOS\n' >&2
    exit 1
fi
if [[ -n "${MACHINE_CONTROL_WORKSPACE_HANDLE:-}" ]]; then
    workspace_refusal capabilities workspace_selection_conflict \
        'Workspace management cannot run through a selected workspace'
    exit $?
fi

export MC_QEMU_BIN="$WINVM_QEMU_BIN"
export MC_QEMU_RUNTIME_DIR="$WINVM_QEMU_RUNTIME_DIR"
export MC_QEMU_BOOT_TIMEOUT="$WINVM_BOOT_TIMEOUT"
export MC_QEMU_SHUTDOWN_TIMEOUT="$WINVM_SHUTDOWN_TIMEOUT"
export MC_QEMU_EXEC_TIMEOUT="$WINVM_POST_UPDATE_REPORT_TIMEOUT"

current_guarded=false
if [[ "$WINVM_WORKSPACE_DEVELOPMENT_PROVEN" == true &&
      "$WINVM_TARGET_ROLE" == candidate &&
      "$WINVM_UTM_NAME" == "$WINVM_WORKSPACE_DEVELOPMENT_NAME" &&
      "$WINVM_EXPECTED_UTM_ID" == "$WINVM_WORKSPACE_DEVELOPMENT_ID" &&
      -n "$WINVM_EXPECTED_UTM_ID" ]]; then
    current_guarded=true
fi

# The policy is shared with libvirt; providers/workspaces/qemu-macos.sh
# replaces only its hypervisor operations.
QEMU_WORKSPACE_DEVELOPMENT_VM_DIR="$WINVM_QEMU_VM_DIR"
LIBVIRT_WORKSPACE_CORE="$WINVM_REPO_DIR/../../providers/qemu-macos/qemu_provider.py"
LIBVIRT_WORKSPACE_PLATFORM_BIN="$WINVM_REPO_DIR/bin/winvm"
LIBVIRT_WORKSPACE_PROVIDER=qemu-macos-windows
LIBVIRT_WORKSPACE_STATE_DIR="$WINVM_WORKSPACE_STATE_DIR"
LIBVIRT_WORKSPACE_CLAIM_STATE_DIR="$WINVM_CLAIM_STATE_DIR"
LIBVIRT_WORKSPACE_CURRENT_GUARDED="$current_guarded"
LIBVIRT_WORKSPACE_DEVELOPMENT_NAME="$WINVM_WORKSPACE_DEVELOPMENT_NAME"
LIBVIRT_WORKSPACE_DEVELOPMENT_ID="$WINVM_WORKSPACE_DEVELOPMENT_ID"
LIBVIRT_WORKSPACE_DEVELOPMENT_PROVEN="$WINVM_WORKSPACE_DEVELOPMENT_PROVEN"
LIBVIRT_WORKSPACE_READY_BASE_NAME="$WINVM_WORKSPACE_READY_BASE_NAME"
LIBVIRT_WORKSPACE_READY_BASE_ID="$WINVM_WORKSPACE_READY_BASE_ID"
LIBVIRT_WORKSPACE_READY_BASE_PROVEN="$WINVM_WORKSPACE_READY_BASE_PROVEN"
LIBVIRT_WORKSPACE_ALLOW_SHARED_BASE="$WINVM_WORKSPACE_ALLOW_SHARED_BASE"
LIBVIRT_WORKSPACE_STORAGE_PATH="$WINVM_WORKSPACE_STORAGE_PATH"
LIBVIRT_WORKSPACE_MIN_FREE_BYTES="$WINVM_WORKSPACE_MIN_FREE_BYTES"
LIBVIRT_WORKSPACE_MAX_TEMPORARY="$WINVM_WORKSPACE_MAX_TEMPORARY"
LIBVIRT_WORKSPACE_MAX_RETAINED="$WINVM_WORKSPACE_MAX_RETAINED"
LIBVIRT_WORKSPACE_CANDIDATE_PREFIX="$WINVM_WORKSPACE_CANDIDATE_PREFIX"

# shellcheck source=../../../../providers/workspaces/qemu-macos.sh
source "$WINVM_REPO_DIR/../../providers/workspaces/qemu-macos.sh"
libvirt_workspace_main "$@"
