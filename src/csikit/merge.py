"""同じ記録（sid）の全機のファイルを、時計を合わせて 1 つの表にし、帳簿を照合する（ADR 0010）.

1. ``find``: 取り込んだ記録（.csv・.csv.zst）の見出しから、sid の同じファイルを集める
2. ``read_node``: 1 台分のファイルを読む。途切れた所（SD の立て直し・再起動など）で「区間」に分ける
3. ``align``: 同じ 1 発の電波（送った機・起動回数・連番）を受けた 2 機の時刻から、ずれを合わせる
4. ``account``: 送った機 → 受けた機の経路ごとに、送った連番すべてを次のどれかに分ける

- stored: CSI の行がある
- skipped: 受けたが、保存を省く段の決まりで行にしなかった
- lost: 受けて残す番なのに行が無い（基板の中・SD・USB で失った）。
  記録の中の計数で説明できなければ unexplained
- not_sent: 送った側が送れなかった（送信の一覧 ``# txlist`` に印が無い）
- missed: 送ったが、届かなかった
- cut: 記録が途切れる直前・直後で、受信の一覧ごと失った
- gaps: 受けた機が記録していなかった間（理由ごと）
- edge: 区間の端（前後 0.1 秒）。開始・停止の処理と重なるので、数えるだけにする

共通の電波が無い機（2 台だけの記録など）は、開始の合図の時刻で大まかに合わせ、その旨を残す。
帳簿の無い記録（段階 2 の版）も読めるが、送れなかった分は missed に入る
（``tx_known`` が False）。

失敗時の挙動: 壊れた行は捨てて数える。行が 1 つも無い・同じ機の USB と SD の記録が混ざるときは
MergeError（理由つき）。
"""

from __future__ import annotations

import itertools
import json
import re
import zlib
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
from numpy.typing import NDArray

from csikit import io
from csikit.reception import HEADER_LINES, USB_ROWS, WINDOW_LEN, UsbRows

if TYPE_CHECKING:
    from csikit.layout import Layout

I64 = NDArray[np.int64]
F64 = NDArray[np.float64]
Mapping = Callable[[F64], F64]

US_PER_SEC = 1_000_000
SEND_INTERVAL_US = 10_000  # 100 Hz（受けた記録の無い端を延ばすときだけ使う）
ROUND_US = 10_000  # 一巡の長さ [us]
TREND_US = 600 * US_PER_SEC  # 欠けの移り変わりを出す 1 区切りの長さ [us]
QUIET_US = US_PER_SEC  # 1 発も届かない時間がこれを超えたら、報告に書く [us]
EDGE_US = 100_000  # 区間の端として数えない幅 [us]
CUT_US = 3 * US_PER_SEC  # 途切れた所から、一覧を失っていても不思議のない幅 [us]
HOLE_US = 3 * US_PER_SEC  # 1 秒ごとの行も無い時間がこれを超えたら、ファイルが欠けている [us]
BIN_US = 10 * US_PER_SEC  # 時計のずれを求める 1 点の幅 [us]
MIN_COMMON = 20  # 時計合わせに要る共通の電波の数
OUTLIER_US = 200.0  # ずれの線からこれ以上離れた組は使わない [us]
SLOPE_KNOTS = 6  # 端の外へ延ばすときの傾きに使う点の数
PARQUET_SCHEMA = "3"  # 表の形の版（2 = round の列がある、3 = distance_m の列と配置がある）
PARQUET_READABLE = ("1", "2", PARQUET_SCHEMA)
LEVEL_SHIFT_DB = 3.0  # 同じ配置の記録と、経路の平均 RSSI がこれ以上違えば知らせる [dB]（ADR 0011）
CHUNK_ROWS = 65_536  # 表を書くときの 1 回分の行数
MAX_NODE = 16  # 機番号の上限
WRAP = 2**32  # rx_us の一周 [us]
_KV = re.compile(r"(\w+)=(\S+)")
_LIST = re.compile(r"# [rt]xlist node=\d+ boot=\d+ base=\d+ bits=[0-9a-f]{32}\s*")
_SID = re.compile(r"[0-9a-f]{8}")
CAUSES = {"recover": "SD の立て直し", "resume": "再起動", "hole": "ファイルが無いか壊れている",
          "late": "開始が遅れた", "end": "記録が終わっていた", "start": "開始し直し"}

DROPS = {"queue": "基板のキューのあふれ", "seq_unmatched": "連番が分からない",
         "sd_buffer": "SD のバッファのあふれ", "usb_bad_lines": "USB で壊れた行",
         USB_ROWS: "USB で届かなかった行"}


class MergeError(RuntimeError):
    """記録をまとめられない（理由つき）."""


# ---- 読む --------------------------------------------------------------------


@dataclass
class Part:
    """1 台の記録の、途切れていない 1 区間."""

    node: int
    boot: int
    source: str  # start・resume・recover・hole（前の区間から途切れた理由）
    start: int | None = None  # 開始の合図 [us]（この機の受信時刻。一周を直した値）
    stop: int | None = None
    stop_by: int = 0
    first: int | None = None  # 最初と最後に動いていたと分かる時刻 [us]
    last: int | None = None

    def alive(self, t: int) -> None:
        """この時刻に記録していたことを残す."""
        self.first = t if self.first is None else min(self.first, t)
        self.last = t if self.last is None else max(self.last, t)


@dataclass
class Copy:
    """帳簿の 1 行（自分の分か、他の機から聞いた控え）."""

    node: int
    boot: int
    via: str
    at: int | None  # 書いた機の受信時刻 [us]
    values: dict[str, int]
    heard: dict[int, int]
    writer_boot: int = 0  # 書いた機の起動回数


@dataclass
class NodeLog:
    """1 台分の記録."""

    node: int
    where: str  # sd・usb
    files: list[str] = field(default_factory=list)
    members: set[int] = field(default_factory=set)
    parts: list[Part] = field(default_factory=list)
    boots: I64 = field(default_factory=lambda: np.empty(0, np.int64))  # 受けた機の起動回数
    rx: I64 = field(default_factory=lambda: np.empty(0, np.int64))  # 一周を直した受信時刻 [us]
    rx_raw: I64 = field(default_factory=lambda: np.empty(0, np.int64))
    tx: I64 = field(default_factory=lambda: np.empty(0, np.int64))
    tx_boot: I64 = field(default_factory=lambda: np.empty(0, np.int64))
    seq: I64 = field(default_factory=lambda: np.empty(0, np.int64))
    turn: I64 = field(default_factory=lambda: np.empty(0, np.int64))  # 一巡の番号（不明は -1）
    rssi: I64 = field(default_factory=lambda: np.empty(0, np.int64))
    noise: I64 = field(default_factory=lambda: np.empty(0, np.int64))
    channel: I64 = field(default_factory=lambda: np.empty(0, np.int64))
    csi: NDArray[np.int8] = field(default_factory=lambda: np.empty((0, 0), np.int8))
    outside: int = 0  # 開始の前・停止の後の行（USB の記録）
    bad_rows: int = 0  # 形か検査値の合わない行
    damaged: bool = False  # 詰めた形式を戻すときに、失った所があった
    drops: dict[str, int] = field(default_factory=dict)
    lists: dict[tuple[int, int], dict[int, tuple[int, int]]] = field(
        default_factory=lambda: defaultdict(dict))  # (送った機, 起動) → 区切り → (印, 段)
    copies: list[Copy] = field(default_factory=list)
    closed: dict[int, int] = field(default_factory=dict)  # 起動 → 閉じたときの行数（# sd stop）
    # 起動 → 開始・停止の合図と入れ違いにファイルに入った行の数（帳簿の行数には入っている）
    crossed: dict[int, int] = field(default_factory=lambda: defaultdict(int))
    marks: list[tuple[int, int | None, dict[str, str]]] = field(default_factory=list)
    cancels: set[str] = field(default_factory=set)
    # 基板の共通の時計: (起動, 受信時刻, 共通の時刻 [us], 時計の番号)。合わせ終えた後の分だけ
    syncs: list[tuple[int, int, int, str]] = field(default_factory=list)
    clocks: list[tuple[int, int, int]] = field(default_factory=list)  # (起動, 受信時刻, 日時 [ms])
    gid: str = ""  # グループ番号
    power_dbm: float | None = None  # この機の送信出力の上限 [dBm]（見出しに無ければ None）
    slots: set[str] = field(default_factory=set)  # 送り方（on = 順番・off = 自由・same = 同時）

    def written(self) -> dict[int, int]:
        """起動ごとの、ファイルにある CSI の行の数."""
        return {int(b): int((self.boots == b).sum()) for b in {p.boot for p in self.parts}}


class _Total:
    """累計の欄の、この記録の中で増えた分."""

    def __init__(self) -> None:
        self.last: dict[int, int] = {}
        self.total = 0

    def feed(self, boot: int, value: int, base: int | None = None) -> None:
        prev = self.last.get(boot, base)
        if prev is not None:
            self.total += value - prev if value >= prev else value
        self.last[boot] = value


def session_of(path: Path) -> tuple[str, int, str] | None:
    """見出しから (sid, 機番号, sd か usb) を読む（グループの記録でなければ None）."""
    where = "sd"
    with io.open_rx_text(path) as f:
        for line in itertools.islice(f, HEADER_LINES):
            if line.startswith("# capture start=") and " port=" in line:
                where = "usb"
            elif line.startswith("# mesh session"):
                kv = dict(_KV.findall(line))
                if _SID.fullmatch(kv.get("sid", "")) and kv.get("node", "").isdigit():
                    return kv["sid"], int(kv["node"]), where
    return None


def find(folder: Path) -> dict[str, dict[tuple[int, str], list[Path]]]:
    """フォルダの中の記録を、sid → (機番号, sd か usb) → ファイル（名前の順）に分ける."""
    out: dict[str, dict[tuple[int, str], list[Path]]] = defaultdict(lambda: defaultdict(list))
    paths = {p for suffix in io.RAW_SUFFIXES for p in folder.glob(f"*{suffix}")}
    for path in sorted(paths, key=lambda p: p.name):
        if (key := session_of(path)) is not None:
            out[key[0]][key[1], key[2]].append(path)
    return {sid: dict(nodes) for sid, nodes in out.items()}


def choose(nodes: dict[tuple[int, str], list[Path]]) -> dict[int, list[Path]]:
    """機ごとに使うファイルを選ぶ（SD の記録があれば SD。無ければ USB）."""
    out = {n: paths for (n, where), paths in nodes.items() if where == "usb"}
    out.update({n: paths for (n, where), paths in nodes.items() if where == "sd"})
    return dict(sorted(out.items()))


class _Reader:
    """1 台分の行を順に読む（read_node の中身）."""

    def __init__(self, sid: str, node: int, where: str) -> None:
        self.sid, self.log = sid, NodeLog(node=node, where=where)
        self.boot = 0
        self.part: Part | None = None
        self.active = False  # CSI の行を受け付ける
        self.step = 1
        self.now: dict[int, int] = {}  # 起動 → 最後の受信時刻 [us]（一周を直した値）
        self.node_of: dict[str, int] = {}
        self.cols: list[list[int]] = [[] for _ in range(10)]
        self.csi = bytearray()
        self.queue, self.buffer, self.unmatched = _Total(), _Total(), _Total()
        self.usb = UsbRows()

    def when(self, raw: int, advance: bool = False) -> int:
        """rx_us を、起動の中で一周しない値にする."""
        last = self.now.get(self.boot)
        t = raw if last is None else last + (raw - last + WRAP // 2) % WRAP - WRAP // 2
        if advance or last is None:
            self.now[self.boot] = t
        return t

    def opt(self, kv: dict[str, str], advance: bool = False) -> int | None:
        """行の rx_us を読む（分からなければ None）."""
        raw = int(kv.get("rx_us", -1))
        return self.when(raw, advance) if raw >= 0 else None

    def open_part(self, source: str) -> Part:
        self.part = Part(self.log.node, self.boot, source)
        self.log.parts.append(self.part)
        return self.part

    def alive(self, t: int) -> None:
        """記録していた時刻を足す。長く途切れていたら、区間を分ける."""
        assert self.part is not None
        if self.part.last is not None and t - self.part.last > HOLE_US:
            self.open_part("hole")
        self.part.alive(t)

    def row(self, line: str) -> None:
        self.usb.arrived += 1
        if not self.node_of:  # 見出しが届く前の行（USB の記録の始め）
            self.log.outside += 1
            return
        body, sep, crc = line.rstrip().rpartition("*")
        f = body.split(",")
        boot, turn = -1, io.ROUND_UNKNOWN
        if len(f) == io.RX_N_FIELDS_V4:
            at = io.RX_FIELD_TX_BOOT_V4
            boot, turn = int(f[at]), int(f[at + 1])
            del f[at:at + 2]  # 残りは format=3 と同じ並び
        if (not sep or len(f) != io.RX_N_FIELDS_V3 or f[io.RX_FIELD_LTF_V3] != "htltf"
                or f"{zlib.crc32(body.encode()):08x}" != crc or f[2] not in self.node_of):
            self.log.bad_rows += 1
            return
        if not self.active or self.part is None:
            self.log.outside += 1
            self.log.crossed[self.boot] += 1
            return
        t = self.when(int(f[1]), advance=True)
        self.alive(t)
        values = (self.boot, t, int(f[1]), self.node_of[f[2]], *map(int, f[3:7]),
                  boot, turn)
        for col, v in zip(self.cols, values, strict=True):
            col.append(v)
        self.csi += bytes.fromhex(f[-1])

    def session(self, kv: dict[str, str]) -> None:
        if kv["sid"] != self.sid:  # USB の記録に、別の記録が続いている
            self.active, self.part = False, None
            return
        self.step = int(kv[f"{self.log.where}_step"])
        self.log.gid = kv.get("gid", "")
        if "slot" in kv:
            self.log.slots.add(kv["slot"])
        source, boot = kv["source"], int(kv["boot"])
        if source == "rotate" and self.part is not None and boot == self.boot:
            return
        # 切り替えの続きなのに前のファイルが無い
        source = "hole" if source == "rotate" else source
        self.boot = boot
        self.open_part(source)
        # 開始・再開の行は、合図（# ticket）の後から数える
        self.active = source in ("recover", "hole")

    def ledger(self, kv: dict[str, str]) -> None:
        node, boot = int(kv["node"]), int(kv["boot"])
        own = node == self.log.node
        t = self.opt(kv, advance=own)
        if own and t is not None and self.active:
            self.alive(t)
        values = {k: int(kv[k]) for k in ("tx_seq", "tx_fail", "rows", "rows_lost", "skipped",
                                          "dropped")}
        heard = {} if kv["heard"] == "-" else {
            int(n): int(c) for n, c in (x.split(":") for x in kv["heard"].split(","))}
        self.log.copies.append(Copy(node, boot, kv["via"], t, values, heard, self.boot))
        if own:
            self.queue.feed(boot, values["dropped"])
            self.buffer.feed(boot, values["rows_lost"], base=0)

    def note(self, line: str) -> None:
        kv = dict(_KV.findall(line))
        log = self.log
        if line.startswith("# tx id="):
            self.node_of[kv["mac"]] = int(kv["id"])
            log.members.add(int(kv["id"]))
        elif line.startswith("# mac=") and "tx_power_dbm" in kv:
            log.power_dbm = float(kv["tx_power_dbm"])
        elif line.startswith("# mesh session"):
            self.session(kv)
        elif self.part is None:
            return
        elif line.startswith("# ticket ") and kv.get("sid") == self.sid:
            t = self.opt(kv)
            if kv["kind"] == "stop":
                self.part.stop, self.part.stop_by, self.active = t, int(kv["by"]), False
            else:
                self.part.start, self.active = t, True
        elif _LIST.fullmatch(line):
            key = (int(kv["node"]), int(kv["boot"]))
            bits = int.from_bytes(bytes.fromhex(kv["bits"]), "little")
            old, step = log.lists[key].get(int(kv["base"]), (0, 1))
            log.lists[key][int(kv["base"])] = (old | bits, max(step, self.step))
        elif line.startswith("# ledger "):
            self.ledger(kv)
        elif line.startswith("# step dest=") and kv["dest"] == log.where:
            self.step = int(kv["to"])
        elif line.startswith("# stats"):
            self.queue.feed(self.boot, int(kv["dropped"]))
            self.unmatched.feed(self.boot, int(kv["seq_unmatched"]))
            self.usb.stats(int(kv["written"]))
        elif line.startswith("# sdstat"):
            self.buffer.feed(self.boot, int(kv["rows_lost"]), base=0)
        elif line.startswith("# clock "):
            if (t := self.opt(kv, advance=True)) is not None:
                log.clocks.append((self.boot, t, int(kv["unix_ms"])))
                if self.active:
                    self.alive(t)
        elif line.startswith("# sync "):
            t = self.opt(kv, advance=True)
            if t is not None and self.active and kv["locked"] == "1":
                log.syncs.append((self.boot, t, int(kv["mesh_us"]), kv["clock"]))
        elif line.startswith("# mark ev="):
            log.marks.append((self.boot, self.opt(kv), kv))
        elif line.startswith("# cancel ev="):
            log.cancels.add(kv["target"])
        elif line.startswith("# sd stop") and "rows" in kv and log.where == "sd":
            log.closed[self.boot] = int(kv["rows"])

    def feed(self, line: str) -> None:
        """1 行を読む."""
        if line.startswith(io.RX_LINE_PREFIX):
            self.row(line)
        elif line.startswith("# csb "):
            kv = dict(_KV.findall(line))
            self.log.bad_rows += int(kv["bad_rows"])
            self.log.damaged |= any(int(kv[k]) for k in (
                "bad_rows", "bad_blocks", "missing_blocks", "skipped_bytes"))
        elif line.startswith("# summary"):
            kv = dict(_KV.findall(line))
            self.log.bad_rows += sum(int(kv.get(k, 0)) for k in ("bad_crc", "bad_format", "other"))
        elif line.startswith("# "):
            try:
                self.note(line)
            except (KeyError, ValueError):
                self.log.damaged = True  # USB で壊れた # の行（検査値が無い）

    def finish(self) -> NodeLog:
        """配列にまとめ、送った機の起動回数を割り当てる."""
        log = self.log
        c = [np.array(x, dtype=np.int64) for x in self.cols]
        log.boots, log.rx, log.rx_raw, log.tx, log.seq, log.rssi, log.noise, log.channel, \
            log.tx_boot, log.turn = c
        log.csi = np.frombuffer(bytes(self.csi), np.int8).reshape(len(log.rx), -1) \
            if len(log.rx) else log.csi
        log.tx_boot = _tx_boots(log)
        log.parts = [p for p in log.parts if p.first is not None or p.start is not None]
        log.drops = {"queue": self.queue.total, "seq_unmatched": self.unmatched.total}
        if log.where == "sd":
            log.drops["sd_buffer"] = self.buffer.total
        else:
            log.drops["usb_bad_lines"] = log.bad_rows
            log.drops[USB_ROWS] = max(0, self.usb.lost)
        return log


def _bits(windows: dict[int, tuple[int, int]]) -> I64:
    """一覧で印の付いた連番（昇順）."""
    if not windows:
        return np.empty(0, np.int64)
    bases = np.array(sorted(windows), np.int64)
    raw = b"".join(windows[int(b)][0].to_bytes(WINDOW_LEN // 8, "little") for b in bases)
    on = np.unpackbits(np.frombuffer(raw, np.uint8), bitorder="little").reshape(-1, WINDOW_LEN)
    w, i = np.nonzero(on)
    return np.asarray(bases[w] + i, np.int64)


def _tx_boots(log: NodeLog) -> I64:
    """送った機の起動回数。行に無ければ、受信の一覧と最も重なる起動にする（不明は 0）."""
    out = np.maximum(log.tx_boot, 0)
    for tx in np.unique(log.tx):
        known = {boot: _bits(w) for (n, boot), w in log.lists.items() if n == tx}
        idx = np.nonzero((log.tx == tx) & (log.seq != io.SEQ_UNKNOWN) & (log.tx_boot < 0))[0]
        if not known or len(idx) == 0:
            continue
        cuts = np.nonzero(np.diff(log.seq[idx]) < 0)[0] + 1  # 連番が戻った所 = 送った機の再起動
        for run in np.split(idx, cuts):
            out[run] = max(known, key=lambda b: (int(np.isin(log.seq[run], known[b]).sum()), b))
    return out


def read_node(paths: Sequence[Path], sid: str) -> NodeLog:
    """1 台分のファイル（記録の順）を読む.

    Raises:
        MergeError: 別の sid・別の機・USB と SD が混ざっている。
        OSError: 読めない。
    """
    keys = {session_of(p) for p in paths}
    key = keys.pop() if len(keys) == 1 else None
    if key is None or key[0] != sid:
        names = ', '.join(p.name for p in paths)
        raise MergeError(f"同じ機・同じ sid の記録ではありません: {names}")
    reader = _Reader(sid, key[1], key[2])
    for path in paths:
        reader.log.files.append(path.name)
        with io.open_rx_text(path) as f:
            for line in f:
                reader.feed(line)
    return reader.finish()


# ---- 時計を合わせる -------------------------------------------------------------


@dataclass(frozen=True)
class Link:
    """2 つの起動の間の時計合わせの結果."""

    node: int
    boot: int
    to_node: int
    method: str  # packets = 共通の電波、ticket = 開始の合図（大まか）
    common: int = 0  # 共通の電波の数
    ppm: float = 0.0  # 進み方の差
    p99_us: float = float("nan")  # 合わせるのに使わなかった電波で測った残りの誤差 [us]
    max_us: float = float("nan")


@dataclass
class Timeline:
    """全機の受信時刻を、基準の機の時刻に直す式."""

    ref: tuple[int, int]
    maps: dict[tuple[int, int], Mapping]
    links: list[Link]
    unlinked: list[tuple[int, int]]  # どうやっても合わせられなかった (機, 起動)


def _interp(x: F64, kx: F64, ky: F64) -> F64:
    """折れ線で補間し、端の外は端の近くの傾きで延ばす."""
    y = np.interp(x, kx, ky)
    if len(kx) < 2:
        return np.asarray(y)
    for side, k in ((x < kx[0], slice(0, SLOPE_KNOTS)), (x > kx[-1], slice(-SLOPE_KNOTS, None))):
        if side.any():
            edge = 0 if k.start == 0 else -1
            slope = np.polyfit(kx[k] - kx[edge], ky[k], 1)[0]
            y[side] = ky[edge] + slope * (x[side] - kx[edge])
    return np.asarray(y)


def _knots(x: F64, d: F64) -> tuple[F64, F64]:
    """ずれ d を、BIN_US ごとの平均の点にする."""
    b = ((x - x[0]) // BIN_US).astype(np.int64)
    _, inv, n = np.unique(b, return_inverse=True, return_counts=True)
    return np.bincount(inv, x) / n, np.bincount(inv, d) / n


def fit(x: F64, y: F64) -> tuple[Mapping, float, float, float]:
    """2 つの時計を並べ、x を y に直す式と、(進み方の差 [ppm], 99 % の誤差, 最大の誤差 [us]).

    誤差は、偶数番の組で合わせて奇数番の組で測る。
    """
    order = np.argsort(x)
    x, d = x[order], (y - x)[order]
    base = float(np.median(d))
    d = d - base
    for _ in range(2):
        keep = np.abs(d - _interp(x, *_knots(x, d))) < OUTLIER_US
        if keep.sum() >= MIN_COMMON:
            x, d = x[keep], d[keep]
    kx, kd = _knots(x, d)
    err = np.abs(d[1::2] - _interp(x[1::2], *_knots(x[::2], d[::2])))
    ppm = float(np.polyfit(kx - kx[0], kd, 1)[0]) * US_PER_SEC if len(kx) > 1 else 0.0

    def convert(t: F64) -> F64:
        return np.asarray(t + base + _interp(t, kx, kd))

    return convert, ppm, float(np.percentile(err, 99)), float(err.max())


def _then(first: Mapping, second: Mapping) -> Mapping:
    return lambda t: second(first(t))


def _shift(offset: float) -> Mapping:
    return lambda t: t + offset


def align(logs: dict[int, NodeLog]) -> Timeline:
    """全機の時計を、行の最も多い機の時計に合わせる（共通の電波の多い組からつなぐ）."""
    seen: dict[tuple[int, int], dict[tuple[int, int], tuple[I64, I64]]] = {}
    for n, log in logs.items():
        for boot in {p.boot for p in log.parts}:
            paths = {}
            for tx in np.unique(log.tx):
                for tb in np.unique(log.tx_boot[log.tx == tx]):
                    m = (log.boots == boot) & (log.tx == tx) & (log.tx_boot == tb) \
                        & (log.seq != io.SEQ_UNKNOWN)
                    paths[int(tx), int(tb)] = np.unique(log.seq[m], return_index=True)[0], \
                        log.rx[m][np.unique(log.seq[m], return_index=True)[1]]
            seen[n, boot] = paths
    ref = max(seen, key=lambda k: (sum(len(s) for s, _ in seen[k].values()), -k[0]))
    pairs: dict[tuple[tuple[int, int], tuple[int, int]], tuple[F64, F64]] = {}
    for a, b in itertools.combinations(seen, 2):
        if a[0] == b[0]:
            continue
        xs, ys = [], []
        for key in seen[a].keys() & seen[b].keys():
            _, i, j = np.intersect1d(seen[a][key][0], seen[b][key][0], return_indices=True)
            xs.append(seen[a][key][1][i])
            ys.append(seen[b][key][1][j])
        x = np.concatenate(xs).astype(np.float64) if xs else np.empty(0)
        if len(x) >= MIN_COMMON:
            y = np.concatenate(ys).astype(np.float64)
            pairs[a, b], pairs[b, a] = (x, y), (y, x)
    maps: dict[tuple[int, int], Mapping] = {ref: _shift(0.0)}
    links: list[Link] = []
    while True:
        ready = [(len(xy[0]), a, b) for (a, b), xy in pairs.items() if a not in maps and b in maps]
        if not ready:
            break
        _, a, b = max(ready)
        convert, ppm, p99, worst = fit(*pairs[a, b])
        maps[a] = _then(convert, maps[b])
        links.append(Link(a[0], a[1], b[0], "packets", len(pairs[a, b][0]), ppm, p99, worst))
    starts = {(p.node, p.boot): p.start for log in logs.values() for p in log.parts
              if p.source == "start" and p.start is not None}
    unlinked = []
    for k in seen:
        if k in maps:
            continue
        anchor = next((m for m in starts if m in maps), None)
        if k in starts and anchor is not None:
            at = float(maps[anchor](np.array([float(starts[anchor])]))[0])
            maps[k] = _shift(at - starts[k])
            links.append(Link(k[0], k[1], anchor[0], "ticket"))
        else:
            unlinked.append(k)
    return Timeline(ref, maps, links, unlinked)


# ---- 帳簿を照合する -------------------------------------------------------------


@dataclass
class Route:
    """送った機 → 受けた機 の内訳."""

    tx: int
    rx: int
    stored: int = 0
    skipped: int = 0
    lost: int = 0
    not_sent: int = 0
    missed: int = 0
    cut: int = 0
    edge: int = 0
    conflict: int = 0  # 送っていないはずなのに受けた（0 のはず）
    gaps: dict[str, int] = field(default_factory=dict)
    tx_known: bool = True  # 送った側の一覧がある
    quiet: list[tuple[str, float, float]] = field(default_factory=list)  # (理由, 始, 終 [us])
    # 記録の始まりからの区切り（TREND_US ごと）の番号 → (届かない数, 記録していた間の連番の数)
    trend: dict[int, tuple[int, int]] = field(default_factory=dict)

    @property
    def total(self) -> int:
        """記録の間に送る番が来た連番の数（端を除く）."""
        return (self.stored + self.skipped + self.lost + self.not_sent + self.missed + self.cut
                + sum(self.gaps.values()))


@dataclass
class NodeReport:
    """1 台分のまとめ."""

    node: int
    where: str
    files: list[str]
    rows: int
    after_stop: int = 0
    outside: int = 0
    drops: dict[str, int] = field(default_factory=dict)
    lost: int = 0
    short_rows: int = 0  # 帳簿では書いたのに、ファイルに無い行
    short_why: str = ""
    unexplained: int = 0
    gaps: list[tuple[str, float, float]] = field(default_factory=list)  # (理由, 始, 終 [sec])


@dataclass
class Missing:
    """ファイルの無い機（他の機の控えから分かること）."""

    node: int
    rows: int | None = None
    heard: dict[int, int] = field(default_factory=dict)
    last_sec: float | None = None


@dataclass
class Rounds:
    """一巡（全機が 1 発ずつ送る 10 ms）の揃い方。省いた一巡は数えない."""

    total: int  # 記録の間の一巡の数（端を除く）
    full: int  # 全経路の行が揃った数
    paths: int  # 経路の数（1 発も送らなかった機の分は除く）
    silent: dict[int, int]  # 送った機 → 1 発も記録に無い一巡の数
    twice: int  # 同じ機の 2 発が、同じ番号になった数（決まった時刻に送るときは 0 のはず）


@dataclass(frozen=True)
class Shift:
    """同じ配置の記録と比べて、電波の強さが変わった経路."""

    tx: int
    rx: int
    level_dbm: float  # この記録の平均 RSSI [dBm]
    usual_dbm: float  # 同じ配置の、ほかの記録の中央値 [dBm]
    others: int  # 比べた記録の数


@dataclass
class Merged:
    """まとめた結果."""

    sid: str
    start: datetime | None  # 記録の始まりの日時（どの機も知らなければ None）
    length_sec: float
    logs: dict[int, NodeLog]
    timeline: Timeline
    origin: float  # 記録の始まり（基準の時計）[us]
    end: float
    nodes: list[NodeReport]
    paths: list[Route]
    missing: list[Missing]
    marks: list[tuple[float, str, str]]  # (時刻 [sec], ラベル, 印の番号)
    rounds: Rounds | None = None  # 一巡の番号の無い記録では None
    drift_us: tuple[float, float] | None = None  # 基板の時計どうしのずれ（99 %・最大）[us]
    mesh_clocks: int = 0  # 記録の中の、基板の共通の時計の数（1 のはず）
    # 送った機 → 一巡の中で電波が届いた時刻の中央値 [us]（基板の共通の時計で測る）
    phases: dict[int, float] = field(default_factory=dict)
    layout: Layout | None = None  # 当てた配置（``place`` が入れる）
    layout_note: str = ""  # 配置の決め方か、決められない理由
    shifts: list[Shift] = field(default_factory=list)  # 同じ配置の記録と強さの違う経路

    @property
    def gid(self) -> str:
        """グループ番号."""
        return next((log.gid for log in self.logs.values() if log.gid), "")

    @property
    def levels(self) -> dict[tuple[int, int], float]:
        """経路 (送った機, 受けた機) ごとの平均 RSSI [dBm]."""
        return {(int(tx), rx): float(log.rssi[log.tx == tx].mean())
                for rx, log in self.logs.items() for tx in np.unique(log.tx)}

    @property
    def unexplained(self) -> int:
        """説明のつかない差の合計."""
        return sum(n.unexplained for n in self.nodes) + sum(p.conflict for p in self.paths)


@dataclass
class _Span:
    lo: float
    hi: float
    source: str
    cut: bool  # 停止の合図なしに終わった


def _spans(log: NodeLog, tl: Timeline, end: float) -> list[_Span]:
    """1 台が記録していた区間を、基準の時計で返す."""
    out = []
    for p in log.parts:
        convert = tl.maps.get((p.node, p.boot))
        lo = p.start if p.start is not None else p.first
        hi = p.stop if p.stop is not None else p.last
        if convert is None or lo is None or hi is None:
            continue
        a, b = convert(np.array([lo, hi], np.float64))
        if a < end:
            out.append(_Span(float(a), min(float(b), end), p.source, p.stop is None))
    return out


def _seq_times(logs: dict[int, NodeLog], tl: Timeline, tx: int,
               boot: int) -> tuple[I64, F64] | None:
    """送った機の連番と、その電波の時刻（基準の時計）。誰も受けていなければ None."""
    seqs, times = [], []
    for n, log in logs.items():
        for b in {p.boot for p in log.parts} & {k[1] for k in tl.maps if k[0] == n}:
            m = ((log.boots == b) & (log.tx == tx) & (log.tx_boot == boot)
                 & (log.seq != io.SEQ_UNKNOWN))
            seqs.append(log.seq[m])
            times.append(tl.maps[n, b](log.rx[m].astype(np.float64)))
    if not seqs or not sum(map(len, seqs)):
        return None
    s, i = np.unique(np.concatenate(seqs), return_index=True)
    known = dict(zip(s.tolist(), np.concatenate(times)[i].tolist(), strict=True))
    # 誰も受けなかった番号の時刻は、帳簿の「次に送る連番」から補う（送信が止まっていた間も分かる）
    before: dict[int, float] = {}
    after: dict[int, float] = {}
    for n, log in logs.items():
        for c in log.copies:
            convert = tl.maps.get((n, c.writer_boot))
            if (c.node, c.boot) == (tx, boot) and c.at is not None and convert is not None:
                at_c = float(convert(np.array([float(c.at)]))[0])
                nxt = c.values["tx_seq"]
                before[nxt - 1] = min(before.get(nxt - 1, at_c), at_c)
                after[nxt] = max(after.get(nxt, at_c), at_c)
    bases = [base for log in logs.values() for base in log.lists.get((tx, boot), ())]
    lo, hi = min([int(s[0]), *bases]), max([int(s[-1]), *before])
    points = {k: v for k, v in {**after, **before, **known}.items() if k <= hi}
    ks = np.array(sorted(points), np.int64)
    ts = np.maximum.accumulate(np.array([points[int(k)] for k in ks]))  # 帳簿の時刻は数 ms ずれうる
    every = np.arange(lo, hi + 1, dtype=np.int64)
    at = np.interp(every, ks, ts)
    at = np.where(every < ks[0], ts[0] + (every - ks[0]) * SEND_INTERVAL_US, at)
    return every, np.asarray(at)


def _in_windows(seq: I64, windows: dict[int, tuple[int, int]]) -> tuple[NDArray[np.bool_], I64]:
    """連番ごとに、(その区切りの一覧があるか, 保存を省く段)."""
    if not windows:
        return np.zeros(len(seq), bool), np.ones(len(seq), np.int64)
    bases = np.array(sorted(windows), np.int64)
    steps = np.array([windows[int(b)][1] for b in bases], np.int64)
    base = seq - seq % WINDOW_LEN
    i = np.minimum(np.searchsorted(bases, base), len(bases) - 1)
    have = bases[i] == base
    return have, np.where(have, steps[i], 1)


def _quiet(spans: list[_Span], at: F64, heard: F64) -> list[tuple[str, float, float]]:
    """受けた機が記録していた間で、1 発も届かない時間が QUIET_US を超える所を、理由つきで返す.

    Args:
        spans: 受けた機が記録していた区間。
        at: 送る番が来た連番の時刻（全部の起動の分）。
        heard: そのうち受けた分の時刻。
    """
    out = []
    for s in spans:
        t = np.concatenate([[s.lo], np.sort(heard[(heard > s.lo) & (heard < s.hi)]), [s.hi]])
        for i in np.nonzero(np.diff(t) > QUIET_US)[0]:
            a, b = float(t[i]), float(t[i + 1])
            sent = int(((at > a) & (at < b)).sum())  # 送信が続いていれば、時間 ÷ 間隔に近い数になる
            why = "届かない" if sent > (b - a) / SEND_INTERVAL_US / 2 else "送る側が止まっていた"
            out.append((why, a, b))
    return out


def _turns(logs: dict[int, NodeLog], tx: int, boot: int) -> tuple[I64, I64]:
    """送った機の (連番, 一巡の番号 − 連番)。どれかの機の行から分かる分だけを、連番の順に返す."""
    seqs, turns = [], []
    for log in logs.values():
        m = (log.tx == tx) & (log.tx_boot == boot) & (log.turn >= 0) & (log.seq >= 0)
        seqs.append(log.seq[m])
        turns.append(log.turn[m])
    seq, first = np.unique(np.concatenate(seqs), return_index=True)
    return seq, np.concatenate(turns)[first] - seq


def _not_kept(seq: I64, step: I64, turns: tuple[I64, I64]) -> NDArray[np.bool_]:
    """保存を省く段では残さない番だったか.

    一巡の番号で決める。行の無い連番の番号は、前後の行の「番号 − 連番」から求める（その間に送る番を
    飛ばしていて、どちらか決められなければ、省いたとみなす）。番号の無い記録は、連番で決める。
    """
    known, diff = turns
    if len(known) == 0:
        return np.asarray(seq % step != 0)
    i = np.searchsorted(known, seq)
    lo, hi = diff[np.maximum(i - 1, 0)], diff[np.minimum(i, len(known) - 1)]
    return np.asarray((step > 1) & ((lo != hi) | ((seq + lo) % step != 0)))


def _classify(p: Route, log: NodeLog, spans: list[_Span], boot: int, seq: I64, at: F64,
              sent: dict[int, tuple[int, int]] | None, turns: tuple[I64, I64],
              origin: float) -> F64:
    """1 つの経路・1 つの起動の連番を分けて p に足し、受けた電波の時刻を返す."""
    m = (log.tx == p.tx) & (log.tx_boot == boot)
    row = np.isin(seq, log.seq[m])
    windows = log.lists.get((p.tx, boot), {})
    listed, step = _in_windows(seq, windows)
    heard = np.isin(seq, _bits(windows)) | row
    if sent:
        known, _ = _in_windows(seq, sent)
        unsent = known & ~np.isin(seq, _bits(sent))
        p.conflict += int((unsent & heard).sum())
        unsent &= ~heard
    else:
        p.tx_known = False
        unsent = np.zeros(len(seq), bool)
    inside = np.zeros(len(seq), bool)
    near = np.zeros(len(seq), bool)
    shaky = np.zeros(len(seq), bool)
    for s in spans:
        inside |= (at >= s.lo + EDGE_US) & (at <= s.hi - EDGE_US)
        near |= (at >= s.lo - EDGE_US) & (at <= s.hi + EDGE_US)
        if s.cut:
            shaky |= (at > s.hi - CUT_US) & (at <= s.hi)
        if s.source in ("recover", "hole"):
            shaky |= (at < s.lo + CUT_US) & (at >= s.lo)
    shaky &= ~listed
    p.edge += int((near & ~inside).sum())
    p.stored += int((inside & row).sum())
    skip = heard & ~row & _not_kept(seq, step, turns)
    p.skipped += int((inside & skip).sum())
    p.lost += int((inside & heard & ~row & ~skip).sum())
    p.not_sent += int((inside & unsent).sum())
    p.cut += int((inside & ~heard & ~unsent & shaky).sum())
    missed = inside & ~heard & ~unsent & ~shaky
    p.missed += int(missed.sum())
    part = ((at - origin) // TREND_US).astype(np.int64)
    for k in np.unique(part[inside]).tolist():
        here = inside & (part == k)
        old = p.trend.get(k, (0, 0))
        p.trend[k] = (old[0] + int((missed & here).sum()), old[1] + int(here.sum()))
    out = ~near
    if not out.any():
        return at[heard]
    lows = np.array([s.lo for s in spans])
    nxt = np.searchsorted(lows, at[out])
    for i, n in zip(*np.unique(nxt, return_counts=True), strict=True):
        why = CAUSES["end"] if i == len(spans) else \
            CAUSES["late"] if i == 0 else CAUSES.get(spans[i].source, spans[i].source)
        p.gaps[why] = p.gaps.get(why, 0) + int(n)
    return at[heard]


def _session_range(logs: dict[int, NodeLog], tl: Timeline) -> tuple[float, float]:
    """記録の始まりと終わり（基準の時計）。終わりは、止めた機の停止の合図の時刻."""
    starts: list[float] = []
    stops: list[float] = []
    by: list[float] = []  # 止めた機の停止の合図
    lows: list[float] = []
    highs: list[float] = []
    for log in logs.values():
        for p in log.parts:
            convert = tl.maps.get((p.node, p.boot))
            if convert is None:
                continue
            for t, out in ((p.start if p.source == "start" else None, starts), (p.stop, stops),
                           (p.stop if p.stop_by == p.node else None, by), (p.first, lows),
                           (p.last, highs)):
                if t is not None:
                    out.append(float(convert(np.array([t], np.float64))[0]))
    return min(starts or lows), min(by or stops or [max(highs)])


def _short(log: NodeLog, copies: list[Copy], cut: bool) -> tuple[int, str]:
    """帳簿では書いたのにファイルに無い行の数と、理由（分からなければ空）."""
    short = 0
    for boot, have in log.written().items():
        booked = [c.values["rows"] for c in copies if (c.node, c.boot) == (log.node, boot)]
        if boot in log.closed:
            booked = [log.closed[boot], *booked]
        short += max(0, max(booked, default=0) - have - log.crossed.get(boot, 0))
    if not short:
        return 0, ""
    if any(p.source == "hole" for p in log.parts):
        return short, CAUSES["hole"]
    if log.damaged:
        return short, "ファイルが壊れている"
    return short, "SD に書く前に途切れた" if cut else ""


def _node_report(log: NodeLog, tl: Timeline, copies: list[Copy], spans: list[_Span],
                 origin: float, end: float) -> NodeReport:
    r = NodeReport(node=log.node, where=log.where, files=log.files, rows=len(log.rx),
                   outside=log.outside, drops=log.drops)
    prev = origin
    for s in spans:
        if s.lo - prev > EDGE_US:
            why = CAUSES["late"] if prev == origin else CAUSES.get(s.source, s.source)
            r.gaps.append((why, (prev - origin) / US_PER_SEC, (s.lo - origin) / US_PER_SEC))
        prev = max(prev, s.hi)
    if end - prev > EDGE_US:
        r.gaps.append((CAUSES["end"], (prev - origin) / US_PER_SEC, (end - origin) / US_PER_SEC))
    if log.where == "sd":
        cut = len(spans) > 1 or any(s.cut for s in spans)
        r.short_rows, r.short_why = _short(log, copies, cut)
    r.after_stop = sum(int((tl.maps[k](log.rx[log.boots == k[1]].astype(np.float64)) > end).sum())
                       for k in tl.maps if k[0] == log.node)
    return r


def _missing(node: int, sid_copies: dict[int, list[Copy]], tl: Timeline, origin: float) -> Missing:
    """ファイルの無い機について、他の機の控えから分かることをまとめる."""
    out = Missing(node)
    by_boot: dict[int, list[Copy]] = defaultdict(list)
    for owner, copies in sid_copies.items():
        for c in copies:
            if c.node != node:
                continue
            by_boot[c.boot].append(c)
            convert = tl.maps.get((owner, c.writer_boot))
            if convert is not None and c.at is not None:
                t = (float(convert(np.array([float(c.at)]))[0]) - origin) / US_PER_SEC
                out.last_sec = t if out.last_sec is None else max(out.last_sec, t)
    if by_boot:
        out.rows = sum(max(c.values["rows"] for c in cs) for cs in by_boot.values())
        for cs in by_boot.values():
            for tx in cs[0].heard:
                v = [c.heard.get(tx, 0) for c in cs]
                out.heard[tx] = out.heard.get(tx, 0) + max(v) - min(v)
    return out


def merge(files: dict[int, list[Path]], sid: str) -> Merged:
    """1 つの記録をまとめる.

    Args:
        files: 機番号 → ファイル（記録の順）。choose の結果。
        sid: セッション番号。

    Returns:
        まとめた結果。

    Raises:
        MergeError: CSI の行が 1 つも無い。別の記録が混ざっている。
        OSError: 読めない。
    """
    logs = {n: read_node(paths, sid) for n, paths in files.items()}
    if not any(len(log.rx) for log in logs.values()):
        raise MergeError(f"sid {sid} に CSI の行がありません")
    tl = align(logs)
    origin, end = _session_range(logs, tl)
    copies = {n: log.copies for n, log in logs.items()}
    flat = list(itertools.chain.from_iterable(copies.values()))
    spans = {n: _spans(log, tl, end) for n, log in logs.items()}
    reports = {n: _node_report(log, tl, flat, spans[n], origin, end) for n, log in logs.items()}
    members = set(logs) | set().union(*(log.members for log in logs.values()))
    paths = {(tx, rx): Route(tx, rx) for rx in logs for tx in sorted(members) if tx != rx}
    boots = {k for log in logs.values() for k in log.lists if k[0] in members}
    due: dict[int, list[F64]] = defaultdict(list)
    got: dict[tuple[int, int], list[F64]] = defaultdict(list)
    for tx, boot in sorted(boots):
        if (st := _seq_times(logs, tl, tx, boot)) is None:
            continue
        seq, at = st
        keep = (at >= origin + EDGE_US) & (at <= end - EDGE_US)
        sent = logs[tx].lists.get((tx, boot)) if tx in logs else None
        turns = _turns(logs, tx, boot)
        for rx in logs:
            if rx != tx:
                got[tx, rx].append(_classify(paths[tx, rx], logs[rx], spans[rx], boot, seq[keep],
                                             at[keep], sent, turns, origin))
        due[tx].append(at)
    for (tx, rx), p in paths.items():
        reports[rx].lost += p.lost
        if due[tx]:
            p.quiet = _quiet(spans[rx], np.concatenate(due[tx]), np.concatenate(got[tx, rx]))
    for n, r in reports.items():
        explained = sum(v for k, v in r.drops.items() if k != USB_ROWS)
        explained += r.short_rows if logs[n].damaged else 0
        left = max(0, r.lost - r.drops.get(USB_ROWS, 0))
        r.unexplained = max(0, left - explained) + (r.short_rows if not r.short_why else 0)
    clocks = {s[3] for log in logs.values() for s in log.syncs}
    return Merged(sid=sid, start=_wall_clock(logs, tl, origin),
                  length_sec=(end - origin) / US_PER_SEC, logs=logs, timeline=tl, origin=origin,
                  end=end, nodes=[reports[n] for n in sorted(reports)],
                  paths=[paths[k] for k in sorted(paths, key=lambda k: (k[1], k[0]))],
                  missing=[_missing(n, copies, tl, origin) for n in sorted(members - set(logs))],
                  marks=_marks(logs, tl, origin),
                  rounds=_rounds(logs, tl, sorted(paths), origin, end) if len(clocks) < 2 else None,
                  drift_us=_drift(logs, tl) if len(clocks) == 1 else None, mesh_clocks=len(clocks),
                  phases=_phases(logs) if len(clocks) == 1 else {})


def _rounds(logs: dict[int, NodeLog], tl: Timeline, paths: list[tuple[int, int]], origin: float,
            end: float) -> Rounds | None:
    """一巡ごとに、全経路の行が揃ったかを数える（番号の無い記録は None）."""
    turns: dict[tuple[int, int], I64] = {}  # 経路 → 端を除いた行の番号
    for rx, log in logs.items():
        inside = np.zeros(len(log.rx), bool)
        for (n, boot), convert in tl.maps.items():
            if n == rx:
                i = np.nonzero(log.boots == boot)[0]
                at = convert(log.rx[i].astype(np.float64))
                inside[i] = (at >= origin + EDGE_US) & (at <= end - EDGE_US)
        for tx in {t for t, r in paths if r == rx}:
            turns[tx, rx] = log.turn[inside & (log.turn >= 0) & (log.tx == tx)]
    if not any(len(t) for t in turns.values()):
        return None
    turns = {(tx, rx): t for (tx, rx), t in turns.items()
             if any(len(u) for (other, _), u in turns.items() if other == tx)}  # 送らない機を除く
    step = max([s for log in logs.values() for w in log.lists.values() for _, s in w.values()],
               default=1)
    every = np.concatenate(list(turns.values()))
    lo, hi = int(every.min()), int(every.max())
    kept = np.arange(lo, hi + 1) % step == 0
    have = np.zeros(hi - lo + 1, np.int64)
    sent = {tx: np.zeros(hi - lo + 1, bool) for tx, _ in turns}
    twice = 0
    for (tx, _), t in turns.items():
        once = np.unique(t)
        twice += len(t) - len(once)
        have[once - lo] += 1
        sent[tx][once - lo] = True
    return Rounds(total=int(kept.sum()), full=int((kept & (have == len(turns))).sum()),
                  paths=len(turns), twice=twice,
                  silent={tx: int((kept & ~s).sum()) for tx, s in sent.items()})


def _drift(logs: dict[int, NodeLog], tl: Timeline) -> tuple[float, float] | None:
    """基板が記録中に合わせていた時計どうしのずれ（99 %・最大）[us].

    1 秒ごとの行（``# sync``）の時刻を、共通の電波で合わせた時計（誤差 約 0.001 ms）に直して比べる。
    """
    curves: dict[int, tuple[F64, F64]] = {}
    for n, log in logs.items():
        pts = sorted((float(tl.maps[n, boot](np.array([float(t)]))[0]), mesh)
                     for boot, t, mesh, _ in log.syncs if (n, boot) in tl.maps)
        if len(pts) > 1:
            at = np.array([p[0] for p in pts])
            curves[n] = at, np.array([p[1] for p in pts], np.float64) - at
    gaps = []
    for (xa, ya), (xb, yb) in itertools.combinations(curves.values(), 2):
        inside = (xa >= xb[0]) & (xa <= xb[-1])
        gaps.append(np.abs(ya[inside] - np.interp(xa[inside], xb, yb)))
    if not gaps or not len(all_gaps := np.concatenate(gaps)):
        return None
    return float(np.percentile(all_gaps, 99)), float(all_gaps.max())


def _phases(logs: dict[int, NodeLog]) -> dict[int, float]:
    """送った機ごとに、一巡の中のどの時刻に届いたか [us]（受けた行が最も多い機で測る）.

    受けた機が記録中に合わせていた共通の時計（``# sync``）で受信時刻を読み替える。
    """
    best: dict[int, tuple[int, float]] = {}
    for log in logs.values():
        for boot in {s[0] for s in log.syncs}:
            pts = sorted((t, mesh) for b, t, mesh, _ in log.syncs if b == boot)
            x = np.array([p[0] for p in pts], np.float64)
            shift = np.array([p[1] for p in pts], np.float64) - x
            for tx in np.unique(log.tx):
                t = log.rx[(log.boots == boot) & (log.tx == tx)].astype(np.float64)
                t = t[(t >= x[0]) & (t <= x[-1])]
                if len(t) <= best.get(int(tx), (0, 0.0))[0]:
                    continue
                turn = 2 * np.pi * ((t + np.interp(t, x, shift)) % ROUND_US) / ROUND_US
                mid = np.angle(np.exp(1j * turn).mean())  # 一巡の境目をまたぐので、円の上で平均する
                off = np.median(np.angle(np.exp(1j * (turn - mid))))
                best[int(tx)] = len(t), float((mid + off) / (2 * np.pi) * ROUND_US % ROUND_US)
    return {tx: at for tx, (_, at) in sorted(best.items())}


def _wall_clock(logs: dict[int, NodeLog], tl: Timeline, origin: float) -> datetime | None:
    """記録の始まりの日時（各機の日時の行の中央値。PC の時差で表す）."""
    est = [ms - (float(tl.maps[n, boot](np.array([float(t)]))[0]) - origin) / 1000
           for n, log in logs.items() for boot, t, ms in log.clocks if (n, boot) in tl.maps]
    if not est:
        return None
    return datetime.fromtimestamp(float(np.median(est)) / 1000).astimezone()


def _marks(logs: dict[int, NodeLog], tl: Timeline, origin: float) -> list[tuple[float, str, str]]:
    """印を 1 つずつにまとめる（付けた機の記録を優先。取り消した印は除く）."""
    best: dict[str, tuple[bool, float, str]] = {}
    cancelled = set().union(*(log.cancels for log in logs.values()))
    for n, log in logs.items():
        for boot, t, kv in log.marks:
            if t is None or (n, boot) not in tl.maps or kv["ev"] in cancelled:
                continue
            at = (float(tl.maps[n, boot](np.array([float(t)]))[0]) - origin) / US_PER_SEC
            own = kv["from"] == str(n)
            if kv["ev"] not in best or own:
                best[kv["ev"]] = (own, at, kv["label"])
    return sorted((at, label, ev) for ev, (_, at, label) in best.items())


# ---- 配置 --------------------------------------------------------------------


def _path_key(tx: int, rx: int) -> str:
    """表の見出しに書く経路の名前."""
    return f"{tx}>{rx}"


def place(m: Merged, layouts: Sequence[Layout], chosen: Callable[[str], str],
          folder: Path) -> None:
    """記録に配置を当て、同じ配置の前の記録と電波の強さを比べる（m に入れる）.

    比べる相手は、folder にある表のうち、同じグループ・同じ配置で、両方の機の送信出力が
    この記録と同じもの。

    Args:
        m: まとめた結果。
        layouts: すべての配置。
        chosen: sid → メタデータの配置の指定（``auto`` か配置番号）。
        folder: まとめた表のフォルダ。
    """
    from csikit import layout  # layout → meta → merge の順に読むため、ここで読む

    m.layout, m.layout_note = layout.resolve(layouts, m.gid, m.start, chosen(m.sid))
    if m.layout is None:
        return
    power = {str(n): log.power_dbm for n, log in m.logs.items()}
    past: dict[str, list[float]] = defaultdict(list)
    for path in sorted(folder.glob("*.merged.parquet")):
        other = _levels_of(path)
        if other is None or other["sid"] == m.sid or other["gid"] != m.gid:
            continue
        start = datetime.fromisoformat(other["start"]) if other["start"] else None
        found, _ = layout.resolve(layouts, m.gid, start, chosen(other["sid"]))
        if found is None or found.name != m.layout.name:
            continue
        for key, level in other["levels"].items():
            tx = key.partition(">")[0]
            if power.get(tx) == other["power"].get(tx):
                past[key].append(level)
    for (tx, rx), level in sorted(m.levels.items()):
        if usual := past.get(_path_key(tx, rx)):
            middle = float(np.median(usual))
            if abs(level - middle) >= LEVEL_SHIFT_DB:
                m.shifts.append(Shift(tx, rx, level, middle, len(usual)))


def _levels_of(path: Path) -> dict[str, Any] | None:
    """まとめた表の見出しから、経路ごとの強さを読む（無い版・読めない表は None）."""
    import pyarrow.parquet as pq

    try:
        head = pq.read_schema(path).metadata or {}
        values = {k: head[f"csikit.merge.{k}".encode()].decode()
                  for k in ("sid", "gid", "start", "levels", "power")}
        return {**values, "levels": json.loads(values["levels"]),
                "power": json.loads(values["power"])}
    except (KeyError, OSError, ValueError):  # pyarrow の例外（ArrowInvalid）は ValueError
        return None


def _layout_json(m: Merged) -> str:
    """表の見出しに書く配置（当てていなければ空）."""
    if (at := m.layout) is None:
        return ""
    return json.dumps({
        "layout": at.name, "room": at.room, "origin": at.origin,
        "nodes": {n: {"label": p.label, "x_m": p.x_m, "y_m": p.y_m, "z_m": p.z_m,
                      "yaw_deg": p.yaw_deg} for n, p in at.nodes.items()}}, ensure_ascii=False)


# ---- 書く・読む -----------------------------------------------------------------


def subcarrier_order() -> I64:
    """生の並び（0..31, -32..-1）から、使えるサブキャリアを周波数の昇順に取り出す位置."""
    return np.asarray(io.valid_subcarrier_index("htltf") % io.N_SUBCARRIERS_PER_LTF, np.int64)


def save(m: Merged, path: Path) -> int:
    """全機の行を時刻の順に 1 つの Parquet に書く（書いた行の数を返す）.

    列: t_us（記録の始まりから [us]）・tx・rx（機番号）・tx_boot・rx_boot・seq・round（一巡の番号。
    同じ番号の行が、同じ一巡の全経路。不明は -1）・rssi_dbm・
    noise_floor_dbm・channel・rx_us（受けた機の元の受信時刻）・
    distance_m（tx と rx の距離 [m]。配置が分からなければ null）・
    csi_re・csi_im（各 56 サブキャリア・周波数の昇順）。配置そのものは見出しに JSON で入れる
    （``load_layout`` で読む）。

    Raises:
        OSError: 書けない。
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    from csikit import layout  # layout → meta → merge の順に読むため、ここで読む

    pos = subcarrier_order()
    width = len(pos)
    index = []
    for n, log in m.logs.items():
        for k in [k for k in m.timeline.maps if k[0] == n]:
            i = np.nonzero(log.boots == k[1])[0]
            t = m.timeline.maps[k](log.rx[i].astype(np.float64))
            ok = t <= m.end
            index.append((np.full(int(ok.sum()), n), i[ok], t[ok] - m.origin))
    who, at, t_us = (np.concatenate([x[c] for x in index]) for c in range(3))
    order = np.argsort(t_us, kind="stable")
    fields = [("t_us", pa.int64()), ("tx", pa.uint8()), ("rx", pa.uint8()),
              ("tx_boot", pa.uint32()),
              ("rx_boot", pa.uint32()), ("seq", pa.int64()), ("round", pa.int64()),
              ("rssi_dbm", pa.int8()),
              ("noise_floor_dbm", pa.int8()), ("channel", pa.uint8()), ("rx_us", pa.uint32()),
              ("distance_m", pa.float32()),
              ("csi_re", pa.list_(pa.int8(), width)), ("csi_im", pa.list_(pa.int8(), width))]
    meta = {"schema": PARQUET_SCHEMA, "sid": m.sid, "start": m.start.isoformat() if m.start else "",
            "subcarrier_index": json.dumps(io.valid_subcarrier_index("htltf").tolist()),
            "clock": ",".join(sorted({x.method for x in m.timeline.links})),
            "marks": json.dumps(m.marks), "gid": m.gid, "layout": _layout_json(m),
            "levels": json.dumps({_path_key(*k): round(v, 2) for k, v in m.levels.items()}),
            "power": json.dumps({n: log.power_dbm for n, log in m.logs.items()})}
    schema = pa.schema([pa.field(n, t) for n, t in fields],
                       metadata={f"csikit.merge.{k}": v for k, v in meta.items()})
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    names = {"tx": "tx", "tx_boot": "tx_boot", "rx_boot": "boots", "seq": "seq",
             "round": "turn", "rssi_dbm": "rssi",
             "noise_floor_dbm": "noise", "channel": "channel", "rx_us": "rx_raw"}
    far = np.full((MAX_NODE + 1, MAX_NODE + 1), np.nan)  # 送った機・受けた機 → 距離 [m]
    if m.layout is not None:
        for a, b, d in layout.distances(m.layout):
            far[a, b] = far[b, a] = np.nan if d is None else d
    with pq.ParquetWriter(tmp, schema, compression="zstd") as out:
        for lo in range(0, len(order), CHUNK_ROWS):
            o = order[lo:lo + CHUNK_ROWS]
            data = {name: np.empty(len(o), np.int64) for name in names}
            csi = np.empty((len(o), width, 2), np.int8)
            for n, log in m.logs.items():
                mine = who[o] == n
                rows = at[o][mine]
                for name, attr in names.items():
                    data[name][mine] = getattr(log, attr)[rows]
                if len(rows):
                    csi[mine] = log.csi[rows].reshape(len(rows), -1, 2)[:, pos]
            cols = {**data, "rx": who[o], "t_us": np.round(t_us[o]).astype(np.int64)}
            gap = far[data["tx"], who[o]]
            arrays = [pa.array(cols[n]).cast(t) for n, t in fields[:-3]]
            arrays.append(pa.array(gap, mask=np.isnan(gap)).cast(pa.float32()))
            for c in (1, 0):  # 生の並びは [虚部, 実部]
                flat = pa.array(csi[:, :, c].ravel())
                arrays.append(pa.FixedSizeListArray.from_arrays(flat, width))
            out.write_table(pa.Table.from_arrays(arrays, schema=schema))
    tmp.replace(path)  # 書きかけのファイルを残さない
    return len(order)


def load_layout(path: str | Path) -> dict[str, Any] | None:
    """まとめた表から配置を読む（``nodes`` は機番号 → 座標 [m]。当てていなければ None）.

    Raises:
        OSError: 読めない。
    """
    import pyarrow.parquet as pq

    text = (pq.read_schema(path).metadata or {}).get(b"csikit.merge.layout", b"").decode()
    if not text:
        return None
    out: dict[str, Any] = json.loads(text)
    out["nodes"] = {int(n): p for n, p in out["nodes"].items()}
    return out


def load_path(path: str | Path, tx: int, rx: int) -> io.RxCapture:
    """まとめた表から、1 つの経路（tx が送り rx が受けた分）を読む.

    time_sec は記録の始まりからの時刻なので、どの経路でもそのまま比べられる。

    Raises:
        FileNotFoundError: ファイルが無い。
        ValueError: merge の表ではない・その経路の行が無い。
    """
    import pyarrow.parquet as pq

    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"まとめた表が見つかりません: {path}")
    meta = pq.read_schema(path).metadata or {}
    if meta.get(b"csikit.merge.schema", b"").decode() not in PARQUET_READABLE:
        raise ValueError(f"{path}: csikit merge の表（版 {PARQUET_SCHEMA}）ではありません")
    table = pq.read_table(path, filters=[("tx", "=", tx), ("rx", "=", rx)])
    if table.num_rows == 0:
        raise ValueError(f"{path}: N{tx} → N{rx} の行がありません")
    idx = np.array(json.loads(meta[b"csikit.merge.subcarrier_index"]), np.int64)

    def comp(name: str) -> F64:
        flat = table.column(name).combine_chunks().flatten().to_numpy()
        return np.asarray(flat.reshape(-1, len(idx), 1), np.float64)

    def col(name: str) -> I64:
        return np.asarray(table.column(name).to_numpy(), np.int64)

    return io.RxCapture(csi=comp("csi_re") + 1j * comp("csi_im"), subcarrier_index=idx,
                        time_sec=col("t_us") / US_PER_SEC, seq=col("seq"), rssi_dbm=col("rssi_dbm"),
                        noise_floor_dbm=col("noise_floor_dbm"), ltf="htltf", tx=f"N{tx}")


# ---- 報告 --------------------------------------------------------------------


SLOT_NAMES = {"on": "順番", "off": "自由", "same": "同時（試験）"}


def _slot_lines(m: Merged) -> Iterable[str]:
    """送り方の行（見出しに無い版の記録では出さない）."""
    slots = {n: log.slots for n, log in sorted(m.logs.items()) if log.slots}
    if not slots:
        return
    names = {n: "と".join(SLOT_NAMES.get(s, s) for s in sorted(v)) for n, v in slots.items()}
    if len(set().union(*slots.values())) == 1:
        yield f"送り方: {next(iter(names.values()))}"
    else:
        yield ("送り方が揃っていない: " + "・".join(f"N{n} {x}" for n, x in names.items())
               + "（記録中に再起動した機は、順番に戻る）")
    if m.phases:
        yield ("  一巡の中で届いた時刻の中央値: "
               + "・".join(f"N{n} {at / 1000:.1f} ms" for n, at in m.phases.items()))


def _layout_lines(m: Merged) -> Iterable[str]:
    """配置の行（``place`` を通していなければ出さない）."""
    if m.layout is None:
        if m.layout_note:
            yield (f"配置: 分からない（{m.layout_note}）。uv run csikit place new --sid {m.sid} で"
                   f"登録するか、uv run csikit place set {m.sid} <配置番号>")
        return
    yield f"配置: {m.layout.name}（{m.layout_note}）  部屋 {m.layout.room}"
    if gone := sorted(set(m.logs) - set(m.layout.nodes)):
        yield f"  配置に無い機: {'・'.join(f'N{n}' for n in gone)}"
    if m.shifts:
        yield (f"  注意: 同じ配置のほかの記録と、電波の強さが {LEVEL_SHIFT_DB:g} dB 以上違う"
               "経路がある。機を動かしたなら、新しい配置を登録する"
               "（人や物の動きでも変わる）")
        for s in m.shifts:
            yield (f"    N{s.tx} → N{s.rx}: {s.level_dbm:.1f} dBm"
                   f"（ほかの {s.others} 本の中央値 {s.usual_dbm:.1f} dBm）")


def trend_of(p: Route, length_sec: float) -> list[tuple[float, float, float | None]]:
    """経路の欠けの移り変わり（TREND_US ごと）.

    最後の半端が区切りの半分より短ければ、1 つ前に含める（数が少なく、割合が揺れるため）。

    Args:
        p: 経路の内訳。
        length_sec: 記録の長さ [sec]。

    Returns:
        (始 [sec], 終 [sec], 届かなかった割合) の並び。割合は、その間に記録が無ければ None。
    """
    width = TREND_US / US_PER_SEC
    count = max(1, int(length_sec / width + 0.5))
    sums = [(0, 0)] * count
    for k, (missed, due) in p.trend.items():
        i = min(k, count - 1)
        sums[i] = (sums[i][0] + missed, sums[i][1] + due)
    return [(i * width, length_sec if i == count - 1 else (i + 1) * width,
             missed / due if due else None) for i, (missed, due) in enumerate(sums)]


def _trend_lines(m: Merged) -> Iterable[str]:
    """欠けの移り変わりの行（2 区切りに満たない短い記録では出さない）."""
    rows = [(p, trend_of(p, m.length_sec)) for p in m.paths if p.total]
    if not rows or len(rows[0][1]) < 2:
        return
    yield (f"届かなかった割合の移り変わり（{TREND_US // US_PER_SEC // 60} 分ごと。"
           "左が始まり、- は記録が無い）")
    for p, parts in rows:
        yield (f"  N{p.tx} → N{p.rx}: "
               + "  ".join("-" if x is None else f"{x:.1%}" for _, _, x in parts))


def report(m: Merged) -> Iterable[str]:
    """人が読む報告の行."""
    start = m.start.isoformat(timespec="milliseconds") if m.start else "日時不明"
    yield f"記録 {m.sid}  始まり {start}  長さ {m.length_sec:.1f} 秒"
    yield "時計"
    yield f"  基準: N{m.timeline.ref[0]}"
    for x in m.timeline.links:
        if x.method == "packets":
            yield (f"  N{x.node} → N{x.to_node}: 共通の電波 {x.common} 発  "
                   f"進み方の差 {x.ppm:+.2f} ppm  残りの誤差 99 % {x.p99_us / 1000:.4f} ms"
                   f"・最大 {x.max_us / 1000:.4f} ms")
        else:
            yield (f"  N{x.node}: 共通の電波が無いので、開始の合図で大まかに合わせた"
                   "（数十 ms ずれうる）")
    if m.drift_us is not None:
        yield (f"  基板が記録中に合わせていた時計のずれ: 99 % {m.drift_us[0] / 1000:.3f} ms"
               f"・最大 {m.drift_us[1] / 1000:.3f} ms")
    if m.mesh_clocks > 1:
        yield (f"  基板の共通の時計が {m.mesh_clocks} つある（別々に動いていた機がある。"
               "一巡の番号は使わず、t_us で比べる）")
    for n, _ in m.timeline.unlinked:
        yield f"  N{n}: 時計を合わせられない区間がある（表に入れていない）"
    yield "機"
    for r in m.nodes:
        line = f"  N{r.node}: 行 {r.rows}（{r.where.upper()}・ファイル {len(r.files)} 個）"
        if r.after_stop:
            line += f"  停止の後の {r.after_stop} 行を除いた"
        yield line
        for why, a, b in r.gaps:
            yield f"      {a:.1f}〜{b:.1f} 秒（{b - a:.1f} 秒間）の記録が無い: {why}"
        if r.short_rows:
            why = r.short_why or "理由が分からない"
            yield f"      書いたはずの {r.short_rows} 行がファイルに無い: {why}"
        if r.lost:
            why = "・".join(f"{DROPS[k]} {v}" for k, v in r.drops.items() if v) or "なし"
            yield f"      受けたのに失った {r.lost} 行（記録の中の計数: {why}）"
    for gone in m.missing:
        line = f"  N{gone.node}: ファイルが無い"
        if gone.rows is not None:
            heard = "・".join(f"N{t} から {c}" for t, c in sorted(gone.heard.items()) if c)
            line += f"。他の機の控えでは {gone.rows} 行書いていた（受けた数: {heard or 'なし'}）"
        yield line
    yield from _layout_lines(m)
    yield "経路（送った機 → 受けた機）"
    levels = m.levels
    for p in m.paths:
        if p.total == 0:
            yield f"  N{p.tx} → N{p.rx}: 電波が 1 つも無い"
            continue
        unsent = p.not_sent if p.tx_known else "不明（届かないに含む）"
        line = (f"  N{p.tx} → N{p.rx}: 行 {p.stored}/{p.total}"
                f"  届かない {p.missed}（{p.missed / p.total:.1%}）  送っていない {unsent}")
        if (p.tx, p.rx) in levels:
            line += f"  RSSI {levels[p.tx, p.rx]:.1f} dBm"
        if m.layout is not None and (d := m.layout.distance_m(p.tx, p.rx)) is not None:
            line += f"  距離 {d:.2f} m"
        for name, v in (("省いた", p.skipped), ("失った", p.lost), ("途切れた直前・直後", p.cut),
                        ("矛盾", p.conflict), *p.gaps.items()):
            line += f"  {name} {v}" if v else ""
        yield line
        for why, a, b in p.quiet:
            lo, hi = (a - m.origin) / US_PER_SEC, (b - m.origin) / US_PER_SEC
            yield f"      {lo:.1f}〜{hi:.1f} 秒（{hi - lo:.1f} 秒間）は 1 発も受けていない: {why}"
    yield from _trend_lines(m)
    if (turn := m.rounds) is not None:
        yield "一巡（全機が 1 発ずつ送る 10 ms）"
        silent = "・".join(f"N{tx} {n}" for tx, n in sorted(turn.silent.items()))
        yield (f"  全 {turn.paths} 経路が揃った {turn.full}/{turn.total}"
               f"（{turn.full / turn.total:.1%}）")
        yield f"  1 発も記録に無い一巡（送った機ごと）: {silent}"
        if turn.twice:
            yield f"  同じ番号の行が 2 つ以上ある: {turn.twice}"
    yield from _slot_lines(m)
    for t, label, ev in m.marks:
        yield f"印 {t:.3f} 秒  {label}（{ev}）"
    yield f"説明のつかない差: {m.unexplained}"
