#!/usr/bin/env bash

JELLYFIN_SETTINGS_FILE="${SETTINGS_PATH}/jukebox.yaml"

_jellyfin_write_config() {
  # The helper keeps the existing Jellyfin block and moves the password to
  # the secret store. Values travel through the environment, never through
  # the command line.
  JELLYFIN_HOST="$JELLYFIN_HOST" \
  JELLYFIN_FALLBACK_HOST="${JELLYFIN_FALLBACK_HOST:-}" \
  JELLYFIN_USERNAME="${JELLYFIN_USERNAME:-}" \
  JELLYFIN_PASSWORD="${JELLYFIN_PASSWORD:-}" \
  "${VIRTUAL_ENV}/bin/python3" \
    "${INSTALLATION_PATH}/installation/helpers/jellyfin_settings.py" \
    --config "${JELLYFIN_SETTINGS_FILE}"
  if [ $? -ne 0 ]; then
    print_c "  WARNING: Failed to write jellyfin config to ${JELLYFIN_SETTINGS_FILE}."
    ENABLE_JELLYFIN=false
  fi
}

_jellyfin_set_user_config() {
  print_lc "  Configure Jellyfin"

  # In non-interactive mode (--config / --non-interactive) the server and the
  # credentials are supplied via the flat config file / environment
  # (JELLYFIN_HOST plus JELLYFIN_USERNAME and JELLYFIN_PASSWORD). No 'read'
  # prompts are issued — a missing value skips Jellyfin setup.
  if [[ "${NON_INTERACTIVE:-}" == "true" ]]; then
    if [[ -z "$JELLYFIN_HOST" ]]; then
      print_c "  WARNING: Jellyfin server URL is required. Skipping Jellyfin setup."
      ENABLE_JELLYFIN=false
      return
    fi
    if [[ -n "$JELLYFIN_USERNAME" && -n "$JELLYFIN_PASSWORD" ]]; then
      _jellyfin_write_config
      return
    fi
    print_c "  WARNING: Jellyfin username and password are required. Skipping Jellyfin setup."
    ENABLE_JELLYFIN=false
    return
  fi

  print_lc "    Enter your Jellyfin server URL (e.g. http://jellyfin.local:8096):"
  read -r JELLYFIN_HOST
  print_lc "    Enter an optional Jellyfin fallback server URL (leave empty to keep the current value):"
  read -r JELLYFIN_FALLBACK_HOST

  unset JELLYFIN_USERNAME JELLYFIN_PASSWORD
  print_lc "    Enter the Jellyfin username:"
  read -r JELLYFIN_USERNAME
  print_lc "    Enter the Jellyfin password (input is hidden):"
  read -r -s JELLYFIN_PASSWORD
  echo
  print_lc "    The login token inherits the library permissions of that user."

  if [[ -z "$JELLYFIN_HOST" ]]; then
    print_c "  WARNING: Jellyfin server URL is required. Skipping Jellyfin setup."
    ENABLE_JELLYFIN=false
    return
  fi
  if [[ -z "$JELLYFIN_USERNAME" || -z "$JELLYFIN_PASSWORD" ]]; then
    print_c "  WARNING: Jellyfin username and password are required. Skipping Jellyfin setup."
    ENABLE_JELLYFIN=false
    return
  fi

  _jellyfin_write_config
}

_jellyfin_check() {
  print_verify_installation
  echo "  [Jellyfin] Phoniebox Jellyfin plugin will be activated on next boot."
}

_jellyfin_prepare_directories() {
  mkdir -p "${SHARED_PATH}/media" \
    "${SHARED_PATH}/media/jellyfin" \
    "${SHARED_PATH}/media/jellyfin/files" \
    "${SHARED_PATH}/media/jellyfin/partial"
  chmod 0700 "${SHARED_PATH}/media" \
    "${SHARED_PATH}/media/jellyfin" \
    "${SHARED_PATH}/media/jellyfin/files" \
    "${SHARED_PATH}/media/jellyfin/partial"
  if [[ "$(id -u)" -eq 0 \
      && -n "${CURRENT_USER:-}" \
      && -n "${CURRENT_USER_GROUP:-}" ]]; then
    chown -R "${CURRENT_USER}:${CURRENT_USER_GROUP}" \
      "${SHARED_PATH}/media"
  fi
}

setup_jellyfin() {
  if [[ "$ENABLE_JELLYFIN" == true ]]; then
    _jellyfin_prepare_directories
    run_with_log_frame _jellyfin_set_user_config "Setup Jellyfin"
    if [[ "$ENABLE_JELLYFIN" == true ]]; then
      _jellyfin_check
    fi
  else
    log "Jellyfin setup skipped."
  fi
}
