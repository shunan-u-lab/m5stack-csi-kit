"""グループ（csi-node）の様子を、USB でつないだ 1 台から見る・設定する.

- ``status``: ``MSTAT`` を送り、その 1 台から他の機が見えているかを読む
- ``start``・``stop``・``mark``: 全機の SD の記録を始める・止める・印を付ける
  （どの 1 台に送っても全機に効く）
- ``offer_roster``・``wait_roster``: 新しい一覧（機番号と MAC）を 1 台に渡し、
  電波で全機に伝わるのを待つ
- ``set_duty``: ``ROLE`` を送り、その 1 台が電波を出すか・CSI を出力するかを決める（基板に残る）
- ``SETTINGS``・``apply``: 1 台ごとの設定（出力・役割・省く段・SD の形式・切り替えの間隔）を変える。
  電波では伝わらないので、変える機を USB でつなぐ

チャンネルの変更は ``control.set_channel``（全機が了解したときだけ変わる）。

失敗時の挙動: 応答が無い・断られたときは control.ControlError（理由つき）。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime

from csikit import control, ports

DUTIES = ("both", "tx", "rx")  # 送受・送信だけ・受信だけ
_FIELD = re.compile(r"(\w+)=(\S+)")
_NODE_PREFIX = "# mstat "
UNKNOWN = "unknown"
LABEL_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,24}")  # 印のラベル（ファームの MARK_LABEL_LEN）
DEFAULT_LABEL = "mark"
ROSTER_TIMEOUT_SEC = 20.0  # 新しい一覧が全機に伝わるのを待つ時間 [sec]（反映の再起動を含む）
ROSTER_POLL_SEC = 1.0  # その間に様子を見る間隔 [sec]
STEPS = ("auto", "1", "2", "4", "8")  # 保存を省く段（ファームの STEP）
SD_FORMATS = ("pack", "csv")  # SD に書く形（ファームの SDFMT）
# SD のファイルを切り替える間隔の範囲 [sec]（ファームの SDROTATE。0 = 切り替えない）
ROTATE_MIN_SEC = 10
ROTATE_MAX_SEC = 86400


@dataclass(frozen=True)
class Setting:
    """1 台ごとの設定 1 つ.

    Attributes:
        command: 送る命令の名前。
        check: 値を確かめ、命令の引数にする（受け付けない値は ValueError）。
        reply: 応答のうち、実際に入った値の欄。
        unit: 表示の単位。
        kept: 再起動しても残るか。
        values: 受け付ける値の説明。
    """

    command: str
    check: Callable[[str], str]
    reply: str
    unit: str
    kept: bool
    values: str


def _one_of(choices: tuple[str, ...]) -> Callable[[str], str]:
    """選ぶ形の値を確かめ、大文字にする."""
    def check(text: str) -> str:
        if text.lower() not in choices:
            raise ValueError(text)
        return text.upper()
    return check


def _power_arg(text: str) -> str:
    """送信出力 [dBm]."""
    dbm = float(text)
    if not control.TX_POWER_MIN_DBM <= dbm <= control.TX_POWER_MAX_DBM:
        raise ValueError(text)
    return f"{dbm:g}"


def _rotate_arg(text: str) -> str:
    """ファイルを切り替える間隔 [sec]."""
    sec = int(text)
    if sec != 0 and not ROTATE_MIN_SEC <= sec <= ROTATE_MAX_SEC:
        raise ValueError(text)
    return str(sec)


SETTINGS = {
    "txpower": Setting("TXP", _power_arg, "dbm", " dBm", False,
                       f"{control.TX_POWER_MIN_DBM:g}〜{control.TX_POWER_MAX_DBM:g} [dBm]"),
    "role": Setting("ROLE", _one_of(DUTIES), "do", "", True, "・".join(DUTIES)),
    "step": Setting("STEP", _one_of(STEPS), "sd_step", "", False, "・".join(STEPS)),
    "sdformat": Setting("SDFMT", _one_of(SD_FORMATS), "format", "", True, "・".join(SD_FORMATS)),
    "rotate": Setting("SDROTATE", _rotate_arg, "sec", " 秒", False,
                      f"{ROTATE_MIN_SEC}〜{ROTATE_MAX_SEC} [秒]・0（切り替えない）"),
}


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
    roster: int = 0  # 使っている一覧の版（0 = 分からない）
    listing: str = UNKNOWN  # same・old・new・differs（この 1 台の一覧と比べて）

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
    roster: int = 0  # この 1 台が使っている一覧の版
    roster_next: int = 0  # 記録が止まるのを待っている、新しい一覧の版（0 = 無し）

    def behind(self, roster: int, ignore: Collection[int] = ()) -> list[int]:
        """一覧が ``roster`` より古い（か、分からない）機番号（``ignore`` は数えない）."""
        own = [self.node] if self.roster < roster else []
        return sorted(own + [p.node for p in self.peers if p.node not in ignore
                             and (p.state != "ok" or p.roster < roster)])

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
                         tx_power_dbm=_power(kv), roster=int(kv.get("roster", 0)),
                         listing=kv.get("list", UNKNOWN))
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
                      tx_power_dbm=_power(reply.fields),
                      roster=int(reply.fields.get("roster", 0)),
                      roster_next=int(reply.fields.get("roster_next", 0)))
    except (KeyError, ValueError) as e:
        raise control.ControlError(f"{board.port}: MSTAT の応答を読めません") from e


def time_command(now: datetime | None = None) -> str:
    """PC の日時を教える命令（``TIME <日時 ms> <UTC からの差 秒>``）."""
    t = (now if now is not None else datetime.now()).astimezone()
    offset = t.utcoffset()
    return f"TIME {int(t.timestamp() * 1000)} {int(offset.total_seconds()) if offset else 0}"


def teach_time(board: ports.Board, opener: ports.Opener = ports.open_no_reset,
               clock: Callable[[], float] = time.monotonic,
               sleep: Callable[[float], None] = time.sleep) -> control.Reply:
    """PC の日時を 1 台に教える（csi-node なら、電波でほかの機にも伝わる）.

    Raises:
        control.ControlError: 応答が無い。
    """
    command = time_command()
    if board.role == "rx":  # csi-rx は秒で受ける
        _, ms, offset = command.split()
        command = f"TIME {int(ms) // 1000} {offset}"
    return control.send(board, command, opener, clock, sleep)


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


def offer_roster(board: ports.Board, command: str,
                 opener: ports.Opener = ports.open_no_reset,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> control.Reply:
    """新しい一覧（``group.roster_command`` の行）を 1 台に渡す（その機が電波で全機に配る）.

    Raises:
        control.ControlError: csi-node でない・応答が無い。
    """
    _need_node(board)
    return control.send(board, command, opener, clock, sleep)


def wait_roster(board: ports.Board, roster: int, ignore: Collection[int] = (),
                timeout_sec: float = ROSTER_TIMEOUT_SEC,
                opener: ports.Opener = ports.open_no_reset,
                clock: Callable[[], float] = time.monotonic,
                sleep: Callable[[float], None] = time.sleep) -> Status | None:
    """つないだ 1 台から見て、全機の一覧が ``roster`` 以上になるのを待つ.

    一覧を反映する機は再起動するので、途中で答えないことがある（そのまま待つ）。
    記録中は反映されないので、待たずに返す。``ignore``（仮の相手の機番号）は待たない。

    Returns:
        最後に読めた様子（``behind`` で、まだ古い機が分かる）。1 回も読めなければ None。
    """
    deadline = clock() + timeout_sec
    last: Status | None = None
    while clock() < deadline:
        try:
            last = status(board, opener, clock, sleep)
        except (control.ControlError, OSError):
            sleep(ROSTER_POLL_SEC)
            continue
        if last.recording or not last.behind(roster, ignore):
            break
        sleep(ROSTER_POLL_SEC)
    return last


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


def setting_command(name: str, value: str) -> str:
    """設定を変える命令の行を作る（送る前に値を確かめる）.

    Raises:
        control.ControlError: 受け付けない値。
    """
    setting = SETTINGS[name]
    try:
        return f"{setting.command} {setting.check(value)}"
    except ValueError as e:
        raise control.ControlError(f"{name} の値は {setting.values}: {value}") from e


def apply(board: ports.Board, name: str, value: str,
          opener: ports.Opener = ports.open_no_reset,
          clock: Callable[[], float] = time.monotonic,
          sleep: Callable[[float], None] = time.sleep) -> control.Reply:
    """1 台の設定を変える（ほかの機には伝わらない）.

    Raises:
        control.ControlError: csi-node でない・受け付けない値・応答が無い。
    """
    _need_node(board)
    return control.send(board, setting_command(name, value), opener, clock, sleep)
