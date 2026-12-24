#!/usr/bin/env bash

# Install Phoniebox and test it — in both non-interactive input modes.
# Used e.g. for tests on Docker.

# Objective:
# Test the common installation path (including autohotspot) with the same
# scenario supplied as:
#   1. an answer file (--config)
#   2. environment variables (--non-interactive)
# Keeping both modes in one script guarantees they stay consistent: the
# scenario is defined once and applied to each input mode below.

set -euo pipefail

SOURCE="${BASH_SOURCE[0]}"
SCRIPT_DIR="$(dirname "$SOURCE")"
LOCAL_INSTALL_SCRIPT_PATH="${INSTALL_SCRIPT_PATH:-${SCRIPT_DIR}/../../installation}"
LOCAL_INSTALL_SCRIPT_PATH="${LOCAL_INSTALL_SCRIPT_PATH%/}"
INSTALL_SCRIPT="${LOCAL_INSTALL_SCRIPT_PATH}/install-jukebox.sh"

# ---------------------------------------------------------------------------
# Common test scenario — the single source of truth for both modes.
# ---------------------------------------------------------------------------

SCENARIO_CONFIG="$(mktemp)"
trap 'rm -f "${SCENARIO_CONFIG}"' EXIT

cat > "${SCENARIO_CONFIG}" <<'EOF'
ENABLE_STATIC_IP=false
ENABLE_AUTOHOTSPOT=true
DISABLE_BLUETOOTH=false
DISABLE_ONBOARD_AUDIO=false
SETUP_SPOTIFY=false
ENABLE_JELLYFIN=false
ENABLE_RFID_READER=false
ENABLE_MCP23017=false
ENABLE_SAMBA=true
ENABLE_WEBAPP=true
ENABLE_WEBAPP_PROD_DOWNLOAD=true
ENABLE_KIOSK_MODE=false
EXISTING_INSTALL_ACTION=remove
EOF

# --- Mode 1: answer file ---------------------------------------------------
echo "--- Running common install scenario (answer file mode) ---"
"${INSTALL_SCRIPT}" --config "${SCENARIO_CONFIG}"

# --- Mode 2: environment variables ----------------------------------------
# Re-runs the same scenario with the options in the environment. The
# installation from the run above is removed first, which exercises the
# EXISTING_INSTALL_ACTION=remove handling.
echo "--- Running common install scenario (environment mode) ---"
export ENABLE_STATIC_IP=false
export ENABLE_AUTOHOTSPOT=true
export DISABLE_BLUETOOTH=false
export DISABLE_ONBOARD_AUDIO=false
export SETUP_SPOTIFY=false
export ENABLE_JELLYFIN=false
export ENABLE_RFID_READER=false
export ENABLE_MCP23017=false
export ENABLE_SAMBA=true
export ENABLE_WEBAPP=true
export ENABLE_WEBAPP_PROD_DOWNLOAD=true
export ENABLE_KIOSK_MODE=false
export EXISTING_INSTALL_ACTION=remove
"${INSTALL_SCRIPT}" --non-interactive
