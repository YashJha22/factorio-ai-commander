"""仪表盘压缩：最坏情况也不超过 500 Token；正常情况不截断。"""

from __future__ import annotations

from server.geometry.bus_layout import BusManager
from server.rules.gamedata import bundled
from server.perception.compressor import DashInput, build_dashboard, estimate_tokens, lane_sample_positions

D = bundled()


def big_state() -> dict:
    return {
        "tick": 3600 * 60 * 5 + 3600 * 7,
        "players": 3,
        "research": {"current": "automation-2", "progress": 0.4567, "queue": [f"tech-{i}" for i in range(10)],
                     "researched": 42},
        "power": {"satisfaction": 0.73, "networks": [{"satisfaction": 0.5 + i / 20} for i in range(8)]},
        "jobs": [{"id": i, "state": "blocked", "total": 300, "counts": {"done": i, "exists": 2},
                  "missing": {"assembling-machine-2": 12, "fast-inserter": 40, "transport-belt": 100, "pipe": 3}}
                 for i in range(30)],
        "production": {f"item-number-{i}": {"made": 1234.5 + i, "used": 999.1} for i in range(40)},
        "agents": [{"id": f"a{i}", "state": "working", "task": "build", "pos": {"x": 123.4, "y": -567.8},
                    "health": 0.5} for i in range(6)],
        "belts": [{"id": f"lane{i}", "saturation": 0.81} for i in range(24)],
    }


def big_bus() -> BusManager:
    items = [f"item-number-{i}" for i in range(24)]
    return BusManager.create(-100, 50, items, supply={k: 13.3 for k in items}, data=D)


def test_worst_case_under_budget() -> None:
    bm = big_bus()
    plans = [{"id": f"p{i}", "product": "logistic-science-pack", "done": i, "total": 12, "next": "s3-gear"}
             for i in range(5)]
    d = build_dashboard(DashInput(state=big_state(), bus=bm.state, events={"pending": 99, "wake": ["a", "b", "c", "d", "e"]},
                                  plans=plans), 500)
    assert estimate_tokens(d) <= 500
    assert d["t"] == "5h07"
    assert d["pwr"]["sat"] == 73
    assert d.get("trim") == 1


def test_small_state_untrimmed() -> None:
    st = {"tick": 60, "research": {"current": "automation", "progress": 0.1}, "power": {"networks": []},
          "production": {"iron-plate": {"made": 10, "used": 4}}}
    d = build_dashboard(DashInput(state=st), 500)
    assert "trim" not in d
    assert d["pwr"] == "none"
    assert d["prod"] == {"fe": [10, 4]}
    assert d["res"]["cur"] == "automation"


def test_tiny_budget_still_valid() -> None:
    d = build_dashboard(DashInput(state=big_state(), bus=big_bus().state), 120)
    assert estimate_tokens(d) <= 120
    assert "t" in d


def test_lane_samples_have_ids() -> None:
    bm = BusManager.create(0, 0, ["iron-plate", "copper-plate"], data=D)
    bm.state.end_x = 40
    s = lane_sample_positions(bm.state)
    assert [x["id"] for x in s] == ["lane0", "lane1"]
    assert all(len(x["positions"]) > 0 for x in s)


def test_space_age_dashboard_surface_aliases_and_tight_budget() -> None:
    """Space Age 仪表盘：外星球输出 surf 且极限预算截断时仍保留 surf；SA 科技包/机器缩写紧凑压入 500 Token。"""
    st = big_state()
    st["surface"] = "aquilo"
    st["production"] = {
        "metallurgic-science-pack": {"made": 60, "used": 30},
        "electromagnetic-science-pack": {"made": 50, "used": 25},
        "agricultural-science-pack": {"made": 40, "used": 20},
        "cryogenic-science-pack": {"made": 30, "used": 15},
        "promethium-science-pack": {"made": 10, "used": 5},
    }
    st["jobs"] = [{
        "id": 1, "state": "blocked", "total": 20, "counts": {"done": 5, "exists": 0},
        "missing": {"cryogenic-plant": 2, "fusion-reactor": 1, "heating-tower": 4},
    }]
    st["agents"] = [{"id": "main", "state": "working", "task": "build", "pos": {"x": 10, "y": 20}, "surface": "vulcanus"}]

    d = build_dashboard(DashInput(state=st), 500)
    assert d["surf"] == "aquilo"
    assert estimate_tokens(d) <= 500
    assert set(d["prod"]) == {"meta", "em", "agri", "cryo", "prom"}
    assert d["jobs"][0][3] == {"ht": 4, "cryo-p": 2, "f-rx": 1}
    assert d["ag"][0][-1] == "vulcanus"

    # 极限预算（80 Token）仍保留 surf 字段，不丢失当前星球上下文
    d_tiny = build_dashboard(DashInput(state=st, bus=big_bus().state), 80)
    assert estimate_tokens(d_tiny) <= 80
    assert d_tiny.get("surf") == "aquilo" and d_tiny.get("trim") == 1
