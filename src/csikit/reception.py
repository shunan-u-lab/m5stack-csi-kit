"""受信の一覧（# rxlist）と CSI の行を突き合わせ、無い行の理由を数える（ADR 0010 の 7）.

csi-node は「どの機の何番目を受けたか」を、CSI を省いた分も含めて 1 発 1 ビットで記録に書く。
送った機ごとに、記録の最初の行から最後の行までの連番を次の 5 つに分ける。

- stored: 受けて、CSI の行がある
- skipped: 受けたが、保存を省く段の決まりで行にしなかった
- lost: 受けて残す番なのに行が無い（受信機の中か SD で失った）
- missed: 受けた印が無い（電波で届かなかった・送っていない。どちらかは送った側の帳簿が要る＝段階 3）
- unlisted: 行はあるのに受けた印が無い（一覧の欠け。0 のはず）
- gap: 記録そのものが途切れた間（SD の書き込みの失敗からの立て直し・受けた機の再起動）で、
  行も一覧も無い

lost は、記録の中の計数（キュー・SD のバッファのあふれ・連番の対応が取れなかった数）で説明できる分を
引き、
残りを ``unexplained`` とする。端（最初の行・一覧より前と、最後の行・一覧より後）は数えない。
USB の記録では、基板が書き出した行の数（``# stats`` の ``written``）と届いた行の数の差
（転送が一瞬止まると、続いた行がまとめて消える）と、転送で壊れて PC が捨てた行
（``# summary`` の ``bad_crc`` など）も説明に数える。
一覧の行も USB で壊れうるので、「一覧に無い」行のある区切り 1 つにつき、壊れた行 1 つを充てる。
"""

from __future__ import annotations

import bisect
import itertools
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from csikit import io

WINDOW_LEN = 128  # ファームの csi_rec::WINDOW_LEN
HEADER_LINES = 60  # 見出しを探す行数（16 台の一覧が入る長さ）
_SESSION = re.compile(r"# mesh session sid=([0-9a-f]{8}) .*?\bnode=(\d+)")
_KV = re.compile(r"(\w+)=(\S+)")
_RXLIST = re.compile(r"# rxlist node=\d+ boot=\d+ base=\d+ bits=[0-9a-f]{32}\s*")
# 列の位置（後ろの 2 つは format=4 だけ）
_CSI_TX, _CSI_SEQ, _CSI_BOOT, _CSI_ROUND = 2, 3, 4, 5
USB_ROWS = "usb_rows"  # 計数の名前: 基板が USB に書き出したのに、PC に届かなかった行


@dataclass
class PathCount:
    """1 つの経路（送った機 → この機）の内訳."""

    tx: int
    boots: int = 0
    stored: int = 0
    skipped: int = 0
    lost: int = 0
    missed: int = 0
    unlisted: int = 0
    gap: int = 0

    @property
    def sent(self) -> int:
        """範囲の中の連番の数."""
        return self.stored + self.skipped + self.lost + self.missed + self.unlisted + self.gap


@dataclass
class Audit:
    """1 つの記録の照合の結果."""

    paths: list[PathCount]
    counted_drops: dict[str, int] = field(default_factory=dict)  # 記録の中の計数が増えた分
    lost_lists: int | None = None  # USB で一覧の行が失われたとみられる区切りの数（SD は None）

    @property
    def lost(self) -> int:
        """失った行の合計."""
        return sum(p.lost for p in self.paths)

    @property
    def unexplained(self) -> int:
        """計数で説明のつかない、失った行・一覧に無い行の数."""
        drops = sum(v for k, v in self.counted_drops.items() if k != USB_ROWS)
        lost = max(0, self.lost - self.counted_drops.get(USB_ROWS, 0))
        if self.lost_lists is not None:
            return max(0, lost + self.lost_lists - drops)
        return max(0, lost - drops) + sum(p.unlisted for p in self.paths)


def session_key(path: Path) -> tuple[str, ...]:
    """同じ記録の一部（切り替え・再開で分かれたファイル）をまとめる鍵.

    SD の記録は (sid, 機番号)、USB の記録・分からないものはファイルごと。
    """
    with io.open_rx_text(path) as f:
        for line in itertools.islice(f, HEADER_LINES):
            if line.startswith("# capture start=") and " port=" in line:
                break
            if m := _SESSION.match(line):
                return m.groups()
    return (str(path),)


class _Counter:
    """起動からの累計の欄の、この記録の中で増えた分（減ったら数え直しとみなす）."""

    def __init__(self) -> None:
        self.last: int | None = None
        self.total = 0

    def feed(self, value: int) -> None:
        if self.last is not None:
            self.total += value - self.last if value >= self.last else value
        self.last = value


class UsbRows:
    """基板が USB に書き出した行の数と、届いた行の数の差を数える."""

    def __init__(self) -> None:
        """まだ何も届いていない状態で始める."""
        self.arrived = 0  # 届いた CSI の行
        self.lost = 0
        self._last: tuple[int, int] | None = None  # 前の (written, arrived)

    def stats(self, written: int) -> None:
        """``# stats`` の累計を読む（減ったら基板の再起動とみて、そこから数え直す）."""
        if self._last is not None and written >= self._last[0]:
            self.lost += (written - self._last[0]) - (self.arrived - self._last[1])
        self._last = (written, self.arrived)


class Turns:
    """連番 → 一巡の番号（行の無い連番は、前後の行から求める）.

    送った機は一巡に 1 発送り、番を飛ばしたときだけ「番号 − 連番」が増える。前後の行の間にある連番の
    番号は、その 2 つの差のどちらか（か間）になる。
    """

    def __init__(self, pairs: Iterable[tuple[int, int]]) -> None:
        """Pairs は (連番, 一巡の番号)。番号の分からない行は入れない."""
        known = dict(pairs)
        self._seq = sorted(known)
        self._diff = [known[s] - s for s in self._seq]

    def skipped(self, seq: int, step: int) -> bool:
        """段 step では残さない番だったか（番号が分からなければ、連番で決めた昔の決まり）."""
        if step <= 1:
            return False
        if not self._seq:
            return seq % step != 0
        i = bisect.bisect_left(self._seq, seq)
        lo = self._diff[max(0, i - 1)]
        hi = self._diff[min(i, len(self._seq) - 1)]
        return hi != lo or (seq + lo) % step != 0


def _runs(seqs: Iterable[int]) -> list[set[int]]:
    """連番を、戻った所（送った機の再起動）で区切る."""
    runs: list[set[int]] = []
    prev: int | None = None
    for s in seqs:
        if prev is None or s < prev:
            runs.append(set())
        runs[-1].add(s)
        prev = s
    return runs


def audit(lines: Iterable[str], dest: str | None = None) -> Audit:
    """記録の行から、経路ごとの内訳を数える.

    Args:
        lines: 記録の行（1 つのセッション。切り替えたファイルは続けて渡す）。
        dest: ``sd`` か ``usb``（省く段の選び方）。None なら ``# capture … port=`` の有無で決める。

    Returns:
        結果。

    Raises:
        ValueError: 受信の一覧が無い（csi-node の記録ではない・古い版）。
    """
    node_of: dict[str, int] = {}
    interrupted: set[str] = set()  # 途切れた後、まだ行の来ていない送信元
    gaps: dict[str, list[tuple[int, int]]] = defaultdict(list)  # 途切れた前後の行の連番
    rows: dict[str, list[int]] = defaultdict(list)
    # (送信元, 起動) → (連番, 一巡の番号)
    turns: dict[tuple[str, int], list[tuple[int, int]]] = defaultdict(list)
    received: dict[int, dict[int, set[int]]] = defaultdict(lambda: defaultdict(set))
    listed_step: dict[tuple[int, int, int], int] = {}
    step = 1
    where = dest
    usb_bad = 0
    queue, sd_lost, unmatched = _Counter(), _Counter(), _Counter()
    usb = UsbRows()
    for line in lines:
        if line.startswith(io.RX_LINE_PREFIX):
            usb.arrived += 1
            f = line.split(",", _CSI_ROUND + 1)
            if len(f) <= _CSI_SEQ + 1:
                raise ValueError("CSI の行の形が違います")
            mac, seq = f[_CSI_TX], int(f[_CSI_SEQ])
            if seq != io.SEQ_UNKNOWN:
                if mac in interrupted:
                    interrupted.discard(mac)
                    gaps[mac].append((rows[mac][-1], seq))
                rows[mac].append(seq)
                if line.count(",") == io.RX_N_FIELDS_V4 - 1 and int(f[_CSI_ROUND]) >= 0:
                    turns[mac, int(f[_CSI_BOOT])].append((seq, int(f[_CSI_ROUND])))
            continue
        if not line.startswith("# "):
            continue
        kv = dict(_KV.findall(line))
        if line.startswith("# capture start=") and where is None:
            where = "usb" if "port" in kv else "sd"
        elif line.startswith("# tx id="):
            node_of[kv["mac"]] = int(kv["id"])
        elif line.startswith("# group ") and where == "usb":
            step = int(kv.get("step", step))
        elif line.startswith("# mesh session"):
            if kv.get("source") in ("recover", "resume"):
                interrupted |= set(rows)
            step = int(kv["usb_step" if where == "usb" else "sd_step"])
        elif line.startswith("# step dest=") and kv["dest"] == (where or "sd"):
            step = int(kv["to"])
        elif _RXLIST.fullmatch(line):  # USB で壊れた行は飛ばす（# の行には検査値が無い）
            tx, boot, base = int(kv["node"]), int(kv["boot"]), int(kv["base"])
            bits = int.from_bytes(bytes.fromhex(kv["bits"]), "little")
            received[tx][boot].update(base + i for i in range(WINDOW_LEN) if bits >> i & 1)
            listed_step[tx, boot, base] = max(step, listed_step.get((tx, boot, base), 1))
        elif line.startswith("# stats") and {"seq_unmatched", "dropped"} <= set(kv):
            unmatched.feed(int(kv["seq_unmatched"]))
            queue.feed(int(kv["dropped"]))
            if "written" in kv:
                usb.stats(int(kv["written"]))
        elif line.startswith("# summary"):
            usb_bad = sum(int(kv.get(k, 0)) for k in ("bad_crc", "bad_format", "other"))
        elif line.startswith("# sdstat") and "rows_lost" in kv:
            sd_lost.feed(int(kv["rows_lost"]))
    if not received:
        raise ValueError("受信の一覧（# rxlist）がありません"
                         "（csi-node の新しい版の記録だけを照合できます）")
    paths = []
    lost_lists = 0
    for mac, seqs in sorted(rows.items(), key=lambda kv: node_of.get(kv[0], 0)):
        if mac not in node_of:
            raise ValueError("機の一覧（# tx id=…）に無い送信元があります")
        p = PathCount(tx=node_of[mac])
        windows = received[p.tx]
        by_boot: dict[int, set[int]] = defaultdict(set)
        for run in _runs(seqs):  # 行には起動回数が無いので、一覧と最も重なる起動に割り当てる
            boot = max(windows, key=lambda b: (len(run & windows[b]), b), default=0)
            by_boot[boot] |= run
        for boot, have in by_boot.items():
            p.boots += 1
            heard = windows.get(boot, set())
            by_seq = Turns(turns.get((mac, boot), ()))
            listed = {base for tx, b, base in listed_step if (tx, b) == (p.tx, boot)}
            cut = [(lo, hi) for lo, hi in gaps[mac] if lo in have and hi in have]
            # 途切れた所にかかる区切りは、一覧ごと失われていることがある
            unsure = {w for lo, hi in cut for w in range(lo - lo % WINDOW_LEN, hi + 1, WINDOW_LEN)
                      if w not in listed}
            if not heard:  # この起動の一覧が 1 つも無い
                lost_lists += len({s - s % WINDOW_LEN for s in have})
                p.unlisted += len(have)
                continue
            first, last = max(min(have), min(heard)), min(max(have), max(heard))
            lost_lists += len({s - s % WINDOW_LEN for s in have - heard if first <= s <= last})
            for s in range(first, last + 1):
                window = s - s % WINDOW_LEN
                if s in have:
                    p.stored += s in heard or window in unsure
                    p.unlisted += s not in heard and window not in unsure
                elif any(lo < s < hi for lo, hi in cut) and (s in heard or window in unsure):
                    p.gap += 1
                elif s not in heard:
                    p.missed += 1
                elif by_seq.skipped(s, listed_step.get((p.tx, boot, window), 1)):
                    p.skipped += 1
                else:
                    p.lost += 1
        paths.append(p)
    drops = {"queue": queue.total, "seq_unmatched": unmatched.total}
    if where == "usb":
        drops["usb_bad_lines"] = usb_bad
        drops[USB_ROWS] = max(0, usb.lost)
    else:
        drops["sd_buffer"] = sd_lost.total
    return Audit(paths=paths, counted_drops=drops,
                 lost_lists=lost_lists if where == "usb" else None)
