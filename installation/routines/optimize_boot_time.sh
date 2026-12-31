#!/usr/bin/env bash

# Reference: https://panther.software/configuration-code/raspberry-pi-3-4-faster-boot-time-in-few-easy-steps/

OPTIMIZE_DHCP_CONF="/etc/dhcpcd.conf"
OPTIMIZE_BOOT_CMDLINE_OPTIONS="consoleblank=1 logo.nologo quiet loglevel=0 plymouth.enable=0 vt.global_cursor_default=0 plymouth.ignore-serial-consoles splash fastboot noatime nodiratime noram"
OPTIMIZE_DHCP_CONF_HEADER="## Jukebox DHCP Config"
OPTIMIZE_BOOT_CONF_HEADER="## Jukebox Boot Config"
OPTIMIZE_NGINX_OVERRIDE_DIR="/etc/systemd/system/nginx.service.d"
OPTIMIZE_NGINX_OVERRIDE_FILE="${OPTIMIZE_NGINX_OVERRIDE_DIR}/override.conf"

# cloud-init provisions cloud images. A finished Jukebox is not provisioned at
# boot, but cloud-init-main still runs and delays sysinit.target.
OPTIMIZE_CLOUD_INIT_SERVICES=(
  cloud-init
  cloud-init-main
  cloud-init-local
  cloud-init-network
  cloud-config
  cloud-final
)

_optimize_disable_irrelevant_services() {
  log "  Disable keyboard-setup.service"
  sudo systemctl disable keyboard-setup.service

  log "  Disable triggerhappy.service"
  sudo systemctl disable triggerhappy.service
  sudo systemctl disable triggerhappy.socket

  log "  Disable raspi-config.service"
  sudo systemctl disable raspi-config.service

  log "  Disable apt-daily.service & apt-daily-upgrade.service"
  sudo systemctl disable apt-daily.service
  sudo systemctl disable apt-daily-upgrade.service
  sudo systemctl disable apt-daily.timer
  sudo systemctl disable apt-daily-upgrade.timer

  log "  Disable cloud-init services"
  for service in "${OPTIMIZE_CLOUD_INIT_SERVICES[@]}"
  do
    sudo systemctl disable "${service}.service"
  done

  # The Jukebox does not need a configured network to start: the core binds
  # the local loopback and nginx serves the Web App on the local port.
  # Waiting for the network only delays every unit ordered behind
  # network-online.target.
  log "  Disable NetworkManager-wait-online.service"
  sudo systemctl disable NetworkManager-wait-online.service
}

_optimize_has_system_unit() {
    systemctl cat "$1" >/dev/null 2>&1
}

_optimize_enable_user_linger() {
    if ! command -v loginctl >/dev/null 2>&1; then
        log "  Skip user linger. loginctl is not available."
        return
    fi
    # The core and MPD are user services. Linger keeps their user manager
    # available without a login session; it does not shorten the boot itself.
    log "  Enable user linger for '${CURRENT_USER}'"
    sudo loginctl enable-linger "${CURRENT_USER}"
}

_optimize_nginx_network_ordering() {
  if ! _optimize_has_system_unit nginx.service; then
    log "  Skip nginx ordering. nginx.service is not installed."
    return
  fi

  log "  Remove the network ordering from nginx.service"
  sudo mkdir -p "${OPTIMIZE_NGINX_OVERRIDE_DIR}"
  # Empty assignments reset the dependency lists that the distribution unit
  # declares. nginx only binds a local port, so neither the waiting nor the
  # ordering is required.
  sudo tee "${OPTIMIZE_NGINX_OVERRIDE_FILE}" >/dev/null <<EOF
# Written by the Jukebox installer: serve the Web App without waiting for
# a configured network.
[Unit]
After=
Wants=
EOF
  sudo systemctl daemon-reload
}

_add_options_to_cmdline() {
    local options="$1"

    local cmdlineFile=$(get_boot_cmdline_path)
    if [ ! -s "${cmdlineFile}" ];then
        sudo tee "${cmdlineFile}" <<-EOF
${options}
EOF
    else
        for option in $options
        do
            if ! grep -qiw "$option" "${cmdlineFile}" ; then
                sudo sed -i "s/$/ $option/" "${cmdlineFile}"
            fi
        done
    fi
}

# TODO: If false, actually make sure bluetooth is enabled
_optimize_handle_bluetooth() {
  if [ "$DISABLE_BLUETOOTH" = true ] ; then
    print_lc "  Disable bluetooth"
    sudo systemctl disable hciuart.service
    sudo systemctl disable bluetooth.service
  fi
}

# TODO: Allow options to enable/disable wifi, Dynamic/Static IP etc.
_optimize_static_ip() {
    # Static IP Address and DHCP optimizations
    if [[ $(is_dhcpcd_enabled) == true ]]; then
        if [ "$ENABLE_STATIC_IP" = true ] ; then
            print_lc "  Set static IP address"
            if grep -q "${OPTIMIZE_DHCP_CONF_HEADER}" "$OPTIMIZE_DHCP_CONF"; then
                log "    Skipping. Already set up!"
            else
                # DHCP has not been configured
                log "    ${CURRENT_INTERFACE} is the default network interface"
                log "    ${CURRENT_GATEWAY} is the Router Gateway address"
                log "    Using ${CURRENT_IP_ADDRESS} as the static IP for now"

                sudo tee -a $OPTIMIZE_DHCP_CONF <<-EOF

${OPTIMIZE_DHCP_CONF_HEADER}
interface ${CURRENT_INTERFACE}
static ip_address=${CURRENT_IP_ADDRESS}/24
static routers=${CURRENT_GATEWAY}
static domain_name_servers=${CURRENT_GATEWAY}
noarp

EOF

            fi
        fi
    fi
}

# TODO: Allow both Enable and Disable
_optimize_handle_boot_screen() {
  local configFile=$(get_boot_config_path)
  if [ "$DISABLE_BOOT_SCREEN" = true ] ; then
    log "  Disable RPi rainbow screen"
    if grep -q "${OPTIMIZE_BOOT_CONF_HEADER}" "$configFile"; then
      log "    Skipping. Already set up!"
    else
      sudo tee -a $configFile <<-EOF

${OPTIMIZE_BOOT_CONF_HEADER}
disable_splash=1

EOF
    fi
  fi
}

# TODO: Allow both Enable and Disable
_optimize_handle_boot_logs() {
  if [ "$DISABLE_BOOT_LOGS_PRINT" = true ] ; then
    log "  Disable boot logs"

    _add_options_to_cmdline "${OPTIMIZE_BOOT_CMDLINE_OPTIONS}"
  fi
}

get_nm_active_profile()
{
	local active_profile=$(nmcli -g DEVICE,CONNECTION device status | grep "^${CURRENT_INTERFACE}" | cut -d':' -f2)
	echo "$active_profile"
}

_optimize_static_ip_NetworkManager() {
    if [[ $(is_NetworkManager_enabled) == true ]]; then
        if [ "$ENABLE_STATIC_IP" = true ] ; then
            print_lc "  Set static IP address"
            log "    ${CURRENT_INTERFACE} is the default network interface"
            log "    ${CURRENT_GATEWAY} is the Router Gateway address"
            log "    Using ${CURRENT_IP_ADDRESS} as the static IP for now"
            local active_profile=$(get_nm_active_profile)
            sudo nmcli connection modify "$active_profile" ipv4.method manual ipv4.address "${CURRENT_IP_ADDRESS}/24" ipv4.gateway "$CURRENT_GATEWAY" ipv4.dns "$CURRENT_GATEWAY"
        #else
            # for future deactivation
            #sudo nmcli connection modify "$active_profile" ipv4.method auto ipv4.address "" ipv4.gateway "" ipv4.dns ""
        fi
    fi
}


_optimize_check() {
    print_verify_installation

    local cmdlineFile=$(get_boot_cmdline_path)
    local configFile=$(get_boot_config_path)


    verify_optional_service_enablement keyboard-setup.service disabled
    verify_optional_service_enablement triggerhappy.service disabled
    verify_optional_service_enablement triggerhappy.socket disabled
    verify_optional_service_enablement raspi-config.service disabled
    verify_optional_service_enablement apt-daily.service disabled
    verify_optional_service_enablement apt-daily-upgrade.service disabled
    verify_optional_service_enablement apt-daily.timer disabled
    verify_optional_service_enablement apt-daily-upgrade.timer disabled

    for service in "${OPTIMIZE_CLOUD_INIT_SERVICES[@]}"
    do
        verify_optional_service_enablement "${service}.service" disabled
    done
    verify_optional_service_enablement NetworkManager-wait-online.service disabled
    if command -v loginctl >/dev/null 2>&1; then
        verify_files_exists "/var/lib/systemd/linger/${CURRENT_USER}"
    fi

    if _optimize_has_system_unit nginx.service; then
        verify_files_exists "${OPTIMIZE_NGINX_OVERRIDE_FILE}"
        verify_file_contains_string "After=" "${OPTIMIZE_NGINX_OVERRIDE_FILE}"
        verify_file_contains_string "Wants=" "${OPTIMIZE_NGINX_OVERRIDE_FILE}"
    fi

    if [ "$DISABLE_BLUETOOTH" = true ] ; then
        verify_optional_service_enablement hciuart.service disabled
        verify_optional_service_enablement bluetooth.service disabled
    fi

    if [ "$ENABLE_STATIC_IP" = true ] ; then
        if [[ $(is_dhcpcd_enabled) == true ]]; then
            verify_file_contains_string_once "${OPTIMIZE_DHCP_CONF_HEADER}" "${OPTIMIZE_DHCP_CONF}"
            verify_file_contains_string "${CURRENT_INTERFACE}" "${OPTIMIZE_DHCP_CONF}"
            verify_file_contains_string "${CURRENT_IP_ADDRESS}" "${OPTIMIZE_DHCP_CONF}"
            verify_file_contains_string "${CURRENT_GATEWAY}" "${OPTIMIZE_DHCP_CONF}"
        fi

        if [[ $(is_NetworkManager_enabled) == true ]]; then
            local active_profile=$(get_nm_active_profile)
            # Pi OS Trixie may render its NM connection from netplan, in which
            # case the profile is not persisted as a .nmconnection keyfile.
            # Ask NetworkManager directly for the resolved settings.
            local nm_settings=$(nmcli -t -f ipv4.method,ipv4.addresses,ipv4.gateway connection show "${active_profile}")
            log "  Verify static IP via nmcli for connection '${active_profile}'"
            if [[ "${nm_settings}" != *"${CURRENT_IP_ADDRESS}"* ]]; then
                exit_on_error "ERROR: nmcli does not report '${CURRENT_IP_ADDRESS}' on connection '${active_profile}':\n${nm_settings}"
            fi
            if [[ "${nm_settings}" != *"${CURRENT_GATEWAY}"* ]]; then
                exit_on_error "ERROR: nmcli does not report gateway '${CURRENT_GATEWAY}' on connection '${active_profile}':\n${nm_settings}"
            fi
            log "  CHECK"
        fi
    fi
    if [ "$DISABLE_BOOT_SCREEN" = true ] ; then
        verify_file_contains_string_once "${OPTIMIZE_BOOT_CONF_HEADER}" "${configFile}"
    fi

    if [ "$DISABLE_BOOT_LOGS_PRINT" = true ] ; then
        for option in $OPTIMIZE_BOOT_CMDLINE_OPTIONS
        do
            verify_file_contains_string_once $option "${cmdlineFile}"
        done
    fi
}

_run_optimize_boot_time() {
    _optimize_disable_irrelevant_services
    _optimize_enable_user_linger
    _optimize_nginx_network_ordering
    _optimize_handle_boot_screen
    _optimize_handle_boot_logs
    _optimize_handle_bluetooth
    _optimize_static_ip
    _optimize_static_ip_NetworkManager
    _optimize_check
}

optimize_boot_time() {
    run_with_log_frame _run_optimize_boot_time "Optimize boot time"
}
