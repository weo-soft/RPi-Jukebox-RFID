"""Tests for the MCP23017 installer option."""

import subprocess
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def run_shell(script, *arguments):
    result = subprocess.run(
        ['bash', '-c', script, 'test-mcp23017-option', *arguments],
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_defaults():
    run_shell("""
        set -e
        source installation/includes/01_default_config.sh
        [ "$ENABLE_MCP23017" = false ]
        [ "$MCP23017_ADDRESS" = "0x20" ]
        [ "$MCP23017_I2C_BUS" = "1" ]
        echo ok
    """)


def test_answer_file_reads_address_and_bus(tmp_path):
    answer_file = tmp_path / 'answers.conf'
    answer_file.write_text(
        'ENABLE_MCP23017=true\n'
        'MCP23017_ADDRESS=0x21\n'
        'MCP23017_I2C_BUS=2\n',
        encoding='utf-8',
    )
    script = """
        set -e
        source installation/includes/01_default_config.sh
        source installation/includes/06_answer_file.sh
        exit_on_error() { echo "$*" >&2; exit 1; }
        load_answer_file "$1"
        [ "$ENABLE_MCP23017" = true ]
        [ "$MCP23017_ADDRESS" = "0x21" ]
        [ "$MCP23017_I2C_BUS" = "2" ]
        echo ok
    """
    assert 'ok' in run_shell(script, str(answer_file))


def test_invalid_address_and_bus_are_rejected(tmp_path):
    for content in (
        'ENABLE_MCP23017=true\nMCP23017_ADDRESS=0x30\n',
        'ENABLE_MCP23017=true\nMCP23017_I2C_BUS=9\n',
    ):
        answer_file = tmp_path / 'answers.conf'
        answer_file.write_text(content, encoding='utf-8')
        script = """
            source installation/includes/01_default_config.sh
            source installation/includes/06_answer_file.sh
            exit_on_error() { echo "ERROR: $*"; exit 1; }
            load_answer_file "$1"
        """
        result = subprocess.run(
            ['bash', '-c', script, 'test-mcp23017-option', str(answer_file)],
            cwd=REPOSITORY_ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1, result.stdout + result.stderr
