"""L3 旧存档自动迁移器（server/world/migration.py）：将旧版 6 类分散 JSON 与多星/多总线目录无损导入 WorldStore。

支持自动发现并导入以下旧版持久化结构到 `<state_root>/worlds/<surface>.world.json`：
- 根表面（nauvis）：
  - `base_state.json` / `plans.json` / `supply.json` / `rail_supply.json`
  - `rail_network.json` / `engineer_swarm.json`
  - `buses/<bus_id>/{base_state,plans,supply,rail_supply}.json`
- 其余行星与太空平台：
  - `planets/<surface>/{base_state,plans,supply,rail_supply,rail_network,engineer_swarm}.json`
  - `planets/<surface>/buses/<bus_id>/{base_state,plans,supply,rail_supply}.json`

严格设计原则：
1. **严格单向 L3**：仅依赖 L0 `core`、L1 `rules` 与同层基础数据模型（绝不导入 `store.py` 或 L4+）；
2. **只读无损与幂等**：绝不删除或改写任何旧 JSON 文件；目标 `worlds/<surface>.world.json` 一旦存在不再重复导入；
3. **容错健壮**：遇到空 `{}` 占位文件或损坏 JSON 时记录告警并安全跳过，不阻断启动。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from server.core.utils import Box
from server.rules.gamedata import bundled
from server.rules.surface_ctx import (
    DEFAULT_BUS_ID,
    DEFAULT_SURFACE,
    canonical_planet,
    sanitize_bus_id,
    sanitize_surface_name,
)
from server.world.assets import AssetRecord, entities_to_asset_records
from server.world.plans import DeferredHook, Plan, PlanRecord
from server.world.spatial import DistrictLease, ExternalPort
from server.world.swarm_state import VALID_ROLES, EngineerSpec, SwarmLedgerState

log = logging.getLogger("fai.world.migration")

LEGACY_BUS_FILES: tuple[str, ...] = ("base_state.json", "plans.json", "supply.json", "rail_supply.json")
LEGACY_SURFACE_FILES: tuple[str, ...] = ("rail_network.json", "engineer_swarm.json")
LEGACY_ALL_FILES: tuple[str, ...] = LEGACY_BUS_FILES + LEGACY_SURFACE_FILES

DEFAULT_MIGRATED_BUS_WIDTH = 240
DEFAULT_MIGRATED_BUS_HEIGHT = 96
DEFAULT_MIGRATED_NORTH_PAD = 36

_DIR_MAP: dict[int, str] = {0: "N", 4: "E", 8: "S", 12: "W"}


@dataclass
class LegacyMigrationBundle:
    """单个表面从旧版分散 JSON 汇总得到的迁移载荷（交由 WorldStore 装配并原子落盘）。"""

    surface: str
    planet: str
    active_district: str = "bus-main"
    districts: dict[str, DistrictLease] = field(default_factory=dict)
    plans: dict[str, PlanRecord] = field(default_factory=dict)
    hooks: dict[str, DeferredHook] = field(default_factory=dict)
    swarm: SwarmLedgerState = field(default_factory=SwarmLedgerState)
    assets: dict[str, AssetRecord] = field(default_factory=dict)
    district_data: dict[str, dict[str, Any]] = field(default_factory=dict)
    sources: list[str] = field(default_factory=list)


def _district_id_for_bus(bus_id: str) -> str:
    bid = sanitize_bus_id(bus_id)
    return bid if bid.startswith("bus-") else f"bus-{bid}"


def _read_json_safe(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            return None
        return json.loads(text)
    except Exception as ex:  # noqa: BLE001
        log.warning("跳过损坏或无法解析的旧存档文件 %s：%s", path, ex)
        return None


def _dir_has_legacy_files(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    if any((directory / fn).is_file() for fn in LEGACY_ALL_FILES):
        return True
    buses_dir = directory / "buses"
    if buses_dir.is_dir():
        for sub in buses_dir.iterdir():
            if sub.is_dir() and any((sub / fn).is_file() for fn in LEGACY_ALL_FILES):
                return True
    return False


def legacy_surface_dir(state_root: Path, surface: str) -> Path:
    """定位某表面对应的旧存档目录（nauvis 为根目录，其余位于 `planets/<surface>/`）。"""
    root = Path(state_root)
    s = (surface or "").strip()
    if not s or s.lower() == DEFAULT_SURFACE:
        return root
    exact = root / "planets" / sanitize_surface_name(s)
    if exact.is_dir():
        return exact
    pdir = root / "planets"
    if pdir.is_dir():
        target_low = sanitize_surface_name(s).lower()
        for sub in sorted(pdir.iterdir(), key=lambda p: p.name):
            if sub.is_dir() and sub.name.lower() == target_low:
                return sub
    return exact


def discover_legacy_surfaces(state_root: Path) -> list[str]:
    """扫描旧版目录布局，返回存在旧 JSON 文件的全部表面名列表（nauvis 优先）。"""
    root = Path(state_root)
    found: list[str] = []
    seen_low: set[str] = set()
    if _dir_has_legacy_files(root):
        found.append(DEFAULT_SURFACE)
        seen_low.add(DEFAULT_SURFACE)
    pdir = root / "planets"
    if pdir.is_dir():
        for sub in sorted(pdir.iterdir(), key=lambda p: p.name):
            if not sub.is_dir():
                continue
            low = sub.name.lower()
            if low in seen_low:
                continue
            if _dir_has_legacy_files(sub):
                found.append(sub.name)
                seen_low.add(low)
    return found


def _clamp_edge_tile(bounds: Box, tx: int, ty: int, edge: str) -> tuple[int, int]:
    cx = max(bounds.x0, min(bounds.x1 - 1, tx))
    cy = max(bounds.y0, min(bounds.y1 - 1, ty))
    if edge == "W":
        return (bounds.x0 - 1, cy)
    if edge == "E":
        return (bounds.x1, cy)
    if edge == "S":
        return (cx, bounds.y1)
    return (cx, bounds.y0 - 1)


def _lane_row(bus_b: int, index: int) -> int:
    return bus_b - (index // 4) * 6 - (index % 4)


def _non_overlapping_bus_bounds(
    ox: int,
    oy: int,
    existing: dict[str, DistrictLease],
) -> Box:
    """为旧版总线构造固定边界矩形；若旧多总线原点靠得过近则保守收窄避免重叠违约。"""
    x0 = ox - 12
    y0 = oy - DEFAULT_MIGRATED_NORTH_PAD
    cand = Box(x0=x0, y0=y0, x1=x0 + DEFAULT_MIGRATED_BUS_WIDTH, y1=y0 + DEFAULT_MIGRATED_BUS_HEIGHT)
    other_boxes = [d.bounds for d in existing.values()]
    if not any(cand.overlaps(ob) for ob in other_boxes):
        return cand
    # 尝试缩窄到较小固定窗口，仍重叠则退回原点附近最小无碰撞单元框
    for w, h, npad in ((160, 80, 20), (80, 48, 12), (32, 24, 6), (8, 8, 2)):
        c2 = Box(x0=ox - 2, y0=oy - npad, x1=ox - 2 + w, y1=oy - npad + h)
        if not any(c2.overlaps(ob) for ob in other_boxes):
            return c2
    # 极端合成重叠存档：沿现有最大东边界外推 4 格，保住 SpatialRegistry 零重叠不变式
    max_x1 = max(ob.x1 for ob in other_boxes) + 4
    return Box(x0=max_x1, y0=y0, x1=max_x1 + DEFAULT_MIGRATED_BUS_WIDTH, y1=y0 + DEFAULT_MIGRATED_BUS_HEIGHT)


def _extract_legacy_ports(
    district_id: str,
    bus_raw: dict[str, Any],
    bounds: Box,
) -> list[ExternalPort]:
    """从旧版 base_state.json 字典提取标准外缘 ExternalPort 列表（零 L4 依赖）。"""
    gd = bundled()
    ports: list[ExternalPort] = []
    seen_ids: set[str] = set()
    bus_b = int(bus_raw.get("B", 0))
    bus_x0 = int(bus_raw.get("x0", 0))

    def _push(p: ExternalPort) -> None:
        if p.port_id not in seen_ids:
            seen_ids.add(p.port_id)
            ports.append(p)

    # 1. 西端外部来料车道
    for ln in bus_raw.get("lanes") or []:
        if not isinstance(ln, dict) or not ln.get("from_west"):
            continue
        idx = int(ln.get("index", 0))
        item = str(ln.get("item") or "unknown")
        y = _lane_row(bus_b, idx)
        _push(
            ExternalPort(
                port_id=f"dist:{district_id}:west:in:{item}:{idx}",
                district_id=district_id,
                kind="belt",
                direction="E",
                flow="in",
                resource=item,
                rate=float(ln.get("supply") or 15.0),
                tile=_clamp_edge_tile(bounds, bounds.x0 - 1, y, "W"),
                edge="W",
                metadata={"lane_index": idx, "from_west": True, "internal_tile": [bus_x0 - 1, y]},
            )
        )

    # 2. 模块外部口
    mods = list(bus_raw.get("modules") or []) + list(bus_raw.get("detached") or [])
    for mod in mods:
        if not isinstance(mod, dict):
            continue
        mid = str(mod.get("id") or "mod")
        ext_names = set(mod.get("external") or [])
        for idx, pt in enumerate(mod.get("ports") or []):
            if not isinstance(pt, dict):
                continue
            pname = str(pt.get("name") or f"p{idx}")
            if not pt.get("external") and pname not in ext_names:
                continue
            items = pt.get("items") or []
            res = str(items[0]) if items else "unknown"
            kind = "fluid" if gd.is_fluid(res) else "belt"
            d_str = _DIR_MAP.get(int(pt.get("d", 0)), "N")
            tx = int(pt.get("x", bus_x0))
            ty = int(pt.get("y", bus_b))
            edge = "S" if ty >= bus_b else "N"
            flow = "in" if str(pt.get("kind") or "in") == "in" else "out"
            _push(
                ExternalPort(
                    port_id=f"dist:{district_id}:{mid}:{pname}:{idx}",
                    district_id=district_id,
                    kind=kind,  # type: ignore[arg-type]
                    direction=d_str,  # type: ignore[arg-type]
                    flow=flow,  # type: ignore[arg-type]
                    resource=res,
                    rate=float(pt.get("rate") or 0.0),
                    tile=_clamp_edge_tile(bounds, tx, ty, edge),
                    edge=edge,  # type: ignore[arg-type]
                    metadata={
                        "module_id": mid,
                        "port_name": pname,
                        "items": [str(it) for it in items],
                        "internal_tile": [tx, ty],
                        "port_tile": [tx, ty],
                    },
                )
            )

    # 3. 主干电网接驳口
    poles = bus_raw.get("poles") or []
    if poles and isinstance(poles[0], dict):
        px = int(poles[0].get("x", bus_x0))
        py = int(poles[0].get("y", bus_b))
        _push(
            ExternalPort(
                port_id=f"dist:{district_id}:power:main",
                district_id=district_id,
                kind="power",
                direction="N",
                flow="bi",
                resource="power",
                rate=0.0,
                tile=_clamp_edge_tile(bounds, px, py, "N"),
                edge="N",
            )
        )
    return ports


def _find_legacy_overflow(bounds: Box, bus_raw: dict[str, Any]) -> list[dict[str, Any]]:
    overflow: list[dict[str, Any]] = []
    for mod in bus_raw.get("modules") or []:
        if not isinstance(mod, dict):
            continue
        mx = int(mod.get("x", 0))
        my = int(mod.get("y", 0))
        mw = int(mod.get("width", 0))
        mh = int(mod.get("height", 0))
        if mw <= 0 or mh <= 0:
            continue
        if mx < bounds.x0 or mx + mw > bounds.x1 or my < bounds.y0 or my + mh > bounds.y1:
            overflow.append({
                "module_id": str(mod.get("id") or "mod"),
                "box": [mx, my, mx + mw, my + mh],
                "bounds": list(bounds.as_tuple()),
            })
    return overflow


def _import_bus_dir(
    bundle: LegacyMigrationBundle,
    bus_dir: Path,
    bus_id: str,
) -> None:
    bid = sanitize_bus_id(bus_id)
    did = _district_id_for_bus(bid)

    # 1. base_state.json -> DistrictLease + district_data[did]["bus_state"] + AI AssetRecords
    base_file = bus_dir / "base_state.json"
    raw_bus = _read_json_safe(base_file)
    if isinstance(raw_bus, dict) and "x0" in raw_bus and "B" in raw_bus:
        norm_bus = _normalize_legacy_bus_state(raw_bus)
        ox, oy = int(norm_bus["x0"]), int(norm_bus["B"])
        bounds = _non_overlapping_bus_bounds(ox, oy, bundle.districts)
        ports = _extract_legacy_ports(did, norm_bus, bounds)
        overflow = _find_legacy_overflow(bounds, norm_bus)
        belt_now = str(norm_bus.get("belt_now") or norm_bus.get("belt") or "transport-belt")
        meta: dict[str, Any] = {
            "bus_id": bid,
            "origin": [ox, oy],
            "belt": belt_now,
            "lanes": len(norm_bus.get("lanes") or []),
            "migrated_from": str(base_file),
        }
        if overflow:
            meta["bounds_overflow"] = True
            meta["overflow_modules"] = overflow
        bundle.districts[did] = DistrictLease(
            district_id=did,
            kind="bus",
            bounds=bounds,
            ports=ports,
            allow_internal_traversal=False,
            metadata=meta,
        )
        blob = dict(bundle.district_data.get(did) or {})
        blob["bus_state"] = norm_bus
        bundle.district_data[did] = blob
        bundle.sources.append(str(base_file))

        # 导入 AI 资产表（modules / detached / poles）
        for mod in list(norm_bus.get("modules") or []) + list(norm_bus.get("detached") or []):
            if not isinstance(mod, dict):
                continue
            mid = str(mod.get("id") or "")
            for rec in entities_to_asset_records(
                mod.get("entities") or [],
                owner="ai",
                district_id=did,
                module_id=mid,
            ):
                bundle.assets[rec.asset_id] = rec
        for rec in entities_to_asset_records(
            norm_bus.get("poles") or [],
            owner="ai",
            district_id=did,
        ):
            bundle.assets[rec.asset_id] = rec

    # 2. plans.json -> PlanRecord + DeferredHooks
    plans_file = bus_dir / "plans.json"
    raw_plans = _read_json_safe(plans_file)
    if raw_plans is not None:
        items: list[tuple[str | None, Any]] = []
        if isinstance(raw_plans, dict):
            inner = raw_plans.get("plans") if ("plans" in raw_plans and isinstance(raw_plans["plans"], dict)) else raw_plans
            items = [(str(k), v) for k, v in inner.items()]
        elif isinstance(raw_plans, list):
            items = [(None, v) for v in raw_plans]
        imported_any = False
        for key, pdata in items:
            if not isinstance(pdata, dict):
                continue
            try:
                plan = Plan.model_validate(pdata)
            except Exception as ex:  # noqa: BLE001
                log.warning("跳过无法校验的旧计划条目 %s (%s)：%s", key, plans_file, ex)
                continue
            if not plan.district_id or plan.district_id == "bus-main":
                plan.district_id = did
            pid = plan.id or (key or f"migrated-{len(bundle.plans) + 1}")
            # 多总线同名计划防冲突：保留 main 原名，命名总线遇冲突自动加前缀
            if pid in bundle.plans and did != "bus-main":
                pid = f"{bid}:{pid}"
                plan = plan.model_copy(update={"id": pid})
            done_all = bool(plan.steps) and all(s.status in ("done", "skipped") for s in plan.steps)
            status = "done" if done_all else "planned"
            bundle.plans[pid] = PlanRecord(
                plan_id=pid,
                product=plan.product,
                rate=plan.rate,
                status=status,  # type: ignore[arg-type]
                plan=plan,
                pending_hooks=list(plan.pending_hooks),
            )
            for hk in plan.pending_hooks:
                bundle.hooks[hk.hook_id] = hk.model_copy(deep=True)
            imported_any = True
        if imported_any:
            bundle.sources.append(str(plans_file))

    # 3. supply.json -> district_data["_logistics_supply:<did>"] + AI AssetRecords
    supply_file = bus_dir / "supply.json"
    raw_supply = _read_json_safe(supply_file)
    if isinstance(raw_supply, dict) and raw_supply:
        supply_map_raw = (
            raw_supply["recs"]
            if isinstance(raw_supply.get("recs"), dict)
            else {k: v for k, v in raw_supply.items() if isinstance(v, dict)}
        )
        supply_map: dict[str, dict[str, Any]] = {}
        for sid, srec in supply_map_raw.items():
            if not isinstance(srec, dict):
                continue
            supply_map[str(sid)] = _normalize_legacy_supply(str(sid), srec)
        if supply_map:
            bundle.district_data[f"_logistics_supply:{did}"] = supply_map
            bundle.sources.append(str(supply_file))
            for sid, srec in supply_map.items():
                for rec in entities_to_asset_records(
                    srec.get("entities") or [],
                    owner="ai",
                    district_id=did,
                    module_id=str(sid),
                ):
                    bundle.assets[rec.asset_id] = rec

    # 4. rail_supply.json -> district_data["_logistics_rail_direct:<did>"] + DeferredHooks + AssetRecords
    rail_file = bus_dir / "rail_supply.json"
    raw_rail = _read_json_safe(rail_file)
    if isinstance(raw_rail, dict) and raw_rail:
        rail_map_raw = (
            raw_rail["recs"]
            if isinstance(raw_rail.get("recs"), dict)
            else {k: v for k, v in raw_rail.items() if isinstance(v, dict)}
        )
        rail_map: dict[str, dict[str, Any]] = {}
        for rid, rrec in rail_map_raw.items():
            if not isinstance(rrec, dict):
                continue
            rail_map[str(rid)] = _normalize_legacy_rail_direct(str(rid), rrec)
        if rail_map:
            bundle.district_data[f"_logistics_rail_direct:{did}"] = rail_map
            bundle.sources.append(str(rail_file))
            for rid, rrec in rail_map.items():
                for rec in entities_to_asset_records(
                    rrec.get("entities") or [],
                    owner="ai",
                    district_id=did,
                    module_id=str(rid),
                ):
                    bundle.assets[rec.asset_id] = rec
                if rrec.get("train_activated") is False:
                    hk = DeferredHook(
                        hook_id=f"rail_direct:{rid}:spawn_train",
                        on="station_built",
                        action="spawn_train_and_schedule",
                        params={
                            "line_id": str(rid),
                            "kind": "direct",
                            "mode": str(rrec.get("pending_mode") or "ghost"),
                        },
                    )
                    bundle.hooks[hk.hook_id] = hk


def _coerce_tile_pair(raw: Any, fallback: tuple[int, int] = (0, 0)) -> list[int]:
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        try:
            return [int(round(float(raw[0]))), int(round(float(raw[1])))]
        except (TypeError, ValueError):
            pass
    if isinstance(raw, dict) and "x" in raw and "y" in raw:
        try:
            return [int(round(float(raw["x"]))), int(round(float(raw["y"])))]
        except (TypeError, ValueError):
            pass
    return [fallback[0], fallback[1]]


def _normalize_legacy_bus_state(raw_bus: dict[str, Any]) -> dict[str, Any]:
    """补齐旧版/精简版 base_state.json 缺失的必填字段（end_x / lane.fc / module.name 等），确保 BusState 零异常加载。"""
    norm = dict(raw_bus)
    ox = int(norm.get("x0", 0))
    oy = int(norm.get("B", 0))
    norm["x0"] = ox
    norm["B"] = oy

    norm_lanes: list[dict[str, Any]] = []
    for idx, ln in enumerate(norm.get("lanes") or []):
        if not isinstance(ln, dict):
            continue
        ln_copy = dict(ln)
        ln_copy["index"] = int(ln_copy.get("index", idx))
        ln_copy["item"] = str(ln_copy.get("item") or "unknown")
        if "fc" not in ln_copy or ln_copy["fc"] is None:
            ln_copy["fc"] = ox
        norm_lanes.append(ln_copy)
    norm["lanes"] = norm_lanes

    def _norm_mods(raw_list: Any) -> list[dict[str, Any]]:
        out_m: list[dict[str, Any]] = []
        for idx, mod in enumerate(raw_list or []):
            if not isinstance(mod, dict):
                continue
            m = dict(mod)
            mid = str(m.get("id") or f"m{idx + 1}")
            m["id"] = mid
            m["name"] = str(m.get("name") or m.get("kind") or mid)
            m["x"] = int(m.get("x", ox))
            m["y"] = int(m.get("y", oy + 6))
            m["width"] = max(1, int(m.get("width", 1)))
            m["height"] = max(1, int(m.get("height", 1)))
            m["entities"] = [e for e in (m.get("entities") or []) if isinstance(e, dict)]
            m["ports"] = [p for p in (m.get("ports") or []) if isinstance(p, dict)]
            out_m.append(m)
        return out_m

    norm["modules"] = _norm_mods(norm.get("modules"))
    norm["detached"] = _norm_mods(norm.get("detached"))
    if "end_x" not in norm or norm["end_x"] is None:
        max_x = max(
            [ox + 1] + [int(m["x"]) + int(m["width"]) for m in norm["modules"]],
        )
        norm["end_x"] = max_x
    return norm


def _normalize_legacy_supply(sid: str, srec: dict[str, Any]) -> dict[str, Any]:
    """补齐旧版/精简版 supply.json 缺失的必填字段，确保迁移后可被 MiningLogistics 零异常反序列化。"""
    norm = dict(srec)
    norm["id"] = str(norm.get("id") or sid)
    raw_items = norm.get("items")
    if isinstance(raw_items, list):
        norm["items"] = [str(it) for it in raw_items if it]
    elif isinstance(raw_items, str) and raw_items:
        norm["items"] = [raw_items]
    else:
        norm["items"] = []
    ents = [e for e in (norm.get("entities") or []) if isinstance(e, dict)]
    first_at = (
        (int(ents[0].get("x", 0)), int(ents[0].get("y", 0)))
        if ents and "x" in ents[0] and "y" in ents[0]
        else (0, 0)
    )
    norm["target"] = _coerce_tile_pair(norm.get("target"), first_at)
    try:
        norm["d"] = int(norm.get("d", 0))
    except (TypeError, ValueError):
        norm["d"] = 0
    norm["entities"] = ents
    return norm


def _normalize_legacy_rail_direct(rid: str, rrec: dict[str, Any]) -> dict[str, Any]:
    """补齐旧版/精简版 rail_supply.json 缺失的必填字段，确保迁移后可被 DirectRailLogistics 零异常反序列化。"""
    norm = dict(rrec)
    item = str(norm.get("item") or "unknown")
    norm["id"] = str(norm.get("id") or rid)
    norm["item"] = item
    norm["load_station"] = str(norm.get("load_station") or f"[L] {item}")
    norm["unload_station"] = str(norm.get("unload_station") or f"[U] {item}")
    ents = [e for e in (norm.get("entities") or []) if isinstance(e, dict)]
    first_at = (
        (int(ents[0].get("x", 0)), int(ents[0].get("y", 0)))
        if ents and "x" in ents[0] and "y" in ents[0]
        else (0, 0)
    )
    last_at = (
        (int(ents[-1].get("x", 0)), int(ents[-1].get("y", 0)))
        if ents and "x" in ents[-1] and "y" in ents[-1]
        else first_at
    )
    norm["load_at"] = _coerce_tile_pair(norm.get("load_at"), first_at)
    norm["unload_at"] = _coerce_tile_pair(norm.get("unload_at"), last_at)
    norm["entities"] = ents
    return norm


def _normalize_legacy_rail_network(raw_rn: dict[str, Any], surface: str) -> dict[str, Any]:
    """补齐旧版/精简版 rail_network.json 缺失的必填字段，确保迁移后可被 RailNetworkLogistics 零异常反序列化。"""
    norm_stations: dict[str, dict[str, Any]] = {}
    for st_id, st_rec in (raw_rn.get("stations") or {}).items():
        if not isinstance(st_rec, dict):
            continue
        rec = dict(st_rec)
        sid = str(rec.get("id") or st_id)
        name = str(rec.get("name") or sid)
        kind = str(rec.get("kind") or "").strip().lower()
        if kind not in ("load", "unload", "refuel"):
            if "[U]" in name or "unload" in sid.lower():
                kind = "unload"
            elif "refuel" in name.lower() or "refuel" in sid.lower():
                kind = "refuel"
            else:
                kind = "load"
        ents = [e for e in (rec.get("entities") or []) if isinstance(e, dict)]
        fallback_at = (
            (int(ents[0].get("x", 0)), int(ents[0].get("y", 0)))
            if ents and "x" in ents[0] and "y" in ents[0]
            else (int(rec.get("x", 0)), int(rec.get("y", 0)))
        )
        at = _coerce_tile_pair(rec.get("at"), fallback_at)
        facing = int(rec.get("facing", 12))
        if facing not in (4, 12):
            facing = 12
        rec.update({
            "id": sid,
            "kind": kind,
            "name": name,
            "at": at,
            "facing": facing,
            "entities": ents,
            "surface": str(rec.get("surface") or surface),
        })
        norm_stations[str(st_id)] = rec

    norm_trains: dict[str, dict[str, Any]] = {}
    for tid, trec in (raw_rn.get("trains") or {}).items():
        if not isinstance(trec, dict):
            continue
        rec = dict(trec)
        item = str(rec.get("item") or "unknown")
        rec["id"] = str(rec.get("id") or tid)
        rec["item"] = item
        rec["group"] = str(rec.get("group") or f"net-{item}")
        rec["load_station"] = str(rec.get("load_station") or f"[L] {item}")
        rec["unload_station"] = str(rec.get("unload_station") or f"[U] {item}")
        rec["surface"] = str(rec.get("surface") or surface)
        norm_trains[str(tid)] = rec

    norm_segments: dict[str, dict[str, Any]] = {}
    valid_seg_kinds = {"straight", "curve_right", "curve_left", "t_junction"}
    for seg_id, seg_rec in (raw_rn.get("segments") or {}).items():
        if not isinstance(seg_rec, dict):
            continue
        rec = dict(seg_rec)
        skind = str(rec.get("kind") or "straight")
        if skind not in valid_seg_kinds:
            skind = "straight"
        ents = [e for e in (rec.get("entities") or []) if isinstance(e, dict)]
        fallback_at = (
            (int(ents[0].get("x", 0)), int(ents[0].get("y", 0)))
            if ents and "x" in ents[0] and "y" in ents[0]
            else (0, 0)
        )
        rec["id"] = str(rec.get("id") or seg_id)
        rec["kind"] = skind
        rec["at"] = _coerce_tile_pair(rec.get("at"), fallback_at)
        rec["entities"] = ents
        rec["surface"] = str(rec.get("surface") or surface)
        norm_segments[str(seg_id)] = rec

    return {
        "surface": str(raw_rn.get("surface") or surface),
        "stations": norm_stations,
        "trains": norm_trains,
        "segments": norm_segments,
    }


def _import_rail_network(bundle: LegacyMigrationBundle, rn_file: Path) -> None:
    raw_rn = _read_json_safe(rn_file)
    if not isinstance(raw_rn, dict) or not raw_rn:
        return
    if not any(raw_rn.get(k) for k in ("stations", "segments", "trains")):
        return
    norm_rn = _normalize_legacy_rail_network(raw_rn, bundle.surface)
    bundle.district_data["_logistics_rail_network"] = norm_rn
    bundle.sources.append(str(rn_file))
    for st_id, st_rec in norm_rn["stations"].items():
        for rec in entities_to_asset_records(st_rec.get("entities") or [], owner="ai", module_id=str(st_id)):
            bundle.assets[rec.asset_id] = rec
    for seg_id, seg_rec in norm_rn["segments"].items():
        for rec in entities_to_asset_records(seg_rec.get("entities") or [], owner="ai", module_id=str(seg_id)):
            bundle.assets[rec.asset_id] = rec
    for tid, trec in norm_rn["trains"].items():
        if trec.get("activated") is False:
            hk = DeferredHook(
                hook_id=f"rail_network:{tid}:spawn_train",
                on="station_built",
                action="spawn_train_and_schedule",
                params={
                    "train_id": str(tid),
                    "kind": "network",
                    "mode": str(trec.get("pending_mode") or "ghost"),
                },
            )
            bundle.hooks[hk.hook_id] = hk


def _import_engineer_swarm(bundle: LegacyMigrationBundle, sw_file: Path) -> None:
    raw_sw = _read_json_safe(sw_file)
    if not isinstance(raw_sw, dict) or not raw_sw:
        return
    raw_engs = raw_sw.get("engineers")
    if isinstance(raw_engs, dict):
        entries = list(raw_engs.values())
    elif isinstance(raw_engs, list):
        entries = list(raw_engs)
    else:
        return
    imported = 0
    for item in entries:
        if not isinstance(item, dict):
            continue
        eid = str(item.get("id") or "").strip()
        role = str(item.get("role") or "").strip().lower()
        if not eid or role not in VALID_ROLES:
            continue
        area_raw = item.get("area")
        area_val: tuple[float, float, float, float] | None = None
        if isinstance(area_raw, (list, tuple)) and len(area_raw) == 4:
            try:
                area_val = (float(area_raw[0]), float(area_raw[1]), float(area_raw[2]), float(area_raw[3]))
            except (TypeError, ValueError):
                area_val = None
        home_raw = item.get("home")
        home_val: tuple[float, float] | None = None
        if isinstance(home_raw, (list, tuple)) and len(home_raw) == 2:
            try:
                home_val = (float(home_raw[0]), float(home_raw[1]))
            except (TypeError, ValueError):
                home_val = None
        spec = EngineerSpec(
            id=eid,
            role=role,  # type: ignore[arg-type]
            task=str(item.get("task") or ""),
            zone=str(item.get("zone") or ""),
            area=area_val,
            surface=str(item.get("surface") or bundle.surface),
            name=str(item.get("name") or ""),
            active=bool(item.get("active", True)),
            home=home_val,
            display_name=str(item.get("display_name") or ""),
        )
        bundle.swarm.engineers[eid] = spec
        imported += 1
    if imported > 0:
        bundle.swarm.player_authorized = True
        bundle.sources.append(str(sw_file))


def collect_legacy_surface(state_root: Path, surface: str) -> LegacyMigrationBundle | None:
    """从旧版目录布局收集单个表面的全部有效历史数据；无任何有效旧存档时返回 None。"""
    surf = (surface or DEFAULT_SURFACE).strip() or DEFAULT_SURFACE
    sdir = legacy_surface_dir(state_root, surf)
    if not sdir.is_dir():
        return None

    bundle = LegacyMigrationBundle(surface=surf, planet=canonical_planet(surf))

    # 1. main 总线（位于表面目录根）
    _import_bus_dir(bundle, sdir, DEFAULT_BUS_ID)

    # 2. 命名总线（位于 <surface_dir>/buses/<bus_id>/）
    buses_dir = sdir / "buses"
    if buses_dir.is_dir():
        for sub in sorted(buses_dir.iterdir(), key=lambda p: p.name):
            if not sub.is_dir():
                continue
            try:
                bid = sanitize_bus_id(sub.name)
            except ValueError:
                continue
            if bid == DEFAULT_BUS_ID:
                continue
            _import_bus_dir(bundle, sub, bid)

    # 3. 表面级铁路干线网与多虚拟工程师花名册
    _import_rail_network(bundle, sdir / "rail_network.json")
    _import_engineer_swarm(bundle, sdir / "engineer_swarm.json")

    if not bundle.sources:
        return None

    if "bus-main" in bundle.districts:
        bundle.active_district = "bus-main"
    elif bundle.districts:
        bundle.active_district = next(iter(sorted(bundle.districts)))
    return bundle
