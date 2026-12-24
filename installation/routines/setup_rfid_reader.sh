#!/usr/bin/env bash

_rfid_reader_command() {
    local command="${INSTALLATION_PATH}/installation/components/setup_rfid_reader.sh"
    if [[ -n "${RFID_READER_MODULE}" ]]; then
        command="${command} --reader ${RFID_READER_MODULE}"
    fi
    echo "$command"
}

_run_setup_rfid_reader() {
    local script="${INSTALLATION_PATH}"/installation/components/setup_rfid_reader.sh
    local args=()

    if [[ "${NON_INTERACTIVE:-}" == "true" ]]; then
        # Forward the selected reader module so the configuration tool does not
        # present the reader menu. Readers that need device or pin selection
        # take the values from RFID_READER_PARAMS or from their automatic
        # defaults and abort with a clear error when no safe default exists.
        if [[ -z "${RFID_READER_MODULE}" ]]; then
            exit_on_error "RFID reader is enabled but no reader module was selected."
        fi
        args+=(--reader "${RFID_READER_MODULE}" --deps "${RFID_READER_DEPS:-auto}" --force)
        if [[ -n "${RFID_READER_PARAMS:-}" ]]; then
            args+=(--params "${RFID_READER_PARAMS}")
        fi
    else
        args+=(--deps "${RFID_READER_DEPS:-auto}")
        if [[ -n "${RFID_READER_MODULE}" ]]; then
            args+=(--reader "${RFID_READER_MODULE}")
        fi
    fi

    sudo chmod +x "$script"
    if [[ "${NON_INTERACTIVE:-}" != "true" ]]; then
        print_c "
The RFID reader needs a few details. Enter keeps the default values,
which match the wiring in the Phoniebox documentation.
"
    fi
    # run_and_print_lc propagates the tool's exit code (see install-jukebox.sh).
    # A failing reader configuration must abort the installation instead of
    # silently continuing with an unconfigured reader (broken daemon startup).
    run_and_print_lc "$script" "${args[@]}" \
        || exit_on_error "RFID reader configuration failed. See the install log for details."
}

_rfid_reader_finish_message() {
    local message
    message="To set up the RFID reader, run these commands after the reboot:
systemctl --user stop jukebox-daemon
$(_rfid_reader_command)
systemctl --user start jukebox-daemon"
    FIN_MESSAGE="${FIN_MESSAGE:+$FIN_MESSAGE\n}${message}"
}

setup_rfid_reader() {
    if [ "$ENABLE_RFID_READER" != true ] ; then
        return
    fi
    # An answer file without a reader module leaves the reader setup for later
    if [[ -n "${ANSWER_FILE}" && -z "${RFID_READER_MODULE}" ]]; then
        _rfid_reader_finish_message
        return
    fi
    run_with_log_frame _run_setup_rfid_reader "Install RFID Reader"
}
