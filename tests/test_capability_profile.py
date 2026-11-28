"""Phase 1 验收测试：CapabilityProfile 覆盖原版 + Space Age 全 5 星 + 太空平台 + 3 种建造模式，且不可变。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from server.core.config import BuildMode
from server.perception.capability import CapabilityProfile, build_capability_profile
from server.rules.gamedata import bundled, bundled_space_age
from server.rules.tech import TechState


@pytest.mark.parametrize("surface,expected_planet,allow_walls,heat,lightning", [
    ("nauvis", "nauvis", True, False, False),
    ("vulcanus", "vulcanus", True, False, False),
    ("fulgora", "fulgora", True, False, True),
    ("gleba", "gleba", False, False, False),
    ("aquilo", "aquilo", True, True, False),
    ("platform-1", "space-platform", True, False, False),
    ("space-platform", "space-platform", True, False, False),
])
@pytest.mark.parametrize("mode", [BuildMode.GHOST, BuildMode.CHARACTER, BuildMode.INSTANT])
def test_capability_matrix_all_planets_and_modes(
    surface: str,
    expected_planet: str,
    allow_walls: bool,
    heat: bool,
    lightning: bool,
    mode: BuildMode,
) -> None:
    data = bundled_space_age() if expected_planet != "nauvis" else bundled()
    cap = build_capability_profile(surface, mode, TechState.everything(), data)
    assert isinstance(cap, CapabilityProfile)
    assert cap.surface == surface
    assert cap.planet == expected_planet
    assert cap.build_mode == mode.value
    assert cap.allow_walls is allow_walls
    assert cap.requires_thermal_piping is heat
    assert cap.requires_lightning_protection is lightning
    assert cap.requires_walkable_corridor is (mode == BuildMode.CHARACTER)
    assert cap.requires_step_sync_barrier is (mode != BuildMode.INSTANT)
    assert cap.requires_manual_power_kickstart is (mode != BuildMode.INSTANT)
    assert cap.can_spawn_rolling_stock_directly is (mode == BuildMode.INSTANT)
    assert cap.can_use_underground_belt is True
    assert cap.can_use_circuit_meters is True


def test_capability_profile_is_frozen_immutable() -> None:
    cap = build_capability_profile("nauvis", "ghost", TechState.everything())
    with pytest.raises(ValidationError):
        cap.allow_walls = False  # type: ignore[misc]


def test_capability_respects_early_tech_unlocks() -> None:
    # 零科技存档：无地下带、无组合器电路、无建设机器人
    empty_tech = TechState(offline=False, enabled={"transport-belt", "stone-furnace"})
    cap = build_capability_profile("nauvis", "character", empty_tech, bundled())
    assert cap.can_use_underground_belt is False
    assert cap.can_use_circuit_meters is False
    assert cap.can_use_construction_bots is False
    assert cap.requires_walkable_corridor is True
    assert cap.requires_step_sync_barrier is True
