"""L2 能力档案（CapabilityProfile）：将执行模式、科技解锁、行星物理与角色能力一次性抽象为不可变契约。

目的（公理一解耦）：
- 彻底消除 L4（几何模板）与 L5（规划器）中对 `build_mode == "character" | "ghost" | "instant"` 的逆向渗漏；
- L4 与 L5 只读取本模块的布尔能力标志（如 `can_use_circuit_meters`、`requires_walkable_corridor`、
  `allow_walls`、`requires_thermal_piping`、`requires_lightning_protection`）。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from server.core.config import BuildMode
from server.rules.gamedata import GameData
from server.rules.surface_ctx import PlanetProfile, canonical_planet, planet_profile
from server.rules.tech import TechState


class CapabilityProfile(BaseModel, frozen=True):
    """不可变世界执行与建造能力档案（由 L2 PerceptionEngine 综合配置、科技与行星档案生成）。"""

    surface: str
    planet: str
    build_mode: Literal["ghost", "character", "instant"]
    # 供 L4/L5 纯函数消费的能力标志（绝不让 L4/L5 直接写 if build_mode == ...）
    can_use_underground_belt: bool
    can_use_circuit_meters: bool
    can_use_construction_bots: bool
    can_spawn_rolling_stock_directly: bool
    requires_walkable_corridor: bool       # character 模式为 True，模板自动保证无自锁死角
    requires_step_sync_barrier: bool       # character / ghost 模式为 True
    requires_manual_power_kickstart: bool  # 非 instant 模式为 True
    allow_walls: bool                      # Gleba 自动 False（防踩踏者拆墙）
    requires_thermal_piping: bool          # Aquilo 自动 True
    requires_lightning_protection: bool    # Fulgora 自动 True


def build_capability_profile(
    surface: str,
    build_mode: BuildMode | str,
    tech: TechState,
    data: GameData | None = None,
    profile: PlanetProfile | None = None,
    *,
    has_construction_network: bool | None = None,
) -> CapabilityProfile:
    """由配置 build_mode、当前星球档案与实时科技树一次性生成不可变 CapabilityProfile。"""
    mode = BuildMode(build_mode).value
    planet = canonical_planet(surface)
    prof = profile or planet_profile(surface)

    is_instant = mode == BuildMode.INSTANT.value
    is_character = mode == BuildMode.CHARACTER.value
    is_ghost = mode == BuildMode.GHOST.value

    # 地下带：基础物流已解锁或离线全部解锁
    can_ug = tech.recipe_enabled("underground-belt") or tech.recipe_enabled("fast-underground-belt") or (
        data is not None and any(tech.recipe_enabled(u) for u in data.undergrounds)
    )
    # 电路限速器：需要组合器（decider-combinator / arithmetic-combinator）已解锁
    can_circuit = (
        tech.recipe_enabled("decider-combinator")
        and tech.recipe_enabled("arithmetic-combinator")
    )
    # 建设机器人能力：已解锁 construction-robot（若实机传入 has_construction_network 则结合判断）
    bots_unlocked = tech.recipe_enabled("construction-robot") or tech.researched("construction-robotics")
    if has_construction_network is not None:
        can_bots = bool(has_construction_network) and (is_ghost or bots_unlocked)
    else:
        can_bots = is_ghost or (bots_unlocked and not is_character)

    return CapabilityProfile(
        surface=surface,
        planet=planet,
        build_mode=mode,  # type: ignore[arg-type]
        can_use_underground_belt=can_ug,
        can_use_circuit_meters=can_circuit,
        can_use_construction_bots=can_bots,
        can_spawn_rolling_stock_directly=is_instant,
        requires_walkable_corridor=is_character,
        requires_step_sync_barrier=not is_instant,
        requires_manual_power_kickstart=not is_instant,
        allow_walls=bool(prof.wall_safe),
        requires_thermal_piping=bool(prof.requires_heat),
        requires_lightning_protection=bool(prof.requires_lightning_rod),
    )
