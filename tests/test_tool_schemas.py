"""L9 14 原语工具强类型子模型 Schema、白名单校验与多协议（OpenAI/Anthropic/Gemini/MCP）兼容性专项测试。"""

from __future__ import annotations

import asyncio
import json
from typing import Any, get_args

import jsonschema
import pytest

from server.core.utils import CommandError
from server.interface import (
    DEFAULT_REGISTRY,
    INSTRUCTIONS,
    SYSTEM_PROMPT,
    load_tool_specs,
    mcp_server,
)
from server.interface.agent_loop import (
    AnthropicAdapter,
    GeminiAdapter,
    OpenAIAdapter,
    ToolDispatcher,
    _gemini_schema,
)
from server.interface.registry import VariantArgsModel
from server.interface.tools import (
    DemolisherTierArg,
    EngineerRoleArg,
    HighBeaconMachineArg,
    PlanBotCellSpec,
    PlanFactoryArgs,
    PlanProductionSpec,
    PlanetArg,
    PlatformLayoutArg,
    PowerSourceArg,
    TurretModeArg,
    UpgradeKindArg,
)

GEMINI_ALLOWED_SCHEMA_KEYS: frozenset[str] = frozenset({
    "type",
    "format",
    "description",
    "nullable",
    "enum",
    "maxItems",
    "minItems",
    "properties",
    "required",
    "items",
    "minimum",
    "maximum",
})

# 每个分支构造一份最小合法负载（用于在全量遍历测试中组合注入未知键、验证正反路径）
MINIMAL_VALID_PAYLOADS: dict[str, dict[str, dict[str, Any]]] = {
    "world_observe": {
        "dashboard": {},
        "resources": {"radius": 64},
        "audit": {"radius": 96},
        "supply_points": {"item": "iron-plate"},
        "map_tags": {},
        "lane_spare": {"samples": 2, "interval_s": 0},
        "planet_status": {"surface": "nauvis"},
        "hazard_status": {"surface": "vulcanus"},
        "surfaces": {},
        "districts": {"surface": "nauvis"},
        "capability": {"surface": "nauvis", "build_mode": "ghost"},
    },
    "world_context": {
        "switch_surface": {},
        "list_districts": {},
        "create_district": {"origin_x": 0, "origin_y": 0},
        "switch_district": {"bus_id": "main"},
        "init_bus": {"origin_x": 0, "origin_y": 0, "initial_lanes": ["iron-plate"]},
    },
    "plan_factory": {
        "production": {"product": "iron-plate", "rate": 15.0},
        "research": {"tech": "automation", "labs": 4},
        "nuclear": {"target_mw": 160.0},
        "mall": {"tier": "mid", "cols": 8},
        "bot_cell": {"product": "electronic-circuit", "rate": 2.0, "beacons": 4},
        "quality_upcycle": {"recipe": "electronic-circuit", "target_quality": "legendary"},
        "smelting": {"resource": "iron-plate", "target_belts": 2.0},
        "module": {"product": "iron-gear-wheel", "target_rate": 4.0},
        "high_beacon": {"recipe": "electronic-circuit", "machines": 4, "beacons_per_machine": 8},
        "molten_foundry": {"product": "iron-plate", "rate": 45.0, "mode": "casting"},
        "power": {"target_mw": 40.0, "kind": "steam"},
    },
    "plan_logistics": {
        "mining": {"items": ["iron-ore"], "x": 10, "y": 20, "direction": "e"},
        "check_mines": {"repair": False},
        "power_link": {"dry_run": True},
        "supply_ports": {"plan_id": "p6"},
        "rail_direct": {"resource": "iron-ore", "rate": 15.0, "elevated": "auto"},
        "rail_station": {"kind": "load", "item": "iron-ore"},
        "rail_segment": {"kind": "straight", "x": 0, "y": 0, "length": 32, "direction": "e"},
        "rail_dispatch": {"item": "iron-ore", "count": 2},
        "robonet": {"area": [0, 0, 100, 100]},
        "trains_status": {},
        "rail_network_status": {"low_fuel_threshold": 15},
    },
    "plan_defense": {
        "plan": {"threat_radius": 300, "walls": True},
        "demolisher_killbox": {"target_x": 120.5, "target_y": -80.0},
        "status": {"low": 15},
        "resupply": {"min_ammo": 10, "fill": 40},
        "repair": {"all_entities": False},
        "maintain": {"min_ammo": 10, "fill": 50, "repair": True},
    },
    "evolve_factory": {
        "upgrade_research": {"apply": True},
        "plan_upgrade": {"kinds": ["belt"]},
        "upgrade_factory": {"kinds": ["belt"], "build_mode": "ghost"},
        "plan_modules": {"policy": "auto", "samples": 2, "interval_s": 0},
        "fill_modules": {"policy": "prod", "samples": 1, "interval_s": 0, "build_mode": "ghost"},
        "plan_beacons": {"max_beacons": 12, "power": "steam"},
        "add_beacons": {"max_beacons": 12, "build_mode": "ghost"},
        "add_gas_sink": {"module_id": "oil-1", "apply": True},
        "add_meters": {"module_id": "m1", "apply": True},
    },
    "space_ops": {
        "plan_platform": {"layout": "basic", "horizon_s": 1800.0},
        "launch_platform": {"name": "AI 平台 1", "layout": "basic"},
        "status": {"name": "AI 平台 1"},
        "set_schedule": {"name": "AI 平台 1", "schedule": [{"station": "nauvis"}]},
        "setup_route": {"name": "货船 1", "from_planet": "nauvis", "to_planet": "vulcanus", "items": {"iron-plate": 100}},
        "quotas": {},
        "quota_add": {"module_id": "silo-1", "n": 10},
    },
    "execute_plan": {
        "run": {"max_steps": 10, "build_mode": "ghost"},
        "ghost_status": {"action": "ghost_status"},
        "activate_trains": {"action": "activate_trains", "build_mode": "ghost"},
        "set_research": {"action": "set_research", "tech_name": "automation"},
        "flush_hooks": {"action": "flush_hooks", "on_event": "hub_ready"},
        "resume_jobs": {"action": "resume_jobs"},
    },
    "bootstrap_starter": {
        "power": {"boilers": 4},
        "red_science": {"boilers": 4, "target_rate": 0.5, "target_labs": 4, "verify_tech": "military"},
    },
    "manage_engineers": {
        "status": {"surface": "nauvis"},
        "configure": {"roster": [{"id": "b1", "role": "builder"}]},
        "spawn": {"count": 2, "role": "builder", "task": "扩建铁板"},
        "add": {"agent_id": "b2", "role": "builder"},
        "assign": {"agent_id": "b2", "task": "修防线", "active": True},
        "remove": {"agent_id": "b2"},
        "control_agent": {"agent_action": "status", "params": {}},
    },
}


class _SpyRuntime:
    """记录工具路由实际下发的方法名与参数，用于验证所有分支端到端强类型透传。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.s = type("_S", (), {"surface": "nauvis"})()
        self.watcher = None
        self.bus_compiler = self

    def capability_profile(self, **kwargs: Any) -> Any:
        self.calls.append(("capability_profile", (), kwargs))
        return type("_Cap", (), {"model_dump": lambda self: {"ok": True, **kwargs}})()

    def __getattr__(self, name: str) -> Any:
        def _record(*args: Any, **kwargs: Any) -> dict[str, Any]:
            self.calls.append((name, args, kwargs))
            return {"called": name, "args": list(args), "kwargs": kwargs}

        return _record


def _audit_gemini_node(node: Any, path: str) -> list[str]:
    issues: list[str] = []
    if not isinstance(node, dict):
        return issues
    for k in node:
        if k not in GEMINI_ALLOWED_SCHEMA_KEYS:
            issues.append(f"{path}: Gemini 不支持的键 {k!r}")
    typ = node.get("type")
    if typ is None:
        issues.append(f"{path}: 缺少 type 字段：{node}")
    if typ == "array":
        items = node.get("items")
        if not isinstance(items, dict) or "type" not in items:
            issues.append(f"{path}: array 缺少带 type 的 items：{items}")
        else:
            issues.extend(_audit_gemini_node(items, f"{path}.items"))
    if typ == "object":
        props = node.get("properties")
        if not isinstance(props, dict) or not props:
            issues.append(f"{path}: Gemini v1beta 禁止 object 缺失或包含空 properties={{}}：{node}")
        else:
            for pk, pv in props.items():
                issues.extend(_audit_gemini_node(pv, f"{path}.properties.{pk}"))
            for req in node.get("required", []):
                if req not in props:
                    issues.append(f"{path}: required 键 {req!r} 不在 properties 中")
    if "enum" in node and typ != "string":
        issues.append(f"{path}: enum 不能用于非 string 类型 {typ!r}")
    return issues


def test_all_10_variant_tools_have_complete_strict_submodels_and_rich_schemas() -> None:
    """守卫：10 个判别分支工具的子模型映射 100% 覆盖全部 Literal 分支，且均关闭 extra、无空黑盒 dict Schema。"""
    variant_tools = [t for t in DEFAULT_REGISTRY.all_tools() if issubclass(t.input_model, VariantArgsModel)]
    assert len(variant_tools) == 10
    assert {t.name for t in variant_tools} == set(MINIMAL_VALID_PAYLOADS)

    for tdef in variant_tools:
        cls = tdef.input_model
        vspec = cls.variant_spec
        assert set(vspec.variants) == set(MINIMAL_VALID_PAYLOADS[tdef.name])

        # 若判别字段位于顶层，必须与 Literal 枚举 1:1 完全一致
        if vspec.discriminator is not None:
            ann = cls.model_fields[vspec.discriminator].annotation
            assert set(get_args(ann)) == set(vspec.variants), f"{tdef.name} 判别子模型与 Literal 漂移"

        # 每个分支子模型都必须严格 extra="forbid"
        for vname, sub_model in vspec.variants.items():
            assert sub_model.model_config.get("extra") == "forbid", f"{tdef.name}.{vname} 未启用 extra='forbid'"

        # 导出的 JSON Schema 必须包含非空 typed properties、additionalProperties=False 与全分支图例
        schema = tdef.parameters_schema()
        jsonschema.Draft202012Validator.check_schema(schema)
        assert schema.get("additionalProperties") is False
        payload_schema = schema["properties"][vspec.payload_field]
        assert payload_schema["type"] == "object"
        assert payload_schema["additionalProperties"] is False
        assert payload_schema["properties"], f"{tdef.name}.{vspec.payload_field} 不得为空黑盒对象"
        desc = payload_schema["description"]
        for vname in vspec.variants:
            assert f"{vname}=" in desc, f"{tdef.name} Schema 图例缺少分支 {vname}"

        # 零 $ref / $defs / title 残留
        raw = json.dumps(schema, ensure_ascii=False)
        assert "$ref" not in raw and "$defs" not in raw and '"title":' not in raw


def test_all_14_schemas_valid_across_openai_anthropic_gemini_and_mcp() -> None:
    """验证 14 个工具的 Schema 在 OpenAI/DeepSeek、Anthropic、Gemini 与 MCPServer 间 100% 同源合法。"""
    specs = load_tool_specs()
    assert len(specs) == 14

    oa = OpenAIAdapter.encode_tools(specs)
    an = AnthropicAdapter.encode_tools(specs)
    gm = GeminiAdapter.encode_tools(specs)

    assert len(oa) == 14 and len(an) == 14
    assert len(gm) == 1 and len(gm[0]["functionDeclarations"]) == 14

    # 1. OpenAI & Anthropic 全部通过 JSON Schema Draft 2020-12 校验，且零 $ref/$defs/title
    for tool_oa, tool_an in zip(oa, an, strict=True):
        assert tool_oa["function"]["name"] == tool_an["name"]
        assert tool_oa["function"]["parameters"] == tool_an["input_schema"]
        jsonschema.Draft202012Validator.check_schema(tool_oa["function"]["parameters"])
        dumped = json.dumps(tool_oa["function"]["parameters"], ensure_ascii=False)
        assert "$ref" not in dumped and "$defs" not in dumped and '"title":' not in dumped

    # 2. Gemini 严格子集逐节点校验零错误
    gemini_issues: list[str] = []
    for decl in gm[0]["functionDeclarations"]:
        assert "parameters" in decl
        gemini_issues.extend(_audit_gemini_node(decl["parameters"], decl["name"]))
    assert not gemini_issues, "Gemini Schema 不兼容：\n" + "\n".join(gemini_issues)

    # 验证 plan_factory 在 Gemini 中完整保留 product/rate/target_rate/beacons 等键名与说明
    gm_pf = next(d for d in gm[0]["functionDeclarations"] if d["name"] == "plan_factory")
    gm_pf_props = gm_pf["parameters"]["properties"]["spec"]["properties"]
    assert {"product", "rate", "target_rate", "tech", "resource", "recipe", "target_mw", "beacons"} <= set(gm_pf_props)
    assert "production={product*" in gm_pf["parameters"]["properties"]["spec"]["description"]

    # _gemini_schema 独立单元测试：支持展开 $defs/$ref 与 const->enum
    resolved = _gemini_schema({
        "$defs": {"Inner": {"type": "object", "properties": {"k": {"const": "v"}}, "additionalProperties": False}},
        "type": "object",
        "properties": {"sub": {"$ref": "#/$defs/Inner"}},
    })
    assert resolved == {"type": "object", "properties": {"sub": {"type": "object", "properties": {"k": {"enum": ["v"], "type": "string"}}}}}

    # 3. MCPServer list_tools 与 ToolRegistry 100% 同源同步（保留 default_factory 可空 anyOf 且内嵌完整 typed properties）
    mcp = mcp_server.build_server()
    mcp_tools = asyncio.run(mcp.list_tools())
    assert len(mcp_tools) == 14
    by_name = {t.name: t for t in mcp_tools}
    for tdef in DEFAULT_REGISTRY.all_tools():
        mt = by_name[tdef.name]
        jsonschema.Draft202012Validator.check_schema(mt.input_schema)
        raw_mcp = json.dumps(mt.input_schema, ensure_ascii=False)
        assert "$ref" not in raw_mcp and "$defs" not in raw_mcp and '"title":' not in raw_mcp
        if issubclass(tdef.input_model, VariantArgsModel):
            pf = tdef.input_model.variant_spec.payload_field
            p_node = mt.input_schema["properties"][pf]
            assert "anyOf" in p_node
            obj_branch = next(b for b in p_node["anyOf"] if b.get("type") == "object")
            reg_props = tdef.parameters_schema()["properties"][pf]["properties"]
            assert set(obj_branch["properties"]) == set(reg_props)
            assert obj_branch["additionalProperties"] is False

    # 4. SYSTEM_PROMPT 与 INSTRUCTIONS 同步反映严格白名单约束
    assert "rate" in SYSTEM_PROMPT and "未知键" in SYSTEM_PROMPT
    assert "白名单" in INSTRUCTIONS and "未知键" in INSTRUCTIONS


def test_user_issue1_plan_factory_production_target_rate_rejected_never_swallowed() -> None:
    """核心回归（Issue 1）：plan_factory(goal_type='production', spec={'product': 'iron-plate', 'target_rate': 15})
    绝不能静默按 rate=1.0 规划，必须立即抛 CommandError 指明未知键 target_rate 并列出合法键清单（含 rate）。
    """
    spy = _SpyRuntime()
    with pytest.raises(CommandError) as exc_info:
        DEFAULT_REGISTRY.dispatch(
            spy,  # type: ignore[arg-type]
            "plan_factory",
            {"goal_type": "production", "spec": {"product": "iron-plate", "target_rate": 15}},
        )
    msg = str(exc_info.value)
    assert "target_rate" in msg
    assert "未知键" in msg
    assert "允许的键" in msg
    assert "product*(必填)" in msg
    assert "rate" in msg
    assert spy.calls == []  # 绝未误触发 rt.plan_production

    # 直接构造 Pydantic 模型也同样强拦截
    with pytest.raises(CommandError, match="target_rate"):
        PlanFactoryArgs.model_validate({"goal_type": "production", "spec": {"product": "iron-plate", "target_rate": 15}})

    # 改成正确的 rate=15 立即精确透传 rate=15.0
    out = DEFAULT_REGISTRY.dispatch(
        spy,  # type: ignore[arg-type]
        "plan_factory",
        {"goal_type": "production", "spec": {"product": "iron-plate", "rate": 15}},
    )
    assert out["called"] == "plan_production"
    assert out["kwargs"]["product"] == "iron-plate"
    assert out["kwargs"]["rate"] == 15.0


def test_every_single_variant_rejects_unknown_keys_and_forwards_valid_payloads() -> None:
    """全覆盖矩阵：遍历全部 10 个分支工具的每一个合法分支（75 分支）：
    1) 最小合法负载必须成功校验并路由到对应 Runtime 方法；
    2) 注入未知键必须立即报 CommandError 并列出合法键清单（绝不静默吞参且绝不调用 Runtime）。
    """
    checked = 0
    for tname, variants in MINIMAL_VALID_PAYLOADS.items():
        tdef = DEFAULT_REGISTRY.get(tname)
        cls = tdef.input_model
        assert issubclass(cls, VariantArgsModel)
        vspec = cls.variant_spec

        for vname, valid_payload in variants.items():
            checked += 1
            base_args: dict[str, Any] = {}
            if vspec.discriminator is not None:
                base_args[vspec.discriminator] = vname
            # 补充顶层必填字段
            if tname == "world_context":
                if vname == "switch_surface":
                    base_args["surface"] = "vulcanus"
                elif vname == "create_district":
                    base_args["district"] = "east-1"
            if tname == "execute_plan" and vname == "run":
                base_args["plan_id"] = "plan-1"

            # 1) 合法负载通过强校验并精确路由
            spy_ok = _SpyRuntime()
            ok_args = {**base_args, vspec.payload_field: dict(valid_payload)}
            res = DEFAULT_REGISTRY.dispatch(spy_ok, tname, ok_args)  # type: ignore[arg-type]
            assert spy_ok.calls, f"{tname}({vname}) 合法负载未路由到 Runtime：{res}"

            # 2) 注入未知键必须立即拦截，零 Runtime 调用
            spy_bad = _SpyRuntime()
            bad_payload = {**valid_payload, "__unknown_hallucinated_key__": 42}
            bad_args = {**base_args, vspec.payload_field: bad_payload}
            with pytest.raises(CommandError) as exc_info:
                DEFAULT_REGISTRY.dispatch(spy_bad, tname, bad_args)  # type: ignore[arg-type]
            err = str(exc_info.value)
            assert "__unknown_hallucinated_key__" in err
            assert "未知键" in err
            assert "允许的键" in err
            assert spy_bad.calls == [], f"{tname}({vname}) 未知键被拦截前不应调用 Runtime"

    assert checked == 75


@pytest.mark.parametrize(
    ("tool", "args", "bad_key", "hint_key"),
    [
        # 同工具跨分支错传键名（外层 Schema properties 含该键，但当前分支子模型绝不允许！）
        ("plan_factory", {"goal_type": "research", "spec": {"tech": "automation", "product": "iron-plate"}}, "product", "tech"),
        ("plan_factory", {"goal_type": "nuclear", "spec": {"target_mw": 160, "kind": "nuclear"}}, "kind", "target_mw"),
        ("plan_factory", {"goal_type": "power", "spec": {"target_mw": 36, "smart_fuel": True}}, "smart_fuel", "kind"),
        ("world_observe", {"scope": "dashboard", "params": {"radius": 128}}, "radius", "无"),
        ("world_observe", {"scope": "resources", "params": {"surface": "vulcanus"}}, "surface", "radius"),
        ("world_context", {"action": "switch_surface", "surface": "vulcanus", "params": {"origin_x": 0}}, "origin_x", "无"),
        ("plan_logistics", {"kind": "trains_status", "spec": {"low_fuel_threshold": 10}}, "low_fuel_threshold", "无"),
        ("plan_logistics", {"kind": "mining", "spec": {"items": ["iron-ore"], "x": 0, "y": 0, "resource": "iron-ore"}}, "resource", "items"),
        ("plan_defense", {"action": "status", "spec": {"threat_radius": 500}}, "threat_radius", "low"),
        ("evolve_factory", {"action": "plan_upgrade", "spec": {"build_mode": "instant"}}, "build_mode", "kinds"),
        ("space_ops", {"action": "quotas", "spec": {"name": "AI 平台 1"}}, "name", "无"),
        ("execute_plan", {"plan_id": "p1", "options": {"action": "ghost_status", "max_steps": 5}}, "max_steps", "plan_id"),
        ("bootstrap_starter", {"stage": "power", "options": {"target_rate": 0.5}}, "target_rate", "boilers"),
        ("manage_engineers", {"action": "status", "spec": {"agent_id": "b1"}}, "agent_id", "surface"),
    ],
)
def test_cross_variant_key_leakage_strictly_blocked(
    tool: str, args: dict[str, Any], bad_key: str, hint_key: str
) -> None:
    """即使键名存在于同一工具的另一个分支中，错传给当前分支仍必须被分支子模型严格拦截。"""
    spy = _SpyRuntime()
    with pytest.raises(CommandError) as exc_info:
        DEFAULT_REGISTRY.dispatch(spy, tool, args)  # type: ignore[arg-type]
    msg = str(exc_info.value)
    assert bad_key in msg and "未知键" in msg and hint_key in msg
    assert spy.calls == []


def test_edge_cases_types_constraints_aliases_and_empty_inputs() -> None:
    """边界条件、类型约束、别名冲突、枚举隔离、空值与非法负载类型测试。"""
    spy = _SpyRuntime()

    # 1. 无效的 execute_plan options.action 必须报错（绝不静默回退到 run）
    with pytest.raises(CommandError, match="无效的分支"):
        DEFAULT_REGISTRY.dispatch(spy, "execute_plan", {"plan_id": "p1", "options": {"action": "teleport"}})  # type: ignore[arg-type]

    # 2. 必填字段缺失 / 为 None / 为空字符串均报精确缺失错误
    for bad_spec in ({}, {"product": None}, {"product": ""}):
        with pytest.raises(CommandError, match="缺少必填 spec 字段"):
            DEFAULT_REGISTRY.dispatch(spy, "plan_factory", {"goal_type": "production", "spec": bad_spec})  # type: ignore[arg-type]

    # 3. 同时缺必填键且带未知键时，错误信息同时指出未知键和缺必填键
    with pytest.raises(CommandError) as exc_both:
        DEFAULT_REGISTRY.dispatch(spy, "plan_factory", {"goal_type": "production", "spec": {"item": "iron-plate"}})  # type: ignore[arg-type]
    assert "未知键：item" in str(exc_both.value) and "缺少必填 spec 字段：product" in str(exc_both.value)

    # 4. 非字典类型的 spec/params/options 报清晰参数校验失败
    with pytest.raises(CommandError, match="参数校验失败"):
        DEFAULT_REGISTRY.dispatch(spy, "plan_factory", {"goal_type": "production", "spec": "iron-plate"})  # type: ignore[arg-type]

    # 5. spec=None / params=None / options=None 在全可选分支下正常视作 {}
    res_none = DEFAULT_REGISTRY.dispatch(spy, "plan_factory", {"goal_type": "nuclear", "spec": None})  # type: ignore[arg-type]
    assert res_none["called"] == "plan_nuclear" and res_none["kwargs"]["target_mw"] == 160.0

    # 6. 数值边界约束：rate<=0 / target_mw<=0 / n<=0 / max_steps<=0 / boilers<=0 均被拦截
    for tool, bad_args in (
        ("plan_factory", {"goal_type": "production", "spec": {"product": "iron-plate", "rate": 0}}),
        ("plan_factory", {"goal_type": "production", "spec": {"product": "iron-plate", "rate": -2.5}}),
        ("plan_factory", {"goal_type": "power", "spec": {"target_mw": -10}}),
        ("space_ops", {"action": "quota_add", "spec": {"module_id": "m1", "n": 0}}),
        ("execute_plan", {"plan_id": "p1", "options": {"max_steps": 0}}),
        ("bootstrap_starter", {"stage": "power", "options": {"boilers": 0}}),
        ("world_observe", {"scope": "resources", "params": {"radius": 0}}),
    ):
        with pytest.raises(CommandError, match="参数校验失败"):
            DEFAULT_REGISTRY.dispatch(spy, tool, bad_args)  # type: ignore[arg-type]

    # 7. beacons 跨分支类型隔离：production 要 bool（拒 4），bot_cell 要 int（拒 True）
    with pytest.raises(CommandError, match="参数校验失败"):
        DEFAULT_REGISTRY.dispatch(spy, "plan_factory", {"goal_type": "production", "spec": {"product": "iron-plate", "beacons": 4}})  # type: ignore[arg-type]
    with pytest.raises(CommandError, match="参数校验失败"):
        DEFAULT_REGISTRY.dispatch(spy, "plan_factory", {"goal_type": "bot_cell", "spec": {"product": "iron-plate", "beacons": True}})  # type: ignore[arg-type]
    assert PlanBotCellSpec(product="iron-plate", beacons=4).beacons == 4
    assert PlanProductionSpec(product="iron-plate", beacons=True).beacons is True

    # 8. mining.items 误传字符串而非数组时被强拦截（杜绝 list("iron-ore") 拆成单字符！）
    with pytest.raises(CommandError, match="参数校验失败"):
        DEFAULT_REGISTRY.dispatch(spy, "plan_logistics", {"kind": "mining", "spec": {"items": "iron-ore", "x": 0, "y": 0}})  # type: ignore[arg-type]

    # 9. rail_station.kind 与 rail_segment.kind 枚举严格隔离（尽管外层合并 Schema 含两者的并集）
    with pytest.raises(CommandError, match="参数校验失败"):
        DEFAULT_REGISTRY.dispatch(spy, "plan_logistics", {"kind": "rail_station", "spec": {"kind": "straight"}})  # type: ignore[arg-type]
    with pytest.raises(CommandError, match="参数校验失败"):
        DEFAULT_REGISTRY.dispatch(spy, "plan_logistics", {"kind": "rail_segment", "spec": {"kind": "load", "x": 0, "y": 0}})  # type: ignore[arg-type]

    # 10. robonet 接受 area=[x0,y0,x1,y1] 或完整 x0/y0/x1/y1，拒绝缺角或错长 area
    r_xy = DEFAULT_REGISTRY.dispatch(spy, "plan_logistics", {"kind": "robonet", "spec": {"x0": 0, "y0": 0, "x1": 40, "y1": 40}})  # type: ignore[arg-type]
    assert r_xy["called"] == "build_robonet_grid" and r_xy["args"] == [0, 0, 40, 40]
    with pytest.raises(CommandError, match="缺少必填 spec 字段"):
        DEFAULT_REGISTRY.dispatch(spy, "plan_logistics", {"kind": "robonet", "spec": {"x0": 0, "y0": 0}})  # type: ignore[arg-type]
    with pytest.raises(CommandError, match="参数校验失败"):
        DEFAULT_REGISTRY.dispatch(spy, "plan_logistics", {"kind": "robonet", "spec": {"area": [0, 0]}})  # type: ignore[arg-type]

    # 11. 兼容别名冲突拦截（不静默丢弃其中一方）
    for tool, bad_args in (
        ("world_observe", {"scope": "supply_points", "params": {"item": "iron-plate", "item_name": "copper-plate"}}),
        ("plan_factory", {"goal_type": "module", "spec": {"product": "iron-plate", "target_rate": 5.0, "rate": 10.0}}),
        ("execute_plan", {"options": {"action": "set_research", "tech_name": "automation", "tech": "logistics"}}),
        ("execute_plan", {"plan_id": "p1", "options": {"plan_id": "p2"}}),
        ("world_context", {"action": "switch_district", "district": "bus-1", "params": {"bus_id": "bus-2"}}),
        ("world_context", {"action": "switch_surface", "surface": "vulcanus", "district": "bus-1"}),
        ("manage_engineers", {"action": "control_agent", "spec": {"agent_action": "status", "action": "stop"}}),
    ):
        with pytest.raises(CommandError):
            DEFAULT_REGISTRY.dispatch(spy, tool, bad_args)  # type: ignore[arg-type]

    # 12. 兼容别名单独传或传一致值均正常放行
    r_alias = DEFAULT_REGISTRY.dispatch(spy, "world_observe", {"scope": "supply_points", "params": {"item_name": "copper-plate"}})  # type: ignore[arg-type]
    assert r_alias["called"] == "find_supply_points" and r_alias["args"] == ["copper-plate"]


def test_mcp_and_tool_dispatcher_return_structured_error_on_unknown_spec_key() -> None:
    """端到端校验：经 MCPServer.call_tool 与 AgentLoop.ToolDispatcher 调用错键名时均返回带合法键清单的 JSON error。"""
    spy = _SpyRuntime()

    # 1. ToolDispatcher
    disp = ToolDispatcher(spy)  # type: ignore[arg-type]
    raw_err = disp.execute("plan_factory", {"goal_type": "production", "spec": {"product": "iron-plate", "target_rate": 15}})
    parsed = json.loads(raw_err)
    assert "error" in parsed and "target_rate" in parsed["error"] and "允许的键" in parsed["error"]

    # 2. MCPServer.call_tool
    mcp = mcp_server.build_server()
    prev_rt = mcp_server.LAZY._rt
    mcp_server.LAZY._rt = spy  # type: ignore[assignment]
    try:
        async def _run() -> None:
            res_bad = await mcp.call_tool(
                "plan_factory",
                {"goal_type": "production", "spec": {"product": "iron-plate", "target_rate": 15}},
            )
            assert not res_bad.is_error
            payload_bad = json.loads(res_bad.content[0].text)
            assert "error" in payload_bad and "target_rate" in payload_bad["error"] and "rate" in payload_bad["error"]

            # 顶层未知键在 MCP 通道也必须严格拦截（绝不允许 FastMCP arg_model 静默吞掉 rate=15！）
            spy.calls.clear()
            with pytest.raises(Exception) as mcp_top_exc:
                await mcp.call_tool(
                    "plan_factory",
                    {"goal_type": "production", "spec": {"product": "iron-plate"}, "rate": 15},
                )
            assert "extra_forbidden" in str(mcp_top_exc.value) or "Extra inputs" in str(mcp_top_exc.value)
            assert spy.calls == []

            res_ok = await mcp.call_tool(
                "plan_factory",
                {"goal_type": "production", "spec": {"product": "iron-plate", "rate": 15}},
            )
            assert not res_ok.is_error
            payload_ok = json.loads(res_ok.content[0].text)
            assert payload_ok["called"] == "plan_production" and payload_ok["kwargs"]["rate"] == 15.0

        asyncio.run(_run())
    finally:
        mcp_server.LAZY._rt = prev_rt


def test_all_literal_enums_match_downstream_truth() -> None:
    """守卫：L9 工具 Schema 枚举值与下游 L4/L5/L6/L7/L8 真实常量 100% 同步，杜绝文档/枚举幻觉（如 cargo / small）。"""
    from server.geometry.templates.platform import LAYOUTS
    from server.geometry.templates.pro_beacons import SUPPORTED_MACHINES
    from server.geometry.upgrade_math import UPGRADE_KINDS
    from server.planning.models import POWER_SOURCES

    assert set(get_args(PowerSourceArg)) == set(POWER_SOURCES)
    assert set(get_args(UpgradeKindArg)) == set(UPGRADE_KINDS)
    assert set(get_args(PlatformLayoutArg)) == set(LAYOUTS.keys())
    assert "cargo" not in get_args(PlatformLayoutArg)
    assert set(get_args(HighBeaconMachineArg)) == set(SUPPORTED_MACHINES)
    assert set(get_args(DemolisherTierArg)) == {"auto", "railgun", "tesla", "artillery", "gun"}
    assert "small" not in get_args(DemolisherTierArg)
    assert set(get_args(TurretModeArg)) == {"gun", "laser", "mixed", "tesla", "rocket", "railgun", "gleba", "auto"}
    assert set(get_args(PlanetArg)) == {"nauvis", "vulcanus", "fulgora", "gleba", "aquilo"}
    assert set(get_args(EngineerRoleArg)) == {"builder", "defender", "logistics", "explorer", "custom"}


def test_nested_roster_schedule_and_gemini_json_dict_roundtrip() -> None:
    """验证嵌套 roster/schedule 强类型子模型在全协议透出完整 properties，且 Gemini 自由字典降级为 JSON 字符串并可端到端还原。"""
    specs = load_tool_specs()
    oa = {t["function"]["name"]: t["function"]["parameters"] for t in OpenAIAdapter.encode_tools(specs)}
    gm = {d["name"]: d["parameters"] for d in GeminiAdapter.encode_tools(specs)[0]["functionDeclarations"]}

    # 1. manage_engineers.spec.roster 与 space_ops.spec.schedule 均包含完整嵌套 properties（不再为空 object）
    oa_roster_item = oa["manage_engineers"]["properties"]["spec"]["properties"]["roster"]["anyOf"][0]["items"]
    assert oa_roster_item["type"] == "object" and oa_roster_item["additionalProperties"] is False
    assert {"id", "role", "task", "zone", "area", "position", "home", "active"} <= set(oa_roster_item["properties"])
    assert oa_roster_item["required"] == ["role"]

    gm_roster_item = gm["manage_engineers"]["properties"]["spec"]["properties"]["roster"]["items"]
    assert gm_roster_item["type"] == "object" and "role" in gm_roster_item["properties"]

    oa_sched_item = oa["space_ops"]["properties"]["spec"]["properties"]["schedule"]["items"]
    assert oa_sched_item["type"] == "object" and oa_sched_item["additionalProperties"] is False
    assert {"station", "wait_conditions", "temporary", "allows_unloading"} <= set(oa_sched_item["properties"])
    assert oa_sched_item["required"] == ["station"]

    # 2. Gemini 动态键值字典统一降级为 string（无空 properties={}），运行时自动解析 JSON 字符串
    assert gm["space_ops"]["properties"]["spec"]["properties"]["items"]["type"] == "string"
    assert gm["manage_engineers"]["properties"]["spec"]["properties"]["params"]["type"] == "string"
    assert gm["world_context"]["properties"]["params"]["properties"]["supply"]["type"] == "string"

    spy = _SpyRuntime()
    r_route = DEFAULT_REGISTRY.dispatch(
        spy,  # type: ignore[arg-type]
        "space_ops",
        {
            "action": "setup_route",
            "spec": {
                "name": "货船-1",
                "from_planet": "Nauvis",
                "to_planet": "Vulcanus",
                "items": '{"iron-plate": 200, "calcite": 500}',
            },
        },
    )
    assert r_route["kwargs"]["from_planet"] == "nauvis" and r_route["kwargs"]["to_planet"] == "vulcanus"
    assert r_route["kwargs"]["items"] == {"iron-plate": 200, "calcite": 500}

    r_bus = DEFAULT_REGISTRY.dispatch(
        spy,  # type: ignore[arg-type]
        "world_context",
        {"action": "init_bus", "params": {"supply": '{"iron-plate": 15.0}'}},
    )
    assert r_bus["called"] == "init_main_bus" and r_bus["kwargs"]["supply"] == {"iron-plate": 15.0}

    r_ctrl = DEFAULT_REGISTRY.dispatch(
        spy,  # type: ignore[arg-type]
        "manage_engineers",
        {"action": "control_agent", "spec": {"agent_action": "set_home", "params": '{"position": {"x": 10, "y": 20}}'}},
    )
    assert r_ctrl["called"] == "control_agent" and r_ctrl["kwargs"]["params"] == {"position": {"x": 10, "y": 20}}

    r_sched = DEFAULT_REGISTRY.dispatch(
        spy,  # type: ignore[arg-type]
        "space_ops",
        {
            "action": "set_schedule",
            "spec": {
                "name": "货船-1",
                "schedule": [
                    {
                        "station": "nauvis",
                        "wait_conditions": [
                            {"type": "inactivity", "compare_type": "or", "ticks": 600},
                        ],
                    }
                ],
            },
        },
    )
    assert r_sched["kwargs"]["schedule"] == [
        {"station": "nauvis", "wait_conditions": [{"type": "inactivity", "compare_type": "or", "ticks": 600}]}
    ]


def test_strict_coercion_silent_drop_and_enum_regressions() -> None:
    """回归：杜绝 bool->数值强转、NaN/Inf、纯空白字符串、嵌套未知键、半坐标/跨字段静默丢参及幻觉枚举。"""
    spy = _SpyRuntime()

    # 1. 合法边界值：max_beacons=0、options.action=None 默认 run、rail_station refuel、roster position dict
    assert DEFAULT_REGISTRY.dispatch(spy, "evolve_factory", {"action": "plan_beacons", "spec": {"max_beacons": 0}})["kwargs"]["max_beacons"] == 0  # type: ignore[arg-type]
    assert DEFAULT_REGISTRY.dispatch(spy, "execute_plan", {"plan_id": "p1", "options": {"action": None}})["called"] == "execute_plan"  # type: ignore[arg-type]
    assert DEFAULT_REGISTRY.dispatch(spy, "plan_logistics", {"kind": "rail_station", "spec": {"kind": "refuel", "fuel_item": "rocket-fuel"}})["kwargs"]["kind"] == "refuel"  # type: ignore[arg-type]
    r_cfg = DEFAULT_REGISTRY.dispatch(
        spy,  # type: ignore[arg-type]
        "manage_engineers",
        {"action": "configure", "spec": {"roster": [{"id": "b1", "role": "Builder", "position": {"x": 1, "y": 2}}]}},
    )
    assert r_cfg["kwargs"]["roster"] == [{"id": "b1", "role": "builder", "position": [1.0, 2.0]}]

    # 2. 顶层错放业务键必须报清晰顶层键提示并引导放入 spec
    with pytest.raises(CommandError) as top_exc:
        DEFAULT_REGISTRY.dispatch(spy, "plan_factory", {"goal_type": "production", "product": "iron-plate"})  # type: ignore[arg-type]
    assert "允许的顶层键" in str(top_exc.value) and "spec" in str(top_exc.value)

    # 3. 全面拦截静默吞参 / 布尔强转 / NaN / Inf / 纯空白 / 嵌套未知键 / 幻觉枚举
    spy.calls.clear()
    reject_cases: list[tuple[str, dict[str, Any]]] = [
        # bool -> int/float 强转
        ("plan_factory", {"goal_type": "production", "spec": {"product": "iron-plate", "rate": True}}),
        ("world_observe", {"scope": "resources", "params": {"radius": True}}),
        ("plan_logistics", {"kind": "mining", "spec": {"items": ["iron-ore"], "x": True, "y": 0}}),
        ("space_ops", {"action": "quota_add", "spec": {"module_id": "m1", "n": True}}),
        ("space_ops", {"action": "setup_route", "spec": {"name": "P1", "from_planet": "nauvis", "to_planet": "vulcanus", "items": {"iron-plate": True}}}),
        ("plan_terrain", {"area": [0, 0, True, 10]}),
        ("calc_ratio", {"product": "iron-plate", "rate": 1.0, "machine_tier": True}),
        # NaN / Inf / 纯空白字符串
        ("plan_factory", {"goal_type": "production", "spec": {"product": "iron-plate", "rate": float("inf")}}),
        ("plan_defense", {"action": "demolisher_killbox", "spec": {"target_x": float("nan"), "target_y": 0}}),
        ("plan_factory", {"goal_type": "production", "spec": {"product": "   "}}),
        ("chat_player", {"message": "   "}),
        ("calc_ratio", {"product": "   ", "rate": 1.0}),
        # 跨字段与顶层静默丢参
        ("world_context", {"action": "init_bus", "surface": "vulcanus"}),
        ("world_context", {"action": "create_district", "district": "d2", "surface": "vulcanus"}),
        ("world_context", {"action": "switch_district", "district": "d2", "surface": "vulcanus"}),
        ("world_context", {"action": "init_bus", "params": {"origin_x": 10}}),
        ("execute_plan", {"plan_id": "p1", "options": {"action": "activate_trains"}}),
        ("execute_plan", {"plan_id": "p1", "options": {"action": "set_research", "tech_name": "automation"}}),
        ("execute_plan", {"plan_id": "p1", "options": {"action": "flush_hooks"}}),
        ("execute_plan", {"plan_id": "p1", "options": {"action": ""}}),
        ("plan_logistics", {"kind": "robonet", "spec": {"area": [0, 0, 100, 100], "x0": 50}}),
        ("plan_logistics", {"kind": "robonet", "spec": {"area": [100, 100, 0, 0]}}),
        ("plan_logistics", {"kind": "rail_station", "spec": {"kind": "load"}}),
        ("plan_logistics", {"kind": "rail_station", "spec": {"kind": "refuel", "item": "coal"}}),
        ("plan_logistics", {"kind": "rail_station", "spec": {"kind": "load", "item": "iron-ore", "x": 10}}),
        ("plan_terrain", {"area": [10, 10, 0, 0]}),
        ("plan_factory", {"goal_type": "high_beacon", "spec": {"recipe": "electronic-circuit", "rate": 10, "machines": 4}}),
        ("plan_factory", {"goal_type": "high_beacon", "spec": {"recipe": "electronic-circuit", "beacons_per_machine": 2}}),
        ("plan_factory", {"goal_type": "high_beacon", "spec": {"recipe": "electronic-circuit", "machine": "burner-mining-drill"}}),
        # 幻觉枚举 & 嵌套未知键 & 非法值
        ("plan_defense", {"action": "demolisher_killbox", "spec": {"target_x": 0, "target_y": 0, "tier": "small"}}),
        ("plan_defense", {"action": "plan", "spec": {"turret": "nuke"}}),
        ("space_ops", {"action": "plan_platform", "spec": {"layout": "cargo"}}),
        ("space_ops", {"action": "set_schedule", "spec": {"name": "P1", "schedule": [{"planet": "vulcanus"}]}}),
        ("space_ops", {"action": "setup_route", "spec": {"name": "P1", "from_planet": "nauvis", "to_planet": "nauvis", "items": {"iron-plate": 100}}}),
        ("space_ops", {"action": "setup_route", "spec": {"name": "P1", "from_planet": "nauvis", "to_planet": "vulcanus", "items": {"iron-plate": 0}}}),
        ("evolve_factory", {"action": "plan_upgrade", "spec": {"kinds": ["turret"]}}),
        ("execute_plan", {"options": {"action": "set_research", "tech_name": "automation", "mode": "bogus"}}),
        ("manage_engineers", {"action": "configure", "spec": {"roster": []}}),
        ("manage_engineers", {"action": "configure", "spec": {"roster": [{"id": "b1", "role": "builder", "wrong": 1}]}}),
        ("manage_engineers", {"action": "configure", "spec": {"roster": [{"id": "b1", "role": "builder", "allow_cheats": True}]}}),
        ("manage_engineers", {"action": "spawn", "spec": {}}),
        ("manage_engineers", {"action": "spawn", "spec": {"roster": [{"role": "builder"}], "count": 2}}),
        ("manage_engineers", {"action": "add", "spec": {"agent_id": "b1", "role": "wizard"}}),
    ]
    for tool, bad_args in reject_cases:
        with pytest.raises(CommandError):
            DEFAULT_REGISTRY.dispatch(spy, tool, bad_args)  # type: ignore[arg-type]
    assert spy.calls == []
