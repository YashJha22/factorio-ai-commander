"""对 Mod 的 Lua 代码做 Factorio 2.x API 静态复核。

用法：
    python tools/check_lua_api.py <runtime-api.json> [mod 目录]

runtime-api.json 在游戏安装目录的 doc-html/ 下（例如 D:\\game\\factorio\\doc-html\\runtime-api.json）。

检查内容：
1. 禁用写法：global 表、game.json_to_table / game.table_to_json、game.*_prototypes、
   math.random、game.player（RCON 下为 nil）、硬编码的方向数字。
2. 成员名：代码里出现的每个 `.名字` / `:名字`，必须能在 API（类成员、概念字段、事件字段、
   defines、全局对象）或本 Mod 自己定义的字段里找到，否则列为可疑。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


def strip_lua(src: str) -> str:
    """去掉注释与字符串字面量（保留换行以便报告行号）。"""
    out: list[str] = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if src.startswith("--", i):
            m = re.match(r"--\[(=*)\[", src[i:])
            if m:
                close = "]" + m.group(1) + "]"
                j = src.find(close, i + len(m.group(0)))
                j = n if j < 0 else j + len(close)
                out.append("\n" * src.count("\n", i, j))
                i = j
            else:
                j = src.find("\n", i)
                i = n if j < 0 else j
            continue
        m = re.match(r"\[(=*)\[", src[i:])
        if m:
            close = "]" + m.group(1) + "]"
            j = src.find(close, i + len(m.group(0)))
            j = n if j < 0 else j + len(close)
            out.append('""' + "\n" * src.count("\n", i, j))
            i = j
            continue
        if c in "\"'":
            j = i + 1
            while j < n and src[j] != c:
                if src[j] == "\\":
                    j += 1
                j += 1
            out.append('""')
            i = j + 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


FORBIDDEN = [
    (re.compile(r"(?<![\w.])global\b"), "使用了 1.1 的 global（2.x 用 storage）"),
    (re.compile(r"\bgame\.(json_to_table|table_to_json|encode_string|decode_string)\b"), "旧版 game.* JSON/编码接口（2.x 在 helpers）"),
    (re.compile(r"\bgame\.\w+_prototypes\b"), "旧版 game.*_prototypes（2.x 用 prototypes.*）"),
    (re.compile(r"\bmath\.random\b"), "math.random（联机需用 game.create_random_generator）"),
    (re.compile(r"\bgame\.player\b"), "game.player（RCON / 服务器下为 nil）"),
    (re.compile(r"\bdirection\s*=\s*\d"), "硬编码方向数字（用 defines.direction.*）"),
    (re.compile(r"\bdefines\.direction\.\w+\s*[+\-*/]\s*\d"), "方向枚举做算术（2.x 是 16 方向）"),
]


def api_names(api: dict) -> set[str]:
    names: set[str] = set()
    for c in api["classes"]:
        names.add(c["name"])
        for m in c.get("methods", []) + c.get("attributes", []) + c.get("operators", []):
            names.add(m["name"])
            for p in m.get("parameters", []) or []:
                names.add(p["name"])
            for g in m.get("variant_parameter_groups", []) or []:
                for p in g.get("parameters", []):
                    names.add(p["name"])

    def walk_type(t: object) -> None:
        if isinstance(t, dict):
            for p in t.get("parameters", []) or []:
                names.add(p["name"])
                walk_type(p.get("type"))
            for g in t.get("variant_parameter_groups", []) or []:
                for p in g.get("parameters", []):
                    names.add(p["name"])
                    walk_type(p.get("type"))
            for k in ("options", "value", "key"):
                v = t.get(k)
                if isinstance(v, list):
                    for o in v:
                        walk_type(o)
                elif v is not None:
                    walk_type(v)

    for c in api["concepts"]:
        names.add(c["name"])
        walk_type(c.get("type"))
    for e in api["events"]:
        names.add(e["name"])
        for p in e.get("data", []):
            names.add(p["name"])

    def walk_defines(ds: list[dict]) -> None:
        for d in ds:
            names.add(d["name"])
            for v in d.get("values", []) or []:
                names.add(v["name"])
            walk_defines(d.get("subkeys", []) or [])

    walk_defines(api["defines"])
    for g in api["global_objects"] + api.get("global_functions", []):
        names.add(g["name"])
    return names


LUA_STD = {
    "insert", "remove", "sort", "concat", "unpack", "pack",  # table
    "floor", "ceil", "sqrt", "abs", "min", "max", "pi", "atan2", "atan", "huge", "fmod", "log", "exp", "sin", "cos",  # math
    "sub", "gsub", "match", "gmatch", "find", "format", "lower", "upper", "len", "rep", "byte", "char",  # string
}


def own_fields(sources: list[str]) -> set[str]:
    """本 Mod 自己定义的字段：表构造键、x.y = 赋值、function x.y()。"""
    fields: set[str] = set()
    for s in sources:
        fields.update(re.findall(r"[{,]\s*\[?\"?(\w+)\"?\]?\s*=(?!=)", s))
        fields.update(re.findall(r"\.(\w+)\s*=(?!=)", s))
        fields.update(re.findall(r"function\s+\w+[.:](\w+)", s))
        fields.update(re.findall(r"^\s*(\w+)\s*=(?!=)", s, re.M))
        # 外部请求参数、任务表、标签等本 Mod 自己约定的字段
        fields.update(re.findall(r"\b(?:args|req|spec|t|p|params|opts|task|a|mt|qt)\.(\w+)", s))
        fields.update(re.findall(r"::(\w+)::", s))
        fields.update(re.findall(r"storage\.\w+\.(\w+)", s))
    return fields


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print((__doc__ or "").strip())
        return 0
    if len(sys.argv) < 2:
        print((__doc__ or "").strip())
        return 2
    api_path = Path(sys.argv[1])
    mod_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).resolve().parents[1] / "mod" / "factorio_ai_bridge"
    api = json.loads(api_path.read_text(encoding="utf-8"))
    known = api_names(api) | LUA_STD
    files = sorted(mod_dir.rglob("*.lua"))
    stripped = {f: strip_lua(f.read_text(encoding="utf-8")) for f in files}
    own = own_fields(list(stripped.values()))

    problems = 0
    for f, src in stripped.items():
        rel = f.relative_to(mod_dir)
        lines = src.split("\n")
        for ln, line in enumerate(lines, 1):
            for rx, why in FORBIDDEN:
                if rx.search(line):
                    print(f"[禁用] {rel}:{ln}: {why}: {line.strip()}")
                    problems += 1
    # settings.lua / data*.lua 属于设置/原型阶段（如 data:extend），不在 runtime-api.json 控制阶段文档里
    proto_stage = {
        "settings.lua", "settings-updates.lua", "settings-final-fixes.lua",
        "data.lua", "data-updates.lua", "data-final-fixes.lua",
    }
    suspicious: dict[str, list[str]] = {}
    for f, src in stripped.items():
        rel = f.relative_to(mod_dir)
        if f.name in proto_stage:
            continue
        for ln, line in enumerate(src.split("\n"), 1):
            for m in re.finditer(r"(?<![.\w])(?:[\w\]\)]+)[.:](\w+)", line):
                name = m.group(1)
                if name.isdigit():
                    continue
                if name not in known and name not in own:
                    suspicious.setdefault(name, []).append(f"{rel}:{ln}")
            for m in re.finditer(r"[.:](\w+)", line):
                name = m.group(1)
                if name.isdigit() or name in known or name in own:
                    continue
                suspicious.setdefault(name, []).append(f"{rel}:{ln}")
    for name, where in sorted(suspicious.items()):
        print(f"[可疑成员] {name}: {', '.join(sorted(set(where))[:6])}")
        problems += 1
    print(f"检查 {len(files)} 个 Lua 文件（API {api['application_version']}），问题 {problems} 个")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
