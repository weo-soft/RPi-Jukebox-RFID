#!/usr/bin/env bash

# Tests for the non-interactive installation support:
# - 01_default_config.sh must not overwrite values set via --config/env.
# - Answer-file settings needed before the source download are pre-read as text.
# - Non-interactive configuration is validated and existing installations are
#   backed up or removed.
# - welcome() and finish() do not prompt in non-interactive mode.
# - The non-interactive RFID reader setup forwards module, dependencies and
#   parameters.
# - customize_options() loads an answer file or uses environment values without
#   starting the interview dialog flow.

set -euo pipefail

SOURCE="${BASH_SOURCE[0]}"
SCRIPT_DIR="$(dirname "$SOURCE")"
REPOSITORY_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

# Stub the console/log helpers used by the installation routines
clear_c() { :; }
print_c() { :; }
log() { :; }
print_lc() { :; }

fail() {
    echo "ERROR: $*" >&2
    exit 1
}

# --- 01_default_config.sh must NOT overwrite pre-set values ---
ENABLE_STATIC_IP="false"
ENABLE_SAMBA="true"
ENABLE_RFID_READER="false"
ENABLE_WEBAPP="false"
DISABLE_BLUETOOTH="false"
SETUP_SPOTIFY="true"
SPOTIFY_REDIRECT_URI="http://example.test/callback"
SPOTIFY_DEVICE_NAME="Kitchen"
ENABLE_JELLYFIN="true"
JELLYFIN_HOST="http://jellyfin.local:8096"
JELLYFIN_FALLBACK_HOST="https://jellyfin.example.org"
JELLYFIN_USERNAME="jelly"
JELLYFIN_PASSWORD="secret-pw"
ENABLE_MCP23017="true"
MCP23017_ADDRESS="0x21"
MCP23017_I2C_BUS="2"
RFID_READER_DEPS="no"
RFID_READER_PARAMS="spi_ce=0;pin_irq=24"
GIT_USE_SSH="true"
EXISTING_INSTALL_ACTION="remove"
source "${REPOSITORY_ROOT}/installation/includes/01_default_config.sh"
[[ "${ENABLE_STATIC_IP}" == "false" ]]
[[ "${ENABLE_SAMBA}" == "true" ]]
[[ "${ENABLE_RFID_READER}" == "false" ]]
[[ "${ENABLE_WEBAPP}" == "false" ]]
[[ "${DISABLE_BLUETOOTH}" == "false" ]]
[[ "${SETUP_SPOTIFY}" == "true" ]]
[[ "${SPOTIFY_REDIRECT_URI}" == "http://example.test/callback" ]]
[[ "${SPOTIFY_DEVICE_NAME}" == "Kitchen" ]]
[[ "${ENABLE_JELLYFIN}" == "true" ]]
[[ "${JELLYFIN_HOST}" == "http://jellyfin.local:8096" ]]
[[ "${JELLYFIN_FALLBACK_HOST}" == "https://jellyfin.example.org" ]]
[[ "${JELLYFIN_USERNAME}" == "jelly" ]]
[[ "${JELLYFIN_PASSWORD}" == "secret-pw" ]]
[[ "${ENABLE_MCP23017}" == "true" ]]
[[ "${MCP23017_ADDRESS}" == "0x21" ]]
[[ "${MCP23017_I2C_BUS}" == "2" ]]
[[ "${RFID_READER_DEPS}" == "no" ]]
[[ "${RFID_READER_PARAMS}" == "spi_ce=0;pin_irq=24" ]]
[[ "${GIT_USE_SSH}" == "true" ]]
[[ "${EXISTING_INSTALL_ACTION}" == "remove" ]]

# Defaults still apply when a variable is unset
unset ENABLE_SAMBA SETUP_SPOTIFY ENABLE_JELLYFIN ENABLE_MCP23017
unset MCP23017_ADDRESS MCP23017_I2C_BUS RFID_READER_DEPS RFID_READER_PARAMS
unset GIT_USE_SSH EXISTING_INSTALL_ACTION
unset JELLYFIN_FALLBACK_HOST
source "${REPOSITORY_ROOT}/installation/includes/01_default_config.sh"
[[ "${ENABLE_SAMBA}" == "false" ]]
[[ "${SETUP_SPOTIFY}" == "false" ]]
[[ "${ENABLE_JELLYFIN}" == "false" ]]
[[ "${JELLYFIN_FALLBACK_HOST}" == "" ]]
[[ "${ENABLE_MCP23017}" == "false" ]]
[[ "${MCP23017_ADDRESS}" == "0x20" ]]
[[ "${MCP23017_I2C_BUS}" == "1" ]]
[[ "${RFID_READER_DEPS}" == "auto" ]]
[[ "${RFID_READER_PARAMS}" == "" ]]
[[ "${GIT_USE_SSH}" == "false" ]]
[[ "${EXISTING_INSTALL_ACTION}" == "backup" ]]

source "${REPOSITORY_ROOT}/installation/includes/06_answer_file.sh"

# --- setup_jellyfin() uses env-supplied values in non-interactive mode ---
SETTINGS_PATH="/tmp"
source "${REPOSITORY_ROOT}/installation/routines/setup_jellyfin.sh"

read() {
    fail "read was called in non-interactive mode"
}
run_with_log_frame() { "$@"; }
print_verify_installation() { :; }
echo() { :; }

NON_INTERACTIVE="true"
JELLYFIN_SETTINGS_FILE="/tmp/phoniebox-test-jellyfin-jukebox.yaml"

WRITE_CALLS=0
_jellyfin_write_config() { WRITE_CALLS=$((WRITE_CALLS + 1)); }

# Missing host: Jellyfin is skipped, nothing is written
ENABLE_JELLYFIN="true"
JELLYFIN_HOST=""
JELLYFIN_USERNAME="jelly"
JELLYFIN_PASSWORD="secret-pw"
_jellyfin_set_user_config
[[ "${ENABLE_JELLYFIN}" == "false" ]] || fail "missing Jellyfin host was accepted"
[[ "${WRITE_CALLS}" == "0" ]]          || fail "Jellyfin config was written without a host"

# Host + username + password: config is written
ENABLE_JELLYFIN="true"
JELLYFIN_HOST="http://jellyfin.local:8096"
JELLYFIN_USERNAME="jelly"
JELLYFIN_PASSWORD="secret-pw"
_jellyfin_set_user_config
[[ "${ENABLE_JELLYFIN}" == "true" ]] || fail "Jellyfin user login setup failed"
[[ "${WRITE_CALLS}" == "1" ]]        || fail "Jellyfin config was not written once"

# Username without password: Jellyfin is skipped
ENABLE_JELLYFIN="true"
JELLYFIN_USERNAME="jelly"
JELLYFIN_PASSWORD=""
_jellyfin_set_user_config
[[ "${ENABLE_JELLYFIN}" == "false" ]] || fail "Jellyfin user without password was accepted"
[[ "${WRITE_CALLS}" == "1" ]]         || fail "Jellyfin config was written without a password"

unset -f read run_with_log_frame print_verify_installation echo
unset -f _jellyfin_write_config

# --- Answer-file settings, existing installations, and fail-fast checks ---
# These functions are defined in install-jukebox.sh, which runs the actual
# installation when sourced directly. Extract only the function bodies.
source <(
    sed -n \
        -e '/^_preload_answer_settings()/,/^}/p' \
        -e '/^_validate_noninteractive_config()/,/^}/p' \
        -e '/^_check_existing_installation()/,/^}/p' \
        "${REPOSITORY_ROOT}/installation/install-jukebox.sh"
)
declare -F _preload_answer_settings >/dev/null || fail "could not extract _preload_answer_settings"
declare -F _validate_noninteractive_config >/dev/null || fail "could not extract _validate_noninteractive_config"
declare -F _check_existing_installation >/dev/null || fail "could not extract _check_existing_installation"

TEST_ROOT=$(mktemp -d)
trap 'rm -rf "${TEST_ROOT}"' EXIT

GIT_REPO_NAME="RPi-Jukebox-RFID"
GIT_USER="MiczFlor"
GIT_BRANCH="future3/main"
GIT_USE_SSH="false"
EXISTING_INSTALL_ACTION="backup"

# Repository and existing-installation settings are read as plain text.
ANSWER_FILE="${TEST_ROOT}/install_config.env"
cat > "${ANSWER_FILE}" <<'EOF'
GIT_USER="fork-user"
GIT_BRANCH="feature/test"
GIT_USE_SSH=true
ENABLE_SAMBA=true
RFID_READER_PARAMS="spi_ce=0;pin_irq=24"
EXISTING_INSTALL_ACTION=remove
EOF

_preload_answer_settings
[[ "${GIT_USER}" == "fork-user" ]]           || fail "GIT_USER was not loaded from the answer file"
[[ "${GIT_BRANCH}" == "feature/test" ]]      || fail "GIT_BRANCH was not loaded from the answer file"
[[ "${GIT_USE_SSH}" == "true" ]]             || fail "GIT_USE_SSH was not loaded from the answer file"
[[ "${EXISTING_INSTALL_ACTION}" == "remove" ]] || fail "EXISTING_INSTALL_ACTION was not loaded"

# The answer file loader reads the full set of supported keys without executing them.
RFID_READER_DEPS="auto"
load_answer_file "${ANSWER_FILE}"
[[ "${ENABLE_SAMBA}" == "true" ]]                    || fail "ENABLE_SAMBA was not loaded"
[[ "${RFID_READER_PARAMS}" == "spi_ce=0;pin_irq=24" ]] || fail "RFID_READER_PARAMS was not loaded"
ANSWER_FILE=""

# Existing installation handling in non-interactive mode
INSTALLATION_PATH="${TEST_ROOT}/existing"
NON_INTERACTIVE=true

mkdir -p "${INSTALLATION_PATH}"
EXISTING_INSTALL_ACTION=remove
_check_existing_installation
[[ ! -e "${INSTALLATION_PATH}" ]] || fail "EXISTING_INSTALL_ACTION=remove did not delete the installation"

mkdir -p "${INSTALLATION_PATH}"
EXISTING_INSTALL_ACTION=backup
_check_existing_installation
[[ ! -e "${INSTALLATION_PATH}" ]] || fail "EXISTING_INSTALL_ACTION=backup did not move the installation"
[[ "$(find "${TEST_ROOT}" -maxdepth 1 -name 'existing.bak-*' | wc -l)" -eq 1 ]] \
    || fail "EXISTING_INSTALL_ACTION=backup did not create a backup directory"

mkdir -p "${INSTALLATION_PATH}"
EXISTING_INSTALL_ACTION=bogus
if ( _check_existing_installation ) >/dev/null 2>&1; then
    fail "an unknown EXISTING_INSTALL_ACTION was accepted"
fi

# The interactive flow keeps the hard abort
if ( NON_INTERACTIVE=false; _check_existing_installation ) >/dev/null 2>&1; then
    fail "an interactive rerun over an existing installation was accepted"
fi

# --- _validate_noninteractive_config() fails fast on a broken environment ---
# ENABLE_RFID_READER is not set: the default (true) applies, so a missing
# RFID_READER_MODULE must abort before anything is installed.
NON_INTERACTIVE=true
ANSWER_FILE=""
unset ENABLE_RFID_READER RFID_READER_MODULE
if ( _validate_noninteractive_config ) >/dev/null 2>&1; then
    fail "a non-interactive config without RFID_READER_MODULE was accepted"
fi

# Explicitly enabled reader without a module aborts as well
ENABLE_RFID_READER=true
if ( _validate_noninteractive_config ) >/dev/null 2>&1; then
    fail "ENABLE_RFID_READER=true without RFID_READER_MODULE was accepted"
fi

# A disabled reader or a configured module pass the validation
ENABLE_RFID_READER=false
_validate_noninteractive_config

ENABLE_RFID_READER=true
RFID_READER_MODULE="pn532_i2c_py532"
_validate_noninteractive_config

# RFID_READER_DEPS accepts only 'auto'/'no' in non-interactive mode;
# 'query' would prompt and must be rejected
RFID_READER_DEPS="no"
_validate_noninteractive_config
RFID_READER_DEPS="query"
if ( _validate_noninteractive_config ) >/dev/null 2>&1; then
    fail "RFID_READER_DEPS=query was accepted in non-interactive mode"
fi
unset RFID_READER_DEPS
_validate_noninteractive_config

# Answer files are validated by the answer file loader after the download
ANSWER_FILE="${TEST_ROOT}/some-answers.conf"
ENABLE_RFID_READER=true
unset RFID_READER_MODULE
_validate_noninteractive_config
ANSWER_FILE=""

# Interactive mode is not affected by the non-interactive validation
unset ENABLE_RFID_READER RFID_READER_MODULE
NON_INTERACTIVE=false
_validate_noninteractive_config

# --- welcome() and finish() must not prompt in non-interactive mode ---
source "${REPOSITORY_ROOT}/installation/includes/03_welcome.sh"
source "${REPOSITORY_ROOT}/installation/includes/05_finish.sh"

CAPTURED=()
print_c() { CAPTURED+=("$1"); }
print_lc() { CAPTURED+=("$1"); }

read() {
    fail "read was called in non-interactive mode"
}
sudo() {
    fail "sudo was called in non-interactive mode"
}

NON_INTERACTIVE=true
ANSWER_FILE=""
INSTALLATION_LOGFILE="${TEST_ROOT}/install.log"
FIN_MESSAGE=""
CURRENT_IP_ADDRESS="127.0.0.1"
ENABLE_AUTOHOTSPOT="false"

welcome
[[ "${CAPTURED[${#CAPTURED[@]}-1]}" == *"Installing in non-interactive mode"* ]] \
    || fail "welcome did not continue in non-interactive mode"

FINISH_OUTPUT=$( (
    print_c() { printf '%s\n' "$1"; }
    print_lc() { printf '%s\n' "$1"; }
    log() { :; }
    finish
) )
[[ "${FINISH_OUTPUT}" == *"Reboot to start the Phoniebox: sudo reboot"* ]] \
    || fail "finish did not report the skipped reboot"

unset -f read sudo print_c print_lc
print_c() { :; }
print_lc() { :; }

# --- customize_options() skips the interview in non-interactive mode ---
source "${REPOSITORY_ROOT}/installation/includes/01_default_config.sh"
source "${REPOSITORY_ROOT}/installation/routines/customize_options.sh"

EXISTING_INSTALL_ACTION="backup"
RFID_READER_DEPS="auto"
_detect_network() { :; }
_interview_run() { fail "the interview was started in non-interactive mode"; }
_configure_webapp_bundle_download() { :; }
print_lc() { :; }
log() { :; }
exit_on_error() { echo "$*" >&2; exit 1; }
hostname() { echo test-box; }
get_architecture() { echo arm64; }
is_debian_version_at_least() { echo true; }

NON_INTERACTIVE=true
ANSWER_FILE=""
ENABLE_WEBAPP="false"
ENABLE_KIOSK_MODE="true"
ENABLE_RFID_READER="false"
ENABLE_AUTOHOTSPOT="true"
ENABLE_STATIC_IP="true"
_run_customize_options
[[ "${ENABLE_KIOSK_MODE}" == "false" ]] || fail "kiosk mode was not disabled without the WebApp"
[[ "${ENABLE_STATIC_IP}" == "false" ]]  || fail "static IP was not disabled with autohotspot"

# An answer file is loaded instead of the interview dialog flow
ANSWER_FILE="${TEST_ROOT}/answers.conf"
cat > "${ANSWER_FILE}" <<'EOF'
ENABLE_RFID_READER=false
ENABLE_WEBAPP=false
ENABLE_KIOSK_MODE=false
ENABLE_SAMBA=true
ENABLE_AUTOHOTSPOT=false
ENABLE_STATIC_IP=false
ENABLE_JELLYFIN=false
JELLYFIN_FALLBACK_HOST=https://jellyfin.example.org
ENABLE_MCP23017=true
MCP23017_ADDRESS=0x21
MCP23017_I2C_BUS=2
EOF
_run_customize_options
[[ "${ENABLE_MCP23017}" == "true" ]] || fail "MCP23017 option was not loaded from the answer file"
[[ "${MCP23017_ADDRESS}" == "0x21" ]] || fail "MCP23017 address was not loaded from the answer file"
[[ "${MCP23017_I2C_BUS}" == "2" ]] || fail "MCP23017 bus was not loaded from the answer file"
[[ "${JELLYFIN_FALLBACK_HOST}" == "https://jellyfin.example.org" ]] \
    || fail "Jellyfin fallback host was not loaded from the answer file"
ANSWER_FILE=""

# --- _run_setup_rfid_reader() forwards the module in non-interactive mode ---
source "${REPOSITORY_ROOT}/installation/routines/setup_rfid_reader.sh"

INSTALLATION_PATH="${TEST_ROOT}"
RFID_SCRIPT="${INSTALLATION_PATH}/installation/components/setup_rfid_reader.sh"
mkdir -p "$(dirname "${RFID_SCRIPT}")"
echo '#!/usr/bin/env bash' > "${RFID_SCRIPT}"

RUN_ARGS=()
run_and_print_lc() { RUN_ARGS+=("$*"); }
sudo() { :; }
exit_on_error() { echo "$*" >&2; exit 1; }

NON_INTERACTIVE=true
RFID_READER_MODULE="pn532_i2c_py532"
RFID_READER_DEPS="auto"
unset RFID_READER_PARAMS
_run_setup_rfid_reader
[[ "${RUN_ARGS[${#RUN_ARGS[@]}-1]}" == "${RFID_SCRIPT} --reader pn532_i2c_py532 --deps auto --force" ]] \
    || fail "RFID reader module was not forwarded in non-interactive mode"

# RFID_READER_PARAMS are forwarded to the reader configuration tool
RFID_READER_MODULE="rc522_spi"
RFID_READER_PARAMS="spi_ce=0;pin_irq=24"
RUN_ARGS=()
_run_setup_rfid_reader
[[ "${RUN_ARGS[${#RUN_ARGS[@]}-1]}" == "${RFID_SCRIPT} --reader rc522_spi --deps auto --force --params spi_ce=0;pin_irq=24" ]] \
    || fail "RFID_READER_PARAMS were not forwarded in non-interactive mode"
unset RFID_READER_PARAMS

# RFID_READER_DEPS controls the dependency handling ('no' skips deps)
RFID_READER_MODULE="pn532_i2c_py532"
RFID_READER_DEPS="no"
RUN_ARGS=()
_run_setup_rfid_reader
[[ "${RUN_ARGS[${#RUN_ARGS[@]}-1]}" == "${RFID_SCRIPT} --reader pn532_i2c_py532 --deps no --force" ]] \
    || fail "RFID_READER_DEPS=no was not forwarded in non-interactive mode"
RFID_READER_DEPS="auto"

# An empty module aborts
RFID_READER_MODULE=""
if ( _run_setup_rfid_reader ) >/dev/null 2>&1; then
    fail "an empty RFID_READER_MODULE was accepted"
fi

# Interactive mode passes the selected module and dependency handling
NON_INTERACTIVE=false
RFID_READER_MODULE="generic_usb"
RUN_ARGS=()
print_c() { :; }
_run_setup_rfid_reader
[[ "${RUN_ARGS[${#RUN_ARGS[@]}-1]}" == "${RFID_SCRIPT} --deps auto --reader generic_usb" ]] \
    || fail "interactive mode received unexpected reader arguments"

# A non-zero exit of the reader tool aborts the installation
NON_INTERACTIVE=true
RFID_READER_MODULE="generic_usb"
run_and_print_lc() { RUN_ARGS+=("$*"); return 42; }
if ( _run_setup_rfid_reader ) >/dev/null 2>&1; then
    fail "a failing RFID reader configuration was accepted"
fi
run_and_print_lc() { RUN_ARGS+=("$*"); }

unset -f sudo run_and_print_lc exit_on_error

# --- install() uses customize_options() and the feature setup routines ---
source "${REPOSITORY_ROOT}/installation/routines/install.sh"

CALLED=()
customize_options() { CALLED+=("customize_options"); }
show_slow_hardware_message() { :; }
prepare_dependencies() { :; }
set_raspi_config() { :; }
init_git_repo_from_tardir() { :; }
setup_jukebox_core() { :; }
setup_mcp23017() { CALLED+=("setup_mcp23017"); }
setup_mpd() { :; }
setup_usb_storage() { CALLED+=("setup_usb_storage"); }
setup_spotify() { :; }
setup_samba() { :; }
setup_jellyfin() { CALLED+=("setup_jellyfin"); }
setup_jukebox_webapp() { :; }
setup_kiosk_mode() { :; }
setup_display() { CALLED+=("setup_display"); }
setup_rfid_reader() { :; }
optimize_boot_time() { :; }
setup_autohotspot() { :; }
setup_postinstall() { :; }
cleanup() { :; }
run_and_print_lc() { :; }
clear_c() { :; }
show_install_start_message() { :; }

NON_INTERACTIVE=true
HIFIBERRY_BOARD=""
install
[[ " ${CALLED[*]} " == *" customize_options "* ]] || fail "customize_options was not called in non-interactive mode"
[[ " ${CALLED[*]} " == *" setup_mcp23017 "* ]] || fail "MCP23017 setup was not called"
[[ " ${CALLED[*]} " == *" setup_jellyfin "* ]] || fail "Jellyfin setup was not called"
[[ " ${CALLED[*]} " == *" setup_usb_storage "* ]] || fail "USB storage setup was not called"
[[ " ${CALLED[*]} " == *" setup_display "* ]] || fail "display setup was not called"

CALLED=()
NON_INTERACTIVE=false
install
[[ " ${CALLED[*]} " == *" customize_options "* ]] || fail "customize_options was not called in interactive mode"

echo "Non-interactive config tests passed"
