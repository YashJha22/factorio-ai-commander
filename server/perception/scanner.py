"""L2 实时世界感知引擎（PerceptionEngine）：地图网格扫描、原型热同步、资源/标记/灾害/电网态势与能力档案合成。

严格位于 L2：只依赖 L0（core）与 L1（rules），绝不依赖 WorldStore（L3）或任何规划/执行模块。
"""

from __future__ import annotations

import logging
import time
from typing import Any

from server.core.config import BuildMode, Settings
from server.core.utils import BridgeLike, Tile, lua_list
from server.perception.capability import CapabilityProfile, build_capability_profile
from server.rules.gamedata import GameData, bundled, overlay_live
from server.rules.surface_ctx import canonical_planet, is_platform_surface, planet_profile
from server.rules.tech import TechState

log = logging.getLogger("fai.perception")

GRID_CHUNK = 256
MARGIN_CACHE_TTL_S = 5.0         # C1 human_margin 短 TTL（秒）：兼顾高频读取与游戏内热改设置实时生效
FREE = {".", "R", "T"}          # 可以落脚：空地、矿（传送带可压矿）、树石（会被清掉）
SITE_FREE = {".", "T"}          # 选总线原点：不压矿


class Grid:
    """地图格子（scan_area 结果拼接），坐标为世界整数格。"""

    def __init__(self, x0: int, y0: int, x1: int, y1: int) -> None:
        self.x0, self.y0, self.x1, self.y1 = x0, y0, x1, y1
        self.rows: list[list[str]] = [["?"] * (x1 - x0) for _ in range(y1 - y0)]
        self.belts: list[dict[str, Any]] = []     # 区域里的传送带/地下带（寻路要按实体处理）

    def put_chunk(self, cx0: int, cy0: int, rows: list[str]) -> None:
        for j, row in enumerate(rows):
            y = cy0 + j - self.y0
            if 0 <= y < len(self.rows):
                for i, ch in enumerate(row):
                    x = cx0 + i - self.x0
                    if 0 <= x < len(self.rows[y]):
                        self.rows[y][x] = ch

    def at(self, t: Tile) -> str:
        x, y = t[0] - self.x0, t[1] - self.y0
        if 0 <= y < len(self.rows) and 0 <= x < len(self.rows[y]):
            return self.rows[y][x]
        return "?"

    def blocked_tiles(self, margin: int, allow: set[Tile] | None = None) -> set[Tile]:
        """不能落脚的格子：水、悬崖、未知、AI/玩家建筑，以及玩家建筑周围 margin 格（allow 例外）。"""
        out: set[Tile] = set()
        humans: list[Tile] = []
        for j, row in enumerate(self.rows):
            for i, ch in enumerate(row):
                if ch not in FREE:
                    out.add((self.x0 + i, self.y0 + j))
                if ch == "H":
                    humans.append((self.x0 + i, self.y0 + j))
        for hx, hy in humans:
            for dx in range(-margin, margin + 1):
                for dy in range(-margin, margin + 1):
                    out.add((hx + dx, hy + dy))
        return out - (allow or set())

    def human_tiles(self) -> set[Tile]:
        """扫描结果中的玩家建筑格集合（字符 'H'）。"""
        out: set[Tile] = set()
        for j, row in enumerate(self.rows):
            for i, ch in enumerate(row):
                if ch == "H":
                    out.add((self.x0 + i, self.y0 + j))
        return out


class PerceptionEngine:
    """只读世界感知与原型/科技热同步引擎。"""

    def __init__(
        self,
        settings: Settings,
        bridge: BridgeLike,
        data: GameData | None = None,
        tech: TechState | None = None,
        *,
        margin_ttl_s: float = MARGIN_CACHE_TTL_S,
    ) -> None:
        self.settings = settings
        self._bridge: BridgeLike = bridge
        self.data: GameData = data or bundled()
        self.tech: TechState = tech or TechState.everything()
        self.live: bool = False
        self._margin_cache: int | None = None
        self._margin_cache_ts: float = 0.0
        self._margin_ttl_s: float = max(0.0, float(margin_ttl_s))

    @property
    def bridge(self) -> BridgeLike:
        return self._bridge

    @bridge.setter
    def bridge(self, value: BridgeLike) -> None:
        self._bridge = value
        self.invalidate_margin_cache()

    def invalidate_margin_cache(self) -> None:
        """主动失效 human_margin 缓存（在热同步、set_config 或桥接切换后立即生效）。"""
        self._margin_cache = None
        self._margin_cache_ts = 0.0

    def set_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        """向 Mod 下发运行时配置更新并立即失效 human_margin 缓存。"""
        try:
            return self.bridge.call("set_config", cfg) or {}
        finally:
            self.invalidate_margin_cache()

    def refresh_game_data(self) -> dict[str, Any]:
        """从运行中的游戏读取真实配方/机器/物流/科技/行星元数据，覆盖内置静态表，并失效配置缓存。"""
        self.invalidate_margin_cache()
        b = self.bridge
        rec = b.call("export_prototypes", {"kind": "recipes"}) or {}
        mach = b.call("export_prototypes", {"kind": "machines"}) or {}
        logi = b.call("export_prototypes", {"kind": "logistics"}) or {}
        techs = b.call("export_prototypes", {"kind": "technologies"}) or {}

        def _opt_export(kind: str) -> dict[str, Any]:
            try:
                out = b.call("export_prototypes", {"kind": kind})
                return out if isinstance(out, dict) else {}
            except Exception as ex:  # noqa: BLE001
                log.debug("导出 %s 跳过：%s", kind, ex)
                return {}

        mods = _opt_export("modules")
        resources = _opt_export("resources")
        sa_entities = _opt_export("sa_entities")
        surfaces = _opt_export("surfaces")
        items = _opt_export("items")
        tiles = _opt_export("tiles")
        self.data = overlay_live(
            bundled(), rec, mach, logi, mods,
            resources=resources or None,
            sa_entities=sa_entities or None,
            surfaces=surfaces or None,
            items=items or None,
            tiles=tiles or None,
        )
        self.tech = TechState.from_export(techs, rec)
        self.live = True
        return {
            "recipes": len(rec),
            "enabled": len(self.tech.enabled),
            "techs": len(techs),
            "researched": sum(1 for t in self.tech.techs.values() if t.researched),
            "sa_machines": len(self.data.sa_machines),
            "surfaces": len(self.data.surfaces),
        }

    def ensure_live(self) -> None:
        if not self.live:
            self.refresh_game_data()

    @staticmethod
    def _parse_margin(raw: Any) -> int | None:
        if raw is None or isinstance(raw, bool):
            return None
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            return None

    def human_margin(self, *, force_refresh: bool = False) -> int:
        """读取游戏内 Mod 配置的 human_margin（优先 get_config，降级 ping；硬下限 >= 2 格，C1 安全零破坏约束）。

        使用短 TTL 缓存（默认 5 秒），并在 refresh_game_data() / set_config() / force_refresh=True 时立即失效，
        确保玩家在游戏内实时修改 fai-human-margin 后会话中无需重启即可生效；
        遇到瞬时 RCON 异常时保守沿用上次更严的缓存值且不延长过期时间，避免把玩家调大的安全边距静默降级为 2。
        """
        now = time.monotonic()
        if (
            not force_refresh
            and self._margin_cache is not None
            and self._margin_ttl_s > 0.0
            and (now - self._margin_cache_ts) < self._margin_ttl_s
        ):
            return self._margin_cache
        m = 2
        got = False
        rpc_ok = False
        try:
            cfg = self.bridge.call("get_config", {}) or {}
            rpc_ok = True
            parsed = self._parse_margin(cfg.get("human_margin")) if isinstance(cfg, dict) else None
            if parsed is not None:
                m = parsed
                got = True
        except Exception:  # noqa: BLE001
            pass
        if not got:
            try:
                ping = self.bridge.call("ping", {}) or {}
                rpc_ok = True
                parsed = self._parse_margin(ping.get("human_margin")) if isinstance(ping, dict) else None
                if parsed is not None:
                    m = parsed
                    got = True
            except Exception:  # noqa: BLE001
                pass
        if got or rpc_ok:
            self._margin_cache = max(2, m)
            self._margin_cache_ts = time.monotonic()
            return self._margin_cache
        # 两个 RPC 均抛传输异常：保守保留之前更严的安全边距，且不刷新缓存时间戳以便恢复后立即重读
        return max(2, self._margin_cache) if self._margin_cache is not None else 2

    def capability_profile(
        self,
        surface: str | None = None,
        build_mode: BuildMode | str | None = None,
        *,
        has_construction_network: bool | None = None,
    ) -> CapabilityProfile:
        """基于当前表面、配置建造模式、实时科技树与行星档案合成不可变 CapabilityProfile。"""
        surf = (surface or self.settings.surface).strip() or self.settings.surface
        mode = build_mode if build_mode is not None else self.settings.build_mode
        return build_capability_profile(
            surface=surf,
            build_mode=mode,
            tech=self.tech,
            data=self.data,
            profile=planet_profile(surf),
            has_construction_network=has_construction_network,
        )

    def ensure_chunks(self, x0: float, y0: float, x1: float, y1: float, surface: str | None = None) -> int:
        import math

        if x1 <= x0 or y1 <= y0:
            return 0
        surf = (surface or self.settings.surface).strip() or self.settings.surface
        r = max(1, min(16, int(math.ceil((y1 - y0) / 64)) + 1))
        step = max(32, (2 * r - 1) * 32)

        ys: list[float] = []
        if y1 - y0 <= step:
            ys.append((y0 + y1) / 2.0)
        else:
            cy = y0 + r * 32 - 32
            while True:
                ys.append(cy)
                if cy + r * 32 >= y1:
                    break
                cy += step

        xs: list[float] = []
        cx = x0 + r * 32 - 32
        while True:
            xs.append(cx)
            if cx + r * 32 >= x1:
                break
            cx += step

        n = 0
        for cy in ys:
            for cx in xs:
                try:
                    res = self.bridge.call(
                        "generate_chunks",
                        {"center": {"x": cx, "y": cy}, "chunks": r, "surface": surf},
                    ) or {}
                except Exception as ex:  # noqa: BLE001
                    log.debug("generate_chunks 跳过：%s", ex)
                    return n
                n += int(res.get("missing") or 0)
        return n

    def scan_grid(self, x0: int, y0: int, x1: int, y1: int, surface: str | None = None) -> Grid:
        """分块扫描地图格子，非 Nauvis 自动开启 extended 模式识别岩浆/油海/氨海/湿地/可融化冰面。"""
        surf = (surface or self.settings.surface).strip() or self.settings.surface
        self.ensure_chunks(x0, y0, x1, y1, surface=surf)
        g = Grid(x0, y0, x1, y1)
        extended = canonical_planet(surf) != "nauvis"
        for cy in range(y0, y1, GRID_CHUNK):
            for cx in range(x0, x1, GRID_CHUNK):
                ex, ey = min(x1, cx + GRID_CHUNK), min(y1, cy + GRID_CHUNK)
                req: dict[str, Any] = {"area": [[cx, cy], [ex, ey]], "surface": surf}
                if extended:
                    req["extended"] = True
                r = self.bridge.call("scan_area", req) or {}
                rows = lua_list(r.get("rows"))
                if extended and (len(rows) < (ey - cy) or (rows and len(str(rows[0])) < (ex - cx))):
                    r2 = self.bridge.call("scan_area", {"area": [[cx, cy], [ex, ey]], "surface": surf}) or {}
                    rows2 = lua_list(r2.get("rows"))
                    if sum(len(str(rw)) for rw in rows2) > sum(len(str(rw)) for rw in rows):
                        r, rows = r2, rows2
                g.put_chunk(int(r.get("x0", cx)), int(r.get("y0", cy)), rows)
                g.belts += lua_list(r.get("belts"))
        return g

    def read_map_tags(self, surface: str | None = None) -> dict[str, Any]:
        surf = (surface or self.settings.surface).strip() or self.settings.surface
        return self.bridge.call("read_map_tags", {"surface": surf}) or {}

    def zones(self, surface: str | None = None) -> tuple[list[tuple[float, float, float, float]], list[tuple[float, float, float, float]]]:
        """读取玩家地图标记 [AI_ZONE] 施工区与 [NO_AI] 禁建区。"""
        tags = self.read_map_tags(surface=surface)

        def _boxes(key: str) -> list[tuple[float, float, float, float]]:
            out: list[tuple[float, float, float, float]] = []
            for z in lua_list(tags.get(key)):
                b = lua_list(z.get("box"))
                if len(b) == 4:
                    out.append((float(b[0]), float(b[1]), float(b[2]), float(b[3])))
            return out

        return _boxes("zones"), _boxes("no_ai")

    def demolisher_boxes(
        self,
        surface: str | None = None,
        *,
        center: tuple[float, float] | None = None,
        radius: float = 512.0,
    ) -> list[tuple[float, float, float, float]]:
        """Vulcanus 毁灭者领地包围框列表（兼容 defense.lua 的 bbox / [cx, cy] chunks 与 danger_boxes，并自动去重）。"""
        surf = (surface or self.settings.surface).strip() or self.settings.surface
        if canonical_planet(surf) != "vulcanus":
            return []
        req: dict[str, Any] = {"surface": surf, "radius": float(radius)}
        if center is not None:
            req["center"] = {"x": float(center[0]), "y": float(center[1])}
        try:
            res = self.bridge.call("demolisher_territories", req) or {}
        except Exception:  # noqa: BLE001
            return []
        out: list[tuple[float, float, float, float]] = []
        seen: set[tuple[float, float, float, float]] = set()

        def _push(box: tuple[float, float, float, float]) -> None:
            if box not in seen:
                seen.add(box)
                out.append(box)

        territories = lua_list(res.get("territories"))
        if territories:
            for t in territories:
                if not isinstance(t, dict):
                    continue
                if t.get("status") == "defeated" or t.get("alive") is False:
                    continue
                b = lua_list(t.get("bbox")) or lua_list(t.get("box"))
                if len(b) == 4:
                    _push((float(b[0]), float(b[1]), float(b[2]), float(b[3])))
                    continue
                # 兼容 defense.lua:671 的 [cx, cy] 列表以及 {x, y} 字典表示，每区块 32x32
                chunks = lua_list(t.get("chunks"))
                if chunks:
                    xs: list[int] = []
                    ys: list[int] = []
                    for ch in chunks:
                        if isinstance(ch, (list, tuple)) and len(ch) >= 2:
                            xs.append(int(ch[0]) * 32)
                            ys.append(int(ch[1]) * 32)
                        elif isinstance(ch, dict) and "x" in ch and "y" in ch:
                            xs.append(int(ch["x"]) * 32)
                            ys.append(int(ch["y"]) * 32)
                    if xs and ys:
                        _push((float(min(xs)), float(min(ys)), float(max(xs) + 32), float(max(ys) + 32)))
            # 若仅有 danger_boxes 中未在 territories 里覆盖的框也补充进来（去重后无重复，且不回填已击败领地）
            defeated_boxes = {
                tuple(float(v) for v in (lua_list(t.get("bbox")) or lua_list(t.get("box"))))
                for t in territories
                if isinstance(t, dict)
                and (t.get("status") == "defeated" or t.get("alive") is False)
                and len(lua_list(t.get("bbox")) or lua_list(t.get("box"))) == 4
            }
            for bb in lua_list(res.get("danger_boxes")):
                if isinstance(bb, (list, tuple)) and len(bb) == 4:
                    cand = (float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3]))
                    if cand not in defeated_boxes:
                        _push(cand)
        else:
            for bb in lua_list(res.get("danger_boxes")):
                if isinstance(bb, (list, tuple)) and len(bb) == 4:
                    _push((float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])))
        return out

    def agent_center(self, surface: str | None = None, fallback: tuple[float, float] = (0.0, 0.0)) -> tuple[float, float]:
        surf = (surface or self.settings.surface).strip() or self.settings.surface
        try:
            ag = self.bridge.call("agent_status", {"id": self.settings.agent_id}) or {}
            p = ag.get("pos")
            ag_surf = ag.get("surface")
            if p and (not ag_surf or str(ag_surf).lower() == surf.lower()):
                return float(p["x"]), float(p["y"])
        except Exception:  # noqa: BLE001
            pass
        return fallback

    def scan_nearby_resources(
        self,
        radius: int = 128,
        center: tuple[float, float] | None = None,
        origin: tuple[float, float] | None = None,
        surface: str | None = None,
    ) -> dict[str, Any]:
        surf = (surface or self.settings.surface).strip() or self.settings.surface
        c = center or self.agent_center(surface=surf)
        org = origin or c
        res = self.bridge.call(
            "scan_resources",
            {
                "center": {"x": c[0], "y": c[1]},
                "radius": radius,
                "origin": {"x": org[0], "y": org[1]},
                "surface": surf,
            },
        ) or {}
        clusters = lua_list(res.get("clusters")) if isinstance(res, dict) else lua_list(res)
        out = []
        for cl in clusters[:12]:
            ctr = cl.get("center") or {}
            out.append({
                "res": cl.get("resource"),
                "at": [round(ctr.get("x", 0)), round(ctr.get("y", 0))],
                "amount": cl.get("amount"),
                "tiles": cl.get("tiles"),
                "dist": round(cl.get("dist", 0)),
            })
        return {"center": [round(c[0]), round(c[1])], "clusters": out}

    def power_status(self, surface: str | None = None) -> dict[str, Any]:
        surf = (surface or self.settings.surface).strip() or self.settings.surface
        try:
            return self.bridge.call("power", {"surface": surf}) or {}
        except Exception:  # noqa: BLE001
            return {}

    def power_budget(self, surface: str | None = None) -> dict[str, Any]:
        surf = (surface or self.settings.surface).strip() or self.settings.surface
        try:
            return self.bridge.call("power_budget", {"surface": surf}) or {}
        except Exception:  # noqa: BLE001
            return {}

    def audit_existing_factory(
        self,
        radius: int | None = None,
        center: tuple[float, float] | None = None,
        surface: str | None = None,
    ) -> dict[str, Any]:
        surf = (surface or self.settings.surface).strip() or self.settings.surface
        args: dict[str, Any] = {"surface": surf}
        if radius:
            c = center or self.agent_center(surface=surf)
            args.update({
                "center": {"x": c[0], "y": c[1]},
                "radius": radius,
                "area": [[c[0] - radius, c[1] - radius], [c[0] + radius, c[1] + radius]],
            })
        return self.bridge.call("audit_existing_factory", args) or {}

    def find_supply_points(self, item_name: str, surface: str | None = None) -> dict[str, Any]:
        surf = (surface or self.settings.surface).strip() or self.settings.surface
        return self.bridge.call("find_supply_points", {"item": item_name, "surface": surf}) or {}

    def list_raw_surfaces(self, known_surfaces: list[str] | None = None) -> list[dict[str, Any]]:
        raw: list[dict[str, Any]] = []
        for cmd in ("list_surfaces", "surfaces_info"):
            try:
                resp = self.bridge.call(cmd, {}) or {}
                raw = lua_list(resp.get("surfaces"))
                if raw:
                    break
            except Exception:  # noqa: BLE001
                continue
        if not raw:
            seen = list(dict.fromkeys([self.settings.surface, *(known_surfaces or [])]))
            raw = [{"name": s, "is_platform": is_platform_surface(s)} for s in seen]
        return raw

    def hazard_status(self, surface: str | None = None) -> dict[str, Any]:
        surf = (surface or self.settings.surface).strip() or self.settings.surface
        planet = canonical_planet(surf)
        prof = planet_profile(surf)
        out: dict[str, Any] = {
            "surface": surf,
            "planet": planet,
            "hazards": list(prof.hazards),
            "pollutant": prof.pollutant,
            "wall_safe": prof.wall_safe,
        }

        def _safe_call(cmd: str, args: dict[str, Any]) -> dict[str, Any] | None:
            try:
                res = self.bridge.call(cmd, args)
                return res if isinstance(res, dict) else {}
            except Exception as ex:  # noqa: BLE001
                log.debug("hazard_status %s(%s) 跳过：%s", cmd, surf, ex)
                return None

        if planet == "fulgora":
            lc = _safe_call("lightning_coverage", {"surface": surf})
            if lc is not None:
                out["lightning"] = lc
        elif planet == "aquilo":
            th = _safe_call("thermal_status", {"surface": surf})
            if th is not None:
                out["thermal"] = th
        elif planet == "vulcanus":
            dm = _safe_call("demolisher_territories", {"surface": surf})
            if dm is not None:
                out["demolishers"] = dm
        elif planet in ("nauvis", "gleba"):
            tur = _safe_call("turret_status", {"min": 10, "surface": surf})
            if tur is not None:
                tur_list = lua_list(tur.get("turrets"))
                out["defense"] = {
                    "turrets": len(tur_list),
                    "by_type": tur.get("by_type") or {},
                    "low": int(tur.get("low") or 0),
                    "damaged": int(tur.get("damaged") or 0),
                }
            en = _safe_call("enemy_bases", {"surface": surf, "radius": 400})
            if en is not None:
                bases = lua_list(en.get("bases"))
                out["enemies"] = {
                    "spawners": sum(int(b.get("spawners") or 0) for b in bases) or len(lua_list(en.get("spawners"))),
                    "worms": sum(int(b.get("worms") or 0) for b in bases) or len(lua_list(en.get("worms"))),
                    "spiders": sum(int(b.get("spiders") or 0) for b in bases),
                    "clusters": len(bases) or len(lua_list(en.get("clusters"))),
                    "evolution": en.get("evolution"),
                }
        elif planet == "space-platform":
            tur = _safe_call("turret_status", {"min": 10, "surface": surf})
            if tur is not None:
                out["defense"] = {
                    "turrets": len(lua_list(tur.get("turrets"))),
                    "by_type": tur.get("by_type") or {},
                    "low": int(tur.get("low") or 0),
                }
        return out
