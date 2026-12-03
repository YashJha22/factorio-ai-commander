"""一键安装 / 自检 / Mod 打包 CLI（server/cli.py）与 Mod 原生设置/双语本地化测试。"""

from __future__ import annotations

import json
import os
import re
import shlex
import socket
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest

from server.core.cli import (
    MOD_NAME,
    MOD_SRC,
    REPO_ROOT,
    build_mcp_snippet,
    default_mcp_config_path,
    detect_factorio_paths,
    enable_client_rcon_in_ini,
    enable_mod_in_list,
    ensure_rcon_and_config,
    install_mod,
    pack_mod_zip,
    read_mod_info,
    run_doctor,
    write_mcp_config,
)
from server.core.config import Transport, load_settings


def test_detect_portable_vs_system_mods_dir(tmp_path: Path) -> None:
    game_dir = tmp_path / "FactorioPortable"
    game_dir.mkdir()
    (game_dir / "config-path.cfg").write_text(
        "config-path=__PATH__executable__/../../config\nuse-system-read-write-data-directories=false\n",
        encoding="utf-8",
    )
    det = detect_factorio_paths(factorio_dir=game_dir, system="Windows", home=tmp_path, env={})
    assert det.portable is True
    assert det.mods_dir == game_dir / "mods"

    game_sys = tmp_path / "FactorioSteam"
    game_sys.mkdir()
    (game_sys / "config-path.cfg").write_text("use-system-read-write-data-directories=true\n", encoding="utf-8")
    det_sys = detect_factorio_paths(
        factorio_dir=game_sys, system="Windows", home=tmp_path, env={"APPDATA": str(tmp_path / "AppData")}
    )
    assert det_sys.portable is False
    assert det_sys.mods_dir == tmp_path / "AppData" / "Factorio" / "mods"


def test_install_mod_and_enable_preserves_existing_mods(tmp_path: Path) -> None:
    mods_dir = tmp_path / "mods"
    mods_dir.mkdir()
    (mods_dir / "mod-list.json").write_text(
        json.dumps({"mods": [{"name": "base", "enabled": True}, {"name": "space-age", "enabled": True}]}),
        encoding="utf-8",
    )
    res = install_mod(mods_dir, copy=True, enable=True)
    assert res["method"] == "copy"
    assert (mods_dir / MOD_NAME / "info.json").exists()
    assert (mods_dir / MOD_NAME / "settings.lua").exists()
    ml = json.loads((mods_dir / "mod-list.json").read_text(encoding="utf-8"))
    by_name = {m["name"]: m["enabled"] for m in ml["mods"]}
    assert by_name["base"] is True
    assert by_name["space-age"] is True
    assert by_name[MOD_NAME] is True

    # 再次启用保持幂等不重复
    enable_mod_in_list(mods_dir, MOD_NAME)
    ml2 = json.loads((mods_dir / "mod-list.json").read_text(encoding="utf-8"))
    assert sum(1 for m in ml2["mods"] if m["name"] == MOD_NAME) == 1


def test_ensure_rcon_and_config_autoloads_rcon_pw(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    out = ensure_rcon_and_config(config_path=cfg_path, port=27199, build_mode="character")
    assert out["pw_created"] is True
    assert out["config_written"] is True
    assert len(out["password"]) == 24

    # 无需任何环境变量，load_settings 自动读取同目录 rcon.pw
    st = load_settings(cfg_path, env={})
    assert st.rcon.port == 27199
    assert st.rcon.password.get_secret_value() == out["password"]
    assert st.rcon.transport == Transport.FAI_COMMAND
    assert st.build_mode.value == "character"

    # 二次调用复用已有密码不覆盖
    out2 = ensure_rcon_and_config(config_path=cfg_path, port=27199)
    assert out2["pw_created"] is False
    assert out2["password"] == out["password"]


def test_enable_client_rcon_in_ini_creates_backup_and_updates_other(tmp_path: Path) -> None:
    ini = tmp_path / "config.ini"
    ini.write_text(
        "[path]\nread-data=__PATH__executable__/../../data\n\n[other]\n; local-rcon-socket=\n; local-rcon-password=\nautosave-interval=5\n",
        encoding="utf-8",
    )
    res = enable_client_rcon_in_ini(ini, "127.0.0.1", 27015, "secret123")
    assert res["backup"] is not None and Path(res["backup"]).exists()
    txt = ini.read_text(encoding="utf-8")
    assert "local-rcon-socket=127.0.0.1:27015" in txt
    assert "local-rcon-password=secret123" in txt
    assert "autosave-interval=5" in txt
    assert txt.count("local-rcon-socket=") == 1


def test_pack_mod_zip_official_layout_and_mcp_merge(tmp_path: Path) -> None:
    res = pack_mod_zip(out_dir=tmp_path / "dist")
    zp = Path(res["zip_path"])
    assert zp.exists()
    ver = res["version"]
    with zipfile.ZipFile(zp) as zf:
        names = set(zf.namelist())
    assert f"{MOD_NAME}_{ver}/info.json" in names
    assert f"{MOD_NAME}_{ver}/control.lua" in names
    assert f"{MOD_NAME}_{ver}/settings.lua" in names
    assert f"{MOD_NAME}_{ver}/locale/zh-CN/bridge.cfg" in names
    assert f"{MOD_NAME}_{ver}/locale/en/bridge.cfg" in names
    assert not any(".DS_Store" in n or "__pycache__" in n for n in names)

    mcp_file = tmp_path / "claude_desktop_config.json"
    mcp_file.write_text(json.dumps({"mcpServers": {"other": {"command": "echo"}}}), encoding="utf-8")
    snip = build_mcp_snippet(config_path=tmp_path / "config.toml")
    write_mcp_config(mcp_file, snip["server_entry"])
    merged = json.loads(mcp_file.read_text(encoding="utf-8"))
    assert "other" in merged["mcpServers"]
    assert merged["mcpServers"]["factorio"]["args"] == ["-m", "server.interface.mcp_server"]


def test_doctor_reports_installed_and_handles_offline_rcon(tmp_path: Path) -> None:
    mods_dir = tmp_path / "mods"
    install_mod(mods_dir, copy=True, enable=True)
    cfg_path = tmp_path / "config.toml"
    ensure_rcon_and_config(config_path=cfg_path, port=1)
    rep = run_doctor(config_path=cfg_path, mods_dir=mods_dir)
    by_name = {c["name"]: c["status"] for c in rep["checks"]}
    assert by_name["python_deps"] == "OK"
    assert by_name["mod_source"] == "OK"
    assert by_name["mod_installed"] == "OK"
    assert by_name["mod_enabled"] == "OK"
    assert by_name["config_toml"] == "OK"
    assert by_name["rcon_password"] == "OK"
    assert by_name["rcon_tcp"] == "FAIL"


def test_mod_settings_locale_and_in_game_commands() -> None:
    settings_lua = (MOD_SRC / "settings.lua").read_text(encoding="utf-8")
    ctrl_lua = (MOD_SRC / "control.lua").read_text(encoding="utf-8")
    zh = (MOD_SRC / "locale" / "zh-CN" / "bridge.cfg").read_text(encoding="utf-8")
    en = (MOD_SRC / "locale" / "en" / "bridge.cfg").read_text(encoding="utf-8")
    for key in (
        "fai-build-mode", "fai-human-margin", "fai-allow-cheats",
        "fai-auto-supply", "fai-auto-craft", "fai-defend",
        "fai-auto-respawn-seconds", "fai-chat-prefix", "fai-welcome-message",
    ):
        assert key in settings_lua
        assert f"{key}=" in zh
        assert f"{key}=" in en
    assert "on_runtime_mod_setting_changed" in ctrl_lua
    assert 'commands.add_command("fai-status"' in ctrl_lua
    assert 'commands.add_command("fai-help"' in ctrl_lua
    assert "on_player_joined_game" in ctrl_lua


def test_build_mcp_snippet_preserves_venv_symlink_and_cross_platform_quoting(tmp_path: Path) -> None:
    """macOS/Linux 上 .venv/bin/python 通常是软链，绝不可 .resolve() 脱出虚拟环境；且 POSIX/Windows 命令引号安全。"""
    base_py = tmp_path / "base_python3"
    base_py.write_text("#!/bin/sh\n", encoding="utf-8")
    venv_bin = tmp_path / "my dir ($1)" / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_py = venv_bin / "python"
    venv_py.symlink_to(base_py)
    fai_mcp = venv_bin / "fai-mcp"
    fai_mcp.write_text("#!/bin/sh\n", encoding="utf-8")
    cfg = tmp_path / "my dir ($1)" / "server" / "config.toml"

    posix = build_mcp_snippet(python_exe=venv_py, config_path=cfg, system="Darwin")
    assert posix["server_entry"]["command"] == str(venv_py)
    assert str(base_py) not in posix["server_entry"]["command"]
    assert shlex.split(posix["claude_code_cmd"]) == [
        "claude", "mcp", "add", "factorio", "--env", f"FAI_CONFIG={cfg}", "--", str(fai_mcp),
    ]

    # Windows：优先同目录 fai-mcp.exe，带空格路径使用双引号包裹
    win_scripts = tmp_path / "Factorio AI" / ".venv" / "Scripts"
    win_scripts.mkdir(parents=True)
    win_py = win_scripts / "python.exe"
    win_py.write_text("", encoding="utf-8")
    win_mcp = win_scripts / "fai-mcp.exe"
    win_mcp.write_text("", encoding="utf-8")
    win = build_mcp_snippet(python_exe=win_py, config_path=cfg, system="Windows")
    assert f'"{win_mcp}"' in win["claude_code_cmd"]
    assert f'"FAI_CONFIG={cfg}"' in win["claude_code_cmd"]

    # default_mcp_config_path 跨平台路径
    assert default_mcp_config_path("cursor", system="Linux", home=tmp_path) == tmp_path / ".cursor" / "mcp.json"
    assert (
        default_mcp_config_path("claude-desktop", system="Windows", home=tmp_path, env={"APPDATA": str(tmp_path / "AppData")})
        == tmp_path / "AppData" / "Claude" / "claude_desktop_config.json"
    )
    assert (
        default_mcp_config_path("claude-desktop", system="Darwin", home=tmp_path)
        == tmp_path / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    )


def test_install_mod_refuses_clobbering_source_dir() -> None:
    with pytest.raises(ValueError, match="不能与 Mod 源码目录相同"):
        install_mod(MOD_SRC.parent, mod_src=MOD_SRC, copy=True, enable=False)
    assert (MOD_SRC / "info.json").exists()


def test_doctor_with_mocked_live_ping_and_version_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """模拟实时 RCON 连通：全绿（Space Age + 多行星表面），以及游戏内旧版 Mod 给出 WARN。"""
    mods_dir = tmp_path / "mods"
    install_mod(mods_dir, copy=True, enable=True)
    cfg_path = tmp_path / "config.toml"
    ensure_rcon_and_config(config_path=cfg_path, port=27198)
    src_ver = str(read_mod_info(MOD_SRC)["version"])

    class DummySock:
        def __enter__(self) -> DummySock:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: DummySock())

    live_ver = {"v": src_ver}

    class FakeBridge:
        def __init__(self, rcon_cfg: Any) -> None:
            self.rcon_cfg = rcon_cfg
            self.closed = False

        def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
            if cmd == "ping":
                return {
                    "protocol": 1, "mod": live_ver["v"], "base": "2.1.24",
                    "space_age": True, "tick": 12345, "players": 1,
                }
            if cmd == "list_surfaces":
                return {"surfaces": [{"name": "nauvis"}, {"name": "vulcanus"}, {"name": "aquilo"}]}
            return {}

        def close(self) -> None:
            self.closed = True

    import server.core.rcon_client as rc
    monkeypatch.setattr(rc, "FactorioBridge", FakeBridge)

    rep = run_doctor(config_path=cfg_path, mods_dir=mods_dir)
    assert rep["ok"] is True
    by_name = {c["name"]: c for c in rep["checks"]}
    assert by_name["rcon_ping"]["status"] == "OK"
    assert "Space Age" in by_name["rcon_ping"]["detail"]
    assert by_name["surfaces"]["status"] == "OK"
    assert "aquilo" in by_name["surfaces"]["detail"]
    assert "mod_runtime_version" not in by_name

    # 运行中旧版本 Mod 时报 WARN 但不阻断连通性
    live_ver["v"] = "0.1.0"
    rep_old = run_doctor(config_path=cfg_path, mods_dir=mods_dir)
    by_old = {c["name"]: c for c in rep_old["checks"]}
    assert by_old["mod_runtime_version"]["status"] == "WARN"


def test_settings_lua_factorio_2_1_schema_and_bootstrap_scripts() -> None:
    """核对 settings.lua 符合 Factorio 2.1 原型结构，以及 Windows / POSIX 一键引导脚本语法与权限。"""
    raw = (MOD_SRC / "settings.lua").read_text(encoding="utf-8")
    clean = re.sub(r"--[^\n]*", "", raw)
    assert clean.count("{") == clean.count("}") and clean.count("(") == clean.count(")")
    assert "!=" not in clean
    assert "data:extend(" in clean
    # 所有配置项均为 runtime-global 且 type 合法
    types = re.findall(r'\btype\s*=\s*"([^"]+)"', clean)
    stypes = re.findall(r'\bsetting_type\s*=\s*"([^"]+)"', clean)
    assert len(types) == 9 and set(types) <= {"bool-setting", "int-setting", "double-setting", "string-setting"}
    assert len(stypes) == 9 and set(stypes) == {"runtime-global"}

    # Bootstrap 脚本检查
    win_bat = REPO_ROOT / "scripts" / "setup_windows.bat"
    sh_script = REPO_ROOT / "scripts" / "setup.sh"
    assert win_bat.exists() and sh_script.exists()
    bat_txt = win_bat.read_text(encoding="utf-8")
    assert "chcp 65001" in bat_txt
    assert "pip install -e" in bat_txt
    assert ".venv" in bat_txt and "fai" in bat_txt and "pause" in bat_txt
    assert os.access(sh_script, os.X_OK), "scripts/setup.sh 必须有可执行权限 (+x)"
    chk = subprocess.run(["bash", "-n", str(sh_script)], capture_output=True, text=True)
    assert chk.returncode == 0, chk.stderr


def test_doctor_missing_explicit_config_does_not_fallback_and_zip_checks(tmp_path: Path) -> None:
    """回归 P1 #18：显式 --config 不存在时绝不回退读取默认 server/config.toml/rcon.pw；旧版 zip 与目录+zip 共存均告警。"""
    mods_dir = tmp_path / "mods"
    mods_dir.mkdir()
    # 1) 仅有旧版本 zip（0.1.0 != 当前源码版本）→ mod_installed 报 WARN
    old_zip = mods_dir / f"{MOD_NAME}_0.1.0.zip"
    with zipfile.ZipFile(old_zip, "w") as zf:
        zf.writestr(f"{MOD_NAME}_0.1.0/info.json", json.dumps({"name": MOD_NAME, "version": "0.1.0"}))
    missing_cfg = tmp_path / "does_not_exist" / "config.toml"
    rep = run_doctor(config_path=missing_cfg, mods_dir=mods_dir, port_override=1)
    by_name = {c["name"]: c for c in rep["checks"]}
    assert by_name["mod_installed"]["status"] == "WARN"
    assert "0.1.0" in by_name["mod_installed"]["detail"]
    assert by_name["config_toml"]["status"] == "FAIL"
    assert by_name["rcon_password"]["status"] == "FAIL"
    assert rep["ok"] is False

    # 2) 安装新版解压目录后仍残留旧 zip → mod_installed=OK 且新增 mod_conflict=WARN
    install_mod(mods_dir, copy=True, enable=True)
    cfg_path = tmp_path / "config.toml"
    ensure_rcon_and_config(config_path=cfg_path, port=1)
    rep2 = run_doctor(config_path=cfg_path, mods_dir=mods_dir)
    by_name2 = {c["name"]: c for c in rep2["checks"]}
    assert by_name2["mod_installed"]["status"] == "OK"
    assert by_name2["mod_conflict"]["status"] == "WARN"
    assert old_zip.name in by_name2["mod_conflict"]["detail"]


def test_enable_client_rcon_preserves_crlf_and_ensure_config_reads_existing_port(tmp_path: Path) -> None:
    """回归 P2 #22：config.ini 原子写入保留 CRLF；保留既有 config.toml 时返回真实 host/port 而非 CLI 默认值。"""
    ini = tmp_path / "config.ini"
    ini.write_bytes(b"[other]\r\n; local-rcon-socket=\r\n; local-rcon-password=\r\nautosave-interval=5\r\n")
    enable_client_rcon_in_ini(ini, "127.0.0.1", 27888, "pw123")
    raw = ini.read_bytes()
    assert b"\r\n" in raw
    assert b"\n" not in raw.replace(b"\r\n", b"")
    assert not (tmp_path / "config.ini.fai.tmp").exists()

    cfg_path = tmp_path / "config.toml"
    ensure_rcon_and_config(config_path=cfg_path, host="127.0.0.2", port=27888)
    # 二次调用不覆盖，传入默认 host/port，仍应返回已保留配置里的 127.0.0.2:27888
    res2 = ensure_rcon_and_config(config_path=cfg_path, host="127.0.0.1", port=27015, overwrite_config=False)
    assert res2["config_written"] is False
    assert res2["host"] == "127.0.0.2"
    assert res2["port"] == 27888


def test_config_password_file_priority_and_missing_error(tmp_path: Path) -> None:
    """回归 P1 #18：FAI_RCON_PASSWORD 优先于缺失的 FAI_RCON_PASSWORD_FILE；仅设缺失文件时抛清晰 ValueError。"""
    cfg_path = tmp_path / "config.toml"
    ensure_rcon_and_config(config_path=cfg_path, port=27111)
    st = load_settings(cfg_path, env={
        "FAI_RCON_PASSWORD": "direct-secret",
        "FAI_RCON_PASSWORD_FILE": str(tmp_path / "missing.pw"),
    })
    assert st.rcon.password.get_secret_value() == "direct-secret"

    with pytest.raises(ValueError, match="FAI_RCON_PASSWORD_FILE"):
        load_settings(cfg_path, env={"FAI_RCON_PASSWORD_FILE": str(tmp_path / "missing.pw")})


@pytest.mark.parametrize(
    "key",
    ["FAI_RCON_PORT", "FAI_NEST_CLEAR", "FAI_RAIL_ESCALATION_DIST", "FAI_MAX_ENGINEERS_PER_PLANET"],
)
def test_invalid_int_env_names_the_variable(tmp_path: Path, key: str) -> None:
    """回归 #1：整数环境变量的值非法时，报错要指名变量和原值，而不是裸的 int() 报错。"""
    cfg_path = tmp_path / "config.toml"
    ensure_rcon_and_config(config_path=cfg_path, port=27111)
    with pytest.raises(ValueError) as exc:
        load_settings(cfg_path, env={key: "abc"})
    assert key in str(exc.value)
    assert "abc" in str(exc.value)


def test_valid_int_env_overrides_the_config_file(tmp_path: Path) -> None:
    """回归 #1：四个整数环境变量的合法值仍然照旧覆盖配置文件。"""
    cfg_path = tmp_path / "config.toml"
    ensure_rcon_and_config(config_path=cfg_path, port=27111)
    st = load_settings(cfg_path, env={
        "FAI_RCON_PORT": "27199",
        "FAI_NEST_CLEAR": "7",
        "FAI_RAIL_ESCALATION_DIST": "420",
        "FAI_MAX_ENGINEERS_PER_PLANET": "3",
    })
    assert st.rcon.port == 27199
    assert st.nest_clear == 7
    assert st.rail_escalation_dist == 420
    assert st.max_engineers_per_planet == 3


def test_onboarding_scripts_windows_and_posix_regressions() -> None:
    """回归 P0 #6 + P2 #22：验证 bat/sh 引导与 RCON 启动脚本的引号/括号/pip 校验/换行符/权限。"""
    setup_bat = (REPO_ROOT / "scripts" / "setup_windows.bat").read_bytes()
    assert b"\r\n" in setup_bat and b"\n" not in setup_bat.replace(b"\r\n", b"")
    sb = setup_bat.decode("utf-8")
    assert "for %%A in (%*)" not in sb
    assert ":parse_args" in sb and "PASS_ARGS" in sb
    assert "EnableDelayedExpansion" not in sb
    assert "-m pip --version" in sb

    rcon_bat = (REPO_ROOT / "scripts" / "start_factorio_rcon.bat").read_bytes()
    assert b"\r\n" in rcon_bat and b"\n" not in rcon_bat.replace(b"\r\n", b"")
    rb = rcon_bat.decode("utf-8")
    assert "$env:FAI_RCON_PASSWORD_FILE" in rb
    assert "CreateDirectory" in rb
    assert "if errorlevel 1" in rb

    setup_sh = REPO_ROOT / "scripts" / "setup.sh"
    ss = setup_sh.read_text(encoding="utf-8")
    assert "python3.14" in ss and "-m pip --version" in ss
    assert os.access(setup_sh, os.X_OK)

    rcon_sh = REPO_ROOT / "scripts" / "start_factorio_rcon.sh"
    rs = rcon_sh.read_text(encoding="utf-8")
    assert "/Applications/factorio.app/Contents/MacOS/factorio" in rs
    assert 'mkdir -p "$(dirname "$PW_FILE")"' in rs
    assert os.access(rcon_sh, os.X_OK)
    chk = subprocess.run(["bash", "-n", str(rcon_sh)], capture_output=True, text=True)
    assert chk.returncode == 0, chk.stderr
