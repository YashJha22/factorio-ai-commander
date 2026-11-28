"""tools/ 实机校验与诊断脚本全量语法、AST 导入目标解析与无副作用导入测试。

确保 tools/ 下每一个 .py 脚本均对齐 MIT 公理设计 10 层 server/ 架构，
且所有顶层与函数内延迟 import 均指向真实存在的模块与符号（严禁残留旧路径）。
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from server.core.config import Settings
from server.execution.runtime import FactoryRuntime

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_ROOT = REPO_ROOT / "tools"

# 10 层合法顶层子包（与 tests/test_architecture_axioms.py 对齐）
VALID_SERVER_LAYERS: frozenset[str] = frozenset(
    {
        "core",
        "rules",
        "perception",
        "world",
        "geometry",
        "planning",
        "logistics",
        "operations",
        "execution",
        "interface",
    }
)


def _all_tool_scripts() -> list[Path]:
    return sorted(
        p for p in TOOLS_ROOT.rglob("*.py")
        if "__pycache__" not in p.parts
    )


def _tool_module_name(path: Path) -> str:
    rel = path.relative_to(REPO_ROOT).with_suffix("")
    return ".".join(rel.parts)


TOOL_SCRIPTS = _all_tool_scripts()


def test_tools_scripts_discovered() -> None:
    names = {p.relative_to(TOOLS_ROOT).as_posix() for p in TOOL_SCRIPTS}
    expected = {
        "check_lua_api.py",
        "chem_preview.py",
        "make_video.py",
        "probes/diag_power.py",
        "record_build.py",
        "sa_coverage.py",
        "sa_reserve.py",
        "smoke_extra.py",
        "smoke_test.py",
        "verify_bus_ingame.py",
        "verify_modules.py",
        "verify_mp.py",
        "verify_stage3.py",
        "verify_upgrade.py",
    }
    assert expected <= names, f"缺少预期脚本：{sorted(expected - names)}"


@pytest.mark.parametrize("script_path", TOOL_SCRIPTS, ids=lambda p: p.relative_to(TOOLS_ROOT).as_posix())
def test_tool_script_compiles_cleanly(script_path: Path) -> None:
    source = script_path.read_text(encoding="utf-8")
    compile(source, str(script_path), "exec")


@pytest.mark.parametrize("script_path", TOOL_SCRIPTS, ids=lambda p: p.relative_to(TOOLS_ROOT).as_posix())
def test_tool_script_all_server_imports_valid(script_path: Path) -> None:
    """递归扫描 AST（含函数内延迟导入），验证全部 server.* 导入均符合 10 层架构且符号存在。"""
    source = script_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(script_path))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "server" or alias.name.startswith("server."):
                    parts = alias.name.split(".")
                    if len(parts) >= 2:
                        assert parts[1] in VALID_SERVER_LAYERS, (
                            f"{script_path.relative_to(REPO_ROOT)}:{node.lineno} 导入了已删除的旧路径 {alias.name}"
                        )
                    importlib.import_module(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod_name = node.module or ""
            if mod_name == "server" or mod_name.startswith("server."):
                parts = mod_name.split(".")
                if len(parts) >= 2:
                    assert parts[1] in VALID_SERVER_LAYERS, (
                        f"{script_path.relative_to(REPO_ROOT)}:{node.lineno} 导入了已删除的旧路径 {mod_name}"
                    )
                mod = importlib.import_module(mod_name)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    has_attr = hasattr(mod, alias.name)
                    if not has_attr:
                        # 可能是子模块（from server.geometry import templates）
                        sub_spec = importlib.util.find_spec(f"{mod_name}.{alias.name}")
                        assert sub_spec is not None, (
                            f"{script_path.relative_to(REPO_ROOT)}:{node.lineno}: "
                            f"{mod_name} 不存在属性或子模块 {alias.name!r}"
                        )


@pytest.mark.parametrize("script_path", TOOL_SCRIPTS, ids=lambda p: p.relative_to(TOOLS_ROOT).as_posix())
def test_tool_script_imports_cleanly(script_path: Path) -> None:
    """实际执行 import，确认无 ModuleNotFoundError / ImportError 且无连服/写盘等顶层副作用。"""
    mod_name = _tool_module_name(script_path)
    mod = importlib.import_module(mod_name)
    assert mod is not None
    assert callable(getattr(mod, "main", None)), f"{mod_name} 应暴露可调用的 main() 入口"


def test_offline_tool_helpers_smoke(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """验证无需 Factorio 实机的纯离线工具函数可直接跑通，且 import 无写盘副作用。"""
    from tools import check_lua_api, chem_preview, make_video, sa_coverage, verify_bus_ingame

    assert not (REPO_ROOT / "sa_coverage.json").exists(), "导入 tools.sa_coverage 不应产生 sa_coverage.json 副作用"
    assert callable(sa_coverage.run)

    bm = verify_bus_ingame.build_base(3000, 3000)
    full = bm.full_layout()
    rep = bm.validate()
    assert rep.ok, f"verify_bus_ingame.build_base 离线校验失败：{rep}"
    pairs, ug_issues = verify_bus_ingame.underground_pairs(full, verify_bus_ingame.D)
    assert pairs and not ug_issues
    assert float(bm.state.module("gc").info.get("rate", 0)) > 0

    chem_preview.preview("plastic-bar", 2, 2)
    out = capsys.readouterr().out
    assert "collisions []" in out
    assert "flow []" in out

    stripped = check_lua_api.strip_lua('-- comment\nlocal x = "hello"\nreturn x\n')
    assert "comment" not in stripped and "return x" in stripped

    if importlib.util.find_spec("PIL") is None:
        with pytest.raises(RuntimeError, match="Pillow"):
            make_video._require_pil()


def test_tool_scripts_standalone_cli_from_outside_repo(tmp_path: Path) -> None:
    """从仓库外工作目录直接运行脚本（不设 PYTHONPATH），确认 sys.path 自举与 CLI 参数处理正常。"""
    chem = subprocess.run(
        [sys.executable, str(TOOLS_ROOT / "chem_preview.py"), "plastic-bar", "1", "1"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert chem.returncode == 0, chem.stderr
    assert "collisions []" in chem.stdout

    bus_help = subprocess.run(
        [sys.executable, str(TOOLS_ROOT / "verify_bus_ingame.py"), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert bus_help.returncode == 0, bus_help.stderr
    assert "--origin" in bus_help.stdout

    extra_usage = subprocess.run(
        [sys.executable, str(TOOLS_ROOT / "smoke_extra.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert extra_usage.returncode == 2, extra_usage.stderr
    assert "brownfield" in extra_usage.stdout


def test_runtime_tools_attribute_alignment(tmp_path: Path) -> None:
    """确认所有依赖 FactoryRuntime 的实机脚本所调用的方法与属性在当前 L8 运行时上均存在。"""

    class _DummyBridge:
        def call(self, *args: object, **kwargs: object) -> dict[str, object]:
            return {}

        def raw(self, *args: object, **kwargs: object) -> str:
            return ""

    rt = FactoryRuntime(Settings(state_file=tmp_path / "base_state.json"), _DummyBridge())
    required_attrs = [
        "bridge", "s", "bm", "plans", "supplier", "data", "tech", "tier_map",
        "refresh_game_data", "_need_bus", "scan_grid", "_save", "_zones", "_in_boxes",
        "_specs", "_wait_job", "_power_budget", "_ai_entities", "_resolve_lane_refs",
        "upgrade_research", "plan_production", "plan_research", "lane_spare",
        "init_main_bus", "execute_plan", "add_meters", "plan_platform",
        "launch_platform", "quota_add", "quotas", "connect_depot", "platform_status",
        "build_power_block", "check_mines", "plan_upgrade", "upgrade_factory",
        "plan_modules",
    ]
    missing = [a for a in required_attrs if not hasattr(rt, a)]
    assert not missing, f"FactoryRuntime 缺少 tools/ 依赖的属性或方法：{missing}"
    for sp_attr in ("recs", "_legs", "ore_amount"):
        assert hasattr(rt.supplier, sp_attr), f"MiningLogistics 缺少 tools/ 依赖的属性：{sp_attr}"


@pytest.mark.parametrize("script_path", TOOL_SCRIPTS, ids=lambda p: p.relative_to(TOOLS_ROOT).as_posix())
def test_all_tool_scripts_cli_help_clean_without_rcon(script_path: Path, tmp_path: Path) -> None:
    """每个 tools/ 脚本从仓库外执行 `--help` 都应直接打印用法并退出 0，绝不尝试连 RCON 或报 IndexError/KeyError。"""
    proc = subprocess.run(
        [sys.executable, str(script_path), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"{script_path.name} --help 失败：stderr={proc.stderr!r}"
    assert "Traceback" not in proc.stderr
    assert proc.stdout.strip(), f"{script_path.name} --help 未输出帮助说明"


def test_tool_scripts_missing_args_exit_cleanly_without_rcon(tmp_path: Path) -> None:
    """缺少必填参数时应打印用法并优雅退出，而不是先连 RCON 或抛出 IndexError。"""
    for rel in ("verify_upgrade.py", "verify_modules.py", "probes/diag_power.py", "record_build.py", "make_video.py", "check_lua_api.py"):
        proc = subprocess.run(
            [sys.executable, str(TOOLS_ROOT / rel)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode != 0, f"{rel} 无参数调用应返回非零退出码"
        assert "Traceback" not in proc.stderr, f"{rel} 无参数调用抛出未捕获异常：{proc.stderr}"


def test_verify_stage3_powerdry_purges_plan_from_world_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """回归：cmd_powerdry 结束后必须从 WorldStore 彻底删除试算计划，重载运行时不应残留幽灵计划。"""
    from tools import verify_stage3

    class _FakeBridge:
        def call(self, cmd: str, args: object = None) -> dict[str, object]:
            if cmd == "ping":
                return {"mod": "0.2.0", "base": "2.1.24", "space_age": False, "tick": 100}
            if cmd == "power":
                return {"satisfy": 1.0, "prod_w": 1e6, "cons_w": 1e5}
            if cmd == "power_budget":
                return {"boilers": 10, "use_w": 1e5, "steam_engines": 20}
            if cmd == "power_flow":
                return {"prod_w": 1e6}
            if cmd == "read_map_tags":
                return {"taps": [], "zones": [], "no_ai": []}
            if cmd == "audit_existing_factory":
                return {"machines": 0, "net": {}}
            if cmd == "scan_area":
                return {"rows": ["." * 64 for _ in range(64)], "x0": 0, "y0": 0}
            return {}

        def raw(self, *args: object, **kwargs: object) -> str:
            return ""

    sf = tmp_path / "base_state.json"
    rt = FactoryRuntime(Settings(state_file=sf), _FakeBridge())
    monkeypatch.setattr(sys, "argv", ["verify_stage3.py", "powerdry", "iron-gear-wheel", "0.5"])
    verify_stage3.cmd_powerdry(rt)
    out = capsys.readouterr().out
    assert "== budget" in out and "== steps" in out
    assert not rt.plans, f"内存中不应残留 dry-run 计划：{list(rt.plans)}"

    reloaded = FactoryRuntime(Settings(state_file=sf), _FakeBridge())
    assert not reloaded.plans, f"WorldStore 中不应残留 dry-run 计划：{list(reloaded.plans)}"
    assert not reloaded.store.snapshot(reloaded.s.surface).plans


def test_verify_upgrade_and_modules_collect_chunked_step_jobs(tmp_path: Path) -> None:
    """回归：ExecutionEngine._run_steps 过滤了 results['jobs']，脚本必须能从 plan.step.jobs 取回全部分片 job。"""
    from server.planning import Plan, PlanStep
    from tools import verify_upgrade

    class _DummyBridge:
        def call(self, *args: object, **kwargs: object) -> dict[str, object]:
            return {}

        def raw(self, *args: object, **kwargs: object) -> str:
            return ""

    rt = FactoryRuntime(Settings(state_file=tmp_path / "base_state.json"), _DummyBridge())
    step = PlanStep(id="s1-upgrade", kind="upgrade", title="upgrade", job=101, jobs=[101, 102, 103])
    rt.plans["p9"] = Plan(id="p9", product="upgrade", rate=0.0, steps=[step])

    # 模拟 ExecutionEngine._run_steps 过滤后仅保留 "job" 而无 "jobs" 的结果条目
    filtered_result = {"step": "s1-upgrade", "ok": True, "job": 101}
    assert verify_upgrade._collect_result_jobs(rt, "p9", filtered_result) == [101, 102, 103]
    # 无 plan 缓存时回退到单 job
    assert verify_upgrade._collect_result_jobs(rt, "missing", filtered_result) == [101]


def test_diag_power_and_verify_upgrade_human_require_bus(tmp_path: Path) -> None:
    """回归：未初始化总线时 diag_power.diagnose 与 verify_upgrade.human 应报 CommandError 而非 NoneType AttributeError。"""
    from server.core.utils import CommandError
    from tools import verify_upgrade
    from tools.probes import diag_power

    class _DummyBridge:
        def call(self, *args: object, **kwargs: object) -> dict[str, object]:
            return {}

        def raw(self, *args: object, **kwargs: object) -> str:
            return ""

    rt = FactoryRuntime(Settings(state_file=tmp_path / "base_state.json"), _DummyBridge())
    with pytest.raises(CommandError, match="总线"):
        diag_power.diagnose(rt, 4)
    with pytest.raises(CommandError, match="总线"):
        verify_upgrade.human(rt)


def test_docs_have_no_stale_legacy_module_paths() -> None:
    """确保 README.md 与 docs/AGENT_GUIDE.md / docs/USER_GUIDE.md 不残留已删除的旧 server/* 扁平模块路径。"""
    import re

    stale_pattern = re.compile(
        r"\bserver[./](?:"
        r"commander|templates|planner|defense|bus_manager|supply|rail_supply|fluid_supply|"
        r"rail_router|pipe_router|robonet|terrain|gamedata|solver|lane_audit|upgrade|"
        r"module_fit|tech|surface_ctx|rcon_client|event_watcher|state_compressor|"
        r"bootstrap|cli|router|agent_swarm|mcp_server|config\.py"
        r")\b"
    )
    for rel in ("README.md", "docs/AGENT_GUIDE.md", "docs/USER_GUIDE.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        hits = stale_pattern.findall(text)
        assert not hits, f"{rel} 残留已删除的旧模块路径：{sorted(set(hits))}"
