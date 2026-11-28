"""跨星球太空平台物流编排（Task B）与新增 Lua API 静态合规测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.execution.runtime import FactoryRuntime as Commander
from server.core.utils import CommandError
from server.core.config import Settings
from server.rules.gamedata import GameData
from tests.test_commander import FakeGame
from tests.test_space_age import _tech as _sa_tech


class InterplanetaryFakeGame(FakeGame):
    """模拟太空平台状态、枢纽物流请求、目标星着陆台与航线时刻表的假游戏桥。"""

    def __init__(self) -> None:
        super().__init__()
        self.platform_states: dict[str, dict[str, Any]] = {}
        self.pads_by_surface: dict[str, list[dict[str, Any]]] = {}
        self.request_calls: list[dict[str, Any]] = []
        self.landing_calls: list[dict[str, Any]] = []
        self.schedule_calls: list[dict[str, Any]] = []

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "platform_status":
            name = str(args.get("name") or "")
            return dict(self.platform_states.get(name, {"exists": True, "hub": True, "thrusters": 2,
                                                        "turrets": {"gun": 4, "rocket": 0}, "entities": {}}))
        if cmd == "platform_requests":
            self.request_calls.append(dict(args))
            items = dict(args.get("items") or {})
            return {"ok": True, "name": args.get("name"), "planet": args.get("planet"),
                    "count": len(items), "items": items}
        if cmd == "landing_pads":
            surf = str(args.get("surface") or "nauvis")
            return {"pads": list(self.pads_by_surface.get(surf, []))}
        if cmd == "landing_request":
            self.landing_calls.append(dict(args))
            return {"pads": [{"x": p[0], "y": p[1], "items": args.get("items")} for p in args.get("pads") or []]}
        if cmd == "platform_schedule":
            self.schedule_calls.append(dict(args))
            recs = list(args.get("records") or args.get("schedule") or [])
            return {"ok": True, "name": args.get("name"), "paused": bool(args.get("paused", False)),
                    "records_set": len(recs), "stops": len(recs)}
        return super().call(cmd, args)


def _make_commander(tmp_path: Path, g: InterplanetaryFakeGame) -> Commander:
    c = Commander(Settings(state_file=tmp_path / "base_state.json"), g, data=GameData.load_space_age())
    c.live = True
    c.tech = _sa_tech(True)
    return c


def test_setup_interplanetary_route_happy_path_inner_planets(tmp_path: Path) -> None:
    """内行星航线（Nauvis → Vulcanus）完整闭环：设枢纽请求 + 配目标星 AI 着陆台 + 写 2 站 2.1 时刻表。"""
    g = InterplanetaryFakeGame()
    g.platform_states["货船-1"] = {
        "exists": True, "hub": True, "thrusters": 2,
        "turrets": {"gun": 4, "rocket": 0},
        "entities": {"gun-turret": 4, "thruster": 2},
    }
    g.pads_by_surface["vulcanus"] = [{"x": 12.0, "y": -8.0, "ai": True, "items": {}, "requests": []}]
    c = _make_commander(tmp_path, g)

    items = {"tungsten-plate": 200, "calcite": 500}
    res = c.setup_interplanetary_route(
        "货船-1", from_planet="nauvis", to_planet="vulcanus", items=items, wait_ticks=1200, paused=False,
    )
    assert res["ok"] is True
    assert res["from_planet"] == "nauvis" and res["to_planet"] == "vulcanus"
    assert res["items"] == items
    assert res["warnings"] == []

    # 1) platform_requests 从起点星导入
    assert len(g.request_calls) == 1
    assert g.request_calls[0]["name"] == "货船-1"
    assert g.request_calls[0]["planet"] == "nauvis"
    assert g.request_calls[0]["items"] == items
    assert g.request_calls[0]["clear_group"] == "fai:nauvis->vulcanus"

    # 2) landing_request 配在目标星 AI 着陆台上，从目标星轨道进口
    assert len(g.landing_calls) == 1
    assert g.landing_calls[0]["surface"] == "vulcanus"
    assert g.landing_calls[0]["planet"] == "vulcanus"
    assert g.landing_calls[0]["pads"] == [[12.0, -8.0]]
    assert g.landing_calls[0]["items"] == items

    # 3) 2 站 Factorio 2.1 时刻表：起点 >= 装齐 OR inactivity；终点 = 0 卸空 OR inactivity
    assert len(g.schedule_calls) == 1
    assert g.schedule_calls[0]["paused"] is False
    recs = g.schedule_calls[0]["records"]
    assert [r["station"] for r in recs] == ["nauvis", "vulcanus"]
    load_w = recs[0]["wait_conditions"]
    assert load_w[0] == {
        "type": "item_count", "compare_type": "and",
        "condition": {"first_signal": {"type": "item", "name": "calcite"}, "comparator": ">=", "constant": 500},
    }
    assert load_w[1] == {
        "type": "item_count", "compare_type": "and",
        "condition": {"first_signal": {"type": "item", "name": "tungsten-plate"}, "comparator": ">=", "constant": 200},
    }
    assert load_w[2] == {"type": "inactivity", "compare_type": "or", "ticks": 1200}

    unload_w = recs[1]["wait_conditions"]
    assert unload_w[0]["condition"]["comparator"] == "=" and unload_w[0]["condition"]["constant"] == 0
    assert unload_w[1]["condition"]["comparator"] == "=" and unload_w[1]["condition"]["constant"] == 0
    assert unload_w[2] == {"type": "inactivity", "compare_type": "or", "ticks": 1200}


def test_setup_interplanetary_route_aquilo_safety_warnings_and_cruiser_clear(tmp_path: Path) -> None:
    """阿奎罗航线安全检查：缺火箭炮塔/核聚变供电清晰告警；完整 aquilo_cruiser 零告警。"""
    g = InterplanetaryFakeGame()
    g.pads_by_surface["aquilo"] = [{"x": 0.0, "y": 0.0, "ai": True}]
    g.pads_by_surface["nauvis"] = [{"x": 4.0, "y": 4.0, "ai": True}]

    # 1) 仅有普通机枪炮塔和太阳能的内行星货船强闯 Aquilo → 两条安全告警
    g.platform_states["轻型货船"] = {
        "exists": True, "hub": True, "thrusters": 2,
        "turrets": {"gun": 4, "rocket": 0},
        "entities": {"gun-turret": 4, "solar-panel": 12},
    }
    c = _make_commander(tmp_path, g)
    res_warn = c.setup_interplanetary_route(
        "轻型货船", from_planet="nauvis", to_planet="aquilo", items={"heat-pipe": 100}, paused=True,
    )
    assert res_warn["ok"] is True
    assert any("火箭炮塔" in w for w in res_warn["warnings"])
    assert any("核反应堆或聚变反应堆" in w for w in res_warn["warnings"])
    assert g.schedule_calls[-1]["paused"] is True

    # 2) 具备火箭炮塔 + 核反应堆的巡洋舰往返 Aquilo → 0 告警
    g.platform_states["阿奎罗巡洋舰"] = {
        "exists": True, "hub": True, "thrusters": 2,
        "turrets": {"gun": 4, "rocket": 3},
        "entities": {"gun-turret": 4, "rocket-turret": 3, "nuclear-reactor": 1},
    }
    res_ok = c.setup_interplanetary_route(
        "阿奎罗巡洋舰", from_planet="aquilo", to_planet="nauvis",
        items={"cryogenic-science-pack": 1000}, layout_hint="aquilo_cruiser",
    )
    assert res_ok["ok"] is True
    assert res_ok["warnings"] == []


def test_setup_interplanetary_route_missing_and_human_landing_pads(tmp_path: Path) -> None:
    """目标星无着陆台告警暂存；仅有玩家着陆台时严格遵守人类建筑保护绝不修改。"""
    g = InterplanetaryFakeGame()
    g.platform_states["货船-2"] = {
        "exists": True, "hub": True, "thrusters": 2,
        "turrets": {"gun": 4}, "entities": {"gun-turret": 4},
    }
    c = _make_commander(tmp_path, g)

    # 1) 目标星 Fulgora 无任何着陆台
    g.pads_by_surface["fulgora"] = []
    r1 = c.setup_interplanetary_route("货船-2", "nauvis", "fulgora", {"accumulator": 50}, wait_ticks=0)
    assert r1["ok"] is True
    assert r1["landing"]["skipped"] == "no_landing_pad"
    assert any("尚未建造货运着陆台" in w for w in r1["warnings"])
    assert g.landing_calls == []
    # wait_ticks=0 时不附加 inactivity 兜底条件
    assert len(r1["schedule"]["records"][0]["wait_conditions"]) == 1
    assert len(r1["schedule"]["records"][1]["wait_conditions"]) == 1

    # 2) 目标星 Gleba 仅有非 AI（玩家）着陆台 → 绝不调用 landing_request
    g.pads_by_surface["gleba"] = [{"x": 50.0, "y": 50.0, "ai": False}]
    r2 = c.setup_interplanetary_route("货船-2", "nauvis", "gleba", {"bioflux": 200})
    assert r2["ok"] is True
    assert r2["landing"]["skipped"] == "non_ai_pad_only"
    assert any("非 AI 货运着陆台" in w for w in r2["warnings"])
    assert g.landing_calls == []


def test_setup_interplanetary_route_validation_errors(tmp_path: Path) -> None:
    """非法起止星、同星往返、空货单、非正数量、负等待时长与不存在的平台全部明确报 CommandError。"""
    g = InterplanetaryFakeGame()
    g.platform_states["不存在"] = {"exists": False}
    c = _make_commander(tmp_path, g)

    with pytest.raises(CommandError, match="同一颗星球"):
        c.setup_interplanetary_route("货船-1", "nauvis", "nauvis", {"iron-plate": 100})
    with pytest.raises(CommandError, match="起点星球无效"):
        c.setup_interplanetary_route("货船-1", "mars", "vulcanus", {"iron-plate": 100})
    with pytest.raises(CommandError, match="终点星球无效"):
        c.setup_interplanetary_route("货船-1", "nauvis", "space-platform", {"iron-plate": 100})
    with pytest.raises(CommandError, match="不能为空"):
        c.setup_interplanetary_route("货船-1", "nauvis", "vulcanus", {})
    with pytest.raises(CommandError, match="必须大于 0"):
        c.setup_interplanetary_route("货船-1", "nauvis", "vulcanus", {"iron-plate": 0})
    with pytest.raises(CommandError, match="wait_ticks"):
        c.setup_interplanetary_route("货船-1", "nauvis", "vulcanus", {"iron-plate": 10}, wait_ticks=-1)
    with pytest.raises(CommandError, match="尚未创建"):
        c.setup_interplanetary_route("不存在", "nauvis", "vulcanus", {"iron-plate": 10})


def test_lua_train_and_platform_modules_api_compliance() -> None:
    """静态检查 train.lua 与 platform.lua 零 Factorio 2.1 禁用模式且包含全部新增接口。"""
    from tools.check_lua_api import FORBIDDEN, strip_lua

    root = Path(__file__).resolve().parents[1] / "mod" / "factorio_ai_bridge" / "modules"
    train_src = (root / "train.lua").read_text(encoding="utf-8")
    plat_src = (root / "platform.lua").read_text(encoding="utf-8")

    for fname, raw in (("train.lua", train_src), ("platform.lua", plat_src)):
        cleaned = strip_lua(raw)
        for ln, line in enumerate(cleaned.splitlines(), 1):
            for rx, why in FORBIDDEN:
                assert not rx.search(line), f"{fname}:{ln} 触发禁用规则 {why}: {line}"

    # 关键新增 2.1 特性校验
    assert "request_fuel" in train_src
    assert "item-request-proxy" in train_src
    assert "defines.inventory.fuel" in train_src
    assert "fluid_wagons" in train_src
    assert "get_fluid_contents" in train_src
    assert "function P.set_requests" in plat_src
    assert "import_from" in plat_src
    assert "get_logistic_sections" in plat_src
