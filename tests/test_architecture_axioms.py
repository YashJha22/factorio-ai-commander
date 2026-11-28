"""MIT 公理设计自动化架构守卫测试（4 类强制门禁，防架构退化）。

1. `test_strict_lower_triangular_imports`：
   - 扫描 `server/` 下全部 `.py` 文件的 AST `import` / `import from` 语句；
   - 严禁存在脱离 10 层 DAG 的散落遗留模块；
   - 严禁任何模块导入高于自身层级的包（`target_layer > source_layer`）；
   - 严禁任何同层模块循环导入（同层导入图必须为严格 DAG，0 环）；
   - 硬约束：`geometry`（L4）绝不得导入 `world`（L3）或 `core.rcon_client`（L0 网络）。
2. `test_lua_mod_strict_dag`：
   - 解析 `mod/factorio_ai_bridge/` 全部 `.lua` 的 `require(...)` 依赖图，确保零循环依赖。
3. `test_no_build_mode_branching_in_planning_and_geometry`：
   - 扫描 `server/planning/` 与 `server/geometry/` 的 AST，严禁直接比较 `"character"` / `"ghost"` / `"instant"`
     或引用 `BuildMode`，强制一律通过 L2 `CapabilityProfile` 布尔属性决策。
4. `test_tool_registry_and_prompt_sync`：
   - 断言 `mcp_server` 工具名集合 == `agent_loop` 工具名集合 == `ToolRegistry` 集合 == 14 个正交原语工具；
   - 正则提取 `agent_loop.SYSTEM_PROMPT` 与 `mcp_server.INSTRUCTIONS` 中提及的所有工具调用名，断言 100% 存在于 `ToolRegistry`；
   - 断言 `WorldStore.commit()` 对空间重叠/玩家边距、玩家实体越界、电网欠容、流率失衡 4 项不变式均能准确拦截。
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from pathlib import Path

import pytest

from server.core.utils import Box
from server.interface import (
    DEFAULT_REGISTRY,
    INSTRUCTIONS,
    SYSTEM_PROMPT,
    load_tool_specs,
    registered_tool_names,
)
from server.interface.agent_loop import format_events_prompt
from server.world import (
    AssetRecord,
    DistrictLease,
    FlowContract,
    WorldInvariantError,
    WorldStore,
    WorldTransaction,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_ROOT = REPO_ROOT / "server"
LUA_ROOT = REPO_ROOT / "mod" / "factorio_ai_bridge"

LAYER_ORDER: dict[str, int] = {
    "core": 0,
    "rules": 1,
    "perception": 2,
    "world": 3,
    "geometry": 4,
    "planning": 5,
    "logistics": 6,
    "operations": 7,
    "execution": 8,
    "interface": 9,
}

EXPECTED_14_TOOLS: set[str] = {
    "world_observe",
    "world_events",
    "world_context",
    "calc_ratio",
    "plan_factory",
    "plan_logistics",
    "plan_terrain",
    "plan_defense",
    "evolve_factory",
    "space_ops",
    "execute_plan",
    "bootstrap_starter",
    "manage_engineers",
    "chat_player",
}


def _module_name_for(py_file: Path) -> str:
    rel = py_file.relative_to(REPO_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_relative_import(cur_mod: str, is_pkg: bool, level: int, module: str | None) -> str:
    parts = cur_mod.split(".")
    base = parts if is_pkg else parts[:-1]
    up = level - 1
    if up > 0:
        base = base[:-up] if up <= len(base) else []
    if module:
        base = base + module.split(".")
    return ".".join(base)


def _find_cycle(graph: dict[str, set[str]]) -> list[str] | None:
    color: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: list[str] = []

    def dfs(u: str) -> list[str] | None:
        color[u] = 1
        stack.append(u)
        for v in sorted(graph.get(u, ())):
            c = color.get(v, 0)
            if c == 1:
                idx = stack.index(v)
                return stack[idx:] + [v]
            if c == 0:
                cyc = dfs(v)
                if cyc is not None:
                    return cyc
        stack.pop()
        color[u] = 2
        return None

    for node in sorted(graph):
        if color.get(node, 0) == 0:
            cyc = dfs(node)
            if cyc is not None:
                return cyc
    return None


# ---------------------------------------------------------------------------
# 守卫一：严格下三角分层 AST 检查（含同层零环与 geometry 纯函数硬约束）
# ---------------------------------------------------------------------------


def test_strict_lower_triangular_imports() -> None:
    # 1. 确认 server/ 下没有脱离 10 层架构的旧散落文件/目录
    for child in sorted(SERVER_ROOT.iterdir()):
        if child.name in ("__init__.py", "__pycache__", "data", "config.example.toml", "config.toml", "rcon.pw"):
            continue
        assert child.is_dir() and child.name in LAYER_ORDER, (
            f"server/ 根目录下发现非公理分层遗留项：{child.name}（只允许 {sorted(LAYER_ORDER)}）"
        )

    all_py = sorted(SERVER_ROOT.rglob("*.py"))
    known_modules = {_module_name_for(p) for p in all_py}

    upward_violations: list[str] = []
    geometry_violations: list[str] = []
    intra_layer_graphs: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

    for py_file in all_py:
        rel = py_file.relative_to(SERVER_ROOT)
        if len(rel.parts) == 1:
            continue  # server/__init__.py
        src_layer = rel.parts[0]
        assert src_layer in LAYER_ORDER, f"未知层级目录：{src_layer}"
        src_lvl = LAYER_ORDER[src_layer]
        src_mod = _module_name_for(py_file)
        is_pkg = py_file.name == "__init__.py"

        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        imported_targets: list[tuple[int, str, bool]] = []  # (lineno, target_mod, must_exist_as_module)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_targets.append((node.lineno, alias.name, True))
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    target = _resolve_relative_import(src_mod, is_pkg, node.level, node.module)
                    if target == "server":
                        for alias in node.names:
                            if alias.name != "*":
                                imported_targets.append((node.lineno, f"server.{alias.name}", True))
                    else:
                        imported_targets.append((node.lineno, target, True))
                        for alias in node.names:
                            if alias.name == "*":
                                continue
                            cand = f"{target}.{alias.name}" if target else alias.name
                            if cand in known_modules:
                                imported_targets.append((node.lineno, cand, True))
                elif node.module == "server":
                    # 强制拦截 `from server import defense` 等悬挂顶层导入
                    for alias in node.names:
                        if alias.name != "*":
                            imported_targets.append((node.lineno, f"server.{alias.name}", True))
                elif node.module:
                    imported_targets.append((node.lineno, node.module, True))
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        cand = f"{node.module}.{alias.name}"
                        if cand in known_modules:
                            imported_targets.append((node.lineno, cand, True))

        # L4 geometry 纯函数铁律：严禁磁盘 I/O（pathlib / open / read_text / write_text / mkdir / os.replace）
        if src_layer == "geometry":
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "pathlib" or alias.name.startswith("pathlib."):
                            geometry_violations.append(f"{rel}:L{node.lineno} 违反 L4 零磁盘 I/O 铁律，禁止导入 pathlib")
                elif isinstance(node, ast.ImportFrom) and node.module and (
                    node.module == "pathlib" or node.module.startswith("pathlib.")
                ):
                    geometry_violations.append(f"{rel}:L{node.lineno} 违反 L4 零磁盘 I/O 铁律，禁止导入 {node.module}")
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id == "open":
                        geometry_violations.append(f"{rel}:L{node.lineno} 违反 L4 零磁盘 I/O 铁律，禁止调用 open()")
                    elif isinstance(node.func, ast.Attribute) and node.func.attr in (
                        "read_text", "write_text", "read_bytes", "write_bytes", "mkdir",
                    ):
                        geometry_violations.append(f"{rel}:L{node.lineno} 违反 L4 零磁盘 I/O 铁律，禁止调用 .{node.func.attr}()")

        for lineno, tgt, must_exist in imported_targets:
            if not tgt.startswith("server."):
                continue
            parts = tgt.split(".")
            if len(parts) < 2:
                continue
            tgt_layer = parts[1]
            if tgt_layer not in LAYER_ORDER:
                upward_violations.append(f"{rel}:L{lineno} 导入未知/遗留模块 {tgt}")
                continue
            if must_exist and tgt not in known_modules:
                upward_violations.append(f"{rel}:L{lineno} 导入不存在的模块 {tgt}")
                continue
            tgt_lvl = LAYER_ORDER[tgt_layer]
            if tgt_lvl > src_lvl:
                upward_violations.append(
                    f"{rel} (L{src_lvl} {src_layer}):L{lineno} 违规向上导入 {tgt} (L{tgt_lvl} {tgt_layer})"
                )
            if src_layer == "geometry":
                if tgt_layer == "world" or tgt.startswith("server.core.rcon_client"):
                    geometry_violations.append(
                        f"{rel}:L{lineno} 违反 L4 纯函数几何铁律，禁止导入 {tgt}"
                    )
            if tgt_layer == src_layer and tgt != src_mod:
                # 全量纳入 __init__.py 与包根导入边，绝不放过包根循环依赖
                norm_tgt = tgt
                while norm_tgt and norm_tgt not in known_modules:
                    norm_tgt = ".".join(norm_tgt.split(".")[:-1])
                if norm_tgt and norm_tgt != src_mod:
                    intra_layer_graphs[src_layer][src_mod].add(norm_tgt)

    assert not upward_violations, "存在违反严格下三角矩阵的上向导入：\n" + "\n".join(upward_violations)
    assert not geometry_violations, "L4 geometry 层纯函数约束违规：\n" + "\n".join(geometry_violations)

    for layer, graph in sorted(intra_layer_graphs.items()):
        cyc = _find_cycle(graph)
        assert cyc is None, f"同层 {layer} 发现循环导入环：{' -> '.join(cyc)}"


# ---------------------------------------------------------------------------
# 守卫二：Lua Mod 严格 DAG 守卫
# ---------------------------------------------------------------------------


def test_lua_mod_strict_dag() -> None:
    lua_files = sorted(LUA_ROOT.rglob("*.lua"))
    assert len(lua_files) >= 10, f"预期至少 10 个 Lua Mod 文件，实际 {len(lua_files)}"

    graph: dict[str, set[str]] = {}
    req_re = re.compile(r"""require\s*\(\s*["']([^"']+)["']\s*\)""")
    for lf in lua_files:
        mod_id = lf.relative_to(LUA_ROOT).with_suffix("").as_posix().replace("/", ".")
        deps = set(req_re.findall(lf.read_text(encoding="utf-8")))
        graph[mod_id] = deps

    cyc = _find_cycle(graph)
    assert cyc is None, f"Lua Mod 发现循环 require：{' -> '.join(cyc)}"


# ---------------------------------------------------------------------------
# 守卫三：能力抽象零渗漏守卫（planning / geometry 禁止 build_mode 字面量分支）
# ---------------------------------------------------------------------------


def test_no_build_mode_branching_in_planning_and_geometry() -> None:
    mode_literals = {"character", "ghost", "instant"}
    violations: list[str] = []

    for layer in ("geometry", "planning", "logistics", "operations"):
        for py_file in sorted((SERVER_ROOT / layer).rglob("*.py")):
            rel = py_file.relative_to(SERVER_ROOT)
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                # 禁止与 "character" / "ghost" / "instant" 做任何比较（==, !=, in, not in）
                if isinstance(node, ast.Compare):
                    nodes_to_check = [node.left, *node.comparators]
                    for item in nodes_to_check:
                        if isinstance(item, ast.Constant) and item.value in mode_literals:
                            violations.append(f"{rel}:L{node.lineno} 直接比较建造模式字面量 {item.value!r}")
                        elif isinstance(item, (ast.Tuple, ast.List, ast.Set)):
                            for elt in item.elts:
                                if isinstance(elt, ast.Constant) and elt.value in mode_literals:
                                    violations.append(f"{rel}:L{node.lineno} 在集合中直接比较建造模式字面量 {elt.value!r}")
                # 禁止直接导入或引用 BuildMode 枚举
                if isinstance(node, ast.Name) and node.id == "BuildMode":
                    violations.append(f"{rel}:L{node.lineno} 直接引用 BuildMode（应改用 L2 CapabilityProfile 布尔标志）")

    assert not violations, "规划/几何层出现 build_mode 逆向渗漏：\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# 守卫四：单一事实源 ToolRegistry + 提示词 100% 同步 + WorldStore 4 项不变式拦截
# ---------------------------------------------------------------------------


def test_tool_registry_and_prompt_sync(tmp_path: Path) -> None:
    # 1. ToolRegistry == MCPServer == AgentLoop == 14 正交原语工具
    reg_names = set(DEFAULT_REGISTRY.tool_names())
    mcp_names = set(registered_tool_names())
    agent_names = {s.name for s in load_tool_specs()}

    assert reg_names == EXPECTED_14_TOOLS, f"ToolRegistry 工具集合偏离 14 原语：{reg_names ^ EXPECTED_14_TOOLS}"
    assert mcp_names == reg_names, f"MCPServer 与 ToolRegistry 不同步：{mcp_names ^ reg_names}"
    assert agent_names == reg_names, f"AgentLoop 与 ToolRegistry 不同步：{agent_names ^ reg_names}"

    # 2. 正则提取 SYSTEM_PROMPT 与 INSTRUCTIONS 中提及的所有工具调用名（snake_case(...) 或显式工具标识符），
    #    断言 100% 存在于 ToolRegistry，杜绝旧 68 工具名残留漂移！
    call_re = re.compile(r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\s*\(")
    for label, prompt_text in (("agent_loop.SYSTEM_PROMPT", SYSTEM_PROMPT), ("mcp_server.INSTRUCTIONS", INSTRUCTIONS)):
        mentioned_calls = set(call_re.findall(prompt_text))
        unknown_calls = mentioned_calls - reg_names
        assert not unknown_calls, f"{label} 中提及了不存在于 ToolRegistry 的工具调用：{sorted(unknown_calls)}"

    # 确认 SYSTEM_PROMPT 完整覆盖全部 14 个工具，且引号外的自然语言/工具调用（含 format_events_prompt）无旧工具名残留
    event_prompt_sample = format_events_prompt(
        [{"type": "player_chat", "player": "P", "surface": "nauvis", "text": "status"}]
    )
    unquoted_prompt = re.sub(r'"[^"]*"|\'[^\']*\'', " ", SYSTEM_PROMPT + "\n" + event_prompt_sample)
    prompt_tokens = set(re.findall(r"\b[a-z][a-z0-9_]+\b", unquoted_prompt))
    legacy_names = {
        "get_factory_dashboard", "poll_events", "scan_nearby_resources", "calculate_production",
        "init_main_bus", "list_buses", "create_bus", "switch_bus", "build_smelting_line",
        "build_production_module", "build_power_block", "set_research", "control_agent",
        "plan_production", "plan_nuclear", "plan_research", "plan_platform", "launch_platform",
        "upgrade_factory", "fill_modules", "add_beacons", "send_game_chat", "bootstrap_base",
    }
    leaked_legacy = prompt_tokens & legacy_names
    assert not leaked_legacy, f"SYSTEM_PROMPT / format_events_prompt 中残留旧工具名：{sorted(leaked_legacy)}"
    missing_in_prompt = reg_names - prompt_tokens
    assert not missing_in_prompt, f"SYSTEM_PROMPT 遗漏了 ToolRegistry 工具：{sorted(missing_in_prompt)}"

    # 2b. AST 强校验 server/interface/tools.py 中所有 rt.<method>(...) 调用均精确匹配 FactoryRuntime 签名
    import inspect
    from server.core.config import Settings
    from server.execution.runtime import FactoryRuntime

    class _DummyBridge:
        def call(self, cmd: str, args: dict | None = None) -> dict:
            return {}

    rt_probe = FactoryRuntime(Settings(state_file=tmp_path / "rt_sig.json"), _DummyBridge())
    tools_tree = ast.parse((SERVER_ROOT / "interface" / "tools.py").read_text(encoding="utf-8"))
    for node in ast.walk(tools_tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name) and node.func.value.id == "rt":
                attr = node.func.attr
                assert hasattr(rt_probe, attr), f"tools.py:L{node.lineno} 调用了不存在的 FactoryRuntime.{attr}"
                fn = getattr(rt_probe, attr)
                if callable(fn):
                    sig = inspect.signature(fn)
                    pargs = [None] * len(node.args)
                    kwargs = {kw.arg: None for kw in node.keywords if kw.arg}
                    sig.bind(*pargs, **kwargs)

    # 3. WorldStore.commit() 4 项原子不变式准确拦截验证
    store = WorldStore(tmp_path)
    store.commit(
        WorldTransaction(
            lease_districts=[
                DistrictLease(district_id="bus-main", kind="bus", bounds=Box(x0=0, y0=0, x1=240, y1=96)),
            ],
            upsert_generators_mw={"steam-1": 10.0},
            upsert_loads_mw={"m1": 8.0},
            upsert_assets=[
                AssetRecord(asset_id="player-1", name="assembling-machine-2", x=400, y=400, w=3, h=3, owner="player"),
            ],
        )
    )

    # (a) 空间重叠拦截
    with pytest.raises(WorldInvariantError) as e_sp:
        store.commit(
            WorldTransaction(
                lease_districts=[
                    DistrictLease(district_id="bus-dup", kind="bus", bounds=Box(x0=100, y0=0, x1=300, y1=96)),
                ]
            )
        )
    assert e_sp.value.invariant == "spatial"

    # (b) 玩家实体越界拦截
    with pytest.raises(WorldInvariantError) as e_as:
        store.commit(WorldTransaction(mutate_asset_ids=["player-1"]))
    assert e_as.value.invariant == "assets"

    # (c) 电网欠容 (>95%) 拦截
    with pytest.raises(WorldInvariantError) as e_pw:
        store.commit(WorldTransaction(upsert_loads_mw={"m2": 2.0}))  # 10.0 > 9.5
    assert e_pw.value.invariant == "power"

    # (d) 流率失衡（超契约 1.15x 未装限速器）拦截
    with pytest.raises(WorldInvariantError) as e_fl:
        store.commit(
            WorldTransaction(
                can_use_circuit_meters=True,
                upsert_contracts=[
                    FlowContract(
                        contract_id="bad-flow",
                        producer_module="m1",
                        consumer_target="bus_public",
                        item="iron-plate",
                        contract_rate=10.0,
                        machine_capacity=20.0,
                        meter_enforced=False,
                    )
                ],
            )
        )
    assert e_fl.value.invariant == "flow"


# ---------------------------------------------------------------------------
# 守卫五：Python 运行时上三角回边零回归守卫（L5/L6/L7 禁止访问 L8 运行时私有/上行属性）
# ---------------------------------------------------------------------------


def test_no_upward_runtime_attribute_access_in_l5_l6_l7(tmp_path: Path) -> None:
    """公理一运行时守卫（$U_{6,8} = U_{7,8} = U_{4,6} = 0$）：
    1) AST 扫描 server/planning / server/logistics / server/operations，严禁访问或定义 L8 上行回边属性；
    2) 运行时核验 FactoryRuntime 默认开启严格固定边界与自动溢出开辟，且全部 L6/L7 服务绝不持有 FactoryRuntime 实例。"""
    forbidden_attrs = {
        "slot_reserve",
        "slot_height_reserve",
        "lane_reserve",
        "_running",
        "_save",
        "commit_crossing",
        "control_agent",
        "_mode",
        "_need_bus",
    }
    violations: list[str] = []

    for layer in ("planning", "logistics", "operations"):
        for py_file in sorted((SERVER_ROOT / layer).rglob("*.py")):
            rel = py_file.relative_to(SERVER_ROOT)
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr in forbidden_attrs:
                    violations.append(f"{rel}:L{node.lineno} 禁止访问上行运行时属性 .{node.attr}")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in forbidden_attrs:
                    violations.append(f"{rel}:L{node.lineno} 禁止定义上行回边方法 {node.name}()")
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    if node.func.id in ("getattr", "hasattr", "setattr") and len(node.args) >= 2:
                        arg1 = node.args[1]
                        if isinstance(arg1, ast.Constant) and isinstance(arg1.value, str) and arg1.value in forbidden_attrs:
                            violations.append(
                                f"{rel}:L{node.lineno} 禁止通过 {node.func.id}(..., {arg1.value!r}) 间接访问上行属性"
                            )

    assert not violations, "L5/L6/L7 出现 Python 运行时上三角回边：\n" + "\n".join(violations)

    # 1b) L6 同层服务之间禁止跨服务访问私有属性（清零 X_coupled 隐式耦合）
    peer_violations: list[str] = []
    peer_attrs = {"sup", "fl", "supplier", "fluids", "rail", "rail_net"}
    for py_file in sorted((SERVER_ROOT / "logistics").rglob("*.py")):
        rel = py_file.relative_to(SERVER_ROOT)
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr.startswith("_")
                and not node.attr.startswith("__")
                and isinstance(node.value, ast.Attribute)
                and node.value.attr in peer_attrs
            ):
                peer_violations.append(
                    f"{rel}:L{node.lineno} 跨服务访问同层私有成员 .{node.value.attr}.{node.attr}"
                )
    assert not peer_violations, "L6 存在跨服务私有成员耦合（X_coupled）：\n" + "\n".join(peer_violations)

    # 运行时核验：默认启用固定边界 + 自动溢出开辟，且 L6/L7 实例全对象图绝不持有 L8 FactoryRuntime（含绑定方法与闭包）
    from server.core.config import Settings
    from server.execution.runtime import FactoryRuntime
    from server.logistics.base import ensure_logistics_context
    from server.operations.base import OperationsContext, ensure_operations_context

    class _ProbeBridge:
        def call(self, cmd: str, args: dict | None = None) -> dict:
            return {}

    rt = FactoryRuntime(Settings(state_file=tmp_path / "guard5.json"), _ProbeBridge())
    assert rt.strict_district_bounds is True
    assert rt.auto_overflow_district is True

    visited: set[int] = set()

    def _assert_no_runtime_ref(obj: object, label: str, depth: int = 0) -> None:
        assert not isinstance(obj, FactoryRuntime), f"{label} 持有了 L8 FactoryRuntime 实例"
        if obj is None or isinstance(obj, (str, bytes, int, float, bool, type)) or depth >= 8:
            return
        oid = id(obj)
        if oid in visited:
            return
        visited.add(oid)
        bound_self = getattr(obj, "__self__", None)
        if bound_self is not None:
            _assert_no_runtime_ref(bound_self, f"{label}.__self__", depth + 1)
        closure = getattr(obj, "__closure__", None)
        if closure:
            for ci, cell in enumerate(closure):
                try:
                    cval = cell.cell_contents
                except ValueError:
                    continue
                _assert_no_runtime_ref(cval, f"{label}.__closure__[{ci}]", depth + 1)
        if isinstance(obj, dict):
            for k, v in obj.items():
                _assert_no_runtime_ref(v, f"{label}[{k!r}]", depth + 1)
            return
        if isinstance(obj, (list, tuple, set, frozenset)):
            for i, item in enumerate(obj):
                _assert_no_runtime_ref(item, f"{label}[{i}]", depth + 1)
            return
        mod_name = getattr(type(obj), "__module__", "")
        if not mod_name.startswith("server."):
            return
        if hasattr(obj, "__dict__"):
            for k, v in vars(obj).items():
                _assert_no_runtime_ref(v, f"{label}.{k}", depth + 1)
        for cls in type(obj).__mro__:
            slots = getattr(cls, "__slots__", ())
            if isinstance(slots, str):
                slots = (slots,)
            for slot in slots:
                if hasattr(obj, slot):
                    _assert_no_runtime_ref(getattr(obj, slot), f"{label}.{slot}", depth + 1)

    for svc_name in ("supplier", "fluids", "rail", "rail_net", "robonet", "interplanetary"):
        svc = getattr(rt, svc_name)
        _assert_no_runtime_ref(svc, f"rt.{svc_name}")
    op_ctx = rt.operations_context()
    assert isinstance(op_ctx, OperationsContext)
    _assert_no_runtime_ref(op_ctx, "rt.operations_context()")
    _assert_no_runtime_ref(ensure_operations_context(rt), "ensure_operations_context(rt)")
    _assert_no_runtime_ref(ensure_logistics_context(rt), "ensure_logistics_context(rt)")
