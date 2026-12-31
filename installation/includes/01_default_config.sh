#!/usr/bin/env bash

# NOTE: All defaults use ${VAR:-"default"} so that values already set via
# answer files, --non-interactive, or the environment are NOT overwritten.
ENABLE_STATIC_IP=${ENABLE_STATIC_IP:-"false"}
ENABLE_AUTOHOTSPOT=${ENABLE_AUTOHOTSPOT:-"false"}
AUTOHOTSPOT_PROFILE=${AUTOHOTSPOT_PROFILE:-"Phoniebox_Hotspot"}
# Empty values are filled in for this Phoniebox: the SSID gets the host name
# and every installation generates its own password
AUTOHOTSPOT_SSID=${AUTOHOTSPOT_SSID:-""}
AUTOHOTSPOT_PASSWORD=${AUTOHOTSPOT_PASSWORD:-""}
AUTOHOTSPOT_IP=${AUTOHOTSPOT_IP:-"10.0.0.1"}
AUTOHOTSPOT_COUNTRYCODE=${AUTOHOTSPOT_COUNTRYCODE:-""}
DISABLE_BLUETOOTH=${DISABLE_BLUETOOTH:-"true"}
DISABLE_BOOT_SCREEN=${DISABLE_BOOT_SCREEN:-"true"}
DISABLE_BOOT_LOGS_PRINT=${DISABLE_BOOT_LOGS_PRINT:-"true"}
SETUP_MPD=${SETUP_MPD:-"true"}
ENABLE_MPD_OVERWRITE_INSTALL=${ENABLE_MPD_OVERWRITE_INSTALL:-"true"}
SETUP_SPOTIFY=${SETUP_SPOTIFY:-"false"}
SPOTIFY_CLIENT_ID=${SPOTIFY_CLIENT_ID:-""}
SPOTIFY_DEFAULT_REDIRECT_URI="http://127.0.0.1:3000/api/v1/spotify/oauth/callback"
SPOTIFY_REDIRECT_URI=${SPOTIFY_REDIRECT_URI:-"$SPOTIFY_DEFAULT_REDIRECT_URI"}
SPOTIFY_DEVICE_NAME=${SPOTIFY_DEVICE_NAME:-"Phoniebox"}
# The Soloist API key is entered in the interview or read from this file.
# It is never written to the answer file or the installation log.
SPOTIFY_SOLOIST_API_KEY=${SPOTIFY_SOLOIST_API_KEY:-""}
SPOTIFY_SOLOIST_API_KEY_FILE=${SPOTIFY_SOLOIST_API_KEY_FILE:-""}
UPDATE_RASPI_OS=${UPDATE_RASPI_OS:-"false"}
ENABLE_RFID_READER=${ENABLE_RFID_READER:-"true"}
# Reader module preselected for the RFID reader setup, e.g. rc522_spi
RFID_READER_MODULE=${RFID_READER_MODULE:-""}
# Reader dependency handling ('auto' or 'no') and semicolon-separated
# key=value pairs for readers that need device or pin values
RFID_READER_DEPS=${RFID_READER_DEPS:-"auto"}
RFID_READER_PARAMS=${RFID_READER_PARAMS:-""}
ENABLE_MCP23017=${ENABLE_MCP23017:-"false"}
MCP23017_ADDRESS=${MCP23017_ADDRESS:-"0x20"}
MCP23017_I2C_BUS=${MCP23017_I2C_BUS:-"1"}
ENABLE_SAMBA=${ENABLE_SAMBA:-"false"}
ENABLE_USB_STORAGE=${ENABLE_USB_STORAGE:-"true"}
# Jellyfin: enabled together with the server/credentials below; the values are
# consumed by setup_jellyfin.sh.
ENABLE_JELLYFIN=${ENABLE_JELLYFIN:-"false"}
JELLYFIN_HOST=${JELLYFIN_HOST:-""}
JELLYFIN_FALLBACK_HOST=${JELLYFIN_FALLBACK_HOST:-""}
JELLYFIN_USERNAME=${JELLYFIN_USERNAME:-""}
JELLYFIN_PASSWORD=${JELLYFIN_PASSWORD:-""}
ENABLE_WEBAPP=${ENABLE_WEBAPP:-"true"}
ENABLE_KIOSK_MODE=${ENABLE_KIOSK_MODE:-"false"}
DISABLE_ONBOARD_AUDIO=${DISABLE_ONBOARD_AUDIO:-"false"}
# Device tree overlay of a HiFiBerry sound card, e.g. hifiberry-dacplus
HIFIBERRY_BOARD=${HIFIBERRY_BOARD:-""}
# What to do with an installation that already exists in non-interactive mode
EXISTING_INSTALL_ACTION=${EXISTING_INSTALL_ACTION:-"backup"}
# Repository settings used by the answer file validation and the git setup
GIT_USER=${GIT_USER:-"MiczFlor"}
GIT_BRANCH=${GIT_BRANCH:-"future3/main"}
# HTTPS works without repository credentials. Developers can explicitly opt in
# to SSH; a failed SSH fetch still falls back to HTTPS.
GIT_USE_SSH=${GIT_USE_SSH:-"false"}

# Valid values
# - release-only: download an exact-commit release bundle
# - true: download an exact-commit development or release bundle
# - false: unsupported legacy setting; installation will fail
ENABLE_WEBAPP_PROD_DOWNLOAD=${ENABLE_WEBAPP_PROD_DOWNLOAD:-"release-only"}
