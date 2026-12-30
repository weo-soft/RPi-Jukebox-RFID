#!/usr/bin/env bash

USB_STORAGE_SERVICE_NAME="phoniebox-usb-storage.service"
USB_STORAGE_SERVICE_TARGET="${SYSTEMD_PATH}/${USB_STORAGE_SERVICE_NAME}"
USB_STORAGE_LIB_DIR="/usr/local/lib/phoniebox"
USB_STORAGE_SCRIPT_TARGET="${USB_STORAGE_LIB_DIR}/phoniebox_usb_storage.py"
USB_STORAGE_CONFIG_TARGET="/etc/phoniebox-usb-storage.conf"
USB_STORAGE_SOURCE_PATH="${INSTALLATION_PATH}/resources/system"
USB_STORAGE_ADOPT_UUIDS=()

_usb_storage_field() {
    local line=" $1"
    local key="$2"
    sed -n "s/.*[[:space:]]${key}=\"\([^\"]*\)\".*/\1/p" <<< "${line}"
}

_usb_storage_lsblk() {
    lsblk -P -o NAME,PATH,TYPE,FSTYPE,LABEL,UUID,TRAN,RM,PKNAME,MOUNTPOINT
}

_usb_storage_findmnt() {
    local path
    for path in / /boot /boot/firmware; do
        findmnt -no SOURCE "${path}" 2>/dev/null
    done
}

_usb_storage_system_sources() {
    {
        _usb_storage_findmnt
        awk 'NR > 1 { print $1 }' /proc/swaps 2>/dev/null
    } | sed 's/\[.*\]$//'
}

_usb_storage_system_disks() {
    local source line path pkname
    local devices
    devices=$(_usb_storage_lsblk 2>/dev/null) || return 0
    while read -r source; do
        [[ -n "${source}" ]] || continue
        while IFS= read -r line; do
            [[ -n "${line}" ]] || continue
            path=$(_usb_storage_field "${line}" PATH)
            [[ "${path}" == "${source}" ]] || continue
            pkname=$(_usb_storage_field "${line}" PKNAME)
            if [[ -n "${pkname}" ]]; then
                printf '%s\n' "${pkname}"
            else
                _usb_storage_field "${line}" NAME
            fi
            break
        done <<< "${devices}"
    done < <(_usb_storage_system_sources)
}

_usb_storage_ext4_media() {
    local devices line name type path fstype uuid label pkname disk tran rm
    local rm_line source system_disk is_system
    local -A disk_tran=()
    local -A disk_rm=()
    local -a lines=()
    local -a system_sources=()
    local -a system_disks=()

    devices=$(_usb_storage_lsblk 2>/dev/null) || return 0
    while IFS= read -r line; do
        [[ -n "${line}" ]] || continue
        lines+=("${line}")
        name=$(_usb_storage_field "${line}" NAME)
        type=$(_usb_storage_field "${line}" TYPE)
        if [[ "${type}" == "disk" ]]; then
            disk_tran["${name}"]=$(_usb_storage_field "${line}" TRAN)
            disk_rm["${name}"]=$(_usb_storage_field "${line}" RM)
        fi
    done <<< "${devices}"

    while IFS= read -r source; do
        [[ -n "${source}" ]] && system_sources+=("${source}")
    done < <(_usb_storage_system_sources)
    while IFS= read -r system_disk; do
        [[ -n "${system_disk}" ]] && system_disks+=("${system_disk}")
    done < <(_usb_storage_system_disks)

    for line in "${lines[@]}"; do
        type=$(_usb_storage_field "${line}" TYPE)
        [[ "${type}" == "part" || "${type}" == "disk" ]] || continue
        fstype=$(_usb_storage_field "${line}" FSTYPE)
        [[ "${fstype}" == "ext4" ]] || continue
        uuid=$(_usb_storage_field "${line}" UUID)
        [[ -n "${uuid}" ]] || continue
        path=$(_usb_storage_field "${line}" PATH)
        name=$(_usb_storage_field "${line}" NAME)
        label=$(_usb_storage_field "${line}" LABEL)
        pkname=$(_usb_storage_field "${line}" PKNAME)
        rm_line=$(_usb_storage_field "${line}" RM)
        disk="${pkname:-${name}}"
        tran="${disk_tran[${disk}]:-}"
        rm="${disk_rm[${disk}]:-}"
        [[ "${tran}" == "usb" || "${rm}" == "1" || "${rm_line}" == "1" ]] || continue
        is_system=false
        for source in "${system_sources[@]}"; do
            [[ "${source}" == "${path}" ]] && is_system=true
        done
        for system_disk in "${system_disks[@]}"; do
            [[ "${system_disk}" == "${disk}" ]] && is_system=true
        done
        [[ "${is_system}" == "true" ]] && continue
        printf '%s|%s|%s\n' "${uuid}" "${label}" "${path}"
    done
}

_usb_storage_music_directory() {
    local conf="${MPD_CONF_PATH:-}"
    local directory
    [[ -n "${conf}" && -r "${conf}" ]] || return 1
    directory=$(sed -n 's/^[[:space:]]*music_directory[[:space:]]*"\([^"]*\)".*/\1/p' "${conf}" | head -n 1)
    [[ -n "${directory}" ]] || return 1
    printf '%s\n' "${directory}"
}

_usb_storage_offer_ext4_ownership() {
    if [[ "${ENABLE_USB_STORAGE:-false}" != "true" ]]; then
        return 0
    fi
    if [[ "${NON_INTERACTIVE:-}" == "true" || -n "${ANSWER_FILE:-}" || "${CI_RUNNING:-}" == "true" ]]; then
        return 0
    fi

    local uuid label path display_label
    while IFS='|' read -r uuid label path; do
        [[ -n "${uuid}" ]] || continue
        display_label="${label:-${uuid}}"
        if ui_yesno_default_no "Take ownership of the ext4 USB medium '${display_label}' (${path}, UUID ${uuid}) for ${CURRENT_USER}?

The installer will run chown -R on this medium. Later media are not changed automatically."; then
            if [[ " ${USB_STORAGE_ADOPT_UUIDS[*]} " != *" ${uuid} "* ]]; then
                USB_STORAGE_ADOPT_UUIDS+=("${uuid}")
            fi
            log "USB ownership confirmed for ${uuid}"
        else
            log "USB ownership declined for ${uuid}"
        fi
    done < <(_usb_storage_ext4_media)
}

_usb_storage_ensure_packages() {
    local packages=(exfatprogs ntfs-3g python3-pyudev)
    local missing=()
    local package
    for package in "${packages[@]}"; do
        if ! dpkg -s "${package}" >/dev/null 2>&1; then
            missing+=("${package}")
        fi
    done
    if (( ${#missing[@]} > 0 )); then
        print_lc "  Install USB filesystem support: ${missing[*]}"
        sudo apt-get -y install --no-install-recommends "${missing[@]}" \
            || exit_on_error "Failed to install USB storage packages"
    fi
}

_usb_storage_write_config() {
    local music_directory="$1"
    {
        printf 'SOURCE_ROOT=/run/phoniebox-usb\n'
        printf 'LIBRARY_ROOT=%s\n' "${music_directory}"
        printf 'OWNER=%s\n' "${CURRENT_USER}"
        printf 'GROUP=%s\n' "${CURRENT_USER_GROUP}"
        printf 'STATUS_FILE=/run/phoniebox-usb-storage.json\n'
        printf 'SOCKET_PATH=/run/phoniebox-usb-storage.sock\n'
    } | sudo tee "${USB_STORAGE_CONFIG_TARGET}" >/dev/null
    sudo chmod 644 "${USB_STORAGE_CONFIG_TARGET}"
}

_usb_storage_install_files() {
    local music_directory="$1"
    sudo install -d -m 755 "${USB_STORAGE_LIB_DIR}"
    sudo install -d -m 755 "${SYSTEMD_PATH}"
    sudo install -d -m 755 "$(dirname "${USB_STORAGE_CONFIG_TARGET}")"
    sudo install -m 755 "${USB_STORAGE_SOURCE_PATH}/phoniebox_usb_storage.py" \
        "${USB_STORAGE_SCRIPT_TARGET}"
    sudo install -m 644 "${USB_STORAGE_SOURCE_PATH}/phoniebox-usb-storage.service" \
        "${USB_STORAGE_SERVICE_TARGET}"
    _usb_storage_write_config "${music_directory}"
    sudo systemctl daemon-reload
    sudo systemctl enable --now "${USB_STORAGE_SERVICE_NAME}"
}

_usb_storage_disable_service() {
    if [[ -f "${USB_STORAGE_SERVICE_TARGET}" ]]; then
        print_lc "  Disable USB storage service"
        sudo systemctl disable --now "${USB_STORAGE_SERVICE_NAME}" || true
        sudo systemctl daemon-reload
    fi
}

_usb_storage_adopt_ownership() {
    local music_directory="$1"
    local uuid target attempts
    local wait_attempts="${USB_STORAGE_MOUNT_WAIT_ATTEMPTS:-30}"

    (( ${#USB_STORAGE_ADOPT_UUIDS[@]} > 0 )) || return 0
    for uuid in "${USB_STORAGE_ADOPT_UUIDS[@]}"; do
        if [[ ! "${uuid}" =~ ^[A-Za-z0-9._-]+$ ]]; then
            log "Skipping ownership adoption for invalid UUID '${uuid}'"
            continue
        fi
        target="${music_directory}/usb/${uuid}"
        attempts=${wait_attempts}
        while (( attempts > 0 )); do
            if mountpoint -q "${target}" 2>/dev/null; then
                break
            fi
            sleep 1
            attempts=$(( attempts - 1 ))
        done
        if ! mountpoint -q "${target}" 2>/dev/null; then
            print_c "  WARNING: USB medium ${uuid} did not appear under ${target}; ownership was not changed."
            continue
        fi
        print_lc "  Take ownership of USB medium ${uuid}"
        if sudo chown -R "${CURRENT_USER}:${CURRENT_USER_GROUP}" "${target}"; then
            log "  Ownership of ${target} set to ${CURRENT_USER}:${CURRENT_USER_GROUP}"
        else
            print_c "  WARNING: Could not take ownership of ${target}; the medium remains read-only for the jukebox user."
        fi
    done
}

_usb_storage_wait_for_status() {
    local attempts="${USB_STORAGE_STATUS_WAIT_ATTEMPTS:-20}"
    while (( attempts > 0 )); do
        if [[ -r /run/phoniebox-usb-storage.json ]]; then
            return 0
        fi
        sleep 0.5
        attempts=$(( attempts - 1 ))
    done
    return 1
}

_usb_storage_check() {
    local music_directory="$1"
    print_verify_installation
    verify_files_exists "${USB_STORAGE_SCRIPT_TARGET}" \
        "${USB_STORAGE_CONFIG_TARGET}" "${USB_STORAGE_SERVICE_TARGET}"
    verify_files_chown root root "${USB_STORAGE_SCRIPT_TARGET}" \
        "${USB_STORAGE_CONFIG_TARGET}" "${USB_STORAGE_SERVICE_TARGET}"
    verify_file_contains_string "LIBRARY_ROOT=${music_directory}" \
        "${USB_STORAGE_CONFIG_TARGET}"
    verify_apt_packages exfatprogs ntfs-3g python3-pyudev
    verify_service_enablement "${USB_STORAGE_SERVICE_NAME}" enabled
    verify_service_state "${USB_STORAGE_SERVICE_NAME}" active
    if ! _usb_storage_wait_for_status; then
        print_c "  WARNING: USB storage status file did not appear; check 'systemctl status ${USB_STORAGE_SERVICE_NAME}'."
    fi
}

_run_setup_usb_storage() {
    local music_directory
    if ! music_directory=$(_usb_storage_music_directory); then
        print_c "  WARNING: Could not determine music_directory from ${MPD_CONF_PATH}; USB storage is not installed."
        return 0
    fi
    _usb_storage_ensure_packages
    _usb_storage_install_files "${music_directory}"
    _usb_storage_adopt_ownership "${music_directory}"
    _usb_storage_check "${music_directory}"
}

setup_usb_storage() {
    if [[ "${ENABLE_USB_STORAGE:-false}" == "true" ]]; then
        run_with_log_frame _run_setup_usb_storage "Install USB storage"
    else
        run_with_log_frame _usb_storage_disable_service "Disable USB storage"
    fi
}
