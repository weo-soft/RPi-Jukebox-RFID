#!/usr/bin/env bash

install() {
  clear_c
  customize_options
  clear_c
  show_install_start_message
  show_slow_hardware_message
  prepare_dependencies
  set_raspi_config
  init_git_repo_from_tardir
  setup_jukebox_core
  setup_mcp23017
  setup_mpd
  setup_usb_storage
  setup_spotify
  setup_samba
  setup_jellyfin
  setup_jukebox_webapp
  # Audio HAT overlay — only when a board was selected.
  if [[ -n "${HIFIBERRY_BOARD}" ]]; then
      (cd "${INSTALLATION_PATH}/installation/components" && \
          run_and_print_lc ./setup_hifiberry.sh enable "${HIFIBERRY_BOARD}")
  fi
  setup_kiosk_mode
  setup_display
  optimize_boot_time
  setup_autohotspot
  setup_postinstall
  # The reader setup can ask for pins or ports, so it runs after the unattended part
  setup_rfid_reader
  cleanup
}
