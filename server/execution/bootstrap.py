"""真·零开局（燃烧时代自举）状态机：无补给包、无预解锁科技、allow_cheats=False，空手从 0 发展到稳定电力与全自动红瓶产线。

两阶段渐进式自举：
- Phase A (`stage="power"`):
  空手出生（0 物品、0 箱子、0 科技）→ 手挖石头搓石炉 + 手挖煤/铁 → 烧出第一批铁板 → 搓热能采矿机 →
  建 4 机热能挖煤互怼圈（0 电力永续产煤）+ 热矿机直插石炉（炼铁/炼铜）+ 热矿机进木箱（采石）→
  巡回加煤掏板，原生触发解锁 `electronics`（10 铜板）与 `steam-power`（50 铁板）→
  手搓抽水泵/锅炉/蒸汽机/管道/烧煤臂/黄带/小电线杆 → 岸边建蒸汽电站 + 煤矿建 0 电自供煤热能煤矿 +
  铺纯地面黄带（不依赖地下带）直连锅炉 + 手动给煤矿热矿机和锅炉加煤点火 → 稳定通电（默认 4 锅炉 / 8 蒸汽机 = 7.2 MW）。

- Phase B (`stage="red_science"`):
  承接 Phase A 已通电电网 → 手搓 2 座研究中心并拉杆并网 → 触发解锁 `automation-science-pack` →
  手搓并手动喂 55 瓶红瓶实机研究 `automation` / `logistics` / `electric-mining-drill` →
  初始化主总线并将 Phase A 蒸汽电站并入总线电网 → 建极简通电开荒小商业街（1 型组装机量产齿轮/铜线）+
  总线旁 AI 建材储备箱 → 巡回烧板 + 组装机 + 手搓备齐红瓶产线真实建材（0 作弊）→
  移交 `Commander.plan_production` + `execute_plan(build_mode="character")` 实走铺设全自动红瓶产线与研究中心链
  （缺料自动回燃烧村补搓并 `job_resume`）→ 排一项实机科技验证全自动红瓶产出并推进研究。
"""

from __future__ import annotations

import logging
import math
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, fields
from typing import TYPE_CHECKING, Any

from server.core.utils import Box, CommandError
from server.perception.scanner import FREE, SITE_FREE, Grid
from server.rules.gamedata import GameData, lua_list
from server.world import DistrictLease, WorldStore, WorldTransaction
from server.geometry.routers.belt_router import RouteError, Router
from server.geometry.templates.base import E, Entity, Layout, N, OPPOSITE, S, Tile, W, add, make
from server.geometry.templates.burner import (
    build_burner_chest_row,
    build_burner_coal_loop,
    build_burner_coal_mine,
    build_burner_smelt_row,
    build_starter_labs,
    build_starter_mall,
    rotate_burner_layout,
)
from server.geometry.templates.utilities import SteamSpec, build_steam_power

if TYPE_CHECKING:
    from server.logistics.base import LogisticsHost as Commander

log = logging.getLogger("fai.bootstrap")

BASE_RAW_ITEMS = frozenset({
    "iron-plate", "copper-plate", "stone", "wood", "coal", "stone-brick", "steel-plate",
})


def recipe_output_per_craft(item: str, data: GameData) -> float:
    r = data.recipes.get(item)
    if r is None:
        return 1.0
    out = sum(p.amount for p in r.products if p.name == item)
    return out if out > 0 else 1.0


def raw_material_cost(want: dict[str, int], data: GameData, have: dict[str, int] | None = None,
                      stop: frozenset[str] | set[str] = frozenset()) -> dict[str, int]:
    """把目标建筑/物品清单递归展开为最底层的手搓原料需求（iron-plate / copper-plate / stone / wood / coal）。

    若传入 have（当前背包 + 储备箱库存），会先扣减已有成品与中间品，避免重复冶炼和重复手搓。
    stop 里的物品不往下展开、当原料报出来（建材街造的建材：去成品箱取，不手搓）。
    """
    pool: dict[str, int] = {k: max(0, int(v)) for k, v in (have or {}).items()}
    raw: dict[str, int] = {}

    def need_item(name: str, qty: int, depth: int = 0) -> None:
        if qty <= 0:
            return
        avail = pool.get(name, 0)
        if avail > 0:
            use = min(avail, qty)
            pool[name] = avail - use
            qty -= use
        if qty <= 0:
            return
        r = data.recipes.get(name)
        if depth > 10 or name in BASE_RAW_ITEMS or name in stop or r is None or "crafting" not in r.categories:
            raw[name] = raw.get(name, 0) + qty
            return
        per = recipe_output_per_craft(name, data)
        crafts = math.ceil(qty / per - 1e-9)
        surplus = int(round(crafts * per)) - qty
        if surplus > 0:
            pool[name] = pool.get(name, 0) + surplus
        for ing in r.ingredients:
            if ing.type == "item":
                need_item(ing.name, math.ceil(ing.amount * crafts - 1e-9), depth + 1)

    for item, qty in sorted(want.items()):
        need_item(item, int(qty))
    return {k: v for k, v in sorted(raw.items()) if v > 0}


def _recipe_depth(item: str, data: GameData, seen: frozenset[str] = frozenset()) -> int:
    """计算手搓配方的依赖深度：复合建筑（如 steam-engine / boiler / lab）深度高，基础件（pipe / belt）深度低。"""
    if item in BASE_RAW_ITEMS or item in seen:
        return 0
    r = data.recipes.get(item)
    if r is None or "crafting" not in r.categories:
        return 0
    nxt = seen | {item}
    subs = [_recipe_depth(ing.name, data, nxt) for ing in r.ingredients if ing.type == "item"]
    return 1 + (max(subs) if subs else 0)


def craft_order(want: dict[str, int], data: GameData) -> list[tuple[str, int]]:
    """按依赖深度降序排手搓顺序：先搓复合建筑（如蒸汽机/锅炉/实验室），最后搓被其消耗的基础件（管道/石炉/传送带），
    防止后搓的复合建筑把前面刚搓好留着建的管道/传送带吃掉。"""
    items = [(k, int(v)) for k, v in want.items() if int(v) > 0]
    items.sort(key=lambda kv: (-_recipe_depth(kv[0], data), kv[0]))
    return items


def layout_bom(lay: Layout) -> dict[str, int]:
    c: Counter[str] = Counter()
    for e in lay.entities:
        c[e.name] += 1
    return dict(sorted(c.items()))


@dataclass
class BootstrapState:
    coal_loop_center: tuple[float, float] | None = None
    iron_center: tuple[float, float] | None = None
    copper_center: tuple[float, float] | None = None
    stone_center: tuple[float, float] | None = None
    hand_furnaces_center: tuple[float, float] | None = None
    power_pump: tuple[int, int] | None = None
    power_poles: list[Tile] = field(default_factory=list)
    power_center: tuple[float, float] | None = None
    coal_mine_center: tuple[float, float] | None = None
    coal_belt_len: int = 0
    lab_center: tuple[float, float] | None = None
    mall_in_pos: dict[str, tuple[float, float]] = field(default_factory=dict)
    mall_out_pos: dict[str, tuple[float, float]] = field(default_factory=dict)
    depot_chests: list[tuple[float, float]] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    power_done: bool = False
    power_result: dict[str, Any] = field(default_factory=dict)
    depot_fail_tick: int | None = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> BootstrapState:
        """从世界账本读回（JSON 把元组存成了列表，这里还原成元组）。"""
        def tup(v: Any) -> Any:
            return tuple(v) if isinstance(v, list) else v

        known = {f.name for f in fields(cls)}
        kw = {k: v for k, v in raw.items() if k in known}
        for k in ("coal_loop_center", "iron_center", "copper_center", "stone_center", "hand_furnaces_center",
                  "power_pump", "power_center", "coal_mine_center", "lab_center"):
            if kw.get(k) is not None:
                kw[k] = tup(kw[k])
        kw["power_poles"] = [tup(p) for p in kw.get("power_poles") or []]
        kw["depot_chests"] = [tup(p) for p in kw.get("depot_chests") or []]
        kw["mall_in_pos"] = {k: tup(v) for k, v in (kw.get("mall_in_pos") or {}).items()}
        kw["mall_out_pos"] = {k: tup(v) for k, v in (kw.get("mall_out_pos") or {}).items()}
        return cls(**kw)


BOOTSTRAP_DATA_KEY = "bootstrap"

# 背包腾地方：空格少于这么多就把囤货存进储备箱；每样留这么多在身上（2026-11-27 第 5 局：收板把背包塞满，
# 铜板 3103、石头 924、木头 750、石炉 139，角色卡在手搓上、所有施工停摆）
ROOM_MIN_SLOTS = 6
DEPOT_EXTRA_CHESTS = 6     # 储备箱满了一次新搭几个木箱（每个 16 格）
CHEST_SLOTS = {"wooden-chest": 16, "iron-chest": 32, "steel-chest": 48}
# 种子作坊（2026-11-28 用户定）：箱子喂料的小作坊，角色把板子放进输入箱、组装机造建材；不要长带、几乎不手搓
# 施工常用建材全套：作坊是角色喂料、永远能开工的；只造传送带和机械臂的话，采矿机/地下带要等总线建材街，
# 而总线建材街要铁板 → 铁板要采矿 → 采矿要采矿机，转成一个圈（实机 2026-11-28）。只建配方已解锁的工位
WORKSHOP_RECIPES = ["copper-cable", "iron-gear-wheel", "electronic-circuit", "transport-belt", "inserter",
                    "fast-inserter", "underground-belt", "electric-mining-drill", "small-electric-pole",
                    "stone-furnace", "assembling-machine-1"]
WORKSHOP_RAW = ("iron-plate", "copper-plate", "stone", "wood")
WORKSHOP_BATCH = 25        # 每次给一个工位补够这么多次配方的原料
WORKSHOP_WAIT_GAME_S = 20
HARVEST_MIN_STACK = 30     # 熔炉出口至少堆这么多板子才优先去收（堵住的炉子），都不够才收零星的  # 喂完一轮等这么多游戏秒让组装机干活（不然取料循环空转刷日志）
MALL_WAIT_GAME_S = 600     # 建材街成品不够时最多等这么多游戏秒（4 倍速约 2.5 分钟），再不够就报缺料、不手搓
DEPOT_MIN_FREE = 4         # 重选储备箱时，箱子至少还空这么多格才用
DEPOT_RETRY_TICKS = 5 * 3600   # 补搭储备箱失败后 5 游戏分钟内不再试（对比实验 2026-11-27：失败后每 26 秒重试一次，
                               # 每次都在游戏里留下一个卡住的施工任务）
COLLECT_CAP = {"copper-plate": 800, "iron-plate": 2000}   # 照料燃烧村时身上超过这么多就不再收这种板
SURPLUS_KEEP: dict[str, int] = {
    "copper-plate": 400, "iron-plate": 400, "stone": 100, "wood": 100, "stone-furnace": 10,
    "iron-ore": 50, "copper-ore": 50, "coal": 200, "burner-mining-drill": 4, "stone-brick": 100,
    "small-electric-pole": 50, "wooden-chest": 4,
}


class ZeroBootstrapper:
    """无作弊真·零开局执行器：完全基于 character 模式与真实挖矿/炼板/手搓/加煤/建造。"""

    def __init__(self, cmd: Commander, *, poll_s: float = 0.15, step_timeout_s: float = 360.0) -> None:
        self.c = cmd
        self.b = cmd.bridge
        self.d = cmd.data
        self.poll_s = poll_s
        self.step_timeout_s = step_timeout_s
        # 每次工具调用都会新建执行器：从世界账本读回上一次的自举进度（各开荒点坐标、电站是否已建），
        # 否则 stage='red_science' 会把已建好的 Phase A 电站再建一遍（2026-11-27 实机第 2 局）
        self.st = self._load_state()

    # ---- 自举进度持久化（世界账本 district_data["bootstrap"]） ----

    def _load_state(self) -> BootstrapState:
        try:
            raw = self.c.store.snapshot(self.c.s.surface).district_data.get(BOOTSTRAP_DATA_KEY)
        except Exception:  # noqa: BLE001 - 测试替身或尚无账本
            return BootstrapState()
        if not isinstance(raw, dict) or not raw:
            return BootstrapState()
        try:
            return BootstrapState.from_json(raw)
        except (TypeError, ValueError) as ex:
            log.warning("自举进度读回失败，重新开始：%s", ex)
            return BootstrapState()

    def _checkpoint(self) -> None:
        try:
            self.c.store.commit(
                WorldTransaction(description="bootstrap_checkpoint",
                                 district_data_updates={BOOTSTRAP_DATA_KEY: self.st.to_json()}),
                surface=self.c.s.surface,
            )
        except Exception as ex:  # noqa: BLE001 - 落盘失败不打断开荒
            log.warning("自举进度落盘失败：%s", ex)

    # ---- 基础代理与感知 ----

    def _log(self, msg: str) -> None:
        log.info("[bootstrap] %s", msg)
        self.st.events.append(msg)

    def _tick(self) -> int:
        r = self.b.call("ping") or {}
        return int(r.get("tick") or 0)

    def _sleep_game_seconds(self, game_s: float, max_real_s: float = 60.0) -> None:
        """按游戏内真实 tick 等待指定游戏秒数（兼容任意 game.speed）。"""
        t0 = self._tick()
        target = t0 + int(math.ceil(game_s * 60))
        deadline = time.monotonic() + max_real_s
        while time.monotonic() < deadline:
            if self._tick() >= target:
                return
            time.sleep(min(self.poll_s, 0.25))

    def _inv_raw(self) -> dict[str, Any]:
        return self.c.control_agent("inventory") or {}

    def _inv(self) -> dict[str, int]:
        raw = self._inv_raw().get("items") or {}
        return {str(k): int(v) for k, v in raw.items() if int(v) > 0}

    def _agent_status(self) -> dict[str, Any]:
        return self.c.control_agent("status") or {}

    def _wait_idle(self, timeout_s: float | None = None) -> dict[str, Any]:
        deadline = time.monotonic() + (timeout_s or self.step_timeout_s)
        while time.monotonic() < deadline:
            st = self._agent_status()
            state = str(st.get("state") or "")
            queue = int(st.get("queue") or 0)
            if state == "DEAD":
                raise CommandError("AI 工程师在自举过程中阵亡")
            if state == "IDLE" and queue == 0:
                return st
            time.sleep(self.poll_s)
        raise CommandError(f"等待 AI 工程师空闲超时（{timeout_s or self.step_timeout_s:.0f}s）：{self._agent_status()}")

    def _act(self, action: str, params: dict[str, Any] | None = None, timeout_s: float | None = None) -> dict[str, Any]:
        self.c.control_agent(action, params or {})
        return self._wait_idle(timeout_s=timeout_s)

    def _depot_inventory(self) -> dict[str, int]:
        """汇总所有已建 AI 储备箱内的建材库存。"""
        if not self.st.depot_chests:
            return {}
        tot: Counter[str] = Counter()
        for cx, cy in self.st.depot_chests:
            res = self.b.call("inspect_entities", {
                "position": {"x": cx, "y": cy}, "radius": 1.2,
                "names": ["iron-chest", "wooden-chest", "steel-chest"],
                "surface": self.c.s.surface,
            }) or {}
            for e in lua_list(res.get("entities")):
                for k, v in (e.get("chest") or {}).items():
                    tot[str(k)] += int(v)
        return dict(tot)

    def _cluster(self, resource: str, center: tuple[float, float] = (0.0, 0.0), radius: int = 256) -> dict[str, Any]:
        res = self.b.call("scan_resources", {
            "center": {"x": center[0], "y": center[1]},
            "radius": radius,
            "names": [resource],
            "limit": 8,
            "surface": self.c.s.surface,
        }) or {}
        cls = lua_list(res.get("clusters"))
        if not cls:
            res = self.b.call("scan_resources", {
                "center": {"x": center[0], "y": center[1]},
                "radius": 512,
                "names": [resource],
                "limit": 8,
                "surface": self.c.s.surface,
            }) or {}
            cls = lua_list(res.get("clusters"))
        if not cls:
            raise CommandError(f"附近 512 格内找不到 {resource} 矿区")
        return cls[0]

    def _mine_to(self, resource: str, target_count: int, center: tuple[float, float] | None = None) -> None:
        """手挖指定资源直到背包达到 target_count。"""
        have = self._inv().get(resource, 0)
        if have >= target_count:
            return
        if center is None:
            cl = self._cluster(resource)
            center = (float(cl["center"]["x"]), float(cl["center"]["y"]))
        for _ in range(4):
            have = self._inv().get(resource, 0)
            if have >= target_count:
                return
            need = target_count - have
            self._act("mine", {
                "resource": resource,
                "position": {"x": center[0], "y": center[1]},
                "radius": 48,
                "count": need + 2,
                "until_item": resource,
                "until_count": target_count,
            })
        if self._inv().get(resource, 0) < target_count:
            raise CommandError(f"手挖 {resource} 未能攒够 {target_count}（当前 {self._inv().get(resource, 0)}）")

    def _chop_wood_to(self, target_wood: int, around: tuple[float, float] | None = None) -> None:
        """砍树攒木头直到背包达到 target_wood。"""
        for _ in range(6):
            have = self._inv().get("wood", 0)
            if have >= target_wood:
                return
            pos = around
            if pos is None:
                st = self._agent_status().get("pos") or {"x": 0.0, "y": 0.0}
                pos = (float(st["x"]), float(st["y"]))
            trees = max(1, math.ceil((target_wood - have) / 4))
            self._act("mine", {
                "entity_type": "tree",
                "position": {"x": pos[0], "y": pos[1]},
                "radius": 96,
                "count": trees + 1,
                "until_item": "wood",
                "until_count": target_wood,
            })
            if self._inv().get("wood", 0) >= target_wood:
                return
            # 扩大搜树半径
            self._act("mine", {
                "entity_type": "tree",
                "position": {"x": pos[0], "y": pos[1]},
                "radius": 200,
                "count": trees + 2,
                "until_item": "wood",
                "until_count": target_wood,
            })

    def _craft_to(self, item: str, target_count: int) -> int:
        """手搓指定物品直到背包拥有至少 target_count 件（分批手搓，每次最多 40 次配方）。"""
        per = recipe_output_per_craft(item, self.d)
        crafted_total = 0
        for _ in range(30):
            have = self._inv().get(item, 0)
            if have >= target_count:
                return crafted_total
            crafts = math.ceil((target_count - have) / per - 1e-9)
            batch = min(crafts, 40)
            before = have
            self._act("craft", {"recipe": item, "count": batch, "allow_partial": True})
            after = self._inv().get(item, 0)
            gained = max(0, after - before)
            crafted_total += gained
            if gained == 0:
                break
        if crafted_total:
            self._log(f"手搓 {item} {crafted_total} 件")
        return crafted_total

    def _craft_items(self, want: dict[str, int]) -> None:
        """确保背包持有 want 中要求的每种成品数量（先搓复合建筑，后搓基础件，避免成品被后续手搓吃掉）。"""
        for item, qty in craft_order(want, self.d):
            have = self._inv().get(item, 0)
            if have < qty:
                self._craft_to(item, qty)

    # ---- 选址与建造 ----

    def _ore_tiles(self, cluster: dict[str, Any], resource: str) -> tuple[set[Tile], set[Tile]]:
        bx0, by0, bx1, by1 = [int(v) for v in cluster["box"]]
        area = [[bx0 - 4, by0 - 4], [bx1 + 4, by1 + 4]]
        raw_all = lua_list((self.b.call("resource_entities", {
            "area": area, "limit": 2000, "surface": self.c.s.surface,
        }) or {}).get("entities"))
        want_tiles: set[Tile] = set()
        other_tiles: set[Tile] = set()
        for e in raw_all:
            t = (math.floor(float(e["x"])), math.floor(float(e["y"])))
            if e["name"] == resource:
                want_tiles.add(t)
            else:
                other_tiles.add(t)
        return want_tiles, other_tiles

    def _check_place(self, lay: Layout, mode: str = "character") -> bool:
        pre = self.b.call("check_placement", {
            "entities": self.c._specs(lay.entities),
            "mode": mode,
            "surface": self.c.s.surface,
        }) or {}
        return int((pre.get("preflight") or {}).get("conflict", 0)) == 0

    def _find_ore_placement(self, resource: str, base_lay: Layout, *,
                            near: tuple[float, float] = (0.0, 0.0),
                            rotations: tuple[int, ...] = (0, 1, 2, 3),
                            require_pure_ore: bool = True,
                            avoid: set[Tile] | None = None,
                            prefer_target: tuple[float, float] | None = None) -> Layout:
        """在指定矿区上寻找所有热矿机均覆盖 >=2 格目标矿且 0 冲突的紧凑落点。"""
        cl = self._cluster(resource, center=near)
        want_tiles, other_tiles = self._ore_tiles(cl, resource)
        if not want_tiles:
            raise CommandError(f"{resource} 矿区未扫描到矿格")
        xs = [t[0] for t in want_tiles]
        ys = [t[1] for t in want_tiles]
        x0, x1 = min(xs) - 8, max(xs) + 8
        y0, y1 = min(ys) - 8, max(ys) + 8
        g = self.c.scan_grid(x0, y0, x1 + 1, y1 + 1)
        avoid_set = avoid or set()
        ref = prefer_target or (float(cl["center"]["x"]), float(cl["center"]["y"]))

        cands: list[tuple[float, Layout]] = []
        for k in rotations:
            rot = rotate_burner_layout(base_lay, k)
            drills = [e for e in rot.entities if e.name == "burner-mining-drill"]
            # 以第一台热矿机锚点对齐矿格（步长 2 格提速搜索）
            d0 = drills[0]
            bx0, by0, bx1, by1 = rot.bbox()
            seen_shift: set[Tile] = set()
            for ox, oy in want_tiles:
                sx, sy = ox - d0.x, oy - d0.y
                # 稍微对齐 2 格网格以减少冗余候选，同时保留首格
                key = (sx, sy)
                if key in seen_shift:
                    continue
                seen_shift.add(key)
                if sx + bx0 < x0 or sx + bx1 > x1 or sy + by0 < y0 or sy + by1 > y1:
                    continue
                ok = True
                ore_score = 0
                for e in rot.entities:
                    for tx, ty in e.tiles():
                        wt = (tx + sx, ty + sy)
                        if wt in avoid_set or g.at(wt) not in FREE:
                            ok = False
                            break
                    if not ok:
                        break
                    if e.name == "burner-mining-drill":
                        dtiles = [(tx + sx, ty + sy) for tx, ty in e.tiles()]
                        if require_pure_ore and any(wt in other_tiles for wt in dtiles):
                            ok = False
                            break
                        hit = sum(1 for wt in dtiles if wt in want_tiles)
                        if hit < 2:
                            ok = False
                            break
                        ore_score += hit
                if not ok:
                    continue
                moved = rot.moved(sx, sy)
                mx0, my0, mx1, my1 = moved.bbox()
                cx, cy = (mx0 + mx1) / 2.0, (my0 + my1) / 2.0
                score = math.hypot(cx - ref[0], cy - ref[1]) - 0.1 * ore_score
                cands.append((score, moved))
        cands.sort(key=lambda pair: pair[0])
        tried = 0
        for _, cand in cands:
            tried += 1
            if self._check_place(cand):
                return cand
            if tried >= 25:
                break
        raise CommandError(f"在 {resource} 矿区上放不下 {base_lay.name}（尝试 {tried}/{len(cands)} 个候选）")

    def _find_clear_placement(self, base_lay: Layout, center: tuple[float, float], radius: int = 36,
                              avoid: set[Tile] | None = None, step: int = 2) -> Layout:
        """在 center 附近空地（不压矿、不撞水/建筑）找到 0 冲突落点。"""
        cx, cy = int(round(center[0])), int(round(center[1]))
        w, h = base_lay.size()
        pad = radius + max(w, h) + 4
        g = self.c.scan_grid(cx - pad, cy - pad, cx + pad, cy + pad)
        avoid_set = avoid or set()
        bx0, by0, _, _ = base_lay.bbox()
        cands: list[tuple[float, int, int]] = []
        for dy in range(-radius, radius + 1, step):
            for dx in range(-radius, radius + 1, step):
                sx, sy = cx + dx - bx0, cy + dy - by0
                ok = True
                for e in base_lay.entities:
                    for tx, ty in e.tiles():
                        wt = (tx + sx, ty + sy)
                        if wt in avoid_set or g.at(wt) not in SITE_FREE:
                            ok = False
                            break
                    if not ok:
                        break
                if ok:
                    cands.append((math.hypot(dx, dy), sx, sy))
        cands.sort(key=lambda item: item[0])
        for _, sx, sy in cands[:30]:
            cand = base_lay.moved(sx, sy)
            if self._check_place(cand):
                return cand
        raise CommandError(f"{center} 附近 {radius} 格内找不到 {base_lay.name} 的空地")

    def _build_layout(self, lay: Layout, label: str, *, auto_supply_missing: bool = True,
                      cancel_on_fail: bool = False) -> dict[str, Any]:
        """用 character 模式实走建造布局；若中途缺料则自动回燃烧村取板手搓并恢复，绝不作弊。"""
        sub = self.b.call("build", {
            "entities": self.c._specs(lay.entities),
            "mode": "character",
            "label": label,
            "atomic": True,
            "surface": self.c.s.surface,
        }) or {}
        if not sub.get("accepted"):
            raise CommandError(f"提交建造 {label} 失败：{sub}")
        jid = sub.get("job")
        if jid is None:
            self._wait_idle()
            return sub
        jid = int(jid)
        for attempt in range(8):
            st = self.c._wait_job(jid, timeout_s=self.step_timeout_s)
            state = str(st.get("state") or "")
            if state in ("done", "done_with_conflicts"):
                self._wait_idle()
                return st
            if state == "blocked" and auto_supply_missing:
                missing = {str(k): int(v) for k, v in (st.get("missing") or {}).items() if int(v) > 0}
                if not missing:
                    raise CommandError(f"施工任务 {label}（#{jid}）阻塞但未报告缺料：{st}")
                self._log(f"施工 {label} 缺料 {missing}（第 {attempt + 1} 次自动补搓）")
                self._wait_idle()
                self._acquire_and_craft(missing)
                self.b.call("job_resume", {"id": jid})
                continue
            if cancel_on_fail:
                self._cancel_job(jid)
            raise CommandError(f"施工任务 {label}（#{jid}）异常结束：{st}")
        if cancel_on_fail:
            self._cancel_job(jid)
        raise CommandError(f"施工任务 {label}（#{jid}）补料重试超限")

    def _cancel_job(self, jid: int) -> None:
        try:
            self.b.call("job_cancel", {"id": jid})
        except Exception as ex:  # noqa: BLE001 - 任务可能已结束
            log.debug("取消施工任务 #%s 失败：%s", jid, ex)

    # ---- 燃烧村照料（取煤、续煤、掏板、攒料） ----

    def _gather_coal(self, min_coal: int = 50) -> None:
        if self._inv().get("coal", 0) >= min_coal:
            return
        if self.st.coal_loop_center is not None:
            cx, cy = self.st.coal_loop_center
            self._act("collect", {
                "position": {"x": cx, "y": cy},
                "radius": 12,
                "entity_names": ["burner-mining-drill"],
                "slot": "fuel",
                "keep_min": 5,
                "items": {"coal": max(min_coal, 80)},
            })
        if self._inv().get("coal", 0) < min_coal:
            self._mine_to("coal", min_coal, center=self.st.coal_loop_center)

    def _tend_village_once(self, need: dict[str, int] | None = None) -> None:
        """巡回一次燃烧村：从煤圈掏煤 → 给铁/铜/石热矿机与石炉补煤 → 掏出全部铁板/铜板/石头。"""
        self._gather_coal(min_coal=60)
        for site in (self.st.iron_center, self.st.copper_center, self.st.stone_center, self.st.hand_furnaces_center):
            if site is None:
                continue
            if self._inv().get("coal", 0) < 20:
                self._gather_coal(min_coal=60)
            self._act("refuel", {
                "position": {"x": site[0], "y": site[1]},
                "radius": 18,
                "min": 6,
                "amount": 14,
                "fuel": "coal",
                "entity_names": ["burner-mining-drill", "stone-furnace"],
            })
        inv_now = self._inv()
        # 板子够多就先不收（第 5 局铜板囤到 3000 多块塞满背包）；正缺的量比上限大时按缺的量收；炉子出口满了只是暂停，不丢东西
        caps = {k: max(v, int((need or {}).get(k, 0))) for k, v in COLLECT_CAP.items()}
        for site in (self.st.iron_center, self.st.copper_center, self.st.hand_furnaces_center):
            if site is None:
                continue
            if site == self.st.copper_center and inv_now.get("copper-plate", 0) > caps["copper-plate"]:
                continue
            if site == self.st.iron_center and inv_now.get("iron-plate", 0) > caps["iron-plate"]:
                continue
            args: dict[str, Any] = {
                "position": {"x": site[0], "y": site[1]},
                "radius": 18,
                "entity_names": ["stone-furnace"],
                "slot": "output",
            }
            if site == self.st.hand_furnaces_center:
                # 手动炼板那排炉子铁铜都烧，以前不受上限约束（对比实验 2026-11-27：身上囤了 3400 铜板）；
                # items 是“收到身上有这么多为止”，其余产物（钢、砖）不限
                args["items"] = {"iron-plate": caps["iron-plate"], "copper-plate": caps["copper-plate"],
                                 "steel-plate": True, "stone-brick": True}
            self._act("collect", args)
        if self.st.stone_center is not None and self._inv().get("stone", 0) < 200:
            # 石头够用就不再整箱收（第 5 局：每次照料都收，背包里囤到 1879 个石头占了 38 格）
            sx, sy = self.st.stone_center
            self._act("collect", {
                "position": {"x": sx, "y": sy},
                "radius": 14,
                "entity_names": ["wooden-chest", "iron-chest"],
                "slot": "output",
            })
        # 若阶段 B 已建开荒小商业街，顺便从输出箱收取齿轮/铜线，并给进料箱补充闲余金属板
        for recipe, pos in self.st.mall_out_pos.items():
            self._act("collect", {
                "position": {"x": pos[0], "y": pos[1]},
                "radius": 2.0,
                "entity_names": ["iron-chest", "wooden-chest"],
                "slot": "output",
            })

    def _feed_mall(self, iron_for_gears: int = 0, copper_for_cables: int = 0) -> None:
        inv = self._inv()
        if iron_for_gears > 0 and "iron-gear-wheel" in self.st.mall_in_pos and inv.get("iron-plate", 0) >= 20:
            px, py = self.st.mall_in_pos["iron-gear-wheel"]
            amt = min(iron_for_gears, inv["iron-plate"])
            if amt > 0:
                self._act("put", {
                    "position": {"x": px, "y": py},
                    "entity_name": "iron-chest",
                    "slot": "chest",
                    "items": {"iron-plate": amt},
                })
        inv = self._inv()
        if copper_for_cables > 0 and "copper-cable" in self.st.mall_in_pos and inv.get("copper-plate", 0) >= 10:
            px, py = self.st.mall_in_pos["copper-cable"]
            amt = min(copper_for_cables, inv["copper-plate"])
            if amt > 0:
                self._act("put", {
                    "position": {"x": px, "y": py},
                    "entity_name": "iron-chest",
                    "slot": "chest",
                    "items": {"copper-plate": amt},
                })

    def _ensure_raw_materials(self, need: dict[str, int], *, max_rounds: int = 80,
                              wait_game_s: float = 12.0, include_depot: bool = False) -> None:
        """循环照料燃烧村（及砍树/挖石）直到背包满足全部底层原料需求。"""
        for rnd in range(max_rounds):
            if rnd % 4 == 3:
                self._make_room(need)   # 收板会把背包越塞越满
            inv = self._inv()
            if include_depot:
                dep = self._depot_inventory()
                for k, v in dep.items():
                    inv[k] = inv.get(k, 0) + v
            deficit = {k: v - inv.get(k, 0) for k, v in need.items() if v > inv.get(k, 0)}
            if not deficit:
                return
            if deficit.get("wood", 0) > 0:
                self._chop_wood_to(need["wood"])
            if deficit.get("stone", 0) > 0 and self.st.stone_center is None:
                self._mine_to("stone", need["stone"])
            if deficit.get("coal", 0) > 0:
                self._gather_coal(min_coal=need["coal"])
            if any(deficit.get(x, 0) > 0 for x in ("iron-plate", "copper-plate", "stone")):
                self._tend_village_once(need)
                # 再检一次，还没够就等石炉烧一会儿
                inv2 = self._inv()
                if include_depot:
                    dep = self._depot_inventory()
                    for k, v in dep.items():
                        inv2[k] = inv2.get(k, 0) + v
                still = {k: v - inv2.get(k, 0) for k, v in need.items() if v > inv2.get(k, 0)}
                if not still:
                    return
                if still.get("stone", 0) > 0 and self.st.stone_center is None:
                    self._mine_to("stone", need["stone"])
                self._sleep_game_seconds(wait_game_s)
        inv = self._inv()
        missing = {k: v - inv.get(k, 0) for k, v in need.items() if v > inv.get(k, 0)}
        raise CommandError(f"燃烧村攒料超时，仍缺：{missing}")

    def _acquire_and_craft(self, want: dict[str, int], allow_hand: bool = False) -> None:
        """给定要多造/持有的目标物品清单，自动算原料缺口 → 照料燃烧村攒板 → 手搓齐备。
        有总线建材街时，建材街造的东西（含手搓别的东西要用到的）一律去成品箱取、不够就等，不手搓。
        allow_hand=True（只给建种子作坊用：它是产线的起点）：成品箱里现成有的先拿、不等货，剩下的手搓
        （实机 2026-11-28：补建作坊新工位要 6 台组装机，组装机登记成了建材街产品，等不到货又不许手搓，死锁）。"""
        self._make_room(want)
        stock = self._mall_stock()
        if stock and allow_hand:
            self._take_available(want, stock)
        elif stock:
            inv = self._inv()
            mall_need = {k: v for k, v in want.items() if k in stock}
            rest = {k: v for k, v in want.items() if k not in stock}
            if rest:
                # 手搓别的东西要用到的建材街物品（如快速机械臂要机械臂）也从成品箱取：要持有的量先从背包里扣出来，
                # 做别的东西另外要的量叠加上去
                spare = {k: max(0, n - mall_need.get(k, 0)) for k, n in inv.items()}
                for k, v in raw_material_cost(rest, self.d, have=spare, stop=frozenset(stock)).items():
                    if k in stock:
                        mall_need[k] = max(mall_need.get(k, 0), inv.get(k, 0)) + v
            if mall_need:
                self._take_from_mall(mall_need, stock)
            want = rest
            if not want:
                return
        inv = self._inv()
        raw_need = raw_material_cost(want, self.d, have=inv)
        # raw_need 已经是扣掉现有库存后的净缺口，加上当前背包已有量得到目标总量
        target_raw = {k: inv.get(k, 0) + v for k, v in raw_need.items()}
        if target_raw:
            self._ensure_raw_materials(target_raw)
        # 目标持有量 = 当前背包量与 want 的大值（调用方传入的是本批所需总数或缺失增量）
        self._craft_items(want)

    def _mall_stock(self) -> dict[str, list[tuple[float, float]]]:
        """建好了的建材街成品箱（物品 → 箱子坐标）；账本里有但游戏里还没建出来的箱子不算（建材街自己施工时还得手搓）。"""
        get = getattr(self.c, "mall_stock", None)
        if get is None:
            return {}
        try:
            ledger = get() or {}
        except Exception as ex:  # noqa: BLE001 - 查不到就当没有建材街，照旧手搓
            log.warning("查建材街失败：%s", ex)
            return {}
        out: dict[str, list[tuple[float, float]]] = {}
        for item, spots in ledger.items():
            for x, y in spots:
                got = self.b.call("inspect_entities", {
                    "position": {"x": x, "y": y}, "radius": 0.6, "names": list(CHEST_SLOTS),
                    "surface": self.c.s.surface,
                }) or {}
                if lua_list(got.get("entities")):
                    out.setdefault(item, []).append((x, y))
        if out:
            self._mod_auto_craft_off()
        return out

    def _mod_auto_craft_off(self) -> None:
        """有建材街以后关掉 Mod 施工任务的自动手搓：缺料一律交回这里按规则处理（建材街物品取箱子/等产线，其余手搓）。
        实机 2026-11-28：Mod 的 auto_craft 见背包里有铁板就让角色手搓了 7 台采矿机，绕过“建材不手搓”。每个进程只发一次。"""
        if getattr(self.c, "_fai_auto_craft_off", False):
            return
        try:
            self.b.call("set_config", {"auto_craft": False})
            try:
                setattr(self.c, "_fai_auto_craft_off", True)
            except AttributeError:
                pass
            self._log("已有建材街：关闭 Mod 施工自动手搓")
        except Exception as ex:  # noqa: BLE001 - 老版本 Mod 没这个配置项就算了
            log.warning("关闭 Mod 自动手搓失败：%s", ex)

    def build_workshop(self, recipes: list[str] | None = None) -> dict[str, Any]:
        """种子作坊：在研究所/电站旁建箱子喂料的小作坊工位（输入箱 → 机械臂 → 组装机 → 机械臂 → 输出箱），接上电网。
        已有的工位不重建。作坊自己的几台组装机、机械臂、箱子手搓（这是唯一需要手搓的一次）。"""
        tech = getattr(self.c, "tech", None)
        want = [r for r in (recipes or WORKSHOP_RECIPES) if r in self.d.recipes
                and (tech is None or tech.recipe_enabled(r))]
        missing = [r for r in want if r not in self.st.mall_in_pos]
        if not missing:
            return {"ok": True, "stations": dict(self.st.mall_out_pos), "note": "作坊工位都已建好"}
        lay = build_starter_mall(missing, data=self.d)
        anchor = self.st.lab_center or self.st.power_center or (0.0, 0.0)
        placed = self._find_clear_placement(lay, anchor, radius=48)
        self._acquire_and_craft(layout_bom(placed), allow_hand=True)
        self._build_layout(placed, "seed-workshop")
        mall_pole = next((e.x, e.y) for e in placed.entities if e.name in self.d.poles)
        grid = self._nearest_grid_pole(mall_pole, {t for e in placed.entities for t in e.tiles()})
        if grid is not None and math.hypot(grid[0] - mall_pole[0], grid[1] - mall_pole[1]) > 6:
            self._wire_poles_between(grid, mall_pole, "seed-workshop-wire")
        ins = [e for e in placed.entities if e.role == "mall_in"]
        outs = [e for e in placed.entities if e.role == "mall_out"]
        for idx, rn in enumerate(missing):
            self.st.mall_in_pos[rn] = ins[idx].center()
            self.st.mall_out_pos[rn] = outs[idx].center()
        self._checkpoint()
        self._mod_auto_craft_off()
        self._log(f"种子作坊建好：{missing}")
        return {"ok": True, "built": missing, "stations": dict(self.st.mall_out_pos)}

    def _nearest_grid_pole(self, near: tuple[float, float], exclude: set[Tile]) -> Tile | None:
        """离 near 最近的通电电线杆（账本里的电站杆子优先，没有就在 64 格内找 AI 建的小电线杆）。"""
        cands = [p for p in self.st.power_poles if p not in exclude]
        if not cands:
            got = self.b.call("inspect_entities", {
                "position": {"x": near[0], "y": near[1]}, "radius": 64, "names": ["small-electric-pole"],
                "ai_only": True, "surface": self.c.s.surface,
            }) or {}
            cands = [(math.floor(float(e["x"])), math.floor(float(e["y"]))) for e in lua_list(got.get("entities"))]
            cands = [p for p in cands if p not in exclude]
        if not cands:
            return None
        return min(cands, key=lambda p: math.hypot(p[0] - near[0], p[1] - near[1]))

    def _workshop_chain(self, items: set[str], stations: list[str]) -> list[str]:
        """造 items 要用到的作坊工位（含上游中间品工位），按 WORKSHOP_RECIPES 顺序。"""
        need: set[str] = set()
        todo = [i for i in items if i in stations]
        while todo:
            rn = todo.pop()
            if rn in need:
                continue
            need.add(rn)
            todo += [ing.name for ing in self.d.recipes[rn].ingredients if ing.type == "item" and ing.name in stations]
        return [r for r in stations if r in need]

    def _harvest_plates(self, need: dict[str, int]) -> None:
        """从 AI 建的熔炉出口收板子（总线冶炼模块下游堵着时出口堆满板子），离作坊近的先收；need 是要持有到多少。"""
        center = self.st.lab_center or self.st.power_center or (0.0, 0.0)
        got = self.b.call("inspect_entities", {
            "position": {"x": center[0], "y": center[1]}, "radius": 300,
            "names": ["stone-furnace", "steel-furnace", "electric-furnace"], "ai_only": True, "limit": 500,
            "surface": self.c.s.surface,
        }) or {}
        furn = lua_list(got.get("entities"))
        for item, target in need.items():
            have = self._inv().get(item, 0)
            if have >= target:
                continue
            # 出口堆得多的先收（出口满了说明下游没在拿，收走不跟产线抢料；只剩零星几块的多半正被机械臂取走）
            stocked = [(int((e.get("output") or {}).get(item, 0)), float(e["x"]), float(e["y"])) for e in furn]
            rich = [t for t in stocked if t[0] >= HARVEST_MIN_STACK]
            pool = rich or [t for t in stocked if t[0] > 0]
            spots = [(x, y) for _, x, y in sorted(pool, key=lambda t: (-t[0], math.hypot(t[1] - center[0], t[2] - center[1])))]
            done: list[tuple[float, float]] = []
            for x, y in spots:
                if any(math.hypot(x - a, y - b) < 8 for a, b in done):
                    continue       # 同一片熔炉一次 8 格半径收过了
                done.append((x, y))
                self._act("collect", {"position": {"x": x, "y": y}, "radius": 8, "slot": "output", "ai_only": True,
                                      "entity_names": ["stone-furnace", "steel-furnace", "electric-furnace"],
                                      "items": {item: int(target)}})
                if self._inv().get(item, 0) >= target or len(done) >= 6:
                    break
            gained = self._inv().get(item, 0) - have
            if gained > 0:
                self._log(f"从 AI 熔炉出口收 {item} {gained} 块")

    def _tend_workshop(self, short: dict[str, int] | None = None) -> bool:
        """喂一轮作坊：收中间品（铜线/齿轮/电路板）→ 按工位配方把原料放进输入箱（放满一批为止）。
        short 给了就只喂造这些东西要用的工位（实机 2026-11-28：缺机械臂时齿轮全被传送带工位吃掉，机械臂工位一直缺齿轮）。
        板子不够先从 AI 熔炉出口收，再照料燃烧村。喂完等一会儿让组装机干活。没有作坊返回 False。"""
        st = self.st
        stations = [r for r in WORKSHOP_RECIPES if r in st.mall_in_pos]
        if not stations:
            return False
        if short:
            chain = self._workshop_chain(set(short), stations)
            stations = chain or stations
        used = {ing.name for r in stations for ing in self.d.recipes[r].ingredients if ing.type == "item"}
        for rn in [r for r in WORKSHOP_RECIPES if r in used]:
            if rn in st.mall_out_pos and rn in stations:
                x, y = st.mall_out_pos[rn]
                self._act("collect", {"position": {"x": x, "y": y}, "radius": 0.6, "entity_names": list(CHEST_SLOTS),
                                      "slot": "output", "items": {rn: 400}})
        plates: dict[str, int] = {}
        for rn in stations:
            for ing in self.d.recipes[rn].ingredients:
                if ing.type == "item" and ing.name in WORKSHOP_RAW:
                    plates[ing.name] = plates.get(ing.name, 0) + int(ing.amount * WORKSHOP_BATCH)
        inv = self._inv()
        lack = {k: v for k, v in plates.items() if inv.get(k, 0) < v}
        harvest = {k: max(v * 4, 200) for k, v in lack.items() if k in ("iron-plate", "copper-plate")}
        if harvest:
            self._harvest_plates(harvest)
            inv = self._inv()
            lack = {k: v for k, v in plates.items() if inv.get(k, 0) < v}
        if lack:
            try:
                self._ensure_raw_materials({k: max(inv.get(k, 0), v) for k, v in plates.items()}, max_rounds=6)
            except CommandError as ex:
                self._log(f"作坊板子不够：{ex}")
        for rn in stations:
            want = {ing.name: int(ing.amount * WORKSHOP_BATCH) for ing in self.d.recipes[rn].ingredients if ing.type == "item"}
            inv = self._inv()
            put = {k: min(v, inv.get(k, 0)) for k, v in want.items() if inv.get(k, 0) > 0}
            if put:
                x, y = st.mall_in_pos[rn]
                self._act("put", {"position": {"x": x, "y": y}, "slot": "chest", "items": put, "fill_to": True})
        self._sleep_game_seconds(WORKSHOP_WAIT_GAME_S)
        return True

    def _take_available(self, need: dict[str, int], stock: dict[str, list[tuple[float, float]]]) -> None:
        """成品箱里现成有的拿走（拿到 need 为止），不等货。"""
        for item, target in need.items():
            for x, y in stock.get(item, []):
                if self._inv().get(item, 0) >= target:
                    break
                self._act("collect", {"position": {"x": x, "y": y}, "radius": 0.6, "entity_names": list(CHEST_SLOTS),
                                      "slot": "output", "items": {item: int(target)}})

    def _take_from_mall(self, need: dict[str, int], stock: dict[str, list[tuple[float, float]]]) -> None:
        """need：每种建材要持有到多少。去成品箱取；不够就等产线出货（最多 MALL_WAIT_GAME_S 游戏秒），
        还不够就报错（不手搓：用户要求建材由产线造，2026-11-28）。"""
        deadline = self._tick() + int(MALL_WAIT_GAME_S * 60)
        while True:
            inv = self._inv()
            short = {k: v - inv.get(k, 0) for k, v in need.items() if v > inv.get(k, 0)}
            if not short:
                return
            for item in short:
                for x, y in stock.get(item, []):
                    self._act("collect", {
                        "position": {"x": x, "y": y}, "radius": 0.6, "entity_names": list(CHEST_SLOTS),
                        "slot": "output", "items": {item: int(need[item])},
                    })
                    if self._inv().get(item, 0) >= need[item]:
                        break
            inv = self._inv()
            short = {k: v - inv.get(k, 0) for k, v in need.items() if v > inv.get(k, 0)}
            if not short:
                self._log(f"从建材街取齐：{need}")
                return
            if self._tick() >= deadline:
                raise CommandError(f"建材街出货不够，还缺 {short}：建材不手搓，等产线出货后再续建"
                                   "（或给建材街加产量 / 先修好它缺的板子供应）")
            self._log(f"等建材街出货：还缺 {short}")
            if not self._tend_workshop(short):    # 有种子作坊就趁等货喂一轮料（只喂缺的东西那条链）
                self._sleep_game_seconds(30)

    def _acquire_delta_and_craft(self, delta: dict[str, int]) -> None:
        """额外多搓 delta 件物品（用于把物品存进储备箱或补建）。"""
        inv = self._inv()
        target = {k: inv.get(k, 0) + v for k, v in delta.items() if v > 0}
        if not target:
            return
        self._acquire_and_craft(target)

    # ---- Phase A：真·零开局 → 稳定电力 ----

    def _find_power_and_coal_plan(self, boilers: int, coal_drills: int) -> tuple[Layout, Layout, list[Entity]]:
        """联合选址：岸边蒸汽电站 + 0 电自供煤热能煤矿 + 100% 纯地面黄带（无地下带）连通。"""
        coal_cl = self._cluster("coal")
        cc = (float(coal_cl["center"]["x"]), float(coal_cl["center"]["y"]))
        shores: list[dict[str, Any]] = []
        seen_sh: set[Tile] = set()
        for probe in (cc, (0.0, 0.0)):
            wres = self.b.call("scan_water", {
                "center": {"x": probe[0], "y": probe[1]},
                "radius": 256,
                "limit": 12,
                "surface": self.c.s.surface,
            }) or {}
            for sh in lua_list(wres.get("shores")):
                k = (math.floor(float(sh["pos"]["x"])), math.floor(float(sh["pos"]["y"])))
                if k not in seen_sh:
                    seen_sh.add(k)
                    shores.append(sh)
        if not shores:
            raise CommandError("煤矿与出生点 256 格内都没有水源")

        plant_base = build_steam_power(SteamSpec(
            boilers=boilers,
            belt="transport-belt",
            inserter="burner-inserter",
            pole="small-electric-pole",
        ), self.d)
        mine_base = build_burner_coal_mine(drills=coal_drills, belt="transport-belt", data=self.d)

        reach = 30 + max(plant_base.size()) + 2
        plant_cands: list[Layout] = []
        for sh in shores[:8]:
            sx, sy = math.floor(float(sh["pos"]["x"])), math.floor(float(sh["pos"]["y"]))
            g = self.c.scan_grid(sx - reach, sy - reach, sx + reach, sy + reach)
            cands = sorted(
                (abs(dx) + abs(dy), sx + dx, sy + dy, d)
                for dy in range(-24, 25) for dx in range(-24, 25)
                for d in (N, E, S, W) if self.c._pump_ok(g, (sx + dx, sy + dy), d)
            )
            for _, px, py, d in cands:
                moved = self.c._power_block(plant_base, d, px, py)
                non_pump = [t for e in moved.entities if e.name != "offshore-pump" for t in e.tiles()]
                if any(g.at(t) not in SITE_FREE for t in non_pump):
                    continue
                if self._check_place(moved):
                    plant_cands.append(moved)
                    break
            if len(plant_cands) >= 4:
                break
        if not plant_cands:
            raise CommandError("所有候选取水岸边都放不下开局蒸汽电站")

        for plant_lay in plant_cands:
            fport = next(p for p in plant_lay.ports if p.kind == "in")
            goal = fport.outside()
            goal_dir = fport.d
            try:
                mine_lay = self._find_ore_placement(
                    "coal", mine_base, near=cc,
                    prefer_target=(float(goal[0]), float(goal[1])),
                )
            except CommandError:
                continue
            oport = next(p for p in mine_lay.ports if p.kind == "out")
            start = add(oport.tile, oport.d)
            d_in = oport.d
            # 计算寻路边界（覆盖电站 + 煤矿 + 40 格外扩）
            px0, py0, px1, py1 = plant_lay.bbox()
            mx0, my0, mx1, my1 = mine_lay.bbox()
            bx0 = min(px0, mx0, start[0], goal[0]) - 40
            by0 = min(py0, my0, start[1], goal[1]) - 40
            bx1 = max(px1, mx1, start[0], goal[0]) + 40
            by1 = max(py1, my1, start[1], goal[1]) + 40
            g = self.c.scan_grid(bx0, by0, bx1 + 1, by1 + 1)
            blocked = g.blocked_tiles(margin=0)
            obstacles = Layout(entities=list(plant_lay.entities) + list(mine_lay.entities))
            for e in obstacles.entities:
                blocked.update(e.tiles())
            blocked.discard(start)
            blocked.discard(goal)
            try:
                rres = Router(
                    self.d, "transport-belt", obstacles, (bx0, by0, bx1, by1),
                    blocked=blocked, allow_underground=False,
                ).route(start, d_in, goal, goal_dir)
            except RouteError:
                continue
            belt_lay = Layout(name="starter-coal-belt", entities=rres.entities)
            if self._check_place(belt_lay):
                return plant_lay, mine_lay, rres.entities
        raise CommandError("找不到岸边电站与自供煤热矿机之间的纯地面黄带连通方案")

    def bootstrap_to_power(self, *, boilers: int = 4, iron_pairs: int = 8, copper_pairs: int = 4,
                           stone_drills: int = 2, coal_drills: int = 4) -> dict[str, Any]:
        """Phase A：从完全空手 0 物资、0 科技、allow_cheats=False 自举到稳定蒸汽发电。"""
        # 1. 强制零作弊与 character 实走模式
        cfg_payload = {
            "build_mode": "character",
            "allow_cheats": False,
            "auto_craft": True,
            "auto_supply": True,
            "auto_refuel": False,
            "human_margin": 2,
        }
        if hasattr(self.c, "set_config"):
            self.c.set_config(cfg_payload)
        else:
            self.b.call("set_config", cfg_payload)
        self.c.refresh_game_data()
        # 召唤 AI 工程师（allow_cheats=False：主背包为 0，只带与 freeplay 玩家相同的手枪 + 10 弹匣）
        self.c.control_agent("spawn", {"x": 0, "y": 0, "name": "AI 开荒工程师"})
        start_inv = self._inv()
        start_tick = self._tick()
        if self.st.power_done or self.st.power_center is not None:
            resumed = self._resume_power(boilers)
            if resumed is not None:
                return resumed
        self._log(f"Phase A 启动：tick={start_tick}, 初始背包={start_inv}")

        # 2. 空手开局 → 手挖石头搓 2 座石炉 → 手挖煤/铁烧出第一批铁板
        if not self.c.tech.researched("steam-power"):
            self._log("A1: 空手挖石头/煤/铁矿，手搓首批 2 座石炉并手动烧铁")
            self._mine_to("stone", 10)
            self._craft_to("stone-furnace", 2)
            self._mine_to("coal", 16)
            self._mine_to("iron-ore", 24)

            iron_cl = self._cluster("iron-ore")
            ic = (float(iron_cl["center"]["x"]), float(iron_cl["center"]["y"]))
            f2 = Layout(name="hand-furnaces")
            f2.place(self.d, "stone-furnace", 0, 0, N, smelts="iron-plate")
            f2.place(self.d, "stone-furnace", 2, 0, N, smelts="iron-plate")
            f2_placed = self._find_clear_placement(f2, ic, radius=24)
            self._build_layout(f2_placed, "a1-hand-furnaces", auto_supply_missing=False)
            fx0, fy0, fx1, fy1 = f2_placed.bbox()
            self.st.hand_furnaces_center = ((fx0 + fx1) / 2.0, (fy0 + fy1) / 2.0)

            # 手动加煤 + 塞铁矿
            self._act("put", {
                "position": {"x": self.st.hand_furnaces_center[0], "y": self.st.hand_furnaces_center[1]},
                "radius": 6, "entity_name": "stone-furnace", "slot": "fuel",
                "items": {"coal": 6}, "fill_to": True,
            })
            self._act("put", {
                "position": {"x": self.st.hand_furnaces_center[0], "y": self.st.hand_furnaces_center[1]},
                "radius": 6, "entity_name": "stone-furnace", "slot": "input",
                "items": {"iron-ore": 12}, "fill_to": True,
            })
            # 等首批铁板烧熟（12 块 × 3.2s ≈ 38 游戏秒），顺便手挖 20 石头和 12 煤为热矿机备料
            self._mine_to("stone", 20)
            self._mine_to("coal", 20)
            for _ in range(15):
                self._act("collect", {
                    "position": {"x": self.st.hand_furnaces_center[0], "y": self.st.hand_furnaces_center[1]},
                    "radius": 8, "entity_names": ["stone-furnace"], "slot": "output",
                })
                if self._inv().get("iron-plate", 0) >= 20:
                    break
                self._sleep_game_seconds(6.0)
            if self._inv().get("iron-plate", 0) < 18:
                raise CommandError(f"首批石炉未能烧出足够铁板：{self._inv()}")

            # 3. 建 2 机热能挖煤互怼圈（0 电永续产煤！）
            self._log("A2: 手搓 2 台热能采矿机并建立无电挖煤互怼圈，手动加煤点火")
            self._craft_to("burner-mining-drill", 2)
            loop2 = self._find_ore_placement("coal", build_burner_coal_loop(2, self.d))
            self._build_layout(loop2, "a2-coal-loop-2", auto_supply_missing=False)
            lx0, ly0, lx1, ly1 = loop2.bbox()
            self.st.coal_loop_center = ((lx0 + lx1) / 2.0, (ly0 + ly1) / 2.0)
            self._gather_coal(min_coal=12)
            self._act("refuel", {
                "position": {"x": self.st.coal_loop_center[0], "y": self.st.coal_loop_center[1]},
                "radius": 8, "min": 4, "amount": 6, "fuel": "coal",
                "entity_names": ["burner-mining-drill"],
            })

            # 4. 第一波铁矿直插石炉（2 组）+ 石头采矿（2 台进木箱），迅速滚雪球
            self._log("A3: 滚雪球建造热矿机直插石炉群（铁 + 铜 + 石头），原生触发 electronics 与 steam-power")
            # 再烧一轮铁板以造 2 组铁矿直插（18 铁 + 20 石）
            if self._inv().get("iron-plate", 0) < 20:
                self._mine_to("iron-ore", 24)
                self._act("put", {
                    "position": {"x": self.st.hand_furnaces_center[0], "y": self.st.hand_furnaces_center[1]},
                    "radius": 6, "entity_name": "stone-furnace", "slot": "input",
                    "items": {"iron-ore": 12}, "fill_to": True,
                })
                self._gather_coal(min_coal=24)
                self._act("refuel", {
                    "position": {"x": self.st.hand_furnaces_center[0], "y": self.st.hand_furnaces_center[1]},
                    "radius": 8, "min": 5, "amount": 10, "fuel": "coal",
                })
                self._mine_to("stone", 25)
                for _ in range(15):
                    self._act("collect", {
                        "position": {"x": self.st.hand_furnaces_center[0], "y": self.st.hand_furnaces_center[1]},
                        "radius": 8, "entity_names": ["stone-furnace"], "slot": "output",
                    })
                    if self._inv().get("iron-plate", 0) >= 20:
                        break
                    self._sleep_game_seconds(6.0)

            wave1_iron = self._find_ore_placement("iron-ore", build_burner_smelt_row(2, "iron-ore", self.d))
            self._acquire_and_craft(layout_bom(wave1_iron))
            self._build_layout(wave1_iron, "a3-iron-wave1")
            ix0, iy0, ix1, iy1 = wave1_iron.bbox()
            self.st.iron_center = ((ix0 + ix1) / 2.0, (iy0 + iy1) / 2.0)
            self._tend_village_once()

            # 建石头热矿机→木箱（省去以后手动挖石头）
            if stone_drills > 0:
                stone_lay = self._find_ore_placement("stone", build_burner_chest_row(stone_drills, "stone", "wooden-chest", self.d))
                self._acquire_and_craft(layout_bom(stone_lay))
                self._build_layout(stone_lay, "a3-stone-drills")
                sx0, sy0, sx1, sy1 = stone_lay.bbox()
                self.st.stone_center = ((sx0 + sx1) / 2.0, (sy0 + sy1) / 2.0)
                self._tend_village_once()

            # 扩充第二波煤圈（再加 2 台热矿机互怼，共 4 台煤圈 = 0.85 煤/秒）
            loop2b = self._find_ore_placement("coal", build_burner_coal_loop(2, self.d), near=self.st.coal_loop_center)
            self._acquire_and_craft(layout_bom(loop2b))
            self._build_layout(loop2b, "a3-coal-loop-extra")
            self._gather_coal(min_coal=16)
            self._act("refuel", {
                "position": {"x": self.st.coal_loop_center[0], "y": self.st.coal_loop_center[1]},
                "radius": 24, "min": 4, "amount": 8, "fuel": "coal",
                "entity_names": ["burner-mining-drill"],
            })

            # 建铜矿直插石炉（触发 electronics: 10 铜板！）
            cop_lay = self._find_ore_placement("copper-ore", build_burner_smelt_row(copper_pairs, "copper-ore", self.d))
            self._acquire_and_craft(layout_bom(cop_lay))
            self._build_layout(cop_lay, "a3-copper-smelt")
            cx0, cy0, cx1, cy1 = cop_lay.bbox()
            self.st.copper_center = ((cx0 + cx1) / 2.0, (cy0 + cy1) / 2.0)
            self._tend_village_once()

            # 补齐剩余铁矿直插石炉（扩到总计 iron_pairs 组，加速铁板产出）
            extra_iron = max(0, iron_pairs - 2)
            if extra_iron > 0:
                wave2_iron = self._find_ore_placement(
                    "iron-ore", build_burner_smelt_row(extra_iron, "iron-ore", self.d),
                    near=self.st.iron_center,
                )
                self._acquire_and_craft(layout_bom(wave2_iron))
                self._build_layout(wave2_iron, "a3-iron-wave2")
                self._tend_village_once()

            # 等待原生触发解锁 electronics（10 铜板）与 steam-power（50 铁板）
            for _ in range(30):
                self.c.refresh_game_data()
                if self.c.tech.researched("electronics") and self.c.tech.researched("steam-power"):
                    break
                self._tend_village_once()
                self._sleep_game_seconds(10.0)
            self.c.refresh_game_data()
            if not (self.c.tech.researched("electronics") and self.c.tech.researched("steam-power")):
                raise CommandError(
                    f"未触发早期科技：electronics={self.c.tech.researched('electronics')}, "
                    f"steam-power={self.c.tech.researched('steam-power')}"
                )
            self._log("原生触发完成：electronics=True, steam-power=True")
            self._checkpoint()

        # 5. 联合选址 + 全自产手搓 + 建设首座蒸汽电站与 0 电自供煤热能煤矿纯黄带
        self._log(f"A4: 规划并手搓首座蒸汽电站（{boilers} 锅炉 / {boilers * 2} 蒸汽机）+ {coal_drills} 台自供煤热矿机 + 纯地面黄带")
        plant_lay, mine_lay, belt_ents = self._find_power_and_coal_plan(boilers=boilers, coal_drills=coal_drills)
        belt_lay = Layout(name="a4-coal-belt", entities=belt_ents)
        self.st.coal_belt_len = len(belt_ents)

        total_bom: Counter[str] = Counter()
        for sub_lay in (plant_lay, mine_lay, belt_lay):
            total_bom.update(layout_bom(sub_lay))
        self._log(f"A4 总清单（含 {len(belt_ents)} 节纯黄带）：{dict(sorted(total_bom.items()))}")

        # 攒足底层铁板/铜板/石头/木头后分批手搓并实走建造
        self._acquire_and_craft(dict(total_bom))
        self._build_layout(plant_lay, "a4-steam-power")
        self._build_layout(mine_lay, "a4-burner-coal-mine")
        self._build_layout(belt_lay, "a4-coal-belt")

        pump = next(e for e in plant_lay.entities if e.name == "offshore-pump")
        self.st.power_pump = (pump.x, pump.y)
        self.st.power_poles = [(e.x, e.y) for e in plant_lay.entities if e.name in self.d.poles]
        px0, py0, px1, py1 = plant_lay.bbox()
        self.st.power_center = ((px0 + px1) / 2.0, (py0 + py1) / 2.0)
        mx0, my0, mx1, my1 = mine_lay.bbox()
        self.st.coal_mine_center = ((mx0 + mx1) / 2.0, (my0 + my1) / 2.0)
        self.c._power_tiles.update(t for e in plant_lay.entities for t in e.tiles())
        self._checkpoint()

        # 6. 手动加煤点火：先给热能煤矿的 4 台热矿机 + 烧煤臂加煤（开始往黄带泵煤），再给电站锅炉 + 烧煤臂加煤点火！
        self._log("A5: 从煤圈取煤，亲手给热能煤矿与蒸汽电站锅炉/烧煤机械臂加煤点火")
        self._gather_coal(min_coal=80)
        self._act("refuel", {
            "position": {"x": self.st.coal_mine_center[0], "y": self.st.coal_mine_center[1]},
            "radius": 16, "min": 5, "amount": 8, "fuel": "coal",
            "entity_names": ["burner-mining-drill", "burner-inserter"],
        })
        self._gather_coal(min_coal=60)
        self._act("refuel", {
            "position": {"x": self.st.power_center[0], "y": self.st.power_center[1]},
            "radius": max(px1 - px0, py1 - py0) / 2.0 + 4.0,
            "min": 5, "amount": 10, "fuel": "coal",
            "entity_names": ["boiler", "burner-inserter"],
        })

        # 7. 等待并核验煤带送煤 + 蒸汽锅炉全部有燃料 + 额定发电容量到位
        from server.geometry.upgrade_math import power_capacity_w

        def _gen_count(bgt: dict[str, Any], name: str) -> int:
            g = (bgt.get("generators") or {}).get(name)
            if isinstance(g, dict):
                return int(g.get("n") or 0)
            return int(g or 0)

        pw: dict[str, Any] = {}
        budget: dict[str, Any] = {}
        for _ in range(25):
            self._sleep_game_seconds(5.0)
            pw = self.b.call("power", {"surface": self.c.s.surface}) or {}
            budget = self.b.call("power_budget", {"surface": self.c.s.surface}) or {}
            b_cnt = int(pw.get("boilers") or 0)
            b_dry = int(pw.get("boilers_no_fuel") or 0)
            se_cnt = _gen_count(budget, "steam-engine")
            if b_cnt >= boilers and b_dry == 0 and se_cnt >= boilers * 2:
                break
        se_cnt = _gen_count(budget, "steam-engine")
        cap_mw = round(power_capacity_w(budget, self.d, self.c.s.surface) / 1e6, 2)
        end_tick = self._tick()
        ok = (
            int(pw.get("boilers") or 0) >= boilers
            and int(pw.get("boilers_no_fuel") or 0) == 0
            and se_cnt >= boilers * 2
            and cap_mw >= boilers * 1.8 - 0.05
        )
        self._log(f"Phase A 完成：ok={ok}, boilers={pw.get('boilers')}, steam_engines={se_cnt}, cap={cap_mw} MW, coal_belt={len(belt_ents)} 节")
        result = {
            "ok": ok,
            "stage": "power",
            "allow_cheats": False,
            "start_inventory": start_inv,
            "ticks_elapsed": end_tick - start_tick,
            "techs_unlocked": {
                "electronics": self.c.tech.researched("electronics"),
                "steam-power": self.c.tech.researched("steam-power"),
            },
            "power": {
                "boilers": int(pw.get("boilers") or 0),
                "boilers_no_fuel": int(pw.get("boilers_no_fuel") or 0),
                "steam_engines": se_cnt,
                "capacity_mw": cap_mw,
                "coal_belt_tiles": self.st.coal_belt_len,
                "pump": list(self.st.power_pump) if self.st.power_pump else None,
            },
            "events": list(self.st.events),
        }
        # 只看 Phase A 这座电站自己的锅炉是否建成：别的计划里缺煤的锅炉会让全局 ok=False，
        # 不能因此把 power_done 置否、下次又重建一座（2026-11-27 第 3 局重复建到 13 座锅炉）
        if ok or self._station_boilers()[0] >= boilers:
            self.st.power_done = True
            self.st.power_result = {k: v for k, v in result.items() if k != "events"}
        self._checkpoint()
        return result

    def _station_boilers(self) -> tuple[int, int]:
        """Phase A 电站范围内的锅炉数与其中有燃料的数量（不看其他计划建的锅炉）。"""
        if self.st.power_center is None:
            return 0, 0
        insp = self.b.call("inspect_entities", {
            "position": {"x": self.st.power_center[0], "y": self.st.power_center[1]},
            "radius": 16, "names": ["boiler"], "surface": self.c.s.surface,
        }) or {}
        ents = lua_list(insp.get("entities"))
        fueled = sum(1 for e in ents if any(int(v or 0) > 0 for v in (e.get("fuel") or {}).values()))
        return len(ents), fueled

    def _resume_power(self, boilers: int) -> dict[str, Any] | None:
        """Phase A 已在之前的调用里完成：实测电站还在且锅炉有煤就直接复用；被拆了返回 None 走重建。"""
        n_boil, fueled = self._station_boilers()
        dry = n_boil - fueled
        if n_boil >= boilers:
            self._log(f"Phase A 已在之前完成（读回自举进度）：电站 {n_boil} 座锅炉还在（{dry} 座缺煤），跳过重建电站")
            if dry > 0:
                self._gather_coal(min_coal=10 * dry)
                self._act("refuel", {
                    "position": {"x": self.st.power_center[0], "y": self.st.power_center[1]},
                    "radius": 16, "min": 5, "amount": 10, "fuel": "coal",
                    "entity_names": ["boiler", "burner-inserter"],
                })
            out = dict(self.st.power_result or {"ok": True, "stage": "power"})
            out["resumed"] = True
            out["power"] = {**(out.get("power") or {}), "boilers": n_boil, "boilers_no_fuel": dry}
            out["events"] = list(self.st.events)
            return out
        self._log(f"Phase A 之前完成过，但电站范围内只剩 {n_boil} 座锅炉，按原流程重建电站")
        self.st.power_done = False
        self._checkpoint()
        return None

    # ---- Phase B：通电 → 实机研究 → 自建小商业街与建材库 → 移交主总线全自动红瓶 ----

    def _wire_poles_between(self, a: Tile, b: Tile, label: str, avoid: set[Tile] | None = None) -> list[Entity]:
        """用 pole_line 计算电线杆路径 → 自产手搓所需小电线杆 → character 模式实走架设。"""
        poles: list[Entity] = []
        last_err: Exception | None = None
        for margin in (24, 64):
            try:
                poles = self.c.pole_line(a, b, "small-electric-pole", avoid=avoid, margin=margin)
                last_err = None
                break
            except CommandError as ex:
                last_err = ex
        if last_err is not None:
            raise last_err
        if not poles:
            return []
        lay = Layout(name=label, entities=poles)
        self._acquire_and_craft(layout_bom(lay))
        self._build_layout(lay, label)
        return poles

    def _make_room(self, need: dict[str, int] | None = None) -> dict[str, int]:
        """背包空格不够时把囤货（不在 need 里的余量）存进储备箱，返回实际存进去了什么。

        依次尝试：现有储备箱 → 重选 AI 建的、还有空位的散箱 → 用背包里现成的箱子（或木头搓）补搭一排新箱子。
        每步之后看背包空格，够了就停（对比实验 2026-11-27：储备箱满了以后背包一直 0 空格，砍树敲石头的产物放不下，
        清障永远完不成，两边施工全部卡死）。"""
        raw = self._inv_raw()
        if self._empty_slots(raw) >= ROOM_MIN_SLOTS:
            return {}
        need = need or {}
        before = {str(k): int(v) for k, v in (raw.get("items") or {}).items()}
        surplus = self._surplus(raw, need)
        if not surplus:
            self._log(f"背包快满（空格 {self._empty_slots(raw)}），但没有可存的囤货")
            return {}
        if not self.st.depot_chests:
            self._find_depot()
        for stage in ("depot", "rescan", "new"):
            if stage == "rescan" and not self._find_depot(min_free=DEPOT_MIN_FREE):
                continue
            if stage == "new" and not self._add_depot_chests():
                break
            if not self.st.depot_chests:
                continue
            self._log(f"背包快满（空格 {self._empty_slots(raw)}），存入储备箱（{stage}）：{surplus}")
            self._deposit_to_depot(surplus)
            raw = self._inv_raw()
            if self._empty_slots(raw) >= ROOM_MIN_SLOTS:
                break
            surplus = self._surplus(raw, need)
            if not surplus:
                break
        after = {str(k): int(v) for k, v in (raw.get("items") or {}).items()}
        stored = {k: before[k] - after.get(k, 0) for k in before if before[k] > after.get(k, 0)}
        if not stored:
            self._log(f"背包快满（空格 {self._empty_slots(raw)}），哪里都存不进去")
        return stored

    @staticmethod
    def _empty_slots(raw: dict[str, Any]) -> int:
        v = raw.get("empty_slots")
        return int(v) if v is not None else 99

    @staticmethod
    def _surplus(raw: dict[str, Any], need: dict[str, int]) -> dict[str, int]:
        inv = {str(k): int(v) for k, v in (raw.get("items") or {}).items() if int(v) > 0}
        return {k: v - max(keep, int(need.get(k, 0))) for k, keep in SURPLUS_KEEP.items()
                for v in [inv.get(k, 0)] if v > max(keep, int(need.get(k, 0)))}

    def _depot_backoff(self) -> bool:
        if self.st.depot_fail_tick is None:
            return False
        return self._tick() - int(self.st.depot_fail_tick) < DEPOT_RETRY_TICKS

    def _add_depot_chests(self, n: int = DEPOT_EXTRA_CHESTS) -> bool:
        """在研究所/电站附近摆一排新储备箱：先用背包里现成的木箱/铁箱，没有才用木头手搓木箱
        （手搓要有空格放成品，0 空格时直接放弃；直接手搓不走补料流程，免得递归腾背包）。
        失败会取消留下的施工任务，并在 DEPOT_RETRY_TICKS 内不再重试。"""
        if self._depot_backoff():
            return False
        raw = self._inv_raw()
        inv = {str(k): int(v) for k, v in (raw.get("items") or {}).items() if int(v) > 0}
        chest = max(("wooden-chest", "iron-chest", "steel-chest"), key=lambda k: inv.get(k, 0))
        have = inv.get(chest, 0)
        craft = 0
        if have <= 0:
            chest = "wooden-chest"
            if self._empty_slots(raw) <= 0:
                self._log("储备箱满了，背包 0 空格也没有现成的箱子，搓不了新箱子")
                self.st.depot_fail_tick = self._tick()
                self._checkpoint()
                return False
            if inv.get("wood", 0) < 2 * n:
                self._log("储备箱满了，木箱和木头都不够搭新箱子")
                self.st.depot_fail_tick = self._tick()
                self._checkpoint()
                return False
            craft = n
        else:
            n = min(n, have)
        lay = Layout(name="extra-depot")
        for i in range(n):
            lay.place(self.d, chest, 2 * i, 0, N, role="depot")
        anchor = self.st.lab_center or self.st.power_center or (0.0, 0.0)
        try:
            placed = self._find_clear_placement(lay, anchor, radius=48)
            if craft:
                self._craft_items({"wooden-chest": craft})
            self._build_layout(placed, "extra-depot-chests", auto_supply_missing=False, cancel_on_fail=True)
        except Exception as ex:  # noqa: BLE001 - 搭不成箱子不能打断补料，过一阵再试
            self._log(f"新搭储备箱失败：{ex}")
            self.st.depot_fail_tick = self._tick()
            self._checkpoint()
            return False
        self.st.depot_fail_tick = None
        new = [e.center() for e in placed.entities]
        self.st.depot_chests = new + [p for p in self.st.depot_chests if p not in new]
        self._checkpoint()
        return True

    def _find_depot(self, min_free: int = 0) -> bool:
        """从 AI 建的散箱里挑还有空位的当储备箱（最空的在前，最多 4 个）并记下。
        挨着机械臂的箱子是产线的缓冲箱，往里塞杂物会被机械臂送进机器，跳过。
        min_free=0 用于账本里没有储备箱坐标（B3 中途失败没落盘）时补记；储备箱满了时用 min_free>0 重选。"""
        centers = [c for c in (self.st.lab_center, self.st.power_center, (0.0, 0.0)) if c is not None]
        cand: list[tuple[int, tuple[float, float]]] = []
        seen: set[tuple[float, float]] = set()
        for cx, cy in centers:
            insp = self.b.call("inspect_entities", {
                "position": {"x": cx, "y": cy}, "radius": 200, "names": list(CHEST_SLOTS),
                "ai_only": True, "surface": self.c.s.surface, "limit": 500,
            }) or {}
            for e in lua_list(insp.get("entities")):
                pos = (float(e["x"]), float(e["y"]))
                if pos in seen:
                    continue
                seen.add(pos)
                free = self._chest_free_slots(str(e.get("name")), e.get("chest") or {})
                if free >= max(1, min_free):
                    cand.append((free, pos))
        cand.sort(key=lambda fp: -fp[0])
        found: list[tuple[int, tuple[float, float]]] = []
        for free, pos in cand:
            if len(found) >= 4:
                break
            if self._next_to_arm(pos):
                continue
            found.append((free, pos))
        if not found:
            return False
        new = [pos for _, pos in found]
        # 有空位的排前面先存；旧储备箱留着（里面囤的建材盘点时还要算）
        self.st.depot_chests = new + [p for p in self.st.depot_chests if p not in new]
        self._log(f"选用 AI 建的箱子当储备箱（空格 {[f for f, _ in found]}）：{new}")
        self._checkpoint()
        return True

    def _next_to_arm(self, pos: tuple[float, float]) -> bool:
        """挨着机械臂/装载机（产线缓冲箱）或采矿机（热能矿机出矿木箱，照料燃烧村会把里面的东西全收回去）。"""
        near = self.b.call("inspect_entities", {
            "position": {"x": pos[0], "y": pos[1]}, "radius": 1.6,
            "types": ["inserter", "loader", "loader-1x1", "mining-drill"],
            "surface": self.c.s.surface,
        }) or {}
        return bool(lua_list(near.get("entities")))

    def _chest_free_slots(self, name: str, contents: dict[str, Any]) -> int:
        used = 0
        for item, cnt in contents.items():
            proto = self.d.items.get(str(item))
            stack = max(1, int(proto.stack_size) if proto is not None else 50)
            used += -(-int(cnt or 0) // stack)
        return CHEST_SLOTS.get(name, 16) - used

    def _deposit_to_depot(self, items: dict[str, int]) -> None:
        """把背包里的 items（各存这么多）存入储备箱，一个箱子放不下接着放下一个。
        已存进去的要从待存数里扣掉（以前每个箱子都按全额存，箱子一多就把身上该留的余量也存光了）。"""
        if not self.st.depot_chests:
            return
        left = {k: int(v) for k, v in items.items() if int(v) > 0}
        for cx, cy in self.st.depot_chests:
            inv = self._inv()
            to_put = {k: min(v, inv.get(k, 0)) for k, v in left.items() if min(v, inv.get(k, 0)) > 0}
            if not to_put:
                return
            self._act("put", {
                "position": {"x": cx, "y": cy},
                "slot": "chest",          # 不限箱子名：储备箱可能是木箱（以前写死 iron-chest，木箱一直存不进去）
                "items": to_put,
            })
            inv2 = self._inv()
            for k in to_put:
                left[k] -= max(0, inv.get(k, 0) - inv2.get(k, 0))
            left = {k: v for k, v in left.items() if v > 0}

    def _stockpile_plan_bom(self, want_bom: dict[str, int]) -> dict[str, int]:
        """利用燃烧村 + 通电开荒小商业街 + 手搓，把整套主总线红瓶产线建材 100% 自产存入 AI 储备箱。"""
        # 分批制造，避免一次性塞爆 80 格背包
        batches: list[list[str]] = [
            ["stone-furnace", "electric-mining-drill", "assembling-machine-1", "lab"],
            ["inserter", "long-handed-inserter", "burner-inserter", "small-electric-pole"],
            ["underground-belt", "splitter", "offshore-pump", "boiler", "steam-engine", "pipe"],
            ["transport-belt"],
        ]
        # 加上不在预设分组里的任何剩余建筑
        listed = {it for grp in batches for it in grp}
        rest = [k for k in sorted(want_bom) if k not in listed]
        if rest:
            batches.append(rest)

        for grp in batches:
            for item in grp:
                target_total = int(want_bom.get(item) or 0)
                if target_total <= 0:
                    continue
                while True:
                    have_depot = self._depot_inventory().get(item, 0)
                    have_inv = self._inv().get(item, 0)
                    have_all = have_depot + have_inv
                    if have_all >= target_total:
                        if have_inv > 0:
                            self._deposit_to_depot({item: have_inv})
                        break
                    # 单批最多搓 80 个（传送带分 120 节一批）
                    chunk_cap = 120 if item == "transport-belt" else 30
                    make_n = min(chunk_cap, target_total - have_all)
                    # 若小商业街正在运行，顺便喂铁/铜板进去并行生产齿轮与铜线
                    if self.st.mall_in_pos and item in ("transport-belt", "electric-mining-drill", "inserter", "assembling-machine-1", "lab"):
                        self._tend_village_once()
                        self._feed_mall(iron_for_gears=80, copper_for_cables=40)
                    self._acquire_delta_and_craft({item: make_n})
                    inv_now = self._inv().get(item, 0)
                    if inv_now > 0:
                        self._deposit_to_depot({item: inv_now})
        return self._depot_inventory()

    def _run_plan_character(self, pid: str, tag: str) -> None:
        """角色模式逐步执行计划：缺料就回燃烧村补搓后恢复任务，直到全部步骤完成。"""
        for step_round in range(60):
            res = self.c.execute_plan(pid, build_mode="character", max_steps=1,
                                      wait_character=True, step_timeout_s=self.step_timeout_s)
            inp = res.get("in_progress")
            if inp is not None:
                state = str(inp.get("state") or "")
                jid = int(inp["job"])
                if state == "blocked":
                    missing = {str(k): int(v) for k, v in (inp.get("missing") or {}).items() if int(v) > 0}
                    if not missing:
                        raise CommandError(f"计划 {pid} 步骤 {inp.get('step')} 阻塞但无缺料清单：{inp}")
                    self._log(f"{tag} 补料自愈：步骤 {inp.get('step')} 缺 {missing}，回燃烧村补搓后恢复 #{jid}")
                    self._wait_idle()
                    self._acquire_and_craft(missing)
                    self.b.call("job_resume", {"id": jid})
                    st_after = self.c._wait_job(jid, timeout_s=self.step_timeout_s)
                    self._wait_idle()
                    if str(st_after.get("state") or "") not in ("done", "done_with_conflicts", "blocked"):
                        raise CommandError(f"恢复任务 #{jid} 后异常：{st_after}")
                    continue
                if state == "running":
                    self.c._wait_job(jid, timeout_s=self.step_timeout_s)
                    self._wait_idle()
                    continue
                raise CommandError(f"计划 {pid} 执行中断：{inp}")
            # 检查失败步骤
            failed = [r for r in res.get("results", []) if r.get("ok") is False]
            if failed:
                raise CommandError(f"计划 {pid} 步骤失败：{failed}")
            if not res.get("left"):
                break
        else:
            raise CommandError(f"计划 {pid} 超过 60 轮仍未全部完成，剩余：{[st.id for st in self.c.plans[pid].steps if st.status != 'done']}")

    def _defend_starter(self, ammo: int = 20) -> None:
        """防御前置：gun-turret 已研究时，按防线规划给 AI 场地布机枪炮塔（各装 ammo 弹匣），材料全部自产手搓、角色亲手施工。"""
        self.c.refresh_game_data()
        if not self.c.tech.researched("gun-turret"):
            self._log("B2d: gun-turret 未研究，跳过防御前置")
            return
        brief = self.c.plan_defense(ammo=ammo, walls=False, turret="gun", radar=False)
        pid = str(brief.get("id") or "")
        bom = {str(k): int(v) for k, v in (brief.get("bom") or {}).items() if int(v) > 0}
        if not pid or not bom:
            self._log(f"B2d: 附近没有需要设防的场地（{brief.get('warnings')}），跳过")
            return
        self._log(f"B2d: 防御前置 {pid}（{len(brief.get('steps') or [])} 步），手搓 {bom}")
        self._acquire_and_craft(bom)
        self._run_plan_character(pid, "B2d")
        self._log(f"B2d 完成：{bom.get('gun-turret', 0)} 座机枪炮塔已亲手布防")

    def bootstrap_to_red_science(self, *, boilers: int = 4, target_rate: float = 0.5, target_labs: int = 4,
                                 verify_tech: str = "military") -> dict[str, Any]:
        """Phase A → Phase B 全流程：从完全空手 0 物资 0 科技出发，一路打通到全自动主总线红瓶产线与实机科研。"""
        phase_a = self.bootstrap_to_power(boilers=boilers)
        if not phase_a.get("ok"):
            return {"ok": False, "stage": "power", "phase_a": phase_a}

        start_b_tick = self._tick()
        self._log("Phase B 启动：自建通电研究中心 → 触发红瓶 → 实机研究自动化/物流/电动采矿机")

        # B1. 手搓 2 座研究中心（第 1 座触发 automation-science-pack）并并网到 Phase A 蒸汽电站
        if not self.c.tech.researched("automation-science-pack") or self.st.lab_center is None:
            labs_lay = build_starter_labs(labs=2, pole="small-electric-pole", data=self.d)
            anchor = self.st.power_center or (0.0, 0.0)
            labs_placed = self._find_clear_placement(labs_lay, anchor, radius=32)
            self._acquire_and_craft(layout_bom(labs_placed))
            self.c.refresh_game_data()
            if not self.c.tech.researched("automation-science-pack"):
                raise CommandError("手搓 lab 后未能触发 automation-science-pack 科技")
            self._build_layout(labs_placed, "b1-starter-labs")
            lx0, ly0, lx1, ly1 = labs_placed.bbox()
            self.st.lab_center = ((lx0 + lx1) / 2.0, (ly0 + ly1) / 2.0)

            lab_pole = next((e.x, e.y) for e in labs_placed.entities if e.name in self.d.poles)
            pwr_pole = min(self.st.power_poles, key=lambda p: math.hypot(p[0] - lab_pole[0], p[1] - lab_pole[1]))
            self._wire_poles_between(pwr_pole, lab_pole, "b1-wire-labs")
            self._log("B1: 2 座通电研究中心已并网，automation-science-pack 已触发解锁")
            self._checkpoint()

        # B2. 实机研究：gun-turret (10，防御前置要用) + automation (10) + logistics (20) + electric-mining-drill (25) = 65 红瓶
        early_techs = ["gun-turret", "automation", "logistics", "electric-mining-drill"]
        self.c.refresh_game_data()
        for tn in early_techs:
            if not self.c.tech.researched(tn):
                try:
                    self.c.set_research(tn, "append")
                except Exception:  # noqa: BLE001 - 已在队列里
                    pass
        self._log(f"B2: 排入研究队列 {early_techs}，手搓红瓶并喂入通电研究中心")

        defended = False
        for rnd in range(40):
            self.c.refresh_game_data()
            if not defended and self.c.tech.researched("gun-turret"):
                # B2d. 防御前置：燃烧时代的污染 20~30 分钟就会引来小虫（2026-11-27 实机第 1 局：0h29 被拆抽水机与煤圈、
                # 工程师阵亡 20 次）。炮塔科技一到就手搓机枪炮塔 + 弹匣，在电站/煤圈/冶炼村外围亲手布防，其余科技照常研究
                self._defend_starter()
                defended = True
            left_techs = [tn for tn in early_techs if not self.c.tech.researched(tn)]
            if not left_techs:
                break
            # 查看两座实验室里还剩多少红瓶
            insp = self.b.call("inspect_entities", {
                "position": {"x": self.st.lab_center[0], "y": self.st.lab_center[1]},
                "radius": 10, "names": ["lab"], "surface": self.c.s.surface,
            }) or {}
            in_labs = sum(int((e.get("input") or {}).get("automation-science-pack") or 0) for e in lua_list(insp.get("entities")))
            remaining_packs = sum(
                int(math.ceil(self.c.tech.techs[tn].count)) for tn in left_techs if tn in self.c.tech.techs
            )
            need_feed = max(0, min(20, remaining_packs - in_labs))
            if need_feed > 0:
                self._acquire_and_craft({"automation-science-pack": need_feed})
                self._act("put", {
                    "position": {"x": self.st.lab_center[0], "y": self.st.lab_center[1]},
                    "radius": 10, "entity_name": "lab", "slot": "input",
                    "items": {"automation-science-pack": max(10, math.ceil((in_labs + need_feed) / 2))},
                    "fill_to": True,
                })
            # 实验室在跑研究期间顺便照料燃烧村攒板，毫不浪费时间
            self._tend_village_once()
            self._sleep_game_seconds(12.0)

        self.c.refresh_game_data()
        still_locked = [tn for tn in early_techs if not self.c.tech.researched(tn)]
        if still_locked:
            raise CommandError(f"早期自动化科技研究超时，仍未完成：{still_locked}")
        self._log(f"B2 完成：{' / '.join(early_techs)} 全部实机研究通关！")
        if not defended:
            self._defend_starter()

        # B3. 建极简通电开荒小商业街（1型组装机量产齿轮 & 铜线）+ 初始化主总线 + 并入 Phase A 蒸汽电站电网
        self._log("B3: 初始化主总线、并入 Phase A 7.2MW 电网，并建通电开荒小商业街与 AI 建材储备箱")
        if self.c.bm is None:
            # 以 Phase A 电站为中心找总线空地，尽量离电站近、能直接拉杆并网
            # （2026-11-27 第 3 局：按地图中心选到 180 格外隔湖的 (30,-117)，拉杆失败中断自举）
            try:
                ox, oy = self.c.find_bus_site(self.st.power_center)
                self.c.init_main_bus(ox, oy)
            except CommandError as ex:
                self._log(f"B3: 以电站为中心选总线失败（{ex}），改用默认选址")
                self.c.init_main_bus()
        st_bus = self.c.bm.state
        bus_anchor: Tile = (st_bus.x0 - 1, st_bus.geom.B + 2)
        # 在总线西侧 1 格放接电锚杆，与 Phase A 蒸汽电站拉杆并网（既不占总线，又让 power_flow 认出 7.2MW 电网）
        pwr_pole = min(self.st.power_poles, key=lambda p: math.hypot(p[0] - bus_anchor[0], p[1] - bus_anchor[1]))
        anchor_lay = Layout(name="b3-bus-anchor-pole", entities=[make(self.d, "small-electric-pole", bus_anchor[0], bus_anchor[1], N, role="power")])
        if self._check_place(anchor_lay):
            self._acquire_and_craft(layout_bom(anchor_lay))
            self._build_layout(anchor_lay, "b3-bus-anchor-pole")
            try:
                self._wire_poles_between(pwr_pole, bus_anchor, "b3-power-to-bus")
                self.st.power_poles.append(bus_anchor)
            except CommandError as ex:
                # 拉不通不致命：B4 规划带 power="steam"，总线没电时红瓶计划自带一座蒸汽电站
                self._log(f"B3: 总线 {bus_anchor} 与 Phase A 电站拉杆失败（{ex}），改由红瓶计划给总线自建电站")

        # 续跑时储备箱/小商业街已建过就跳过（坐标从世界账本读回）
        if not self.st.depot_chests:
            # 在总线西侧建 2 只 AI 建材储备箱（64 格容量）
            depot_lay = Layout(name="b3-depot-chests")
            depot_lay.place(self.d, "iron-chest", 0, 0, N, role="depot")
            depot_lay.place(self.d, "iron-chest", 2, 0, N, role="depot")
            depot_placed = self._find_clear_placement(depot_lay, (float(st_bus.x0 - 6), float(st_bus.geom.B + 6)), radius=24)
            self._acquire_and_craft(layout_bom(depot_placed))
            self._build_layout(depot_placed, "b3-depot-chests")
            self.st.depot_chests = [e.center() for e in depot_placed.entities if e.name == "iron-chest"]
            self._checkpoint()

        if not self.st.mall_in_pos:
            # 在铁/铜燃烧村或电站附近建 2 工位通电小商业街（齿轮 + 铜线）
            mall_lay = build_starter_mall(["iron-gear-wheel", "copper-cable"], data=self.d)
            mall_placed = self._find_clear_placement(mall_lay, self.st.lab_center or self.st.power_center or (0.0, 0.0), radius=32)
            self._acquire_and_craft(layout_bom(mall_placed))
            self._build_layout(mall_placed, "b3-starter-mall")
            mall_pole = next((e.x, e.y) for e in mall_placed.entities if e.name in self.d.poles)
            near_pwr = min(self.st.power_poles, key=lambda p: math.hypot(p[0] - mall_pole[0], p[1] - mall_pole[1]))
            self._wire_poles_between(near_pwr, mall_pole, "b3-wire-mall")
            for idx, rn in enumerate(["iron-gear-wheel", "copper-cable"]):
                in_ent = [e for e in mall_placed.entities if e.role == "mall_in"][idx]
                out_ent = [e for e in mall_placed.entities if e.role == "mall_out"][idx]
                self.st.mall_in_pos[rn] = in_ent.center()
                self.st.mall_out_pos[rn] = out_ent.center()
        self._checkpoint()

        # B4. 用 Commander 正式规划全自动红瓶产线（含电动采矿、冶炼、齿轮/红瓶组装机链、研究中心链）
        plan_brief = self.c.plan_production(
            "automation-science-pack",
            rate=target_rate,
            reuse=False,
            labs=target_labs,
            mine=True,
            measure=False,
            power="steam",
        )
        pid = str(plan_brief["id"])
        plan = self.c.plans[pid]
        # 估算完整建材清单（规划静态 BOM + 采矿送料带/电矿机/电线杆富余；若实际路径更长，施工期缺料自动回村补搓）
        want_bom: Counter[str] = Counter({k: int(v) for k, v in plan.bom.items()})
        want_bom["electric-mining-drill"] = max(want_bom["electric-mining-drill"], 14)
        want_bom["transport-belt"] += 260
        want_bom["underground-belt"] += 16
        want_bom["splitter"] += 4
        want_bom["small-electric-pole"] += 55
        want_bom["inserter"] += 8
        self._log(f"B4: 规划 {pid}（{len(plan.steps)} 步），开始 100% 自产备料：{dict(sorted(want_bom.items()))}")

        stocked = self._stockpile_plan_bom(dict(want_bom))
        self._log(f"B4 自产建材入箱完毕：{stocked}")

        # 顺手带上 60 块自产煤，方便若计划建了新电站时直接点火
        self._gather_coal(min_coal=60)

        # B5. 移交 Commander.execute_plan(build_mode="character") 逐项实走建造（缺料自动回村自搓续建）
        self._log(f"B5: 移交 Commander.execute_plan({pid}, build_mode='character') 实走铺设全自动红瓶产线")
        self._run_plan_character(pid, "B5")

        # 确认总线电网已与 Phase A 蒸汽电站连通（若新建的第一个总线杆未通电则自动拉杆补接）
        if self.c.bm and self.c.bm.state.poles:
            p0 = self.c.bm.state.poles[0]
            pf = self.b.call("power_flow", {"at": [p0.x + 0.5, p0.y + 0.5], "surface": self.c.s.surface}) or {}
            if not ((pf.get("at") or {}).get("produced")):
                near_pwr = min(self.st.power_poles, key=lambda p: math.hypot(p[0] - p0.x, p[1] - p0.y))
                try:
                    self._wire_poles_between(near_pwr, (p0.x, p0.y), "b5-ensure-bus-power")
                except CommandError as ex:
                    self._log(f"B5: 总线首杆 ({p0.x},{p0.y}) 没电且拉不到 Phase A 电站（{ex}），请检查计划自带电站是否点火")

        # 等待所有角色收尾任务（如点火）全部做完
        self._wait_idle()

        # B6. 排一项实机科技（默认 military = 10 红瓶），核验全自动红瓶产线真实出包 + 推进研究！
        self._log(f"B6: 排入实机验证科技 {verify_tech}，核验全自动主总线红瓶产线真实产包与科研通关")
        self.c.refresh_game_data()
        target_tech = verify_tech
        if target_tech not in self.c.tech.techs or self.c.tech.researched(target_tech):
            target_tech = next(
                (t.name for t in self.c.tech.techs.values()
                 if not t.researched and not t.trigger and set(t.ingredients) == {"automation-science-pack"}),
                verify_tech,
            )
        try:
            self.c.set_research(target_tech, "replace")
        except Exception:  # noqa: BLE001
            pass

        tech_done = False
        peak_red_per_min = 0.0
        peak_used_per_min = 0.0
        for _ in range(40):
            self._sleep_game_seconds(10.0)
            self.c.refresh_game_data()
            prod_now = self.b.call("production", {"items": ["automation-science-pack"], "surface": self.c.s.surface}) or {}
            rp = prod_now.get("automation-science-pack") or {}
            peak_red_per_min = max(peak_red_per_min, float(rp.get("made") or 0.0))
            peak_used_per_min = max(peak_used_per_min, float(rp.get("used") or 0.0))
            tech_done = self.c.tech.researched(target_tech)
            if tech_done and peak_red_per_min >= 5.0:
                break

        val = self.c.bm.validate() if self.c.bm else None
        end_tick = self._tick()
        ok = bool(tech_done and peak_red_per_min >= 5.0 and (val is None or val.ok))
        self._log(
            f"Phase B 完成：ok={ok}, tech={target_tech}({tech_done}), "
            f"auto_red_rate={peak_red_per_min:.1f}/min, used_rate={peak_used_per_min:.1f}/min, "
            f"bus_valid={val.ok if val else None}"
        )
        return {
            "ok": ok,
            "stage": "red_science",
            "allow_cheats": False,
            "phase_a": phase_a,
            "phase_b": {
                "ticks_elapsed": end_tick - start_b_tick,
                "early_techs_researched": {tn: self.c.tech.researched(tn) for tn in early_techs},
                "plan_id": pid,
                "steps_done": sum(1 for s in plan.steps if s.status in ("done", "submitted")),
                "steps_total": len(plan.steps),
                "bus_valid": val.ok if val else None,
                "verify_tech": target_tech,
                "verify_tech_researched": tech_done,
                "automated_red_packs_per_min": round(peak_red_per_min, 1),
                "automated_red_used_per_min": round(peak_used_per_min, 1),
                "depot_remaining": self._depot_inventory(),
            },
            "events": list(self.st.events),
        }


def bootstrap_base(cmd: Commander, stage: str = "power", *, boilers: int = 4,
                   target_rate: float = 0.5, target_labs: int = 4,
                   verify_tech: str = "military") -> dict[str, Any]:
    """Commander 入口：stage='power' 执行 Phase A（空手挖煤→发电），stage='red_science' 执行 A+B（一直到全自动红瓶）。"""
    boot = ZeroBootstrapper(cmd)
    if stage == "power":
        return boot.bootstrap_to_power(boilers=boilers)
    if stage == "red_science":
        return boot.bootstrap_to_red_science(
            boilers=boilers, target_rate=target_rate, target_labs=target_labs, verify_tech=verify_tech,
        )
    raise CommandError(f"stage 只能是 power 或 red_science，不是 {stage}")


def handoff_starter_to_world_store(
    store: WorldStore,
    surface: str,
    *,
    origin: tuple[int, int] = (0, 0),
    starter_power_mw: float = 3.6,
    bounds: Box | None = None,
) -> dict[str, Any]:
    """Phase-0 燃烧自举收尾移交：将初始电站与开荒区登记为 `DistrictLease(kind=starter)` 并标记移交完成，
    随后燃烧开荒引导器永久退出舞台，主规划器不再感知任何燃烧时代规则。"""
    snap = store.snapshot(surface)
    ox, oy = int(origin[0]), int(origin[1])
    box = bounds or Box(x0=ox - 24, y0=oy - 24, x1=ox + 24, y1=oy + 24)
    if "starter" in snap.spatial.districts:
        box = snap.spatial.districts["starter"].bounds
    else:
        # 若与已有领地撞框则自动避让
        if any(box.overlaps(d.bounds) for d in snap.spatial.districts.values()):
            alt = snap.spatial_registry().find_free_box(box.width, box.height, anchor=(ox, oy))
            if alt is not None:
                box = alt
    lease = DistrictLease(
        district_id="starter",
        kind="starter",
        bounds=box,
        ports=[],
        allow_internal_traversal=False,
        metadata={"origin": [ox, oy], "phase": 0},
    )
    store.commit(
        WorldTransaction(
            description="phase0_starter_handoff",
            lease_districts=[lease],
            upsert_generators_mw={"starter-steam": max(0.0, float(starter_power_mw))},
            set_starter_handoff_done=True,
        ),
        surface=surface,
    )
    return {"ok": True, "district_id": "starter", "bounds": list(box.as_tuple()), "starter_power_mw": starter_power_mw}


BurnerBootstrap = ZeroBootstrapper
