"""Unit tests for load_settings precedence, validation, and rcon.pw fallback."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from server.core.config import BuildMode, RconSettings, Transport, load_settings


def test_load_settings_precedence_defaults_toml_env(tmp_path: Path) -> None:
    cfg_file = tmp_path / "custom.toml"
    cfg_file.write_text(
        "\n".join(
            [
                'build_mode = "character"',
                "nest_clear = 64",
                "[rcon]",
                'host = "10.0.0.5"',
                "port = 27099",
                'transport = "silent-command"',
            ]
        ),
        encoding="utf-8",
    )

    # Defaults < TOML (loaded via FAI_CONFIG)
    from_toml = load_settings(env={"FAI_CONFIG": str(cfg_file)})
    assert from_toml.build_mode == BuildMode.CHARACTER
    assert from_toml.nest_clear == 64
    assert from_toml.rcon.host == "10.0.0.5"
    assert from_toml.rcon.port == 27099
    assert from_toml.rcon.transport == Transport.SILENT_COMMAND
    # Unset values still come from defaults
    assert from_toml.rail_escalation_dist == 500

    # TOML < FAI_* env vars
    from_env = load_settings(
        env={
            "FAI_CONFIG": str(cfg_file),
            "FAI_RCON_HOST": "192.168.1.42",
            "FAI_RCON_PORT": "28000",
            "FAI_BUILD_MODE": "instant",
            "FAI_NEST_CLEAR": "0",
        }
    )
    assert from_env.rcon.host == "192.168.1.42"
    assert from_env.rcon.port == 28000
    assert from_env.build_mode == BuildMode.INSTANT
    assert from_env.nest_clear == 0
    # TOML value preserved when env var not set
    assert from_env.rcon.transport == Transport.SILENT_COMMAND


def test_rcon_settings_chunk_bytes_validation() -> None:
    # Exactly max_command_bytes - 512 is allowed
    valid = RconSettings(max_command_bytes=2048, chunk_bytes=1536)
    assert valid.chunk_bytes == 1536

    # Exceeding max_command_bytes - 512 is rejected
    with pytest.raises(ValidationError, match="chunk_bytes"):
        RconSettings(max_command_bytes=2048, chunk_bytes=1537)


def test_rcon_pw_sibling_fallback_and_bom_stripping(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('build_mode = "ghost"\n', encoding="utf-8")
    pw_file = tmp_path / "rcon.pw"
    pw_file.write_bytes(b"\xef\xbb\xbf  bom-secret-pw \n")

    cfg = load_settings(path=cfg_file, env={})
    assert cfg.rcon.password.get_secret_value() == "bom-secret-pw"


def test_rcon_password_file_env_and_missing_file_error(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text("", encoding="utf-8")

    pw_file = tmp_path / "custom.pw"
    pw_file.write_bytes(b"\xef\xbb\xbffile-secret\r\n")
    cfg = load_settings(path=cfg_file, env={"FAI_RCON_PASSWORD_FILE": str(pw_file)})
    assert cfg.rcon.password.get_secret_value() == "file-secret"

    missing = tmp_path / "does_not_exist.pw"
    with pytest.raises(ValueError, match="FAI_RCON_PASSWORD_FILE"):
        load_settings(path=cfg_file, env={"FAI_RCON_PASSWORD_FILE": str(missing)})


def test_state_file_relative_vs_absolute_resolution(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "nested"
    cfg_dir.mkdir()
    cfg_file = cfg_dir / "config.toml"

    # Relative path resolves against the config file's directory
    cfg_file.write_text('state_file = "data/state.json"\n', encoding="utf-8")
    rel_cfg = load_settings(path=cfg_file, env={})
    assert rel_cfg.state_file == cfg_dir / "data" / "state.json"

    # Absolute path stays unchanged
    abs_target = tmp_path / "abs_state.json"
    cfg_file.write_text(f'state_file = "{abs_target.as_posix()}"\n', encoding="utf-8")
    abs_cfg = load_settings(path=cfg_file, env={})
    assert abs_cfg.state_file == abs_target
