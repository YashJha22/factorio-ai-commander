"""Unit tests for server/core/config.py environment variable parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.core.config import load_settings


def test_load_settings_valid_int_env_overrides(tmp_path: Path) -> None:
    cfg = load_settings(
        path=tmp_path / "nonexistent.toml",
        env={
            "FAI_RCON_PORT": "27100",
            "FAI_NEST_CLEAR": "0",
            "FAI_RAIL_ESCALATION_DIST": "750",
            "FAI_MAX_ENGINEERS_PER_PLANET": "12",
        },
    )
    assert cfg.rcon.port == 27100
    assert cfg.nest_clear == 0
    assert cfg.rail_escalation_dist == 750
    assert cfg.max_engineers_per_planet == 12


@pytest.mark.parametrize(
    ("env_var", "bad_value"),
    [
        ("FAI_RCON_PORT", "abc"),
        ("FAI_NEST_CLEAR", "12.5"),
        ("FAI_RAIL_ESCALATION_DIST", "not-a-number"),
        ("FAI_MAX_ENGINEERS_PER_PLANET", "   "),
    ],
)
def test_load_settings_invalid_int_env_reports_var_name(
    tmp_path: Path, env_var: str, bad_value: str
) -> None:
    with pytest.raises(ValueError) as exc_info:
        load_settings(
            path=tmp_path / "nonexistent.toml",
            env={env_var: bad_value},
        )

    msg = str(exc_info.value)
    assert env_var in msg
    assert bad_value in msg
