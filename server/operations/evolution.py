"""L7 存量演进事务服务（EvolutionService / EvolutionProposal）：原地升级、插件、插件塔、余气与限速器同步。

核心公理设计解耦（公理一）：
- L7 绝不直接绕过账本改实体，而是先产出强类型 `EvolutionProposal`；
- 前置校验 L3 `PowerLedger`：若含新增/升级负载超过 95% 装机安全线，自动前置补电 `ExecUnit`（`prerequisite_power_plan`）；
- 前置校验 L3 `FlowLedger`：凡升级/插件/插件塔抬高了机器满速（> 1.15 × 合同速率）且具备电路能力，自动同步 `FlowContract`
  并附带 `meter_recalibrations` 限速器补装/改参步骤，杜绝上游抢光共享车道；
- 前置校验 L3 `AssetLedger`：严格仅作用于 AI 归属资产（C1 玩家零破坏）。
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel, Field

from server.core.utils import CommandError
from server.geometry.bus_layout import BusManager, BusState
from server.geometry.templates.base import N, POLES, Entity, Tile, make
from server.geometry.templates.beacon import _pole_covers, _wire_ok, beacon_covers, beacons_covering, entity_effect
from server.logistics.base import is_tile_in_boxes
from server.operations.base import ensure_operations_context
from server.perception.capability import CapabilityProfile
from server.rules.gamedata import BEACON, BEACON_KW, BEACON_REACH, BEACON_SLOTS, Effect, GameData
from server.world import (
    METER_OVERCAPACITY_RATIO,
    ExecUnit,
    FlowContract,
    WorldSnapshot,
    WorldStore,
    WorldTransaction,
)


class EvolutionProposal(BaseModel):
    """存量演进事务提案（由 L7 EvolutionService 生成并经 L3 账本校验后交 L8 ExecutionEngine 原子执行）。"""

    proposal_id: str
    kind: Literal["upgrade_tier", "install_modules", "add_beacons", "add_gas_sink", "sync_meters"]
    target_modules: list[str] = Field(default_factory=list)
    delta_power_mw: float = 0.0
    can_use_circuit_meters: bool | None = None
    prerequisite_power_plan: list[ExecUnit] = Field(default_factory=list)
    contract_updates: list[FlowContract] = Field(default_factory=list)
    meter_recalibrations: list[ExecUnit] = Field(default_factory=list)
    entity_ops: list[ExecUnit] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    def all_exec_units(self) -> list[ExecUnit]:
        """按安全执行顺序展开：前置补电 -> 实体改造 -> 限速器同步重调。"""
        return list(self.prerequisite_power_plan) + list(self.entity_ops) + list(self.meter_recalibrations)


class EvolutionService:
    """合同驱动的存量工厂演进服务（所有升级/插件/插件塔均须经 PowerLedger + FlowLedger + AssetLedger 校验）。"""

    def __init__(self, store: WorldStore) -> None:
        self.store = store

    def build_proposal(
        self,
        surface: str,
        *,
        proposal_id: str,
        kind: Literal["upgrade_tier", "install_modules", "add_beacons", "add_gas_sink", "sync_meters"],
        target_modules: list[str],
        delta_power_mw: float,
        new_capacities: dict[str, float] | None = None,
        entity_ops: list[ExecUnit] | None = None,
        capability: CapabilityProfile | None = None,
        power_source: str = "auto",
        target_asset_ids: list[str] | None = None,
        target_tiles: Iterable[Tile] | None = None,
        human_margin: int | None = None,
        allow_cold_start: bool = False,
    ) -> EvolutionProposal:
        snap = self.store.snapshot(surface)

        # 1. C1 玩家资产零破坏校验（同时覆盖 AssetRecord、player_tiles、spatial.human_tiles、[NO_AI] 与实时 human_margin）
        tiles_list = list(target_tiles or ())
        if target_asset_ids or tiles_list:
            eff_margin = max(2, snap.spatial.human_margin, int(human_margin or 2))
            snap.asset_ledger().assert_ai_ownership_only(
                target_asset_ids=target_asset_ids or (),
                target_tiles=tiles_list,
                extra_human_tiles=snap.spatial.human_tiles,
                no_ai_boxes=snap.spatial.no_ai_boxes,
                human_margin=eff_margin,
            )

        # 2. PowerLedger 95% 裕度校验 -> 超限时自动前置补电 ExecUnit（显式允许冷启动且账本零装机时不生成虚假补电步）
        prereq_power: list[ExecUnit] = []
        warnings: list[str] = []
        cold_zero = allow_cold_start and snap.power_ledger().total_capacity_mw("main") <= 1e-9
        deficit_mw = 0.0 if cold_zero else snap.power_ledger().deficit_for_delta_mw(delta_power_mw)
        if deficit_mw > 1e-6:
            prereq_power.append(
                ExecUnit(
                    unit_id=f"{proposal_id}:prereq_power",
                    kind="build_entities",
                    label=f"前置补电 +{deficit_mw:.2f} MW（演进 {kind} 需新增 {delta_power_mw:.2f} MW）",
                    params={"action": "build_power", "target_mw": round(deficit_mw * 1.15, 2), "power_source": power_source},
                    barrier=capability.requires_step_sync_barrier if capability else True,
                    assigned_role="builder",
                )
            )
            warnings.append(
                f"电网裕度不足：新增 {delta_power_mw:.2f} MW 将超出 95% 装机线，已自动前置补电 +{deficit_mw:.2f} MW"
            )

        # 3. FlowLedger 合同同步校验 -> 仅针对 supply 产能合同，满速 > 1.15 × 合同速率时自动附带限速器重调
        meters_ok = capability.can_use_circuit_meters if capability is not None else snap.flow.can_use_circuit_meters
        contract_updates: list[FlowContract] = []
        meter_ops: list[ExecUnit] = []
        cap_map = new_capacities or {}
        for cid, c in snap.flow.contracts.items():
            if c.direction != "supply":
                continue
            if c.producer_module not in target_modules and cid not in cap_map:
                continue
            new_cap = float(cap_map.get(cid, cap_map.get(c.producer_module, c.machine_capacity)))
            eff_contract_rate = min(c.contract_rate, new_cap) if new_cap >= 0 else c.contract_rate
            needs_meter = meters_ok and eff_contract_rate > 0 and new_cap > METER_OVERCAPACITY_RATIO * eff_contract_rate
            updated = c.model_copy(
                update={
                    "contract_rate": eff_contract_rate,
                    "machine_capacity": new_cap,
                    "meter_enforced": bool(c.meter_enforced or needs_meter),
                }
            )
            contract_updates.append(updated)
            if needs_meter and not c.meter_enforced:
                meter_ops.append(
                    ExecUnit(
                        unit_id=f"{proposal_id}:meter:{c.producer_module}",
                        kind="build_entities",
                        label=f"同步限速器：{c.producer_module} ({c.item} 限速 {eff_contract_rate:.2f}/s，新满速 {new_cap:.2f}/s)",
                        params={
                            "action": "recalibrate_meter",
                            "module_id": c.producer_module,
                            "item": c.item,
                            "contract_rate": eff_contract_rate,
                        },
                        barrier=capability.requires_step_sync_barrier if capability else False,
                        assigned_role="builder",
                    )
                )

        return EvolutionProposal(
            proposal_id=proposal_id,
            kind=kind,
            target_modules=list(target_modules),
            delta_power_mw=round(delta_power_mw, 4),
            can_use_circuit_meters=capability.can_use_circuit_meters if capability is not None else None,
            prerequisite_power_plan=prereq_power,
            contract_updates=contract_updates,
            meter_recalibrations=meter_ops,
            entity_ops=list(entity_ops or []),
            warnings=warnings,
        )

    def commit_proposal(self, surface: str, proposal: EvolutionProposal) -> WorldSnapshot | None:
        """将已校验的演进提案原子提交进 WorldStore（自动带上 has_prerequisite_power_step 与电路能力标志）。"""
        snap = self.store.snapshot(surface)
        if proposal.delta_power_mw <= 0 and not proposal.contract_updates:
            return None
        tx = WorldTransaction(
            description=f"evolution:{proposal.kind}:{proposal.proposal_id}",
            upsert_contracts=proposal.contract_updates,
            can_use_circuit_meters=proposal.can_use_circuit_meters,
            upsert_loads_mw={f"evo:{proposal.proposal_id}": max(0.0, proposal.delta_power_mw)} if proposal.delta_power_mw > 0 else {},
            has_prerequisite_power_step=bool(proposal.prerequisite_power_plan),
        )
        # 若账本当前尚无装机记录且未附前置补电步（如离线/未报 power_budget 的模拟环境），放行冷启动记账
        if snap.power_ledger().total_capacity_mw("main") == 0 and not proposal.prerequisite_power_plan:
            tx.allow_cold_start = True
        return self.store.commit(tx, surface=surface)


def plan_retrofit_beacons(c: Any, recipes: list[str] | None = None, max_beacons: int = 40,
                          max_per_machine: int = 4, extra_blocked: set[Tile] | None = None, *,
                          bus_state: BusState | None = None) -> dict[str, Any]:
    """在已建总线模块（含总线外模块）周围的 3×3 空位上贪心挑插件塔位置，并给已有低档插件塔升级插件。

    避开：水/悬崖/玩家建筑及 human_margin、[NO_AI]、所有已建实体（总线/管线/采矿送料）、端口外预留格、
    固定边界总线车道+走廊带、东侧槽位预留区，以及槽位间隙最西一列。
    返回：{placements: [(mod_id, beacon_ent, pole_ent|None)...], upgrades: [dict...], groups: dict, bom: dict, delta_kw: float}。
    """
    ctx = ensure_operations_context(c)
    st = bus_state if bus_state is not None else ctx.bus_state()
    if st is None:
        raise CommandError("还没建总线，先调用 init_main_bus")
    data = ctx.data
    avail = sorted(m for m in data.modules if ctx.tech.recipe_enabled(m))
    bmods = data.pick_beacon_modules(avail, "speed")
    if not bmods:
        return {"nothing": True, "reason": "还没有解锁速度插件配方（先研究 speed-module）"}
    smod = bmods[0]
    smod_tier = data.modules[smod].tier

    all_mods = list(st.modules) + list(st.detached)
    # 目标机器：(所属模块 id, Entity)
    targets: list[tuple[str, Entity]] = []
    existing_beacons: list[tuple[str, Entity]] = []
    for mr in all_mods:
        is_quota = bool(mr.info.get("quota"))
        for e in mr.entities:
            if e.name == BEACON:
                existing_beacons.append((mr.id, e))
            elif data.machine_of(e.name) is not None and data.can_beacon(e.name):
                key = e.recipe or e.smelts or ""
                if recipes:
                    if key not in recipes and e.name not in recipes:
                        continue
                elif e.role == "gas-sink" or is_quota:
                    # 默认全厂扫描不给炼油块的余气烧除化工厂和按件数做完即停的定额产线插插件塔（白烧 480 kW 恒定电）
                    continue
                targets.append((mr.id, e))

    # 已有插件塔槽位未满或装着低档速度插件的，顺手补满/升级
    upgrades: list[dict[str, Any]] = []
    bom: dict[str, int] = {}
    beacon_mods_now: list[Entity] = []
    for mid, b in existing_beacons:
        cur = list(b.modules or [])
        need_up = len(cur) < BEACON_SLOTS
        ok = True
        for m in cur:
            if not m:
                need_up = True
            elif m in data.modules and data.modules[m].category == "speed" and data.modules[m].tier < smod_tier:
                need_up = True
            elif m != smod:
                ok = False
                break
        if ok and need_up:
            cx, cy = b.center()
            upgrades.append({"n": BEACON, "x": cx, "y": cy, "mo": list(bmods), "fill": True, "mod_id": mid})
            for i in range(BEACON_SLOTS):
                if i >= len(cur) or cur[i] != smod:
                    bom[smod] = bom.get(smod, 0) + 1
            beacon_mods_now.append(b.model_copy(update={"modules": list(bmods)}))
        else:
            beacon_mods_now.append(b)

    if not targets or max_beacons <= 0:
        return {"nothing": not upgrades, "placements": [], "upgrades": upgrades, "groups": {},
                "bom": dict(sorted(bom.items())), "delta_kw": 0.0, "beacon_module": smod,
                "reason": "" if upgrades else "没有可受插件塔加成的 AI 机器"}

    # 按模块聚类外包框分片扫描地图，避免总线几千格长时把中间大片无关空地整张扫进来
    pad = BEACON_REACH + 7
    boxes: list[list[int]] = []
    by_mod: dict[str, list[Entity]] = {}
    for mid, e in targets:
        by_mod.setdefault(mid, []).append(e)
    for ents_m in by_mod.values():
        b0 = [min(e.x for e in ents_m) - pad, min(e.y for e in ents_m) - pad,
              max(e.x + e.w for e in ents_m) + pad, max(e.y + e.h for e in ents_m) + pad]
        for bx in boxes:
            if b0[0] <= bx[2] + 32 and bx[0] <= b0[2] + 32 and b0[1] <= bx[3] + 32 and bx[1] <= b0[3] + 32:
                bx[0], bx[1], bx[2], bx[3] = min(bx[0], b0[0]), min(bx[1], b0[1]), max(bx[2], b0[2]), max(bx[3], b0[3])
                break
        else:
            boxes.append(b0)

    world = list(ctx.world_entities(st))
    port_tiles: set[Tile] = {
        t
        for m in all_mods
        for p in m.ports
        for t in (p.tile, p.outside())
    }
    blocked: set[Tile] = ({t for e in world for t in e.tiles()}
                          | port_tiles
                          | ctx.port_reserve(st)
                          | set(extra_blocked or set()))
    _, no_ai = ctx.zones()
    scanned_boxes: list[tuple[int, int, int, int]] = []
    for bx0, by0, bx1, by1 in boxes:
        grid = ctx.scan_grid(bx0, by0, bx1, by1)
        scanned_boxes.append((bx0, by0, bx1, by1))
        blocked |= grid.blocked_tiles(ctx.s_margin())
        for l, u, r, b in no_ai:
            x_lo, x_hi = max(bx0, int(math.floor(l))), min(bx1, int(math.ceil(r)))
            y_lo, y_hi = max(by0, int(math.floor(u))), min(by1, int(math.ceil(b)))
            for y in range(y_lo, y_hi):
                for x in range(x_lo, x_hi):
                    if is_tile_in_boxes((x, y), [(l, u, r, b)]):
                        blocked.add((x, y))

    # 总线禁区：只读 L3 SpatialRegistry 固定边界（车道+走廊带、东侧固定领地内未来槽位）
    keep_boxes = ctx.district_keepout_boxes()
    mods_sorted = sorted(st.modules, key=lambda m: m.x)
    cross_cols = {a.x + a.width for a, b in zip(mods_sorted, mods_sorted[1:]) if b.x > a.x + a.width}
    cross_cols |= {cr.col for cr in st.crossings}

    def tile_ok(t: Tile) -> bool:
        if t in blocked or t[0] in cross_cols:
            return False
        if not any(bx0 <= t[0] < bx1 and by0 <= t[1] < by1 for bx0, by0, bx1, by1 in scanned_boxes):
            return False
        return not any(a <= t[0] < cc and b <= t[1] < d for a, b, cc, d in keep_boxes)

    # 预建 (bx, by) -> 盖住的目标机器下标列表（每台机器只给周围 ~81 个候选格投票，O(机器数) 而不是 O(候选×机器)）
    cand_hits: dict[Tile, list[int]] = {}
    for idx_t, (_, m) in enumerate(targets):
        for bx in range(m.x - BEACON_REACH - 2, m.x + m.w + BEACON_REACH):
            for by in range(m.y - BEACON_REACH - 2, m.y + m.h + BEACON_REACH):
                cand_hits.setdefault((bx, by), []).append(idx_t)
    valid_cands = [
        pos for pos in sorted(cand_hits)
        if all(tile_ok((pos[0] + dx, pos[1] + dy)) for dx in range(3) for dy in range(3))
    ]

    # 供电与接线只认总线状态里的电线杆（与 bm.validate 同一集合；采矿/管线的外部杆留在 blocked 里避碰，不当供电锚点）
    bus_ents = BusManager(st, data).full_layout(st).entities
    poles: list[Entity] = [e for e in bus_ents if e.name in POLES and e.name in data.poles and e.role != "robonet"]
    pole_name = ctx.tech.best("pole", data)
    pw, ph = data.size_of(pole_name)
    max_wire = int(math.ceil(data.poles[pole_name].wire_distance)) + 2
    CELL = 16
    pole_cells: dict[tuple[int, int], list[Entity]] = {}
    powered_already: set[Tile] = set()
    for p in poles:
        pcx, pcy = p.center()
        pole_cells.setdefault((int(pcx) // CELL, int(pcy) // CELL), []).append(p)
        sd = data.poles[p.name].supply_distance
        x_lo, x_hi = int(math.floor(pcx - sd)) - 2, int(math.ceil(pcx + sd))
        y_lo, y_hi = int(math.floor(pcy - sd)) - 2, int(math.ceil(pcy + sd))
        for bx in range(x_lo, x_hi + 1):
            for by in range(y_lo, y_hi + 1):
                if (bx, by) in cand_hits and _pole_covers(p, (bx, by, bx + 3, by + 3), data):
                    powered_already.add((bx, by))

    def near_poles(px: int, py: int) -> list[Entity]:
        cx, cy = int(px) // CELL, int(py) // CELL
        span = max_wire // CELL + 1
        out: list[Entity] = []
        for dx in range(-span, span + 1):
            for dy in range(-span, span + 1):
                out.extend(pole_cells.get((cx + dx, cy + dy), ()))
        return out

    def find_pole_for(bx: int, by: int, occ_extra: set[Tile]) -> tuple[bool, Entity | None]:
        if (bx, by) in powered_already:
            return True, None
        bbox = (bx, by, bx + 3, by + 3)
        if any(_pole_covers(p, bbox, data) for p in poles[len(poles) - len(placements):]):
            return True, None
        beacon_tiles = {(bx + dx, by + dy) for dx in range(3) for dy in range(3)}
        ring: list[Tile] = []
        for px in range(bx - pw - 2, bx + 5):
            for py in range(by - ph - 2, by + 5):
                ptiles = {(px + dx, py + dy) for dx in range(pw) for dy in range(ph)}
                if ptiles & beacon_tiles or ptiles & occ_extra or not all(tile_ok(t) for t in ptiles):
                    continue
                ring.append((px, py))
        ring.sort(key=lambda t: (math.hypot(t[0] + pw / 2 - (bx + 1.5), t[1] + ph / 2 - (by + 1.5)), t))
        for px, py in ring:
            p = make(data, pole_name, px, py, N, role="beacon-power")
            if _pole_covers(p, bbox, data) and any(_wire_ok(p, q, data) for q in near_poles(px, py)):
                return True, p
        return False, None

    # 记录每台目标机器当前已有的插件塔列表与当前效果（增量更新，只重算刚被新塔盖住的那几台）
    mach_bmods: list[list[list[str]]] = [beacons_covering(e, beacon_mods_now, data) for _, e in targets]
    before_eff = [
        data.effect(e.modules, e.name, e.recipe or e.smelts, beacon_modules=mach_bmods[i] or None, beacons=len(mach_bmods[i]))
        for i, (_, e) in enumerate(targets)
    ]
    cur_eff = list(before_eff)
    cur_beacons: list[Entity] = list(beacon_mods_now)
    placements: list[tuple[str, Entity, Entity | None]] = []
    occ_added: set[Tile] = set()

    for _ in range(max_beacons):
        best_gain = 0.0
        best_choice: tuple[Tile, str, Entity | None, list[int]] | None = None
        for bx, by in valid_cands:
            btiles = {(bx + dx, by + dy) for dx in range(3) for dy in range(3)}
            if btiles & occ_added:
                continue
            hit = cand_hits[(bx, by)]
            active_hit = [i for i in hit if len(mach_bmods[i]) < max_per_machine]
            if not active_hit:
                continue
            gain = 0.0
            for i in hit:
                _, m = targets[i]
                ef0 = cur_eff[i]
                nb1 = mach_bmods[i] + [list(bmods)]
                ef1 = data.effect(m.modules, m.name, m.recipe or m.smelts, beacon_modules=nb1, beacons=len(nb1))
                ms = data.machine_of(m.name)
                gain += (ms.speed if ms is not None else 1.0) * (ef1.speed_mult - ef0.speed_mult) * ef1.out_mult
            # 先按上限过滤：不比当前最优更高的候选根本不用去找补杆位置
            if gain < 0.05 or gain <= best_gain + 1e-9:
                continue
            ok_p, extra_p = find_pole_for(bx, by, occ_added)
            if not ok_p:
                continue
            score = gain - (0.01 if extra_p is not None else 0.0)
            if score > best_gain + 1e-9:
                best_gain = score
                owner_mid = targets[active_hit[0]][0]
                best_choice = ((bx, by), owner_mid, extra_p, hit)
        if best_choice is None:
            break
        (bx, by), owner_mid, extra_p, hit = best_choice
        b_ent = make(data, BEACON, bx, by, N, modules=list(bmods), role="beacon")
        placements.append((owner_mid, b_ent, extra_p))
        cur_beacons.append(b_ent)
        for i in hit:
            _, m = targets[i]
            mach_bmods[i].append(list(bmods))
            cur_eff[i] = data.effect(m.modules, m.name, m.recipe or m.smelts, beacon_modules=mach_bmods[i], beacons=len(mach_bmods[i]))
        occ_added |= set(b_ent.tiles())
        bom[BEACON] = bom.get(BEACON, 0) + 1
        bom[smod] = bom.get(smod, 0) + BEACON_SLOTS
        if extra_p is not None:
            poles.append(extra_p)
            pcx, pcy = extra_p.center()
            pole_cells.setdefault((int(pcx) // CELL, int(pcy) // CELL), []).append(extra_p)
            occ_added |= set(extra_p.tiles())
            bom[pole_name] = bom.get(pole_name, 0) + 1

    if not placements and not upgrades:
        return {"nothing": True, "placements": [], "upgrades": [], "groups": {}, "bom": {}, "delta_kw": 0.0,
                "beacon_module": smod, "reason": "目标机器周围没有放得下 3×3 插件塔并接得上电的空位（或已达每台上限）"}

    # 统计各配方组前后的平均速度和总耗电增量
    after_eff = [entity_effect(e, cur_beacons, data) for _, e in targets]
    delta_kw = len(placements) * BEACON_KW
    groups: dict[str, dict[str, Any]] = {}
    for i, (_, e) in enumerate(targets):
        m = data.machine_of(e.name)
        ef0, ef1 = before_eff[i], after_eff[i]
        if m is not None and m.energy == "electric" and m.power_w:
            delta_kw += m.power_w * (ef1.power_mult - ef0.power_mult) / 1000
        key = f"{e.recipe or e.smelts or e.name}|{e.name}"
        grp = groups.setdefault(key, {"machines": 0, "covered": 0, "beacons_sum": 0, "sm0": 0.0, "sm1": 0.0})
        grp["machines"] += 1
        bc = len(beacons_covering(e, cur_beacons, data))
        if bc > 0:
            grp["covered"] += 1
            grp["beacons_sum"] += bc
        grp["sm0"] += ef0.speed_mult
        grp["sm1"] += ef1.speed_mult

    report: dict[str, Any] = {}
    for k, g_info in sorted(groups.items()):
        if g_info["sm1"] <= g_info["sm0"] + 1e-6:
            continue
        n_m = g_info["machines"]
        report[k] = {
            "machines": n_m,
            "covered": g_info["covered"],
            "avg_beacons": round(g_info["beacons_sum"] / max(1, g_info["covered"]), 2),
            "speed_x": round(g_info["sm1"] / max(1e-9, g_info["sm0"]), 3),
            "gain": f"{g_info['sm1'] / max(1e-9, g_info['sm0']) - 1:+.0%}",
        }

    return {
        "nothing": False,
        "placements": placements,
        "upgrades": upgrades,
        "groups": report,
        "bom": dict(sorted(bom.items())),
        "delta_kw": round(delta_kw, 1),
        "beacon_module": smod,
    }
