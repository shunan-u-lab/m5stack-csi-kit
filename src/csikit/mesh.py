"""グループ（csi-node）の様子を、USB でつないだ 1 台から見る・設定する.

- ``status``: ``MSTAT`` を送り、その 1 台から他の機が見えているかを読む
- ``set_duty``: ``ROLE`` を送り、その 1 台が電波を出すか・CSI を出力するかを決める（基板に残る）

チャンネルの変更は ``control.set_channel``（全機が了解したときだけ変わる）。

失敗時の挙動: 応答が無い・断られたときは control.ControlError（理由つき）。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass

from csikit import control, ports

DUTIES = ("both", "tx", "rx")  # 送受・送信だけ・受信だけ
_FIELD = re.compile(r"(\w+)=(\S+)")
_NODE_PREFIX = "# mstat "


@dataclass(frozen=True)
class NodeState:
    """1 台から見た、他の 1 台."""

    node: int
    state: str  # ok・lost（見失った）・never（まだ聞いていない）
    heard_ms: int  # 最後の合図からの時間 [ms]（-1 = まだ）
    frames: int  # 受けた数（起動から）
    missing: int  # 飛んだ連番の数（起動から）
    rssi_dbm: int

    @property
    def loss_ratio(self) -> float:
        """欠けの割合（0〜1。まだ受けていなければ 0）."""
        total = self.frames + self.missing
        return self.missing / total if total else 0.0


@dataclass(frozen=True)
class Status:
    """1 台から見たグループ."""

    node: int
    nodes: int
    channel: int
    peers: tuple[NodeState, ...]

    @property
    def complete(self) -> bool:
        """全機が見えているか."""
        return len(self.peers) == self.nodes - 1 and all(p.state == "ok" for p in self.peers)


def parse_node(line: str) -> NodeState | None:
    """``# mstat`` の行を読む（違う行・欄が欠けた行は None）."""
    if not line.startswith(_NODE_PREFIX):
        return None
    kv = dict(_FIELD.findall(line))
    try:
        return NodeState(node=int(kv["node"]), state=kv["state"], heard_ms=int(kv["heard_ms"]),
                         frames=int(kv["frames"]), missing=int(kv["missing"]),
                         rssi_dbm=int(kv["rssi_dbm"]))
    except (KeyError, ValueError):
        return None


def _need_node(board: ports.Board) -> None:
    if board.role != "node":
        raise control.ControlError(f"{board.port} は {board.role}。csi-node の基板に送ります")


def status(board: ports.Board, opener: ports.Opener = ports.open_no_reset,
           clock: Callable[[], float] = time.monotonic,
           sleep: Callable[[float], None] = time.sleep) -> Status:
    """グループの様子を読む.

    Raises:
        control.ControlError: csi-node でない・未登録・応答が無い・読めない。
    """
    _need_node(board)
    peers: list[NodeState] = []

    def collect(line: str) -> None:
        if (p := parse_node(line)) is not None:
            peers.append(p)

    reply = control.send(board, "MSTAT", opener, clock, sleep, on_line=collect)
    if not reply.ok:
        raise control.ControlError(f"{board.port}: 断られました（reason={reply.reason}）。"
                                   "未登録なら uv run csikit flash --group --pair-only")
    try:
        return Status(node=int(reply.fields["node"]), nodes=int(reply.fields["nodes"]),
                      channel=int(reply.fields["channel"]), peers=tuple(peers))
    except (KeyError, ValueError) as e:
        raise control.ControlError(f"{board.port}: MSTAT の応答を読めません") from e


def set_duty(board: ports.Board, duty: str, opener: ports.Opener = ports.open_no_reset,
             clock: Callable[[], float] = time.monotonic,
             sleep: Callable[[float], None] = time.sleep) -> control.Reply:
    """電波を出すか・CSI を出力するかを決める.

    Raises:
        control.ControlError: csi-node でない・知らない値・応答が無い。
    """
    _need_node(board)
    if duty not in DUTIES:
        raise control.ControlError(f"役割は {'・'.join(DUTIES)} のどれか: {duty}")
    return control.send(board, f"ROLE {duty.upper()}", opener, clock, sleep)
