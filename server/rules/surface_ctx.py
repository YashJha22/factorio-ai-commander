"""多星球 / 多表面上下文与行星档案（Space Age）。

- `PLANET_PROFILES` 描述原版母星（nauvis）、四颗太空时代行星（vulcanus / fulgora / gleba / aquilo）
  以及太空平台（space-platform）的地形填海、近海流体、环境危害、能源优先级与城墙安全性。
- `surface_state_dir` / `surface_state_file` 为不同表面隔离持久化状态：
  `nauvis` 直接沿用原有根路径（100% 兼容已有 524 个测试与旧存档），
  其余表面落到 `<state_dir>/planets/<surface>/<filename>`。
"""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import BaseModel, Field

DEFAULT_SURFACE = "nauvis"
DEFAULT_BUS_ID = "main"
_SAFE_RE = re.compile(r"[^a-zA-Z0-9._-]+")


class PlanetProfile(BaseModel):
    """行星 / 表面静态能力与默认策略档案（实时导出覆盖属性时可动态更新）。"""

    name: str
    display_name: str = ""
    fill_tile: str | None = None
    overlay_tile: str | None = None
    alt_fill_tiles: dict[str, str] = Field(default_factory=dict)
    offshore_fluid: str | None = None
    hazards: list[str] = Field(default_factory=list)
    pollutant: str | None = None
    power_order: list[str] = Field(default_factory=list)
    wall_safe: bool = True
    requires_heat: bool = False
    requires_lightning_rod: bool = False
    supports_elevated_rail_over_ocean: bool = False
    default_solar_mult: float = 1.0
    default_build_mode: str = "ghost"
    default_properties: dict[str, float] = Field(default_factory=dict)


PLANET_PROFILES: dict[str, PlanetProfile] = {
    "nauvis": PlanetProfile(
        name="nauvis",
        display_name="Nauvis",
        fill_tile="landfill",
        overlay_tile=None,
        alt_fill_tiles={"water": "landfill", "deepwater": "landfill",
                        "water-green": "landfill", "deepwater-green": "landfill",
                        "water-shallow": "landfill", "water-mud": "landfill"},
        offshore_fluid="water",
        hazards=["biters"],
        pollutant="pollution",
        power_order=["steam", "solar", "nuclear", "fusion"],
        wall_safe=True,
        requires_heat=False,
        requires_lightning_rod=False,
        supports_elevated_rail_over_ocean=True,
        default_solar_mult=1.0,
        default_build_mode="character",
        default_properties={"gravity": 10.0, "pressure": 1000.0, "magnetic-field": 90.0, "solar-power": 100.0},
    ),
    "vulcanus": PlanetProfile(
        name="vulcanus",
        display_name="Vulcanus",
        fill_tile="foundation",
        overlay_tile=None,
        alt_fill_tiles={"lava": "foundation", "lava-hot": "foundation"},
        offshore_fluid="lava",
        hazards=["demolishers", "lava"],
        pollutant=None,
        power_order=["acid-neutralisation", "solar", "nuclear", "fusion"],
        wall_safe=True,
        requires_heat=False,
        requires_lightning_rod=False,
        supports_elevated_rail_over_ocean=True,
        default_solar_mult=4.0,
        default_build_mode="ghost",
        default_properties={"gravity": 40.0, "pressure": 4000.0, "magnetic-field": 25.0, "solar-power": 400.0},
    ),
    "fulgora": PlanetProfile(
        name="fulgora",
        display_name="Fulgora",
        fill_tile="foundation",
        overlay_tile=None,
        alt_fill_tiles={
            "oil-ocean-shallow": "foundation",
            "oil-ocean-shallow-2": "foundation",
            "oil-ocean-deep": "foundation",
        },
        offshore_fluid="heavy-oil",
        hazards=["lightning", "oil-ocean"],
        pollutant=None,
        power_order=["lightning", "accumulator", "nuclear", "fusion"],
        wall_safe=True,
        requires_heat=False,
        requires_lightning_rod=True,
        supports_elevated_rail_over_ocean=True,
        default_solar_mult=0.2,
        default_build_mode="ghost",
        default_properties={"gravity": 8.0, "pressure": 800.0, "magnetic-field": 99.0, "solar-power": 20.0},
    ),
    "gleba": PlanetProfile(
        name="gleba",
        display_name="Gleba",
        fill_tile="landfill",
        overlay_tile=None,
        alt_fill_tiles={
            "water": "landfill",
            "deepwater": "landfill",
            "gleba-deep-lake": "landfill",
            "wetland-blue-slime": "landfill",
            "wetland-light-green-slime": "landfill",
            "wetland-green-slime": "landfill",
            "wetland-light-dead-skin": "landfill",
            "wetland-dead-skin": "landfill",
            "wetland-pink-tentacle": "landfill",
            "wetland-red-tentacle": "landfill",
            "wetland-yumako": "artificial-yumako-soil",
            "wetland-jellynut": "artificial-jellynut-soil",
        },
        offshore_fluid="water",
        hazards=["pentapods", "spores", "spoilage"],
        pollutant="spores",
        power_order=["heating-tower", "solar", "nuclear", "fusion"],
        wall_safe=False,
        requires_heat=False,
        requires_lightning_rod=False,
        supports_elevated_rail_over_ocean=True,
        default_solar_mult=0.5,
        default_build_mode="ghost",
        default_properties={"gravity": 20.0, "pressure": 2000.0, "magnetic-field": 25.0, "solar-power": 50.0},
    ),
    "aquilo": PlanetProfile(
        name="aquilo",
        display_name="Aquilo",
        fill_tile="ice-platform",
        overlay_tile="concrete",
        alt_fill_tiles={
            "ammoniacal-ocean": "ice-platform",
            "ammoniacal-ocean-2": "ice-platform",
            "brash-ice": "ice-platform",
        },
        offshore_fluid="ammoniacal-solution",
        hazards=["freezing", "ammoniacal-ocean"],
        pollutant=None,
        power_order=["heating-tower", "fusion", "nuclear"],
        wall_safe=True,
        requires_heat=True,
        requires_lightning_rod=False,
        supports_elevated_rail_over_ocean=True,
        default_solar_mult=0.01,
        default_build_mode="ghost",
        default_properties={"gravity": 15.0, "pressure": 300.0, "magnetic-field": 10.0, "solar-power": 1.0},
    ),
    "space-platform": PlanetProfile(
        name="space-platform",
        display_name="Space Platform",
        fill_tile="space-platform-foundation",
        overlay_tile=None,
        alt_fill_tiles={"empty-space": "space-platform-foundation"},
        offshore_fluid=None,
        hazards=["asteroids"],
        pollutant=None,
        power_order=["solar", "nuclear", "fusion"],
        wall_safe=True,
        requires_heat=False,
        requires_lightning_rod=False,
        supports_elevated_rail_over_ocean=False,
        default_solar_mult=3.0,
        default_build_mode="ghost",
        default_properties={"gravity": 0.0, "pressure": 0.0, "magnetic-field": 0.0, "solar-power": 300.0},
    ),
}


def is_platform_surface(surface: str) -> bool:
    """Factorio 太空平台表面命名形如 `platform-1` / `space-platform`。"""
    s = (surface or "").strip().lower()
    return s == "space-platform" or s.startswith("platform-")


def canonical_planet(surface: str) -> str:
    """将表面名归并到行星档案键（太空平台统一归到 `space-platform`）。"""
    s = (surface or "").strip().lower()
    if not s:
        return DEFAULT_SURFACE
    if is_platform_surface(s):
        return "space-platform"
    return s


def planet_profile(surface: str) -> PlanetProfile:
    """返回该表面的行星档案；未知模组行星回退到带原始名字的 nauvis 基线档案。"""
    key = canonical_planet(surface)
    prof = PLANET_PROFILES.get(key)
    if prof is not None:
        return prof
    return PLANET_PROFILES[DEFAULT_SURFACE].model_copy(update={"name": key, "display_name": surface})


def sanitize_surface_name(surface: str) -> str:
    """将表面名清洗为安全的文件系统目录名。"""
    s = (surface or "").strip()
    if not s:
        return DEFAULT_SURFACE
    cleaned = _SAFE_RE.sub("_", s).strip("._")
    return cleaned or DEFAULT_SURFACE


def surface_state_dir(root_state_file: Path, surface: str) -> Path:
    """按表面返回持久化状态目录：`nauvis` 沿用根状态目录，其余表面隔离在 `planets/<surface>/`。"""
    s = (surface or "").strip()
    if not s or s.lower() == DEFAULT_SURFACE:
        return root_state_file.parent
    return root_state_file.parent / "planets" / sanitize_surface_name(s)


def surface_state_file(root_state_file: Path, surface: str) -> Path:
    """按表面返回对应状态文件路径（文件名与 `root_state_file` 相同）。"""
    return surface_state_dir(root_state_file, surface) / root_state_file.name


def sanitize_bus_id(bus_id: str) -> str:
    """将工业区 / 总线名称清洗为安全目录名；空串或 `main`（不区分大小写）归一化为 `main`。"""
    s = (bus_id or "").strip()
    if not s or s.lower() == DEFAULT_BUS_ID:
        return DEFAULT_BUS_ID
    cleaned = _SAFE_RE.sub("_", s).strip("._")
    if not cleaned:
        raise ValueError(f"无效的总线名称：{bus_id!r}")
    if cleaned.lower() == DEFAULT_BUS_ID:
        return DEFAULT_BUS_ID
    return cleaned


def bus_state_dir(root_state_file: Path, surface: str, bus_id: str = DEFAULT_BUS_ID) -> Path:
    """按表面与总线 ID 返回持久化状态目录：
    - `bus_id="main"` 100% 沿用传统 `<surface_dir>`（零迁移成本）；
    - 命名工业区落入 `<surface_dir>/buses/<bus_id>/`。
    """
    base = surface_state_dir(root_state_file, surface)
    bid = sanitize_bus_id(bus_id)
    if bid == DEFAULT_BUS_ID:
        return base
    return base / "buses" / bid


def bus_state_file(root_state_file: Path, surface: str, bus_id: str = DEFAULT_BUS_ID) -> Path:
    """按表面与总线 ID 返回状态文件路径：`main` 为 `<surface_dir>/base_state.json`，
    其余为 `<surface_dir>/buses/<bus_id>/base_state.json`。"""
    return bus_state_dir(root_state_file, surface, bus_id) / root_state_file.name


def discover_buses(root_state_file: Path, surface: str) -> list[str]:
    """发现该表面在磁盘上已持久化的全部总线 ID（`main` 若存在排首位，其余按字典序）。"""
    base = surface_state_dir(root_state_file, surface)
    found: list[str] = []
    if (base / root_state_file.name).exists():
        found.append(DEFAULT_BUS_ID)
    buses_dir = base / "buses"
    if buses_dir.is_dir():
        for sub in sorted(buses_dir.iterdir(), key=lambda p: p.name):
            if sub.is_dir() and (sub / root_state_file.name).exists():
                if sub.name.lower() != DEFAULT_BUS_ID and sub.name not in found:
                    found.append(sub.name)
    return found


def state_root_from_file(state_file: Path) -> Path:
    """从配置里的 state_file 推导统一状态根目录。"""
    p = Path(state_file)
    return p if p.is_dir() else p.parent


def world_snapshot_path(state_root: Path, surface: str) -> Path:
    """单一事实源 WorldStore 落盘路径：<state_root>/worlds/<surface>.world.json（统一小写表面键防大小写分裂）。"""
    return Path(state_root) / "worlds" / f"{sanitize_surface_name(surface).lower()}.world.json"
