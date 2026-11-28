"""v2 后期模块化全栈集成测试：EndgameMixin（Stage 2/3A/3B/4A/4B）与 Commander 端到端接线。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.execution.runtime import FactoryRuntime as Commander
from server.core.utils import CommandError
from server.core.config import Settings
from server.rules.gamedata import GameData
from tests.test_sa_defense import SAFakeGame
from tests.test_space_age import _tech as _sa_tech


class _EndgameFakeGame(SAFakeGame):
    def __init__(self) -> None:
        super().__init__()
        self.agents: dict[str, dict[str, Any]] = {}
        self.claims: dict[str, str] = {}
        self.train_setups: list[dict[str, Any]] = []
        self.custom_grid: list[str] | None = None

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        if cmd == "scan_area" and self.custom_grid is not None:
            self.calls.append((cmd, args))
            (x0, y0), (x1, y1) = args["area"]
            return {"x0": x0, "y0": y0, "w": x1 - x0, "h": y1 - y0, "rows": self.custom_grid}
        if cmd == "spawn_ai_engineer":
            self.calls.append((cmd, args))
            aid = str(args.get("id") or "main")
            surf = str(args.get("surface") or "nauvis")
            rec = {
                "id": aid,
                "name": args.get("name") or aid,
                "role": args.get("role") or "builder",
                "task_desc": args.get("task") or args.get("task_desc") or "",
                "zone": args.get("zone") or "",
                "area": args.get("area"),
                "active": args.get("active", True),
                "surface": surf,
                "pos": {"x": float(args.get("x") or 0.0), "y": float(args.get("y") or 0.0)},
                "alive": True,
                "health": 1.0,
                "state": "IDLE",
                "busy": False,
                "claimed_job": None,
                "queue": 0,
            }
            self.agents[aid] = rec
            return dict(rec)
        if cmd == "agent_status":
            self.calls.append((cmd, args))
            aid = args.get("id")
            if aid:
                return dict(self.agents[aid]) if aid in self.agents else {"id": aid, "alive": False, "state": "DEAD", "busy": False}
            return [dict(v) for v in self.agents.values()]
        if cmd == "agent_assign":
            self.calls.append((cmd, args))
            aid = str(args.get("id") or "")
            rec = self.agents[aid]
            for k in ("role", "zone", "area", "active", "name"):
                if k in args and args[k] is not None:
                    rec[k] = args[k]
            if "task" in args and args["task"] is not None:
                rec["task_desc"] = args["task"]
            return dict(rec)
        if cmd == "agent_claim":
            self.calls.append((cmd, args))
            aid = str(args.get("id") or "")
            jid = str(args.get("job_id") or "")
            if jid in self.claims:
                return {"claimed": False, "owner": self.claims[jid], "reason": "job_already_claimed"}
            rec = self.agents[aid]
            if rec.get("claimed_job"):
                return {"claimed": False, "owner": aid, "reason": "agent_already_claimed"}
            self.claims[jid] = aid
            rec["claimed_job"] = jid
            rec["busy"] = True
            return {"claimed": True, "id": aid, "job_id": jid}
        if cmd == "agent_release":
            self.calls.append((cmd, args))
            aid = args.get("id")
            jid = args.get("job_id")
            if aid and aid in self.agents:
                old = self.agents[aid].get("claimed_job")
                self.agents[aid]["claimed_job"] = None
                self.agents[aid]["busy"] = False
                if old:
                    self.claims.pop(old, None)
            if jid:
                owner = self.claims.pop(str(jid), None)
                if owner and owner in self.agents:
                    self.agents[owner]["claimed_job"] = None
                    self.agents[owner]["busy"] = False
            return {"released": True}
        if cmd == "agent_remove":
            self.calls.append((cmd, args))
            aid = str(args.get("id") or "")
            existed = aid in self.agents
            self.agents.pop(aid, None)
            return {"removed": existed, "id": aid, "cancelled_jobs": []}
        if cmd == "setup_train":
            self.calls.append((cmd, args))
            self.train_setups.append(args)
            return {"ok": True, "train_id": 101, "interrupts_ok": True, "group": args.get("group")}
        if cmd == "rail_network_summary":
            self.calls.append((cmd, args))
            return {
                "surface": args.get("surface", "nauvis"),
                "groups": {},
                "totals": {"stops": 0, "trains": 0, "no_path_trains": 0, "destination_full_trains": 0, "low_fuel_trains": 0},
            }
        return super().call(cmd, args)


def test_endgame_mixin_bot_mall_bot_cell_beacons_molten_and_quality(tmp_path: Path) -> None:
    sa = GameData.load_space_age()
    g = _EndgameFakeGame()
    c = Commander(Settings(state_file=tmp_path / "base_state.json"), g, data=sa)
    c.live = True
    c.tech = _sa_tech(True)
    # 校验 gamedata 全局禁止 quality-module 放入插件塔
    assert sa.beacon_module_fits("speed-module-3") is True
    assert sa.beacon_module_fits("quality-module-3") is False

    # 1) Bot Mall + Bot Production
    mall = c.plan_mall(tier="mid", cols=6, include_feeder=True, build=True, build_mode="instant")
    assert mall["ready"] is True and mall["built"] is True
    assert mall["bom"].get("requester-chest", 0) > 0 and mall["bom"].get("passive-provider-chest", 0) > 0

    bcell = c.plan_bot_production("beacon", rate=0.5, beacons=4, stock_limit=50, build=True, build_mode="instant")
    assert bcell["ready"] is True and bcell["built"] is True

    # 2) Convex Robonet Grid（全陆地正常建，宽海拒绝凹形大网）
    grid_ok = c.build_robonet_grid(0, 0, 60, 60, include_feeder=True, build_mode="instant")
    assert grid_ok["ok"] is True and grid_ok["convex"] is True and grid_ok["built"] is True
    assert len(grid_ok["roboports"]) >= 1

    # 3) High-Density 8-Beacon Sandwich Block
    hb = c.build_high_beacon_block("electronic-circuit", machines=4, beacons_per_machine=8, feeding="belt", build=True, build_mode="instant")
    assert hb["ok"] is True and hb["coverage_ok"] is True and hb["built"] is True

    # 4) Molten Foundry Smelter + Local Casting
    smelt = c.build_molten_foundry("molten-iron", rate=500.0, mode="smelter", build=True, build_mode="instant")
    assert smelt["ok"] is True and smelt["mode"] == "smelter" and smelt["built"] is True
    cast = c.build_molten_foundry("iron-plate", rate=90.0, mode="casting", beacons_per_machine=4, build=True, build_mode="instant")
    assert cast["ok"] is True and cast["mode"] == "casting" and cast["built"] is True

    # 5) Isolated Quality Upcycle Block
    up = c.plan_quality_upcycle("electronic-circuit", target_quality="legendary", target_rate=0.02, output_cap=30, build=True, build_mode="instant")
    assert up["ok"] is True and up["isolated"] is True and up["built"] is True
    assert up["raw_input_multiplier"] > 10.0


def test_endgame_mixin_dual_track_rail_and_player_controlled_engineers(tmp_path: Path) -> None:
    sa = GameData.load_space_age()
    g = _EndgameFakeGame()
    c = Commander(Settings(state_file=tmp_path / "base_state.json"), g, data=sa)
    c.live = True
    c.tech = _sa_tech(True)

    # 1) 双轨铁路干线网：建 [L] / [U] / [Refuel] 站 + 发车带 2.1 加油中断
    st_l = c.build_rail_network_station("load", "iron-plate", x=0, y=0, wagons=2, build_mode="instant")
    st_u = c.build_rail_network_station("unload", "iron-plate", x=80, y=0, wagons=2, build_mode="instant")
    st_r = c.build_rail_network_station("refuel", x=40, y=40, build_mode="instant")
    assert st_l["ok"] is True and st_u["ok"] is True and st_r["ok"] is True
    seg = c.build_rail_network_segment("t_junction", x=120, y=0, build_mode="instant")
    assert seg["ok"] is True
    tr = c.dispatch_network_train("iron-plate", count=1, fuel_item="rocket-fuel", build_mode="instant")
    assert tr["ok"] is True
    assert g.train_setups and g.train_setups[-1]["interrupts"][0]["targets"][0]["station"] == "[Refuel]"
    st = c.rail_network_status()
    assert len(st["local"]["stations"]) == 3

    # 2) 玩家自主决定多 AI 虚拟工程师（不传显式配置时必须拒绝，绝不擅自自动开默认角色）
    with pytest.raises(CommandError):
        c.manage_engineers("spawn")
    assert c.engineer_swarm_status()["total"] == 0

    # 玩家明确决定开 2 个工程师：b1 建主总线 + d1 守北防线
    cfg = c.manage_engineers(
        "configure",
        roster=[
            {"id": "b1", "role": "builder", "task": "扩建主总线与绿板区", "zone": "main"},
            {"id": "d1", "role": "defender", "task": "北墙巡防与自动补弹维修", "zone": "north_wall"},
        ],
    )
    assert cfg["ok"] is True and len(cfg["engineers"]) == 2
    # 防御维修自动路由给玩家创建的 defender d1（不打断 builder b1）
    c.repair_defense(build_mode="character")
    rep_calls = [a for cmd, a in g.calls if cmd == "repair_defense"]
    assert rep_calls and rep_calls[-1]["agent"] == "d1"

    # 玩家随时重新指派或撤回工程师
    upd = c.manage_engineers("assign", agent_id="b1", task="改建火电与化工区", zone="south_chem")
    assert upd["engineer"]["task"] == "改建火电与化工区"
    rem = c.manage_engineers("remove", agent_id="d1")
    assert rem["ok"] is True and rem["removed"] == "d1"
    assert c.engineer_swarm_status()["total"] == 1


def test_mcp_endgame_tools_signature_parity() -> None:
    import inspect

    from server.interface import DEFAULT_REGISTRY
    from server.interface import mcp_server as ms

    mcp = ms.build_server()
    tools = mcp._tool_manager._tools
    for name in ("world_context", "plan_factory", "plan_logistics", "manage_engineers"):
        assert name in tools, f"MCP 缺少终局原语工具 {name}"
        tdef = DEFAULT_REGISTRY.get(name)
        tsig = inspect.signature(tools[name].fn)
        assert list(tsig.parameters.keys()) == list(tdef.input_model.model_fields.keys())
