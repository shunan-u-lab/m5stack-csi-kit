"""グループ（csi-node）の様子を、USB でつないだ 1 台から見る・設定する.

- ``status``: ``MSTAT`` を送り、その 1 台から他の機が見えているかを読む
- ``start``・``stop``・``mark``: 全機の SD の記録を始める・止める・印を付ける
  （どの 1 台に送っても全機に効く）
- ``set_duty``: ``ROLE`` を送り、その 1 台が電波を出すか・CSI を出力するかを決める（基板に残る）

チャンネルの変更は ``control.set_channel``（全機が了解したときだけ変わる）。

失敗時の挙動: 応答が無い・断られたときは control.ControlError（理由つき）。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from csikit import control, ports

DUTIES = ("both", "tx", "rx")  # 送受・送信だけ・受信だけ
_FIELD = re.compile(r"(\w+)=(\S+)")
_NODE_PREFIX = "# mstat "
UNKNOWN = "unknown"
LABEL_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,24}")  # 印のラベル（ファームの MARK_LABEL_LEN）
DEFAULT_LABEL = "mark"


@dataclass(frozen=True)
class NodeState:
    """1 台から見た、他の 1 台."""

    node: int
    state: str  # ok・lost（見失った）・never（まだ聞いていない）
    heard_ms: int  # 最後の合図からの時間 [ms]（-1 = まだ）
    frames: int  # 受けた数（起動から）
    missing: int  # 飛んだ連番の数（起動から）
    rssi_dbm: int
    sd: str = UNKNOWN  # no_card・ready・recording・error
    tx_power_dbm: float | None = None  # その機の送信出力の上限 [dBm]（分からなければ None）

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
    recording: bool = False  # グループが記録中か
    sid: str = ""  # 記録中（か最後）のセッション番号
    sd: str = UNKNOWN  # この 1 台の SD
    now: str = "-"  # この 1 台の日時（知らなければ -）
    tx_power_dbm: float | None = None  # この 1 台の送信出力の上限 [dBm]

    @property
    def complete(self) -> bool:
        """全機が見えているか."""
        return len(self.peers) == self.nodes - 1 and all(p.state == "ok" for p in self.peers)


def _power(fields: dict[str, str]) -> float | None:
    """送信出力の欄 [dBm]（無い版・まだ分からないとき（0 以下）は None）."""
    value = float(fields.get("tx_power_dbm", 0))
    return value if value > 0 else None


def parse_node(line: str) -> NodeState | None:
    """``# mstat`` の行を読む（違う行・欄が欠けた行は None）."""
    if not line.startswith(_NODE_PREFIX):
        return None
    kv = dict(_FIELD.findall(line))
    try:
        return NodeState(node=int(kv["node"]), state=kv["state"], heard_ms=int(kv["heard_ms"]),
                         frames=int(kv["frames"]), missing=int(kv["missing"]),
                         rssi_dbm=int(kv["rssi_dbm"]), sd=kv.get("sd", UNKNOWN),
                         tx_power_dbm=_power(kv))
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
                      channel=int(reply.fields["channel"]), peers=tuple(peers),
                      recording=reply.fields.get("rec") == "1", sid=reply.fields.get("sid", ""),
                      sd=reply.fields.get("sd", UNKNOWN), now=reply.fields.get("now", "-"),
                      tx_power_dbm=_power(reply.fields))
    except (KeyError, ValueError) as e:
        raise control.ControlError(f"{board.port}: MSTAT の応答を読めません") from e


def time_command(now: datetime | None = None) -> str:
    """PC の日時を教える命令（``TIME <日時 ms> <UTC からの差 秒>``）."""
    t = (now if now is not None else datetime.now()).astimezone()
    offset = t.utcoffset()
    return f"TIME {int(t.timestamp() * 1000)} {int(offset.total_seconds()) if offset else 0}"


def start(board: ports.Board, opener: ports.Opener = ports.open_no_reset,
          clock: Callable[[], float] = time.monotonic,
          sleep: Callable[[float], None] = time.sleep) -> control.Reply:
    """PC の日時を教えてから、全機の SD の記録を始める.

    Returns:
        応答（``recording``・``no_card``・``missing`` に機番号の並び。無ければ ``-``）。

    Raises:
        control.ControlError: csi-node でない・応答が無い。
    """
    _need_node(board)
    control.send(board, time_command(), opener, clock, sleep)
    return control.send(board, "MSTART", opener, clock, sleep)


def stop(board: ports.Board, opener: ports.Opener = ports.open_no_reset,
         clock: Callable[[], float] = time.monotonic,
         sleep: Callable[[float], None] = time.sleep) -> control.Reply:
    """全機の SD の記録を止める.

    Raises:
        control.ControlError: csi-node でない・応答が無い。
    """
    _need_node(board)
    return control.send(board, "MSTOP", opener, clock, sleep)


def mark(board: ports.Board, label: str = DEFAULT_LABEL,
         opener: ports.Opener = ports.open_no_reset,
         clock: Callable[[], float] = time.monotonic,
         sleep: Callable[[float], None] = time.sleep) -> control.Reply:
    """全機の記録に印を付ける.

    Raises:
        control.ControlError: csi-node でない・ラベルの形が違う・応答が無い。
    """
    _need_node(board)
    if not LABEL_PATTERN.fullmatch(label):
        raise control.ControlError(f"印のラベルは英数字・_・- で 1〜24 文字: {label!r}")
    return control.send(board, f"MMARK {label}", opener, clock, sleep)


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
