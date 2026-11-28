"""Factorio AI Commander 一键安装、自检诊断与 Mod 打包 CLI（`fai setup` / `fai doctor` / `fai pack-mod`）。

目标：把新玩家从零接入异星工厂 2.1 的步骤压缩到 3 步（60 秒内完成）：
1. `fai setup`：自动识别 Windows / macOS / Linux 的 Factorio 安装目录与 `mods/` 目录，一键软链/复制
   `factorio_ai_bridge` 并在 `mod-list.json` 中自动启用；生成随机 `server/rcon.pw` 与 `server/config.toml`；
   可选自动写好客户端 `config.ini` 的本地 RCON 参数（进游戏直接“多人游戏 → 主持已保存的游戏”即可）；
   自动输出或写入 Claude Code / Claude Desktop / Cursor MCP 配置。
2. `fai doctor`：一键自检 Python 依赖、Mod 安装与版本、配置与密码、RCON 端口与实机 `ping` 连通性，
   针对任何红项直接给出可复制的一行修复命令。
3. `fai pack-mod`：一键打出符合 Factorio 官方 Mod 门户与联机分发规范的 `dist/factorio_ai_bridge_<version>.zip`。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import secrets
import shlex
import shutil
import socket
import stat
import string
import subprocess
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from server.core.config import SERVER_DIR, BuildMode, Settings, Transport, load_settings
from server.core.utils import lua_list

REPO_ROOT = SERVER_DIR.parent
MOD_SRC = REPO_ROOT / "mod" / "factorio_ai_bridge"
MOD_NAME = "factorio_ai_bridge"


@dataclass
class DetectedPaths:
    system: str
    factorio_dir: Path | None = None
    data_dir: Path | None = None
    mods_dir: Path | None = None
    config_ini: Path | None = None
    portable: bool = False
    notes: list[str] = field(default_factory=list)


def read_mod_info(mod_src: Path = MOD_SRC) -> dict[str, Any]:
    info_path = mod_src / "info.json"
    if not info_path.exists():
        raise FileNotFoundError(f"找不到 Mod 描述文件：{info_path}")
    return json.loads(info_path.read_text(encoding="utf-8"))


def _read_config_path_cfg(factorio_dir: Path) -> bool | None:
    """读取游戏根目录 config-path.cfg：True=使用系统用户目录，False=便携版目录，None=未找到。"""
    cfg = factorio_dir / "config-path.cfg"
    if not cfg.exists():
        return None
    for raw in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("use-system-read-write-data-directories"):
            _, _, val = line.partition("=")
            return val.strip().lower() == "true"
    return None


def detect_factorio_paths(
    factorio_dir: Path | None = None,
    mods_dir: Path | None = None,
    *,
    system: str | None = None,
    home: Path | None = None,
    env: dict[str, str] | None = None,
) -> DetectedPaths:
    """跨平台自动发现 Factorio 安装目录、读写数据目录、mods 目录和 config.ini。"""
    sys_name = system or platform.system()
    home_dir = home or Path.home()
    env_map = os.environ if env is None else env
    res = DetectedPaths(system=sys_name)

    # 1. 查找 Factorio 游戏本体目录（用于便携版判断和启动脚本参考）
    install_cands: list[Path] = []
    if factorio_dir is not None:
        install_cands.append(Path(factorio_dir))
    elif env_map.get("FACTORIO_DIR"):
        install_cands.append(Path(env_map["FACTORIO_DIR"]))
    if sys_name == "Windows":
        pf86 = Path(env_map.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
        pf64 = Path(env_map.get("PROGRAMFILES", r"C:\Program Files"))
        install_cands.extend([
            pf86 / "Steam" / "steamapps" / "common" / "Factorio",
            pf64 / "Factorio",
            Path(r"D:\SteamLibrary\steamapps\common\Factorio"),
            Path(r"E:\SteamLibrary\steamapps\common\Factorio"),
            Path(r"D:\game\factorio"),
        ])
    elif sys_name == "Darwin":
        install_cands.extend([
            home_dir / "Library" / "Application Support" / "Steam" / "steamapps" / "common" / "Factorio" / "factorio.app" / "Contents",
            Path("/Applications/factorio.app/Contents"),
        ])
    else:
        install_cands.extend([
            home_dir / ".local" / "share" / "Steam" / "steamapps" / "common" / "Factorio",
            home_dir / ".steam" / "steam" / "steamapps" / "common" / "Factorio",
            Path("/opt/factorio"),
        ])

    for cand in install_cands:
        if cand.exists():
            res.factorio_dir = cand
            break

    # 2. 系统默认用户数据目录
    if sys_name == "Windows":
        appdata = Path(env_map.get("APPDATA", str(home_dir / "AppData" / "Roaming")))
        sys_data = appdata / "Factorio"
    elif sys_name == "Darwin":
        sys_data = home_dir / "Library" / "Application Support" / "factorio"
    else:
        sys_data = home_dir / ".factorio"

    # 3. 结合 config-path.cfg 判断系统目录还是便携版目录
    if mods_dir is not None:
        m = Path(mods_dir)
        res.mods_dir = m
        res.data_dir = m.parent
    else:
        use_sys: bool | None = None
        if res.factorio_dir is not None:
            use_sys = _read_config_path_cfg(res.factorio_dir)
        if use_sys is False and res.factorio_dir is not None:
            res.portable = True
            res.data_dir = res.factorio_dir
            res.mods_dir = res.factorio_dir / "mods"
            res.notes.append("检测到便携版 Factorio（config-path.cfg: use-system-read-write-data-directories=false）")
        elif sys_data.exists() or use_sys is True:
            res.data_dir = sys_data
            res.mods_dir = sys_data / "mods"
        elif res.factorio_dir is not None and (res.factorio_dir / "mods").exists():
            res.portable = True
            res.data_dir = res.factorio_dir
            res.mods_dir = res.factorio_dir / "mods"
        else:
            res.data_dir = sys_data
            res.mods_dir = sys_data / "mods"
            res.notes.append("未找到既有 mods 目录，将使用系统默认位置（也可以通过 --mods-dir 手动指定）")

    # 4. 查找 config.ini
    if res.data_dir is not None:
        for ini in (res.data_dir / "config" / "config.ini", res.data_dir / "config.ini"):
            if ini.exists():
                res.config_ini = ini
                break
        if res.config_ini is None:
            res.config_ini = res.data_dir / "config" / "config.ini"
    return res


def enable_mod_in_list(mods_dir: Path, mod_name: str = MOD_NAME) -> Path:
    """在 mods/mod-list.json 中启用指定 Mod，完整保留用户其他已装 Mod（含 space-age 等）。"""
    mods_dir.mkdir(parents=True, exist_ok=True)
    ml_path = mods_dir / "mod-list.json"
    mods: list[dict[str, Any]] = []
    if ml_path.exists():
        try:
            data = json.loads(ml_path.read_text(encoding="utf-8-sig"))
            raw = data.get("mods")
            if isinstance(raw, list):
                mods = [m for m in raw if isinstance(m, dict) and m.get("name")]
        except Exception:  # noqa: BLE001 - 损坏的 mod-list.json 重建基础条目
            mods = []
    if not any(m.get("name") == "base" for m in mods):
        mods.insert(0, {"name": "base", "enabled": True})
    found = False
    for m in mods:
        if m.get("name") == mod_name:
            m["enabled"] = True
            found = True
            break
    if not found:
        mods.append({"name": mod_name, "enabled": True})
    tmp = ml_path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"mods": mods}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(ml_path)
    return ml_path


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junc = getattr(path, "is_junction", None)
    if callable(is_junc) and is_junc():
        return True
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if reparse:
        try:
            attrs = getattr(os.lstat(path), "st_file_attributes", 0)
            return bool(attrs & reparse)
        except OSError:
            return False
    return False


def install_mod(
    mods_dir: Path,
    mod_src: Path = MOD_SRC,
    *,
    copy: bool = False,
    enable: bool = True,
) -> dict[str, Any]:
    """将 factorio_ai_bridge 安装到 mods_dir（默认软链/目录联接，失败自动回退复制）并启用。"""
    if not mod_src.exists():
        raise FileNotFoundError(f"找不到 Mod 源码目录：{mod_src}")
    mods_dir.mkdir(parents=True, exist_ok=True)
    target = mods_dir / MOD_NAME
    if target.exists() and not _is_link_or_junction(target) and target.resolve() == mod_src.resolve():
        raise ValueError(f"目标路径不能与 Mod 源码目录相同：{target}")

    # 清理旧版本同名目录/软链（同时提醒旧的 zip 包避免版本冲突）
    old_zips = sorted(p.name for p in mods_dir.glob(f"{MOD_NAME}_*.zip"))
    if target.exists() or _is_link_or_junction(target):
        if _is_link_or_junction(target):
            if target.is_symlink():
                target.unlink()
            else:
                os.rmdir(target)
        elif target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()

    method = "copy"
    if not copy:
        if platform.system() == "Windows":
            # Windows 目录联接（mklink /J）无需管理员权限
            r = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(target), str(mod_src.resolve())],
                capture_output=True, text=True,
            )
            if r.returncode == 0:
                method = "junction"
            else:
                shutil.copytree(mod_src, target, ignore=shutil.ignore_patterns(".DS_Store", "__pycache__", "*.pyc"))
                method = "copy-fallback"
        else:
            try:
                target.symlink_to(mod_src.resolve(), target_is_directory=True)
                method = "symlink"
            except OSError:
                shutil.copytree(mod_src, target, ignore=shutil.ignore_patterns(".DS_Store", "__pycache__", "*.pyc"))
                method = "copy-fallback"
    else:
        shutil.copytree(mod_src, target, ignore=shutil.ignore_patterns(".DS_Store", "__pycache__", "*.pyc"))
        method = "copy"

    ml_path = enable_mod_in_list(mods_dir, MOD_NAME) if enable else None
    info = read_mod_info(mod_src)
    return {
        "target": str(target),
        "method": method,
        "version": info.get("version", "?"),
        "mod_list": str(ml_path) if ml_path else None,
        "conflicting_zips": old_zips,
    }


def generate_rcon_password(length: int = 24) -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def ensure_rcon_and_config(
    *,
    config_path: Path = SERVER_DIR / "config.toml",
    pw_path: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 27015,
    build_mode: str = BuildMode.GHOST.value,
    transport: str = Transport.FAI_COMMAND.value,
    overwrite_config: bool = False,
) -> dict[str, Any]:
    """确保 rcon.pw 与 config.toml 就绪；已存在的密码文件直接复用，避免打断既有联机配置。"""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    pw_file = pw_path or config_path.with_name("rcon.pw")
    pw_created = False
    if pw_file.exists() and pw_file.read_text(encoding="utf-8-sig").strip():
        password = pw_file.read_text(encoding="utf-8-sig").strip()
    else:
        password = generate_rcon_password()
        pw_file.write_text(password + "\n", encoding="utf-8")
        try:
            os.chmod(pw_file, 0o600)
        except OSError:
            pass
        pw_created = True

    cfg_written = False
    if overwrite_config or not config_path.exists():
        body = (
            "# 由 `fai setup` 自动生成，可按需修改；环境变量 FAI_* 优先级更高。\n\n"
            f'build_mode = "{BuildMode(build_mode).value}"\n'
            'agent_id = "main"\n'
            'surface = "nauvis"\n'
            'state_file = "base_state.json"\n\n'
            "[rcon]\n"
            f'host = "{host}"\n'
            f"port = {int(port)}\n"
            '# password 留空时自动读取同目录 rcon.pw\n'
            'password = ""\n'
            f'transport = "{Transport(transport).value}"\n'
            "timeout_s = 10.0\n"
            "max_command_bytes = 8000\n"
            "chunk_bytes = 6000\n\n"
            "[watch]\n"
            "poll_interval_s = 0.2\n"
            "coalesce_window_s = 3.0\n"
        )
        config_path.write_text(body, encoding="utf-8")
        cfg_written = True
    eff_host = host
    eff_port = int(port)
    eff_password = password
    if not cfg_written and config_path.exists():
        try:
            existing = load_settings(config_path, env={})
            eff_host = existing.rcon.host
            eff_port = int(existing.rcon.port)
            ex_pw = existing.rcon.password.get_secret_value()
            if ex_pw:
                eff_password = ex_pw
        except Exception:  # noqa: BLE001 - 旧配置损坏时不阻断 setup
            pass
    return {
        "config_path": str(config_path),
        "config_written": cfg_written,
        "pw_path": str(pw_file),
        "pw_created": pw_created,
        "password": eff_password,
        "host": eff_host,
        "port": eff_port,
    }


def enable_client_rcon_in_ini(
    config_ini: Path,
    host: str,
    port: int,
    password: str,
) -> dict[str, Any]:
    """安全修改 Factorio 客户端 config.ini 的 [other] 段以启用本地 RCON（自动留 .fai.bak 备份，原子写入并保留原换行符）。"""
    config_ini.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Path | None = None
    lines: list[str] = []
    newline = "\r\n" if platform.system() == "Windows" else "\n"
    if config_ini.exists():
        backup_path = config_ini.with_suffix(config_ini.suffix + ".fai.bak")
        if not backup_path.exists():
            shutil.copy2(config_ini, backup_path)
        raw_bytes = config_ini.read_bytes()
        if b"\r\n" in raw_bytes:
            newline = "\r\n"
        elif b"\n" in raw_bytes:
            newline = "\n"
        lines = raw_bytes.decode("utf-8-sig", errors="replace").splitlines()

    sock_line = f"local-rcon-socket={host}:{int(port)}"
    pw_line = f"local-rcon-password={password}"

    out: list[str] = []
    in_other = False
    found_other = False
    set_sock = False
    set_pw = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_other:
                if not set_sock:
                    out.append(sock_line)
                    set_sock = True
                if not set_pw:
                    out.append(pw_line)
                    set_pw = True
            in_other = stripped.lower() == "[other]"
            if in_other:
                found_other = True
            out.append(line)
            continue
        if in_other:
            key = stripped.lstrip(";#").strip().split("=", 1)[0].strip().lower()
            if key == "local-rcon-socket":
                if not set_sock:
                    out.append(sock_line)
                    set_sock = True
                continue
            if key == "local-rcon-password":
                if not set_pw:
                    out.append(pw_line)
                    set_pw = True
                continue
        out.append(line)

    if in_other:
        if not set_sock:
            out.append(sock_line)
        if not set_pw:
            out.append(pw_line)
    elif not found_other:
        if out and out[-1].strip():
            out.append("")
        out.extend(["[other]", sock_line, pw_line])

    tmp = config_ini.with_suffix(config_ini.suffix + ".fai.tmp")
    tmp.write_bytes((newline.join(out) + newline).encode("utf-8"))
    tmp.replace(config_ini)
    return {"config_ini": str(config_ini), "backup": str(backup_path) if backup_path else None}


def _quote_cli_arg(value: str, sys_name: str) -> str:
    if sys_name == "Windows":
        escaped = value.replace('"', '\\"')
        return f'"{escaped}"'
    return shlex.quote(value)


def build_mcp_snippet(
    *,
    python_exe: Path | None = None,
    config_path: Path = SERVER_DIR / "config.toml",
    system: str | None = None,
) -> dict[str, Any]:
    """生成跨平台即贴即用的 MCP 客户端配置与 Claude Code 一行命令。

    注意：绝不对 python_exe 调用 .resolve()，以免 macOS/Linux 上把 .venv/bin/python 软链解回系统基础解释器导致缺依赖。
    """
    sys_name = system or platform.system()
    py = Path(os.path.abspath(str(python_exe or sys.executable)))
    fai_mcp = py.with_name("fai-mcp.exe" if sys_name == "Windows" else "fai-mcp")
    cfg = Path(os.path.abspath(str(config_path)))
    entry: dict[str, Any] = {
        "command": str(py),
        "args": ["-m", "server.interface.mcp_server"],
        "env": {"FAI_CONFIG": str(cfg)},
    }
    env_arg = _quote_cli_arg(f"FAI_CONFIG={cfg}", sys_name)
    if fai_mcp.exists():
        claude_cmd = f"claude mcp add factorio --env {env_arg} -- {_quote_cli_arg(str(fai_mcp), sys_name)}"
    else:
        claude_cmd = f"claude mcp add factorio --env {env_arg} -- {_quote_cli_arg(str(py), sys_name)} -m server.interface.mcp_server"
    return {
        "mcp_json": {"mcpServers": {"factorio": entry}},
        "server_entry": entry,
        "claude_code_cmd": claude_cmd,
    }


def write_mcp_config(target_file: Path, server_entry: dict[str, Any], server_name: str = "factorio") -> Path:
    """合并写入 Claude Desktop / Cursor 等 JSON MCP 配置文件（不覆盖其他已有 MCP 服务）。"""
    target_file.parent.mkdir(parents=True, exist_ok=True)
    doc: dict[str, Any] = {}
    if target_file.exists():
        try:
            parsed = json.loads(target_file.read_text(encoding="utf-8-sig"))
            if isinstance(parsed, dict):
                doc = parsed
        except Exception:  # noqa: BLE001
            doc = {}
    servers = doc.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    servers[server_name] = server_entry
    doc["mcpServers"] = servers
    tmp = target_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target_file)
    return target_file


def default_mcp_config_path(
    client: str,
    *,
    system: str | None = None,
    home: Path | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    sys_name = system or platform.system()
    h = home or Path.home()
    env_map = os.environ if env is None else env
    if client == "cursor":
        return h / ".cursor" / "mcp.json"
    if client == "claude-desktop":
        if sys_name == "Windows":
            return Path(env_map.get("APPDATA", str(h / "AppData" / "Roaming"))) / "Claude" / "claude_desktop_config.json"
        if sys_name == "Darwin":
            return h / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        return h / ".config" / "Claude" / "claude_desktop_config.json"
    raise ValueError(f"不支持自动写入的客户端：{client}（支持 claude-desktop / cursor）")


def pack_mod_zip(out_dir: Path = REPO_ROOT / "dist", mod_src: Path = MOD_SRC) -> dict[str, Any]:
    """按 Factorio 官方 Mod 规范打包 `factorio_ai_bridge_<version>.zip`（含顶层版本目录，排除系统垃圾文件）。"""
    info = read_mod_info(mod_src)
    name = str(info["name"])
    version = str(info["version"])
    root_folder = f"{name}_{version}"
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"{root_folder}.zip"

    files_added: list[str] = []
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(mod_src.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(mod_src)
            if any(part in {"__pycache__", ".git"} for part in rel.parts):
                continue
            if f.name in {".DS_Store", "Thumbs.db"} or f.suffix in {".pyc", ".tmp", ".bak"}:
                continue
            arcname = f"{root_folder}/{rel.as_posix()}"
            zf.write(f, arcname)
            files_added.append(arcname)

    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    return {
        "zip_path": str(zip_path),
        "version": version,
        "files": len(files_added),
        "entries": files_added,
        "bytes": zip_path.stat().st_size,
        "sha256": digest,
    }


def run_doctor(
    *,
    config_path: Path | None = None,
    mods_dir: Path | None = None,
    host_override: str | None = None,
    port_override: int | None = None,
) -> dict[str, Any]:
    """一键诊断：Python 依赖 / Mod 源码与安装状态 / 配置文件与密码 / 实机 RCON 连通性与 Mod 版本。"""
    checks: list[dict[str, Any]] = []

    def add(name: str, status: str, detail: str, fix: str = "") -> None:
        checks.append({"name": name, "status": status, "detail": detail, **({"fix": fix} if fix else {})})

    # 1. Python 依赖
    missing_pkgs = []
    for pkg in ("pydantic", "mcp", "numpy", "scipy"):
        try:
            __import__(pkg)
        except ImportError:
            missing_pkgs.append(pkg)
    if missing_pkgs:
        add("python_deps", "FAIL", f"缺少依赖：{', '.join(missing_pkgs)}", "pip install -e .")
    else:
        add("python_deps", "OK", f"Python {sys.version.split()[0]} 核心依赖齐全")

    # 2. Mod 源码与安装状态
    src_info = read_mod_info(MOD_SRC)
    src_ver = str(src_info.get("version", "?"))
    add("mod_source", "OK", f"{MOD_NAME} v{src_ver} (Factorio {src_info.get('factorio_version', '?')})")

    det = detect_factorio_paths(mods_dir=mods_dir)
    if det.mods_dir is None or not det.mods_dir.exists():
        add("mod_installed", "WARN", f"未检测到已存在的 mods 目录（推测：{det.mods_dir}）", "fai setup --mods-dir <你的Factorio mods目录>")
    else:
        installed_dir = det.mods_dir / MOD_NAME
        installed_zips = sorted(det.mods_dir.glob(f"{MOD_NAME}_*.zip"))
        if (installed_dir / "info.json").exists():
            ins_ver = json.loads((installed_dir / "info.json").read_text(encoding="utf-8")).get("version", "?")
            if ins_ver == src_ver:
                add("mod_installed", "OK", f"已安装 v{ins_ver} → {installed_dir}")
            else:
                add("mod_installed", "WARN", f"已安装版本 v{ins_ver} != 源码 v{src_ver}", "fai setup")
            if installed_zips:
                znames = ", ".join(z.name for z in installed_zips)
                add(
                    "mod_conflict",
                    "WARN",
                    f"mods 目录同时存在解压目录与压缩包（{znames}），Factorio 可能加载旧版",
                    f"删除 {det.mods_dir} 中的旧 {MOD_NAME}_*.zip 压缩包",
                )
        elif installed_zips:
            zp = installed_zips[-1]
            zip_ver = zp.stem[len(MOD_NAME) + 1:] if zp.stem.startswith(f"{MOD_NAME}_") else "?"
            try:
                with zipfile.ZipFile(zp) as zf:
                    info_member = next((n for n in zf.namelist() if n.endswith("/info.json") or n == "info.json"), None)
                    if info_member:
                        zip_ver = str(json.loads(zf.read(info_member).decode("utf-8")).get("version", zip_ver))
            except Exception:  # noqa: BLE001
                pass
            if zip_ver == src_ver:
                add("mod_installed", "OK", f"已安装压缩包 v{zip_ver}：{zp.name}")
            else:
                add("mod_installed", "WARN", f"已安装压缩包版本 v{zip_ver} != 源码 v{src_ver}（{zp.name}）", "fai setup")
        else:
            add("mod_installed", "FAIL", f"{det.mods_dir} 中未找到 {MOD_NAME}", "fai setup")

        ml_path = det.mods_dir / "mod-list.json"
        if ml_path.exists():
            try:
                ml = json.loads(ml_path.read_text(encoding="utf-8-sig"))
                entry = next((m for m in ml.get("mods", []) if m.get("name") == MOD_NAME), None)
                if entry and entry.get("enabled"):
                    add("mod_enabled", "OK", f"mod-list.json 已启用 {MOD_NAME}")
                else:
                    add("mod_enabled", "FAIL", f"mod-list.json 中未启用 {MOD_NAME}", "fai setup")
            except Exception as ex:  # noqa: BLE001
                add("mod_enabled", "WARN", f"mod-list.json 解析失败：{ex}", "fai setup")
        else:
            add("mod_enabled", "WARN", "尚无 mod-list.json（首次运行游戏或 fai setup 会创建）", "fai setup")

    # 3. 配置文件与密码
    explicit_cfg = config_path is not None or bool(os.environ.get("FAI_CONFIG"))
    cfg_path = config_path or (Path(os.environ["FAI_CONFIG"]) if os.environ.get("FAI_CONFIG") else SERVER_DIR / "config.toml")
    if explicit_cfg and not cfg_path.exists():
        # 显式指定的配置文件不存在时，绝不回退读取默认 server/config.toml 或 server/rcon.pw（避免假绿）
        settings = Settings()
        add("config_toml", "FAIL", f"指定的配置文件不存在：{cfg_path}", f"fai setup --config {cfg_path}")
    else:
        settings = load_settings(cfg_path)
        if cfg_path.exists():
            add("config_toml", "OK", f"{cfg_path} (mode={settings.build_mode.value}, transport={settings.rcon.transport.value})")
        else:
            add("config_toml", "WARN", f"未找到 {cfg_path}（当前走默认配置）", "fai setup")
    if host_override:
        settings.rcon.host = host_override
    if port_override:
        settings.rcon.port = port_override

    pw = settings.rcon.password.get_secret_value()
    if pw:
        add("rcon_password", "OK", f"已加载 RCON 密码（长度 {len(pw)}）")
    else:
        add("rcon_password", "FAIL", "RCON 密码为空", "fai setup")

    # 4. TCP 端口与实时 ping
    host, port = settings.rcon.host, settings.rcon.port
    tcp_ok = False
    try:
        with socket.create_connection((host, port), timeout=1.5):
            tcp_ok = True
    except OSError as ex:
        add(
            "rcon_tcp",
            "FAIL",
            f"无法连接 {host}:{port}（{ex.__class__.__name__}）：游戏未开启 RCON 或未主持存档",
            "在游戏里打开“多人游戏 → 主持已保存的游戏”（或运行 scripts/start_factorio_rcon），若尚未配置客户端 RCON 请跑 fai setup --enable-client-rcon",
        )

    if tcp_ok and pw:
        from server.core.rcon_client import FactorioBridge

        bridge = FactorioBridge(settings.rcon)
        try:
            ping = bridge.call("ping", {}) or {}
            sa = "Space Age" if ping.get("space_age") else "Vanilla"
            live_mod_ver = str(ping.get("mod") or "?")
            add(
                "rcon_ping",
                "OK",
                f"已连上 Factorio {ping.get('base', '?')} ({sa}) | Mod v{live_mod_ver} | tick={ping.get('tick')} | 在线玩家={ping.get('players')}",
            )
            if live_mod_ver not in ("?", src_ver):
                add(
                    "mod_runtime_version",
                    "WARN",
                    f"游戏运行中的 Mod v{live_mod_ver} != 源码 v{src_ver}",
                    "运行 fai setup 并重启游戏使新版 Mod 生效",
                )
            try:
                surfs = bridge.call("list_surfaces", {}) or {}
                snames = [s.get("name") for s in lua_list(surfs.get("surfaces")) if isinstance(s, dict) and s.get("name")]
                if snames:
                    add("surfaces", "OK", f"可用表面：{', '.join(str(x) for x in snames)}")
            except Exception:  # noqa: BLE001
                pass
        except Exception as ex:  # noqa: BLE001
            add("rcon_ping", "FAIL", f"RCON 已连通但调用 ping 失败：{ex}", "确认游戏中已启用 factorio_ai_bridge 且密码一致")
        finally:
            bridge.close()

    ok = all(c["status"] != "FAIL" for c in checks)
    return {"ok": ok, "checks": checks, "mods_dir": str(det.mods_dir) if det.mods_dir else None}


def _cmd_setup(args: argparse.Namespace) -> int:
    det = detect_factorio_paths(
        factorio_dir=Path(args.factorio_dir) if args.factorio_dir else None,
        mods_dir=Path(args.mods_dir) if args.mods_dir else None,
    )
    print(f"=== Factorio AI Commander 一键配置（{det.system}）===")
    print(f"检测到 mods 目录：{det.mods_dir}")
    for note in det.notes:
        print(f"  提示：{note}")

    mods_dir = det.mods_dir
    if not args.yes and sys.stdin.isatty():
        entered = input(f"确认安装 Mod 到此目录？回车接受 [{mods_dir}]，或输入新路径: ").strip().strip('"').strip("'")
        if entered:
            mods_dir = Path(entered).expanduser()
            det = detect_factorio_paths(
                factorio_dir=Path(args.factorio_dir) if args.factorio_dir else None,
                mods_dir=mods_dir,
            )

    assert mods_dir is not None
    inst = install_mod(mods_dir, copy=args.copy, enable=True)
    print(f"[OK] Mod v{inst['version']} 已安装（{inst['method']}）→ {inst['target']}")
    print(f"[OK] 已自动在 {inst['mod_list']} 启用 {MOD_NAME}")
    if inst["conflicting_zips"]:
        print(f"[WARN] mods 目录里还有旧压缩包 {inst['conflicting_zips']}，建议删除以免冲突")

    cfg_path = Path(args.config) if args.config else SERVER_DIR / "config.toml"
    cfg = ensure_rcon_and_config(
        config_path=cfg_path,
        host=args.host,
        port=args.port,
        build_mode=args.mode,
        transport=args.transport,
        overwrite_config=args.force_config,
    )
    print(f"[OK] RCON 密码：{'新生成' if cfg['pw_created'] else '复用已有'} → {cfg['pw_path']}")
    print(f"[OK] 指挥官配置：{'已写入' if cfg['config_written'] else '保留已有'} → {cfg['config_path']}")

    do_ini = args.enable_client_rcon
    if not do_ini and not args.yes and sys.stdin.isatty() and det.config_ini is not None:
        ans = input(f"是否同时在客户端 {det.config_ini} 开启本地 RCON（开启后游戏内直接“主持存档”即可联机）？[Y/n]: ").strip().lower()
        do_ini = ans in ("", "y", "yes")
    if do_ini and det.config_ini is not None:
        ini_res = enable_client_rcon_in_ini(det.config_ini, cfg["host"], cfg["port"], cfg["password"])
        print(f"[OK] 已写入客户端 RCON：{ini_res['config_ini']}" + (f"（备份：{ini_res['backup']}）" if ini_res["backup"] else ""))

    mcp = build_mcp_snippet(config_path=Path(cfg["config_path"]))
    if args.write_mcp:
        target = default_mcp_config_path(args.write_mcp)
        write_mcp_config(target, mcp["server_entry"])
        print(f"[OK] 已将 MCP 服务 `factorio` 写入 {target}")

    print("\n--- MCP 接入（直接复制即可，密码已自动从 rcon.pw 读取）---")
    print("Claude Code 一行接入：")
    print(f"  {mcp['claude_code_cmd']}")
    print("Claude Desktop / Cursor JSON 配置：")
    print(json.dumps(mcp["mcp_json"], ensure_ascii=False, indent=2))
    print("\n下一步：打开 Factorio → 多人游戏 → 主持已保存的游戏（或运行 scripts/start_factorio_rcon），然后跑 `fai doctor` 确认全绿！")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    rep = run_doctor(
        config_path=Path(args.config) if args.config else None,
        mods_dir=Path(args.mods_dir) if args.mods_dir else None,
        host_override=args.host,
        port_override=args.port,
    )
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print("=== Factorio AI Commander 自检诊断 ===")
        for c in rep["checks"]:
            print(f"[{c['status']:4s}] {c['name']}: {c['detail']}")
            if c.get("fix"):
                print(f"       修复建议：{c['fix']}")
        print("\n总结：" + ("全部就绪，可以开始指挥！" if rep["ok"] else "存在未就绪项，请按上面的修复建议处理。"))
    return 0 if rep["ok"] else 1


def _cmd_pack_mod(args: argparse.Namespace) -> int:
    res = pack_mod_zip(out_dir=Path(args.out))
    print(f"[OK] 已打包官方格式 Mod：{res['zip_path']}")
    print(f"     版本={res['version']} | 文件数={res['files']} | 大小={res['bytes']} B | SHA-256={res['sha256'][:16]}…")
    print("     用法：直接拖入 Factorio 的 mods 目录，或发给联机好友，或上传至 mods.factorio.com。")
    return 0


def build_core_parser(extra_subparsers: Any = None) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="fai", description="Factorio AI Commander 一键安装、自检、Mod 打包与常驻自然语言 Agent")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("setup", help="一键安装并启用 Mod、生成 RCON 与配置文件、输出/写入 MCP 配置")
    sp.add_argument("--yes", "-y", action="store_true", help="非交互模式，全部使用检测默认值")
    sp.add_argument("--factorio-dir", help="手动指定 Factorio 游戏安装目录")
    sp.add_argument("--mods-dir", help="手动指定 Factorio mods 目录")
    sp.add_argument("--copy", action="store_true", help="复制 Mod 文件而非软链/目录联接")
    sp.add_argument("--config", help="配置文件输出路径（默认 server/config.toml）")
    sp.add_argument("--force-config", action="store_true", help="覆盖已有的 server/config.toml")
    sp.add_argument("--host", default="127.0.0.1", help="RCON 主机（默认 127.0.0.1）")
    sp.add_argument("--port", type=int, default=27015, help="RCON 端口（默认 27015）")
    sp.add_argument("--mode", default=BuildMode.GHOST.value, choices=[m.value for m in BuildMode], help="默认建造模式")
    sp.add_argument("--transport", default=Transport.FAI_COMMAND.value, choices=[t.value for t in Transport], help="默认 RCON 通道（默认 fai-command 不禁用成就）")
    sp.add_argument("--enable-client-rcon", action="store_true", help="自动在客户端 config.ini 开启本地 RCON（自动备份）")
    sp.add_argument("--write-mcp", choices=["claude-desktop", "cursor"], help="自动合并写入指定 MCP 客户端配置文件")
    sp.set_defaults(func=_cmd_setup)

    dp = sub.add_parser("doctor", help="一键自检 Mod 安装、配置、密码与实机 RCON 连通性")
    dp.add_argument("--config", help="指定 config.toml 路径")
    dp.add_argument("--mods-dir", help="手动指定 mods 目录")
    dp.add_argument("--host", help="覆盖 RCON 主机")
    dp.add_argument("--port", type=int, help="覆盖 RCON 端口")
    dp.add_argument("--json", action="store_true", help="以 JSON 格式输出诊断结果")
    dp.set_defaults(func=_cmd_doctor)

    pp = sub.add_parser("pack-mod", help="打包符合官方 Mod 门户规范的 factorio_ai_bridge_<version>.zip")
    pp.add_argument("--out", default=str(REPO_ROOT / "dist"), help="输出目录（默认 dist/）")
    pp.set_defaults(func=_cmd_pack_mod)

    if extra_subparsers is not None:
        extra_subparsers(sub)

    return ap


def build_parser() -> argparse.ArgumentParser:
    return build_core_parser()


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    return int(args.func(args))


def setup_main(argv: list[str] | None = None) -> int:
    """`fai-setup` 快捷入口：等价于 `fai setup ...`。"""
    return main(["setup", *(sys.argv[1:] if argv is None else argv)])


if __name__ == "__main__":
    raise SystemExit(main())
