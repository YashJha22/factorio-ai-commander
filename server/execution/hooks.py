"""L8 声明式完工钩子分发器（DeferredHookDispatcher）。

消除旧架构中 ghost / character 模式下铁路与太空平台必须手工二段触发（`activate_trains` / 二次 `launch_platform`）的耦合：
- L5（PlatformCompiler）与 L6（DirectRailLogistics / RailNetworkLogistics）将后续闭环动作声明为 `DeferredHook` 写入 `WorldStore`；
- L8 `ExecutionEngine` 在单元落成或显式 flush 时自动探测目标实体/枢纽就绪并触发钩子，闭环后写回 `WorldStore`。
"""

from __future__ import annotations

import logging
from typing import Any

from server.world import DeferredHook, WorldStore, WorldTransaction

log = logging.getLogger("fai.hooks")


class DeferredHookDispatcher:
    """统一管理并自动触发挂在 WorldSnapshot.hooks 单一事实源里的 DeferredHook。"""

    def __init__(self, store: WorldStore) -> None:
        self.store = store

    def list_pending(self, surface: str) -> list[DeferredHook]:
        snap = self.store.snapshot(surface)
        seen: set[str] = set()
        out: list[DeferredHook] = []
        for h in snap.hooks.values():
            seen.add(h.hook_id)
            if h.status == "pending":
                out.append(h)
        # 兼容尚未同步到顶层 snap.hooks 的旧计划内嵌钩子
        for prec in snap.plans.values():
            for h in prec.pending_hooks:
                if h.hook_id not in seen:
                    seen.add(h.hook_id)
                    if h.status == "pending":
                        out.append(h)
        return out

    def flush(
        self,
        surface: str,
        *,
        on_event: str | None = None,
        rail_direct: Any = None,
        rail_network: Any = None,
        bridge: Any = None,
        data: Any = None,
        power_linker: Any = None,
    ) -> dict[str, Any]:
        """扫描指定表面所有 pending 的 DeferredHook，尝试自动执行并原子写回 WorldSnapshot.hooks。"""
        fired: list[dict[str, Any]] = []
        still_pending: list[str] = []
        failed: list[dict[str, Any]] = []

        snap = self.store.snapshot(surface)
        # 汇总单一事实源钩子表（若旧计划里存在未镜像进 snap.hooks 的条目一并纳入）
        all_hooks: dict[str, DeferredHook] = {hid: h.model_copy(deep=True) for hid, h in snap.hooks.items()}
        for prec in snap.plans.values():
            for h in prec.pending_hooks:
                if h.hook_id not in all_hooks:
                    all_hooks[h.hook_id] = h.model_copy(deep=True)

        updated: list[DeferredHook] = []
        for hid, hook in all_hooks.items():
            if hook.status != "pending":
                continue
            if on_event is not None and hook.on != on_event:
                continue
            ok, done, detail = self._execute_hook(
                hook,
                surface=surface,
                rail_direct=rail_direct,
                rail_network=rail_network,
                bridge=bridge,
                data=data,
                power_linker=power_linker,
            )
            if done:
                hook.status = "fired" if ok else "failed"
                hook.note = str(detail)[:200]
                updated.append(hook)
                if ok:
                    fired.append({"hook_id": hid, "action": hook.action, "detail": detail})
                else:
                    failed.append({"hook_id": hid, "action": hook.action, "detail": detail})
            else:
                still_pending.append(hid)

        if updated:
            self.store.commit(
                WorldTransaction(description="flush_hooks", upsert_hooks=updated),
                surface=surface,
            )

        return {"fired": fired, "pending": still_pending, "failed": failed}

    def _execute_hook(
        self,
        hook: DeferredHook,
        *,
        surface: str,
        rail_direct: Any,
        rail_network: Any,
        bridge: Any,
        data: Any,
        power_linker: Any,
    ) -> tuple[bool, bool, Any]:
        """返回 (ok, done, detail)：done=False 表示前置建造尚未落成，保持 pending 待下次自动重试。"""
        if hook.action == "spawn_train_and_schedule":
            kind = str(hook.params.get("kind") or "direct")
            mode = hook.params.get("mode")
            if kind == "network" and rail_network is not None:
                res = rail_network.activate_pending_trains(build_mode=mode)
                tid = hook.params.get("train_id")
                act_ids = {x.get("id") if isinstance(x, dict) else x for x in (res.get("activated") or [])}
                pend_ids = {x.get("id") if isinstance(x, dict) else x for x in (res.get("pending") or [])}
                if tid:
                    if tid in act_ids or tid not in pend_ids:
                        return True, True, res
                    return False, False, res
                if act_ids or not pend_ids:
                    return True, True, res
                return False, False, res
            if rail_direct is not None:
                res = rail_direct.activate_pending_trains(build_mode=mode)
                lid = hook.params.get("line_id")
                act_ids = {x.get("id") if isinstance(x, dict) else x for x in (res.get("activated") or [])}
                pend_ids = {x.get("id") if isinstance(x, dict) else x for x in (res.get("pending") or [])}
                if lid:
                    if lid in act_ids or lid not in pend_ids:
                        return True, True, res
                    return False, False, res
                if act_ids or not pend_ids:
                    return True, True, res
                return False, False, res
            return False, False, "rail service unavailable"

        if hook.action == "draw_platform_ghosts":
            if bridge is None or data is None:
                return False, False, "bridge/data unavailable"
            from server.geometry.templates.platform import platform_layout

            name = str(hook.params.get("name") or "AI 平台 1")
            layout_name = str(hook.params.get("layout") or "basic")
            try:
                lay = platform_layout(layout_name, data)
                gh = bridge.call("platform_ghosts", {"name": name, **lay.ghost_spec()}) or {}
            except Exception as ex:  # noqa: BLE001
                return False, True, str(ex)
            if gh.get("ready"):
                return True, True, gh
            return False, False, gh

        if hook.action == "link_power_grid":
            if callable(power_linker):
                res = power_linker(hook.params)
                if isinstance(res, dict) and res.get("linked"):
                    return True, True, res
                return False, False, res
            return False, False, "power_linker unavailable"

        return False, True, f"未知钩子动作：{hook.action}"
