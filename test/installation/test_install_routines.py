import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).parents[2]
ROUTINES = ROOT / 'installation' / 'routines'

HARNESS = r'''
source "$1"
log() { :; }
print_c() { printf '%s\n' "$1"; }
print_lc() { printf '%s\n' "$1"; }
exit_on_error() { printf 'ERROR: %s\n' "$1"; exit 1; }
run_with_log_frame() { "$1"; }
run_and_print_lc() { printf 'RUN'; printf ' %s' "$@"; printf '\n'; }
# Root rights are not needed for the test files
sudo() { if [[ "$1" == "chmod" ]]; then return 0; fi; "$@"; }
get_boot_config_path() { printf '%s\n' "$BOOT_CONFIG"; }
'''


def run(routine, code, tmp_path, env=None):
    return subprocess.run(
        ['bash', '-c', HARNESS + code, 'test-routine', str(ROUTINES / routine)],
        capture_output=True,
        env={**os.environ, 'BOOT_CONFIG': str(tmp_path / 'config.txt'), **(env or {})},
        text=True,
        check=False,
    )


def test_hifiberry_overlay_replaces_an_earlier_board(tmp_path):
    config = tmp_path / 'config.txt'
    config.write_text('dtparam=audio=off\ndtoverlay=hifiberry-dac\n')

    result = run('set_raspi_config.sh', '_set_hifiberry_overlay hifiberry-dacplus', tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert config.read_text() == 'dtparam=audio=off\ndtoverlay=hifiberry-dacplus\n'
    backups = list(tmp_path.glob('config.txt.backup.hifiberry_*'))
    assert len(backups) == 1
    assert 'dtoverlay=hifiberry-dac\n' in backups[0].read_text()


def test_hifiberry_overlay_is_added_once(tmp_path):
    config = tmp_path / 'config.txt'
    config.write_text('dtparam=audio=on\n')

    code = '_set_hifiberry_overlay hifiberry-amp3\n_set_hifiberry_overlay hifiberry-amp3'
    result = run('set_raspi_config.sh', code, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert config.read_text() == 'dtparam=audio=on\ndtoverlay=hifiberry-amp3\n'
    assert not list(tmp_path.glob('config.txt.backup.*'))


def test_rfid_reader_setup_uses_the_chosen_reader(tmp_path):
    code = '''
INSTALLATION_PATH=/home/pi/RPi-Jukebox-RFID
ENABLE_RFID_READER=true
RFID_READER_MODULE=rc522_spi
ANSWER_FILE=""
setup_rfid_reader
'''
    result = run('setup_rfid_reader.sh', code, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert ('RUN /home/pi/RPi-Jukebox-RFID/installation/components/setup_rfid_reader.sh '
            '--deps auto --reader rc522_spi') in result.stdout


def test_rfid_reader_setup_is_postponed_for_answer_file_installs(tmp_path):
    code = '''
INSTALLATION_PATH=/home/pi/RPi-Jukebox-RFID
ENABLE_RFID_READER=true
RFID_READER_MODULE=""
ANSWER_FILE=/home/pi/phoniebox.conf
FIN_MESSAGE=""
setup_rfid_reader
printf '%b\n' "$FIN_MESSAGE"
'''
    result = run('setup_rfid_reader.sh', code, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert 'RUN' not in result.stdout
    assert 'systemctl --user stop jukebox-daemon' in result.stdout
    assert '/home/pi/RPi-Jukebox-RFID/installation/components/setup_rfid_reader.sh' in result.stdout


def test_rfid_reader_setup_uses_the_module_and_parameters_from_the_answer_file(tmp_path):
    code = '''
INSTALLATION_PATH=/home/pi/RPi-Jukebox-RFID
ENABLE_RFID_READER=true
RFID_READER_MODULE=generic_nfcpy
RFID_READER_DEPS=no
RFID_READER_PARAMS="device_path=usb:072f:2200"
NON_INTERACTIVE=true
ANSWER_FILE=/home/pi/phoniebox.conf
setup_rfid_reader
'''
    result = run('setup_rfid_reader.sh', code, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert ('RUN /home/pi/RPi-Jukebox-RFID/installation/components/setup_rfid_reader.sh '
            '--reader generic_nfcpy --deps no --force --params device_path=usb:072f:2200') in result.stdout


def test_core_setup_creates_shared_cache_and_secret_directories(tmp_path):
    shared = tmp_path / 'shared'
    user = subprocess.run(
        ['id', '-un'], capture_output=True, text=True, check=True).stdout.strip()
    group = subprocess.run(
        ['id', '-gn'], capture_output=True, text=True, check=True).stdout.strip()
    code = """
SHARED_PATH="${SHARED_PATH}"
CURRENT_USER="${CURRENT_USER_TEST}"
CURRENT_USER_GROUP="${CURRENT_USER_GROUP_TEST}"
_jukebox_core_prepare_directories
"""
    result = run(
        'setup_jukebox_core.sh', code, tmp_path,
        env={
            'SHARED_PATH': str(shared),
            'CURRENT_USER_TEST': user,
            'CURRENT_USER_GROUP_TEST': group,
        })

    assert result.returncode == 0, result.stdout + result.stderr
    for relative, mode in (
        ('cache', 0o755),
        ('cache/covers', 0o755),
        ('cache/jellyfin', 0o755),
        ('secrets', 0o700),
    ):
        path = shared / relative
        assert path.is_dir(), relative
        assert path.stat().st_mode & 0o777 == mode, relative


def test_core_setup_runs_the_configuration_migration_helper(tmp_path):
    venv = tmp_path / 'venv'
    stub = venv / 'bin' / 'python3'
    stub.parent.mkdir(parents=True)
    args_file = tmp_path / 'python-args.txt'
    stub.write_text(
        '#!/usr/bin/env bash\nprintf \'%s\\n\' "$@" > "$PYTHON_ARGS_FILE"\n')
    stub.chmod(0o755)
    settings_path = tmp_path / 'settings'
    code = """
VIRTUAL_ENV="${STUB_VENV}"
INSTALLATION_PATH="${REPOSITORY_ROOT_FOR_TEST}"
SETTINGS_PATH="${SETTINGS_PATH_FOR_TEST}"
_jukebox_core_migrate_settings
"""
    result = run(
        'setup_jukebox_core.sh', code, tmp_path,
        env={
            'STUB_VENV': str(venv),
            'REPOSITORY_ROOT_FOR_TEST': str(ROOT),
            'SETTINGS_PATH_FOR_TEST': str(settings_path),
            'PYTHON_ARGS_FILE': str(args_file),
        })

    assert result.returncode == 0, result.stdout + result.stderr
    assert 'Remove obsolete cover-cache settings and files' in result.stdout
    arguments = args_file.read_text().splitlines()
    assert arguments[0].endswith('installation/helpers/jukebox_config.py')
    assert arguments[1:] == ['--config', str(settings_path / 'jukebox.yaml')]


def test_jellyfin_setup_creates_offline_directories(tmp_path):
    shared = tmp_path / 'shared'
    code = """
SHARED_PATH="${SHARED_PATH}"
_jellyfin_prepare_directories
"""
    result = run(
        'setup_jellyfin.sh', code, tmp_path,
        env={'SHARED_PATH': str(shared)})

    assert result.returncode == 0, result.stdout + result.stderr
    for relative in (
            'media',
            'media/jellyfin',
            'media/jellyfin/files',
            'media/jellyfin/partial'):
        path = shared / relative
        assert path.is_dir(), relative
        assert path.stat().st_mode & 0o777 == 0o700, relative
