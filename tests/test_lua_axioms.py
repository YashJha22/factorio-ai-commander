"""MIT 公理设计 Lua Mod 严格下三角与运行时零回边守卫测试（Track 3）。

内置完整 Lua 5.2 词法分析器与递归下降语法解析器（依据 Lua 5.2 Reference Manual §9），
对 `mod/factorio_ai_bridge/` 全部 11 个 `.lua` 文件做真 AST 级别静态审计，覆盖
《axiomatic_design_audit.md》第 3.3 节与第 6 节步骤 3 识别的全部红线：

1. `test_lua_require_strict_lower_triangular_dag`：
   - 基于真实 AST 提取全部 `require(...)` / `require "..."`；
   - 强制归入严格 7 层拓扑（L0 util → L1 event_queue → L2 builder → L3 scanner
     → L4 agent_controller → L5 ops[defense/terrain/platform/train] → L6 control）；
   - 严禁上向 `require`、同层 `require` 与任何环。
2. `test_lua_storage_single_writer_and_lower_triangular_rw_matrix`：
   - 基于真实 AST 分析全 Mod 所有 `storage.<key>` / `storage["<key>"]` 读写，严禁动态
     `storage[var]` / `rawset(storage, ...)` / `rawget(storage, ...)` / `local s = storage` 逃逸；
   - 追踪多跳局部别名（`local x = storage.k; local y = x`）、返回函数别名、`for k, v in pairs(storage.k)`
     循环变量修改、多行赋值、单行无分号多语句及 `table.insert/remove/sort` 原地变异；
   - 强制每个 `storage.<key>` 有且仅有 1 个唯一写入者（单写权不变式），且所有读取满足 `reader_layer >= owner_layer`；
   - 代理单写守卫：强制 `agent_controller.lua` 不得直接写入从 `B.get_job` / `B.blocked_jobs_for_agent` 获取的表字段。
3. `test_lua_zero_reverse_module_injection`：
   - 基于真实 AST 扫描所有跨模块调用（`M.f(...)`、`M:f(...)`、`M.f { ... }`、`pcall(M.f, ...)`、`xpcall(...)`），
     追踪局部别名与任意深度嵌套表字面量，严禁传入另一模块表或未调用的模块函数句柄（回调反向注入），
     同时合法放行纯数据返回值（如 `A.entity_unit_set()`、`A.id_of_entity(e.entity)`）；
   - 断言 `builder.lua` / `terrain.lua` / `defense.lua` 零 `agents_api` 残留且 `builder.lua` 零 `teleport`。
4. `test_lua_combined_runtime_matrix_strictly_lower_triangular`：
   - 将 (a) 静态 `require` 边、(b) 跨模块 `storage.<key>` 读写边与 (c) 跨模块参数注入边求真实并集，
     断言合并运行时依赖矩阵 `[A_lua]` 严格下三角且 0 环。
5. `test_lua_all_files_syntax_api_and_c1_c2_constraints`：
   - 用完整 Lua 5.2 语法解析器解析全 Mod 11 个 `.lua` 文件（捕获缺 `then`/`do`、`else` 后 `elseif`、非法表达式等真语法错）；
   - 精确统计 Lua 5.2 顶层局部变量个数（含多变量 `local a, b = ...`）满足 `< 180`（硬上限 200）；
   - 运行 `tools/check_lua_api.py` 的 `FORBIDDEN` 全集检查、零 Python 语法混入检查、C1 安全边距与 C2 联机确定性守卫
     （含零跨 tick 可变模块局部状态校验）。
6. `test_lua_cross_module_exports_and_control_wiring`：
   - 基于 AST 核对每个文件的全部 `<mod>.<sym>` 跨模块访问均对应目标模块真实导出符号；
   - 断言 `control.lua` 全部 71 个 RPC 命令名、`remote.add_interface`、斜杠命令、同 tick `step_aside` 重试循环、
     `job_resume` 存在性前置校验与事件接线完整保留。
7. `test_lua_check_api_own_fields_recognizes_new_exports`：
   - 校验 `tools/check_lua_api.py` 的 `own_fields` 完整覆盖重构新增符号。
8. `test_axiom_detectors_catch_synthetic_violations`：
   - 反向元测试：验证 Lua 5.2 解析器、storage 读写分析器、模块注入检测器、代理单写守卫与合并矩阵确实能捕获各类真实退化与绕过手法。
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from tools.check_lua_api import FORBIDDEN, own_fields, strip_lua

REPO_ROOT = Path(__file__).resolve().parent.parent
LUA_ROOT = REPO_ROOT / "mod" / "factorio_ai_bridge"

# ---------------------------------------------------------------------------
# 严格 7 层 Lua Mod 分层拓扑与 storage.<key> 单写权归属表
# ---------------------------------------------------------------------------

LUA_LAYER_ORDER: dict[str, int] = {
    "modules.util": 0,
    "modules.event_queue": 1,
    "modules.builder": 2,
    "modules.scanner": 3,
    "modules.agent_controller": 4,
    "modules.defense": 5,
    "modules.terrain": 5,
    "modules.platform": 5,
    "modules.train": 5,
    "control": 6,
}

PROTO_STAGE_FILES: set[str] = {"settings"}

STORAGE_OWNER: dict[str, str] = {
    # L0 util: 全局运行配置唯一写权
    "config": "modules.util",
    # L1 event_queue: 环形事件队列
    "event_queue": "modules.event_queue",
    # L2 builder: AI 实体登记账本与建造任务队列
    "ai_built": "modules.builder",
    "ai_built_pos": "modules.builder",
    "ai_upgrade": "modules.builder",
    "jobs": "modules.builder",
    "job_order": "modules.builder",
    "next_job_id": "modules.builder",
    # L3 scanner: 电网采样缓存
    "power_samples": "modules.scanner",
    # L4 agent_controller: 虚拟工程师花名册、寻路请求、任务认领锁与主角色镜像
    "agents": "modules.agent_controller",
    "path_requests": "modules.agent_controller",
    "agent_claims": "modules.agent_controller",
    "ai_character": "modules.agent_controller",
    # L6 control: RPC 分片/幂等缓存与欢迎提示记录
    "rpc": "control",
    "welcomed": "control",
}

EXPECTED_RPC_HANDLERS: set[str] = {
    "agent_assign",
    "agent_claim",
    "agent_claims",
    "agent_release",
    "agent_remove",
    "agent_status",
    "ai_owned",
    "ai_sites",
    "audit_existing_factory",
    "belt_saturation",
    "build",
    "chat_reply",
    "check_placement",
    "control_agent",
    "deconstruct_ai",
    "demolisher_territories",
    "enemy_bases",
    "events_summary",
    "export_prototypes",
    "find_supply_points",
    "generate_chunks",
    "get_config",
    "get_state",
    "ghost_status",
    "inspect_entities",
    "job_cancel",
    "job_resume",
    "job_status",
    "kickstart_fuel",
    "landing_pads",
    "landing_request",
    "lightning_coverage",
    "list_surfaces",
    "machine_flow",
    "module_targets",
    "peek_events",
    "ping",
    "platform_create",
    "platform_ghosts",
    "platform_network",
    "platform_requests",
    "platform_schedule",
    "platform_status",
    "poll_events",
    "pole_networks",
    "power",
    "power_budget",
    "power_flow",
    "production",
    "quota_add",
    "quota_status",
    "rail_network_summary",
    "read_map_tags",
    "rearm_turrets",
    "repair_defense",
    "research_status",
    "resource_entities",
    "resource_grid",
    "scan_area",
    "scan_fluid_shores",
    "scan_resources",
    "scan_water",
    "set_config",
    "set_research",
    "setup_train",
    "spawn_ai_engineer",
    "surfaces_info",
    "terraform",
    "terrain_detail",
    "thermal_status",
    "trains_status",
    "turret_status",
}


# ---------------------------------------------------------------------------
# 完整 Lua 5.2 词法分析器与递归下降语法解析器（Reference Manual §9）
# ---------------------------------------------------------------------------

LUA_KEYWORDS: frozenset[str] = frozenset({
    "and", "break", "do", "else", "elseif", "end", "false", "for",
    "function", "goto", "if", "in", "local", "nil", "not", "or",
    "repeat", "return", "then", "true", "until", "while",
})

LUA_BINOP_PREC: dict[str, tuple[int, int]] = {
    "or": (1, 1),
    "and": (2, 2),
    "<": (3, 3), ">": (3, 3), "<=": (3, 3), ">=": (3, 3), "~=": (3, 3), "==": (3, 3),
    "..": (5, 4),  # right-associative
    "+": (6, 6), "-": (6, 6),
    "*": (7, 7), "/": (7, 7), "%": (7, 7),
    "^": (10, 9),  # right-associative, tighter than unary (8)
}

LUA_UNARY_PREC = 8


class LuaSyntaxError(SyntaxError):
    """Lua 5.2 词法或语法错误。"""


@dataclass(frozen=True)
class Tok:
    kind: str  # KW, ID, NUM, STR, OP, EOF
    val: str
    line: int
    col: int


def _match_long_bracket(src: str, pos: int) -> tuple[int, int] | None:
    """若 src[pos:] 为 `[=...[`，返回 (等号数, 内容起始下标)。"""
    n = len(src)
    if pos >= n or src[pos] != "[":
        return None
    j = pos + 1
    while j < n and src[j] == "=":
        j += 1
    if j < n and src[j] == "[":
        return (j - pos - 1, j + 1)
    return None


def _tokenize_lua52(src: str, filename: str = "<lua>") -> list[Tok]:
    tokens: list[Tok] = []
    n = len(src)
    i = 0
    line = 1
    line_start = 0

    def col_at(pos: int) -> int:
        return pos - line_start + 1

    def advance_newlines(start: int, end: int) -> None:
        nonlocal line, line_start
        p = src.find("\n", start, end)
        while p != -1:
            line += 1
            line_start = p + 1
            p = src.find("\n", p + 1, end)

    # 跳过可选的 UTF-8 BOM 与首行 #! shebang
    if src.startswith("\ufeff"):
        i = 1
    if src.startswith("#", i):
        nl = src.find("\n", i)
        i = n if nl < 0 else nl

    while i < n:
        ch = src[i]
        # 空白字符
        if ch in " \t\r\f\v":
            i += 1
            continue
        if ch == "\n":
            line += 1
            i += 1
            line_start = i
            continue

        # 注释
        if ch == "-" and i + 1 < n and src[i + 1] == "-":
            lb = _match_long_bracket(src, i + 2)
            if lb is not None:
                eqs, content_start = lb
                close = "]" + ("=" * eqs) + "]"
                end = src.find(close, content_start)
                if end < 0:
                    raise LuaSyntaxError(f"{filename}:{line}:{col_at(i)}: 未闭合的长注释")
                advance_newlines(i, end + len(close))
                i = end + len(close)
            else:
                nl = src.find("\n", i + 2)
                i = n if nl < 0 else nl
            continue

        tok_line, tok_col = line, col_at(i)

        # 长字符串 `[=[...]=]`
        if ch == "[":
            lb = _match_long_bracket(src, i)
            if lb is not None:
                eqs, content_start = lb
                close = "]" + ("=" * eqs) + "]"
                end = src.find(close, content_start)
                if end < 0:
                    raise LuaSyntaxError(f"{filename}:{tok_line}:{tok_col}: 未闭合的长字符串")
                body = src[content_start:end]
                if body.startswith("\r\n"):
                    body = body[2:]
                elif body.startswith("\n"):
                    body = body[1:]
                advance_newlines(i, end + len(close))
                tokens.append(Tok("STR", body, tok_line, tok_col))
                i = end + len(close)
                continue

        # 短字符串 `"..."` / `'...'`
        if ch in "\"'":
            quote = ch
            j = i + 1
            buf: list[str] = []
            while j < n and src[j] != quote:
                c = src[j]
                if c == "\n" or c == "\r":
                    raise LuaSyntaxError(f"{filename}:{tok_line}:{tok_col}: 字符串字面量未闭合")
                if c == "\\":
                    j += 1
                    if j >= n:
                        raise LuaSyntaxError(f"{filename}:{tok_line}:{tok_col}: 字符串转义不完整")
                    esc = src[j]
                    if esc == "n":
                        buf.append("\n")
                    elif esc == "r":
                        buf.append("\r")
                    elif esc == "t":
                        buf.append("\t")
                    elif esc == "z":
                        j += 1
                        while j < n and src[j] in " \t\r\n\f\v":
                            if src[j] == "\n":
                                line += 1
                                line_start = j + 1
                            j += 1
                        continue
                    elif esc == "\n":
                        buf.append("\n")
                        line += 1
                        line_start = j + 1
                    elif esc == "\r":
                        buf.append("\n")
                        if j + 1 < n and src[j + 1] == "\n":
                            j += 1
                        line += 1
                        line_start = j + 1
                    else:
                        buf.append(esc)
                    j += 1
                else:
                    buf.append(c)
                    j += 1
            if j >= n or src[j] != quote:
                raise LuaSyntaxError(f"{filename}:{tok_line}:{tok_col}: 字符串字面量未闭合")
            tokens.append(Tok("STR", "".join(buf), tok_line, tok_col))
            i = j + 1
            continue

        # 数字字面量（十进制 / 十六进制 / 科学计数法）
        if ch.isdigit() or (ch == "." and i + 1 < n and src[i + 1].isdigit()):
            m = re.match(
                r"0[xX][0-9a-fA-F]+(?:\.[0-9a-fA-F]*)?(?:[pP][+-]?\d+)?|"
                r"(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?",
                src[i:],
            )
            if not m:
                raise LuaSyntaxError(f"{filename}:{tok_line}:{tok_col}: 非法数字字面量")
            val = m.group(0)
            i += len(val)
            if i < n and (src[i].isalpha() or src[i] == "_"):
                raise LuaSyntaxError(f"{filename}:{tok_line}:{tok_col}: 数字字面量后紧跟非法标识符字符 {src[i]!r}")
            tokens.append(Tok("NUM", val, tok_line, tok_col))
            continue

        # 标识符与关键字
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (src[j].isalnum() or src[j] == "_"):
                j += 1
            word = src[i:j]
            kind = "KW" if word in LUA_KEYWORDS else "ID"
            tokens.append(Tok(kind, word, tok_line, tok_col))
            i = j
            continue

        # 多字符运算符
        three = src[i : i + 3]
        if three == "...":
            tokens.append(Tok("OP", "...", tok_line, tok_col))
            i += 3
            continue
        two = src[i : i + 2]
        if two in ("==", "~=", "<=", ">=", "..", "::"):
            tokens.append(Tok("OP", two, tok_line, tok_col))
            i += 2
            continue

        # 单字符运算符与分隔符
        if ch in "+-*/%^#<>=( ){ }[ ];:,.":
            if ch != " ":
                tokens.append(Tok("OP", ch, tok_line, tok_col))
                i += 1
                continue

        raise LuaSyntaxError(f"{filename}:{tok_line}:{tok_col}: 非法字符 {ch!r}")

    tokens.append(Tok("EOF", "", line, col_at(i)))
    return tokens


# --- AST 节点定义 ---

@dataclass
class Block:
    stmts: list[Any]
    line: int = 1


@dataclass
class Name:
    id: str
    line: int


@dataclass
class Literal:
    kind: str  # nil, bool, num, str, vararg
    val: Any
    line: int


@dataclass
class Field:
    obj: Any
    name: str
    line: int


@dataclass
class Index:
    obj: Any
    key: Any
    line: int


@dataclass
class Call:
    func: Any
    args: list[Any]
    line: int


@dataclass
class MethodCall:
    obj: Any
    method: str
    args: list[Any]
    line: int


@dataclass
class TableEntry:
    key: Any  # None for array entry, Literal("str", k) or Expr for keyed entry
    val: Any
    line: int


@dataclass
class Table:
    entries: list[TableEntry]
    line: int


@dataclass
class BinOp:
    op: str
    left: Any
    right: Any
    line: int


@dataclass
class UnOp:
    op: str
    operand: Any
    line: int


@dataclass
class FuncExpr:
    params: list[str]
    vararg: bool
    body: Block
    line: int


@dataclass
class Assign:
    targets: list[Any]
    values: list[Any]
    line: int


@dataclass
class LocalAssign:
    names: list[str]
    values: list[Any]
    line: int


@dataclass
class LocalFunc:
    name: str
    func: FuncExpr
    line: int


@dataclass
class FuncDef:
    target: Any  # Name or Field chain
    method: str | None
    func: FuncExpr
    line: int


@dataclass
class CallStat:
    call: Call | MethodCall
    line: int


@dataclass
class Return:
    values: list[Any]
    line: int


@dataclass
class If:
    branches: list[tuple[Any, Block]]
    else_block: Block | None
    line: int


@dataclass
class While:
    cond: Any
    body: Block
    line: int


@dataclass
class Repeat:
    body: Block
    cond: Any
    line: int


@dataclass
class ForNum:
    var: str
    start: Any
    stop: Any
    step: Any | None
    body: Block
    line: int


@dataclass
class ForIn:
    vars: list[str]
    iters: list[Any]
    body: Block
    line: int


@dataclass
class DoBlock:
    body: Block
    line: int


@dataclass
class Break:
    line: int


@dataclass
class Goto:
    label: str
    line: int


@dataclass
class Label:
    name: str
    line: int


_BLOCK_FOLLOW = frozenset({"else", "elseif", "end", "until"})


class _Lua52Parser:
    def __init__(self, tokens: list[Tok], filename: str = "<lua>") -> None:
        self.toks = tokens
        self.pos = 0
        self.filename = filename

    def cur(self) -> Tok:
        return self.toks[self.pos]

    def peek(self, offset: int = 1) -> Tok:
        idx = min(self.pos + offset, len(self.toks) - 1)
        return self.toks[idx]

    def err(self, msg: str, tok: Tok | None = None) -> LuaSyntaxError:
        t = tok or self.cur()
        return LuaSyntaxError(f"{self.filename}:{t.line}:{t.col}: {msg}（遇到 {t.kind}:{t.val!r}）")

    def match(self, kind: str, val: str | None = None) -> Tok | None:
        t = self.cur()
        if t.kind == kind and (val is None or t.val == val):
            self.pos += 1
            return t
        return None

    def expect(self, kind: str, val: str | None = None) -> Tok:
        t = self.match(kind, val)
        if t is None:
            want = repr(val) if val is not None else kind
            raise self.err(f"期望 {want}")
        return t

    def parse_chunk(self) -> Block:
        blk = self.parse_block()
        if self.cur().kind != "EOF":
            raise self.err("文件末尾存在多余符号")
        return blk

    def parse_block(self) -> Block:
        line = self.cur().line
        stmts: list[Any] = []
        while self.cur().kind != "EOF":
            t = self.cur()
            if t.kind == "KW" and t.val in _BLOCK_FOLLOW:
                break
            if t.kind == "OP" and t.val == ";":
                self.pos += 1
                continue
            if t.kind == "KW" and t.val == "return":
                stmts.append(self.parse_return())
                break
            stmts.append(self.parse_stat())
        return Block(stmts, line)

    def parse_return(self) -> Return:
        t = self.expect("KW", "return")
        vals: list[Any] = []
        nxt = self.cur()
        if not (
            nxt.kind == "EOF"
            or (nxt.kind == "OP" and nxt.val == ";")
            or (nxt.kind == "KW" and nxt.val in _BLOCK_FOLLOW)
        ):
            vals = self.parse_explist()
        self.match("OP", ";")
        return Return(vals, t.line)

    def parse_stat(self) -> Any:
        t = self.cur()
        if t.kind == "KW":
            if t.val == "if":
                return self.parse_if()
            if t.val == "while":
                return self.parse_while()
            if t.val == "do":
                self.pos += 1
                body = self.parse_block()
                self.expect("KW", "end")
                return DoBlock(body, t.line)
            if t.val == "for":
                return self.parse_for()
            if t.val == "repeat":
                self.pos += 1
                body = self.parse_block()
                self.expect("KW", "until")
                cond = self.parse_expr()
                return Repeat(body, cond, t.line)
            if t.val == "function":
                return self.parse_funcdef()
            if t.val == "local":
                return self.parse_local()
            if t.val == "break":
                self.pos += 1
                return Break(t.line)
            if t.val == "goto":
                self.pos += 1
                lbl = self.expect("ID").val
                return Goto(lbl, t.line)
        if t.kind == "OP" and t.val == "::":
            self.pos += 1
            name = self.expect("ID").val
            self.expect("OP", "::")
            return Label(name, t.line)

        # 赋值或函数调用语句
        expr = self.parse_suffixed_expr()
        if self.cur().kind == "OP" and self.cur().val in (",", "="):
            targets = [expr]
            self._assert_assignable(expr, t)
            while self.match("OP", ","):
                nxt_e = self.parse_suffixed_expr()
                self._assert_assignable(nxt_e, t)
                targets.append(nxt_e)
            self.expect("OP", "=")
            vals = self.parse_explist()
            return Assign(targets, vals, t.line)
        if isinstance(expr, (Call, MethodCall)):
            return CallStat(expr, t.line)
        raise self.err("非法语句（既非赋值也非函数调用）", t)

    def _assert_assignable(self, node: Any, tok: Tok) -> None:
        if not isinstance(node, (Name, Field, Index)):
            raise self.err("赋值左侧必须是变量、字段或索引表达式", tok)

    def parse_if(self) -> If:
        t = self.expect("KW", "if")
        branches: list[tuple[Any, Block]] = []
        cond = self.parse_expr()
        self.expect("KW", "then")
        branches.append((cond, self.parse_block()))
        while self.match("KW", "elseif"):
            ec = self.parse_expr()
            self.expect("KW", "then")
            branches.append((ec, self.parse_block()))
        else_blk: Block | None = None
        if self.match("KW", "else"):
            else_blk = self.parse_block()
        self.expect("KW", "end")
        return If(branches, else_blk, t.line)

    def parse_while(self) -> While:
        t = self.expect("KW", "while")
        cond = self.parse_expr()
        self.expect("KW", "do")
        body = self.parse_block()
        self.expect("KW", "end")
        return While(cond, body, t.line)

    def parse_for(self) -> ForNum | ForIn:
        t = self.expect("KW", "for")
        first = self.expect("ID").val
        if self.match("OP", "="):
            start = self.parse_expr()
            self.expect("OP", ",")
            stop = self.parse_expr()
            step = self.parse_expr() if self.match("OP", ",") else None
            self.expect("KW", "do")
            body = self.parse_block()
            self.expect("KW", "end")
            return ForNum(first, start, stop, step, body, t.line)
        names = [first]
        while self.match("OP", ","):
            names.append(self.expect("ID").val)
        self.expect("KW", "in")
        iters = self.parse_explist()
        self.expect("KW", "do")
        body = self.parse_block()
        self.expect("KW", "end")
        return ForIn(names, iters, body, t.line)

    def parse_funcdef(self) -> FuncDef:
        t = self.expect("KW", "function")
        base_tok = self.expect("ID")
        target: Any = Name(base_tok.val, base_tok.line)
        while self.match("OP", "."):
            fld = self.expect("ID")
            target = Field(target, fld.val, fld.line)
        method: str | None = None
        if self.match("OP", ":"):
            method = self.expect("ID").val
        fn = self.parse_funcbody(t.line)
        return FuncDef(target, method, fn, t.line)

    def parse_local(self) -> LocalFunc | LocalAssign:
        t = self.expect("KW", "local")
        if self.match("KW", "function"):
            name = self.expect("ID").val
            fn = self.parse_funcbody(t.line)
            return LocalFunc(name, fn, t.line)
        names = [self.expect("ID").val]
        while self.match("OP", ","):
            names.append(self.expect("ID").val)
        vals: list[Any] = []
        if self.match("OP", "="):
            vals = self.parse_explist()
        return LocalAssign(names, vals, t.line)

    def parse_funcbody(self, line: int) -> FuncExpr:
        self.expect("OP", "(")
        params: list[str] = []
        vararg = False
        if not (self.cur().kind == "OP" and self.cur().val == ")"):
            while True:
                if self.match("OP", "..."):
                    vararg = True
                    break
                params.append(self.expect("ID").val)
                if not self.match("OP", ","):
                    break
        self.expect("OP", ")")
        body = self.parse_block()
        self.expect("KW", "end")
        return FuncExpr(params, vararg, body, line)

    def parse_explist(self) -> list[Any]:
        out = [self.parse_expr()]
        while self.match("OP", ","):
            out.append(self.parse_expr())
        return out

    def parse_expr(self, min_prec: int = 1) -> Any:
        t = self.cur()
        if (t.kind == "KW" and t.val == "not") or (t.kind == "OP" and t.val in ("-", "#")):
            self.pos += 1
            operand = self.parse_expr(LUA_UNARY_PREC)
            left: Any = UnOp(t.val, operand, t.line)
        else:
            left = self.parse_simple_expr()

        while True:
            op_tok = self.cur()
            if op_tok.kind in ("OP", "KW") and op_tok.val in LUA_BINOP_PREC:
                lprec, rprec = LUA_BINOP_PREC[op_tok.val]
                if lprec < min_prec:
                    break
                self.pos += 1
                right = self.parse_expr(rprec)
                left = BinOp(op_tok.val, left, right, op_tok.line)
            else:
                break
        return left

    def parse_simple_expr(self) -> Any:
        t = self.cur()
        if t.kind == "NUM":
            self.pos += 1
            return Literal("num", t.val, t.line)
        if t.kind == "STR":
            self.pos += 1
            return Literal("str", t.val, t.line)
        if t.kind == "KW":
            if t.val == "nil":
                self.pos += 1
                return Literal("nil", None, t.line)
            if t.val in ("true", "false"):
                self.pos += 1
                return Literal("bool", t.val == "true", t.line)
            if t.val == "function":
                self.pos += 1
                return self.parse_funcbody(t.line)
        if t.kind == "OP":
            if t.val == "...":
                self.pos += 1
                return Literal("vararg", "...", t.line)
            if t.val == "{":
                return self.parse_table()
        return self.parse_suffixed_expr()

    def parse_suffixed_expr(self) -> Any:
        t = self.cur()
        if t.kind == "ID":
            self.pos += 1
            expr: Any = Name(t.val, t.line)
        elif self.match("OP", "("):
            expr = self.parse_expr()
            self.expect("OP", ")")
        else:
            raise self.err("期望表达式")

        while True:
            nt = self.cur()
            if nt.kind == "OP" and nt.val == ".":
                self.pos += 1
                fld = self.expect("ID")
                expr = Field(expr, fld.val, fld.line)
            elif nt.kind == "OP" and nt.val == "[":
                self.pos += 1
                key = self.parse_expr()
                self.expect("OP", "]")
                expr = Index(expr, key, nt.line)
            elif nt.kind == "OP" and nt.val == ":":
                self.pos += 1
                meth = self.expect("ID").val
                args = self.parse_call_args()
                expr = MethodCall(expr, meth, args, nt.line)
            elif (nt.kind == "OP" and nt.val in ("(", "{")) or nt.kind == "STR":
                args = self.parse_call_args()
                expr = Call(expr, args, nt.line)
            else:
                break
        return expr

    def parse_call_args(self) -> list[Any]:
        t = self.cur()
        if self.match("OP", "("):
            args: list[Any] = []
            if not (self.cur().kind == "OP" and self.cur().val == ")"):
                args = self.parse_explist()
            self.expect("OP", ")")
            return args
        if t.kind == "OP" and t.val == "{":
            return [self.parse_table()]
        if t.kind == "STR":
            self.pos += 1
            return [Literal("str", t.val, t.line)]
        raise self.err("期望函数调用参数")

    def parse_table(self) -> Table:
        t = self.expect("OP", "{")
        entries: list[TableEntry] = []
        while not (self.cur().kind == "OP" and self.cur().val == "}"):
            et = self.cur()
            if et.kind == "OP" and et.val == "[":
                self.pos += 1
                k = self.parse_expr()
                self.expect("OP", "]")
                self.expect("OP", "=")
                v = self.parse_expr()
                entries.append(TableEntry(k, v, et.line))
            elif et.kind == "ID" and self.peek().kind == "OP" and self.peek().val == "=":
                self.pos += 2
                v = self.parse_expr()
                entries.append(TableEntry(Literal("str", et.val, et.line), v, et.line))
            else:
                v = self.parse_expr()
                entries.append(TableEntry(None, v, et.line))
            if not (self.cur().kind == "OP" and self.cur().val in (",", ";")):
                break
            self.pos += 1
        self.expect("OP", "}")
        return Table(entries, t.line)


def _parse_lua(src: str, filename: str = "<lua>") -> Block:
    return _Lua52Parser(_tokenize_lua52(src, filename), filename).parse_chunk()


def _walk_ast(node: Any):
    """深度优先遍历 Lua AST 节点。"""
    if node is None:
        return
    if isinstance(node, list):
        for item in node:
            yield from _walk_ast(item)
        return
    if isinstance(node, tuple):
        for item in node:
            yield from _walk_ast(item)
        return
    if not hasattr(node, "__dataclass_fields__"):
        return
    yield node
    for fname in node.__dataclass_fields__:
        val = getattr(node, fname)
        if isinstance(val, (list, tuple)) or hasattr(val, "__dataclass_fields__"):
            yield from _walk_ast(val)


# ---------------------------------------------------------------------------
# 通用 Lua AST 静态分析辅助函数
# ---------------------------------------------------------------------------


def _mod_id_for(lua_file: Path) -> str:
    return lua_file.relative_to(LUA_ROOT).with_suffix("").as_posix().replace("/", ".")


def _find_cycle(graph: dict[str, set[str]]) -> list[str] | None:
    color: dict[str, int] = {}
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


def _extract_requires(ast_root: Block) -> tuple[set[str], dict[str, str]]:
    """从真实 Lua AST 提取所有 `require("...")` 依赖与 `local alias = require("...")` 映射。"""
    deps: set[str] = set()
    aliases: dict[str, str] = {}

    def _require_target(expr: Any) -> str | None:
        if isinstance(expr, Call) and isinstance(expr.func, Name) and expr.func.id == "require":
            if len(expr.args) == 1 and isinstance(expr.args[0], Literal) and expr.args[0].kind == "str":
                return str(expr.args[0].val)
        return None

    for node in _walk_ast(ast_root):
        if isinstance(node, LocalAssign):
            for name, val in zip(node.names, node.values):
                tgt = _require_target(val)
                if tgt is not None:
                    aliases[name] = tgt
                    deps.add(tgt)
        elif isinstance(node, Call):
            tgt = _require_target(node)
            if tgt is not None:
                deps.add(tgt)
    return deps, aliases


def _root_chain(expr: Any) -> tuple[str | None, list[Any]]:
    """将 `a.b[c].d` 拆为 (根变量名, [后缀节点列表])。"""
    chain: list[Any] = []
    cur = expr
    while isinstance(cur, (Field, Index)):
        chain.append(cur)
        cur = cur.obj
    chain.reverse()
    if isinstance(cur, Name):
        return cur.id, chain
    return None, []


def _static_storage_key(step: Any) -> str | None:
    if isinstance(step, Field):
        return step.name
    if isinstance(step, Index) and isinstance(step.key, Literal) and step.key.kind == "str":
        return str(step.key.val)
    return None


def _expr_storage_keys(
    expr: Any,
    var_aliases: dict[str, set[str]],
    fn_aliases: dict[str, set[str]],
) -> set[str]:
    """解析表达式是否引用（直接、子表、短路 `and/or` 或函数返回）某个 `storage.<key>`。"""
    if isinstance(expr, BinOp) and expr.op in ("and", "or"):
        return _expr_storage_keys(expr.left, var_aliases, fn_aliases) | _expr_storage_keys(
            expr.right, var_aliases, fn_aliases
        )
    if isinstance(expr, Call) and isinstance(expr.func, Name) and expr.func.id in fn_aliases:
        return set(fn_aliases[expr.func.id])
    root, chain = _root_chain(expr)
    if root == "storage" and chain:
        k = _static_storage_key(chain[0])
        return {k} if k is not None else set()
    if root is not None and root in var_aliases:
        return set(var_aliases[root])
    return set()


def _extract_storage_rw_ast(ast_root: Block) -> tuple[set[str], set[str], list[str]]:
    """基于真实 Lua AST 分析 `(reads, writes, dynamic_violations)`。

    完整覆盖：
    1. `storage.<key>` 与 `storage["<key>"]` / `storage['<key>']` 静态读写；
    2. 拦截非法逃逸：动态 `storage[var]`、`rawset(storage, ...)`、`rawget(storage, ...)`、`local s = storage`；
    3. 多跳局部别名（`local x = storage.k; local y = x`）、返回函数别名（`local function q() return storage.k end`）、
       非 local 再赋值（`x = storage.k`）与 `for k, v in pairs(storage.k)` 迭代变量修改；
    4. 直接赋值、嵌套字段/索引赋值（含多行与单行多语句）以及 `table.insert/remove/sort` 原地变异。
    """
    reads: set[str] = set()
    writes: set[str] = set()
    dynamic_violations: list[str] = []

    # 1) 检测 storage 直接访问、动态键逃逸、rawget/rawset 与裸 storage 别名逃逸
    for node in _walk_ast(ast_root):
        if isinstance(node, (Field, Index)) and isinstance(node.obj, Name) and node.obj.id == "storage":
            k = _static_storage_key(node)
            if k is not None:
                reads.add(k)
            else:
                dynamic_violations.append(f"L{node.line}: 禁止动态索引 storage[expr]")
        elif isinstance(node, Call) and isinstance(node.func, Name) and node.func.id in ("rawset", "rawget"):
            if node.args and isinstance(node.args[0], Name) and node.args[0].id == "storage":
                dynamic_violations.append(f"L{node.line}: 禁止通过 {node.func.id}(storage, ...) 绕过归属守卫")
        elif isinstance(node, LocalAssign):
            for name, val in zip(node.names, node.values):
                if isinstance(val, Name) and val.id == "storage":
                    dynamic_violations.append(f"L{node.line}: 禁止将裸 storage 赋给局部别名 {name}")
        elif isinstance(node, Assign):
            for val in node.values:
                if isinstance(val, Name) and val.id == "storage":
                    dynamic_violations.append(f"L{node.line}: 禁止将裸 storage 赋给别名变量")

    # 2) 收集 `local function fn() ... return storage.<key> end` 别名函数
    fn_aliases: dict[str, set[str]] = defaultdict(set)
    for node in _walk_ast(ast_root):
        if isinstance(node, LocalFunc):
            for sub in _walk_ast(node.func.body):
                if isinstance(sub, Return) and sub.values:
                    for rv in sub.values:
                        root, chain = _root_chain(rv)
                        if root == "storage" and chain:
                            k = _static_storage_key(chain[0])
                            if k is not None:
                                fn_aliases[node.name].add(k)

    # 3) 不动点迭代收集多跳局部变量别名与 `for k, v in pairs(storage.<key>)` 迭代变量别名
    var_aliases: dict[str, set[str]] = defaultdict(set)
    changed = True
    while changed:
        changed = False
        for node in _walk_ast(ast_root):
            if isinstance(node, LocalAssign):
                for name, val in zip(node.names, node.values):
                    ks = _expr_storage_keys(val, var_aliases, fn_aliases)
                    if ks and not ks.issubset(var_aliases[name]):
                        var_aliases[name].update(ks)
                        changed = True
            elif isinstance(node, Assign):
                for tgt, val in zip(node.targets, node.values):
                    if isinstance(tgt, Name):
                        ks = _expr_storage_keys(val, var_aliases, fn_aliases)
                        if ks and not ks.issubset(var_aliases[tgt.id]):
                            var_aliases[tgt.id].update(ks)
                            changed = True
            elif isinstance(node, ForIn):
                # `for k, v in pairs(storage.agents)` / `ipairs(storage.job_order)`
                if len(node.vars) >= 2 and node.iters:
                    it0 = node.iters[0]
                    if isinstance(it0, Call) and isinstance(it0.func, Name) and it0.func.id in ("pairs", "ipairs"):
                        if it0.args:
                            ks = _expr_storage_keys(it0.args[0], var_aliases, fn_aliases)
                            val_var = node.vars[1]
                            if ks and not ks.issubset(var_aliases[val_var]):
                                var_aliases[val_var].update(ks)
                                changed = True

    # 4) 收集全部写操作：直接赋值、子表赋值、别名子表赋值、table.insert/remove/sort
    for node in _walk_ast(ast_root):
        if isinstance(node, Assign):
            for tgt in node.targets:
                root, chain = _root_chain(tgt)
                if root == "storage" and chain:
                    k = _static_storage_key(chain[0])
                    if k is not None:
                        writes.add(k)
                elif root is not None and root in var_aliases and chain:
                    # `alias.field = ...` 或 `alias[i] = ...` 修改底层 storage 表；
                    # 单纯重新绑定局部名 `alias = other`（chain 为空）不改写原 storage 表
                    writes.update(var_aliases[root])
        elif isinstance(node, Call):
            if (
                isinstance(node.func, Field)
                and isinstance(node.func.obj, Name)
                and node.func.obj.id == "table"
                and node.func.name in ("insert", "remove", "sort")
                and node.args
            ):
                writes.update(_expr_storage_keys(node.args[0], var_aliases, fn_aliases))

    return reads, writes, dynamic_violations


def _find_module_injections_ast(mod_id: str, ast_root: Block) -> list[tuple[str, str, str]]:
    """基于真实 Lua AST 检测跨模块对象/函数句柄注入。

    返回列表元素为 `(target_mod, injected_mod, description)`。
    """
    _, mod_aliases = _extract_requires(ast_root)

    # 识别本模块自导出表（如 `local A = {}` ... `return A`）
    self_aliases: set[str] = set()
    if ast_root.stmts and isinstance(ast_root.stmts[-1], Return):
        ret = ast_root.stmts[-1]
        if len(ret.values) == 1 and isinstance(ret.values[0], Name):
            cand = ret.values[0].id
            for st in ast_root.stmts:
                if isinstance(st, LocalAssign) and cand in st.names:
                    idx = st.names.index(cand)
                    if idx < len(st.values) and isinstance(st.values[idx], Table):
                        self_aliases.add(cand)

    # 标识符 -> 所代表的模块全名（含局部别名与包装表）
    ident_to_mod: dict[str, str] = dict(mod_aliases)
    for sa in self_aliases:
        ident_to_mod[sa] = mod_id

    # 追踪局部别名传播：`local api = A` / `local fn = A.enqueue` / `local opts = { api = A }`
    def _injected_mods_in_expr(expr: Any, var_taint: dict[str, set[str]]) -> set[str]:
        """返回一个表达式直接携带（未调用）的模块表或模块函数句柄集合。

        注意：
        - `A` -> 携带 `modules.agent_controller`（注入模块表，禁止！）
        - `A.enqueue` -> 携带 `modules.agent_controller`（注入模块函数回调，禁止！）
        - `A.entity_unit_set()` -> `Call` 节点，返回的是纯数据结果，不携带模块对象（合法！）
        - `{ a = { b = A } }` -> 递归检查嵌套表值，携带 `modules.agent_controller`（禁止！）
        """
        if isinstance(expr, Name):
            out: set[str] = set()
            if expr.id in ident_to_mod:
                out.add(ident_to_mod[expr.id])
            if expr.id in var_taint:
                out.update(var_taint[expr.id])
            return out
        if isinstance(expr, Field):
            # 裸取模块成员而不调用（如 `A.enqueue`）属于函数句柄/内部引用注入
            if isinstance(expr.obj, Name) and expr.obj.id in ident_to_mod:
                return {ident_to_mod[expr.obj.id]}
            return set()
        if isinstance(expr, Table):
            out = set()
            for entry in expr.entries:
                out.update(_injected_mods_in_expr(entry.val, var_taint))
            return out
        if isinstance(expr, BinOp) and expr.op in ("and", "or"):
            return _injected_mods_in_expr(expr.left, var_taint) | _injected_mods_in_expr(expr.right, var_taint)
        return set()

    var_taint: dict[str, set[str]] = defaultdict(set)
    changed = True
    while changed:
        changed = False
        for node in _walk_ast(ast_root):
            if isinstance(node, LocalAssign):
                for name, val in zip(node.names, node.values):
                    if name in ident_to_mod:
                        continue
                    tainted = _injected_mods_in_expr(val, var_taint)
                    if tainted and not tainted.issubset(var_taint[name]):
                        var_taint[name].update(tainted)
                        changed = True

    violations: list[tuple[str, str, str]] = []

    def _check_call(callee_alias: str, fn_name: str, args: list[Any], line: int) -> None:
        if callee_alias not in mod_aliases:
            return
        target_mod = mod_aliases[callee_alias]
        for arg in args:
            for inj_mod in sorted(_injected_mods_in_expr(arg, var_taint)):
                if inj_mod != target_mod:
                    violations.append(
                        (
                            target_mod,
                            inj_mod,
                            f"{mod_id}:L{line} 将模块 {inj_mod} 注入 {target_mod}.{fn_name}(...)",
                        )
                    )

    for node in _walk_ast(ast_root):
        if isinstance(node, Call):
            # 直接调用 `B.submit(...)` / `B.submit { ... }`
            if isinstance(node.func, Field) and isinstance(node.func.obj, Name):
                _check_call(node.func.obj.id, node.func.name, node.args, node.line)
            # `pcall(B.submit, a, A)` / `xpcall(B.submit, errh, a, A)`
            elif isinstance(node.func, Name) and node.func.id in ("pcall", "xpcall") and node.args:
                fn_arg = node.args[0]
                rest = node.args[2:] if node.func.id == "xpcall" else node.args[1:]
                if isinstance(fn_arg, Field) and isinstance(fn_arg.obj, Name):
                    _check_call(fn_arg.obj.id, fn_arg.name, rest, node.line)
        elif isinstance(node, MethodCall):
            # 冒号方法调用 `B:submit(a, A)` / `B:submit { api = A }`
            if isinstance(node.obj, Name):
                _check_call(node.obj.id, node.method, node.args, node.line)

    return violations


def _find_proxy_mutations_ast(
    ast_root: Block,
    source_mod_alias: str,
    source_funcs: set[str],
) -> list[str]:
    """检测本模块是否对来自下层模块查询接口（如 `B.get_job`）返回的可变表对象做直接字段写入。"""
    tainted_vars: set[str] = set()

    def _is_source_expr(expr: Any) -> bool:
        if isinstance(expr, Call) and isinstance(expr.func, Field) and isinstance(expr.func.obj, Name):
            if expr.func.obj.id == source_mod_alias and expr.func.name in source_funcs:
                return True
        if isinstance(expr, BinOp) and expr.op in ("and", "or"):
            return _is_source_expr(expr.left) or _is_source_expr(expr.right)
        root, _ = _root_chain(expr)
        return root is not None and root in tainted_vars

    changed = True
    while changed:
        changed = False
        for node in _walk_ast(ast_root):
            if isinstance(node, LocalAssign):
                for name, val in zip(node.names, node.values):
                    if _is_source_expr(val) and name not in tainted_vars:
                        tainted_vars.add(name)
                        changed = True
            elif isinstance(node, ForIn):
                if len(node.vars) >= 2 and node.iters:
                    it0 = node.iters[0]
                    if isinstance(it0, Call) and isinstance(it0.func, Name) and it0.func.id in ("pairs", "ipairs"):
                        if it0.args and _is_source_expr(it0.args[0]):
                            if node.vars[1] not in tainted_vars:
                                tainted_vars.add(node.vars[1])
                                changed = True

    violations: list[str] = []
    for node in _walk_ast(ast_root):
        if isinstance(node, Assign):
            for tgt in node.targets:
                root, chain = _root_chain(tgt)
                if root in tainted_vars and chain:
                    violations.append(f"L{node.line}: 直接改写下层查询返回对象 {root} 的字段")
        elif isinstance(node, Call):
            if (
                isinstance(node.func, Field)
                and isinstance(node.func.obj, Name)
                and node.func.obj.id == "table"
                and node.func.name in ("insert", "remove", "sort")
                and node.args
                and _is_source_expr(node.args[0])
            ):
                violations.append(f"L{node.line}: 通过 table.{node.func.name} 直接改写下层查询返回对象")
    return violations


def _count_top_level_locals(ast_root: Block) -> int:
    """精确统计 Lua 5.2 顶层 chunk 声明的局部变量个数（Lua 5.2 硬上限 200）。"""
    total = 0
    for st in ast_root.stmts:
        if isinstance(st, LocalFunc):
            total += 1
        elif isinstance(st, LocalAssign):
            total += len(st.names)
    return total


def _extract_module_exports(ast_root: Block) -> tuple[str | None, set[str]]:
    """提取模块导出的表名及所有公开字段/方法名。"""
    if not (ast_root.stmts and isinstance(ast_root.stmts[-1], Return)):
        return None, set()
    ret = ast_root.stmts[-1]
    if len(ret.values) != 1 or not isinstance(ret.values[0], Name):
        return None, set()
    tbl = ret.values[0].id
    exports: set[str] = set()
    for node in _walk_ast(ast_root):
        if isinstance(node, FuncDef) and isinstance(node.target, Field) and isinstance(node.target.obj, Name):
            if node.target.obj.id == tbl:
                exports.add(node.target.name)
        elif isinstance(node, Assign):
            for tgt in node.targets:
                if isinstance(tgt, Field) and isinstance(tgt.obj, Name) and tgt.obj.id == tbl:
                    exports.add(tgt.name)
    return tbl, exports


def _find_mutable_top_level_locals(ast_root: Block) -> list[str]:
    """C2 联机确定性守卫：检测在函数体内修改模块级 local 变量/表的跨 tick 隐式状态。"""
    top_locals: set[str] = set()
    for st in ast_root.stmts:
        if isinstance(st, LocalAssign):
            top_locals.update(st.names)
        elif isinstance(st, LocalFunc):
            top_locals.add(st.name)

    # 仅允许模块导出表自身及加载期常量/分发函数在顶层初始化；严禁在任何函数体内写顶层 local
    violations: list[str] = []

    def _scan_fn(fn: FuncExpr, shadowed: set[str]) -> None:
        inner_shadowed = set(shadowed) | set(fn.params)
        _scan_block(fn.body, inner_shadowed)

    def _scan_block(blk: Block, shadowed: set[str]) -> None:
        local_names = set(shadowed)
        for st in blk.stmts:
            if isinstance(st, LocalAssign):
                for v in st.values:
                    _scan_expr(v, local_names)
                local_names.update(st.names)
            elif isinstance(st, LocalFunc):
                local_names.add(st.name)
                _scan_fn(st.func, local_names)
            elif isinstance(st, FuncDef):
                _scan_fn(st.func, local_names)
            elif isinstance(st, Assign):
                for tgt in st.targets:
                    root, _ = _root_chain(tgt)
                    if root in top_locals and root not in local_names:
                        violations.append(f"L{st.line}: 函数体内修改模块顶层 local `{root}`（违反 C2 无跨 tick 局部状态）")
                for v in st.values:
                    _scan_expr(v, local_names)
            elif isinstance(st, CallStat):
                _scan_expr(st.call, local_names)
            elif isinstance(st, If):
                for cond, br in st.branches:
                    _scan_expr(cond, local_names)
                    _scan_block(br, local_names)
                if st.else_block:
                    _scan_block(st.else_block, local_names)
            elif isinstance(st, While):
                _scan_expr(st.cond, local_names)
                _scan_block(st.body, local_names)
            elif isinstance(st, Repeat):
                _scan_block(st.body, local_names)
                _scan_expr(st.cond, local_names)
            elif isinstance(st, ForNum):
                _scan_expr(st.start, local_names)
                _scan_expr(st.stop, local_names)
                if st.step:
                    _scan_expr(st.step, local_names)
                _scan_block(st.body, local_names | {st.var})
            elif isinstance(st, ForIn):
                for it in st.iters:
                    _scan_expr(it, local_names)
                _scan_block(st.body, local_names | set(st.vars))
            elif isinstance(st, DoBlock):
                _scan_block(st.body, local_names)
            elif isinstance(st, Return):
                for v in st.values:
                    _scan_expr(v, local_names)

    def _scan_expr(expr: Any, shadowed: set[str]) -> None:
        if isinstance(expr, FuncExpr):
            _scan_fn(expr, shadowed)
            return
        if isinstance(expr, Call):
            if (
                isinstance(expr.func, Field)
                and isinstance(expr.func.obj, Name)
                and expr.func.obj.id == "table"
                and expr.func.name in ("insert", "remove", "sort")
                and expr.args
            ):
                root, _ = _root_chain(expr.args[0])
                if root in top_locals and root not in shadowed:
                    violations.append(f"L{expr.line}: 函数体内通过 table.{expr.func.name} 修改顶层 local `{root}`")
            _scan_expr(expr.func, shadowed)
            for a in expr.args:
                _scan_expr(a, shadowed)
        elif isinstance(expr, MethodCall):
            _scan_expr(expr.obj, shadowed)
            for a in expr.args:
                _scan_expr(a, shadowed)
        elif isinstance(expr, BinOp):
            _scan_expr(expr.left, shadowed)
            _scan_expr(expr.right, shadowed)
        elif isinstance(expr, UnOp):
            _scan_expr(expr.operand, shadowed)
        elif isinstance(expr, (Field, Index)):
            _scan_expr(expr.obj, shadowed)
            if isinstance(expr, Index):
                _scan_expr(expr.key, shadowed)
        elif isinstance(expr, Table):
            for ent in expr.entries:
                if ent.key is not None:
                    _scan_expr(ent.key, shadowed)
                _scan_expr(ent.val, shadowed)

    for st in ast_root.stmts:
        if isinstance(st, LocalFunc):
            _scan_fn(st.func, set())
        elif isinstance(st, FuncDef):
            _scan_fn(st.func, set())
        elif isinstance(st, LocalAssign):
            for v in st.values:
                _scan_expr(v, set())
        elif isinstance(st, Assign):
            for v in st.values:
                _scan_expr(v, set())
        elif isinstance(st, CallStat):
            _scan_expr(st.call, set())

    return violations


def _load_all_lua_asts() -> dict[str, tuple[Path, str, Block]]:
    out: dict[str, tuple[Path, str, Block]] = {}
    for lf in sorted(LUA_ROOT.rglob("*.lua")):
        mod_id = _mod_id_for(lf)
        raw = lf.read_text(encoding="utf-8")
        ast_root = _parse_lua(raw, lf.relative_to(LUA_ROOT).as_posix())
        out[mod_id] = (lf, raw, ast_root)
    return out


# ---------------------------------------------------------------------------
# 1. 静态 require(...) 严格下三角 DAG 守卫
# ---------------------------------------------------------------------------


def test_lua_require_strict_lower_triangular_dag() -> None:
    parsed = _load_all_lua_asts()
    assert len(parsed) >= 10, f"预期至少 10 个 Lua 文件，实际 {len(parsed)}"

    found_mods = set(parsed)
    expected_mods = set(LUA_LAYER_ORDER) | PROTO_STAGE_FILES
    assert found_mods == expected_mods, f"Lua 文件集合偏离公理分层表：{found_mods ^ expected_mods}"

    graph: dict[str, set[str]] = {}
    violations: list[str] = []

    for mod_id, (_, _, ast_root) in sorted(parsed.items()):
        deps, _ = _extract_requires(ast_root)
        if mod_id in PROTO_STAGE_FILES:
            assert not deps, f"原型阶段文件 {mod_id} 不得 require 运行时模块：{deps}"
            continue
        graph[mod_id] = deps
        src_lvl = LUA_LAYER_ORDER[mod_id]
        for dep in sorted(deps):
            if dep not in LUA_LAYER_ORDER:
                violations.append(f"{mod_id} require 了未知模块 {dep}")
                continue
            tgt_lvl = LUA_LAYER_ORDER[dep]
            if tgt_lvl >= src_lvl:
                violations.append(
                    f"{mod_id} (L{src_lvl}) 违反严格下三角 require 规则，禁止依赖 {dep} (L{tgt_lvl})"
                )

    assert not violations, "Lua Mod 静态 require 违反严格下三角约束：\n" + "\n".join(violations)
    cyc = _find_cycle(graph)
    assert cyc is None, f"Lua Mod 存在循环 require：{' -> '.join(cyc)}"


# ---------------------------------------------------------------------------
# 2. storage.<key> 单写权归属、严格下三角读写矩阵与代理单写守卫
# ---------------------------------------------------------------------------


def test_lua_storage_single_writer_and_lower_triangular_rw_matrix() -> None:
    parsed = _load_all_lua_asts()
    writers_by_key: dict[str, set[str]] = defaultdict(set)
    readers_by_key: dict[str, set[str]] = defaultdict(set)
    unknown_keys: list[str] = []
    dynamic_escapes: list[str] = []

    for mod_id, (_, _, ast_root) in sorted(parsed.items()):
        if mod_id in PROTO_STAGE_FILES:
            continue
        reads, writes, dyn = _extract_storage_rw_ast(ast_root)
        for msg in dyn:
            dynamic_escapes.append(f"{mod_id}: {msg}")
        for key in sorted(reads | writes):
            if key not in STORAGE_OWNER:
                unknown_keys.append(f"{mod_id}: 未登记的 storage.{key}")
        for key in reads:
            readers_by_key[key].add(mod_id)
        for key in writes:
            writers_by_key[key].add(mod_id)

    assert not dynamic_escapes, "发现非法动态 storage 逃逸写法：\n" + "\n".join(dynamic_escapes)
    assert not unknown_keys, "发现未登记归属的 storage 字段：\n" + "\n".join(unknown_keys)

    # 1) 单写权不变式：每个 storage.<key> 有且仅有 1 个归属写入模块
    writer_violations: list[str] = []
    for key, owner in sorted(STORAGE_OWNER.items()):
        actual_writers = writers_by_key.get(key, set())
        if actual_writers != {owner}:
            writer_violations.append(
                f"storage.{key}: 期望唯一写入者 {{{owner}}}，实际写入者 {sorted(actual_writers)}"
            )
    assert not writer_violations, "违反 storage.<key> 单写权归属不变式：\n" + "\n".join(writer_violations)

    # 2) 严格下三角读矩阵：任意读取者层号必须 >= 归属写入者层号
    read_violations: list[str] = []
    for key, readers in sorted(readers_by_key.items()):
        owner = STORAGE_OWNER[key]
        owner_lvl = LUA_LAYER_ORDER[owner]
        for reader in sorted(readers):
            reader_lvl = LUA_LAYER_ORDER[reader]
            if reader_lvl < owner_lvl:
                read_violations.append(
                    f"{reader} (L{reader_lvl}) 逆向读取上层 {owner} (L{owner_lvl}) 的 storage.{key}"
                )
    assert not read_violations, "违反 storage.<key> 严格下三角读矩阵：\n" + "\n".join(read_violations)

    # 3) 专项封死审计报告中的全部跨表直访回边
    assert "modules.event_queue" not in readers_by_key["agents"], "U_{e,a} 回归：event_queue 不得直接访问 storage.agents"
    assert "modules.builder" not in readers_by_key["agents"], "U_{b,a} 回归：builder 不得直接访问 storage.agents"
    assert "modules.agent_controller" not in readers_by_key["jobs"], "agent_controller 应通过 B.* 访问作业，不得直读 storage.jobs"
    assert "modules.agent_controller" not in readers_by_key["job_order"], "agent_controller 不得直读 storage.job_order"
    assert "control" not in readers_by_key["config"], "control 应通过 util.cfg()/util.set_config() 访问配置，不得直访 storage.config"
    assert "control" not in readers_by_key["agents"], "control 不得直访 storage.agents"
    assert "control" not in readers_by_key["path_requests"], "control 不得直访/修改 storage.path_requests（应调 A.gc()）"
    assert "control" not in readers_by_key["jobs"], "control 不得直访 storage.jobs"
    assert "control" not in readers_by_key["event_queue"], "control 不得直访 storage.event_queue"
    assert "modules.platform" not in readers_by_key["ai_built"], "platform 应调用 B.is_ai_built，不得直读 storage.ai_built"

    # 4) 代理单写守卫：agent_controller 不得直接写入从 B.get_job / B.blocked_jobs_for_agent 返回的对象字段
    ac_ast = parsed["modules.agent_controller"][2]
    proxy_muts = _find_proxy_mutations_ast(ac_ast, "B", {"get_job", "blocked_jobs_for_agent"})
    assert not proxy_muts, "agent_controller 绕过 builder 写接口直接修改作业实体字段：\n" + "\n".join(proxy_muts)


# ---------------------------------------------------------------------------
# 3. 零运行时反向模块注入守卫（control.lua 与全部 modules/*.lua）
# ---------------------------------------------------------------------------


def test_lua_zero_reverse_module_injection() -> None:
    parsed = _load_all_lua_asts()
    violations: list[str] = []
    for mod_id, (_, _, ast_root) in sorted(parsed.items()):
        if mod_id in PROTO_STAGE_FILES:
            continue
        for _, _, msg in _find_module_injections_ast(mod_id, ast_root):
            violations.append(msg)

    assert not violations, "检测到跨模块对象/回调注入（破坏下三角设计矩阵）：\n" + "\n".join(violations)

    # 确认已彻底移除 agents_api 反向注入形参与 builder.lua 越权 teleport
    for rel in ("modules/builder.lua", "modules/terrain.lua", "modules/defense.lua"):
        cleaned = strip_lua((LUA_ROOT / rel).read_text(encoding="utf-8"))
        assert "agents_api" not in cleaned, f"{rel} 残留反向注入参数 agents_api"

    builder_cleaned = strip_lua((LUA_ROOT / "modules" / "builder.lua").read_text(encoding="utf-8"))
    assert ".teleport(" not in builder_cleaned, "builder.lua 不得直接调用角色 teleport（应交由 control -> A.step_aside）"


# ---------------------------------------------------------------------------
# 4. 合并真实运行时依赖矩阵 [A_lua] 严格下三角与 0 环守卫
# ---------------------------------------------------------------------------


def _build_combined_runtime_graph(parsed: dict[str, tuple[Path, str, Block]]) -> dict[str, set[str]]:
    combined: dict[str, set[str]] = {m: set() for m in LUA_LAYER_ORDER}
    for mod_id, (_, _, ast_root) in sorted(parsed.items()):
        if mod_id in PROTO_STAGE_FILES:
            continue
        # (a) 静态 require 边
        deps, _ = _extract_requires(ast_root)
        combined.setdefault(mod_id, set()).update(deps)
        # (b) 跨模块 storage.<key> 读写边
        reads, writes, _ = _extract_storage_rw_ast(ast_root)
        for key in reads | writes:
            owner = STORAGE_OWNER.get(key)
            if owner and owner != mod_id:
                combined[mod_id].add(owner)
        # (c) 跨模块参数/回调注入边（callee 运行期依赖 injected）
        for target_mod, injected_mod, _ in _find_module_injections_ast(mod_id, ast_root):
            if target_mod != injected_mod:
                combined.setdefault(target_mod, set()).add(injected_mod)
    return combined


def test_lua_combined_runtime_matrix_strictly_lower_triangular() -> None:
    parsed = _load_all_lua_asts()
    combined = _build_combined_runtime_graph(parsed)

    upward_or_peer: list[str] = []
    for src, targets in sorted(combined.items()):
        src_lvl = LUA_LAYER_ORDER[src]
        for tgt in sorted(targets):
            tgt_lvl = LUA_LAYER_ORDER[tgt]
            if tgt_lvl >= src_lvl:
                upward_or_peer.append(f"{src} (L{src_lvl}) -> {tgt} (L{tgt_lvl})")

    assert not upward_or_peer, "合并运行时矩阵 [A_lua] 存在上三角/同层耦合边：\n" + "\n".join(upward_or_peer)
    cyc = _find_cycle(combined)
    assert cyc is None, f"合并运行时依赖图存在环：{' -> '.join(cyc)}"


# ---------------------------------------------------------------------------
# 5. 全 Mod Lua 5.2 真语法解析、API 禁则、C1 安全边距与 C2 联机确定性守卫
# ---------------------------------------------------------------------------


def test_lua_all_files_syntax_api_and_c1_c2_constraints() -> None:
    parsed = _load_all_lua_asts()
    forbidden_hits: list[str] = []
    c2_local_muts: list[str] = []
    python_leak_pats = (r"!=", r"\belif\b", r"\bNone\b", r"\bTrue\b", r"\bFalse\b")

    for mod_id, (lf, raw, ast_root) in sorted(parsed.items()):
        rel = lf.relative_to(LUA_ROOT).as_posix()
        cleaned = strip_lua(raw)

        # 1) tools/check_lua_api.py FORBIDDEN 全集零违规（含 C2 禁 math.random / game.player / global）
        for ln, line in enumerate(cleaned.splitlines(), 1):
            for rx, why in FORBIDDEN:
                if rx.search(line):
                    forbidden_hits.append(f"{rel}:L{ln} {why}: {line.strip()}")

        # 2) 零 Python 语法混入
        for pat in python_leak_pats:
            assert not re.search(pat, cleaned), f"{rel} 疑似混入 Python 语法: {pat}"

        # 3) 精确统计 Lua 5.2 顶层局部变量个数（含多变量声明），上限 200 留足安全裕量 < 180
        top_locals = _count_top_level_locals(ast_root)
        assert top_locals < 180, f"{rel} 顶层局部变量数量过高（{top_locals} >= 180）"

        # 4) C2 约束：严禁函数体内改写顶层 local（无跨 tick 模块局部状态）
        if mod_id not in PROTO_STAGE_FILES:
            for msg in _find_mutable_top_level_locals(ast_root):
                c2_local_muts.append(f"{rel}: {msg}")

    assert not forbidden_hits, "存在 Factorio 2.x 禁用写法：\n" + "\n".join(forbidden_hits)
    assert not c2_local_muts, "违反 C2 联机确定性（存在跨 tick 可变模块局部变量）：\n" + "\n".join(c2_local_muts)

    # C1 约束：AST 直接提取 util.DEFAULT_CONFIG.human_margin >= 2，builder.lua 保留 human_too_close
    util_raw, util_ast = parsed["modules.util"][1], parsed["modules.util"][2]
    hm_val: int | None = None
    for st in util_ast.stmts:
        if (
            isinstance(st, Assign)
            and len(st.targets) == 1
            and isinstance(st.targets[0], Field)
            and isinstance(st.targets[0].obj, Name)
            and st.targets[0].obj.id == "util"
            and st.targets[0].name == "DEFAULT_CONFIG"
            and len(st.values) == 1
            and isinstance(st.values[0], Table)
        ):
            for entry in st.values[0].entries:
                if (
                    isinstance(entry.key, Literal)
                    and entry.key.kind == "str"
                    and entry.key.val == "human_margin"
                    and isinstance(entry.val, Literal)
                    and entry.val.kind == "num"
                ):
                    hm_val = int(float(entry.val.val))
    assert hm_val is not None and hm_val >= 2, f"C1 违规：util.DEFAULT_CONFIG.human_margin 必须 >= 2，实际 {hm_val}"

    builder_ast = parsed["modules.builder"][2]
    assert any(
        isinstance(st, LocalFunc) and st.name == "human_too_close" for st in builder_ast.stmts
    ), "C1 违规：builder.lua 缺少 local function human_too_close 人类建筑保护"

    # C2 约束：关键遍历函数必须使用 util.sorted_keys 保证联机确定性
    def _assert_uses_sorted_keys(ast_root: Block, tbl: str, fn_names: tuple[str, ...], label: str) -> None:
        fns = {
            st.target.name: st.func
            for st in ast_root.stmts
            if isinstance(st, FuncDef)
            and isinstance(st.target, Field)
            and isinstance(st.target.obj, Name)
            and st.target.obj.id == tbl
        }
        for fn_name in fn_names:
            assert fn_name in fns, f"{label} 缺少 {tbl}.{fn_name}"
            has_sorted = any(
                isinstance(n, Call)
                and isinstance(n.func, Field)
                and isinstance(n.func.obj, Name)
                and n.func.obj.id == "util"
                and n.func.name == "sorted_keys"
                for n in _walk_ast(fns[fn_name].body)
            )
            assert has_sorted, f"C2 违规：{label} 的 {tbl}.{fn_name} 遍历必须使用 util.sorted_keys"

    _assert_uses_sorted_keys(
        parsed["modules.agent_controller"][2],
        "A",
        ("entity_unit_set", "id_of_entity", "step_aside", "gc"),
        "agent_controller.lua",
    )
    _assert_uses_sorted_keys(
        util_ast,
        "util",
        ("apply_mod_settings", "init_config", "set_config"),
        "util.lua",
    )
    assert "util.sorted_keys(rpc.outbox)" in parsed["control"][1]
    assert "util.sorted_keys(rpc.inbox)" in parsed["control"][1]


# ---------------------------------------------------------------------------
# 6. 跨模块导出符号一致性 + control.lua RPC 命令面与事件协调接线回归
# ---------------------------------------------------------------------------


def test_lua_cross_module_exports_and_control_wiring() -> None:
    parsed = _load_all_lua_asts()

    # 1) 收集每个模块导出的全部公开符号，核对全 Mod 每个 <alias>.<sym> 调用/引用均真实存在
    exports_by_mod: dict[str, set[str]] = {}
    for mod_id, (_, _, ast_root) in parsed.items():
        if mod_id in PROTO_STAGE_FILES or mod_id == "control":
            continue
        _, exps = _extract_module_exports(ast_root)
        exports_by_mod[mod_id] = exps

    # 明确允许的向后兼容 `or` 回退符号（`PF.set_schedule or PF.schedule`）
    allowed_fallbacks = {("modules.platform", "schedule")}
    missing_exports: list[str] = []
    for mod_id, (_, _, ast_root) in sorted(parsed.items()):
        if mod_id in PROTO_STAGE_FILES:
            continue
        _, aliases = _extract_requires(ast_root)
        for node in _walk_ast(ast_root):
            if isinstance(node, Field) and isinstance(node.obj, Name) and node.obj.id in aliases:
                tgt_mod = aliases[node.obj.id]
                if (tgt_mod, node.name) in allowed_fallbacks:
                    continue
                if node.name not in exports_by_mod.get(tgt_mod, set()):
                    missing_exports.append(f"{mod_id}:L{node.line} 访问不存在的导出 {tgt_mod}.{node.name}")
    assert not missing_exports, "检测到跨模块未定义符号访问：\n" + "\n".join(missing_exports)

    # 2) control.lua 71 个 RPC 命令名 100% 保留，零遗漏、零更名（直接从 AST 提取 local handlers 表）
    ctrl_raw, ctrl_ast = parsed["control"][1], parsed["control"][2]
    actual_handlers: set[str] | None = None
    for st in ctrl_ast.stmts:
        if isinstance(st, LocalAssign) and st.names == ["handlers"] and len(st.values) == 1 and isinstance(st.values[0], Table):
            actual_handlers = {
                str(e.key.val)
                for e in st.values[0].entries
                if isinstance(e.key, Literal) and e.key.kind == "str"
            }
            break
    assert actual_handlers is not None, "control.lua 缺少 local handlers 表"
    assert actual_handlers == EXPECTED_RPC_HANDLERS, (
        f"control.lua RPC 命令集合偏离预期：缺失 {sorted(EXPECTED_RPC_HANDLERS - actual_handlers)}，"
        f"新增 {sorted(actual_handlers - EXPECTED_RPC_HANDLERS)}"
    )

    # 3) remote 接口、斜杠命令与全部关键事件接线完整
    for expected_snippet in (
        'remote.add_interface(MOD_NAME',
        'commands.add_command("fai"',
        'commands.add_command("fai-status"',
        'commands.add_command("fai-help"',
        "util.init_config(is_fresh_init)",
        "util.apply_mod_settings(e.setting, false)",
        "set_config = util.set_config",
        "get_config = util.cfg",
        "terraform = TR.apply",
        "rearm_turrets = DF.rearm",
        "repair_defense = DF.repair",
        "A.exists(aid)",
        "B.has_active_auto_jobs()",
        "B.tick(A.entity_unit_set(), budget)",
        "A.step_aside(req.surface, req.box, req.pos)",
        "A.gc()",
        "Q.on_entity_damaged(e, A.id_of_entity(e.entity))",
        "B.on_built_from_ghost",
        "A.on_path_finished",
    ):
        assert expected_snippet in ctrl_raw, f"control.lua 缺少关键接线：{expected_snippet}"


# ---------------------------------------------------------------------------
# 7. tools/check_lua_api.py 的 own_fields 对新增导出符号零误报校验
# ---------------------------------------------------------------------------


def test_lua_check_api_own_fields_recognizes_new_exports() -> None:
    files = sorted(LUA_ROOT.rglob("*.lua"))
    stripped_sources = [strip_lua(f.read_text(encoding="utf-8")) for f in files]
    fields = own_fields(stripped_sources)

    for sym in (
        "DEFAULT_CONFIG",
        "apply_mod_settings",
        "init_config",
        "set_config",
        "has_active_auto_jobs",
        "get_job",
        "cancel_for_agent",
        "blocked_jobs_for_agent",
        "mark_conflict",
        "touch_supply_tick",
        "mark_opt_tried",
        "mark_skip_opt",
        "exists",
        "entity_unit_set",
        "id_of_entity",
        "step_aside",
        "gc",
        "agent_entity",
        "agent_units",
        "sb_wait",
    ):
        assert sym in fields, f"tools/check_lua_api.py own_fields 未识别新增符号 {sym}"


# ---------------------------------------------------------------------------
# 8. 元测试：验证真 AST 检测器能捕获所有语法错误与架构绕过手法（防止空守卫）
# ---------------------------------------------------------------------------


def test_axiom_detectors_catch_synthetic_violations() -> None:
    # (a) Lua 5.2 语法解析器必须拦截各种不合法语法
    for bad_lua in (
        "if x end",                                         # 缺 then
        "for i = 1, 10 end",                                # 缺 do
        "if x then a = 1 else b = 2 elseif y then c = 3 end",  # else 后出现 elseif
        "local x = { a = 1 ",                               # 未闭合花括号
        "function f(a,) return a end",                      # 非法参数列表
        "local x = 1 end",                                  # 多余 end
    ):
        with pytest.raises(LuaSyntaxError):
            _parse_lua(bad_lua, "<bad>")

    # (b) 模块注入检测器：覆盖括号调用、冒号调用、无括号表调用、函数句柄回调、嵌套表、局部别名与 pcall
    bad_ctrl = """
local B = require("modules.builder")
local A = require("modules.agent_controller")
local TR = require("modules.terrain")
local alias_a = A
local cb = A.enqueue
local wrapped = { deep = { api = A } }
local function bad(a)
  B.submit(a, A)
  B:submit(a, A)
  B.submit { api = A }
  TR.apply(a, A.enqueue)
  B.submit(a, { nested = { fn = A.enqueue } })
  B.submit(a, alias_a)
  B.submit(a, cb)
  B.submit(a, wrapped)
  pcall(B.submit, a, A)
end
"""
    hits = _find_module_injections_ast("control", _parse_lua(bad_ctrl, "bad_ctrl"))
    assert len(hits) == 9, f"应捕获全部 9 处模块/回调注入，实际 {len(hits)}：{hits}"

    # (c) 自模块反向注入（如旧版 agent_controller.lua 的 B.resume(id, A)）
    bad_self = """
local B = require("modules.builder")
local A = {}
function A.tick()
  B.resume(1, A)
end
return A
"""
    hits_self = _find_module_injections_ast("modules.agent_controller", _parse_lua(bad_self, "bad_self"))
    assert len(hits_self) == 1 and hits_self[0][:2] == ("modules.builder", "modules.agent_controller")

    # (d) 合法纯数据传递与函数调用返回值绝不误报
    good_ctrl = """
local B = require("modules.builder")
local A = require("modules.agent_controller")
local Q = require("modules.event_queue")
local function step(e)
  Q.on_entity_damaged(e, A.id_of_entity(e.entity))
  local d, rem = B.tick(A.entity_unit_set(), 40)
  return d, rem
end
"""
    assert _find_module_injections_ast("control", _parse_lua(good_ctrl, "good_ctrl")) == []

    # (e) 合并运行时矩阵 [A_lua] 必须纳入注入边并检出双向环
    syn_parsed = {
        "modules.builder": (Path("builder.lua"), "", _parse_lua("local B = {}\nreturn B")),
        "modules.agent_controller": (
            Path("agent_controller.lua"),
            "",
            _parse_lua('local B = require("modules.builder")\nlocal A = {}\nreturn A'),
        ),
        "control": (
            Path("control.lua"),
            "",
            _parse_lua('local B = require("modules.builder")\nlocal A = require("modules.agent_controller")\nB.submit(1, A)'),
        ),
    }
    syn_graph = _build_combined_runtime_graph(syn_parsed)
    assert "modules.agent_controller" in syn_graph["modules.builder"]
    assert _find_cycle(syn_graph) is not None, "注入边应在合并运行时矩阵中形成 builder <-> agent_controller 环"

    # (f) storage 读写分析器：方括号索引、多跳别名、for 循环变量修改、多行赋值、单行无分号多语句、table.insert 与动态逃逸
    snippet = _parse_lua(
        """
local function f(id)
  local ro = storage.ai_built
  if ro and ro[1] ~= nil then
    local x = storage.config.force
  end
  storage["path_requests"][1] = nil
  local r1 = storage.rpc
  local r2 = r1
  r2.outbox[2] = nil
  for k, v in pairs(storage.agents) do
    v.state = "HACK"
  end
  local tmp = 1 storage.next_job_id = tmp
  storage.jobs[
    id
  ] = nil
  table.insert(storage.job_order, 9)
end
""",
        "storage_test",
    )
    reads, writes, dyn = _extract_storage_rw_ast(snippet)
    assert dyn == []
    assert reads == {"ai_built", "config", "path_requests", "rpc", "agents", "next_job_id", "jobs", "job_order"}
    assert writes == {"path_requests", "rpc", "agents", "next_job_id", "jobs", "job_order"}
    assert "ai_built" not in writes and "config" not in writes

    # 动态逃逸必须被拦截
    for sneaky in (
        'rawset(storage, "agents", {})',
        'local x = rawget(storage, "agents")',
        'local k = "agents"; storage[k] = nil',
        "local s = storage; s.agents = {}",
    ):
        _, _, d_hits = _extract_storage_rw_ast(_parse_lua(sneaky, "sneaky"))
        assert d_hits, f"应拦截动态 storage 逃逸：{sneaky}"

    # (g) 代理单写守卫必须拦截直接修改 B.get_job(...) 返回对象字段
    bad_proxy = _parse_lua(
        """
local B = require("modules.builder")
local function step(t)
  local job = B.get_job(t.job)
  local ent = job.entities[t.idx]
  ent.skip_opt = true
end
""",
        "bad_proxy",
    )
    assert len(_find_proxy_mutations_ast(bad_proxy, "B", {"get_job"})) == 1

    # (h) C2 跨 tick 可变模块局部状态守卫必须拦截函数内改写顶层 local
    bad_c2 = _parse_lua(
        """
local cache = {}
local function tick(k)
  cache[k] = true
end
""",
        "bad_c2",
    )
    assert len(_find_mutable_top_level_locals(bad_c2)) == 1
