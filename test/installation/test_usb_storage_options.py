"""Tests for the USB storage installer option and media detection."""

import subprocess
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SETUP_ROUTINE = REPOSITORY_ROOT / 'installation' / 'routines' / 'setup_usb_storage.sh'
DIALOGS = REPOSITORY_ROOT / 'installation' / 'includes' / '07_dialogs.sh'


def run_shell(script, *arguments, env=None):
    result = subprocess.run(
        ['bash', '-c', script, 'test-usb-storage', *arguments],
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        env=env,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_default_is_enabled_and_preset_value_wins(tmp_path):
    run_shell("""
        set -e
        source installation/includes/01_default_config.sh
        [ "$ENABLE_USB_STORAGE" = true ]
        ENABLE_USB_STORAGE=false
        source installation/includes/01_default_config.sh
        [ "$ENABLE_USB_STORAGE" = false ]
        echo ok
    """)


def test_answer_file_accepts_the_boolean(tmp_path):
    answer_file = tmp_path / 'answers.conf'
    answer_file.write_text('ENABLE_USB_STORAGE=false\n', encoding='utf-8')
    output = run_shell("""
        set -e
        source installation/includes/01_default_config.sh
        source installation/includes/06_answer_file.sh
        exit_on_error() { echo "$*" >&2; exit 1; }
        load_answer_file "$1"
        [ "$ENABLE_USB_STORAGE" = false ]
        echo ok
    """, str(answer_file))
    assert 'ok' in output


def test_extras_checklist_exposes_usb_storage(run_installer, dialogs):
    dialogs.script((0, 'usb'))
    result = run_installer(
        '_step_extras\nprintf "USB=%s\\n" "$ENABLE_USB_STORAGE"',
        env=dialogs.env(),
        path_prefix=dialogs.bin,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'USB=true' in result.stdout
    checklist = dialogs.calls()[0]
    assert '--checklist' in checklist
    assert any('USB storage - mount USB drives automatically' in arg
               for arg in checklist)
    assert 'usb' in checklist
    assert 'ON' in checklist


def test_ownership_prompt_is_skipped_in_non_interactive_modes():
    output = run_shell(f"""
        set -e
        source "{SETUP_ROUTINE}"
        log() {{ :; }}
        print_c() {{ :; }}
        _usb_storage_ext4_media() {{
            printf 'UUID-1|MEDIA|/dev/sdb1\\n'
        }}
        ui_yesno_default_no() {{ echo "PROMPT" >&2; return 0; }}
        ENABLE_USB_STORAGE=true
        CURRENT_USER=pi
        NON_INTERACTIVE=true
        ANSWER_FILE=""
        CI_RUNNING=false
        _usb_storage_offer_ext4_ownership
        [ "${{#USB_STORAGE_ADOPT_UUIDS[@]}}" -eq 0 ]
        echo ok
    """)
    assert 'ok' in output
    assert 'PROMPT' not in output


def test_ownership_prompt_accepts_and_declines_per_medium():
    output = run_shell(f"""
        set -e
        source "{SETUP_ROUTINE}"
        log() {{ :; }}
        print_c() {{ :; }}
        _usb_storage_ext4_media() {{
            printf 'UUID-1|FIRST|/dev/sdb1\\n'
            printf 'UUID-2|SECOND|/dev/sdc1\\n'
        }}
        prompt_count=0
        ui_yesno_default_no() {{
            prompt_count=$((prompt_count + 1))
            [[ "$prompt_count" -eq 1 ]]
        }}
        ENABLE_USB_STORAGE=true
        CURRENT_USER=pi
        NON_INTERACTIVE=false
        ANSWER_FILE=""
        CI_RUNNING=false
        _usb_storage_offer_ext4_ownership
        echo "COUNT=${{#USB_STORAGE_ADOPT_UUIDS[@]}}"
        echo "FIRST=${{USB_STORAGE_ADOPT_UUIDS[0]}}"
        [ "${{USB_STORAGE_ADOPT_UUIDS[0]}}" = UUID-1 ]
        [ "${{#USB_STORAGE_ADOPT_UUIDS[@]}}" -eq 1 ]
        echo ok
    """)
    assert 'COUNT=1' in output
    assert 'FIRST=UUID-1' in output
    assert 'ok' in output


def test_ext4_media_filter_excludes_system_and_non_usb():
    output = run_shell(f"""
        set -e
        source "{SETUP_ROUTINE}"
        _usb_storage_system_sources() {{
            printf '%s\\n' /dev/mmcblk0p2 /dev/mmcblk0p1
        }}
        _usb_storage_lsblk() {{
            cat <<'EOF'
NAME="sda" PATH="/dev/sda" TYPE="disk" TRAN="usb" RM="0"
NAME="sda1" PATH="/dev/sda1" TYPE="part" FSTYPE="exfat" UUID="A1" RM="1" PKNAME="sda"
NAME="sdb" PATH="/dev/sdb" TYPE="disk" TRAN="usb" RM="1"
NAME="sdb1" PATH="/dev/sdb1" TYPE="part" FSTYPE="ext4" LABEL="Stick" UUID="EXT4-ONE" RM="1" PKNAME="sdb"
NAME="mmcblk0" PATH="/dev/mmcblk0" TYPE="disk" TRAN="mmc" RM="0"
NAME="mmcblk0p1" PATH="/dev/mmcblk0p1" TYPE="part" FSTYPE="vfat" UUID="A1" PKNAME="mmcblk0"
NAME="mmcblk0p2" PATH="/dev/mmcblk0p2" TYPE="part" FSTYPE="ext4" UUID="ROOT-ONE" PKNAME="mmcblk0"
NAME="mmcblk0p3" PATH="/dev/mmcblk0p3" TYPE="part" FSTYPE="ext4" UUID="ROOT-TWO" PKNAME="mmcblk0"
NAME="loop0" PATH="/dev/loop0" TYPE="disk" TRAN="" RM="0"
NAME="loop0p1" PATH="/dev/loop0p1" TYPE="part" FSTYPE="ext4" UUID="LOOP-ONE" PKNAME="loop0"
EOF
        }}
        _usb_storage_ext4_media
    """)
    assert 'EXT4-ONE|Stick|/dev/sdb1' in output
    assert 'ROOT-ONE' not in output
    assert 'ROOT-TWO' not in output
    assert 'LOOP-ONE' not in output
    assert 'A1B2-C3D4' not in output


def test_usb_media_detection_accepts_partition_removable_flag():
    output = run_shell(f"""
        set -e
        source "{SETUP_ROUTINE}"
        _usb_storage_system_sources() {{ :; }}
        _usb_storage_lsblk() {{
            cat <<'EOF'
NAME="sdx" PATH="/dev/sdx" TYPE="disk" TRAN="" RM="0"
NAME="sdx1" PATH="/dev/sdx1" TYPE="part" FSTYPE="ext4" LABEL="Stick" UUID="REMOVABLE-ONE" RM="1" PKNAME="sdx"
EOF
        }}
        _usb_storage_ext4_media
    """)
    assert 'REMOVABLE-ONE|Stick|/dev/sdx1' in output


def test_music_directory_is_read_from_mpd_conf(tmp_path):
    conf = tmp_path / 'mpd.conf'
    conf.write_text(
        'playlist_directory "/tmp/playlists"\n'
        'music_directory "/home/pi/RPi-Jukebox-RFID/shared/audiofolders"\n',
        encoding='utf-8',
    )
    output = run_shell(f"""
        set -e
        source "{SETUP_ROUTINE}"
        MPD_CONF_PATH="$1"
        _usb_storage_music_directory
    """, str(conf))
    assert output.strip() == '/home/pi/RPi-Jukebox-RFID/shared/audiofolders'


def test_music_directory_missing_is_an_error(tmp_path):
    result = subprocess.run(
        ['bash', '-c', f"""
            source "{SETUP_ROUTINE}"
            MPD_CONF_PATH="$1"
            if _usb_storage_music_directory; then exit 9; else exit 0; fi
        """, 'test-usb-storage', str(tmp_path / 'missing.conf')],
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_yes_no_default_no_dialog_uses_defaultno():
    output = run_shell(f"""
        set -e
        source "{DIALOGS}"
        UI_MAX_HEIGHT=20
        UI_WIDTH=70
        _ui() {{ printf '%s\\n' "$*"; }}
        ui_yesno_default_no "Question"
    """)
    assert '--defaultno' in output
    assert '--yesno' in output
