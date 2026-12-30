#!/usr/bin/env bash

# Tests for the USB storage installer routine without touching the host:
# package selection, file installation, service enable/disable and the
# confirmed ext4 ownership adoption only run against temporary paths.

set -euo pipefail

SOURCE="${BASH_SOURCE[0]}"
SCRIPT_DIR="$(dirname "$SOURCE")"
REPOSITORY_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT

export INSTALLATION_PATH="${REPOSITORY_ROOT}"
export SYSTEMD_PATH="${work}/etc/systemd/system"

source "${REPOSITORY_ROOT}/installation/includes/01_default_config.sh"
source "${REPOSITORY_ROOT}/installation/includes/02_helpers.sh"
source "${REPOSITORY_ROOT}/installation/routines/setup_usb_storage.sh"

log() { :; }
print_c() { :; }
print_lc() { :; }
clear_c() { :; }
exit_on_error() { echo "ERROR: $*" >&2; exit 1; }

CURRENT_USER="$(id -un)"
CURRENT_USER_GROUP="$(id -gn)"

USB_STORAGE_LIB_DIR="${work}/usr/local/lib/phoniebox"
USB_STORAGE_SCRIPT_TARGET="${USB_STORAGE_LIB_DIR}/phoniebox_usb_storage.py"
USB_STORAGE_SERVICE_TARGET="${SYSTEMD_PATH}/${USB_STORAGE_SERVICE_NAME}"
USB_STORAGE_CONFIG_TARGET="${work}/etc/phoniebox-usb-storage.conf"

SYSTEMCTL_LOG="${work}/systemctl.log"
APT_LOG="${work}/apt.log"
SUDO_LOG="${work}/sudo.log"
: > "${SYSTEMCTL_LOG}"
: > "${APT_LOG}"
: > "${SUDO_LOG}"

systemctl() {
    printf '%s\n' "$*" >> "${SYSTEMCTL_LOG}"
    case "$1" in
        is-enabled) echo disabled ;;
        is-active) echo inactive ;;
    esac
}

apt-get() {
    printf '%s\n' "$*" >> "${APT_LOG}"
}

dpkg() {
    [[ "$*" == *ntfs-3g* ]] && return 1
    return 0
}

sudo() {
    printf '%s\n' "$*" >> "${SUDO_LOG}"
    "$@"
}

fs_music="${work}/music"
mkdir -p "${fs_music}"

# _run_setup_usb_storage derives LIBRARY_ROOT from the installer's MPD config.
# The installation itself is covered here through its parts.
_usb_storage_install_files "${fs_music}"

test -f "${USB_STORAGE_SCRIPT_TARGET}"
test -f "${USB_STORAGE_SERVICE_TARGET}"
test -f "${USB_STORAGE_CONFIG_TARGET}"
test -x "${USB_STORAGE_SCRIPT_TARGET}"
grep -qx "SOURCE_ROOT=/run/phoniebox-usb" "${USB_STORAGE_CONFIG_TARGET}"
grep -qx "LIBRARY_ROOT=${fs_music}" "${USB_STORAGE_CONFIG_TARGET}"
grep -qx "OWNER=${CURRENT_USER}" "${USB_STORAGE_CONFIG_TARGET}"
grep -qx "GROUP=${CURRENT_USER_GROUP}" "${USB_STORAGE_CONFIG_TARGET}"
grep -q "daemon-reload" "${SYSTEMCTL_LOG}"
grep -q "enable --now phoniebox-usb-storage.service" "${SYSTEMCTL_LOG}"

# Disabling keeps the files in place and stops the service.
: > "${SYSTEMCTL_LOG}"
_usb_storage_disable_service
grep -q "disable --now phoniebox-usb-storage.service" "${SYSTEMCTL_LOG}"

# Only missing packages are installed.
: > "${APT_LOG}"
_usb_storage_ensure_packages
grep -q "install --no-install-recommends ntfs-3g" "${APT_LOG}"
if grep -q "exfatprogs" "${APT_LOG}"; then
    echo "ERROR: an installed package was requested again" >&2
    exit 1
fi

# Ownership adoption runs only for confirmed media and waits for the mount.
mkdir -p "${fs_music}/usb/UUID-ONE"
mountpoint() { return 0; }
USB_STORAGE_ADOPT_UUIDS=(UUID-ONE)
: > "${SUDO_LOG}"
_usb_storage_adopt_ownership "${fs_music}"
grep -q "chown -R ${CURRENT_USER}:${CURRENT_USER_GROUP} ${fs_music}/usb/UUID-ONE" "${SUDO_LOG}"

USB_STORAGE_ADOPT_UUIDS=()
: > "${SUDO_LOG}"
_usb_storage_adopt_ownership "${fs_music}"
if grep -q "chown" "${SUDO_LOG}"; then
    echo "ERROR: ownership was changed without confirmation" >&2
    exit 1
fi

echo "USB storage setup tests passed"
