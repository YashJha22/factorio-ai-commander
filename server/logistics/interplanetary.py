"""L6 跨行星太空物流服务（InterplanetaryLogistics）：太空平台发射推进、时刻表、跨星航线编排与定额查询。"""

from __future__ import annotations

from typing import Any

from server.core.utils import CommandError, lua_list
from server.geometry.templates.landing import PAD, PAD_MIN
from server.geometry.templates.platform import platform_layout
from server.logistics.base import (
    LogisticsContext,
    ensure_logistics_context,
    register_deferred_hook,
)
from server.rules.surface_ctx import canonical_planet
from server.world import DeferredHook


class InterplanetaryLogistics:
    """太空平台发射、跨行星货运航线与着陆台协调（严格保护玩家着陆台，不擅自覆盖）。"""

    VALID_PLANETS = ("nauvis", "vulcanus", "fulgora", "gleba", "aquilo")

    def __init__(self, host: Any) -> None:
        self.c: LogisticsContext = ensure_logistics_context(host)

    def set_platform_schedule(
        self,
        name: str,
        schedule: list[dict[str, Any]],
        paused: bool | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"name": name, "records": schedule, "schedule": schedule}
        if paused is not None:
            args["paused"] = bool(paused)
        return self.c.bridge.call("platform_schedule", args) or {}

    def platform_status(
        self,
        name: str = "AI 平台 1",
        *,
        silos: list[list[float]] | None = None,
        roboports: list[list[float]] | None = None,
    ) -> dict[str, Any]:
        st = self.c.bridge.call(
            "platform_status",
            {"name": name, "surface": self.c.s.surface, "silos": silos or []},
        ) or {}
        if roboports:
            st["network"] = self.c.bridge.call(
                "platform_network",
                {"surface": self.c.s.surface, "roboports": roboports},
            )
        try:
            pads = lua_list((self.c.bridge.call("landing_pads", {"surface": self.c.s.surface}) or {}).get("pads"))
        except Exception:  # noqa: BLE001
            pads = []
        if pads:
            st["landing"] = pads
        return st

    def launch_platform_stage(
        self,
        name: str,
        layout: str,
        planet: str | None,
        *,
        silo_centers: list[list[float]],
        landing_pad_centers: list[list[float]],
        network_info: dict[str, Any],
        roboport_centers: list[list[float]],
    ) -> dict[str, Any]:
        target_planet = planet or canonical_planet(self.c.s.surface)
        if target_planet == "space-platform":
            raise CommandError("不能在太空平台表面发射新平台，请先切换回行星表面或显式传入 planet")
        try:
            lay = platform_layout(layout, self.c.data)
        except ValueError as ex:
            raise CommandError(str(ex)) from ex
        made = self.c.bridge.call(
            "platform_create",
            {"name": name, "planet": target_planet, "silos": silo_centers, "surface": self.c.s.surface},
        ) or {}
        out: dict[str, Any] = {"ok": True, "network": network_info, "platform": made}
        gh = self.c.bridge.call("platform_ghosts", {"name": name, **lay.ghost_spec()}) or {}
        out["ghosts"] = gh
        if not gh.get("ready"):
            hook = DeferredHook(
                hook_id=f"platform:{name}:draw_ghosts",
                on="hub_ready",
                action="draw_platform_ghosts",
                params={"name": name, "layout": layout, "planet": target_planet},
            )
            register_deferred_hook(getattr(self.c, "store", None), self.c.s.surface, hook)
            out["deferred_hook"] = hook.hook_id
            out["next"] = (
                f"平台 {name} 在等起步包（{made.get('state')}），已登记 DeferredHook(hub_ready -> draw_platform_ghosts)"
            )
        else:
            out["next"] = "虚影已画，枢纽会向母星要材料、平台自己施工；用 space_ops(action='status') 看进度"
        if lay.exports:
            if landing_pad_centers:
                out["landing"] = self.c.bridge.call(
                    "landing_request",
                    {
                        "surface": self.c.s.surface,
                        "pads": landing_pad_centers,
                        "planet": target_planet,
                        "items": {it: PAD_MIN for it in lay.exports},
                    },
                ) or {}
            else:
                out["landing"] = {"skipped": "没有 AI 着陆台：平台产出留在枢纽里"}
        out["status"] = self.platform_status(name, silos=silo_centers, roboports=roboport_centers)
        return out

    def setup_interplanetary_route(
        self,
        name: str,
        from_planet: str,
        to_planet: str,
        items: dict[str, int],
        *,
        layout_hint: str | None = None,
        wait_ticks: int = 1800,
        paused: bool = False,
        local_ai_pads: list[list[float]] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(name, str) or not name.strip():
            raise CommandError("平台名不能为空")
        src = (from_planet or "").strip().lower()
        dst = (to_planet or "").strip().lower()
        if src not in self.VALID_PLANETS:
            raise CommandError(f"起点星球无效：{from_planet!r}，可选 {', '.join(self.VALID_PLANETS)}")
        if dst not in self.VALID_PLANETS:
            raise CommandError(f"终点星球无效：{to_planet!r}，可选 {', '.join(self.VALID_PLANETS)}")
        if src == dst:
            raise CommandError(f"起点与终点不能是同一颗星球（{src}）")
        if not isinstance(items, dict) or not items:
            raise CommandError("跨星运货清单 items 不能为空")
        clean_items: dict[str, int] = {}
        for it, cnt in items.items():
            if not isinstance(it, str) or not it.strip():
                raise CommandError(f"物品名无效：{it!r}")
            try:
                n = int(cnt)
            except (TypeError, ValueError) as ex:
                raise CommandError(f"物品 {it} 的数量无效：{cnt!r}") from ex
            if n <= 0:
                raise CommandError(f"物品 {it} 的运输数量必须大于 0（当前 {n}）")
            clean_items[it.strip()] = n
        if wait_ticks < 0:
            raise CommandError("wait_ticks 不能小于 0")

        warnings: list[str] = []
        st = self.c.bridge.call("platform_status", {"name": name, "surface": self.c.s.surface, "silos": []}) or {}
        if st.get("exists") is False:
            raise CommandError(f"平台 {name} 尚未创建，请先发射平台")
        hub_ready = bool(st.get("hub"))
        if st.get("exists") is True and not hub_ready:
            warnings.append(f"平台 {name} 枢纽尚未建成（state={st.get('state')}），请求可能待枢纽就绪后才生效")

        turrets = st.get("turrets") or {}
        ents = st.get("entities") or {}
        thrusters = int(st.get("thrusters") or 0)
        if hub_ready and thrusters <= 0:
            warnings.append(f"平台 {name} 当前未检测到推进器（thruster=0），将无法自主跨星航行")

        hint = (layout_hint or "").strip().lower()
        if src == "aquilo" or dst == "aquilo":
            has_rocket = (
                int(turrets.get("rocket") or 0) > 0
                or int(ents.get("rocket-turret") or 0) > 0
                or hint in ("aquilo_cruiser", "shattered_dreadnought")
            )
            has_heavy_power = (
                int(ents.get("nuclear-reactor") or 0) > 0
                or int(ents.get("fusion-reactor") or 0) > 0
                or hint in ("aquilo_cruiser", "shattered_dreadnought")
            )
            if (hub_ready and not has_rocket) or hint in ("basic", "science", "inner_freighter"):
                warnings.append(
                    "安全告警：阿奎罗（Aquilo）航线存在大型小行星，平台缺少火箭炮塔（rocket-turret），"
                    "建议改用 aquilo_cruiser 或 shattered_dreadnought 模板"
                )
            if (hub_ready and not has_heavy_power) or hint in ("basic", "science", "inner_freighter"):
                warnings.append(
                    "安全告警：阿奎罗轨道光照仅 1%，平台缺少核反应堆或聚变反应堆，太阳能供电严重不足"
                )
        else:
            has_defense = (
                int(turrets.get("gun") or 0) > 0
                or int(turrets.get("rocket") or 0) > 0
                or int(turrets.get("laser") or 0) > 0
                or int(ents.get("gun-turret") or 0) > 0
                or int(ents.get("rocket-turret") or 0) > 0
                or hint in ("inner_freighter", "aquilo_cruiser", "shattered_dreadnought")
            )
            if (hub_ready and not has_defense) or hint in ("basic", "science"):
                warnings.append(
                    f"安全告警：跨星航线 {src}→{dst} 存在中型小行星，平台缺少炮塔防线，"
                    "建议先部署 inner_freighter 及以上武装舰"
                )

        requests_res = self.c.bridge.call(
            "platform_requests",
            {"name": name, "planet": src, "items": clean_items, "clear_group": f"fai:{src}->{dst}"},
        ) or {}

        pads_raw = self.c.bridge.call("landing_pads", {"surface": dst}) or {}
        all_pads = lua_list(pads_raw.get("pads"))
        ai_pads = [p for p in all_pads if isinstance(p, dict) and p.get("ai")]
        pad_coords: list[list[float]] = [
            [float(p["x"]), float(p["y"])] for p in ai_pads if "x" in p and "y" in p
        ]
        if not pad_coords and dst == canonical_planet(self.c.s.surface) and local_ai_pads:
            pad_coords = list(local_ai_pads)

        if pad_coords:
            landing_res = self.c.bridge.call(
                "landing_request",
                {"surface": dst, "pads": pad_coords, "planet": dst, "items": clean_items},
            ) or {}
        elif all_pads:
            warnings.append(
                f"目标星球 {dst} 仅检测到非 AI 货运着陆台，按人类建筑保护未自动修改，"
                f"请手动在该着陆台设置 {sorted(clean_items)} 的轨道进口请求"
            )
            landing_res = {"ok": False, "skipped": "non_ai_pad_only", "pads": len(all_pads)}
        else:
            warnings.append(
                f"目标星球 {dst} 尚未建造货运着陆台（cargo-landing-pad），平台运抵后货物将暂留在枢纽内"
            )
            landing_res = {"ok": False, "skipped": "no_landing_pad", "pads": 0}

        load_conds: list[dict[str, Any]] = [
            {
                "type": "item_count",
                "compare_type": "and",
                "condition": {"first_signal": {"type": "item", "name": it}, "comparator": ">=", "constant": cnt},
            }
            for it, cnt in sorted(clean_items.items())
        ]
        unload_conds: list[dict[str, Any]] = [
            {
                "type": "item_count",
                "compare_type": "and",
                "condition": {"first_signal": {"type": "item", "name": it}, "comparator": "=", "constant": 0},
            }
            for it in sorted(clean_items)
        ]
        if wait_ticks > 0:
            load_conds.append({"type": "inactivity", "compare_type": "or", "ticks": int(wait_ticks)})
            unload_conds.append({"type": "inactivity", "compare_type": "or", "ticks": int(wait_ticks)})

        schedule: list[dict[str, Any]] = [
            {"station": src, "wait_conditions": load_conds},
            {"station": dst, "wait_conditions": unload_conds},
        ]
        schedule_res = self.set_platform_schedule(name, schedule, paused=paused)
        ok = bool(requests_res.get("ok", True)) and bool(schedule_res.get("ok", True))
        return {
            "ok": ok,
            "name": name,
            "from_planet": src,
            "to_planet": dst,
            "items": clean_items,
            "requests": requests_res,
            "landing": landing_res,
            "schedule": {**schedule_res, "records": schedule},
            "warnings": warnings,
        }


__all__ = ["InterplanetaryLogistics", "PAD", "PAD_MIN"]
