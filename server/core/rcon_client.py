"""Factorio RCON 客户端与 factorio_ai_bridge 协议封装。

两层：
- RconConnection：Source RCON 协议的最小实现（认证、执行命令、读一个响应包）。
- FactorioBridge：长连接 + 线程锁 + 断线重连退避；把 {rid, cmd, args} 编成
  /silent-command remote.call("factorio_ai_bridge","dispatch",[==[JSON]==])
  或 /fai JSON，解析 Mod 用 rcon.print(helpers.table_to_json(resp)) 返回的 JSON；
  空响应用同一个 rid 重发（Mod 端按 rid 幂等缓存）；大请求分片上传，大响应分片下载。

命令行自测：
    python -m server.core.rcon_client ping
    python -m server.core.rcon_client call get_state '{"radius": 32}'
"""

from __future__ import annotations

import itertools
import json
import secrets
import socket
import struct
import sys
import threading
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .config import RconSettings, Transport, load_settings

MOD_NAME = "factorio_ai_bridge"

# Source RCON 包类型
SERVERDATA_AUTH = 3
SERVERDATA_AUTH_RESPONSE = 2
SERVERDATA_EXECCOMMAND = 2
SERVERDATA_RESPONSE_VALUE = 0

MAX_PACKET_BYTES = 16 * 1024 * 1024


class RconError(Exception):
    """传输层错误：连不上、断线、超时、游戏返回了非 JSON 文本。"""


class RconAuthError(RconError):
    """RCON 密码错误。"""


class BridgeError(Exception):
    """Mod 处理请求失败（响应 ok=false）。"""

    def __init__(self, cmd: str, err: str, tick: int | None = None) -> None:
        super().__init__(f"{cmd}: {err}")
        self.cmd = cmd
        self.err = err
        self.tick = tick


class ChunkInfo(BaseModel):
    id: str
    parts: int = Field(ge=1)
    bytes: int = Field(ge=0)


class BridgeRequest(BaseModel):
    rid: str
    cmd: str
    args: dict[str, Any] = Field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(self.model_dump(), ensure_ascii=False, separators=(",", ":"))


class BridgeResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    ok: bool
    rid: str | None = None
    tick: int | None = None
    data: Any = None
    err: str | None = None
    chunked: ChunkInfo | None = None


# ---------------------------------------------------------------------------
# Source RCON
# ---------------------------------------------------------------------------


class RconConnection:
    """单条 TCP 连接上的 Source RCON。不加锁，由调用方串行使用。"""

    def __init__(self, host: str, port: int, password: str, connect_timeout_s: float, timeout_s: float) -> None:
        self.host = host
        self.port = port
        self._password = password
        self.connect_timeout_s = connect_timeout_s
        self.timeout_s = timeout_s
        self._sock: socket.socket | None = None
        self._ids = itertools.count(1)

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def connect(self) -> None:
        self.close()
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout_s)
        except OSError as e:
            raise RconError(f"连不上 RCON {self.host}:{self.port}: {e}") from e
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(self.timeout_s)
        self._sock = sock
        try:
            self._auth()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _next_id(self) -> int:
        n = next(self._ids)
        if n >= 0x7FFFFFFF:
            self._ids = itertools.count(1)
            n = next(self._ids)
        return n

    def _send(self, pid: int, ptype: int, body: bytes) -> None:
        assert self._sock is not None
        payload = struct.pack("<ii", pid, ptype) + body + b"\x00\x00"
        try:
            self._sock.sendall(struct.pack("<i", len(payload)) + payload)
        except OSError as e:
            self.close()
            raise RconError(f"发送失败: {e}") from e

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = self._sock.recv(n - len(buf))
            except socket.timeout as e:
                self.close()
                raise RconError(f"等待响应超时（{self.timeout_s}s）") from e
            except OSError as e:
                self.close()
                raise RconError(f"接收失败: {e}") from e
            if not chunk:
                self.close()
                raise RconError("服务器关闭了 RCON 连接")
            buf += chunk
        return bytes(buf)

    def _recv_packet(self) -> tuple[int, int, bytes]:
        (size,) = struct.unpack("<i", self._recv_exact(4))
        if size < 10 or size > MAX_PACKET_BYTES:
            self.close()
            raise RconError(f"RCON 包长度异常: {size}")
        data = self._recv_exact(size)
        pid, ptype = struct.unpack("<ii", data[:8])
        return pid, ptype, data[8:-2]

    def _auth(self) -> None:
        pid = self._next_id()
        self._send(pid, SERVERDATA_AUTH, self._password.encode("utf-8"))
        while True:
            rid, rtype, _ = self._recv_packet()
            if rtype != SERVERDATA_AUTH_RESPONSE:
                continue  # 有的实现先回一个空 RESPONSE_VALUE
            if rid == -1:
                raise RconAuthError("RCON 密码错误")
            if rid == pid:
                return

    def execute(self, command: str) -> bytes:
        """执行一条控制台命令，返回原始响应字节（Factorio 一条命令回一个包）。"""
        if self._sock is None:
            raise RconError("尚未连接")
        pid = self._next_id()
        self._send(pid, SERVERDATA_EXECCOMMAND, command.encode("utf-8"))
        while True:
            rid, rtype, body = self._recv_packet()
            if rid == pid and rtype == SERVERDATA_RESPONSE_VALUE:
                return body
            # 其他 id：上一条超时命令迟到的响应，丢弃


# ---------------------------------------------------------------------------
# 协议封装
# ---------------------------------------------------------------------------


def long_bracket(text: str) -> str:
    """用 Lua 长括号包住任意文本，等号层数取文本里没出现过的。"""
    level = 0
    while ("]" + "=" * level + "]") in text:
        level += 1
    eq = "=" * level
    # 长括号紧跟的第一个换行会被 Lua 吃掉；JSON 不以换行开头，无需处理
    return f"[{eq}[{text}]{eq}]"


def _json_escaped_len(ch: str) -> int:
    return len(json.dumps(ch, ensure_ascii=False).encode("utf-8")) - 2


def split_for_json(text: str, max_escaped_bytes: int) -> list[str]:
    """把文本切成若干片，每片作为 JSON 字符串转义后不超过 max_escaped_bytes 字节。"""
    parts: list[str] = []
    start, size = 0, 0
    for i, ch in enumerate(text):
        c = _json_escaped_len(ch)
        if size + c > max_escaped_bytes and i > start:
            parts.append(text[start:i])
            start, size = i, 0
        size += c
    parts.append(text[start:])
    return parts


class FactorioBridge:
    """factorio_ai_bridge 的线程安全客户端：长连接、自动重连、幂等重试、分片。"""

    def __init__(self, settings: RconSettings) -> None:
        self.settings = settings
        self._conn = RconConnection(
            settings.host,
            settings.port,
            settings.password.get_secret_value(),
            settings.connect_timeout_s,
            settings.timeout_s,
        )
        self._lock = threading.RLock()
        self._rid_prefix = secrets.token_hex(3)
        self._rid_seq = itertools.count(1)
        self._backoff_s = 0.0
        self.stats: dict[str, int] = {"calls": 0, "empty_retries": 0, "reconnects": 0, "chunks_up": 0, "chunks_down": 0}

    # -- 连接 -----------------------------------------------------------------

    def connect(self) -> None:
        with self._lock:
            self._conn.connect()
            self._backoff_s = 0.0

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> FactorioBridge:
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _ensure_connected(self) -> None:
        if self._conn.connected:
            return
        if self._backoff_s > 0:
            time.sleep(self._backoff_s)
        try:
            self._conn.connect()
        except RconAuthError:
            raise
        except RconError:
            self._backoff_s = min(self.settings.reconnect_max_backoff_s, max(0.5, self._backoff_s * 2))
            raise
        self.stats["reconnects"] += 1
        self._backoff_s = 0.0

    def raw(self, command: str) -> str:
        """执行任意控制台命令（调试用）。断线时重连一次后重试。"""
        with self._lock:
            for attempt in range(2):
                self._ensure_connected()
                try:
                    return self._conn.execute(command).decode("utf-8", errors="replace")
                except RconError:
                    if attempt == 1:
                        raise
            raise RconError("不可达")

    # -- 请求编码 -------------------------------------------------------------

    def new_rid(self) -> str:
        return f"{self._rid_prefix}-{next(self._rid_seq)}"

    def encode_command(self, request_json: str) -> str:
        if self.settings.transport == Transport.FAI_COMMAND:
            return f"/fai {request_json}"
        return f'/silent-command remote.call("{MOD_NAME}","dispatch",{long_bracket(request_json)})'

    def _send_once(self, request_json: str) -> str:
        """发一条请求；空响应（游戏吞掉第一条 Lua 命令等）用同一请求重发。"""
        command = self.encode_command(request_json)
        retries = self.settings.empty_retries
        for attempt in range(retries + 1):
            for conn_try in range(2):
                self._ensure_connected()
                try:
                    body = self._conn.execute(command)
                    break
                except RconError:
                    # 发送或接收途中断线：重连后用同一 rid 重发，Mod 端幂等
                    if conn_try == 1:
                        raise
            text = body.decode("utf-8", errors="replace").strip()
            if text:
                return text
            if attempt < retries:
                self.stats["empty_retries"] += 1
        raise RconError(f"连续 {retries + 1} 次空响应：Mod 未加载，或命令被游戏吞掉")

    @staticmethod
    def _parse(text: str) -> BridgeResponse:
        # rcon.print 之外，游戏可能在前面带一行提示；取第一行以 { 开头的 JSON
        start = text.find("{")
        if start < 0:
            raise RconError(f"游戏返回的不是 JSON: {text[:300]}")
        try:
            return BridgeResponse.model_validate_json(text[start:])
        except ValueError as e:
            raise RconError(f"响应 JSON 无法解析: {e}; 原文前 300 字: {text[:300]}") from e

    # -- 调用 -----------------------------------------------------------------

    def request(self, cmd: str, args: dict[str, Any] | None = None) -> BridgeResponse:
        """发送一条桥接请求，返回完整响应（含 ok/err），处理上下行分片。"""
        req = BridgeRequest(rid=self.new_rid(), cmd=cmd, args=args or {})
        body = req.to_json()
        with self._lock:
            self.stats["calls"] += 1
            if len(self.encode_command(body).encode("utf-8")) <= self.settings.max_command_bytes:
                resp = self._parse(self._send_once(body))
            else:
                resp = self._upload_chunked(req.rid, body)
            if resp.chunked is not None:
                resp = self._download_chunked(req.rid, resp.chunked)
        if resp.rid is not None and resp.rid != req.rid:
            raise RconError(f"响应 rid 不匹配：期望 {req.rid}，收到 {resp.rid}")
        return resp

    def call(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        """发送请求并返回 data；ok=false 时抛 BridgeError。"""
        resp = self.request(cmd, args)
        if not resp.ok:
            raise BridgeError(cmd, resp.err or "未知错误", resp.tick)
        return resp.data

    def _upload_chunked(self, rid: str, body: str) -> BridgeResponse:
        # 外层 chunk_put 请求本身的开销：rid、cmd、uid、序号等，留 400 字节
        overhead = len(self.encode_command("").encode("utf-8")) + 400
        piece = max(256, min(self.settings.chunk_bytes, self.settings.max_command_bytes - overhead))
        parts = split_for_json(body, piece)
        n = len(parts)
        for i, part in enumerate(parts, 1):
            put = BridgeRequest(rid=f"{rid}.p{i}", cmd="chunk_put", args={"uid": rid, "i": i, "n": n, "data": part})
            r = self._parse(self._send_once(put.to_json()))
            if not r.ok:
                raise BridgeError("chunk_put", r.err or "未知错误", r.tick)
            self.stats["chunks_up"] += 1
        commit = BridgeRequest(rid=f"{rid}.c", cmd="chunk_commit", args={"uid": rid})
        return self._parse(self._send_once(commit.to_json()))

    def _download_chunked(self, rid: str, info: ChunkInfo) -> BridgeResponse:
        parts: list[str] = []
        for i in range(1, info.parts + 1):
            get = BridgeRequest(rid=f"{rid}.g{i}", cmd="chunk_get", args={"id": info.id, "i": i})
            text = self._send_once(get.to_json())
            # 正常分片是原样文本；出错时 Mod 回的是带本次 chunk_get rid 的 JSON
            if f'"rid":"{get.rid}"' in text:
                r = self._parse(text)
                raise BridgeError("chunk_get", r.err or "未知错误", r.tick)
            parts.append(text)
            self.stats["chunks_down"] += 1
        full = "".join(parts)
        if len(full.encode("utf-8")) != info.bytes:
            raise RconError(f"分片下载长度不符：期望 {info.bytes} 字节，实得 {len(full.encode('utf-8'))}")
        return self._parse(full)

    # -- 常用快捷方法 ---------------------------------------------------------

    def ping(self) -> dict[str, Any]:
        data = self.call("ping")
        return data if isinstance(data, dict) else {"data": data}


def _main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print("用法: python -m server.core.rcon_client ping | call <cmd> [JSON 参数] | raw <控制台命令>")
        return 2
    settings = load_settings()
    with FactorioBridge(settings.rcon) as bridge:
        if argv[0] == "ping":
            t0 = time.perf_counter()
            data = bridge.ping()
            print(json.dumps(data, ensure_ascii=False))
            print(f"往返 {1000 * (time.perf_counter() - t0):.1f} ms，空响应重试 {bridge.stats['empty_retries']} 次")
        elif argv[0] == "call":
            args = json.loads(argv[2]) if len(argv) > 2 else {}
            print(json.dumps(bridge.call(argv[1], args), ensure_ascii=False, indent=1))
        elif argv[0] == "raw":
            print(bridge.raw(" ".join(argv[1:])))
        else:
            print(f"未知子命令 {argv[0]}")
            return 2
    return 0


def _main_entry() -> None:
    sys.exit(_main(sys.argv[1:]))


if __name__ == "__main__":
    _main_entry()
